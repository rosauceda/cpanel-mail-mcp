"""Pydantic input/output models for MCP tool schemas.

Every tool declares typed inputs and (where useful) typed outputs. FastMCP
turns these into JSON Schema for `tools/list` and validates client calls
against them, and modern MCP clients render `structuredContent` from the
declared output shape.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# ── Common output shapes ───────────────────────────────────────────────


class AccountInfo(BaseModel):
    name: str
    user: str
    smtp_host: str
    imap_host: str
    sent_folder: str
    drafts_folder: str
    trash_folder: str | None = Field(
        default=None, description="Configured Trash folder; null = auto-detected on delete."
    )


class ListAccountsResult(BaseModel):
    accounts: list[AccountInfo]


class FolderInfo(BaseModel):
    name: str = Field(description="Decoded folder name (UTF-7 → Unicode).")
    raw: str = Field(description="Wire-format name (may be UTF-7 encoded).")
    delimiter: str
    flags: str


class ListFoldersResult(BaseModel):
    account: str
    folders: list[FolderInfo]


class MessageSummary(BaseModel):
    uid: str = Field(description="IMAP UID — stable identifier to pass to other tools.")
    from_: str = Field(alias="from")
    to: str
    cc: str = ""
    subject: str
    date: str | None = None
    received_at: str | None = Field(
        default=None, description="When the mail server received it (IMAP INTERNALDATE), ISO 8601."
    )
    flags: list[str] = Field(
        default_factory=list,
        description="IMAP flags, e.g. \\Seen (read), \\Flagged (starred). No \\Seen = unread.",
    )
    has_attachments: bool | None = Field(
        default=None,
        description="True if the message carries files (images embedded in the HTML "
                    "body aren't counted). null = the server didn't report its structure.",
    )
    attachment_count: int | None = None

    model_config = {"populate_by_name": True}


class ListRecentResult(BaseModel):
    account: str
    folder: str
    messages: list[MessageSummary]
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Pass as `cursor` to the next `list_recent` call to fetch the "
            "previous page (older messages). null when there are no more."
        ),
    )
    uidvalidity: str | None = Field(
        default=None,
        description="The folder's UIDVALIDITY. Pass it as `uidvalidity` along with these UIDs: "
                    "if the folder is recreated meanwhile, the call fails instead of acting on "
                    "another message.",
    )


class SearchResult(BaseModel):
    account: str
    folder: str
    field: str
    query: str
    results: list[MessageSummary]
    uidvalidity: str | None = Field(
        default=None,
        description="The folder's UIDVALIDITY. Pass it as `uidvalidity` along with these UIDs: "
                    "if the folder is recreated meanwhile, the call fails instead of acting on "
                    "another message.",
    )


class AttachmentMeta(BaseModel):
    filename: str
    mime: str
    size: int | None = None
    embedded: bool = Field(
        default=False,
        description="True for images embedded in the HTML body (e.g. signature logos), not real files.",
    )
    content_base64: str | None = Field(
        default=None,
        description="Base64-encoded content. Only populated when include_attachments=true.",
    )


class MimePartInfo(BaseModel):
    """One node of the message's MIME tree, for diagnosing how files arrive."""
    depth: int
    type: str
    disposition: str | None = None
    filename: str | None = None
    size: int | None = Field(default=None, description="Decoded bytes (leaf parts only).")
    content_id: bool = False


class ReadEmailResult(BaseModel):
    uid: str
    uidvalidity: str | None = Field(
        default=None,
        description="The folder's UIDVALIDITY. Pass it as `uidvalidity` along with these UIDs: "
                    "if the folder is recreated meanwhile, the call fails instead of acting on "
                    "another message.",
    )
    from_: str = Field(alias="from")
    to: str
    cc: str = ""
    subject: str
    date: str | None = None
    message_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    reply_to: str | None = None
    flags: list[str] = Field(default_factory=list)
    has_attachments: bool = False
    attachment_count: int = 0
    body_text: str
    body_html: str
    attachments: list[AttachmentMeta]
    mime_parts: list[MimePartInfo] = Field(
        default_factory=list,
        description="The message's MIME tree (type, disposition, file name, size), "
                    "to see why a file is or isn't listed as an attachment.",
    )
    size: int | None = Field(default=None, description="Raw message size in bytes.")

    model_config = {"populate_by_name": True}


class DownloadAttachmentsResult(BaseModel):
    account: str
    uid: str
    folder: str
    attachments: list[AttachmentMeta]


class SendResult(BaseModel):
    ok: bool
    account: str
    recipients: list[str] = Field(description="Addresses the SMTP server accepted the message for.")
    refused_recipients: dict[str, str] = Field(
        default_factory=dict,
        description="Addresses the SMTP server refused, with its reply (e.g. '550 5.1.1 "
                    "No such user'). The message was NOT sent to them; it was sent to "
                    "`recipients`, so don't resend to those.",
    )
    message_id: str | None = None
    saved_to_sent: dict | None = None
    idempotent_replay: bool = Field(
        default=False,
        description="True when this response was replayed from an earlier identical call within the idempotency window.",
    )


class SaveDraftResult(BaseModel):
    ok: bool
    account: str
    folder: str
    response: str | None = None
    error: str | None = None


class FlagResult(BaseModel):
    ok: bool
    account: str
    uid: str
    folder: str
    flags_after: list[str] = []


class MoveResult(BaseModel):
    ok: bool
    account: str
    uid: str
    source_folder: str
    destination_folder: str
    new_uid: str | None = Field(
        default=None, description="UID in the destination folder, when the server reports it."
    )
    new_uidvalidity: str | None = Field(
        default=None,
        description="The destination folder's `uidvalidity` for `new_uid`: pass it as "
                    "`uidvalidity` with that UID.",
    )
    method: str | None = None


class DeleteResult(BaseModel):
    ok: bool
    account: str
    uid: str
    folder: str
    permanently_deleted: bool = Field(
        description="True if hard-deleted (Expunge). False if only moved to Trash."
    )
    moved_to: str | None = None
    new_uid: str | None = Field(
        default=None, description="UID in the Trash folder, when the server reports it."
    )
    new_uidvalidity: str | None = Field(
        default=None,
        description="The Trash folder's `uidvalidity` for `new_uid`: pass it as "
                    "`uidvalidity` with that UID.",
    )


class FolderMutationResult(BaseModel):
    ok: bool
    account: str
    folder: str
    action: Literal["create", "delete", "rename"]
    new_name: str | None = None


class ThreadResult(BaseModel):
    account: str
    folder: str
    root_uid: str
    subject: str
    messages: list[MessageSummary]
    uidvalidity: str | None = Field(
        default=None,
        description="The folder's UIDVALIDITY. Pass it as `uidvalidity` along with these UIDs: "
                    "if the folder is recreated meanwhile, the call fails instead of acting on "
                    "another message.",
    )
