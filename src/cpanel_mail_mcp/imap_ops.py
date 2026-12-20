"""IMAP operations: folder + message CRUD.

Every message identifier exposed to callers is a real IMAP **UID** (stable
across sessions), never a sequence number: all message commands go through
`UID SEARCH/FETCH/STORE/COPY/MOVE/EXPUNGE`. Read-only operations select the
folder with EXAMINE so they can never change flags.

A UID only means the same message while the folder's UIDVALIDITY stays the
same; a folder deleted and created again starts over. Calls that hand out
UIDs return the UIDVALIDITY and remember it; calls that take a UID refuse
to act when it changed, against the value the caller passes or, without
one, the value last handed out for that folder.
"""
from __future__ import annotations

import base64
import email
import imaplib
import os
import re
import ssl
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from typing import Iterator

from . import utf7
from .accounts import Account
from .errors import (
    FolderNotFound,
    InvalidField,
    InvalidSince,
    InvalidUid,
    MessageNotFound,
    ToolError,
    TrashNotFound,
    UidValidityChanged,
    UidValidityUnknown,
)

_LIST_RE = re.compile(
    r'^\(([^)]*)\)\s+(?:"([^"]*)"|(\S+))\s+(?:"((?:[^"\\]|\\.)*)"|(\S+))\s*$'
)
_UID_RE = re.compile(rb"\bUID (\d+)")
_FLAGS_RE = re.compile(rb"\bFLAGS \(([^)]*)\)")
_INTERNALDATE_RE = re.compile(rb'\bINTERNALDATE "([^"]+)"')
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_RELATIVE_RE = re.compile(r"^(\d+)\s*(m|min|h|d|w)$")
_UID_VALUE_RE = re.compile(r"^[1-9]\d{0,9}$")  # a single nz-number, no ranges

_SUMMARY_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
_TRASH_CANDIDATES = (
    "INBOX.Trash", "Trash", "INBOX.Deleted Items", "Deleted Items",
    "INBOX.Deleted Messages", "Deleted Messages", "[Gmail]/Trash",
    "INBOX.Papelera", "Papelera",
)


# ── connection helpers ─────────────────────────────────────────────────


def _timeout() -> float:
    try:
        return float(os.environ.get("MCP_IMAP_TIMEOUT", "30"))
    except ValueError:
        return 30.0


def _connect(a: Account) -> imaplib.IMAP4_SSL:
    m = imaplib.IMAP4_SSL(a.imap_host, a.imap_port,
                          ssl_context=ssl.create_default_context(),
                          timeout=_timeout())
    try:
        m.login(a.user, a.password)
    except Exception:
        try:
            m.shutdown()
        except Exception:
            pass
        raise
    return m


@contextmanager
def _session(a: Account) -> Iterator[imaplib.IMAP4_SSL]:
    m = _connect(a)
    try:
        yield m
    finally:
        try:
            m.logout()
        except Exception:
            pass


def check_uid(uid: str | int, what: str = "uid") -> str:
    """Accept exactly one numeric UID. Rejects ranges/wildcards like `1:*`."""
    s = str(uid).strip()
    if not _UID_VALUE_RE.match(s):
        raise InvalidUid(str(uid), what)
    return s


def _quote(s: str) -> str:
    s = s.replace("\r", "").replace("\n", "")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _folder_arg(folder: str) -> str:
    return _quote(utf7.encode(folder))


def _detail(resp) -> str:
    return b" ".join(x for x in (resp or []) if isinstance(x, bytes)).decode(errors="replace")


def _select(m: imaplib.IMAP4_SSL, folder: str, account: str, readonly: bool = False) -> None:
    try:
        status, _ = m.select(_folder_arg(folder), readonly=readonly)
    except imaplib.IMAP4.error:
        status = "BAD"
    if status != "OK":
        raise FolderNotFound(folder, account)


# ── UIDVALIDITY ────────────────────────────────────────────────────────

# (imap host, user, folder, uid) → UIDVALIDITY the folder had when this server
# handed out that UID. Kept per UID, not per folder: a listing vouches only for
# the UIDs it returned, so an empty search or a page of other messages after a
# folder was recreated says nothing about a UID handed out before.
_uidvalidity_seen: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()
_uidvalidity_lock = threading.Lock()
_UIDVALIDITY_MAX = 50_000


def _uid_key(a: Account, folder: str, uid: str) -> tuple[str, str, str, str]:
    return (a.imap_host.lower(), a.user.lower(), folder, uid)


def _remember_uids(a: Account, folder: str, uids, value: str | None) -> None:
    """Record that these UIDs of `folder` went out with UIDVALIDITY `value`."""
    with _uidvalidity_lock:
        for uid in uids:
            key = _uid_key(a, folder, uid)
            if value is None:  # went out without one: nothing to hold it to
                _uidvalidity_seen.pop(key, None)
                continue
            _uidvalidity_seen[key] = value
            _uidvalidity_seen.move_to_end(key)
        while len(_uidvalidity_seen) > _UIDVALIDITY_MAX:
            _uidvalidity_seen.popitem(last=False)


def _uidvalidity(m: imaplib.IMAP4_SSL) -> str | None:
    """The selected folder's UIDVALIDITY, from the SELECT/EXAMINE reply."""
    try:
        _, data = m.response("UIDVALIDITY")
    except Exception:
        return None
    v = data[-1] if data else None
    if isinstance(v, bytes):
        v = v.decode(errors="replace")
    v = (v or "").strip()
    return v if _UID_VALUE_RE.match(v) else None


def _select_listing(m: imaplib.IMAP4_SSL, a: Account, folder: str) -> str | None:
    """EXAMINE a folder whose UIDs this call hands out. The caller records the
    UIDs it returns (`_remember_uids`) only once they are on their way back:
    a call that fails after this must not vouch for any UID."""
    _select(m, folder, a.name, readonly=True)
    return _uidvalidity(m)


def _select_for_uid(m: imaplib.IMAP4_SSL, a: Account, folder: str, uid: str,
                    expected: str | None, readonly: bool = False) -> str | None:
    """SELECT/EXAMINE a folder to act on its `uid`. Refuses when its
    UIDVALIDITY differs from `expected` or, without it, from the value the
    folder had when this server handed out that UID: the UID may now name
    another message. Also refuses when a value is expected and the server
    doesn't report one."""
    _select(m, folder, a.name, readonly=readonly)
    current = _uidvalidity(m)
    with _uidvalidity_lock:
        remembered = _uidvalidity_seen.get(_uid_key(a, folder, uid))
    want = check_uid(expected, "uidvalidity") if expected is not None else remembered
    if current is None:
        if want is not None:
            raise UidValidityUnknown(folder, want)
        return None
    if want is not None and want != current:
        raise UidValidityChanged(folder, want, current)
    if expected is None and remembered is None:
        # First sighting of this UID: hold later calls on it to this folder.
        # A caller's own value never writes here: it vouches for that
        # caller's UID, not for the same number held elsewhere.
        _remember_uids(a, folder, [uid], current)
    return current


# ── parsing helpers ────────────────────────────────────────────────────


_FOLD_RE = re.compile(r"\r?\n(?=[ \t])")


def _decode(raw) -> str:
    """A header value as one line of text.

    Servers fold long headers onto several lines (RFC 5322 §2.2.3). Left
    folded, a subject can't be reused in a reply: Python refuses header
    values that contain CR or LF.
    """
    if not raw:
        return ""
    s = _FOLD_RE.sub("", str(raw))
    try:
        s = str(make_header(decode_header(s)))
    except Exception:
        pass
    # An encoded-word can still decode to CR/LF.
    return re.sub(r"[\r\n]+", " ", s)


def _part_text(part) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _header_meta(msg) -> dict:
    try:
        iso = parsedate_to_datetime(msg["Date"]).isoformat() if msg["Date"] else None
    except Exception:
        iso = None
    return {
        "from": _decode(msg["From"]),
        "to": _decode(msg["To"]),
        "cc": _decode(msg["Cc"]),
        "subject": _decode(msg["Subject"]),
        "date": iso or (str(msg["Date"]) if msg["Date"] else None),
    }


def _parse_fetch(data) -> dict[str, dict]:
    """imaplib FETCH response → `{uid: {"body": bytes|None, "flags": [...]}}`.

    A message with a literal comes back as `(meta, literal)` followed by a
    trailer like `b')'` or `b' UID 7 FLAGS (\\Seen))'`; without a literal it
    is a plain bytes line. UID/FLAGS may sit in either the meta or trailer.
    """
    items = [d for d in (data or []) if d is not None]
    out: dict[str, dict] = {}
    for idx, item in enumerate(items):
        if isinstance(item, tuple):
            body = item[1]
            nxt = items[idx + 1] if idx + 1 < len(items) else b""
            text = item[0] + b" " + (nxt if isinstance(nxt, bytes) else b"")
        elif isinstance(item, bytes):
            if idx > 0 and isinstance(items[idx - 1], tuple):
                continue  # trailer of the previous literal, already consumed
            body, text = None, item
        else:
            continue
        um = _UID_RE.search(text)
        if not um:
            continue
        fm = _FLAGS_RE.search(text)
        im = _INTERNALDATE_RE.search(text)
        out[um.group(1).decode()] = {
            "body": body,
            "flags": fm.group(1).decode(errors="replace").split() if fm else [],
            "has_flags": fm is not None,
            "internaldate": _parse_internaldate(im.group(1).decode()) if im else None,
        }
    return out


def _parse_internaldate(s: str) -> datetime | None:
    """`24-Sep-2026 12:46:30 -0700` → aware datetime (locale-independent)."""
    m = re.match(r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})", s)
    if not m or m.group(2).title() not in _MONTHS:
        return None
    day, mon, year, hh, mm, ss, sign, oh, om = m.groups()
    offset = timedelta(hours=int(oh), minutes=int(om)) * (1 if sign == "+" else -1)
    return datetime(int(year), _MONTHS.index(mon.title()) + 1, int(day), int(hh), int(mm), int(ss),
                    tzinfo=timezone(offset))


def parse_since(value: str) -> datetime:
    """ISO date/datetime or relative span (`30m`, `2h`, `1d`, `1w`) → aware datetime.
    Times without an offset use MCP_DEFAULT_TIMEZONE, else UTC."""
    v = str(value).strip()
    rel = _RELATIVE_RE.match(v.lower())
    if rel:
        n, unit = int(rel.group(1)), rel.group(2)
        span = {"m": timedelta(minutes=n), "min": timedelta(minutes=n), "h": timedelta(hours=n),
                "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]
        return datetime.now(timezone.utc) - span
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise InvalidSince(v) from e
    if dt.tzinfo is None:
        from .ics import _zone
        try:
            dt = dt.replace(tzinfo=_zone(None))
        except ValueError as e:
            raise InvalidSince(v) from e
    return dt


def _filter_criteria(unread_only: bool, since_dt: datetime | None) -> list[str]:
    """IMAP SEARCH keys for the filters. SINCE is day-granular in the server's
    zone, so it is widened by a day here and made exact on INTERNALDATE after."""
    crit: list[str] = []
    if unread_only:
        crit.append("UNSEEN")
    if since_dt is not None:
        d = (since_dt.astimezone(timezone.utc) - timedelta(days=1)).date()
        crit += ["SINCE", f"{d.day}-{_MONTHS[d.month - 1]}-{d.year}"]
    return crit


_DATE_BATCH = 200  # UIDs per INTERNALDATE fetch while applying `since`


def _newest_since(m: imaplib.IMAP4_SSL, uids: list[str], since_dt: datetime | None,
                  limit: int) -> tuple[list[str], bool]:
    """The first `limit` of `uids` (newest first) received at or after
    `since_dt`, and whether more matches remain after them.

    The exact INTERNALDATE check happens before the cut to `limit`, not after:
    UID order isn't arrival order (a message moved in keeps its old
    INTERNALDATE but gets a new, high UID), so trimming first could leave out
    valid messages and end pagination early. A message whose INTERNALDATE
    can't be read is kept, as the widened SEARCH SINCE already matched it.
    """
    if since_dt is None:
        return uids[:limit], len(uids) > limit
    kept: list[str] = []
    for i in range(0, len(uids), _DATE_BATCH):
        chunk = uids[i:i + _DATE_BATCH]
        status, data = m.uid("FETCH", ",".join(chunk), "(UID INTERNALDATE)")
        if status != "OK":
            raise RuntimeError(f"IMAP FETCH failed: {status} {_detail(data)}")
        dates = {u: p["internaldate"] for u, p in _parse_fetch(data).items()}
        for u in chunk:
            if u not in dates:  # expunged since the SEARCH
                continue
            if dates[u] is None or dates[u] >= since_dt:
                if len(kept) == limit:
                    return kept, True
                kept.append(u)
    return kept, False


def _uid_search(m: imaplib.IMAP4_SSL, *criteria: str) -> list[str]:
    status, data = m.uid("SEARCH", *criteria)
    if status != "OK":
        raise RuntimeError(f"IMAP SEARCH failed: {status} {_detail(data)}")
    return [x.decode() for x in (data[0].split() if data and data[0] else [])]


def _uid_search_text(m: imaplib.IMAP4_SSL, key: str, value: str,
                     extra: list[str] | None = None) -> list[str]:
    """SEARCH [extra…] <key> <value> with the value sent as a UTF-8 literal, so
    accents and quotes work. Falls back to a quoted US-ASCII search for servers
    that reject CHARSET UTF-8."""
    extra = extra or []
    try:
        m.literal = value.encode("utf-8")
        status, data = m.uid("SEARCH", "CHARSET", "UTF-8", *extra, key)
    except imaplib.IMAP4.error:
        status, data = "BAD", []
    finally:
        m.literal = None
    if status == "OK":
        return [x.decode() for x in (data[0].split() if data and data[0] else [])]
    if not value.isascii():
        raise RuntimeError(f"IMAP server rejected a UTF-8 search: {_detail(data)}")
    return _uid_search(m, *extra, key, _quote(value))


def _require_message(m: imaplib.IMAP4_SSL, uid: str, folder: str) -> None:
    if uid not in _uid_search(m, "UID", uid):
        raise MessageNotFound(uid, folder)


def _fetch_summaries(m: imaplib.IMAP4_SSL, uids: list[str]) -> list[dict]:
    if not uids:
        return []
    status, data = m.uid(
        "FETCH", ",".join(uids),
        f"(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({_SUMMARY_FIELDS})])",
    )
    if status != "OK":
        raise RuntimeError(f"IMAP FETCH failed: {status} {_detail(data)}")
    parsed = _parse_fetch(data)
    counts = _fetch_attachment_counts(m, uids)
    out: list[dict] = []
    for u in uids:
        p = parsed.get(u)
        if not p or p["body"] is None:
            continue
        msg = email.message_from_bytes(p["body"])
        n = counts.get(u)
        received = p.get("internaldate")
        out.append({"uid": u, **_header_meta(msg), "flags": p["flags"],
                    "received_at": received.isoformat() if received else None,
                    "has_attachments": None if n is None else n > 0,
                    "attachment_count": n})
    return out


# ── BODYSTRUCTURE: attachment detection without downloading bodies ─────

_OPEN, _CLOSE = object(), object()
_SEXP_TOKEN_RE = re.compile(rb'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')


def _sexp_tokens(data) -> list:
    """Tokenize an imaplib FETCH reply. Literals (`{n}` + tuple payload)
    become plain strings, atom NIL becomes None."""
    out: list = []

    def lex(chunk: bytes) -> None:
        for t in _SEXP_TOKEN_RE.findall(chunk):
            if t == b"(":
                out.append(_OPEN)
            elif t == b")":
                out.append(_CLOSE)
            elif t.startswith(b'"'):
                out.append(re.sub(rb"\\(.)", rb"\1", t[1:-1]).decode("utf-8", "replace"))
            elif t.upper() == b"NIL":
                out.append(None)
            else:
                out.append(t.decode("utf-8", "replace"))

    for item in data or []:
        if isinstance(item, tuple):
            lex(re.sub(rb"\{\d+\}\s*$", b"", item[0]))
            out.append(item[1].decode("utf-8", "replace"))
        elif isinstance(item, bytes):
            lex(item)
    return out


def _sexp(tokens: list) -> list:
    root: list = []
    stack = [root]
    for t in tokens:
        if t is _OPEN:
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif t is _CLOSE:
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(t)
    return root


def _plist(x) -> dict[str, str]:
    """IMAP parameter list `("name" "x.pdf" ...)` → {"name": "x.pdf"}."""
    if not isinstance(x, list):
        return {}
    return {str(k).lower(): v for k, v in zip(x[::2], x[1::2]) if isinstance(k, str)}


def _bs_is_attachment(bs: list, top: bool) -> bool:
    """Same rule as `_walk_parts`: disposition attachment, a file name, a
    forwarded message, a bare non-text message, or an unnamed file part
    (`_is_unnamed_file`) — except images carrying a Content-ID without
    `disposition: attachment`, which are embedded in the HTML (signature
    logos), not files."""
    typ = str(bs[0] or "").lower()
    sub = str(bs[1] or "").lower() if len(bs) > 1 else ""
    if typ == "message" and sub in ("rfc822", "global"):
        return True
    params = _plist(bs[2]) if len(bs) > 2 else {}
    cid = bs[3] if len(bs) > 3 else None
    ext = 8 if typ == "text" else 7  # extension data follows the basic fields
    disp = bs[ext + 1] if len(bs) > ext + 1 else None
    dtype = str(disp[0]).lower() if isinstance(disp, list) and disp and disp[0] else None
    dparams = _plist(disp[1]) if isinstance(disp, list) and len(disp) > 1 else {}
    named = any(k.startswith(("name", "filename")) for k in (*params, *dparams))
    if dtype == "attachment":
        return True
    if named:
        return not (cid and typ == "image")
    return (top and typ != "text") or _is_unnamed_file(f"{typ}/{sub}")


def _bs_count(bs: list, top: bool = False) -> int:
    if bs and isinstance(bs[0], list):  # multipart: child bodies, then subtype + ext
        n = 0
        for child in bs:
            if not isinstance(child, list):
                break
            n += _bs_count(child)
        return n
    return 1 if _bs_is_attachment(bs, top) else 0


def _fetch_attachment_counts(m: imaplib.IMAP4_SSL, uids: list[str]) -> dict[str, int]:
    """{uid: number of attachments}; UIDs the server didn't describe are absent."""
    try:
        status, data = m.uid("FETCH", ",".join(uids), "(UID BODYSTRUCTURE)")
    except imaplib.IMAP4.error:
        return {}
    if status != "OK":
        return {}
    out: dict[str, int] = {}
    for item in _sexp(_sexp_tokens(data)):
        if not isinstance(item, list):
            continue
        fields = {str(k).upper(): v for k, v in zip(item[::2], item[1::2]) if isinstance(k, str)}
        uid, bs = fields.get("UID"), fields.get("BODYSTRUCTURE")
        if isinstance(uid, str) and isinstance(bs, list):
            try:
                out[uid] = _bs_count(bs, top=True)
            except (IndexError, TypeError, AttributeError):
                continue
    return out


def _fetch_raw(m: imaplib.IMAP4_SSL, uid: str, folder: str) -> tuple[bytes, list[str]]:
    status, data = m.uid("FETCH", uid, "(UID FLAGS BODY.PEEK[])")
    p = _parse_fetch(data).get(uid) if status == "OK" else None
    if not p or p["body"] is None:
        raise MessageNotFound(uid, folder)
    return p["body"], p["flags"]


def _fetch_flags(m: imaplib.IMAP4_SSL, uid: str, folder: str) -> list[str]:
    """Flags of `uid` after a change, which also confirms it still exists:
    UID STORE on a UID another client just expunged answers OK."""
    try:
        status, data = m.uid("FETCH", uid, "(UID FLAGS)")
    except imaplib.IMAP4.error as e:  # imaplib raises on a BAD reply
        status, data = "BAD", [str(e).encode()]
    p = _parse_fetch(data).get(uid) if status == "OK" else None
    if status == "OK" and not p:
        raise MessageNotFound(uid, folder)
    if not p or not p["has_flags"]:
        raise ToolError(
            f"could not read the flags of uid {uid} in {folder!r} after changing them: "
            f"{status} {_detail(data) or 'no FLAGS in the reply'}",
            hint="The change may or may not have been applied; read the message again "
                 "to check its flags.",
            code="flags_unconfirmed",
        )
    return p["flags"]


def _uid_set_ends(uid_set: str) -> set[str] | None:
    """The UIDs at the ends of a uid-set's ranges (RFC 4315): exactly {u} when
    the set names only u, as `7`, `7:7` or `7,7:7` do. None if it isn't one."""
    ends: set[str] = set()
    for part in uid_set.split(","):
        bounds = part.split(":")
        if len(bounds) > 2 or not all(_UID_VALUE_RE.match(b) for b in bounds):
            return None
        ends.update(bounds)
    return ends


def _copyuid(m: imaplib.IMAP4_SSL, uid: str) -> tuple[str | None, str | None, str | None]:
    """Read the `[COPYUID v src dst]` response code (RFC 4315) of copying `uid`.

    Returns (new UID, destination UIDVALIDITY, other). The first two are set
    only for a well-formed reply about `uid`. `other` is the source the reply
    names when that is not `uid` (a set naming only `uid`, as `7:7`, is `uid`):
    a reply that contradicts the copy, or can't be read as about it. No reply
    at all is allowed (a destination without persistent UIDs answers
    UIDNOTSTICKY instead) and, like a malformed one, gives (None, None, None).
    Only reads: the caller records the new UID once the operation is done."""
    try:
        _, d = m.response("COPYUID")
    except Exception:
        return None, None, None
    v = d[-1] if d else None
    if isinstance(v, bytes):
        v = v.decode(errors="replace")
    parts = (v or "").split()
    if len(parts) >= 2 and _uid_set_ends(parts[1]) != {uid}:
        # another message, several, or a source that can't be read as `uid`
        return None, None, parts[1]
    dst = _uid_set_ends(parts[2]) if len(parts) == 3 else None
    if dst is None or len(dst) != 1 or not _UID_VALUE_RE.match(parts[0]):
        return None, None, None  # no reply or a malformed one: claim nothing
    return dst.pop(), parts[0], None


# ── folders ────────────────────────────────────────────────────────────


def _list(m: imaplib.IMAP4_SSL) -> list[dict]:
    _, boxes = m.list()
    out: list[dict] = []
    for b in boxes or []:
        if not b:
            continue
        line = b.decode(errors="replace") if isinstance(b, bytes) else str(b)
        match = _LIST_RE.match(line)
        if not match:
            out.append({"name": line, "raw": line, "delimiter": "", "flags": ""})
            continue
        flags, delim_q, delim_u, name_q, name_u = match.groups()
        raw_name = name_q if name_q is not None else name_u
        out.append(
            {
                "name": utf7.decode(raw_name),
                "raw": raw_name,
                "delimiter": delim_q if delim_q is not None else (delim_u or ""),
                "flags": flags,
            }
        )
    return out


def list_folders(a: Account) -> list[dict]:
    with _session(a) as m:
        return _list(m)


def _detect_trash(m: imaplib.IMAP4_SSL) -> str | None:
    folders = _list(m)
    for f in folders:
        if "\\trash" in f["flags"].lower().split():
            return f["name"]
    by_lower = {f["name"].lower(): f["name"] for f in folders}
    for c in _TRASH_CANDIDATES:
        if c.lower() in by_lower:
            return by_lower[c.lower()]
    return None


# ── read ───────────────────────────────────────────────────────────────


def list_recent(a: Account, folder: str = "INBOX", limit: int = 20,
                cursor: str | None = None, unread_only: bool = False,
                since: str | None = None) -> dict:
    """Return the newest `limit` messages with UID < `cursor` (newest first),
    optionally only unread ones and/or ones received at or after `since`.

    Response shape: {messages: [...], next_cursor: str|None}
    Pass `next_cursor` back as `cursor` to page further back in time.
    """
    since_dt = parse_since(since) if since else None
    with _session(a) as m:
        uidvalidity = _select_listing(m, a, folder)
        uids = sorted(_uid_search(m, *(_filter_criteria(unread_only, since_dt) or ["ALL"])), key=int)
        if cursor:
            cutoff = int(check_uid(cursor, "cursor"))
            uids = [u for u in uids if int(u) < cutoff]
        page, more = _newest_since(m, uids[::-1], since_dt, limit)
        messages = _fetch_summaries(m, page)
        _remember_uids(a, folder, [x["uid"] for x in messages], uidvalidity)
        return {"messages": messages,
                "next_cursor": page[-1] if more and page else None,
                "uidvalidity": uidvalidity}


_SEARCH_FIELDS = ["FROM", "TO", "SUBJECT", "BODY", "TEXT"]


def search(
    a: Account,
    query: str,
    field: str = "SUBJECT",
    folder: str = "INBOX",
    limit: int = 20,
    unread_only: bool = False,
    since: str | None = None,
) -> dict:
    field_up = field.upper().strip()
    if field_up not in _SEARCH_FIELDS:
        raise InvalidField(field, _SEARCH_FIELDS)
    since_dt = parse_since(since) if since else None
    with _session(a) as m:
        uidvalidity = _select_listing(m, a, folder)
        extra = _filter_criteria(unread_only, since_dt)
        uids = sorted(_uid_search_text(m, field_up, query, extra), key=int)
        page, _ = _newest_since(m, uids[::-1], since_dt, limit)
        results = _fetch_summaries(m, page)
        _remember_uids(a, folder, [x["uid"] for x in results], uidvalidity)
        return {"results": results, "uidvalidity": uidvalidity}


_MESSAGE_TYPES = ("message/rfc822", "message/global")

# Extension for file parts that arrive without a name.
_UNNAMED_EXT = {
    "application/pdf": ".pdf",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
}


def _is_unnamed_file(ctype: str) -> bool:
    """A part that is a file even without a name or `disposition: attachment`.
    The SAT's free-invoicing mails (servicioselectronicos@sat.gob.mx) send the
    CFDI's XML and PDF this way."""
    ctype = ctype.lower()
    return ctype.startswith("application/") or ctype == "text/xml"


def _unnamed_filename(ctype: str, n: int) -> str:
    return f"adjunto-{n}{_UNNAMED_EXT.get(ctype.lower(), '.bin')}"


def _leaf_parts(part):
    """Leaf MIME parts; an attached email (message/rfc822) counts as one leaf
    instead of being walked into."""
    if part.get_content_type() in _MESSAGE_TYPES:
        yield part
    elif part.is_multipart():
        for sub in part.get_payload():
            yield from _leaf_parts(sub)
    else:
        yield part


def part_bytes(part) -> bytes:
    """Decoded payload of an attachment part (an attached email → its .eml bytes)."""
    if part.get_content_type() in _MESSAGE_TYPES:
        inner = part.get_payload()
        if isinstance(inner, list) and inner:
            return inner[0].as_bytes()
    return part.get_payload(decode=True) or b""


def _walk_parts(msg) -> tuple[str, str, list[dict]]:
    """Split a message into (text body, html body, attachments).

    A part is an attachment when it has `Content-Disposition: attachment`, a
    file name, or is an attached email; a single-part non-text message is one
    too, and so is an unnamed file part (`_is_unnamed_file`), which gets a
    generated name like `adjunto-2.pdf`. Images embedded in the HTML by Content-ID are listed with
    `embedded=True` (image + Content-ID, not `disposition: attachment`) and
    don't count towards `has_attachments`. BODYSTRUCTURE
    detection (`_bs_is_attachment`) follows the same rule.
    """
    body_text, body_html = "", ""
    attachments: list[dict] = []
    multipart = msg.is_multipart()
    for part in _leaf_parts(msg):
        ctype = part.get_content_type()
        disp = part.get_content_disposition()
        fn = part.get_filename()
        is_message = ctype in _MESSAGE_TYPES
        if (disp == "attachment" or fn or is_message or (not multipart and part.get_content_maintype() != "text")
                or (multipart and _is_unnamed_file(ctype))):
            if is_message and not fn:
                fn = (_decode(part.get_payload()[0]["Subject"]) or "message") + ".eml"
            elif not fn and multipart:
                fn = _unnamed_filename(ctype, len(attachments) + 1)
            attachments.append({
                "filename": _decode(fn) or "unnamed",
                "mime": ctype,
                "embedded": bool(disp != "attachment" and part["Content-ID"]
                                 and part.get_content_maintype() == "image"),
                "part": part,
            })
            continue
        if ctype == "text/plain" and not body_text:
            body_text = _part_text(part)
        elif ctype == "text/html" and not body_html:
            body_html = _part_text(part)
    return body_text, body_html, attachments


def _mime_parts(part, depth: int = 0) -> list[dict]:
    """Flat MIME tree, outermost first: how each part arrived."""
    leaf = not part.is_multipart() or part.get_content_type() in _MESSAGE_TYPES
    node = {
        "depth": depth,
        "type": part.get_content_type(),
        "disposition": part.get_content_disposition(),
        "filename": _decode(part.get_filename()) or None,
        "size": len(part_bytes(part)) if leaf else None,
        "content_id": bool(part["Content-ID"]),
    }
    if leaf:
        return [node]
    return [node] + [n for sub in part.get_payload() for n in _mime_parts(sub, depth + 1)]


def read_email(
    a: Account, uid: str, folder: str = "INBOX", include_attachments: bool = False,
    uidvalidity: str | None = None,
) -> dict:
    uid = check_uid(uid)
    with _session(a) as m:
        uidvalidity = _select_for_uid(m, a, folder, uid, uidvalidity, readonly=True)
        raw, flags = _fetch_raw(m, uid, folder)
    msg = email.message_from_bytes(raw)
    body_text, body_html, atts = _walk_parts(msg)
    out_atts: list[dict] = []
    for a_ in atts:
        payload = part_bytes(a_["part"])
        entry = {"filename": a_["filename"], "mime": a_["mime"], "size": len(payload),
                 "embedded": a_["embedded"]}
        if include_attachments:
            entry["content_base64"] = base64.b64encode(payload).decode()
        out_atts.append(entry)
    n_files = sum(1 for x in atts if not x["embedded"])
    return {
        "has_attachments": n_files > 0,
        "attachment_count": n_files,
        "uid": uid,
        **_header_meta(msg),
        "message_id": (msg["Message-ID"] or "").strip() or None,
        "in_reply_to": (msg["In-Reply-To"] or "").strip() or None,
        "references": " ".join((msg["References"] or "").split()) or None,
        "reply_to": _decode(msg["Reply-To"]) or None,
        "flags": flags,
        "body_text": body_text,
        "body_html": body_html,
        "attachments": out_atts,
        "mime_parts": _mime_parts(msg),
        "size": len(raw),
        "uidvalidity": uidvalidity,
    }


def download_attachments(
    a: Account,
    uid: str,
    folder: str = "INBOX",
    filenames: list[str] | None = None,
    uidvalidity: str | None = None,
) -> list[dict]:
    uid = check_uid(uid)
    with _session(a) as m:
        _select_for_uid(m, a, folder, uid, uidvalidity, readonly=True)
        raw, _ = _fetch_raw(m, uid, folder)
    _, _, atts = _walk_parts(email.message_from_bytes(raw))
    out: list[dict] = []
    for a_ in atts:
        if filenames and a_["filename"] not in filenames:
            continue
        payload = part_bytes(a_["part"])
        out.append(
            {
                "filename": a_["filename"],
                "mime": a_["mime"],
                "size": len(payload),
                "embedded": a_["embedded"],
                "content_base64": base64.b64encode(payload).decode(),
            }
        )
    return out


def get_thread(a: Account, uid: str, folder: str = "INBOX", limit: int = 50,
               uidvalidity: str | None = None) -> dict:
    """Collect the conversation around `uid` in `folder`.

    Walks Message-ID / References / In-Reply-To in both directions: ancestors
    (IDs the message references) and descendants (messages that reference
    any ID already in the thread), until no new messages turn up.
    """
    uid = check_uid(uid)
    expected = uidvalidity
    with _session(a) as m:
        uidvalidity = _select_for_uid(m, a, folder, uid, expected, readonly=True)
        _require_message(m, uid, folder)
        status, data = m.uid("FETCH", uid, "(UID BODY.PEEK[HEADER])")
        p = _parse_fetch(data).get(uid) if status == "OK" else None
        if not p or p["body"] is None:
            raise MessageNotFound(uid, folder)
        root = email.message_from_bytes(p["body"])
        subject = _decode(root["Subject"])

        def ids_of(msg) -> set[str]:
            found = set((msg["References"] or "").split()) | set((msg["In-Reply-To"] or "").split())
            if msg["Message-ID"]:
                found.add(msg["Message-ID"].strip())
            return {i for i in found if i}

        known_ids = ids_of(root)
        frontier = set(known_ids)
        thread_uids: set[str] = {uid}
        for _ in range(10):  # bounded BFS; real threads converge in a few rounds
            if not frontier or len(thread_uids) >= limit * 2:
                break
            new_uids: set[str] = set()
            for msg_id in frontier:
                q = _quote(msg_id)
                try:
                    new_uids.update(_uid_search(
                        m, "OR", "OR", "HEADER", "Message-ID", q,
                        "HEADER", "References", q, "HEADER", "In-Reply-To", q,
                    ))
                except (RuntimeError, imaplib.IMAP4.error):
                    continue
            new_uids -= thread_uids
            thread_uids |= new_uids
            frontier = set()
            if new_uids:
                status, data = m.uid(
                    "FETCH", ",".join(sorted(new_uids, key=int)),
                    "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO)])",
                )
                for info in _parse_fetch(data).values():
                    if info["body"]:
                        ids = ids_of(email.message_from_bytes(info["body"]))
                        frontier |= ids - known_ids
                        known_ids |= ids
        ordered = sorted(thread_uids, key=int)
        if len(ordered) > limit:
            # Keep `limit` consecutive messages around the one asked about,
            # so the cut never drops it.
            i = ordered.index(uid)
            start = min(max(0, i - limit // 2), len(ordered) - limit)
            ordered = ordered[start:start + limit]
        messages = _fetch_summaries(m, ordered)
        if expected is None:  # as in _select_for_uid: a caller's own value writes nothing
            _remember_uids(a, folder, [x["uid"] for x in messages], uidvalidity)
        return {"account": a.name, "folder": folder, "root_uid": uid,
                "subject": subject, "messages": messages, "uidvalidity": uidvalidity}


# ── write ──────────────────────────────────────────────────────────────


def append_message(a: Account, folder: str, raw: bytes, flags: str = "\\Seen") -> dict:
    with _session(a) as m:
        status, resp = m.append(
            _folder_arg(folder),
            f"({flags})",
            imaplib.Time2Internaldate(time.time()),
            raw,
        )
        detail = _detail(resp)
        if status != "OK":
            return {"ok": False, "folder": folder, "error": f"IMAP APPEND failed: {status} {detail}"}
        return {"ok": True, "folder": folder, "response": detail}


def _store(m: imaplib.IMAP4_SSL, uid: str, op: str, flags: list[str], folder: str) -> None:
    try:
        status, resp = m.uid("STORE", uid, op, "(" + " ".join(flags) + ")")
    except imaplib.IMAP4.error as e:  # imaplib raises on a BAD reply
        status, resp = "BAD", [str(e).encode()]
    if status != "OK":
        raise ToolError(
            f"IMAP server refused to change flags {' '.join(flags)} on uid {uid} "
            f"in {folder!r}: {status} {_detail(resp)}",
            hint="The folder may be read-only for this account.",
            code="store_failed",
        )


def set_flags(a: Account, uid: str, folder: str, add: list[str] | None = None,
              remove: list[str] | None = None, uidvalidity: str | None = None) -> dict:
    uid = check_uid(uid)
    with _session(a) as m:
        _select_for_uid(m, a, folder, uid, uidvalidity)
        _require_message(m, uid, folder)
        if add:
            _store(m, uid, "+FLAGS.SILENT", add, folder)
        if remove:
            _store(m, uid, "-FLAGS.SILENT", remove, folder)
        after = _fetch_flags(m, uid, folder)
        have = {f.lower() for f in after}  # system flags are case-insensitive
        wrong = [f for f in add or [] if f.lower() not in have] + \
                [f for f in remove or [] if f.lower() in have]
        if wrong:
            raise ToolError(
                f"the server accepted the change but uid {uid} in {folder!r} still has the "
                f"wrong state for {' '.join(wrong)} (flags now: {' '.join(after) or 'none'})",
                hint="The server may not keep this flag on this folder, or another client "
                     "changed it at the same time. Read the message again before retrying.",
                code="flags_not_applied",
            )
        return {"ok": True, "account": a.name, "uid": uid, "folder": folder,
                "flags_after": after}


def mark_read(a: Account, uid: str, folder: str = "INBOX", uidvalidity: str | None = None) -> dict:
    return set_flags(a, uid, folder, add=["\\Seen"], uidvalidity=uidvalidity)


def mark_unread(a: Account, uid: str, folder: str = "INBOX", uidvalidity: str | None = None) -> dict:
    return set_flags(a, uid, folder, remove=["\\Seen"], uidvalidity=uidvalidity)


def star(a: Account, uid: str, folder: str = "INBOX", uidvalidity: str | None = None) -> dict:
    return set_flags(a, uid, folder, add=["\\Flagged"], uidvalidity=uidvalidity)


def unstar(a: Account, uid: str, folder: str = "INBOX", uidvalidity: str | None = None) -> dict:
    return set_flags(a, uid, folder, remove=["\\Flagged"], uidvalidity=uidvalidity)


def _raise_copy_failure(verb: str, status, resp, destination: str, account: str) -> None:
    detail = _detail(resp)
    if "TRYCREATE" in detail.upper():
        raise FolderNotFound(destination, account)
    raise RuntimeError(f"IMAP {verb} failed: {status} {detail}")


def _capabilities(m: imaplib.IMAP4_SSL) -> set[str]:
    # imaplib's cached capabilities come from before authentication.
    status, resp = m.capability()
    if status != "OK":
        raise RuntimeError(f"IMAP CAPABILITY failed: {status} {_detail(resp)}")
    return set(_detail(resp).upper().split())


def _require_uidplus(capabilities: set[str]) -> None:
    if "UIDPLUS" not in capabilities:
        raise ToolError(
            "IMAP server does not advertise UIDPLUS; no messages were changed",
            code="uidplus_required",
        )


def _remove_uid(m: imaplib.IMAP4_SSL, uid: str) -> None:
    """Remove only this UID, after the caller has checked UIDPLUS."""
    for command, args in (
        ("STORE", ("+FLAGS.SILENT", "(\\Deleted)")),
        ("EXPUNGE", ()),
    ):
        status, resp = m.uid(command, uid, *args)
        if status != "OK":
            raise RuntimeError(f"IMAP UID {command} failed: {status} {_detail(resp)}")


def _move_uid(m: imaplib.IMAP4_SSL, a: Account, uid: str,
              destination: str) -> tuple[str, str | None, str | None]:
    """Move one message (folder already selected).
    Returns (method, new_uid, new_uidvalidity)."""
    capabilities = _capabilities(m)
    if "MOVE" in capabilities:
        method = "MOVE"
        status, resp = m.uid("MOVE", uid, _folder_arg(destination))
        if status != "OK":
            _raise_copy_failure("MOVE", status, resp, destination, a.name)
        new_uid, new_uidvalidity, _ = _copyuid(m, uid)  # done: nothing left to stop
    else:
        method = "COPY+EXPUNGE"
        _require_uidplus(capabilities)
        status, resp = m.uid("COPY", uid, _folder_arg(destination))
        if status != "OK":
            _raise_copy_failure("COPY", status, resp, destination, a.name)
        new_uid, new_uidvalidity, other = _copyuid(m, uid)
        if other is not None:
            # The server says it copied something else: removing the original
            # could lose the only copy of this message.
            raise ToolError(
                f"the server answered the copy of uid {uid} to {destination!r} with a "
                f"COPYUID for uid {other}; the original was kept, so the message may "
                f"now be in both folders",
                hint=f"Check {destination!r} before retrying, and delete the original "
                     "only once its copy is there.",
                code="copyuid_mismatch",
            )
        _remove_uid(m, uid)
    # Only now, with the move complete, is the new UID handed out: a move that
    # fails half-way must not vouch for it over an older UID of that number.
    if new_uid:
        _remember_uids(a, destination, [new_uid], new_uidvalidity)
    return method, new_uid, new_uidvalidity


def copy_message(a: Account, uid: str, source: str, destination: str,
                 uidvalidity: str | None = None) -> dict:
    uid = check_uid(uid)
    with _session(a) as m:
        _select_for_uid(m, a, source, uid, uidvalidity)
        _require_message(m, uid, source)
        status, resp = m.uid("COPY", uid, _folder_arg(destination))
        if status != "OK":
            _raise_copy_failure("COPY", status, resp, destination, a.name)
        new_uid, new_uidvalidity, _ = _copyuid(m, uid)  # the original stays either way
        if new_uid:
            _remember_uids(a, destination, [new_uid], new_uidvalidity)
        return {"ok": True, "account": a.name, "uid": uid,
                "source_folder": source, "destination_folder": destination,
                "new_uid": new_uid, "new_uidvalidity": new_uidvalidity}


def move_message(a: Account, uid: str, source: str, destination: str,
                 uidvalidity: str | None = None) -> dict:
    """Prefer IMAP MOVE; otherwise require UIDPLUS for UID-scoped cleanup."""
    uid = check_uid(uid)
    with _session(a) as m:
        _select_for_uid(m, a, source, uid, uidvalidity)
        _require_message(m, uid, source)
        method, new_uid, new_uidvalidity = _move_uid(m, a, uid, destination)
        return {"ok": True, "account": a.name, "uid": uid,
                "source_folder": source, "destination_folder": destination,
                "method": method, "new_uid": new_uid, "new_uidvalidity": new_uidvalidity}


def delete_message(a: Account, uid: str, folder: str = "INBOX",
                   permanent: bool = False, trash_folder: str | None = None,
                   uidvalidity: str | None = None) -> dict:
    """Move to Trash, or expunge in place when `permanent=True`.

    A soft delete never degrades into a hard delete: if no Trash folder can
    be found, it raises `TrashNotFound` and the message is left untouched.
    """
    uid = check_uid(uid)
    with _session(a) as m:
        if not permanent:
            trash = trash_folder or a.trash_folder or _detect_trash(m)
            if not trash:
                raise TrashNotFound(a.name)
            if trash == folder:
                raise ToolError(
                    f"message is already in the Trash folder {trash!r}",
                    hint="Pass `permanent=true` to delete it for good.",
                    code="already_in_trash",
                )
            _select_for_uid(m, a, folder, uid, uidvalidity)
            _require_message(m, uid, folder)
            _, new_uid, new_uidvalidity = _move_uid(m, a, uid, trash)
            return {"ok": True, "account": a.name, "uid": uid, "folder": folder,
                    "permanently_deleted": False, "moved_to": trash, "new_uid": new_uid,
                    "new_uidvalidity": new_uidvalidity}
        _select_for_uid(m, a, folder, uid, uidvalidity)
        _require_message(m, uid, folder)
        _require_uidplus(_capabilities(m))
        _remove_uid(m, uid)
        return {"ok": True, "account": a.name, "uid": uid, "folder": folder,
                "permanently_deleted": True, "moved_to": None, "new_uid": None,
                "new_uidvalidity": None}


def create_folder(a: Account, folder: str) -> dict:
    with _session(a) as m:
        status, resp = m.create(_folder_arg(folder))
        if status != "OK":
            raise RuntimeError(f"IMAP CREATE failed: {status} {_detail(resp)}")
        try:
            m.subscribe(_folder_arg(folder))
        except imaplib.IMAP4.error:
            pass  # subscribe is optional
        return {"ok": True, "account": a.name, "folder": folder, "action": "create"}


# RFC 3501: mailbox-data =/ "STATUS" SP mailbox SP "(" [status-att-list] ")"
# (imaplib strips the leading "STATUS "). The mailbox is a quoted string, an
# atom, or a literal, which imaplib hands over as a ({n}, bytes) tuple.
_ATT_LIST = rb" \(([^()]*)\)"
_STATUS_LINE_RE = re.compile(
    rb'(?:"((?:[^"\\\r\n]|\\["\\])*)"|([^\x00-\x20\x7f()"{%*\\]+))' + _ATT_LIST
)
_STATUS_TRAILER_RE = re.compile(_ATT_LIST)
_LITERAL_PREFIX_RE = re.compile(rb"\{(\d+)\}")
_STATUS_ATT_RE = re.compile(rb"[A-Za-z][A-Za-z0-9-]*")


def _parse_status(data) -> tuple[bytes, dict[bytes, int]] | None:
    """`(mailbox, {ATTRIBUTE: value})` from imaplib's STATUS data, or None
    unless the data is exactly one well-formed reply: one mailbox, then one
    attribute list of unique names, each with a number."""
    items = [x for x in data or [] if x is not None]
    if len(items) == 1 and isinstance(items[0], bytes):
        match = _STATUS_LINE_RE.fullmatch(items[0])
        if not match:
            return None
        quoted, atom, atts = match.groups()
        name = re.sub(rb'\\(["\\])', rb"\1", quoted) if quoted is not None else atom
    elif (len(items) == 2 and isinstance(items[0], tuple) and len(items[0]) == 2
          and isinstance(items[1], bytes)):
        (prefix, name), trailer = items
        size = _LITERAL_PREFIX_RE.fullmatch(prefix) if isinstance(prefix, bytes) else None
        match = _STATUS_TRAILER_RE.fullmatch(trailer)
        if not (size and match and isinstance(name, bytes) and int(size.group(1)) == len(name)):
            return None
        atts = match.group(1)
    else:
        return None
    tokens = atts.split()
    if len(tokens) % 2:
        return None
    values: dict[bytes, int] = {}
    for att, value in zip(tokens[::2], tokens[1::2]):
        att = att.upper()
        if not _STATUS_ATT_RE.fullmatch(att) or not value.isdigit() or att in values:
            return None
        values[att] = int(value)
    return name, values


def _same_mailbox(a: bytes, b: bytes) -> bool:
    return a == b or a.upper() == b.upper() == b"INBOX"  # only INBOX ignores case


def _message_count(m: imaplib.IMAP4_SSL, folder: str, account: str) -> int:
    """MESSAGES from `STATUS folder (MESSAGES)`, without selecting it.

    The whole reply is checked before its count is trusted: exactly one
    STATUS reply, well-formed, for the folder that was asked about, with one
    numeric MESSAGES (attribute names are case-insensitive, RFC 3501). The
    folder name can't pass for the count even if it reads `MESSAGES 0`.
    Anything else is an error, so an odd reply never passes for an empty
    folder.
    """
    try:
        status, data = m.status(_folder_arg(folder), "(MESSAGES)")
    except imaplib.IMAP4.error:
        status, data = "BAD", []
    if status != "OK":
        raise FolderNotFound(folder, account)
    parsed = _parse_status(data)
    asked = utf7.encode(folder).replace("\r", "").replace("\n", "").encode()  # as _quote sends it
    if parsed is None or not _same_mailbox(parsed[0], asked) or b"MESSAGES" not in parsed[1]:
        raise ToolError(
            f"could not read how many messages folder {folder!r} has from the "
            f"server's STATUS reply; nothing was deleted",
            hint="Check the folder with list_recent; if it is empty, delete it "
                 "from a mail client.",
            code="status_unreadable",
            context={"reply": _detail(data)},
        )
    return parsed[1][b"MESSAGES"]


def delete_folder(a: Account, folder: str) -> dict:
    """IMAP DELETE, only for an empty folder: DELETE also destroys every
    message in it, with no copy in Trash.

    The check and the DELETE are two commands and IMAP has no "delete if
    empty": a message delivered into the folder between them is deleted
    with it. The window is one round trip, but a folder that receives mail
    (a filter target) should have that delivery stopped first.
    """
    with _session(a) as m:
        count = _message_count(m, folder, a.name)
        if count:
            raise ToolError(
                f"folder {folder!r} still has {count} message(s); deleting it would "
                "destroy them permanently",
                hint="Move its messages elsewhere (move_email) or delete them "
                     "(delete_email), then delete the empty folder.",
                code="folder_not_empty",
                context={"folder": folder, "messages": count},
            )
        status, resp = m.delete(_folder_arg(folder))
        if status != "OK":
            raise RuntimeError(f"IMAP DELETE failed: {status} {_detail(resp)}")
        try:
            m.unsubscribe(_folder_arg(folder))
        except imaplib.IMAP4.error:
            pass
        return {"ok": True, "account": a.name, "folder": folder, "action": "delete"}


def rename_folder(a: Account, folder: str, new_name: str) -> dict:
    with _session(a) as m:
        status, resp = m.rename(_folder_arg(folder), _folder_arg(new_name))
        if status != "OK":
            raise RuntimeError(f"IMAP RENAME failed: {status} {_detail(resp)}")
        return {"ok": True, "account": a.name, "folder": folder, "action": "rename",
                "new_name": new_name}
