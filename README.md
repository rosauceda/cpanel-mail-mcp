<div align="center">

# 📬 cpanel-mail-mcp

**Give Claude, or any MCP client, a real mailbox.**<br>
Read, search, send, reply, organize and schedule over plain IMAP + SMTP.

[![PyPI](https://img.shields.io/pypi/v/cpanel-mail-mcp?label=PyPI&color=3775A9)](https://pypi.org/project/cpanel-mail-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/cpanel-mail-mcp?color=3776AB)](https://pypi.org/project/cpanel-mail-mcp/)
[![MCP tools](https://img.shields.io/badge/MCP-22%20tools-8A2BE2)](#-tools)
[![License: MIT](https://img.shields.io/badge/license-MIT-2EA44F)](LICENSE)

Works with **cPanel** · **Gmail** · **Fastmail** · **iCloud** · any provider that speaks IMAP + SMTP

[Quick start](#-quick-start) · [Pick your setup](#-pick-your-setup) · [Tools](#-tools) · [Shared server](#-run-it-as-a-shared-server) · [Troubleshooting](#-troubleshooting)

</div>

---

## 💬 What you can ask

Once it is connected, you talk to your mailbox in plain language:

> 📥 *"Show me my unread emails from the last 2 days."*<br>
> 🔎 *"Find the invoice Ana sent last week and download the PDF."*<br>
> ↩️ *"Reply to that thread saying I'll review it on Friday."*<br>
> 🗂️ *"Move every newsletter in my inbox to a folder called Newsletters."*<br>
> 📅 *"Send the team a meeting invite for Tuesday at 10:00."*

```text
 ┌──────────────────────┐        ┌───────────────────┐        ┌──────────────────────┐
 │  Claude Code         │        │                   │        │                      │
 │  Claude Desktop      │<─MCP──>│  cpanel-mail-mcp  │<─IMAP─>│  Your mail server    │
 │  n8n · Messages API  │        │    (22 tools)     │──SMTP─>│  cPanel, Gmail, ...  │
 └──────────────────────┘        └───────────────────┘        └──────────────────────┘
```

## ✨ Highlights

| 📬 Your mailbox | 🛡️ Safety | 🖥️ Deployment |
|---|---|---|
| Read, search and follow whole threads | Typed tools with read-only / destructive hints, so clients ask before acting | Runs locally over stdio: nothing to host |
| Send text, HTML, attachments and calendar invites | Optional send gate: a code the agent must pass before anything goes out | Docker image for n8n that stores **no passwords** |
| Reply and forward with threading intact | Idempotent sends: a retried request never sends twice | One server for the whole team, one token per person |
| Drafts, stars, read/unread, move, copy, delete | Deletes go to Trash; a folder is only deleted when it is empty | Optional SSO (Google, GitHub, email code) via Cloudflare Access |
| Folder create, rename, delete, with accented names | Per-caller rate limits and an attachment size cap | Several accounts from different providers at once |

See [CHANGELOG.md](CHANGELOG.md) for what changed in each release.

---

## 🚀 Quick start

Three steps to use your mailbox from Claude Code. You need [uv](https://docs.astral.sh/uv/getting-started/installation/) installed (it provides `uvx`).

### 1️⃣ Find your mail server settings

| Provider | IMAP host (port 993) | SMTP host : port | Password to use | Sent folder |
|---|---|---|---|---|
| **cPanel** / most web hosts | `mail.yourdomain.com` | `mail.yourdomain.com` : `465` | Your mailbox password | `INBOX.Sent` |
| **Gmail** | `imap.gmail.com` | `smtp.gmail.com` : `587` | An [app password](https://myaccount.google.com/apppasswords) (needs 2-Step Verification) | `[Gmail]/Sent Mail` |
| **Fastmail** | `imap.fastmail.com` | `smtp.fastmail.com` : `465` | An app password | `Sent` |
| **iCloud Mail** | `imap.mail.me.com` | `smtp.mail.me.com` : `587` | An app-specific password | `Sent Messages` |
| **Outlook / Microsoft 365** | `outlook.office365.com` | `smtp.office365.com` : `587` | See the note below | `Sent Items` |

> [!TIP]
> On cPanel, open **Email Accounts → Connect Devices** to see your exact host names.
> Not sure what your folders are called? Once connected, ask Claude to *"list my mail folders"*.
> Gmail translates folder names into your account's language.

> [!NOTE]
> Microsoft is phasing out password sign-in for IMAP and SMTP. This server signs in with a password,
> so Outlook and Microsoft 365 only work where your account or tenant still allows it.

Port `465` uses SSL from the start; any other SMTP port (usually `587`) upgrades with STARTTLS.

### 2️⃣ Add it to Claude Code

```bash
claude mcp add cpanel-mail \
  -e CPANEL_USER=you@yourdomain.com \
  -e CPANEL_PASS='your_password' \
  -e CPANEL_IMAP_HOST=mail.yourdomain.com \
  -e CPANEL_SMTP_HOST=mail.yourdomain.com \
  -e CPANEL_SENT_FOLDER=INBOX.Sent \
  -- uvx cpanel-mail-mcp
```

Swap in the values from the table. For Gmail or iCloud, also add `-e CPANEL_SMTP_PORT=587`.

<details>
<summary>Prefer <code>pipx</code>?</summary>

```bash
pipx install cpanel-mail-mcp
claude mcp add cpanel-mail \
  -e CPANEL_USER=you@yourdomain.com -e CPANEL_PASS='...' \
  -e CPANEL_IMAP_HOST=mail.yourdomain.com -e CPANEL_SMTP_HOST=mail.yourdomain.com \
  -- cpanel-mail-mcp
```

</details>

### 3️⃣ Check it and say hello

```bash
claude mcp list        # cpanel-mail should show ✔ Connected
```

Then, in Claude Code: *"List my 5 most recent emails."* 🎉

---

## 🧭 Pick your setup

| I want to… | Use | How it signs in | Guide |
|---|---|---|---|
| 💻 Use my mailbox from Claude Code on my computer | Local server (stdio) | Your password, kept in `~/.claude.json` | [Quick start](#-quick-start) |
| 🖱️ Install it in Claude Desktop without a terminal | Desktop extension (`.mcpb`) | Your password, kept encrypted in the system keychain | [Desktop extension](#-claude-desktop-extension) |
| ⚙️ Connect n8n or another automation tool | Docker, credentials mode | Each request carries the mailbox login; **nothing stored** | [Docker + n8n](#-docker--dokploy--n8n) |
| 👥 Share one server with my team | Multi-user server | One bearer token per person | [Team server](#-team-server-multi-user) |
| 🔒 Run a private HTTP endpoint just for me | Single-tenant server | One bearer token | [Just me](#-just-me-single-tenant) |
| 🪪 Let people sign in with Google or GitHub | Team server + Cloudflare Access | OAuth 2.1 / SSO | [OAuth](#-oauth-21-via-cloudflare-access) |

---

## ⚙️ Configuration

There are three ways to describe your accounts. The server uses the first one it finds:

| # | Option | Best for |
|---|---|---|
| 1 | `EMAIL_ACCOUNTS_JSON`: a JSON list in an env var | Several accounts |
| 2 | `EMAIL_ACCOUNTS_FILE`: path to a JSON file with the same list | Several accounts, kept out of your shell |
| 3 | `CPANEL_USER`, `CPANEL_PASS`, `CPANEL_IMAP_HOST`, … | One account (what the quick start uses) |

**Several accounts at once:**

```bash
export EMAIL_ACCOUNTS_JSON='[
  {"name":"work","user":"me@work.com","password":"...",
   "smtp_host":"mail.work.com","imap_host":"mail.work.com",
   "sent_folder":"INBOX.Sent"},
  {"name":"gmail","user":"me@gmail.com","password":"app_pass",
   "smtp_host":"smtp.gmail.com","smtp_port":587,
   "imap_host":"imap.gmail.com","sent_folder":"[Gmail]/Sent Mail"}
]'
```

Every tool takes an optional `account` (for example `"gmail"`); leave it out to use the first account.
In multi-user server mode it is ignored: the caller's token decides the mailbox.

<details>
<summary><b>📋 All account fields</b></summary>

| Field | Required | Default | What it is |
|---|---|---|---|
| `name` | no | `user` | Short handle you pass as `account` |
| `user` | **yes** | — | Mailbox login, usually the full address |
| `password` | **yes** | — | Mailbox or app password |
| `smtp_host` | **yes** | — | Outgoing server |
| `smtp_port` | no | `465` | `465` = SSL, anything else = STARTTLS |
| `imap_host` | **yes** | — | Incoming server |
| `imap_port` | no | `993` | IMAP over SSL |
| `sent_folder` | no | `Sent` | Where sent mail is saved |
| `drafts_folder` | no | `Drafts` | Where `save_draft` writes |
| `save_to_sent` | no | `true` | Save a copy of every sent message |
| `from_name` | no | — | Display name in `From:` |
| `sso_emails` | no | `[]` | OAuth mode only: other login addresses (e.g. `me@gmail.com`) that map to this mailbox |
| `trash_folder` | no | auto-detect | Uses the server's `\Trash` folder, then common names |

The single-account variables have the same names in upper case with a `CPANEL_` prefix:
`CPANEL_SMTP_PORT`, `CPANEL_SENT_FOLDER`, `CPANEL_FROM_NAME`, and so on. See [`.env.example`](.env.example).

</details>

<details>
<summary><b>📄 Loading a <code>.env</code> file</b></summary>

The server loads `.env` from the current working directory. To use another file:

```bash
export EMAIL_ENV_FILE=/absolute/path/to/.env
```

</details>

---

## 🧰 Tools

22 tools, one per operation. Each has a typed input and output schema and hints that tell your client
whether it only reads, changes your mailbox, or sends and deletes, so the client can ask before acting.

**Legend:** 🟢 only reads · 🟡 changes your mailbox · 🔴 sends mail or deletes

### 📖 Read & search

| | Tool | What it does |
|---|---|---|
| 🟢 | `list_accounts` | Accounts you can use (no secrets shown) |
| 🟢 | `list_folders` | Every folder, with accented names decoded |
| 🟢 | `list_recent` | Latest messages, paginated; filter by `unread_only` or `since` (`2h`, `1d`, an ISO date) |
| 🟢 | `search_emails` | Search by from, to, subject, body or any text, accents included (`Reunión`) |
| 🟢 | `read_email` | Headers and body; attachments optional, as base64 |
| 🟢 | `download_attachments` | Attachments of one message, filtered by name |
| 🟢 | `get_thread` | The whole conversation around a message |

### ✉️ Write & send

| | Tool | What it does |
|---|---|---|
| 🔴 | `send_email` | New message: text, HTML or both, attachments, saved to Sent |
| 🔴 | `reply_email` | Reply or reply-all, keeping the thread together |
| 🔴 | `forward_email` | Forward with the original quoted and its attachments re-attached |
| 🔴 | `send_invite` | Calendar invite with Accept / Decline buttons (`.ics`) |
| 🟡 | `save_draft` | Save a draft to the Drafts folder |

### 🏷️ Organize

| | Tool | What it does |
|---|---|---|
| 🟡 | `mark_read` / `mark_unread` | Toggle read status |
| 🟡 | `star_email` / `unstar_email` | Toggle the star (flag) |
| 🟡 | `move_email` | Move to another folder |
| 🟡 | `copy_email` | Copy to another folder |
| 🔴 | `delete_email` | Move to Trash, or erase for good with `permanent=true` |

### 📁 Folders

| | Tool | What it does |
|---|---|---|
| 🟡 | `create_folder` | Create and subscribe to a folder |
| 🟡 | `rename_folder` | Rename a folder |
| 🔴 | `delete_folder` | Delete a folder; refused while it still holds messages |

### 💡 Good to know

* 🔢 **Stable IDs.** Every `uid` is a real IMAP UID, safe to reuse across calls and sessions. Tools take one UID at a time; ranges like `1:*` are refused.
* 🛑 **No acting on a recreated folder.** A folder deleted and created again reuses UIDs for other messages. Listings return the folder's `uidvalidity` (and copies and moves return the destination's `new_uidvalidity` with `new_uid`); pass it back with the UID and the call fails with `uidvalidity_changed` instead of touching another message. Without it, the server compares with the value the folder had when it handed out that UID.
* 👀 **Reading doesn't mark as read.** `read_email` leaves the message unread; call `mark_read` for that.
* 📎 **Attachments at a glance.** Listings include `has_attachments` and `attachment_count` without downloading anything. Logos embedded in a signature don't count; `read_email` lists them with `embedded: true`.

<details>
<summary><b>📎 Example: send a message with attachments</b></summary>

```json
{
  "tool": "send_email",
  "arguments": {
    "to": "someone@example.com",
    "subject": "Report",
    "text": "See attached.",
    "html": "<p>See <b>attached</b>.</p>",
    "attachments": [
      {"name": "report.pdf", "content_base64": "JVBERi0xLjc..."},
      {"name": "note.txt", "content": "hi from inline"}
    ],
    "idempotency_key": "report-2026-07-20-A"
  }
}
```

An attachment can be given three ways:

| Shape | Use it for |
|---|---|
| `{"name": "x.bin", "content_base64": "..."}` | Any file, as base64 |
| `{"name": "x.txt", "content": "hello", "mime": "text/plain"}` | Plain text (`mime` is optional) |
| `{"path": "/local/file.pdf", "name": "renamed.pdf"}` | A file on disk (`name` is optional) |

Files on disk work in local (stdio) mode. Over HTTP they are **off** unless `MCP_ATTACHMENT_DIR` is set,
and then only files inside that folder are allowed: remote callers must never read the server's own files.

The total size is capped by `MCP_MAX_ATTACHMENT_MB` (default 25 MB).

</details>

<details>
<summary><b>📅 Calendar invite times</b></summary>

`send_invite` accepts ISO 8601 with an offset (`2026-10-01T10:00:00-06:00`) or a plain `YYYY-MM-DD HH:MM`.
A plain time is read in the `timezone` argument (an IANA name such as `America/Mexico_City`),
else in `MCP_DEFAULT_TIMEZONE`, else in UTC.

</details>

<details>
<summary><b>🔁 Safe retries (idempotent sends)</b></summary>

`send_email`, `reply_email`, `forward_email` and `send_invite` accept an `idempotency_key`. A second call
with the same key from the same caller within 5 minutes returns the first response
(`idempotent_replay: true`) instead of sending again, even when both calls arrive at once.

Without a key every call sends again, which is why these tools are marked `idempotentHint: false`.

</details>

<details>
<summary><b>🚫 When some recipients are refused</b></summary>

If the mail server refuses some recipients and accepts the rest, the message still goes to the accepted ones:
`recipients` lists them and `refused_recipients` maps each refused address to the server's reply
(`550 5.1.1 No such user`). Sending again would deliver it twice to the others.

If every recipient is refused, the tool fails and nothing is sent.

</details>

<details>
<summary><b>🧵 How replies and forwards keep the thread</b></summary>

`reply_email` copies the original `Message-ID` into `In-Reply-To` and appends it to `References`, so mail
clients group the conversation. It goes to the original `Reply-To` when there is one, else to `From`;
`reply_all` adds the original To and Cc, minus your own address.

`forward_email` adds a `Fwd:` prefix, quotes the original headers and body, and re-attaches the original attachments.

</details>

<details>
<summary><b>🗑️ How moves and deletes stay safe</b></summary>

* `delete_email` moves the message to Trash. It never erases on its own: if no Trash folder can be found it
  stops and leaves the message alone. Erasing for good takes `permanent=true`.
* A move uses the server's native MOVE when it has one, otherwise COPY plus a cleanup limited to that one UID.
  A move without native MOVE, and a permanent delete, need the server's UIDPLUS extension.
* If a move fails after copying, or the connection drops in the middle of a change, check both folders before retrying.
* `delete_folder` asks the server how many messages the folder holds and refuses unless the answer is clearly zero.
  The check and the delete are two separate commands (IMAP has no "delete if empty"), so a message delivered in
  between is deleted with the folder: stop any filter that delivers to a folder before deleting it.

</details>

<details>
<summary><b>⏱️ Rate limits</b></summary>

Each caller gets a sliding window:

| Bucket | Tools | Default |
|---|---|---|
| **send** | send, reply, forward, invite, draft | 30 / min |
| **read** | everything else | 300 / min |

Tune with `MCP_RATE_LIMIT_SEND_PER_MIN` and `MCP_RATE_LIMIT_READ_PER_MIN`. Over the limit, the tool returns an
error with `retry_after_seconds`.

</details>

---

## 🧩 Claude Desktop extension

[`mcpb/`](mcpb/) holds a one-click extension for Claude Desktop. The person installing it types their email
address, password and mail server; the password is kept encrypted in the system keychain.

```bash
./mcpb/build.sh        # → dist/cpanel-mail-mcp-<version>.mcpb
```

Double-click the `.mcpb` file to install it. Build details and Windows troubleshooting are in [mcpb/README.md](mcpb/README.md).

---

## 🌐 Run it as a shared server

By default the server runs over **stdio**: your MCP client starts it for each session. To run it all the time
as an HTTPS endpoint, pick one of the shapes below. In every shape:

| Endpoint | What it does |
|---|---|
| `POST /mcp` | MCP Streamable HTTP transport (needs auth) |
| `GET /health` | Returns `ok`, for proxy and container health checks |

### 🐳 Docker / Dokploy + n8n

The image runs in **credentials mode**: every request carries the mailbox login, so there are no users to
register and **no passwords stored on the server**. Each n8n credential is one mailbox.

**1. Start the container**

```bash
docker build -t cpanel-mail-mcp .
docker run -d -p 8080:8080 \
  -e CPANEL_HOST=mail.yourdomain.com \
  -e MCP_ALLOWED_EMAIL_DOMAINS=yourdomain.com \
  cpanel-mail-mcp
curl -s localhost:8080/health      # → ok
```

Or with Compose: `CPANEL_HOST=mail.yourdomain.com docker compose up -d --build` (see [`docker-compose.yml`](docker-compose.yml)).

On **Dokploy**, create an *Application* from this repo with build type **Dockerfile** and set the variables below.
Keep it internal (n8n on the same Dokploy reaches it at `http://<app-name>:8080/mcp`) or give it a domain.

| Variable | Required | What it does |
|---|---|---|
| `CPANEL_HOST` | **yes** | Your mail server (use `CPANEL_IMAP_HOST` / `CPANEL_SMTP_HOST` to split them) |
| `MCP_ALLOWED_EMAIL_DOMAINS` | recommended | Comma-separated domains whose addresses may sign in |
| `MCP_API_KEY` | if public | Extra shared secret, sent as `X-API-Key` |
| `MCP_CREDENTIAL_CACHE_SECONDS` | no | How long a verified login is remembered (default `600`, `0` = never). Only a hash is kept, never the password |
| `CPANEL_IMAP_PORT`, `CPANEL_SMTP_PORT`, `CPANEL_SENT_FOLDER`, `CPANEL_DRAFTS_FOLDER`, `CPANEL_TRASH_FOLDER` | no | Same defaults as the cPanel setup |

**2. Connect n8n:** add **AI Agent → Tool → MCP Client Tool** and fill in:

| n8n field | Value |
|---|---|
| Endpoint | `http://<app-name>:8080/mcp` (internal) or `https://mcp.yourdomain.com/mcp` |
| Server Transport | **HTTP Streamable** |
| Authentication | **Multiple Headers Auth**: `X-Email-User` = the mailbox, `X-Email-Password` = its password (plus `X-API-Key` if you set one) |
| Tools to include | **All** (22 tools) |

`Authorization: Basic base64(user:password)` works too.

> [!NOTE]
> The server checks the TLS certificate and host name of your mail server. A login is checked against IMAP once
> and then cached; wrong passwords are throttled per mailbox (5 per 15 minutes) and overall, so the endpoint
> can't be used to guess passwords.

### 👥 Team server (multi-user)

One server, many people. Each person gets their own bearer token and can only reach their own mailbox.
Adding, rotating or removing a user takes effect on the next request, with no restart.

**1. Install** on a Debian or Ubuntu LXC or VM, as root:

```bash
apt install -y curl
curl -fsSL https://raw.githubusercontent.com/rosauceda/cpanel-mail-mcp/main/deploy/install.sh | bash
```

**2. Start it** (log out and back in first, so `EMAIL_USERS_FILE` is set):

```bash
systemctl enable --now cpanel-mail-mcp
```

**3. Add a user.** It asks for the mailbox password and prints that person's token **once**:

```bash
cpanel-mail-mcp admin add-user --email juan@yourdomain.com --host mail.yourdomain.com
```

**4. Each person connects** from their own Claude Code. The URL goes **before** `--header`:

```bash
claude mcp add --transport http --scope user cpanel-mail \
  https://mcp.yourdomain.com/mcp \
  --header "Authorization: Bearer <THEIR_TOKEN>"
```

The full guide covers the admin commands, Cloudflare Tunnel, the systemd unit, upgrades and migration:
[`deploy/README.md`](deploy/README.md).

### 🔒 Just me (single-tenant)

```bash
export MCP_TRANSPORT=streamable-http
export MCP_HOST=127.0.0.1
export MCP_PORT=8080
export MCP_AUTH_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
export EMAIL_ACCOUNTS_JSON='[{...one account...}]'   # or EMAIL_ACCOUNTS_FILE
cpanel-mail-mcp
```

### 🪪 OAuth 2.1 via Cloudflare Access

Optional, on top of the team server, for clients that require OAuth. Cloudflare Access handles the sign-in
(Google, GitHub or an emailed code), the server checks the resulting token and maps its `email` to an account.

<details>
<summary><b>Variables and endpoints</b></summary>

| Variable | What it is |
|---|---|
| `CF_ACCESS_AUD` | Audience tag / SaaS app Client ID |
| `CF_ACCESS_OIDC_ISSUER` | Full Cloudflare OIDC issuer URL |
| `MCP_OAUTH_UPSTREAM_ISSUER` | Same as above; turns on client registration |
| `MCP_OAUTH_CLIENT_ID` | SaaS app Client ID |
| `MCP_OAUTH_CLIENT_SECRET` | SaaS app Client Secret; it never leaves the server |
| `MCP_RESOURCE_URL` | Public URL of this server |

The server then also exposes:

* `GET /.well-known/oauth-protected-resource` (RFC 9728), at the root and under `/mcp`
* `GET /.well-known/oauth-authorization-server` (RFC 8414), pointing registration and token exchange at this server
* `POST /register` (RFC 7591 Dynamic Client Registration), which hands out the Cloudflare Client ID as a public client
* `POST /token`, which takes the code exchange (PKCE required) or a refresh, adds the client secret and forwards it to Cloudflare
* `WWW-Authenticate: Bearer realm="mcp", resource_metadata="..."` on 401 responses

> [!IMPORTANT]
> Up to 0.7.4, `/register` handed the client secret to anyone who asked. If you ran one of those
> versions with OAuth on, rotate the secret in Cloudflare after upgrading.

If someone's sign-in address differs from their mailbox (signing in as `me@gmail.com` to reach `me@company.com`),
list it in the account's `sso_emails`.

</details>

Step-by-step setup (Cloudflare dashboard, systemd env file, ingress):
[`deploy/README.md`](deploy/README.md#cloudflare-access-oidc-optional-but-recommended-for-team-use).

---

## ✅ Client compatibility

| Client | Sign-in | Status |
|---|---|---|
| Claude Code CLI (`--transport http` + bearer header) | Team server token | ✅ Works |
| Claude Code CLI + OAuth (`--client-id` / `--client-secret`) | OAuth 2.1, static credentials | ✅ Works |
| Claude Desktop | `.mcpb` extension (local) | ✅ Works |
| Anthropic Messages API (`mcp_servers` + `authorization_token`) | Static bearer token | ✅ Works |
| n8n MCP Client Tool | Credentials mode | ✅ Works |
| claude.ai Custom Connector (web) | OAuth 2.1 via Cloudflare Access | ⚠️ Beta, see below |

<details>
<summary><b>⚠️ claude.ai Custom Connector: known issue</b></summary>

Custom Connectors are still in beta. Up to 0.6.x the server exposed a single dispatcher tool with a generic
`params: dict`, and the claude.ai setup failed with an opaque `ofid_...` reference before the OAuth window opened.
Since 0.7.0 there are 22 separately typed tools with output schemas and hints, which may help.

Up to 0.7.4 the OAuth metadata also gave Cloudflare's URL as `issuer` instead of this server's, which clients
that follow RFC 8414 refuse. That may be what broke the setup; 0.7.5 fixes it.

If setup still fails:

* Fill in the **OAuth Client ID** and **OAuth Client Secret** fields with your Cloudflare Access SaaS app's values.
  Leaving them empty relies on client registration, which this server proxies but the claude.ai setup may still fail on.
* Send the exact `ofid_...` reference from the error to Anthropic support: only they can see what failed.
* Meanwhile, use the Claude Code CLI or the Messages API with a static `authorization_token`.

</details>

---

## 🛡️ Safety & security

**Send gate.** Recommended whenever an agent has this tool. Set a code:

```bash
export EMAIL_SEND_CONFIRMATION_CODE=please-send
```

From then on, `send_email`, `reply_email`, `forward_email` and `send_invite` refuse to send unless the call
includes `confirm: "please-send"`.

**Good habits:**

* 🙈 `.env` is git-ignored. Never commit it.
* 📮 Prefer a **dedicated mailbox** (e.g. `mcp@yourdomain.com`) with a small quota.
* 🔑 Where your provider offers **app passwords** (Gmail, Fastmail, iCloud), use one instead of your main password.
* 🗝️ Env vars passed to `claude mcp add` end up in `~/.claude.json`: treat that file like a keychain.

Found a vulnerability? Please report it privately, as described in [SECURITY.md](SECURITY.md).

---

## 🩺 Troubleshooting

| Symptom | What to try |
|---|---|
| **Login fails** on Gmail, Fastmail or iCloud | Use an app password, not your normal one. Gmail needs 2-Step Verification turned on first. |
| **Mail is sent but missing from Sent** | The reply shows `saved_to_sent` with an error. Set `sent_folder` (`CPANEL_SENT_FOLDER`) to the real name: `INBOX.Sent` on cPanel. Ask for your folder list if unsure. |
| **SMTP connection hangs or fails** | Match the port to the provider: `465` for SSL, `587` for STARTTLS. |
| **`send blocked by EMAIL_SEND_CONFIRMATION_CODE gate`** | The send gate is on: pass `confirm` with the code. |
| **`HTTP mode needs auth`** at startup | Choose a sign-in mode: `MCP_AUTH_MODE=credentials`, `EMAIL_USERS_FILE` (team) or `MCP_AUTH_TOKEN` (just you). |
| **`claude mcp add` with `--header` fails** | Put the server URL before `--header`: the flag takes several values and swallows what follows it. |
| **A tool says to retry later** | You hit the rate limit: wait `retry_after_seconds`. |
| **"Windows blocked one of its components"** (Desktop extension) | Smart App Control or a company policy blocks the extension's libraries. See [mcpb/README.md](mcpb/README.md). |

---

## 🛠️ Development

```bash
git clone https://github.com/rosauceda/cpanel-mail-mcp
cd cpanel-mail-mcp
python -m venv .venv && source .venv/bin/activate
pip install -e . pytest
cp .env.example .env         # then fill it in
cpanel-mail-mcp              # runs the stdio server (or: python -m cpanel_mail_mcp)
pytest                       # runs the test suite
```

## 📄 License

MIT. See [LICENSE](LICENSE).
