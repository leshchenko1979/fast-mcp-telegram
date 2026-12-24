"""
Reusable Annotated parameter types for MCP tool JSON schemas.

Field descriptions are surfaced to MCP clients for LLM tool selection and argument filling.
Narrative tool documentation: https://github.com/leshchenko1979/fast-mcp-telegram/blob/main/docs/Tools-Reference.md

Optional parameters: use a plain type (e.g. ``str``, ``int``) with ``= None`` at the tool
signature — do not annotate ``T | None`` so MCP clients get simpler JSON Schema without
``anyOf`` null branches.
"""

from typing import Annotated, Literal

from pydantic import Field

# --- Shared across tools ---

ChatId = Annotated[
    str,
    Field(
        description=(
            "Target chat: numeric id (e.g. -100…), username without @, or 'me' for Saved Messages."
        )
    ),
]

MinDate = Annotated[
    str,
    Field(
        description=(
            "Inclusive minimum date filter (ISO 8601 date or datetime). "
            "Omit for no lower bound."
        )
    ),
]

MaxDate = Annotated[
    str,
    Field(
        description=(
            "Inclusive maximum date filter (ISO 8601 date or datetime). "
            "Omit for no upper bound."
        )
    ),
]

ChatTypeComma = Annotated[
    str,
    Field(
        description=(
            "Comma-separated chat kinds: private, bot, group, channel. "
            "Case-insensitive; extra spaces allowed."
        )
    ),
]

PublicFilter = Annotated[
    bool,
    Field(
        description=(
            "If true, prefer chats with a public username; if false, without. "
            "Does not apply to private DMs. Omit to skip this filter."
        )
    ),
]

# Same recommendation text; distinct Annotated names preserve schema clarity at call sites.
_RECOMMENDED_LIMIT_SUFFIX = " (recommended 50 or less)."

LimitMessages = Annotated[
    int,
    Field(description=f"Maximum messages to return{_RECOMMENDED_LIMIT_SUFFIX}"),
]

LimitChats = Annotated[
    int,
    Field(description=f"Maximum chats to return{_RECOMMENDED_LIMIT_SUFFIX}"),
]

AutoExpandBatches = Annotated[
    int,
    Field(
        description=(
            "Extra search batches to run when filters narrow results. "
            "Higher values may return more matches at the cost of latency."
        )
    ),
]

IncludeTotalCount = Annotated[
    bool,
    Field(
        description=(
            "If true, response may include total_count where supported "
            "(per-chat search; ignored for global search)."
        )
    ),
]

MessageBody = Annotated[
    str,
    Field(description="Message text. When sending files, used as caption."),
]

ParseMode = Annotated[
    Literal["markdown", "html", "auto", "rich"],
    Field(
        description=(
            "'markdown'/'html'/'auto': classic entity formatting (auto detects). "
            "'rich': Telegram Rich Message document; dialect auto-detected "
            "(known HTML tags outside code → rich HTML, else rich markdown). "
            "Default is 'auto'. parse_mode='rich' cannot be combined with files."
        )
    ),
]


FilesListParam = Annotated[
    list[str],
    Field(
        description=(
            "List of attachment URLs, local paths, or data URIs (one or more strings). "
            "data: URIs (data:<mime>;base64,<payload>) work in all server modes; "
            "local paths work in stdio mode only."
        )
    ),
]

ReplyToId = Annotated[
    int,
    Field(
        description=(
            "Telegram message id to reply to. For forums, topic root id; "
            "for channel posts, post id (may create a comment). Omit for a new top-level message."
        )
    ),
]

MessageIdInChat = Annotated[
    int,
    Field(
        description="Message id in this chat to edit (from get_messages or Telegram)."
    ),
]

ScheduleDate = Annotated[
    str,
    Field(
        description=(
            "ISO 8601 instant at which Telegram should deliver the message, "
            "e.g. '2026-10-20T09:00:00Z' or '2026-10-20T12:00:00+03:00'. Must be in "
            "the future. On send: queues the message instead of delivering now. On "
            "edit: reschedules an already-queued message."
        )
    ),
]

SaveAsDraft = Annotated[
    bool,
    Field(
        description=(
            "If true, save the text as the chat's draft instead of sending it "
            "(an empty text clears the existing draft). User sessions only "
            "— bot accounts cannot call messages.saveDraft. Cannot be combined "
            "with schedule_date, files, or parse_mode='rich'."
        )
    ),
]

MessageIds = Annotated[
    list[int],
    Field(
        description=(
            "Exact message ids to fetch. Mutually exclusive with query and reply_to_id."
        )
    ),
]

# --- Query / search parameters ---

QueryGlobal = Annotated[
    str,
    Field(
        description=(
            "Search terms, comma-separated for multiple terms (OR-style global search). Required."
        )
    ),
]

QueryInChat = Annotated[
    str,
    Field(
        description=(
            "Search within this chat only; comma-separated terms. "
            "Omit to browse latest or use message_ids / reply_to_id modes."
        )
    ),
]

ReplyToForThread = Annotated[
    int,
    Field(
        description=(
            "Anchor message id: channel post id, forum topic_id from get_chat_info, "
            "or a message id for direct replies. Use with thread_scope."
        )
    ),
]

ThreadScope = Annotated[
    Literal["auto", "full", "direct"],
    Field(
        description=(
            "Only with reply_to_id. auto: full forum topic (topic_id) or channel "
            "comment thread via getReplies; else direct replies. full: nested branch "
            "under a message id (forum in-topic uses search window, not whole topic); "
            "supergroup threads use search top_msg_id. direct: immediate replies only."
        )
    ),
]

QueryFindChats = Annotated[
    str,
    Field(
        description=(
            "Name, username (no @), phone (+country…), or comma-separated usernames for batch lookup. "
            "Example: 'alice,bob,charlie'. "
            "Required for global search unless you use min_date/max_date or folder alone."
        )
    ),
]

FromUser = Annotated[
    str,
    Field(
        description=(
            "Only return messages from this sender. "
            "Not a display-name or contact-name search — bare strings resolve like chat_id "
            "via get_entity (usernames are case-insensitive and may match an unrelated channel). "
            "Prefer @username, phone (+…), or numeric user id. "
            "Also accepts 'me', 'self', t.me URL, -100 prefixed id. "
            "Uses Telegram's native from_id server-side filter (per-chat search only)."
        )
    ),
]

ContextWindow = Annotated[
    int,
    Field(
        ge=0,
        le=10,
        description=(
            "Number of surrounding messages to include as context for each search result. "
            "0 = disabled (default). 1-10 = include N messages before and N after each result. "
            "Also fetches the message being replied to and top replies (if include_replies=true). "
            "Requires chat_id. Disabled when result count exceeds cost-based caps."
        ),
    ),
]

IncludeReplies = Annotated[
    bool,
    Field(
        description=(
            "If true, fetch up to 5 direct replies per search result and attach as replies. "
            "Each result costs one API call (not batchable). Default: false."
        )
    ),
]

FilterParam = Annotated[
    str,
    Field(
        description=(
            "Telegram folder name (case-insensitive exact match after normalization). "
            'In Telegram\'s UI these are called folders; internally they are "dialog filters" — '
            "saved filter presets that group chats by custom criteria (pinned, unread, business, etc.). "
            "See Filters-vs-Folders.md for the technical distinction."
        )
    ),
]

# --- get_chat_info ---

TopicsLimit = Annotated[
    int,
    Field(description="Max forum topics to list when the chat is a forum."),
]

CommonChatsLimit = Annotated[
    int,
    Field(description="Max common groups to list for user targets."),
]

# --- send_message_to_phone ---

PhoneE164 = Annotated[
    str,
    Field(
        description="E.164 phone number with country code, e.g. +1234567890 (must be on Telegram)."
    ),
]

ContactFirstName = Annotated[
    str,
    Field(description="First name when creating a temporary contact."),
]

ContactLastName = Annotated[
    str,
    Field(description="Last name when creating a temporary contact."),
]

RemoveIfNew = Annotated[
    bool,
    Field(
        description="If true, delete the contact after send when it was created only for this send."
    ),
]

ReplyToMsgId = Annotated[
    int,
    Field(description="Reply to this message id in the target chat after resolve."),
]

# --- invoke_mtproto ---

MethodFullName = Annotated[
    str,
    Field(
        description=(
            'Telegram API method, e.g. "messages.GetHistory" or "users.GetFullUser" '
            "(normalization applied)."
        )
    ),
]

ParamsJson = Annotated[
    str,
    Field(
        description=(
            "JSON object string of TL parameters as in Telegram API docs; "
            'nested TL uses "_": "typeName" discriminator.'
        )
    ),
]

AllowDangerous = Annotated[
    bool,
    Field(
        description=(
            "If false, destructive methods (e.g. deletes) are blocked. Set true only when intended."
        )
    ),
]

ResolveEntities = Annotated[
    bool,
    Field(
        description=(
            "If true, resolve string/int peer-like fields to TL Input* entities before invoke."
        )
    ),
]

IncludeSensitive = Annotated[
    bool,
    Field(
        description=(
            "If true, return the raw result including PII and credential-shaped "
            "fields (phone, access_hash). Default false drops them."
        )
    ),
]


# --- report_issue ---

FeedbackMessage = Annotated[
    str,
    Field(
        description=(
            "Self-contained report (20-4000 chars): what was tried, what "
            "happened, what was expected, and the exact call + error text with sensitive data removed. "
            "Shorter strings are rejected — a report must be actionable. "
            "Never include credentials, tokens, phone numbers, or message contents."
        )
    ),
]

FeedbackContact = Annotated[
    str | None,
    Field(
        description=(
            "Optional reply-to handle or email so the maintainer can follow up "
            "(max 200 chars). Omit if you do not want a reply."
        )
    ),
]
