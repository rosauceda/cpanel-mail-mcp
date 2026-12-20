"""imap_ops against an in-memory IMAP server whose UIDs ≠ sequence numbers."""
import imaplib
import ssl
from email.header import Header
from unittest.mock import Mock

import pytest

from cpanel_mail_mcp import imap_ops, passthrough
from cpanel_mail_mcp.accounts import Account
from cpanel_mail_mcp.errors import FolderNotFound, InvalidUid, MessageNotFound, ToolError, TrashNotFound

from .fake_imap import FakeIMAP, FakeServer


def _acct(**over) -> Account:
    d = dict(name="x", user="me@ex.com", password="p", smtp_host="s", smtp_port=465,
             imap_host="i", imap_port=993, sent_folder="INBOX.Sent",
             drafts_folder="INBOX.Drafts", save_to_sent=True, from_name=None)
    d.update(over)
    return Account(**d)


def _mail(subject: str, frm: str = "a@x.com", msgid: str = "", extra: str = "",
          body: str = "hello") -> str:
    if not subject.isascii():  # real clients send RFC 2047 encoded-words
        subject = Header(subject, "utf-8").encode()
    hdr = f"From: {frm}\nTo: me@ex.com\nSubject: {subject}\nDate: Thu, 24 Sep 2026 10:00:00 -0700\n"
    if msgid:
        hdr += f"Message-ID: {msgid}\n"
    return hdr + extra + "\n" + body + "\n"


@pytest.fixture
def server(monkeypatch):
    s = FakeServer()
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(s))
    return s


def _seed(s: FakeServer) -> None:
    # UIDs 3, 7, 15 → sequence numbers 1, 2, 3. UID 3 exists *and* is a
    # different message than sequence 3 — the classic collision.
    s.add("INBOX", _mail("first"), uid=3)
    s.add("INBOX", _mail("second"), uid=7, flags={"\\Seen"})
    s.add("INBOX", _mail("third"), uid=15)


def test_list_recent_returns_real_uids_flags_and_pages(server):
    _seed(server)
    page = imap_ops.list_recent(_acct(), "INBOX", limit=2)
    assert [m["uid"] for m in page["messages"]] == ["15", "7"]
    assert [m["subject"] for m in page["messages"]] == ["third", "second"]
    assert page["messages"][1]["flags"] == ["\\Seen"]
    assert page["next_cursor"] == "7"
    older = imap_ops.list_recent(_acct(), "INBOX", limit=2, cursor=page["next_cursor"])
    assert [m["uid"] for m in older["messages"]] == ["3"]
    assert older["next_cursor"] is None


def test_read_paths_use_examine_and_never_store(server):
    _seed(server)
    imap_ops.list_recent(_acct(), "INBOX")
    imap_ops.read_email(_acct(), "15", "INBOX")
    imap_ops.search(_acct(), "third", "SUBJECT", "INBOX")
    cmds = server.commands
    assert ("EXAMINE", "INBOX") in cmds
    assert ("SELECT", "INBOX") not in cmds
    assert not any(c[:2] == ("UID", "STORE") for c in cmds)
    assert "\\Seen" not in server.get("INBOX", 15).flags


def test_fetch_parsing_when_flags_follow_the_literal(monkeypatch):
    s = FakeServer(flags_after_literal=True)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(s))
    _seed(s)
    page = imap_ops.list_recent(_acct(), "INBOX", limit=3)
    assert [m["uid"] for m in page["messages"]] == ["15", "7", "3"]
    assert page["messages"][1]["flags"] == ["\\Seen"]


def test_search_non_ascii_and_quotes(server):
    server.add("INBOX", _mail("Reunión semanal"), uid=40)
    server.add("INBOX", _mail('He said "hi"'), uid=41)
    server.add("INBOX", _mail("otro"), uid=42)
    res = imap_ops.search(_acct(), "Reunión", "SUBJECT", "INBOX")["results"]
    assert [m["uid"] for m in res] == ["40"]
    res = imap_ops.search(_acct(), 'said "hi"', "SUBJECT", "INBOX")["results"]
    assert [m["uid"] for m in res] == ["41"]
    sent = [c for c in server.commands if c[:2] == ("UID", "SEARCH") and "CHARSET" in c]
    assert sent and sent[0][-1] == ("literal", "Reunión".encode())


def test_search_falls_back_to_ascii_when_charset_rejected(monkeypatch):
    s = FakeServer(utf8_search=False)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(s))
    s.add("INBOX", _mail("plain subject"), uid=5)
    assert [m["uid"] for m in imap_ops.search(_acct(), "plain", "SUBJECT", "INBOX")["results"]] == ["5"]
    with pytest.raises(RuntimeError, match="UTF-8"):
        imap_ops.search(_acct(), "Reunión", "SUBJECT", "INBOX")


def test_read_email_threading_headers(server):
    server.add("INBOX", _mail("q", msgid="<b@x>", extra=(
        "In-Reply-To: <a@x>\nReferences: <root@x>\n <a@x>\nReply-To: Lists <list@x.com>\n"
    )), uid=9)
    r = imap_ops.read_email(_acct(), "9", "INBOX")
    assert r["message_id"] == "<b@x>"
    assert r["in_reply_to"] == "<a@x>"
    assert r["references"] == "<root@x> <a@x>"
    assert r["reply_to"] == "Lists <list@x.com>"


def test_single_part_html_is_body_html(server):
    server.add("INBOX", "From: a@x.com\nSubject: h\nContent-Type: text/html; charset=utf-8\n\n<p>hola</p>\n", uid=4)
    r = imap_ops.read_email(_acct(), "4", "INBOX")
    assert r["body_html"].strip() == "<p>hola</p>"
    assert r["body_text"] == ""


def test_move_targets_the_uid_not_the_sequence_number(server):
    _seed(server)
    server.add_folder("INBOX.Archivo", uidnext=100)
    r = imap_ops.move_message(_acct(), "3", "INBOX", "INBOX.Archivo")
    assert r["method"] == "MOVE"
    assert r["new_uid"] == "100"
    assert r["new_uidvalidity"] == str(server.folders["INBOX.Archivo"].uidvalidity)
    assert server.uids("INBOX") == [7, 15]
    moved = server.get("INBOX.Archivo", 100)
    assert b"Subject: first" in moved.raw


def test_move_fallback_expunges_only_that_message(monkeypatch):
    s = FakeServer(supports_move=False)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(s))
    _seed(s)
    s.get("INBOX", 15).flags.add("\\Deleted")  # flagged by another client
    s.add_folder("INBOX.Archivo")
    r = imap_ops.move_message(_acct(), "7", "INBOX", "INBOX.Archivo")
    assert r["method"] == "COPY+EXPUNGE"
    assert s.uids("INBOX") == [3, 15]  # UID EXPUNGE left UID 15 alone


def _change_mail(action):
    if action == "move":
        return imap_ops.move_message(_acct(), "7", "INBOX", "Trash")
    return imap_ops.delete_message(_acct(), "7", permanent=action == "permanent",
                                   trash_folder="Trash")


def _mock_mailbox(monkeypatch, *, move=False, uidplus=True):
    server = FakeServer(supports_move=move, uidplus=uidplus)
    _seed(server)
    server.get("INBOX", 15).flags.add("\\Deleted")
    server.add_folder("Trash")
    connection = FakeIMAP(server)
    connection.uid = Mock(wraps=connection.uid)
    connection.expunge = Mock()
    monkeypatch.setattr(imap_ops, "_connect", lambda a: connection)
    return server, connection


@pytest.mark.parametrize("action", ["move", "trash", "permanent"])
def test_uidplus_required_before_mutating_mailbox(monkeypatch, action):
    server, conn = _mock_mailbox(monkeypatch, uidplus=False)
    with pytest.raises(ToolError, match="UIDPLUS") as err:
        _change_mail(action)
    assert err.value.code == "uidplus_required"
    assert server.uids("INBOX") == [3, 7, 15]
    assert server.get("INBOX", 7).flags == {"\\Seen"}
    assert server.uids("Trash") == []
    assert not any(call.args[0] in {"MOVE", "COPY", "STORE", "EXPUNGE"}
                   for call in conn.uid.call_args_list)
    conn.expunge.assert_not_called()


@pytest.mark.parametrize("action", ["move", "trash"])
def test_native_move_does_not_require_uidplus(monkeypatch, action):
    server, conn = _mock_mailbox(monkeypatch, move=True, uidplus=False)
    _change_mail(action)
    assert server.uids("INBOX") == [3, 15]
    assert server.get("INBOX", 15).flags == {"\\Deleted"}
    assert len(server.uids("Trash")) == 1
    assert [c.args[0] for c in conn.uid.call_args_list if c.args[0] != "SEARCH"] == ["MOVE"]
    conn.expunge.assert_not_called()


@pytest.mark.parametrize("action", ["move", "trash", "permanent"])
def test_cleanup_keeps_unrelated_marked_uid(monkeypatch, action):
    server, conn = _mock_mailbox(monkeypatch)
    _change_mail(action)
    assert server.uids("INBOX") == [3, 15]
    assert server.get("INBOX", 15).flags == {"\\Deleted"}
    assert len(server.uids("Trash")) == (action != "permanent")
    assert conn.uid.call_args.args == ("EXPUNGE", "7")
    conn.expunge.assert_not_called()


@pytest.mark.parametrize(("command", "move", "action", "expected"), [
    ("MOVE", True, "move", ["MOVE"]),
    ("STORE", False, "trash", ["COPY", "STORE"]),
    ("EXPUNGE", False, "permanent", ["STORE", "EXPUNGE"]),
])
@pytest.mark.parametrize("abort", [False, True])
def test_mutation_failure_is_not_retried(monkeypatch, command, move, action, expected, abort):
    _, conn = _mock_mailbox(monkeypatch, move=move)
    failure = imaplib.IMAP4.abort("connection lost")

    def respond(verb, *args):
        if verb == command:
            if abort:
                raise failure
            return "NO", [b"requested operation denied"]
        return FakeIMAP.uid(conn, verb, *args)

    conn.uid.side_effect = respond
    if abort:
        with pytest.raises(imaplib.IMAP4.abort) as err:
            _change_mail(action)
        assert err.value is failure
    else:
        with pytest.raises(RuntimeError, match="requested operation denied"):
            _change_mail(action)
    assert [c.args[0] for c in conn.uid.call_args_list if c.args[0] != "SEARCH"] == expected
    conn.expunge.assert_not_called()


@pytest.mark.parametrize("verify_only", [False, True])
@pytest.mark.parametrize("verify_error", [None, "untrusted issuer", "hostname mismatch"])
def test_imap_tls_verifies_before_login(monkeypatch, verify_only, verify_error):
    account = _acct(imap_host="mail.example.test")
    session = Mock()
    failure = ssl.SSLCertVerificationError(1, verify_error) if verify_error else None

    def connect(host, port, *, ssl_context, timeout):
        assert (host, port) == (account.imap_host, account.imap_port)
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname is True
        if failure:
            raise failure
        return session

    constructor = Mock(side_effect=connect)
    monkeypatch.setattr(imap_ops.imaplib, "IMAP4_SSL", constructor)
    if not failure:
        if verify_only:
            passthrough._default_verify(account)
            session.logout.assert_called_once()
        else:
            assert imap_ops._connect(account) is session
        session.login.assert_called_once_with(account.user, account.password)
    else:
        with pytest.raises(passthrough.UpstreamUnavailable if verify_only
                           else ssl.SSLCertVerificationError) as err:
            (passthrough._default_verify if verify_only else imap_ops._connect)(account)
        assert (err.value.__cause__ if verify_only else err.value) is failure
        session.login.assert_not_called()
    constructor.assert_called_once()


def test_move_to_missing_folder_is_folder_not_found(server):
    _seed(server)
    with pytest.raises(FolderNotFound):
        imap_ops.move_message(_acct(), "7", "INBOX", "INBOX.Nope")
    assert server.uids("INBOX") == [3, 7, 15]


def test_missing_uid_is_message_not_found(server):
    _seed(server)
    server.add_folder("INBOX.Archivo")
    with pytest.raises(MessageNotFound):
        imap_ops.move_message(_acct(), "2", "INBOX", "INBOX.Archivo")  # seq 2 exists, UID 2 doesn't


@pytest.mark.parametrize("bad", ["1:*", "1,2", "*", "0", "abc", "-1", " 7 7"])
def test_uid_ranges_and_garbage_are_rejected(server, bad):
    _seed(server)
    with pytest.raises(InvalidUid):
        imap_ops.delete_message(_acct(), bad, "INBOX", permanent=True)
    assert server.uids("INBOX") == [3, 7, 15]


def test_soft_delete_uses_special_use_trash(server):
    _seed(server)
    server.add_folder("INBOX.Papelera", special="\\Trash")
    r = imap_ops.delete_message(_acct(), "7", "INBOX")
    assert r["permanently_deleted"] is False
    assert r["moved_to"] == "INBOX.Papelera"
    assert server.uids("INBOX") == [3, 15]
    assert len(server.folders["INBOX.Papelera"].messages) == 1


def test_soft_delete_prefers_account_trash(server):
    _seed(server)
    server.add_folder("INBOX.Trash", special="\\Trash")
    server.add_folder("Borrados")
    r = imap_ops.delete_message(_acct(trash_folder="Borrados"), "7", "INBOX")
    assert r["moved_to"] == "Borrados"


def test_soft_delete_without_trash_never_hard_deletes(server):
    _seed(server)
    with pytest.raises(TrashNotFound):
        imap_ops.delete_message(_acct(), "7", "INBOX")
    with pytest.raises(FolderNotFound):
        imap_ops.delete_message(_acct(), "7", "INBOX", trash_folder="INBOX.Nope")
    assert server.uids("INBOX") == [3, 7, 15]


def test_permanent_delete_removes_only_that_uid(server):
    _seed(server)
    server.get("INBOX", 3).flags.add("\\Deleted")
    r = imap_ops.delete_message(_acct(), "15", "INBOX", permanent=True)
    assert r["permanently_deleted"] is True
    assert server.uids("INBOX") == [3, 7]


def test_flags_roundtrip(server):
    _seed(server)
    r = imap_ops.star(_acct(), "3", "INBOX")
    assert "\\Flagged" in r["flags_after"]
    r = imap_ops.mark_unread(_acct(), "7", "INBOX")
    assert "\\Seen" not in r["flags_after"]
    assert server.get("INBOX", 15).flags == set()


def test_get_thread_finds_ancestors_and_replies(server):
    server.add("INBOX", _mail("Reunión semanal", msgid="<a@x>"), uid=20)
    server.add("INBOX", _mail("Re: Reunión semanal", msgid="<b@x>",
                              extra="In-Reply-To: <a@x>\nReferences: <a@x>\n"), uid=21)
    server.add("INBOX", _mail("Re: Re: Reunión semanal", msgid="<c@x>",
                              extra="In-Reply-To: <b@x>\nReferences: <a@x> <b@x>\n"), uid=25)
    server.add("INBOX", _mail("otra cosa", msgid="<z@x>"), uid=30)
    for start in ("20", "21", "25"):
        t = imap_ops.get_thread(_acct(), start, "INBOX")
        assert [m["uid"] for m in t["messages"]] == ["20", "21", "25"], start


def test_store_refused_by_server_is_an_error(server):
    _seed(server)
    server.refuse_store = True
    for op in (imap_ops.mark_read, imap_ops.mark_unread, imap_ops.star, imap_ops.unstar):
        with pytest.raises(ToolError) as ei:
            op(_acct(), "7", "INBOX")
        assert ei.value.code == "store_failed"
    assert server.get("INBOX", 7).flags == {"\\Seen"}


def test_flag_change_on_a_message_expunged_meanwhile_is_not_ok(server, monkeypatch):
    _seed(server)
    store = FakeIMAP._uid_store

    def expunged_first(self, args, literal):  # another client expunges it after our check
        self.selected.messages = [m for m in self.selected.messages if m.uid != 7]
        return store(self, args, literal)  # UID STORE on a missing UID answers OK

    monkeypatch.setattr(FakeIMAP, "_uid_store", expunged_first)
    with pytest.raises(MessageNotFound):
        imap_ops.mark_unread(_acct(), "7", "INBOX")


def test_refused_flags_check_is_an_error(server, monkeypatch):
    _seed(server)
    fetch = FakeIMAP._uid_fetch

    def refuse_flags(self, args, literal):
        if args[1].upper() == "(UID FLAGS)":
            return "NO", [b"Server unavailable"]
        return fetch(self, args, literal)

    monkeypatch.setattr(FakeIMAP, "_uid_fetch", refuse_flags)
    with pytest.raises(ToolError) as ei:
        imap_ops.star(_acct(), "7", "INBOX")
    assert ei.value.code == "flags_unconfirmed"


def test_get_thread_limit_keeps_the_requested_message(server):
    server.add("INBOX", _mail("t", msgid="<m1@x>"), uid=1)
    for n in range(2, 9):  # a chain of 8 replies, each to the one before
        server.add("INBOX", _mail("Re: t", msgid=f"<m{n}@x>",
                                  extra=f"In-Reply-To: <m{n - 1}@x>\nReferences: <m{n - 1}@x>\n"),
                   uid=n)
    for start, want in (("8", ["6", "7", "8"]), ("1", ["1", "2", "3"]), ("5", ["4", "5", "6"])):
        t = imap_ops.get_thread(_acct(), start, "INBOX", limit=3)
        assert [m["uid"] for m in t["messages"]] == want, start


def test_folded_headers_come_back_on_one_line(server):
    server.add("INBOX", (
        "From: Ana <ana@x.com>\nTo: me@ex.com,\n bob@x.com\n"
        "Subject: Quarterly report for the regional\n sales team\n\nhi\n"
    ), uid=4)
    msg = imap_ops.read_email(_acct(), "4", "INBOX")
    assert msg["subject"] == "Quarterly report for the regional sales team"
    assert msg["to"] == "me@ex.com, bob@x.com"
    [summary] = imap_ops.list_recent(_acct(), "INBOX")["messages"]
    assert summary["subject"] == msg["subject"]


def test_encoded_word_cannot_smuggle_a_line_break(server):
    server.add("INBOX", "From: a@x.com\nSubject: =?utf-8?q?one=0D=0Atwo?=\n\nhi\n", uid=4)
    assert imap_ops.read_email(_acct(), "4", "INBOX")["subject"] == "one two"


def test_trash_detection_by_common_name(server):
    _seed(server)
    server.add_folder("INBOX.Trash")  # no SPECIAL-USE flag
    r = imap_ops.delete_message(_acct(), "3", "INBOX")
    assert r["moved_to"] == "INBOX.Trash"


# ── unread_only / since ────────────────────────────────────────────────

from datetime import datetime, timedelta, timezone  # noqa: E402

from cpanel_mail_mcp.errors import InvalidSince  # noqa: E402

TZ = timezone(timedelta(hours=-7))


def _seed_dated(s: FakeServer) -> None:
    s.add("INBOX", _mail("old read"), uid=10, flags={"\\Seen"}, received=datetime(2026, 9, 20, 9, 0, tzinfo=TZ))
    s.add("INBOX", _mail("old unread"), uid=11, received=datetime(2026, 9, 21, 9, 0, tzinfo=TZ))
    s.add("INBOX", _mail("today early"), uid=12, received=datetime(2026, 9, 24, 7, 0, tzinfo=TZ))
    s.add("INBOX", _mail("today late read"), uid=13, flags={"\\Seen"}, received=datetime(2026, 9, 24, 15, 30, tzinfo=TZ))
    s.add("INBOX", _mail("today late unread"), uid=14, received=datetime(2026, 9, 24, 16, 0, tzinfo=TZ))


def test_unread_only(server):
    _seed_dated(server)
    msgs = imap_ops.list_recent(_acct(), "INBOX", unread_only=True)["messages"]
    assert [m["uid"] for m in msgs] == ["14", "12", "11"]


def test_since_is_exact_to_the_minute_and_reports_received_at(server):
    _seed_dated(server)
    res = imap_ops.list_recent(_acct(), "INBOX", since="2026-09-24T15:00:00-07:00")
    assert [m["uid"] for m in res["messages"]] == ["14", "13"]
    assert res["messages"][0]["received_at"] == "2026-09-24T16:00:00-07:00"
    assert res["next_cursor"] is None


def test_since_date_only_and_combined_with_unread(server):
    _seed_dated(server)
    res = imap_ops.list_recent(_acct(), "INBOX", since="2026-09-24T00:00:00-07:00", unread_only=True)
    assert [m["uid"] for m in res["messages"]] == ["14", "12"]


def test_since_relative(server):
    now = datetime.now(timezone.utc)
    server.add("INBOX", _mail("fresh"), uid=30, received=now - timedelta(minutes=5))
    server.add("INBOX", _mail("stale"), uid=29, received=now - timedelta(hours=3))
    assert [m["uid"] for m in imap_ops.list_recent(_acct(), "INBOX", since="1h")["messages"]] == ["30"]
    assert [m["uid"] for m in imap_ops.list_recent(_acct(), "INBOX", since="1d")["messages"]] == ["30", "29"]


def test_since_on_search(server):
    _seed_dated(server)
    res = imap_ops.search(_acct(), "today", "SUBJECT", "INBOX", since="2026-09-24T15:00:00-07:00",
                          unread_only=True)["results"]
    assert [m["uid"] for m in res] == ["14"]


@pytest.mark.parametrize("bad", ["yesterday", "2026-13-01", "5y", ""])
def test_invalid_since(server, bad):
    if not bad:
        return  # empty = no filter
    with pytest.raises(InvalidSince):
        imap_ops.list_recent(_acct(), "INBOX", since=bad)


def test_internaldate_parsing_is_locale_independent():
    d = imap_ops._parse_internaldate(" 4-Sep-2026 08:05:09 -0700")
    assert d.isoformat() == "2026-09-04T08:05:09-07:00"
    assert imap_ops._parse_internaldate("garbage") is None


def _seed_moved_in(s: FakeServer) -> None:
    """UID order ≠ arrival order: UID 20 was moved in after 13 and 14 arrived,
    keeping its earlier INTERNALDATE (before `since`, inside the widened SEARCH)."""
    _seed_dated(s)
    s.add("INBOX", _mail("today moved in"), uid=20, received=datetime(2026, 9, 24, 8, 0, tzinfo=TZ))


def test_since_checks_dates_before_applying_limit(server):
    _seed_moved_in(server)
    res = imap_ops.list_recent(_acct(), "INBOX", limit=2, since="2026-09-24T15:00:00-07:00")
    assert [m["uid"] for m in res["messages"]] == ["14", "13"]
    assert res["next_cursor"] is None


def test_since_pagination_continues_past_a_moved_in_message(server):
    _seed_moved_in(server)
    first = imap_ops.list_recent(_acct(), "INBOX", limit=1, since="2026-09-24T15:00:00-07:00")
    assert [m["uid"] for m in first["messages"]] == ["14"]
    assert first["next_cursor"] == "14"
    rest = imap_ops.list_recent(_acct(), "INBOX", limit=1, since="2026-09-24T15:00:00-07:00",
                                cursor=first["next_cursor"])
    assert [m["uid"] for m in rest["messages"]] == ["13"]
    assert rest["next_cursor"] is None


def test_search_since_checks_dates_before_applying_limit(server):
    _seed_moved_in(server)
    res = imap_ops.search(_acct(), "today", "SUBJECT", "INBOX", limit=2,
                          since="2026-09-24T15:00:00-07:00")["results"]
    assert [m["uid"] for m in res] == ["14", "13"]


# ── delete_folder ──────────────────────────────────────────────────────


def test_delete_folder_refuses_a_folder_with_messages(server):
    server.add_folder("INBOX.Archive")
    server.add("INBOX.Archive", _mail("keep me"), uid=4)
    with pytest.raises(ToolError) as ei:
        imap_ops.delete_folder(_acct(), "INBOX.Archive")
    assert ei.value.code == "folder_not_empty" and "1 message" in ei.value.error
    assert server.uids("INBOX.Archive") == [4]
    assert not any(c[0] == "DELETE" for c in server.commands)


def test_delete_folder_deletes_an_empty_folder(server):
    server.add_folder("INBOX.Old")
    r = imap_ops.delete_folder(_acct(), "INBOX.Old")
    assert r["ok"] and "INBOX.Old" not in server.folders


def test_delete_folder_missing_is_folder_not_found(server):
    with pytest.raises(FolderNotFound):
        imap_ops.delete_folder(_acct(), "INBOX.Nope")


@pytest.mark.parametrize("folder, data, expected", [
    ("INBOX.Old", [b'"INBOX.Old" (MESSAGES 7)'], 7),
    ("INBOX.Old", [b"INBOX.Old (MESSAGES 7)"], 7),                   # atom name
    ("MESSAGES 0", [b'"MESSAGES 0" (messages 7)'], 7),               # lowercase attribute
    ("Foo (MESSAGES 0)", [b'"Foo (MESSAGES 0)" (Messages 5)'], 5),
    ('Say "hi"', [b'"Say \\"hi\\"" (MESSAGES 2)'], 2),             # escaped quotes
    ("MESSAGES 0", [(b"{10}", b"MESSAGES 0"), b" (messages 3)"], 3),  # name as a literal
    ("INBOX.Old", [b'"INBOX.Old" (UIDNEXT 9 MESSAGES 0)'], 0),
    ("INBOX", [b'"inbox" (MESSAGES 0)'], 0),                         # INBOX ignores case
    ("Envíos", [b'"Env&AO0-os" (MESSAGES 1)'], 1),                   # modified UTF-7
])
def test_message_count_reads_a_well_formed_reply(folder, data, expected):
    m = Mock()
    m.status.return_value = ("OK", data)
    assert imap_ops._message_count(m, folder, "x") == expected


@pytest.mark.parametrize("data", [
    [None],                                                        # no STATUS reply
    [b'"INBOX.Old"'],                                              # no attribute list
    [b'"INBOX.Old" ()'],                                           # empty attribute list
    [b'"INBOX.Old" (MESSAGES 0 MESSAGES 4)'],                      # MESSAGES twice
    [b'"INBOX.Old" (messages 0 MESSAGES 4)'],                      # twice, mixed case
    [b'"INBOX.Old" (MESSAGES)'],                                   # no value
    [b'"INBOX.Old" (MESSAGES many)'],                              # not a number
    [b'"INBOX.Old" (UIDNEXT 9)'],                                  # no MESSAGES
    [b'"INBOX.Old" (MESSAGES 0)', b'"INBOX.Old" (MESSAGES 4)'],    # two replies
    [b'"INBOX.Other" (MESSAGES 0)'],                               # another folder
    [b'"inbox.old" (MESSAGES 0)'],                                 # only INBOX ignores case
    [b'"INBOX.Old" (MESSAGES 4) (MESSAGES 0)'],                    # two attribute lists
    [b'"INBOX.Old" (MESSAGES 0) junk'],                            # trailing junk
    [b'"INBOX.Old"(MESSAGES 0)'],                                  # no SP before "("
    [(b"{9}", b"INBOX.Old"), b" (MESSAGES 4) (MESSAGES 0)"],       # literal, two lists
    [(b"{9}", b"INBOX.Oth"), b" (MESSAGES 0)"],                    # literal, another folder
    [(b"{12}", b"INBOX.Old"), b" (MESSAGES 0)"],                   # literal size mismatch
    [(b"{9}", b"INBOX.Old"), b" (MESSAGES 0)", b'"x" (MESSAGES 0)'],  # extra reply
])
def test_message_count_rejects_odd_replies(data):
    m = Mock()
    m.status.return_value = ("OK", data)
    with pytest.raises(ToolError) as ei:
        imap_ops._message_count(m, "INBOX.Old", "x")
    assert ei.value.code == "status_unreadable"


@pytest.mark.parametrize("reply", [
    b'"INBOX.Other" (MESSAGES 0)',
    b'"INBOX.Old" (MESSAGES 4) (MESSAGES 0)',
])
def test_delete_folder_keeps_mail_on_a_misleading_status(server, monkeypatch, reply):
    server.add_folder("INBOX.Old")
    server.add("INBOX.Old", _mail("keep me"), uid=4)
    monkeypatch.setattr(FakeIMAP, "status", lambda self, mailbox, names: ("OK", [reply]))
    with pytest.raises(ToolError):
        imap_ops.delete_folder(_acct(), "INBOX.Old")
    assert server.uids("INBOX.Old") == [4]
    assert not any(c[0] == "DELETE" for c in server.commands)


def test_delete_folder_keeps_mail_when_name_mimics_an_empty_count(server, monkeypatch):
    server.add_folder("MESSAGES 0")
    server.add("MESSAGES 0", _mail("keep me"), uid=4)
    monkeypatch.setattr(FakeIMAP, "status",
                        lambda self, mailbox, names: ("OK", [b'"MESSAGES 0" (messages 1)']))
    with pytest.raises(ToolError) as ei:
        imap_ops.delete_folder(_acct(), "MESSAGES 0")
    assert ei.value.code == "folder_not_empty"
    assert server.uids("MESSAGES 0") == [4]


def test_delete_folder_with_an_unreadable_status_deletes_nothing(server, monkeypatch):
    server.add_folder("INBOX.Old")
    monkeypatch.setattr(FakeIMAP, "status", lambda self, mailbox, names: ("OK", [None]))
    with pytest.raises(ToolError):
        imap_ops.delete_folder(_acct(), "INBOX.Old")
    assert "INBOX.Old" in server.folders
    assert not any(c[0] == "DELETE" for c in server.commands)


# ── UIDVALIDITY ────────────────────────────────────────────────────────

from cpanel_mail_mcp.errors import UidValidityChanged  # noqa: E402


def _recreate(server, name: str) -> None:
    """Delete and create the folder again: same name, new UIDVALIDITY, UIDs from 1."""
    del server.folders[name]
    server.add_folder(name)


def test_calls_that_hand_out_uids_return_uidvalidity(server):
    _seed(server)
    want = str(server.folders["INBOX"].uidvalidity)
    assert imap_ops.list_recent(_acct(), "INBOX")["uidvalidity"] == want
    assert imap_ops.search(_acct(), "third", "SUBJECT", "INBOX")["uidvalidity"] == want
    assert imap_ops.read_email(_acct(), "3", "INBOX")["uidvalidity"] == want
    assert imap_ops.get_thread(_acct(), "3", "INBOX")["uidvalidity"] == want


def test_old_uid_after_folder_recreated_is_refused(server):
    server.add_folder("Archive")
    server.add_folder("INBOX.Trash", special="\\Trash")
    server.add("Archive", _mail("old"), uid=1)
    imap_ops.list_recent(_acct(), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("someone else's"), uid=1, flags={"\\Seen"})  # same UID, other mail

    for op in (
        lambda: imap_ops.read_email(_acct(), "1", "Archive"),
        lambda: imap_ops.download_attachments(_acct(), "1", "Archive"),
        lambda: imap_ops.get_thread(_acct(), "1", "Archive"),
        lambda: imap_ops.mark_unread(_acct(), "1", "Archive"),
        lambda: imap_ops.star(_acct(), "1", "Archive"),
        lambda: imap_ops.copy_message(_acct(), "1", "Archive", "INBOX"),
        lambda: imap_ops.move_message(_acct(), "1", "Archive", "INBOX"),
        lambda: imap_ops.delete_message(_acct(), "1", "Archive"),
        lambda: imap_ops.delete_message(_acct(), "1", "Archive", permanent=True),
    ):
        with pytest.raises(UidValidityChanged) as ei:
            op()
        assert ei.value.code == "uidvalidity_changed"
    assert server.uids("Archive") == [1] and server.get("Archive", 1).flags == {"\\Seen"}
    assert server.uids("INBOX") == [] and server.uids("INBOX.Trash") == []

    imap_ops.list_recent(_acct(), "Archive")  # fresh UIDs: acting on them works again
    imap_ops.mark_unread(_acct(), "1", "Archive")
    assert server.get("Archive", 1).flags == set()


def test_uidvalidity_passed_by_the_caller_is_checked(server):
    _seed(server)
    current = str(server.folders["INBOX"].uidvalidity)
    with pytest.raises(UidValidityChanged):  # nothing remembered: the caller's value decides
        imap_ops.mark_read(_acct(), "3", "INBOX", uidvalidity="7")
    assert server.get("INBOX", 3).flags == set()
    assert "\\Seen" in imap_ops.mark_read(_acct(), "3", "INBOX", uidvalidity=current)["flags_after"]


def test_caller_value_from_a_newer_listing_beats_the_remembered_one(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=1)
    imap_ops.list_recent(_acct(), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("new"), uid=1)
    fresh = str(server.folders["Archive"].uidvalidity)
    assert imap_ops.read_email(_acct(), "1", "Archive", uidvalidity=fresh)["subject"] == "new"


def test_server_without_uidvalidity_cannot_confirm_an_expected_one(server, monkeypatch):
    _seed(server)
    monkeypatch.setattr(imap_ops, "_uidvalidity", lambda m: None)
    assert imap_ops.list_recent(_acct(), "INBOX")["uidvalidity"] is None
    assert imap_ops.read_email(_acct(), "3", "INBOX")["uid"] == "3"  # nothing expected
    with pytest.raises(ToolError) as ei:
        imap_ops.mark_read(_acct(), "3", "INBOX", uidvalidity="7")
    assert ei.value.code == "uidvalidity_unknown"
    assert server.get("INBOX", 3).flags == set()


def test_server_dropping_uidvalidity_cannot_confirm_the_remembered_one(server, monkeypatch):
    _seed(server)
    imap_ops.list_recent(_acct(), "INBOX")
    monkeypatch.setattr(imap_ops, "_uidvalidity", lambda m: None)
    with pytest.raises(ToolError) as ei:
        imap_ops.move_message(_acct(), "3", "INBOX", "INBOX")
    assert ei.value.code == "uidvalidity_unknown"


def test_failed_listing_does_not_vouch_for_old_uids(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=1)
    imap_ops.list_recent(_acct(), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("someone else's"), uid=1)
    server.utf8_search = False  # the next search fails after selecting the folder
    with pytest.raises(RuntimeError):
        imap_ops.search(_acct(), "Reunión", "SUBJECT", "Archive")
    with pytest.raises(UidValidityChanged):  # the caller never got the new UIDs
        imap_ops.move_message(_acct(), "1", "Archive", "INBOX")
    assert server.uids("Archive") == [1] and server.uids("INBOX") == []


def test_a_call_that_passes_uidvalidity_does_not_vouch_for_others(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=1)
    imap_ops.list_recent(_acct(), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("new"), uid=1)
    fresh = str(server.folders["Archive"].uidvalidity)
    imap_ops.read_email(_acct(), "1", "Archive", uidvalidity=fresh)
    imap_ops.get_thread(_acct(), "1", "Archive", uidvalidity=fresh)
    with pytest.raises(UidValidityChanged):  # a UID from the old listing, no value passed
        imap_ops.mark_read(_acct(), "1", "Archive")
    assert server.get("Archive", 1).flags == set()


def test_empty_search_does_not_vouch_for_old_uids(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=7)
    assert [x["uid"] for x in imap_ops.list_recent(_acct(), "Archive")["messages"]] == ["7"]
    _recreate(server, "Archive")
    server.add("Archive", _mail("someone else's"), uid=7)
    assert imap_ops.search(_acct(), "nothing matches", "SUBJECT", "Archive")["results"] == []
    with pytest.raises(UidValidityChanged):
        imap_ops.move_message(_acct(), "7", "Archive", "INBOX")
    assert server.uids("Archive") == [7] and server.uids("INBOX") == []


def test_listing_other_uids_does_not_vouch_for_old_ones(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=7)
    imap_ops.list_recent(_acct(), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("fresh"), uid=2)
    server.add("Archive", _mail("someone else's"), uid=7)
    hits = imap_ops.search(_acct(), "fresh", "SUBJECT", "Archive")["results"]
    assert [x["uid"] for x in hits] == ["2"]
    with pytest.raises(UidValidityChanged):  # 7 came from the old listing
        imap_ops.delete_message(_acct(), "7", "Archive", permanent=True)
    imap_ops.mark_read(_acct(), "2", "Archive")  # 2 came from the new one
    assert server.uids("Archive") == [2, 7] and "\\Seen" in server.get("Archive", 2).flags


def test_uid_read_without_a_listing_is_held_to_that_folder(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("old"), uid=1)
    imap_ops.read_email(_acct(), "1", "Archive")  # UID known from elsewhere
    _recreate(server, "Archive")
    server.add("Archive", _mail("someone else's"), uid=1)
    with pytest.raises(UidValidityChanged):
        imap_ops.star(_acct(), "1", "Archive")


def test_thread_vouches_for_the_uids_it_returns(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("root", msgid="<r@x>"), uid=1)
    server.add("Archive", _mail("Re: root", msgid="<c@x>", extra="In-Reply-To: <r@x>\n"), uid=2)
    uids = [x["uid"] for x in imap_ops.get_thread(_acct(), "1", "Archive")["messages"]]
    assert uids == ["1", "2"]
    _recreate(server, "Archive")
    server.add("Archive", _mail("a"), uid=1)
    server.add("Archive", _mail("someone else's"), uid=2)
    with pytest.raises(UidValidityChanged):
        imap_ops.mark_read(_acct(), "2", "Archive")


def test_flags_reply_without_flags_is_not_ok(server, monkeypatch):
    _seed(server)
    fetch = FakeIMAP._uid_fetch

    def no_flags(self, args, literal):
        if args[1].upper() == "(UID FLAGS)":
            return "OK", [f"2 (UID {args[0]})".encode()]
        return fetch(self, args, literal)

    monkeypatch.setattr(FakeIMAP, "_uid_fetch", no_flags)
    with pytest.raises(ToolError) as ei:
        imap_ops.star(_acct(), "7", "INBOX")
    assert ei.value.code == "flags_unconfirmed"


@pytest.mark.parametrize("op, uid", [(imap_ops.mark_read, "3"), (imap_ops.mark_unread, "7"),
                                     (imap_ops.star, "3"), (imap_ops.unstar, "3")])
def test_store_that_changed_nothing_is_not_ok(server, monkeypatch, op, uid):
    _seed(server)
    server.get("INBOX", 3).flags.add("\\Flagged")
    monkeypatch.setattr(FakeIMAP, "_uid_store", lambda self, args, literal: ("OK", [None]))
    if op is imap_ops.star:
        server.get("INBOX", 3).flags.discard("\\Flagged")
    with pytest.raises(ToolError) as ei:
        op(_acct(), uid, "INBOX")
    assert ei.value.code == "flags_not_applied"


def test_flag_check_ignores_case(server, monkeypatch):
    _seed(server)
    store = FakeIMAP._uid_store

    def upper(self, args, literal):  # a server that reports system flags in capitals
        out = store(self, args, literal)
        for m in self.selected.messages:
            m.flags = {f.upper() for f in m.flags}
        return out

    monkeypatch.setattr(FakeIMAP, "_uid_store", upper)
    assert imap_ops.mark_read(_acct(), "3", "INBOX")["flags_after"] == ["\\SEEN"]


def test_remembered_uidvalidity_is_per_mailbox(server):
    server.add_folder("Archive")
    server.add("Archive", _mail("mine"), uid=1)
    imap_ops.list_recent(_acct(user="other@ex.com"), "Archive")
    _recreate(server, "Archive")
    server.add("Archive", _mail("mine"), uid=1)
    # another mailbox's listing says nothing about this one
    assert imap_ops.read_email(_acct(), "1", "Archive")["subject"] == "mine"


@pytest.mark.parametrize("supports_move", [True, False])
@pytest.mark.parametrize("op", ["copy", "move", "trash"])
def test_new_uid_after_destination_recreated_is_refused(monkeypatch, op, supports_move):
    server = FakeServer(supports_move=supports_move)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    dest = "INBOX.Trash" if op == "trash" else "Archive"
    server.add_folder(dest, special="\\Trash" if op == "trash" else "")
    server.add("INBOX", _mail("mine"), uid=3)
    if op == "copy":
        r = imap_ops.copy_message(_acct(), "3", "INBOX", dest)
    elif op == "move":
        r = imap_ops.move_message(_acct(), "3", "INBOX", dest)
    else:
        r = imap_ops.delete_message(_acct(), "3", "INBOX")
    old = str(server.folders[dest].uidvalidity)
    assert (r["new_uid"], r["new_uidvalidity"]) == ("1", old)

    _recreate(server, dest)
    server.add(dest, _mail("someone else's"), uid=1)  # same UID, other mail
    with pytest.raises(UidValidityChanged):  # the new_uid handed out, no value passed
        imap_ops.delete_message(_acct(), r["new_uid"], dest, permanent=True)
    with pytest.raises(UidValidityChanged):  # and with the value that came with it
        imap_ops.delete_message(_acct(), r["new_uid"], dest, permanent=True,
                                uidvalidity=r["new_uidvalidity"])
    assert server.uids(dest) == [1]
    assert b"someone else's" in server.get(dest, 1).raw


def test_new_uid_is_usable_in_its_destination(server):
    _seed(server)
    server.add_folder("Archive")
    r = imap_ops.move_message(_acct(), "3", "INBOX", "Archive")
    imap_ops.mark_read(_acct(), r["new_uid"], "Archive")
    imap_ops.star(_acct(), r["new_uid"], "Archive", uidvalidity=r["new_uidvalidity"])
    assert server.get("Archive", int(r["new_uid"])).flags == {"\\Seen", "\\Flagged"}


@pytest.mark.parametrize("reply", [None, b"", b"12 3", b"12 3 4:5", b"0 3 4", b"abc 3 4",
                                   b"12 4 1", b"12 3:4 1"])  # last two: not uid 3's reply
def test_unusable_copyuid_claims_nothing(server, monkeypatch, reply):
    _seed(server)
    server.add_folder("Archive")
    _copyuid_reply(monkeypatch, reply)
    r = imap_ops.copy_message(_acct(), "3", "INBOX", "Archive")
    assert (r["new_uid"], r["new_uidvalidity"]) == (None, None)
    assert not any(k[2] == "Archive" for k in imap_ops._uidvalidity_seen)


@pytest.mark.parametrize("op", ["move", "trash"])
def test_move_that_fails_half_way_does_not_vouch_for_its_new_uid(monkeypatch, op):
    server = FakeServer(supports_move=False)  # COPY, then remove the original
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    dest = "INBOX.Trash" if op == "trash" else "Archive"
    server.add_folder(dest, special="\\Trash" if op == "trash" else "")
    server.add(dest, _mail("old"), uid=1)
    imap_ops.list_recent(_acct(), dest)  # UID 1 handed out with the old folder
    _recreate(server, dest)
    server.add("INBOX", _mail("mine"), uid=3)

    remove = imap_ops._remove_uid

    def lost(m, uid):
        raise imaplib.IMAP4.abort("connection lost")

    monkeypatch.setattr(imap_ops, "_remove_uid", lost)
    with pytest.raises(imaplib.IMAP4.abort):
        if op == "move":
            imap_ops.move_message(_acct(), "3", "INBOX", dest)
        else:
            imap_ops.delete_message(_acct(), "3", "INBOX")
    assert server.uids(dest) == [1]  # the copy landed on the old number
    monkeypatch.setattr(imap_ops, "_remove_uid", remove)

    with pytest.raises(UidValidityChanged):  # the old UID 1, no value passed
        imap_ops.delete_message(_acct(), "1", dest, permanent=True)
    assert server.uids(dest) == [1] and server.uids("INBOX") == [3]


def _copyuid_reply(monkeypatch, reply):
    """Make the fake server answer every COPY/MOVE with this COPYUID data."""
    real = FakeIMAP._copy_into

    def odd(self, msgs, dest_name):
        out = real(self, msgs, dest_name)
        self._untagged["COPYUID"] = [reply]
        return out

    monkeypatch.setattr(FakeIMAP, "_copy_into", odd)


@pytest.mark.parametrize("op", ["move", "trash"])
@pytest.mark.parametrize("reply", [b"12 4 1", b"12 3:4 1"])
def test_copy_expunge_keeps_the_original_when_copyuid_names_another_message(
        monkeypatch, op, reply):
    server = FakeServer(supports_move=False)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    dest = "INBOX.Trash" if op == "trash" else "Archive"
    server.add_folder(dest, special="\\Trash" if op == "trash" else "")
    server.add("INBOX", _mail("mine"), uid=3)
    _copyuid_reply(monkeypatch, reply)
    with pytest.raises(ToolError) as ei:
        if op == "move":
            imap_ops.move_message(_acct(), "3", "INBOX", dest)
        else:
            imap_ops.delete_message(_acct(), "3", "INBOX")
    assert ei.value.code == "copyuid_mismatch"
    assert server.uids("INBOX") == [3] and server.get("INBOX", 3).flags == set()
    assert not any(k[2] == dest for k in imap_ops._uidvalidity_seen)


@pytest.mark.parametrize("reply", [None, b"", b"12 3", b"abc 3 4", b"12 3 4:5"])
def test_copy_expunge_goes_on_without_a_usable_copyuid(monkeypatch, reply):
    server = FakeServer(supports_move=False)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    server.add_folder("Archive")
    server.add("INBOX", _mail("mine"), uid=3)
    _copyuid_reply(monkeypatch, reply)
    r = imap_ops.move_message(_acct(), "3", "INBOX", "Archive")
    assert (r["method"], r["new_uid"], r["new_uidvalidity"]) == ("COPY+EXPUNGE", None, None)
    assert server.uids("INBOX") == [] and server.uids("Archive") == [1]


def test_native_move_with_a_contradicting_copyuid_claims_nothing(server, monkeypatch):
    _seed(server)
    server.add_folder("Archive")
    _copyuid_reply(monkeypatch, b"12 4 1")
    r = imap_ops.move_message(_acct(), "3", "INBOX", "Archive")  # the server already moved it
    assert (r["method"], r["new_uid"], r["new_uidvalidity"]) == ("MOVE", None, None)
    assert not any(k[2] == "Archive" for k in imap_ops._uidvalidity_seen)


@pytest.mark.parametrize("src, dst", [("3:3", "1:1"), ("3,3", "1"), ("3,3:3", "1,1:1")])
@pytest.mark.parametrize("supports_move", [True, False])
def test_copyuid_naming_one_uid_as_a_range_is_that_uid(monkeypatch, src, dst, supports_move):
    server = FakeServer(supports_move=supports_move)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    server.add_folder("Archive")
    server.add("INBOX", _mail("mine"), uid=3)
    v = str(server.folders["Archive"].uidvalidity)
    _copyuid_reply(monkeypatch, f"{v} {src} {dst}".encode())
    r = imap_ops.move_message(_acct(), "3", "INBOX", "Archive")
    assert (r["new_uid"], r["new_uidvalidity"]) == ("1", v)
    assert server.uids("INBOX") == [] and server.uids("Archive") == [1]
    _recreate(server, "Archive")
    server.add("Archive", _mail("someone else's"), uid=1)
    with pytest.raises(UidValidityChanged):  # recorded like a plain `1`
        imap_ops.delete_message(_acct(), "1", "Archive", permanent=True)


@pytest.mark.parametrize("reply", [b"12 x 1", b"12 3: 1", b"12 3:4:5 1", b"12 ,3 1"])
def test_copyuid_with_an_unreadable_source_keeps_the_original(monkeypatch, reply):
    server = FakeServer(supports_move=False)
    monkeypatch.setattr(imap_ops, "_connect", lambda a: FakeIMAP(server))
    server.add_folder("Archive")
    server.add("INBOX", _mail("mine"), uid=3)
    _copyuid_reply(monkeypatch, reply)
    with pytest.raises(ToolError) as ei:
        imap_ops.move_message(_acct(), "3", "INBOX", "Archive")
    assert ei.value.code == "copyuid_mismatch"
    assert server.uids("INBOX") == [3]
