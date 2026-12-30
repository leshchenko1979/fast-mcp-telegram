#!/usr/bin/env python3
"""Surface new agent-authored feedback (the `report_issue` tool) to a human.

WHY THIS EXISTS. The collector's `feedback` table accumulates every
``report_issue`` call (ADR 0013), but nothing reads it. A row landing there is
invisible until somebody queries Postgres by hand — the same blind spot the
``telemetry`` table had before rejection logging. This script closes it.

WHAT IT DOES. Reads the highest feedback id already reported from a cursor
file, SELECTs the rows above it, renders a short digest, delivers it to a
Telegram chat, and advances the cursor — in that order, so a report is never
consumed without being shown to somebody.

DELIVERY IS DONE BY THIS SCRIPT, not by the caller's reply. A scheduler turn
can die on a provider error *after* the script ran; if delivery were left to
that turn, the cursor would be consumed and the report silently eaten. The
cursor therefore advances only after a confirmed ``sendMessage`` with
``ok: true``; a failed send returns 1 and leaves the cursor untouched so the
next tick retries.

NO REPORT IS EVER SKIPPED. The digest is built to fit Telegram's limit, and the
cursor advances only to the last report actually included — a batch that does
not fit is split across runs rather than truncated. A fresh install with no
cursor file adopts the current ``max(id)`` so the first run does not replay the
whole stored backlog into a chat.

A ``--count`` mode exists for schedulers whose jobs can be gated on a
condition: run ``--count`` first, and start the expensive work only when it
prints a non-zero number. It prints nothing when there is nothing new.

USAGE
  report_issue_poll.py --chat -100123 --pg-cmd 'psql -U telemetry -d telemetry'
      Print the digest of new rows, deliver it, advance the cursor.
  report_issue_poll.py --chat ... --count
      Print only the number of new rows (empty when none).
  report_issue_poll.py --chat ... --dry-run
      Print the digest without sending and without advancing.
  report_issue_poll.py --chat ... --print-only
      Same as --dry-run (kept as a spelling for interactice debugging).

CONFIGURATION. Everything deployment-specific comes from arguments or the
environment; nothing about any particular host is compiled in.

  --pg-cmd        / $FEEDBACK_PG_CMD     how to reach PostgreSQL (default: a
                                         local `psql -U telemetry -d telemetry`)
  --chat          / $FEEDBACK_CHAT       destination chat id (required)
  --token         / $FEEDBACK_TELEGRAM_TOKEN
                  / --token-file F       bot token (first line of the file), or
                  / --config-file F      a TOML file whose [channels.telegram]
                                         `token = "..."` is used
  --state-file    / $FEEDBACK_STATE_FILE cursor path (default: XDG state dir)
  --limit         maximum rows fetched per run (default 20)
  --max-message   per-report character cap inside the digest (default 1200)

``--pg-cmd`` is split with ``shlex``, so quoted arguments survive:
``--pg-cmd "ssh apps docker exec -i postgres psql -U telemetry -d telemetry -t -A"``.

Pointing it at a remote collector is just a different --pg-cmd, e.g.

  --pg-cmd 'ssh apps docker exec -i postgres psql -U telemetry -d telemetry'

EXIT CODES
  0   success, nothing to report, or the query itself failed (a scheduler must
      not fire on the error text instead of on data)
  1   the digest was rendered but delivery failed — cursor NOT advanced
  2   usage error (argparse)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PG_CMD = "psql -U telemetry -d telemetry"
DEFAULT_LIMIT = 20
DEFAULT_MESSAGE_MAX = 1200
TELEGRAM_MAX_CHARS = 4000
# Telegram rejects anything over 4096. Leave room for the header and a margin, so
# the transport never silently truncates a digest the caller believes it sent
# whole — a truncated send whose cursor still advances loses reports forever.
DEFAULT_DIGEST_MAX = 3800


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def default_state_file() -> Path:
    """Cursor path: $XDG_STATE_HOME/fast-mcp-telegram/feedback-cursor.json."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "fast-mcp-telegram" / "feedback-cursor.json"


def token_from_config(path: Path) -> str:
    """Read channels.telegram.token out of an OpenCrabs-style config.toml."""
    section = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section == "[channels.telegram]":
            match = re.match(r'^token\s*=\s*"([^"]+)"', stripped)
            if match:
                return match.group(1)
    raise RuntimeError(f"channels.telegram.token not found in {path}")


def resolve_token(args: argparse.Namespace) -> str:
    """Token precedence: --token, env, --token-file, --config-file."""
    if args.token:
        return args.token
    from_env = os.environ.get("FEEDBACK_TELEGRAM_TOKEN")
    if from_env:
        return from_env
    if args.token_file:
        first = Path(args.token_file).read_text(encoding="utf-8").strip().splitlines()
        if not first or not first[0].strip():
            raise RuntimeError(f"token file {args.token_file} is empty")
        return first[0].strip()
    if args.config_file:
        return token_from_config(Path(args.config_file))
    raise RuntimeError(
        "no bot token: pass --token, set FEEDBACK_TELEGRAM_TOKEN, or point "
        "--token-file / --config-file at one"
    )


# --------------------------------------------------------------------------
# cursor
# --------------------------------------------------------------------------


def read_cursor(state_file: Path) -> tuple[int, bool]:
    """Return ``(last_id, known)``.

    ``known`` is False only when the cursor file does not exist, which is a
    fresh install and NOT the same question as "nothing has been reported".
    ``main`` adopts the current ``max(id)`` in that case; treating it as 0 would
    dump the entire stored backlog into a chat on the first tick.

    A cursor that exists but cannot be parsed keeps the old, safe answer of 0:
    reporting a row twice is acceptable, skipping one silently is not, so a
    damaged cursor re-reports rather than guessing.
    """
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8")) or {}
        return int(payload.get("last_id", 0)), True
    except FileNotFoundError:
        return 0, False
    except (OSError, ValueError, TypeError):
        return 0, True


def load_last_id(state_file: Path) -> int:
    """Highest id already reported (0 when absent or damaged)."""
    return read_cursor(state_file)[0]


def save_last_id(state_file: Path, last_id: int) -> None:
    """Write the cursor atomically, so a crash cannot truncate it."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=state_file.parent, prefix=".cursor-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"last_id": last_id}, out)
        os.replace(tmp, state_file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------------------
# collector query
# --------------------------------------------------------------------------


def run_query(pg_cmd: str, sql: str, timeout: int = 60) -> str:
    """Run one read-only query and return stdout.

    The SQL travels on **stdin**, never as a shell argument: it contains
    quotes and parentheses, and a remote command string is re-parsed by the
    remote shell. stdin also lets `docker exec` forward it with `-i`.
    """
    try:
        proc = subprocess.run(
            shlex.split(pg_cmd),
            input=sql + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot run {pg_cmd!r}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        raise RuntimeError(detail or f"{pg_cmd} exited {proc.returncode}")
    return proc.stdout


def fetch_max_id(pg_cmd: str) -> int:
    """Highest feedback id in the table (0 when it is empty)."""
    raw = run_query(pg_cmd, "SELECT COALESCE(max(id), 0) FROM feedback")
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if stripped.isdigit():
            return int(stripped)
    return 0


def fetch_new(pg_cmd: str, last_id: int, limit: int) -> list[dict]:
    """Rows with id > last_id, oldest first, as one JSON object per line."""
    sql = (
        "SELECT json_build_object("
        "'id', id, 'received_at', received_at, "
        "'message', payload->>'message', 'contact', payload->>'contact', "
        "'ver', payload->>'ver', 'os', payload->>'os', 'iid', payload->>'iid'"
        ")::text FROM feedback "
        f"WHERE id > {int(last_id)} ORDER BY id ASC LIMIT {int(limit)}"
    )
    rows = []
    for line in run_query(pg_cmd, sql).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a psql notice on stdout must not abort the digest
    return rows


# --------------------------------------------------------------------------
# digest + delivery
# --------------------------------------------------------------------------


def _render_block(row: dict, message_max: int) -> list[str]:
    """One report as digest lines (header, indented body, blank)."""
    message = (row.get("message") or "").strip()
    if len(message) > message_max:
        message = message[:message_max] + " …"
    who = " · ".join(
        part
        for part in (
            row.get("ver") and f"ver {row['ver']}",
            row.get("os"),
            row.get("contact") and f"contact: {row['contact']}",
        )
        if part
    )
    header = f"#{row.get('id')} — {row.get('received_at', '?')}"
    return [
        header + (f" — {who}" if who else ""),
        f"   {message or '(empty message)'}",
        "",
    ]


def _digest_header(count: int) -> str:
    return f"New feedback ({count} report(s))"


def compose_bounded(
    rows: list[dict],
    message_max: int = DEFAULT_MESSAGE_MAX,
    budget: int = DEFAULT_DIGEST_MAX,
) -> tuple[str, list[dict]]:
    """Render as many reports as fit in *budget*; return ``(text, included)``.

    Reports that do not fit are NOT dropped. The caller advances the cursor only
    to the last *included* id, so the remainder is the next run's batch. Without
    this a full page (20 rows x 1200 chars) composed to ~25k chars, Telegram kept
    the first 4000, and reports 5..20 vanished while the cursor jumped past them —
    the module docstring's own "never consumed without being shown" broken.

    At least one report is always included, even when it alone exceeds *budget*:
    otherwise the cursor could never advance and the run would retry the same
    oversized row forever. Such a single report is truncated to fit instead.
    """
    reserve = len(_digest_header(0)) + 60  # room for the "and N more" trailer
    included: list[dict] = []
    lines: list[str] = []
    for row in rows:
        block = _render_block(row, message_max)
        if len("\n".join(lines + block)) + reserve > budget:
            if included:
                break  # the rest is the next batch
            # A single oversized report: shrink only its body until the block fits.
            overhead = (
                len("\n".join(lines))
                + len(block[0])
                + len(block[2])
                + len(_digest_header(1))
                + reserve
            )
            block = _render_block(row, max(0, budget - overhead))
        lines.extend(block)
        included.append(row)
    text = "\n".join([_digest_header(len(included)), "", *lines]).rstrip()
    remaining = len(rows) - len(included)
    if remaining > 0:
        text += f"\n\n… and {remaining} more report(s) — the next run picks them up"
    return text, included


def compose(rows: list[dict], message_max: int = DEFAULT_MESSAGE_MAX) -> str:
    """Render the whole digest, uncapped in length."""
    return compose_bounded(rows, message_max, budget=len(rows) * (message_max + 400))[0]


def send_telegram(token: str, chat_id: str, text: str, timeout: int = 30) -> None:
    """POST the digest; raise unless Telegram answered ok: true.

    Refuses an oversized payload instead of slicing it: a truncated send that
    still reports success would advance the cursor past reports nobody saw.
    """
    if len(text) > TELEGRAM_MAX_CHARS:
        raise RuntimeError(
            f"digest is {len(text)} chars, over Telegram's {TELEGRAM_MAX_CHARS} limit;"
            " refusing to truncate (the cursor must not advance past unseen rows)"
        )
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"telegram HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"telegram send failed: {exc}") from exc
    if not payload.get("ok"):
        raise RuntimeError(f"telegram rejected: {str(payload)[:200]}")


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deliver new agent-authored feedback rows to a Telegram chat.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--count",
        action="store_true",
        help="print the number of new rows and exit (scheduler gate)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the digest without sending or advancing the cursor",
    )
    parser.add_argument("--print-only", action="store_true", help="alias of --dry-run")
    parser.add_argument(
        "--chat",
        default=os.environ.get("FEEDBACK_CHAT"),
        help="destination chat id (or $FEEDBACK_CHAT)",
    )
    parser.add_argument(
        "--pg-cmd",
        default=os.environ.get("FEEDBACK_PG_CMD", DEFAULT_PG_CMD),
        help=f"command that opens a psql session (default: {DEFAULT_PG_CMD!r})",
    )
    parser.add_argument(
        "--token", default=None, help="bot token (prefer the environment)"
    )
    parser.add_argument(
        "--token-file", default=None, help="file whose first line is the bot token"
    )
    parser.add_argument(
        "--config-file",
        default=None,
        help='TOML file with [channels.telegram] token = "..."',
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("FEEDBACK_STATE_FILE") or str(default_state_file()),
        help="cursor path (default: XDG state dir)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"maximum rows per run (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--max-message",
        type=int,
        default=DEFAULT_MESSAGE_MAX,
        help=f"per-report character cap in the digest (default: {DEFAULT_MESSAGE_MAX})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_file = Path(args.state_file)
    last_id, cursor_known = read_cursor(state_file)
    read_only = args.dry_run or args.print_only

    if not cursor_known and not read_only:
        # Fresh install: adopt the current max instead of treating the absence as
        # "nothing reported yet", which would replay the whole backlog into a
        # chat. --dry-run / --print-only stay read-only so it can still be seen.
        try:
            adopted = fetch_max_id(args.pg_cmd)
        except Exception as exc:
            print(f"report_issue_poll: cannot read feedback: {exc}", file=sys.stderr)
            return 0
        save_last_id(state_file, adopted)
        print(
            f"report_issue_poll: no cursor at {state_file}; adopted max(id)="
            f"{adopted} — existing rows are treated as already seen",
            file=sys.stderr,
        )
        return 0

    try:
        rows = fetch_new(args.pg_cmd, last_id, args.limit)
    except Exception as exc:
        print(f"report_issue_poll: cannot read feedback: {exc}", file=sys.stderr)
        return 0

    if args.count:
        if rows:
            print(len(rows))
        return 0

    if not rows:
        return 0

    # Advance only to the last id actually put in the digest: anything the length
    # budget pushed out stays for the next run instead of being skipped forever.
    digest, included = compose_bounded(rows, args.max_message)
    print(digest)

    if args.dry_run or args.print_only:
        return 0

    if not args.chat:
        print(
            "report_issue_poll: --chat (or $FEEDBACK_CHAT) is required to deliver",
            file=sys.stderr,
        )
        return 1

    try:
        send_telegram(resolve_token(args), args.chat, digest)
    except Exception as exc:
        print(
            f"report_issue_poll: delivery failed, cursor NOT advanced: {exc}",
            file=sys.stderr,
        )
        return 1

    save_last_id(state_file, max(int(row["id"]) for row in included))
    return 0


if __name__ == "__main__":
    sys.exit(main())
