# Changelog

## Unreleased

### Changed
- **The Claude Desktop extension is now "Correo MCP" (`cpanel-mail-mcp`).**
  It was "Correo DMF" (`cpanel-mail-dmf`), named after one organization, and
  `mcpb/build.sh` now builds `dist/cpanel-mail-mcp-<version>.mcpb`. With a new
  identifier, Claude Desktop installs it as a separate extension: after
  installing "Correo MCP" and entering the account there, uninstall
  "Correo DMF".

## 0.7.5

Upgrading is recommended: with OAuth on, `/register` handed the Cloudflare
Access client secret to anyone who asked; a UID from a folder that had been
deleted and created again could move, delete or flag another message; and a
send retried with its `idempotency_key` could go out twice. Rebuild the Docker
image and reinstall the Claude Desktop bundle.

If you use OAuth through Cloudflare Access, rotate the client secret in the
Cloudflare app after upgrading; OAuth clients connected before the upgrade
then have to connect again.

Changes to check in integrations: the tools that take a UID can now fail with
`uidvalidity_changed`, `uidvalidity_unknown` or `copyuid_mismatch`, and the
flag tools with `flags_unconfirmed`, `flags_not_applied` or `store_failed`,
where they used to go ahead or report `ok: true`. Pass back the `uidvalidity`
(or `new_uidvalidity`) that came with a UID to get the full protection.

### Security
- **The OAuth client secret no longer leaves the server.** With the DCR proxy
  on, `POST /register` handed the Cloudflare Access client secret to anyone
  who asked. It now returns only the Client ID, as a public client, and the
  metadata points the code exchange at the new `POST /token`, which requires
  PKCE, accepts only `authorization_code` and `refresh_token`, refuses another
  `client_id`, adds the secret and forwards the request to Cloudflare.
- **A UID from a folder that was recreated is refused.** A folder deleted and
  created again starts its UIDs over, so an old UID could point to another
  message and a move, delete or flag change would land on it. `list_recent`,
  `search_emails`, `read_email` and `get_thread` now return the folder's
  `uidvalidity`, and the 12 tools that take a UID accept it back: when the
  folder's value differs, they fail with `uidvalidity_changed` and do nothing.
  Without it, the server compares with the value the folder had when it
  handed out that UID. That value is kept per UID: a listing vouches only for
  the UIDs it returned, once it has succeeded, so an empty search or a page of
  other messages after the folder was recreated still leaves an old UID
  refused. A call that passes its own value records nothing. When a value is
  expected and the server doesn't report one, the call fails with
  `uidvalidity_unknown`.
- **The `new_uid` of a copied or moved message is tied to its folder.**
  `copy_email`, `move_email` and `delete_email` (to Trash) now return the
  destination's `new_uidvalidity` with `new_uid`, from the server's COPYUID
  reply (RFC 4315); a `new_uid` used after its folder was recreated deleted
  another message. The new UID is recorded only once the copy or move has
  completed, and only when the reply names the message that was asked for
  (alone, or as a one-UID set such as `7:7`). When a move done as COPY and
  EXPUNGE gets a COPYUID that names another message, it stops with
  `copyuid_mismatch` and keeps the original instead of removing it.

### Fixed
- **OAuth clients that check the authorization server's issuer can sign in.**
  The protected-resource metadata names this server as the authorization
  server, but the metadata served here gave Cloudflare's URL as `issuer`.
  RFC 8414 §3.3 requires them to match, and the MCP SDK (1.30) stops with
  "Authorization server metadata issuer mismatch". The `issuer` is now this
  server's URL; the access tokens are still Cloudflare's JWTs, checked here
  against Cloudflare's issuer.

- **A retried send with an `idempotency_key` can no longer go out twice.**
  When the first attempt failed while a retry was waiting, the key's lock was
  dropped as the waiting retry was being woken, and a later retry with the
  same key got a fresh lock and sent beside it. And when the call was
  cancelled after SMTP had taken the message, its result was never stored, so
  a retry sent it again. The send now runs in a task of its own that stores
  its result when it ends, even if the call that started it is gone, and
  calls with the same key wait for it and replay that result.
- **The flag tools no longer report a change they can't confirm.** After the
  STORE, the flags are read back; that read's reply was ignored, so the tools
  returned `ok: true` when the server refused it, when the reply had no FLAGS,
  when the flags read back contradicted the change, or when another client
  had just expunged the message (UID STORE on a missing UID answers OK). They
  now fail with `flags_unconfirmed`, `flags_not_applied` or
  `message_not_found`.
- **Replying to or forwarding a message with a long subject works.** Mail
  servers fold long headers onto several lines. The subject kept the line
  break, Python refused to build a header with it, and `reply_email` and
  `forward_email` failed. Header values are now unfolded when read, and a line
  break that an encoded-word decodes to becomes a space, so subjects and
  address lists in every listing also come back on one line.
- **`mark_read`, `mark_unread`, `star_email` and `unstar_email` report a
  refused change.** They returned `ok: true` even when the IMAP server refused
  the STORE, for example on a read-only folder. They now fail with
  `store_failed`.
- **`get_thread` always includes the message asked about.** A thread longer
  than `limit` was cut to its oldest messages, which could leave out the one
  requested. It now returns the `limit` messages around it.
- **An `idempotency_key` applies to one account.** In local mode all accounts
  share one caller, so reusing a key on a second account returned the first
  account's result and the second message was never sent.

## 0.7.4

Upgrading is recommended: `delete_folder` could destroy a folder together
with its mail, and credentials mode kept mailbox passwords in memory. Rebuild
the Docker image and reinstall the Claude Desktop bundle.

One change to check in integrations: when the SMTP server refuses some
recipients, `recipients` now lists only the accepted ones and the refused
ones come in `refused_recipients`.

### Security
- **`delete_folder` no longer destroys a folder that still holds mail.** IMAP
  DELETE removes every message in the folder with no copy in Trash, and the
  tool sent it whatever the folder held, although the docs said it had to be
  empty. It now checks with `STATUS (MESSAGES)` first and fails with
  `folder_not_empty` until the messages are moved or deleted. The whole
  STATUS reply is checked before its count is trusted: exactly one reply,
  well-formed per RFC 3501, naming the folder that was asked about, with one
  numeric `MESSAGES` in any letter case. A folder named like `MESSAGES 0`
  can't pass for empty, and any other reply (another folder's count, two
  attribute lists) fails with `status_unreadable` and deletes nothing. IMAP
  has no "delete if empty", so a message delivered between the check and the
  DELETE is still lost.
- **The credentials-mode login cache no longer keeps passwords.** Each
  cached login held the mailbox `Account`, password included, and expired
  entries were only cleared once 10,000 had piled up, even with
  `MCP_CREDENTIAL_CACHE_SECONDS=0`. The cache now holds only a hash and its
  expiry, drops entries as they expire, and with `0` caches nothing.

### Fixed
- **Partly refused sends are reported.** When the SMTP server refused some
  recipients and accepted the rest, the send reported every recipient as
  delivered. `recipients` now lists only the accepted ones and the new
  `refused_recipients` gives each refused address with the server's reply.
- **`list_recent` and `search_emails` with `since` no longer skip messages.**
  The date was checked after cutting the list to `limit`, so a message moved
  into the folder (new UID, older date) could take a slot, leave out valid
  messages and end pagination early. The date is now checked first.
- `docker-compose.yml` passes `MCP_CREDENTIAL_CACHE_SECONDS` to the
  container; before, setting it had no effect.
- `send_email`, `reply_email`, `forward_email` and `send_invite` are no longer
  annotated `idempotentHint: true`: only a repeated `idempotency_key` keeps a
  retry from sending again.

## 0.7.3

Security release. Upgrading is strongly recommended. Rebuild the Docker image
and reinstall the Claude Desktop bundle: bundle 0.7.2 and earlier still have
both problems below.

### Security
- **IMAP connections now verify the server's certificate and hostname.**
  `imaplib` does not verify TLS by default, so until now an attacker on the
  network path could impersonate the mail server and capture the mailbox
  password at LOGIN. Every IMAP connection, including the credentials check
  in HTTP credentials mode, now uses `ssl.create_default_context()` and fails
  before LOGIN if the chain or hostname doesn't check out. SMTP already
  verified. For a private CA, point `SSL_CERT_FILE` at a trusted bundle. (#2)
- **Moving or deleting a message no longer expunges other messages.** When
  `UID EXPUNGE` failed, the fallback was a plain `EXPUNGE`, which permanently
  removes *every* message in the folder flagged `\Deleted`, including ones
  another mail client had only marked. Now a move uses native `MOVE` when the
  server advertises it; a copy-and-remove fallback or a permanent delete
  requires UIDPLUS and removes only the requested UID. Without UIDPLUS the
  tool fails with `uidplus_required` before touching the mailbox. A rejected
  or interrupted operation is reported as an error instead of being retried
  another way. (#1, #3)

Both problems were reported and fixed by @iamtornado. Thank you!

### Fixed
- **PDF and XML parts with no file name now count as attachments.** The SAT's
  free-invoicing mails (servicioselectronicos@sat.gob.mx) send the CFDI's XML
  and PDF with neither a name nor `Content-Disposition: attachment`, so those
  mails were listed with `has_attachments: false` and their files were never
  returned. Any unnamed `application/*` or `text/xml` part is now a file, both
  in listings (BODYSTRUCTURE) and in `read_email` / `download_attachments`,
  with a generated name such as `adjunto-2.pdf`.

### Added
- `read_email` returns `mime_parts` (the message's MIME tree: type,
  disposition, file name and size of each part) and the raw `size`, to see
  why a file is or isn't listed as an attachment.
- `mcpb/`: source of the Claude Desktop extension ("Correo DMF") and
  `mcpb/build.sh` to pack it. **Bundle 0.7.2** explains Windows blocks: when
  Smart App Control, App Control for Business (WDAC), AppLocker or an
  antivirus stops one of the unsigned native DLLs uv installs (e.g.
  `_pydantic_core.pyd`), the extension log names the blocked file and the
  steps to fix it, instead of asking the user to check their internet
  connection. The log is now written as UTF-8 so Windows' own error text
  keeps its accents.

## 0.7.1

Safety and correctness release. Upgrading is strongly recommended, especially
for multi-user HTTP deployments.

### Security
- **`path` attachments can no longer read the server's files in HTTP mode.**
  Before, any authenticated user could attach e.g. `users.json` (every
  mailbox password) and mail it to themselves. `path` is now disabled in HTTP
  mode unless `MCP_ATTACHMENT_DIR` confines it to one directory; stdio mode is
  unchanged.
- **Account is resolved per HTTP request**, not from the session that
  `initialize` created, and a session can only be used by the identity that
  created it (others get 404).
- **`users.json` is re-read when it changes**: `add-user`, `rotate-token` and
  `remove-user` apply on the next request. Before, a revoked token kept working
  until the service restarted.
- `users.json` is written atomically, created 0600 and keeps its owner.
- Bearer tokens and the send-gate code are compared in constant time.

### Fixed
- **Message identifiers are real IMAP UIDs.** Before, list/search/read used
  sequence numbers while `move_email`/`delete_email` used `UID MOVE`, so a
  move or soft delete could hit a different message or silently do nothing.
- `uid` arguments accept exactly one numeric UID; ranges like `1:*` are
  rejected (previously `delete_email(uid="1:*", permanent=true)` emptied the
  folder).
- Soft delete never degrades into a permanent delete. The Trash folder comes
  from `trash_folder` (argument or account), else SPECIAL-USE `\Trash`, else
  common names; if none exists the call fails and nothing is deleted.
- Searching with accents (`Reunión`) or quotes no longer crashes (UTF-8
  `SEARCH CHARSET` with a literal, ASCII fallback).
- `reply_email` is threaded again (`In-Reply-To` + full `References` chain),
  replies to `Reply-To` when present, and `reply_all` leaves out your own
  address.
- `get_thread` finds replies, not just ancestors.
- Error hints (`Hint: call list_folders…`) now reach the model.
- Sent messages, drafts and invites carry a `Date` header; invites carry a
  `Message-ID`.
- Recipients with commas in the display name (`"Doe, John" <j@x.com>`) stay
  one recipient.
- Single-part HTML emails land in `body_html`; forwarding one keeps the HTML.
- Unknown charsets and malformed headers no longer crash `read_email`.
- ICS: parameter values quoted, lines folded at 75 octets, display names parsed.
- OAuth proxy reads the upstream `token_endpoint_auth_methods_supported`.

### Added
- **`unread_only` and `since` filters** on `list_recent` and `search_emails`.
  `since` takes an ISO date/datetime or a relative span (`30m`, `2h`, `1d`,
  `1w`) and is exact to the second (IMAP SINCE widened by a day, then filtered
  on INTERNALDATE). Every message now carries `received_at` (server receive
  time) — handy for polling workflows in n8n.
- **Credentials mode for n8n / Docker** (`MCP_AUTH_MODE=credentials`): each
  request carries the mailbox login (`X-Email-User` + `X-Email-Password`, or
  Basic auth) — n8n's MCP Client Tool "Multiple Headers Auth". No users.json,
  no passwords at rest. Logins are verified against IMAP and cached
  (`MCP_CREDENTIAL_CACHE_SECONDS`); failures are throttled per mailbox and
  globally; `MCP_ALLOWED_EMAIL_DOMAINS` and `MCP_API_KEY` narrow access
  further. Mail server fixed by `CPANEL_HOST`.
- **Dockerfile** (non-root, healthcheck) and `docker-compose.yml`, ready for
  Dokploy.
- **`has_attachments` / `attachment_count`** on every message returned by
  `list_recent`, `search_emails` and `get_thread` (read from IMAP
  BODYSTRUCTURE — no bodies downloaded) and on `read_email`. Images embedded
  in the HTML body (signature logos, `cid:`) don't count; `read_email` lists
  them with `embedded: true`. `null` means the server didn't report the
  structure.
- Emails attached to an email (message/rfc822) are listed and downloadable
  as `<subject>.eml` attachments.

### Changed
- Tools are async and run IMAP/SMTP work in threads: a slow mailbox no longer
  blocks other users or `/health`. IMAP has a socket timeout
  (`MCP_IMAP_TIMEOUT`, default 30 s).
- `read_email`, `list_recent`, `search_emails` never change flags (EXAMINE +
  `BODY.PEEK`); `read_email` no longer marks messages as read — call
  `mark_read`.
- `list_recent`/`search_emails` return `flags` per message (no `\Seen` =
  unread) and fetch headers in one round trip.
- `read_email` returns `message_id`, `in_reply_to`, `references`, `reply_to`,
  `flags`, and attachment `size` even without `include_attachments`.
- `move_email`/`copy_email`/`delete_email` return `new_uid` when the server
  reports it (COPYUID).
- `send_invite` takes `timezone`; naive times use it, then
  `MCP_DEFAULT_TIMEZONE`, then UTC.
- New account field `trash_folder` and admin flag `--trash-folder`.
- Bound to a non-loopback `MCP_HOST` without `MCP_ALLOWED_HOSTS`, the server
  no longer answers 421 to proxied / container-name requests (the SDK's
  localhost-only Host check is only applied to loopback binds).
- Multi-user server starts even with an empty `users.json` (users added later
  are picked up automatically).
- Printed `claude mcp add` commands put the URL before `--header`.
- Requires `mcp>=1.28,<2`. **mcp 2.x renamed FastMCP and breaks every earlier
  release on a fresh install** (0.7.0 declared `mcp>=1.2.0` with no upper bound).
