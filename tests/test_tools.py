"""Tool layer end to end (FastMCP.call_tool) over fake IMAP + fake SMTP."""
import asyncio
import email
import json
import time

import pytest

from cpanel_mail_mcp import imap_ops, server, smtp_ops

from .fake_imap import FakeIMAP, FakeServer


class FakeSMTP:
    def __init__(self, sink: list, delay: float = 0.0, refuse: dict | None = None) -> None:
        self.sink, self.delay, self.refuse = sink, delay, refuse or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send_message(self, msg, to_addrs=None):
        time.sleep(self.delay)
        self.sink.append((msg, list(to_addrs or [])))
        return {r: self.refuse[r] for r in to_addrs or [] if r in self.refuse}  # like smtplib


@pytest.fixture
def env(monkeypatch):
    s = FakeServer()
    s.add_folder("INBOX.Sent", special="\\Sent")
    s.add_folder("INBOX.Drafts", special="\\Drafts")
    s.add_folder("INBOX.Trash", special="\\Trash")
    sent: list = []
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(s))
    monkeypatch.setattr(smtp_ops, "_connect", lambda a: FakeSMTP(sent))
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", json.dumps([{
        "name": "me", "user": "me@ex.com", "password": "p", "host": "mail.ex.com",
        "sent_folder": "INBOX.Sent", "drafts_folder": "INBOX.Drafts",
    }]))
    monkeypatch.delenv("EMAIL_SEND_CONFIRMATION_CODE", raising=False)
    monkeypatch.setattr(server, "_accounts_cache", None)
    server.idempotency.store._entries.clear()
    smtp_ops.configure_path_attachments(True, None)
    return s, sent


def call(name: str, args: dict):
    async def run():
        return await server.mcp.call_tool(name, args)
    res = asyncio.run(run())
    return res[1] if isinstance(res, tuple) else res


def test_reply_is_threaded_goes_to_reply_to_and_skips_self(env):
    s, sent = env
    s.add("INBOX", (
        "From: Ana <ana@x.com>\nReply-To: Lista <lista@x.com>\n"
        'To: me@ex.com, "Pérez, Juan" <juan@x.com>\nCc: ME@ex.com, bob@x.com\n'
        "Subject: Presupuesto\nMessage-ID: <b@x>\nReferences: <a@x>\n\nhola\n"
    ), uid=50)
    out = call("reply_email", {"uid": "50", "text": "ok", "reply_all": True})
    msg, rcpts = sent[-1]
    assert msg["Subject"] == "Re: Presupuesto"
    assert msg["In-Reply-To"] == "<b@x>"
    assert msg["References"] == "<a@x> <b@x>"
    assert msg["To"] == "Lista <lista@x.com>"
    assert rcpts == ["lista@x.com", "juan@x.com", "bob@x.com"]
    assert "me@ex.com" not in [r.lower() for r in rcpts]
    assert out["message_id"] == msg["Message-ID"]
    assert out["saved_to_sent"]["ok"] is True


def test_forward_html_only_keeps_html(env):
    s, sent = env
    s.add("INBOX", "From: a@x.com\nSubject: News\nContent-Type: text/html\n\n<b>hi</b>\n", uid=8)
    call("forward_email", {"uid": 8, "to": "z@x.com", "text": "FYI"})
    msg, _ = sent[-1]
    assert msg["Subject"] == "Fwd: News"
    html = msg.get_body(("html",)).get_content()
    assert "<b>hi</b>" in html and "FYI" in html


def test_reply_and_forward_work_when_the_subject_is_folded(env):
    s, sent = env
    s.add("INBOX", (
        "From: a@x.com\nSubject: Quarterly report for the regional\n sales team\n"
        "Message-ID: <q@x>\n\nhi\n"
    ), uid=9)
    call("reply_email", {"uid": "9", "text": "ok"})
    assert sent[-1][0]["Subject"] == "Re: Quarterly report for the regional sales team"
    call("forward_email", {"uid": "9", "to": "z@x.com"})
    assert sent[-1][0]["Subject"] == "Fwd: Quarterly report for the regional sales team"


def test_uid_range_rejected_by_schema(env):
    s, _ = env
    s.add("INBOX", "From: a@x.com\nSubject: keep\n\nx\n", uid=5)
    with pytest.raises(Exception, match="pattern|string"):
        call("delete_email", {"uid": "1:*", "permanent": True})
    assert s.uids("INBOX") == [5]


def test_error_hint_reaches_the_model(env):
    with pytest.raises(Exception) as ei:
        call("read_email", {"uid": "1", "folder": "Nope"})
    assert "Hint:" in str(ei.value) and "list_folders" in str(ei.value)


def test_soft_delete_tool_reports_trash(env):
    s, _ = env
    s.add("INBOX", "From: a@x.com\nSubject: bye\n\nx\n", uid=12)
    out = call("delete_email", {"uid": "12"})
    assert out["permanently_deleted"] is False and out["moved_to"] == "INBOX.Trash"
    assert s.uids("INBOX") == []


def test_idempotency_key_sends_once_even_when_concurrent(env, monkeypatch):
    _, sent = env
    monkeypatch.setattr(smtp_ops, "_connect", lambda a: FakeSMTP(sent, delay=0.3))

    async def both():
        args = {"to": "z@x.com", "subject": "s", "text": "b", "idempotency_key": "k1"}
        return await asyncio.gather(
            server.mcp.call_tool("send_email", args),
            server.mcp.call_tool("send_email", args),
        )

    results = [r[1] if isinstance(r, tuple) else r for r in asyncio.run(both())]
    assert len(sent) == 1
    assert sorted(r["idempotent_replay"] for r in results) == [False, True]


def test_idempotency_holds_after_a_failed_first_attempt(env):
    # The first try fails while a retry waits; a later retry must still wait
    # for the one that is sending instead of sending beside it.
    sends = []

    async def fail():
        await asyncio.sleep(0.05)
        raise RuntimeError("SMTP down")

    async def send():
        sends.append(1)
        await asyncio.sleep(0.1)
        return {"ok": True, "account": "me", "recipients": ["z@x.com"], "message_id": "<m@x>"}

    async def scenario():
        first = asyncio.create_task(server._send_once("me", "k", fail))
        await asyncio.sleep(0.01)
        retry = asyncio.create_task(server._send_once("me", "k", send))  # waits for first
        await asyncio.sleep(0.07)  # first has failed, retry is sending
        late = asyncio.create_task(server._send_once("me", "k", send))
        return await asyncio.gather(first, retry, late, return_exceptions=True)

    first, retry, late = asyncio.run(scenario())
    assert isinstance(first, RuntimeError)
    assert len(sends) == 1
    assert (retry.idempotent_replay, late.idempotent_replay) == (False, True)
    assert server._idem_inflight == {}


def test_idempotency_holds_when_the_caller_is_cancelled_mid_send(env):
    # SMTP has accepted the message and it is being saved to Sent when the
    # caller's task is cancelled; a retry with the key must replay, not send.
    sends = []

    async def send():
        sends.append(1)
        await asyncio.sleep(0.1)
        return {"ok": True, "account": "me", "recipients": ["z@x.com"], "message_id": "<m@x>"}

    async def scenario():
        first = asyncio.create_task(server._send_once("me", "k", send))
        await asyncio.sleep(0.03)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await server._send_once("me", "k", send)

    retry = asyncio.run(scenario())
    assert len(sends) == 1 and retry.idempotent_replay is True
    assert server._idem_inflight == {}


@pytest.mark.parametrize("first_send", ["ok", "fails"])
def test_retry_never_spins_on_a_send_that_just_finished(env, first_send):
    # A retry can look at the running send after it has finished but before
    # anything else ran. Awaiting a finished task doesn't yield, so a loop
    # that keeps finding it there blocks the whole event loop.
    import threading

    sends = []

    async def send():
        sends.append(1)
        return {"ok": True, "account": "me", "recipients": ["z@x.com"], "message_id": "<m@x>"}

    async def scenario():
        async def first():
            if first_send == "fails":
                raise RuntimeError("SMTP down")
            return await send()

        finished = asyncio.ensure_future(first())
        await asyncio.sleep(0)
        assert finished.done()
        server._idem_inflight[("local", "me", "k")] = finished  # as if no one had cleaned up
        return await server._send_once("me", "k", send)

    out: list = []
    t = threading.Thread(target=lambda: out.append(asyncio.run(scenario())), daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "the event loop is stuck"
    assert out[0].ok and server._idem_inflight == {}


def test_concurrent_retries_of_an_instant_send_send_once(env):
    sends = []

    async def send():  # finishes without ever yielding
        sends.append(1)
        return {"ok": True, "account": "me", "recipients": ["z@x.com"], "message_id": "<m@x>"}

    async def scenario():
        return await asyncio.gather(*(server._send_once("me", "k", send) for _ in range(5)))

    results = asyncio.run(asyncio.wait_for(scenario(), timeout=5))
    assert len(sends) == 1
    assert sorted(r.idempotent_replay for r in results) == [False] + [True] * 4
    assert server._idem_inflight == {}


def test_idempotency_key_is_scoped_to_the_account(env, monkeypatch):
    _, sent = env
    monkeypatch.setenv("EMAIL_ACCOUNTS_JSON", json.dumps([
        {"name": n, "user": f"{n}@ex.com", "password": "p", "host": "mail.ex.com",
         "sent_folder": "INBOX.Sent"}
        for n in ("work", "home")
    ]))
    monkeypatch.setattr(server, "_accounts_cache", None)
    args = {"to": "z@x.com", "subject": "s", "text": "b", "idempotency_key": "k1"}
    first = call("send_email", {**args, "account": "work"})
    other = call("send_email", {**args, "account": "home"})
    again = call("send_email", {**args, "account": "work"})
    assert len(sent) == 2
    assert [m["From"] for m, _ in sent] == ["work@ex.com", "home@ex.com"]
    assert (first["idempotent_replay"], other["idempotent_replay"], again["idempotent_replay"]) \
        == (False, False, True)


def test_tools_run_off_the_event_loop(env, monkeypatch):
    """A slow SMTP send must not block other tool calls."""
    _, sent = env
    monkeypatch.setattr(smtp_ops, "_connect", lambda a: FakeSMTP(sent, delay=0.5))

    async def race():
        t0 = time.monotonic()
        slow = asyncio.create_task(server.mcp.call_tool("send_email", {"to": "z@x.com", "text": "b"}))
        await asyncio.sleep(0.05)
        await server.mcp.call_tool("list_accounts", {})
        fast_done = time.monotonic() - t0
        await slow
        return fast_done

    assert asyncio.run(race()) < 0.3


def test_save_draft_has_date_and_draft_flag(env):
    s, _ = env
    out = call("save_draft", {"to": "z@x.com", "subject": "borrador", "text": "x"})
    assert out["ok"] is True
    draft = s.folders["INBOX.Drafts"].messages[-1]
    assert "\\Draft" in draft.flags
    assert email.message_from_bytes(draft.raw)["Date"]


def test_send_invite_has_message_id_and_date(env):
    _, sent = env
    out = call("send_invite", {"to": "a@x.com", "subject": "Kickoff",
                               "start": "2026-10-01 10:00", "end": "2026-10-01 11:00",
                               "timezone": "America/Mexico_City"})
    msg, _ = sent[-1]
    assert out["message_id"] and out["message_id"] == msg["Message-ID"]
    assert msg["Date"]
    ics = next(p for p in msg.walk() if p.get_content_type() == "text/calendar").get_content()
    assert "DTSTART:20261001T160000Z" in ics


def test_path_attachments_blocked_in_remote_mode(env, tmp_path):
    _, sent = env
    secret = tmp_path / "users.json"
    secret.write_text("[]")
    smtp_ops.configure_path_attachments(False, None)
    try:
        with pytest.raises(Exception) as ei:
            call("send_email", {"to": "z@x.com", "text": "b", "attachments": [{"path": str(secret)}]})
        assert "content_base64" in str(ei.value)
        assert sent == []
    finally:
        smtp_ops.configure_path_attachments(True, None)


def test_partly_refused_send_reports_who_did_not_get_it(env, monkeypatch):
    _, sent = env
    refuse = {"nadie@x.com": (550, b"5.1.1 No such user")}
    monkeypatch.setattr(smtp_ops, "_connect", lambda a: FakeSMTP(sent, refuse=refuse))
    out = call("send_email", {"to": "ana@x.com, nadie@x.com", "cc": "bob@x.com", "text": "b"})
    assert out["ok"] is True
    assert out["recipients"] == ["ana@x.com", "bob@x.com"]
    assert out["refused_recipients"] == {"nadie@x.com": "550 5.1.1 No such user"}


def test_fully_accepted_send_has_no_refusals(env):
    out = call("send_email", {"to": "ana@x.com", "text": "b"})
    assert out["recipients"] == ["ana@x.com"] and out["refused_recipients"] == {}


def test_send_tools_are_not_annotated_idempotent(env):
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("send_email", "reply_email", "forward_email", "send_invite"):
        assert tools[name].annotations.idempotentHint is False, name
        assert tools[name].annotations.destructiveHint is True, name


def test_delete_folder_tool_keeps_a_folder_with_messages(env):
    s, _ = env
    s.add_folder("INBOX.Archive")
    s.add("INBOX.Archive", "From: a@x.com\nSubject: keep\n\nx\n", uid=9)
    with pytest.raises(Exception) as ei:
        call("delete_folder", {"folder": "INBOX.Archive"})
    assert "folder_not_empty" in str(ei.value) and "move_email" in str(ei.value)
    assert s.uids("INBOX.Archive") == [9]


def test_stale_uidvalidity_stops_a_reply(env):
    s, sent = env
    s.add("INBOX", "From: a@x.com\nSubject: hola\nMessage-ID: <h@x>\n\nhi\n", uid=4)
    listing = call("list_recent", {})
    assert listing["uidvalidity"] == str(s.folders["INBOX"].uidvalidity)
    with pytest.raises(Exception) as ei:
        call("reply_email", {"uid": "4", "text": "ok", "uidvalidity": "12345"})
    assert "uidvalidity_changed" in str(ei.value)
    assert sent == []
    call("reply_email", {"uid": "4", "text": "ok", "uidvalidity": listing["uidvalidity"]})
    assert len(sent) == 1


def test_uidvalidity_must_be_a_number(env):
    s, _ = env
    s.add("INBOX", "From: a@x.com\nSubject: keep\n\nx\n", uid=5)
    with pytest.raises(Exception, match="pattern|string"):
        call("move_email", {"uid": "5", "source_folder": "INBOX",
                            "destination_folder": "INBOX.Trash", "uidvalidity": "1:*"})
    assert s.uids("INBOX") == [5]
