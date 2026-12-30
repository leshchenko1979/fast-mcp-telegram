"""Tests for ``scripts/report_issue_poll.py`` — the collector feedback read-back.

The script is a standalone deployment utility, not part of the ``src`` package
(``pyproject.toml`` packages only ``src*``), so it is loaded from its path.
``subprocess.run`` and ``urllib.request.urlopen`` are the only two boundaries
it crosses; both are replaced here, so no Postgres and no network are touched.

The behaviour these tests pin down, in order of importance:

* the cursor advances ONLY after Telegram confirmed the send — a failed send
  returns 1 and leaves the cursor byte-identical, so the next tick re-delivers
  instead of silently eating the report;
* the SQL travels on stdin (it has parens and quotes; a remote command string
  is re-parsed by a remote shell), never as an argv element;
* ``--count`` prints nothing when there is nothing new and ``0`` — with no
  printed count — when the query itself failed, because a scheduler must never
  fire a turn on error text instead of data.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parents[1] / "scripts" / "report_issue_poll.py"
_spec = importlib.util.spec_from_file_location("report_issue_poll", SPEC)
poll = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(poll)

RECEIVED = "2026-12-30T17:00:00+00:00"
SQL_MARKER = "json_build_object"


def _max_row_id(rows) -> int:
    return max((int(row["id"]) for row in rows), default=0)


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


def make_row(row_id: int, **overrides) -> dict:
    """One feedback row as the script's own SQL renders it."""
    row = {
        "id": row_id,
        "received_at": RECEIVED,
        "message": f"report #{row_id}: get_messages ignored reply_to_id",
        "contact": None,
        "ver": None,
        "os": None,
        "iid": "inst-1",
    }
    row.update(overrides)
    return row


class FakeQuery:
    """Stands in for ``subprocess.run`` — captures argv/stdin, emits JSONL."""

    def __init__(self, rows=(), returncode=0, stderr="", max_id=None):
        self.rows = list(rows)
        self.returncode = returncode
        self.stderr = stderr
        self.max_id = max_id
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": argv, **kwargs})
        sql = kwargs.get("input", "")
        if "max(id)" in sql:
            # psql with -t -A prints a bare integer for the adoption query.
            stdout = str(
                self.max_id if self.max_id is not None else _max_row_id(self.rows)
            )
        else:
            stdout = "\n".join(json.dumps(row) for row in self.rows)
        return subprocess.CompletedProcess(
            argv, self.returncode, stdout=stdout, stderr=self.stderr
        )

    @property
    def sql(self) -> str:
        return self.calls[-1]["input"]

    @property
    def last_argv(self) -> list[str]:
        return self.calls[-1]["argv"]


class FakeTelegram:
    """Stands in for ``urllib.request.urlopen`` on the sendMessage POST."""

    def __init__(self, payload=None, exc=None):
        self.payload = {"ok": True, "result": {"message_id": 1}}
        if payload is not None:
            self.payload = payload
        self.exc = exc
        self.requests: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc

        payload = self.payload

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        return Response()

    @property
    def sent_body(self) -> dict:
        return json.loads(self.requests[-1].data.decode("utf-8"))


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_feedback_env(monkeypatch):
    """No ambient FEEDBACK_* value may leak into a test's defaults."""
    for name in (
        "FEEDBACK_CHAT",
        "FEEDBACK_PG_CMD",
        "FEEDBACK_TELEGRAM_TOKEN",
        "FEEDBACK_STATE_FILE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def state_file(tmp_path) -> Path:
    return tmp_path / "state" / "feedback-cursor.json"


def seed_cursor(state_file: Path, last_id: int) -> Path:
    """Create the cursor file with *last_id* so a test starts from a known id.

    Every delivery test seeds a cursor on purpose: what a *missing* cursor
    file means is pinned by exactly one test
    (``test_missing_state_file_adopts_max_id``) so a change to that
    contract breaks one named test instead of a dozen incidental ones.
    """
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_id": last_id}), encoding="utf-8")
    return state_file


def run_main(monkeypatch, state_file, argv, query, telegram=None):
    """Wire the two boundaries and run ``main``; return ``(rc, capsys)``."""
    monkeypatch.setattr(poll.subprocess, "run", query)
    monkeypatch.setattr(poll.urllib.request, "urlopen", telegram or FakeTelegram())
    return poll.main(["--state-file", str(state_file), *argv])


# --------------------------------------------------------------------------
# 1 + 2. the deliver-then-advance contract
# --------------------------------------------------------------------------


def test_cursor_advances_only_after_confirmed_send(monkeypatch, state_file, capsys):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_id": 41}), encoding="utf-8")
    query = FakeQuery([make_row(42), make_row(43)])
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 0
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"last_id": 43}
    assert len(telegram.requests) == 1
    assert telegram.sent_body["chat_id"] == "-100123"
    assert "report #42" in telegram.sent_body["text"]
    assert "report #43" in telegram.sent_body["text"]
    assert "WHERE id > 41" in query.sql
    assert capsys.readouterr().out.strip().startswith("New feedback (2 report(s))")


def test_failed_send_leaves_cursor_byte_identical_and_returns_1(
    monkeypatch, state_file, capsys
):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"last_id": 41}'
    state_file.write_bytes(before)
    query = FakeQuery([make_row(42), make_row(43)])
    telegram = FakeTelegram(
        payload={"ok": False, "description": "Bad Request: chat not found"}
    )

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 1
    assert state_file.read_bytes() == before
    err = capsys.readouterr().err
    assert "cursor NOT advanced" in err
    assert "chat not found" in err


def test_transport_error_on_send_also_leaves_cursor_untouched(
    monkeypatch, state_file, capsys
):
    seed_cursor(state_file, 5)
    query = FakeQuery([make_row(6)])

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        FakeTelegram(exc=ValueError("not json")),
    )

    assert rc == 1
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"last_id": 5}


def test_os_error_on_send_leaves_cursor_untouched(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 15)
    query = FakeQuery([make_row(16)])

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        FakeTelegram(exc=OSError("connection reset")),
    )

    assert rc == 1
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"last_id": 15}


# --------------------------------------------------------------------------
# 3. --count is a gate: a number only when there is something to report
# --------------------------------------------------------------------------


def test_count_prints_the_number_of_new_rows(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 9)
    query = FakeQuery([make_row(10), make_row(11), make_row(12)])

    rc = run_main(monkeypatch, state_file, ["--count"], query)

    assert rc == 0
    assert capsys.readouterr().out == "3\n"
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"last_id": 9}


def test_count_prints_nothing_when_there_is_nothing_new(
    monkeypatch, state_file, capsys
):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_id": 9}), encoding="utf-8")
    query = FakeQuery([])

    rc = run_main(monkeypatch, state_file, ["--count"], query)

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert "WHERE id > 9" in query.sql


# --------------------------------------------------------------------------
# 4. --dry-run / --print-only: print, never send, never advance
# --------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--dry-run", "--print-only"])
def test_dry_run_and_print_only_print_without_sending(
    monkeypatch, state_file, capsys, flag
):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    before = json.dumps({"last_id": 7}).encode("utf-8")
    state_file.write_bytes(before)
    query = FakeQuery([make_row(8)])
    telegram = FakeTelegram()

    rc = run_main(monkeypatch, state_file, [flag], query, telegram)

    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip().startswith("New feedback (1 report(s))")
    assert "#8 — " + RECEIVED in out
    assert telegram.requests == []
    assert state_file.read_bytes() == before


# --------------------------------------------------------------------------
# 5. digest rendering
# --------------------------------------------------------------------------


def test_compose_header_carries_id_and_received_at():
    digest = poll.compose([make_row(7)])

    assert digest.splitlines()[0] == "New feedback (1 report(s))"
    assert f"#7 — {RECEIVED}" in digest


def test_compose_includes_ver_os_contact_only_when_present():
    bare = poll.compose([make_row(7)])
    full = poll.compose([make_row(8, ver="0.47.2", os="Linux", contact="@alice")])

    # row without metadata: the header ends at received_at, no separator
    assert f"#7 — {RECEIVED}\n" in bare
    assert " · " not in bare
    assert "ver " not in bare
    assert "contact:" not in bare
    assert "Linux" not in bare

    assert f"#8 — {RECEIVED} — ver 0.47.2 · Linux · contact: @alice\n" in full


def test_compose_truncates_an_over_long_message_with_ellipsis():
    long_message = "x" * 50
    digest = poll.compose([make_row(9, message=long_message)], message_max=10)

    # compose() rstrips the whole digest, so the truncated body is the last line
    assert digest.endswith("   xxxxxxxxxx …")
    assert "x" * 11 not in digest


def test_compose_renders_empty_message_placeholder():
    assert "(empty message)" in poll.compose([make_row(10, message="")])
    assert "(empty message)" in poll.compose([make_row(11, message="   ")])
    assert "(empty message)" in poll.compose([make_row(12, message=None)])


def test_max_message_flag_reaches_the_digest(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 2)
    query = FakeQuery([make_row(3, message="abcdefghijklmnop")])

    rc = run_main(monkeypatch, state_file, ["--dry-run", "--max-message", "4"], query)

    assert rc == 0
    assert "   abcd …\n" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 6. the SQL carries the cursor and the limit
# --------------------------------------------------------------------------


def test_limit_and_cursor_are_interpolated_into_the_sql(
    monkeypatch, state_file, capsys
):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_id": 41}), encoding="utf-8")
    query = FakeQuery([make_row(42)])

    rc = run_main(monkeypatch, state_file, ["--count", "--limit", "7"], query)

    assert rc == 0
    assert "WHERE id > 41" in query.sql
    assert "ORDER BY id ASC" in query.sql
    assert "LIMIT 7" in query.sql


def test_default_limit_is_twenty(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 3)
    query = FakeQuery([])

    run_main(monkeypatch, state_file, ["--count"], query)

    assert f"LIMIT {poll.DEFAULT_LIMIT}" in query.sql
    assert poll.DEFAULT_LIMIT == 20


def test_corrupt_cursor_re_reports_from_zero(monkeypatch, state_file, capsys):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("not json at all", encoding="utf-8")
    query = FakeQuery([])

    rc = run_main(monkeypatch, state_file, ["--count"], query)

    assert rc == 0
    assert "WHERE id > 0" in query.sql


# --------------------------------------------------------------------------
# the one test that pins what a MISSING cursor file means today
# --------------------------------------------------------------------------


def test_missing_state_file_adopts_max_id(monkeypatch, state_file, capsys):
    """No cursor file yet ⇒ adopt the current max(id), deliver nothing.

    A fresh install must NOT treat "no cursor" as "nothing reported yet":
    that replays the entire stored backlog into the chat on the first tick.
    The first run seeds the cursor at max(id) and stays silent; rows inserted
    after that are reported normally.
    """
    assert not state_file.exists()
    query = FakeQuery([make_row(70)])

    rc = run_main(monkeypatch, state_file, ["--chat", "1"], query)

    assert rc == 0
    assert "max(id)" in query.sql
    assert json.loads(state_file.read_text()) == {"last_id": 70}
    assert capsys.readouterr().out == ""


def test_dry_run_with_missing_cursor_does_not_seed_it(monkeypatch, state_file, capsys):
    """--dry-run stays read-only: it must show the backlog, not swallow it."""
    query = FakeQuery([make_row(70)])

    rc = run_main(monkeypatch, state_file, ["--dry-run"], query)

    assert rc == 0
    assert not state_file.exists()
    assert "#70" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 7. the SQL travels on stdin, never in argv
# --------------------------------------------------------------------------


def test_sql_is_passed_on_stdin_not_in_argv(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 40)
    query = FakeQuery([make_row(41)])

    run_main(
        monkeypatch,
        state_file,
        [
            "--count",
            "--pg-cmd",
            "ssh apps docker exec -i postgres psql -U telemetry -d telemetry",
        ],
        query,
    )

    assert "input" in query.calls[-1]
    assert SQL_MARKER in query.sql
    assert query.sql.endswith("\n")
    assert query.last_argv == [
        "ssh",
        "apps",
        "docker",
        "exec",
        "-i",
        "postgres",
        "psql",
        "-U",
        "telemetry",
        "-d",
        "telemetry",
    ]
    joined = " ".join(query.last_argv)
    assert "SELECT" not in joined
    assert SQL_MARKER not in joined
    assert "FROM feedback" not in joined


# --------------------------------------------------------------------------
# 8. token resolution: --token > env > --token-file > --config-file
# --------------------------------------------------------------------------


def _resolve(argv: list[str], monkeypatch) -> str:
    args = poll.build_parser().parse_args(argv)
    return poll.resolve_token(args)


@pytest.fixture
def token_files(tmp_path):
    token_file = tmp_path / "token.txt"
    token_file.write_text("FROM-FILE\nsecond line\n", encoding="utf-8")
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "[channels.telegram]\n"
        "enabled = true\n"
        'token = "FROM-CONFIG"\n'
        "\n"
        "[channels.discord]\n"
        'token = "WRONG-SECTION"\n',
        encoding="utf-8",
    )
    return token_file, config_file


def test_token_flag_beats_env_and_files(monkeypatch, token_files):
    token_file, config_file = token_files
    monkeypatch.setenv("FEEDBACK_TELEGRAM_TOKEN", "FROM-ENV")

    token = _resolve(
        [
            "--token",
            "FROM-FLAG",
            "--token-file",
            str(token_file),
            "--config-file",
            str(config_file),
        ],
        monkeypatch,
    )

    assert token == "FROM-FLAG"


def test_env_beats_token_file_and_config_file(monkeypatch, token_files):
    token_file, config_file = token_files
    monkeypatch.setenv("FEEDBACK_TELEGRAM_TOKEN", "FROM-ENV")

    token = _resolve(
        ["--token-file", str(token_file), "--config-file", str(config_file)],
        monkeypatch,
    )

    assert token == "FROM-ENV"


def test_token_file_beats_config_file(monkeypatch, token_files):
    token_file, config_file = token_files

    token = _resolve(
        ["--token-file", str(token_file), "--config-file", str(config_file)],
        monkeypatch,
    )

    assert token == "FROM-FILE"


def test_config_file_is_the_last_resort(monkeypatch, token_files):
    _token_file, config_file = token_files

    token = _resolve(["--config-file", str(config_file)], monkeypatch)

    assert token == "FROM-CONFIG"


def test_missing_token_error_names_all_four_routes(monkeypatch):
    args = poll.build_parser().parse_args([])

    with pytest.raises(RuntimeError) as excinfo:
        poll.resolve_token(args)

    message = str(excinfo.value)
    assert "--token" in message
    assert "FEEDBACK_TELEGRAM_TOKEN" in message
    assert "--token-file" in message
    assert "--config-file" in message


def test_missing_token_makes_delivery_fail_without_advancing_cursor(
    monkeypatch, state_file, capsys
):
    seed_cursor(state_file, 3)
    before = state_file.read_bytes()
    query = FakeQuery([make_row(4)])
    telegram = FakeTelegram()

    rc = run_main(monkeypatch, state_file, ["--chat", "-100123"], query, telegram)

    assert rc == 1
    assert telegram.requests == []
    assert state_file.read_bytes() == before
    assert "FEEDBACK_TELEGRAM_TOKEN" in capsys.readouterr().err


def test_empty_token_file_is_reported(monkeypatch, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("\n\n", encoding="utf-8")
    args = poll.build_parser().parse_args(["--token-file", str(empty)])

    with pytest.raises(RuntimeError, match="is empty"):
        poll.resolve_token(args)


# --------------------------------------------------------------------------
# 9. a query failure is exit 0 with no count
# --------------------------------------------------------------------------


def test_query_failure_returns_0_and_prints_no_count(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 11)
    query = FakeQuery(returncode=1, stderr="psql: could not connect to server")

    rc = run_main(monkeypatch, state_file, ["--count"], query)

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot read feedback" in captured.err
    assert "could not connect" in captured.err


def test_query_failure_returns_0_on_a_real_run_too(monkeypatch, state_file, capsys):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"last_id": 12}'
    state_file.write_bytes(before)
    query = FakeQuery(returncode=1, stderr="boom")
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert telegram.requests == []
    assert state_file.read_bytes() == before


def test_unrunnable_pg_command_returns_0(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 7)

    def explode(argv, **kwargs):
        raise FileNotFoundError("no such file: psql-not-installed")

    monkeypatch.setattr(poll.subprocess, "run", explode)
    monkeypatch.setattr(poll.urllib.request, "urlopen", FakeTelegram())

    rc = poll.main(["--state-file", str(state_file), "--count"])

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "psql-not-installed" in captured.err


# --------------------------------------------------------------------------
# 10. a real delivery without --chat is exit 1
# --------------------------------------------------------------------------


def test_missing_chat_on_a_real_delivery_returns_1(monkeypatch, state_file, capsys):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"last_id": 20}'
    state_file.write_bytes(before)
    query = FakeQuery([make_row(21)])
    telegram = FakeTelegram()

    rc = run_main(monkeypatch, state_file, ["--token", "T0K"], query, telegram)

    assert rc == 1
    captured = capsys.readouterr()
    assert "#21 — " + RECEIVED in captured.out  # the digest still printed
    assert "$FEEDBACK_CHAT" in captured.err
    assert telegram.requests == []
    assert state_file.read_bytes() == before


def test_chat_flag_overrides_the_env_chat(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 29)
    monkeypatch.setenv("FEEDBACK_CHAT", "-100999")
    query = FakeQuery([make_row(30)])
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 0
    assert telegram.sent_body["chat_id"] == "-100123"


def test_env_chat_is_used_when_the_flag_is_absent(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 30)
    monkeypatch.setenv("FEEDBACK_CHAT", "-100999")
    query = FakeQuery([make_row(31)])
    telegram = FakeTelegram()

    rc = run_main(monkeypatch, state_file, ["--token", "T0K"], query, telegram)

    assert rc == 0
    assert telegram.sent_body["chat_id"] == "-100999"


# --------------------------------------------------------------------------
# extras: nothing new, psql notices on stdout, stitch of the whole path
# --------------------------------------------------------------------------


def test_nothing_new_exits_0_and_sends_nothing(monkeypatch, state_file, capsys):
    state_file.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"last_id": 50}'
    state_file.write_bytes(before)
    query = FakeQuery([])
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert telegram.requests == []
    assert state_file.read_bytes() == before


def test_non_json_lines_from_psql_are_skipped(monkeypatch, state_file, capsys):
    seed_cursor(state_file, 59)

    def noisy(argv, **kwargs):
        stdout = "NOTICE:  table feedback does not exist\n" + json.dumps(make_row(60))
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(poll.subprocess, "run", noisy)
    monkeypatch.setattr(poll.urllib.request, "urlopen", FakeTelegram())

    rc = poll.main(["--state-file", str(state_file), "--count"])

    assert rc == 0
    assert capsys.readouterr().out == "1\n"


def test_oversized_batch_pages_instead_of_dropping_reports(
    monkeypatch, state_file, capsys
):
    """A batch too long for one message is split across runs, never truncated.

    This is the regression for the defect where a full page composed to ~25k
    chars, Telegram kept the first 4000, and the cursor jumped to the last id —
    reports 5..20 were consumed without ever being shown.
    """
    seed_cursor(state_file, 99)
    rows = [
        make_row(i, message="y" * poll.DEFAULT_MESSAGE_MAX) for i in range(100, 105)
    ]
    query = FakeQuery(rows)
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        query,
        telegram,
    )

    assert rc == 0
    sent = telegram.sent_body["text"]
    assert len(sent) <= poll.TELEGRAM_MAX_CHARS
    # The cursor stops at the last report actually in the message …
    advanced = json.loads(state_file.read_text(encoding="utf-8"))["last_id"]
    assert 100 <= advanced < 104
    assert f"#{advanced}" in sent
    # … and the ones left over are announced, not silently lost.
    assert "more report(s)" in sent


def test_second_run_delivers_the_remainder(monkeypatch, state_file, capsys):
    """The rows paged out of run one arrive in run two — none skipped."""
    seed_cursor(state_file, 99)
    rows = [
        make_row(i, message="y" * poll.DEFAULT_MESSAGE_MAX) for i in range(100, 105)
    ]

    first = FakeTelegram()
    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        FakeQuery(rows),
        first,
    )
    assert rc == 0
    after_first = json.loads(state_file.read_text(encoding="utf-8"))["last_id"]

    remaining = [row for row in rows if row["id"] > after_first]
    assert remaining, "the batch must not have fit in one message"

    fake_second = FakeTelegram()
    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        FakeQuery(remaining),
        fake_second,
    )
    assert rc == 0
    assert after_first < json.loads(state_file.read_text(encoding="utf-8"))["last_id"]
    covered = first.sent_body["text"] + fake_second.sent_body["text"]
    for row in rows:
        assert f"#{row['id']}" in covered


def test_single_oversized_report_is_shrunk_not_refused(monkeypatch, state_file, capsys):
    """One report longer than the budget still goes out, truncated, so the
    cursor can advance instead of retrying the same row forever."""
    seed_cursor(state_file, 99)
    rows = [make_row(100, message="z" * 20000)]
    telegram = FakeTelegram()

    rc = run_main(
        monkeypatch,
        state_file,
        ["--chat", "-100123", "--token", "T0K"],
        FakeQuery(rows),
        telegram,
    )

    assert rc == 0
    assert len(telegram.sent_body["text"]) <= poll.TELEGRAM_MAX_CHARS
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"last_id": 100}


def test_send_refuses_to_truncate_an_oversized_payload():
    """Transport guard: a payload over the limit raises instead of slicing."""
    with pytest.raises(RuntimeError, match="refusing to truncate"):
        poll.send_telegram("T0K", "1", "x" * (poll.TELEGRAM_MAX_CHARS + 1))


def test_pg_cmd_keeps_quoted_arguments_intact(monkeypatch, state_file):
    """shlex, not str.split: a quoted arg must reach the child as one token."""
    seed_cursor(state_file, 40)
    query = FakeQuery([make_row(41)])

    run_main(
        monkeypatch,
        state_file,
        ["--count", "--pg-cmd", "ssh apps psql -F '|' -t -A"],
        query,
    )

    assert query.last_argv == ["ssh", "apps", "psql", "-F", "|", "-t", "-A"]
