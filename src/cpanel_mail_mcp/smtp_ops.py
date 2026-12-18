"""SMTP send with attachments and calendar invites. Returns the raw bytes
so callers can APPEND them to Sent via IMAP."""
from __future__ import annotations

import base64
import mimetypes
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from pathlib import Path

from .accounts import Account
from .errors import AttachmentPathNotAllowed, AttachmentTooLarge
from .ics import build_ics

# Attachments by server-side `path`. In stdio mode the caller *is* the local
# user, so any readable path is fine. In HTTP mode the caller is remote and
# must never read the server's files (e.g. users.json with everyone's
# passwords): `serve()` disables paths unless MCP_ATTACHMENT_DIR confines them.
_path_attachments_enabled = True
_path_attachments_root: Path | None = None


def configure_path_attachments(enabled: bool, root: str | None = None) -> None:
    global _path_attachments_enabled, _path_attachments_root
    _path_attachments_enabled = enabled
    _path_attachments_root = Path(root).expanduser().resolve() if root else None


def _attachment_path(raw: object) -> Path:
    p = Path(str(raw)).expanduser()
    if not _path_attachments_enabled:
        raise AttachmentPathNotAllowed(str(raw), None)
    if _path_attachments_root is not None:
        resolved = p.resolve()
        if not resolved.is_relative_to(_path_attachments_root):
            raise AttachmentPathNotAllowed(str(raw), str(_path_attachments_root))
        return resolved
    return p


def _attachment_limit_bytes() -> int:
    try:
        mb = int(os.environ.get("MCP_MAX_ATTACHMENT_MB", "25"))
    except ValueError:
        mb = 25
    return max(1, mb) * 1024 * 1024


def _connect(a: Account) -> smtplib.SMTP | smtplib.SMTP_SSL:
    ctx = ssl.create_default_context()
    if a.smtp_port == 465:
        s: smtplib.SMTP | smtplib.SMTP_SSL = smtplib.SMTP_SSL(
            a.smtp_host, a.smtp_port, context=ctx, timeout=30
        )
    else:
        s = smtplib.SMTP(a.smtp_host, a.smtp_port, timeout=30)
        s.ehlo()
        s.starttls(context=ctx)
        s.ehlo()
    s.login(a.user, a.password)
    return s


def _attach(msg: EmailMessage, att: dict) -> None:
    name = att.get("name") or att.get("filename")
    if "path" in att:
        p = _attachment_path(att["path"])
        if not p.is_file():
            raise ValueError(f"attachment path not found: {p}")
        data = p.read_bytes()
        name = name or p.name
    elif "content_base64" in att:
        data = base64.b64decode(att["content_base64"])
    elif "content" in att:
        raw = att["content"]
        data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    else:
        raise ValueError("attachment needs one of: 'path', 'content_base64', 'content'")
    if not name:
        raise ValueError("attachment missing 'name'")
    mime = att.get("mime") or att.get("mime_type")
    if not mime:
        guess, _ = mimetypes.guess_type(name)
        mime = guess or "application/octet-stream"
    maintype, _, subtype = mime.partition("/")
    msg.add_attachment(
        data,
        maintype=maintype or "application",
        subtype=subtype or "octet-stream",
        filename=name,
    )


def _from_header(a: Account) -> str:
    return formataddr((a.from_name, a.user)) if a.from_name else a.user


def _recipients(to: str, cc: str | None, bcc: str | None) -> list[str]:
    """Bare addresses for RCPT TO. Parses RFC 5322 lists, so display names
    with commas (`"Doe, John" <j@x.com>`) stay one recipient."""
    fields = [f for f in (to, cc, bcc) if f]
    out: list[str] = []
    for _, addr in getaddresses(fields):
        addr = addr.strip()
        if addr and "@" in addr and addr.lower() not in {x.lower() for x in out}:
            out.append(addr)
    return out


def build_message(
    a: Account,
    to: str,
    subject: str,
    text: str | None,
    html: str | None,
    cc: str | None = None,
    bcc: str | None = None,
    reply_to: str | None = None,
    attachments: list[dict] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["Message-ID"] = make_msgid(domain=a.smtp_host or "localhost")
    msg["Date"] = formatdate(localtime=True)
    msg["From"] = _from_header(a)
    if to:
        msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    if reply_to:
        msg["Reply-To"] = reply_to
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg["Subject"] = subject or ""
    if html and text:
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
    elif html:
        msg.set_content("This message requires an HTML-capable client.")
        msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(text or "")
    _enforce_attachment_limit(attachments or [])
    for att in attachments or []:
        _attach(msg, att)
    return msg


def _enforce_attachment_limit(attachments: list[dict]) -> None:
    limit = _attachment_limit_bytes()
    total = 0
    for att in attachments:
        if "path" in att:
            p = _attachment_path(att["path"])
            if p.is_file():
                total += p.stat().st_size
        elif "content_base64" in att:
            # base64 is ~4/3 the size of decoded bytes
            total += (len(att["content_base64"]) * 3) // 4
        elif "content" in att:
            raw = att["content"]
            total += len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
    if total > limit:
        raise AttachmentTooLarge(total, limit)


def _smtp_reply(code: int, resp: bytes | str) -> str:
    text = resp.decode(errors="replace") if isinstance(resp, bytes) else str(resp)
    return f"{code} {text}".strip()


def _submit(a: Account, msg: EmailMessage, recipients: list[str]) -> dict:
    """Hand `msg` to the SMTP server. A server that refuses only some RCPT TO
    still takes the message for the rest: smtplib returns those refusals
    instead of raising (it raises only when every recipient is refused), so
    they are reported, not counted as delivered."""
    with _connect(a) as s:
        refused = s.send_message(msg, to_addrs=recipients) or {}
    return {
        "ok": True,
        "recipients": [r for r in recipients if r not in refused],
        "refused_recipients": {r: _smtp_reply(*reply) for r, reply in refused.items()},
        "message_id": msg["Message-ID"],
        "raw": msg.as_bytes(),
    }


def send(
    a: Account,
    to: str,
    subject: str = "",
    text: str | None = None,
    html: str | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    reply_to: str | None = None,
    attachments: list[dict] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> dict:
    msg = build_message(
        a, to, subject, text, html, cc, bcc, reply_to, attachments,
        in_reply_to=in_reply_to, references=references,
    )
    return _submit(a, msg, _recipients(to, cc, bcc))



def send_invite(
    a: Account,
    to: str,
    subject: str,
    start: str,
    end: str,
    description: str = "",
    location: str = "",
    organizer: str | None = None,
    attendees: list[str] | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    text: str | None = None,
    html: str | None = None,
    timezone: str | None = None,
) -> dict:
    ics = build_ics(
        subject=subject,
        start=start,
        end=end,
        description=description,
        location=location,
        organizer=organizer or _from_header(a),
        attendees=attendees or [x for x in (to,) if x],
        tz=timezone,
    )

    msg = EmailMessage()
    msg["Message-ID"] = make_msgid(domain=a.smtp_host or "localhost")
    msg["Date"] = formatdate(localtime=True)
    msg["From"] = _from_header(a)
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject

    plain = text or (
        f"{subject}\n\nWhen: {start} — {end}\n"
        + (f"Where: {location}\n" if location else "")
        + (f"\n{description}" if description else "")
    )
    msg.set_content(plain)
    if html:
        msg.add_alternative(html, subtype="html")
    msg.add_alternative(ics, subtype="calendar")
    for part in msg.iter_parts():
        if part.get_content_type() == "text/calendar":
            part.set_param("method", "REQUEST")
            part.set_param("charset", "UTF-8")
            part.set_param("name", "invite.ics")
            break
    msg.add_attachment(
        ics.encode("utf-8"),
        maintype="application",
        subtype="ics",
        filename="invite.ics",
    )

    return _submit(a, msg, _recipients(to, cc, bcc))
