"""`anvyc mcp baseline` — 사람이 화면에서 본 것과 확인한 것만 기록하는지 본다."""
from __future__ import annotations

import contextlib
import errno
import itertools
import json
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

import pytest
from typer.testing import CliRunner, Result

from anvyc import __version__
from anvyc.checks.base import CheckContext, Severity
from anvyc.cli import app
from anvyc.core import human_confirm, mcp_scan
from anvyc.core.doctor import run_doctor
from anvyc.core.human_confirm import REFUSAL_MESSAGE, ConfirmOutcome, ConfirmResult
from anvyc.core.mcp_baseline import (
    Baseline,
    BaselineLoad,
    BaselineStatus,
    baseline_path,
    diff_inventory,
    load_baseline,
    prev_path,
    save_baseline,
)
from anvyc.core.mcp_exceptions import ExceptionsLoad, McpException
from anvyc.core.mcp_model import Inventory, McpEntry, ReadFailure, State
from anvyc.core.mcp_scan import McpScan

from ._mcp_env import (
    OP_REF,
    PLANTED,
    add_user_server,
    baseline_of,
    block_exec,
    claude_profile,
    deny,
    entry,
    exception,
    fake_home,
    full_fixture,
    inventory,
    make_worktree,
    record_baseline,
    run_drift,
    tree_digest,
    use_test_paths,
    write_exceptions,
    write_json,
    write_text,
)

OP = {"command": "op", "args": ["run"]}
PLAIN = {"command": "node"}
USER = "claude:claude:user:-:"
OP_ID = f"{USER}op-srv"
EXCEPTION = "claude name=op-srv (만료 2027-01-15)"
CONFIRMING = "다음 항목을 확인된 상태로 기록합니다"
CHECKS = ["mcp-registration-drift", "vanta-local-mcp"]
NOW = datetime(2026, 12, 20, 1, 2, 3, tzinfo=UTC)
STAMP = "2026-12-20T01:02:03Z"
# 시험이 바꿔 끼우기 전의 진짜 확인 함수
_CONFIRM_BY_CODE = human_confirm.confirm_by_code

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="root 는 권한과 무관하게 읽는다"
)


def invoke(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    *args: str,
    confirm: Callable[..., ConfirmResult] | None = None,
    runner: CliRunner | None = None,
    typed: str | None = None,
) -> Result:
    """가짜 홈에서 명령을 실행한다. confirm 을 주지 않으면 진짜 확인 함수를 쓴다."""
    use_test_paths(monkeypatch, home)
    monkeypatch.chdir(home)
    # 시험을 돌린 터미널의 폭에 결과가 달라지지 않게 한다
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(human_confirm, "confirm_by_code", confirm or _CONFIRM_BY_CODE)
    return (runner or CliRunner()).invoke(app, ["mcp", "baseline", *args], input=typed)


def never(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("확인을 묻지 말아야 한다")


def answer(outcome: ConfirmOutcome) -> Callable[..., ConfirmResult]:
    return lambda *_args, **_kwargs: ConfirmResult(outcome)


confirmed = answer(ConfirmOutcome.CONFIRMED)


class TtyRunner(CliRunner):
    """표준 입력과 표준 출력이 터미널이라고 답하는 실행기."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__()
        self._monkeypatch = monkeypatch

    @contextlib.contextmanager
    def isolation(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with super().isolation(*args, **kwargs) as streams:
            for stream in (sys.stdin, sys.stdout):
                self._monkeypatch.setattr(stream, "isatty", lambda: True)
            yield streams


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **servers: object) -> Path:
    """기본 프로필 하나와 user 서버만 있는 가짜 홈. 이름의 `_` 는 `-` 로 바꾼다."""
    home = fake_home(tmp_path, monkeypatch)
    named = {name.replace("_", "-"): raw for name, raw in servers.items()}
    claude_profile(home, settings={}, state={"mcpServers": named})
    return home


def recorded() -> Baseline:
    load = load_baseline()
    assert load.baseline is not None, load.status
    return load.baseline


def set_off(home: Path, project: Path, *names: str) -> None:
    """서버는 op-srv 하나만 두고, project 에서 `/mcp` 로 꺼 둔 이름을 names 로 바꾼다."""
    projects = {str(project): {"disabledMcpServers": list(names)}}
    claude_profile(home, state={"mcpServers": {"op-srv": OP}, "projects": projects})


def off_in_one_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str = "repo"
) -> tuple[Path, Path]:
    """op-srv 를 프로젝트 하나에서만 꺼 둔 기준값이 있는 홈과, 그 프로젝트."""
    home = _home(tmp_path, monkeypatch)
    project = home / "dev" / folder
    project.mkdir(parents=True)
    set_off(home, project, "op-srv")
    record_baseline(home, monkeypatch)
    assert recorded().entries[OP_ID].disabled_in == (str(project),)
    return home, project


def line_with(result: Result, *parts: str) -> str:
    """출력에서 parts 를 모두 담은 단 한 줄."""
    (line,) = [x for x in result.output.splitlines() if all(p in x for p in parts)]
    return line


def cells(result: Result, entry_id: str) -> list[str]:
    """entry_id 가 든 표의 줄을 칸으로 나눈다."""
    return [cell.strip() for cell in line_with(result, "│", entry_id).split("│")[1:-1]]


def warnings_of(home: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    results = run_drift(home, monkeypatch)
    return [r.message for r in results if r.severity is Severity.WARNING]


def no_space(*_args: object, **_kwargs: object) -> NoReturn:
    raise OSError(errno.ENOSPC, "No space left on device")


# ---------- 미리보기 ----------


def test_preview_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    before = tree_digest(home)
    r = invoke(home, monkeypatch, confirm=never)
    assert r.exit_code == 0 and "새로 기록" in r.output and tree_digest(home) == before


def test_preview_with_attention_and_failures_still_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "op-srv", OP)
    broken = write_text(home / ".cursor" / "mcp.json", "{")
    before = tree_digest(home)
    for args in ((), ("--json",), ("--allow-partial",)):
        r = invoke(home, monkeypatch, *args, confirm=never)
        assert r.exit_code == 0 and str(broken) in r.output and OP_ID in r.output
        assert "기록함" not in r.output and CONFIRMING not in r.output
    assert tree_digest(home) == before


def test_preview_row_shows_every_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(
        tmp_path,
        monkeypatch,
        op_srv={"command": "/usr/local/bin/op", "args": ["run"]},
        vanta=PLAIN,
        web={"type": "http", "url": "https://h.example/mcp"},
        odd={"type": "http", "url": "not a url"},
        hidden={"command": "node server.js"},
    )
    r = invoke(home, monkeypatch, confirm=never)
    new = "새로 기록"
    on = "- → active"
    assert cells(r, OP_ID) == [new, OP_ID, "stdio", "op", "예", "-", on, "★"]
    assert cells(r, f"{USER}vanta") == [
        new, f"{USER}vanta", "stdio", "node", "-", "예", on, "★",
    ]
    assert cells(r, f"{USER}web") == [
        new, f"{USER}web", "http", "h.example", "-", "-", on, "",
    ]
    assert cells(r, f"{USER}odd") == [new, f"{USER}odd", "http", "-", "-", "-", on, ""]
    assert cells(r, f"{USER}hidden") == [
        new, f"{USER}hidden", "stdio", "(숨김)", "-", "-", on, "",
    ]


def test_preview_names_changes_and_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, srv=PLAIN, gone=PLAIN, same=PLAIN)
    deny(home, "srv")
    record_baseline(home, monkeypatch)
    _srv = {"command": "op", "env": {"SAMPLE_PLAIN": "x"}}
    claude_profile(
        home, settings={}, state={"mcpServers": {"srv": _srv, "same": PLAIN, "added": PLAIN}}
    )
    r = invoke(home, monkeypatch, confirm=never)
    label = "켜짐 방향 변화 · 실행 정보 변경 · op 의존 추가 · env·헤더 키 변경"
    assert cells(r, f"{USER}srv") == [
        label, f"{USER}srv", "stdio", "op", "예", "-", "blocked → active", "★",
    ]
    assert cells(r, f"{USER}gone")[:1] + cells(r, f"{USER}gone")[-2:] == [
        "사라짐", "active → -", "",
    ]
    assert cells(r, f"{USER}added")[0] == "새 등록"
    assert f"{USER}same" not in r.output and "새로 기록" not in r.output


def test_preview_lists_skipped_paths_and_off_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    record_baseline(home, monkeypatch)
    skipped = str(home / "Documents" / ("long-name-" * 7))
    deny(home, "plain")
    claude_profile(home, state={"mcpServers": {"plain": PLAIN}, "projects": {skipped: {}}})

    r = invoke(home, monkeypatch, confirm=never)
    assert cells(r, f"{USER}plain") == [
        "꺼짐 방향 변화", f"{USER}plain", "stdio", "node", "-", "-", "active → blocked", "",
    ]
    assert line_with(r, skipped).startswith("건너뛴 경로")
    document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
    assert [c["kinds"] for c in document["changes"]] == [["disabled"]]
    assert document["skipped_paths"] == [skipped]
    # 둘 다 doctor 에는 나오지 않는다
    assert run_drift(home, monkeypatch) == []


@pytest.mark.parametrize(
    ("folder", "shown"), [("repo", "repo"), ("\x1b[1m[red]", "\\x1b[1m[red]")]
)
def test_preview_names_the_project_turned_on_again(
    folder: str, shown: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """상태는 전후가 같아서, 경로가 없으면 확인하는 사람이 무엇이 켜졌는지 모른다."""
    home, project = off_in_one_project(tmp_path, monkeypatch, folder)
    set_off(home, project)
    add_user_server(home, "added", PLAIN)
    write_exceptions(home, exception())
    path = f"{home}/dev/{shown}"

    r = invoke(home, monkeypatch, confirm=never)
    assert cells(r, OP_ID) == [
        "켜짐 방향 변화", OP_ID, "stdio", "op", "예", "-", "active → active", "★",
    ]
    lines = r.output.splitlines()
    (table_end,) = [i for i, line in enumerate(lines) if line.startswith("└")]
    assert lines[table_end + 1] == f"다시 켜진 프로젝트: {OP_ID} — {path}"
    assert lines[table_end + 2] == f"★ 새로 확인할 예외: {EXCEPTION}"
    document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
    assert {c["entry_id"]: c["enabled_in"] for c in document["changes"]} == {
        OP_ID: [path],
        f"{USER}added": [],
    }


def test_preview_says_when_there_was_nothing_to_compare_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)

    def shown() -> tuple[list[str], str]:
        output = invoke(home, monkeypatch, confirm=never).output
        document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
        notes = ("기준값 없음", "기준값 사라짐", "기준값 손상")
        return [note for note in notes if note in output], document["baseline_status"]

    assert shown() == (["기준값 없음"], "absent")
    for _ in range(2):
        assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert shown() == ([], "ok")
    write_text(baseline_path(), "{")
    assert shown() == (["기준값 손상"], "corrupt")
    baseline_path().unlink()
    assert shown() == (["기준값 사라짐"], "vanished")


def test_preview_tells_what_recording_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    outside, refused = "Claude·Codex 밖의 터미널", "이대로는 기록하지 않습니다"

    def last_line(*args: str) -> str:
        line = invoke(home, monkeypatch, *args, confirm=never).output.splitlines()[-1]
        assert line.startswith("미리보기라 파일을 쓰지 않았습니다.")
        return line

    plain = last_line()
    assert "`--apply`" in plain and "★" not in plain and outside not in plain
    add_user_server(home, "op-srv", OP)
    marked = last_line()
    assert "`--apply`" in marked and "★" in marked and outside in marked
    write_text(home / ".cursor" / "mcp.json", "{")
    assert refused in last_line() and "`--apply`" not in last_line()
    assert last_line("--allow-partial") == marked


def test_counts_cover_every_recorded_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    first = invoke(home, monkeypatch, "--apply", confirm=never)
    count = len(recorded().entries)
    assert count > 5
    lines = first.output.splitlines()
    assert f"기록될 항목: {count}건" in lines
    assert f"기록함: {count}건 → {baseline_path()}" in lines
    assert "파일을 쓰지 않았습니다" not in first.output

    # 달라진 것이 없어도 수는 기록될 전체다
    again = invoke(home, monkeypatch, confirm=never)
    assert f"기록될 항목: {count}건" in again.output.splitlines()
    assert "달라진 등록이 없습니다" in again.output and "│" not in again.output


# ---------- 화면 글자 ----------


def test_rows_are_never_cut_or_wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    project = home / "dev" / ("long-name-" * 7)
    name = "server-" * 12
    write_json(project / ".mcp.json", {"mcpServers": {name: PLAIN}})
    claude_profile(home, settings={}, state={"projects": {str(project): {}}})
    entry_id = f"claude:claude:project:{project}:{name}"

    first = invoke(home, monkeypatch, confirm=never)
    assert cells(first, entry_id)[:2] == ["새로 기록", entry_id]
    record_baseline(home, monkeypatch)
    write_json(project / ".mcp.json", {"mcpServers": {name: {**OP, "env": {"SAMPLE": "x"}}}})
    second = invoke(home, monkeypatch, confirm=never)
    label = "실행 정보 변경 · op 의존 추가 · env·헤더 키 변경"
    assert cells(second, entry_id)[:2] == [label, entry_id]
    assert "…" not in first.output + second.output


def test_long_messages_are_not_wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    long_name = "long-name-" * 12
    write_exceptions(home, exception(name=long_name))
    r = invoke(home, monkeypatch, "--apply")
    assert r.exit_code == 3 and REFUSAL_MESSAGE in r.output.splitlines()
    assert line_with(r, f"claude name={long_name} (만료 2027-01-15)").startswith("★")

    broken = write_text(home / f".claude-{long_name}" / "settings.json", "{")
    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert r.exit_code == 2 and line_with(r, str(broken)).startswith("읽지 못한 파일")


def test_markup_in_server_name_is_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "[red]x[/red]", {"command": "node"})
    assert "[red]x[/red]" in invoke(home, monkeypatch, confirm=never).output


@pytest.mark.parametrize("name", ["[red]x[/red]", "[/]", "a:key:b", "back\\[slash]"])
def test_names_are_shown_as_written(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    add_user_server(home, name, PLAIN)
    write_exceptions(home, exception(name=name))
    skipped = str(home / "Documents" / name)
    claude_profile(home, state={"mcpServers": {name: PLAIN}, "projects": {skipped: {}}})
    r = invoke(home, monkeypatch, confirm=never)
    assert cells(r, f"{USER}{name}")[1] == f"{USER}{name}"
    assert line_with(r, f"claude name={name} (만료")
    assert line_with(r, skipped)


def test_text_from_the_baseline_file_is_made_printable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    gone = entry("go\x1b[2Kne", command="/bin/\x1b[2K\ud800", transport="\x1b[1mstdio")
    save_baseline(baseline_of(gone, confirmed=frozenset({"\x1b[2K-stale"})))

    r = invoke(home, monkeypatch, confirm=never)
    assert r.exit_code == 0 and "\x1b" not in r.output
    entry_id = "claude:claude:project:-:go\\x1b[2Kne"
    assert cells(r, entry_id)[:4] == [
        "사라짐", entry_id, "\\x1b[1mstdio", "\\x1b[2K\\ud800",
    ]
    assert "\\x1b[2K-stale" in r.output

    r = invoke(home, monkeypatch, "--json", confirm=never)
    assert r.exit_code == 0 and "\x1b" not in r.output
    document = json.loads(r.stdout)
    (change,) = document["changes"]
    assert (change["entry_id"], change["transport"], change["executable"]) == (
        entry_id, "\\x1b[1mstdio", "\\x1b[2K\\ud800",
    )
    assert document["exceptions"]["to_drop"] == ["\\x1b[2K-stale"]


def test_paths_are_made_printable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".claude-\x1b[2K" / "settings.json", "{")
    claude_profile(home, settings={}, state={"projects": {str(home / "Documents" / "\x1b[1m"): {}}})
    r = invoke(home, monkeypatch, confirm=never)
    assert r.exit_code == 0 and "\x1b" not in r.output
    assert line_with(r, "건너뛴 경로", "\\x1b[1m") and line_with(r, "읽지 못한 파일", "\\x1b[2K")
    document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
    assert document["skipped_paths"] == [f"{home}/Documents/\\x1b[1m"]
    assert document["read_failures"] == [
        {"path": f"{home}/.claude-\\x1b[2K/settings.json", "role": "state"}
    ]


def test_merged_entry_tells_how_many_launches_it_hides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    main, linked = make_worktree(tmp_path)
    write_json(main / ".mcp.json", {"mcpServers": {"differs": PLAIN, "same": PLAIN}})
    write_json(
        linked / ".mcp.json", {"mcpServers": {"differs": {"command": "deno"}, "same": PLAIN}}
    )
    claude_profile(home, settings={}, state={"projects": {str(main): {}, str(linked): {}}})
    prefix = f"claude:claude:project:{(main / '.git').resolve()}:"

    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert cells(r, f"{prefix}differs")[3] == "node (외 1개)"
    assert cells(r, f"{prefix}same")[3] == "node"
    assert len(recorded().entries[f"{prefix}differs"].launch_fps) == 2

    baseline_path().unlink()
    document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
    assert [(c["executable"], c["launch_count"]) for c in document["changes"]] == [
        ("node", 2),
        ("node", 1),
    ]


def test_outputs_have_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    source = (home / ".claude.json").read_text(encoding="utf-8")
    assert PLANTED in source and OP_REF in source
    texts: list[str] = []

    def collect() -> None:
        for args in ((), ("--json",), ("--apply",), ("--apply", "--json", "--allow-partial")):
            texts.append(invoke(home, monkeypatch, *args, confirm=confirmed).output)
        texts.append(baseline_path().read_text(encoding="utf-8"))

    collect()
    # 차단을 풀어 표식이 든 등록들이 주의 대상 변화로 나오게 한다
    deny(home)
    report = run_doctor(ctx=CheckContext(), only=CHECKS)
    assert {r.check_name for r in report.results} == set(CHECKS)
    texts.append(json.dumps([r.to_dict() for r in report.results], ensure_ascii=False))
    collect()
    assert any("planted-stdio" in text and "켜짐 방향 변화" in text for text in texts)
    for text in texts:
        assert PLANTED not in text and OP_REF not in text


# ---------- 기록 ----------


def test_first_apply_without_attention_needs_no_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert r.exit_code == 0 and CONFIRMING not in r.output
    assert load_baseline().status is BaselineStatus.OK
    assert run_drift(home, monkeypatch) == []


def test_salt_and_created_at_kept_across_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(mcp_scan, "utc_now", lambda: NOW)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    first, first_bytes = recorded(), baseline_path().read_bytes()
    monkeypatch.setattr(mcp_scan, "utc_now", lambda: NOW + timedelta(days=1))
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    second = recorded()

    assert second.salt == first.salt and second.entries == first.entries
    assert (first.created_at, first.updated_at) == (STAMP, STAMP)
    assert (second.created_at, second.updated_at) == (STAMP, "2026-12-21T01:02:03Z")
    assert prev_path(baseline_path()).read_bytes() == first_bytes


def test_attention_requires_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "op-srv", OP)
    # 바꿔 끼우지 않는다. CliRunner 의 입력은 터미널이 아니다
    r = invoke(home, monkeypatch, "--apply")
    assert r.exit_code == 3 and not baseline_path().exists() and "우회하지 말고" in r.output
    r = invoke(home, monkeypatch, "--apply", confirm=answer(ConfirmOutcome.AGENT_ENV))
    assert r.exit_code == 3 and not baseline_path().exists()
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert OP_ID in recorded().entries and run_drift(home, monkeypatch) == []


@pytest.mark.parametrize("outcome", [o for o in ConfirmOutcome if o is not ConfirmOutcome.CONFIRMED])
def test_every_other_outcome_refuses(
    outcome: ConfirmOutcome, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    before = tree_digest(home)
    r = invoke(home, monkeypatch, "--apply", confirm=answer(outcome))
    assert r.exit_code == 3 and tree_digest(home) == before
    reason, message = human_confirm.refusal_text(ConfirmResult(outcome)).split("\n")
    assert r.output.splitlines()[-2:] == [reason, message]


def test_refused_apply_keeps_files_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    for _ in range(2):
        assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    add_user_server(home, "op-srv", OP)
    before = tree_digest(home)
    names = sorted(p.name for p in baseline_path().parent.iterdir())
    assert names == ["mcp-baseline.json", "mcp-baseline.json.prev"]
    r = invoke(home, monkeypatch, "--apply", confirm=answer(ConfirmOutcome.MISMATCH))
    assert r.exit_code == 3 and "확인 코드가 일치하지 않습니다." in r.output
    assert "기록함" not in r.output and tree_digest(home) == before


@pytest.mark.parametrize(
    ("typed", "marker", "code"),
    [
        ("hjkm\n", None, 0),
        ("hjkn\n", None, 3),
        ("", None, 3),
        ("hjkm\n", "CODEX_SANDBOX", 3),
    ],
)
def test_person_at_a_terminal_confirms_with_the_shown_code(
    typed: str,
    marker: str | None,
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """확인 함수를 바꿔 끼우지 않고 코드와 입력만 정한다."""
    home = _home(tmp_path, monkeypatch, op_srv=OP, plain=PLAIN)
    monkeypatch.setattr(human_confirm, "make_code", lambda: "HJKM")
    if marker is not None:
        monkeypatch.setenv(marker, "x")
    r = invoke(home, monkeypatch, "--apply", runner=TtyRunner(monkeypatch), typed=typed)
    assert r.exit_code == code, r.output
    if code:
        assert not baseline_path().exists() and REFUSAL_MESSAGE in r.output
        return
    assert set(recorded().entries) == {OP_ID, f"{USER}plain"}
    # 표를 먼저 보고, 확인할 것만 다시 본 뒤 코드를 입력한다
    table, asked = r.output.split("기록될 항목: 2건\n")
    assert CONFIRMING in table and cells(r, OP_ID)[-1] == "★"
    assert asked.startswith(f"  {OP_ID}\n확인 코드: HJKM\n") and "기록함: 2건" in asked


def test_confirmation_gets_the_marked_rows_in_table_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, z_op=OP, a_op=OP, m_plain=PLAIN)
    write_exceptions(home, exception(name="z-srv"), exception(name="a-srv"))
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def confirm(*args: object, **kwargs: object) -> ConfirmResult:
        calls.append((args, kwargs))
        return ConfirmResult(ConfirmOutcome.MISMATCH)

    r = invoke(home, monkeypatch, "--apply", confirm=confirm)
    expected = [
        f"{USER}a-op",
        f"{USER}z-op",
        "claude name=z-srv (만료 2027-01-15)",
        "claude name=a-srv (만료 2027-01-15)",
    ]
    # 시험용 인자(stdin·code 등)는 넘기지 않는다
    assert calls == [((expected,), {})]
    marked = [line for line in r.output.splitlines() if "★" in line]
    assert [item for line in marked for item in expected if item in line] == expected
    assert len(marked) == len(expected)


def test_confirming_line_is_above_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    r = invoke(home, monkeypatch, "--apply")
    lines = r.output.splitlines()
    assert lines.index(CONFIRMING) < lines.index(line_with(r, "│", OP_ID))
    # 거부할 것이 이미 정해졌으면 기록한다고 말하지 않는다
    write_text(home / ".cursor" / "mcp.json", "{")
    assert CONFIRMING not in invoke(home, monkeypatch, "--apply", confirm=never).output


def test_only_the_shown_plan_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)

    def confirm(*_args: object) -> ConfirmResult:
        add_user_server(home, "op-late", OP)
        return ConfirmResult(ConfirmOutcome.CONFIRMED)

    assert invoke(home, monkeypatch, "--apply", confirm=confirm).exit_code == 0
    assert set(recorded().entries) == {OP_ID}
    assert warnings_of(home, monkeypatch) == [f"새 등록: {USER}op-late"]


def test_never_executes_and_writes_only_state_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    block_exec(monkeypatch)
    before = tree_digest(home, exclude=baseline_path().parent)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert tree_digest(home, exclude=baseline_path().parent) == before
    assert sorted(p.name for p in baseline_path().parent.iterdir()) == ["mcp-baseline.json"]


@pytest.mark.parametrize("flag", ["--yes", "--force", "-y"])
def test_skip_flags_do_not_exist(
    flag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    r = invoke(home, monkeypatch, "--apply", flag, confirm=never)
    assert r.exit_code == 2 and "No such option" in r.output
    assert not baseline_path().exists()


def test_save_failure_keeps_files_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    for _ in range(2):
        assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    add_user_server(home, "later", PLAIN)
    before = tree_digest(home)
    monkeypatch.setattr(os, "replace", no_space)
    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert r.exit_code == 1 and "No space left on device" in r.output
    assert "기록함" not in r.output and tree_digest(home) == before


# ---------- 읽기 실패 ----------


def test_read_failure_refuses_and_allow_partial_keeps_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    docs = recorded().entries["cursor:-:user:-:docs"]
    broken = write_text(home / ".cursor" / "mcp.json", "{")
    add_user_server(home, "later", PLAIN)
    before = tree_digest(home)

    r = invoke(home, monkeypatch, "--apply", confirm=never)
    # 종료 코드 2 는 사용법 오류와 같아서 이유와 경로로 구분한다
    assert r.exit_code == 2 and str(broken) in r.output
    assert "읽지 못한 파일이 있어 기록하지 않았습니다" in r.output
    assert "allow-partial" not in r.output and "기록함" not in r.output
    assert tree_digest(home) == before

    r = invoke(home, monkeypatch, "--apply", "--allow-partial", confirm=never)
    assert r.exit_code == 0 and "사라짐" not in r.output
    assert recorded().entries["cursor:-:user:-:docs"] == docs
    assert f"{USER}later" in recorded().entries


def test_withheld_entries_keep_the_previous_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    team = "claude:claude-team:user:-:"
    vanta = recorded().entries[f"{team}vanta"]
    settings = write_text(home / ".claude-team" / "settings.json", "{")
    add_user_server(home, "op-late", OP, ".claude-team")

    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert r.exit_code == 2 and str(settings) in r.output
    r = invoke(home, monkeypatch, "--apply", "--allow-partial", confirm=never)
    assert r.exit_code == 0
    assert recorded().entries[f"{team}vanta"] == vanta
    # 판정하지 못한 새 등록은 기록하지 않아, 읽을 수 있게 되면 새 등록으로 나온다
    assert f"{team}op-late" not in recorded().entries
    write_json(settings, {})
    assert f"새 등록: {team}op-late" in warnings_of(home, monkeypatch)


@needs_permissions
def test_partial_record_keeps_off_records_of_closed_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """못 본 프로젝트의 끔 기록이 빠지면 거기서 다시 켜도 경고가 나지 않는다."""
    home, project = off_in_one_project(tmp_path, monkeypatch)
    project.parent.chmod(0)
    try:
        r = invoke(home, monkeypatch, "--apply", confirm=never)
        assert r.exit_code == 2 and str(project) in r.output
        r = invoke(home, monkeypatch, "--apply", "--allow-partial", confirm=never)
        assert r.exit_code == 0
    finally:
        project.parent.chmod(0o700)
    assert run_drift(home, monkeypatch) == []
    set_off(home, project)
    assert warnings_of(home, monkeypatch) == [f"켜짐 방향 변화: {OP_ID}"]


def test_record_keeps_off_records_while_the_folder_is_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """없는 폴더는 읽기 실패도 변화도 아니어서, 기록이 끔 기록을 지워도 화면에 나오지 않는다."""
    home, project = off_in_one_project(tmp_path, monkeypatch)
    away = project.rename(project.with_name("away"))
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert "달라진 등록이 없습니다" in invoke(home, monkeypatch, confirm=never).output

    away.rename(project)
    assert run_drift(home, monkeypatch) == []
    set_off(home, project)
    assert warnings_of(home, monkeypatch) == [f"켜짐 방향 변화: {OP_ID}"]
    # 확인하고 기록하면 그 경로가 빠져 경고가 끝난다
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert recorded().entries[OP_ID].disabled_in == () and run_drift(home, monkeypatch) == []


def test_record_keeps_off_records_while_the_project_entry_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, project = off_in_one_project(tmp_path, monkeypatch)
    claude_profile(home, state={"mcpServers": {"op-srv": OP}, "projects": {}})
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert "달라진 등록이 없습니다" in invoke(home, monkeypatch, confirm=never).output

    # 항목이 끔 기록 없이 다시 생긴다
    set_off(home, project)
    assert warnings_of(home, monkeypatch) == [f"켜짐 방향 변화: {OP_ID}"]


@pytest.mark.parametrize("name", ["anvyc.yaml", "anvyc.testhost.yaml"])
def test_unreadable_home_config_refuses_and_keeps_confirmed(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    fingerprints = write_exceptions(home, exception())
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert recorded().confirmed_exceptions == fingerprints and len(fingerprints) == 1
    config = write_text(home / ".anvyc" / name, "doctor: [")
    before = tree_digest(home)

    r = invoke(home, monkeypatch, "--apply", confirm=never)
    assert r.exit_code == 2 and str(config) in r.output and tree_digest(home) == before
    document = json.loads(invoke(home, monkeypatch, "--json", confirm=never).stdout)
    assert document["read_failures"] == [{"path": str(config), "role": "exceptions"}]
    assert document["exceptions"] == {"to_confirm": [], "to_drop": []}

    r = invoke(home, monkeypatch, "--apply", "--allow-partial", confirm=never)
    assert r.exit_code == 0 and recorded().confirmed_exceptions == fingerprints


def test_read_failure_comes_before_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    write_text(home / ".cursor" / "mcp.json", "{")
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 2
    r = invoke(home, monkeypatch, "--apply", "--json", confirm=never)
    assert (r.exit_code, json.loads(r.stdout)["refused"]) == (2, "read-failure")

    partial = ("--apply", "--allow-partial")
    r = invoke(home, monkeypatch, *partial, "--json", confirm=never)
    assert (r.exit_code, json.loads(r.stdout)["refused"]) == (3, "human-confirmation")
    r = invoke(home, monkeypatch, *partial, confirm=answer(ConfirmOutcome.MISMATCH))
    assert r.exit_code == 3 and not baseline_path().exists()
    assert invoke(home, monkeypatch, *partial, confirm=confirmed).exit_code == 0
    assert set(recorded().entries) == {OP_ID}


# ---------- 흡수 방지 ----------


def test_deleting_or_corrupting_baseline_does_not_absorb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "op-srv", OP)
    for _ in range(2):
        assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert run_drift(home, monkeypatch) == []
    baseline_path().unlink()
    msgs = warnings_of(home, monkeypatch)
    assert "기준값 사라짐 — 사용자가 확인 후 다시 기록" in msgs
    assert "최초 발견(미확인): claude:claude:user:-:op-srv" in msgs
    # 지운 뒤의 기록도 다시 확인받아야 한다
    assert invoke(home, monkeypatch, "--apply").exit_code == 3
    prev_path(baseline_path()).unlink()
    assert any("최초 발견" in m for m in [r.message for r in run_drift(home, monkeypatch)])
    assert invoke(home, monkeypatch, "--apply").exit_code == 3


def test_corrupt_baseline_drops_confirmed_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    write_exceptions(home, exception())
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    # 손상 전에는 확인된 예외가 경고를 낮춘다
    add_user_server(home, "op-srv", {"command": "op", "args": ["read"]})
    (result,) = run_drift(home, monkeypatch)
    assert result.severity is Severity.INFO and "승인 예외" in result.message

    write_text(baseline_path(), "{")
    results = run_drift(home, monkeypatch)
    assert [(r.severity, r.message.partition(":")[0]) for r in results] == [
        (Severity.WARNING, "기준값 손상"),
        (Severity.WARNING, "최초 발견(미확인)"),
        (Severity.INFO, "예외 미확인"),
    ]
    assert line_with(invoke(home, monkeypatch, confirm=never), EXCEPTION).startswith("★")
    r = invoke(home, monkeypatch, "--apply")
    assert r.exit_code == 3 and baseline_path().read_text(encoding="utf-8") == "{"
    # 확인받고 다시 기록하면 깨진 파일은 직전 기록 자리에 남는다
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert prev_path(baseline_path()).read_text(encoding="utf-8") == "{"
    assert len(recorded().confirmed_exceptions) == 1 and run_drift(home, monkeypatch) == []


def test_exception_changes_need_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    first = write_exceptions(home, exception())
    assert line_with(invoke(home, monkeypatch, confirm=never), EXCEPTION).startswith("★")
    r = invoke(home, monkeypatch, "--apply")
    assert r.exit_code == 3 and CONFIRMING in r.output and not baseline_path().exists()
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert recorded().confirmed_exceptions == first

    # 만료일만 늘려도 다른 예외다
    longer = write_exceptions(home, exception(expires_on="2027-02-15"))
    preview = invoke(home, monkeypatch, confirm=never)
    assert line_with(preview, "만료 2027-02-15").startswith("★")
    (old,) = first
    assert "★" not in line_with(preview, "빠질 예외", old[:12]) and old not in preview.output
    assert invoke(home, monkeypatch, "--apply").exit_code == 3
    assert recorded().confirmed_exceptions == first
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    assert recorded().confirmed_exceptions == longer and longer != first

    write_exceptions(home)
    assert invoke(home, monkeypatch, "--apply", confirm=never).exit_code == 0
    assert recorded().confirmed_exceptions == frozenset()


def test_confirmed_exception_does_not_replace_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """예외로 INFO 가 된 변화도, 기록하면 예외가 끝난 뒤 다시 경고하지 않으므로 확인받는다."""
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    write_exceptions(home, exception())
    assert invoke(home, monkeypatch, "--apply", confirm=confirmed).exit_code == 0
    add_user_server(home, "op-srv", {"command": "op", "args": ["read"]})
    assert warnings_of(home, monkeypatch) == []
    assert cells(invoke(home, monkeypatch, confirm=never), OP_ID)[-1] == "★"
    before = tree_digest(home)
    assert invoke(home, monkeypatch, "--apply").exit_code == 3
    assert tree_digest(home) == before


# ---------- JSON ----------


def _as_is(_home: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    """준비할 것이 없다."""


def _break_source(home: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    write_text(home / ".cursor" / "mcp.json", "{")


def _add_op(home: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    add_user_server(home, "op-srv", OP)


def _fail_save(_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "replace", no_space)


@pytest.mark.parametrize(
    ("prepare", "args", "code", "applied", "refused"),
    [
        (_as_is, (), 0, False, None),
        (_as_is, ("--apply",), 0, True, None),
        (_fail_save, ("--apply",), 1, False, None),
        (_break_source, (), 0, False, None),
        (_break_source, ("--apply",), 2, False, "read-failure"),
        (_break_source, ("--apply", "--allow-partial"), 0, True, None),
        (_add_op, (), 0, False, None),
        (_add_op, ("--apply",), 3, False, "human-confirmation"),
    ],
)
def test_json_is_one_document_on_every_exit(
    prepare: Callable[[Path, pytest.MonkeyPatch], None],
    args: tuple[str, ...],
    code: int,
    applied: bool,
    refused: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    prepare(home, monkeypatch)
    r = invoke(home, monkeypatch, "--json", *args, confirm=never)
    document = json.loads(r.stdout)
    assert (r.exit_code, document["applied"], document["refused"]) == (code, applied, refused)
    # 기록한 뒤에도 기록하기 전의 상태를 적는다
    assert document["baseline_status"] == "absent"
    assert baseline_path().exists() is applied
    assert ("No space left on device" in r.stderr) is (code == 1)
    assert bool(r.stderr) is (code == 1)


def test_json_apply_refuses_without_prompting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "op-srv", OP)
    r = invoke(home, monkeypatch, "--apply", "--json", confirm=never)
    assert r.exit_code == 3 and json.loads(r.output)["refused"] == "human-confirmation"


def test_json_document_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=PLAIN, plain=PLAIN)
    deny(home, "op-srv")
    (old,) = write_exceptions(home, exception(name="other"))
    record_baseline(home, monkeypatch, confirmed=frozenset({old}))
    write_exceptions(home, exception())
    skipped = str(home / "Downloads" / "repo")
    claude_profile(
        home, settings={}, state={"mcpServers": {"op-srv": OP}, "projects": {skipped: {}}}
    )
    broken = write_text(home / ".cursor" / "mcp.json", "{")

    r = invoke(home, monkeypatch, "--json", confirm=never)
    assert json.loads(r.stdout) == {
        "baseline_status": "ok",
        "changes": [
            {
                "kinds": ["enabled", "launch-changed", "op-added"],
                "entry_id": OP_ID,
                "transport": "stdio",
                "executable": "op",
                "launch_count": 1,
                "op_dependent": True,
                "vanta": False,
                "state_before": "blocked",
                "state_after": "active",
                "enabled_in": [],
                "needs_confirmation": True,
            },
            {
                "kinds": ["removed"],
                "entry_id": f"{USER}plain",
                "transport": "stdio",
                "executable": "node",
                "launch_count": 1,
                "op_dependent": False,
                "vanta": False,
                "state_before": "active",
                "state_after": None,
                "enabled_in": [],
                "needs_confirmation": False,
            },
        ],
        "exceptions": {"to_confirm": [EXCEPTION], "to_drop": [old[:12]]},
        "skipped_paths": [skipped],
        "read_failures": [{"path": str(broken), "role": "source"}],
        "needs_confirmation": True,
        "applied": False,
        "refused": None,
    }


# ---------- 기록 계획 ----------


def scan_of(
    *entries: McpEntry,
    previous: Baseline | None = None,
    exceptions: tuple[McpException, ...] = (),
    unreadable: tuple[str, ...] = (),
    **found: Any,
) -> McpScan:
    """파일 없이 만든 스캔. found 는 수집 결과의 읽기 실패·건너뛴 경로다."""
    status = BaselineStatus.ABSENT if previous is None else BaselineStatus.OK
    return McpScan(
        load=BaselineLoad(status, previous, Path("/state/mcp-baseline.json")),
        salt="salt-1",
        inventory=inventory(*entries, **found),
        exceptions=ExceptionsLoad(exceptions, (), (), unreadable),
        today=date(2026, 12, 20),
    )


def approved(name: str, expires_on: str = "2027-01-15", index: int = 1) -> McpException:
    return McpException(
        index=index,
        client="claude",
        profile=None,
        scope=None,
        project=None,
        name=name,
        plugin=None,
        reason="r",
        approved_on=date(2026, 12, 1),
        expires_on=date.fromisoformat(expires_on),
    )


def test_plan_keeps_previous_records_of_what_it_could_not_read() -> None:
    seen, withheld, gone = (entry(n, source="old") for n in ("seen", "withheld", "gone"))
    unread = entry("unread", client="cursor", profile="-", scope="user", source="old")
    partly = entry("partly", client="cursor", profile="-", scope="user", source="old")
    codex = entry("unread", client="codex", profile="codex", scope="user", source="old")
    failures = (
        ReadFailure("/h/.claude.json", "source", ("claude:claude:user:", "cursor:-:user:")),
        ReadFailure("/h/.codex/config.toml", "source", ("codex:codex:",)),
    )
    now_seen, now_partly = replace(seen, source="new"), replace(partly, source="new")
    scan = scan_of(
        now_seen,
        replace(withheld, state=State.UNREADABLE, source="new"),
        entry("withheld-new", state=State.UNREADABLE),
        now_partly,
        previous=baseline_of(seen, withheld, gone, unread, partly, codex),
        failures=failures,
    )
    plan = mcp_scan.plan_update(scan, now=NOW)
    assert plan.failures == failures
    # 지금 읽은 것은 실패한 접두사 아래라도 화면에 보인 값으로 기록한다
    assert plan.new_baseline.entries == {
        e.entry_id: e for e in (now_seen, withheld, unread, now_partly, codex)
    }


def test_plan_without_previous_records_only_what_was_read() -> None:
    seen = entry("seen")
    failures = (ReadFailure("/h/.cursor/mcp.json", "source", ("cursor:-:user:",)),)
    scan = scan_of(seen, entry("withheld", state=State.UNREADABLE), failures=failures)
    plan = mcp_scan.plan_update(scan, now=NOW)
    assert plan.new_baseline.entries == {seen.entry_id: seen}


def test_plan_drops_off_records_only_where_the_comparison_saw_them_turned_on() -> None:
    """비교가 모른다고 넘긴 경로(못 엶·없어짐·다른 프로필에만 있음)는 이전 기록 그대로 둔다."""
    kept = ("/h/closed", "/h/gone", "/h/off", "/h/other-profile")
    old = entry("srv", scope="user", disabled_in=(*kept, "/h/turned-on"))
    now = replace(old, disabled_in=("/h/new", "/h/off"), source="new")
    added = entry("added", scope="user", disabled_in=("/h/new",))
    scan = scan_of(
        now,
        added,
        previous=baseline_of(old),
        failures=(ReadFailure("/h/closed", "source", ("claude:claude:local:",)),),
        claude_project_paths={
            "claude": frozenset({"/h/new", "/h/off", "/h/turned-on"}),
            "claude-work": frozenset({"/h/other-profile"}),
        },
    )
    recording = mcp_scan.plan_update(scan, now=NOW).new_baseline
    assert recording.entries == {
        old.entry_id: replace(now, disabled_in=tuple(sorted((*kept, "/h/new")))),
        added.entry_id: added,
    }
    # 이대로 기록하면 지금은 달라진 것이 없다
    assert diff_inventory(recording, scan.inventory).changes == ()


def test_plan_describes_this_record(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANVYC_HOSTNAME", "testhost")
    seoul = NOW.astimezone(timezone(timedelta(hours=9)))
    first = mcp_scan.plan_update(scan_of(skipped_paths=("/Volumes/x",)), now=seoul)
    assert first.new_baseline == Baseline(
        salt="salt-1",
        created_at=STAMP,
        updated_at=STAMP,
        anvyc_version=__version__,
        hostname="testhost",
        entries={},
        confirmed_exceptions=frozenset(),
    )
    assert first.skipped_paths == ("/Volumes/x",) and first.diff.first_seen

    later = mcp_scan.plan_update(scan_of(previous=baseline_of()), now=NOW)
    assert later.new_baseline.created_at == "2026-12-16T00:00:00Z"
    assert later.new_baseline.updated_at == STAMP and not later.diff.first_seen


def test_plan_sorts_exceptions_by_what_recording_does() -> None:
    kept, new, last_day = approved("kept"), approved("new"), approved("last", "2026-12-20")
    expired, never_confirmed = approved("old", "2026-12-19"), approved("older", "2026-12-19")
    previous = baseline_of(
        confirmed=frozenset({kept.fingerprint, expired.fingerprint, "0-deleted", "f-deleted"})
    )
    listed = (new, kept, last_day, expired, never_confirmed, replace(new, index=6))
    plan = mcp_scan.plan_update(scan_of(previous=previous, exceptions=listed), now=NOW)

    assert [e.name for e in plan.exceptions_to_confirm] == ["new", "last"]
    assert plan.exceptions_to_drop == tuple(sorted([expired.fingerprint, "0-deleted", "f-deleted"]))
    assert plan.new_baseline.confirmed_exceptions == {
        e.fingerprint for e in (kept, new, last_day)
    }


def test_plan_leaves_exceptions_alone_when_home_config_is_unreadable() -> None:
    failure = ReadFailure("/h/.cursor/mcp.json", "source", ("cursor:-:user:",))
    scan = scan_of(
        previous=baseline_of(confirmed=frozenset({"abc"})),
        unreadable=("/h/.anvyc/anvyc.yaml", "/h/.anvyc/anvyc.testhost.yaml"),
        failures=(failure,),
    )
    plan = mcp_scan.plan_update(scan, now=NOW)
    assert plan.failures == (
        failure,
        ReadFailure("/h/.anvyc/anvyc.yaml", "exceptions", ()),
        ReadFailure("/h/.anvyc/anvyc.testhost.yaml", "exceptions", ()),
    )
    assert plan.new_baseline.confirmed_exceptions == {"abc"}
    assert (plan.exceptions_to_confirm, plan.exceptions_to_drop) == ((), ())
    assert not plan.needs_confirmation


def test_plan_needs_confirmation_for_attention_or_new_exceptions() -> None:
    def needed(*entries: McpEntry, exceptions: tuple[McpException, ...] = ()) -> bool:
        plan = mcp_scan.plan_update(scan_of(*entries, exceptions=exceptions), now=NOW)
        return plan.needs_confirmation

    plain = entry("a-plain")
    assert not needed() and not needed(plain)
    assert needed(plain, entry("z-op", op_dependent=True))
    assert needed(plain, entry("z-vanta", vanta_related=True))
    assert not needed(entry("off", op_dependent=True, state=State.BLOCKED))
    assert needed(plain, exceptions=(approved("x"),))
    assert not needed(plain, exceptions=(approved("x", "2026-12-19"),))


def _attention(baseline: Baseline | None, inv: Inventory) -> frozenset[str]:
    return frozenset(c.entry_id for c in diff_inventory(baseline, inv).changes if c.attention)


@pytest.mark.parametrize("vanta", [False, True], ids=["plain", "vanta"])
def test_unconfirmed_record_never_loses_a_later_warning(vanta: bool) -> None:
    """확인 없이 끝나는 기록은, 안 했을 때 나올 나중의 WARNING 을 하나도 없애지 않는다."""
    project = "/h/p"
    none: frozenset[str] = frozenset()
    one = frozenset({project})
    registered = [
        (
            entry(
                "srv",
                scope="user",
                vanta_related=vanta,
                state=state,
                fp=fp,
                op_dependent=op,
                disabled_in=disabled_in,
            ),
            known,
        )
        for state, fp, op, (disabled_in, known) in itertools.product(
            (State.ACTIVE, State.PENDING, State.BLOCKED),
            ("fp-0", "fp-1"),
            (False, True),
            (((), none), ((), one), ((project,), one)),
        )
    ]

    def found(
        *entries: McpEntry, known: frozenset[str] = none, **kw: Any
    ) -> Inventory:
        return inventory(*entries, claude_project_paths={"claude": known}, **kw)

    unreadable_file = ReadFailure("/h/.claude.json", "source", ("claude:claude:",))
    scenes = [found(e, known=known) for e, known in registered] + [
        found(),
        found(known=one),
        found(failures=(unreadable_file,)),
        found(entry("srv", scope="user", vanta_related=vanta, state=State.UNREADABLE)),
    ]
    previous: list[Baseline | None] = [baseline_of(e) for e, _ in registered]
    previous += [None, baseline_of()]

    recorded_as: dict[tuple[McpEntry, ...], list[frozenset[str]]] = {}
    broken: list[tuple[int, int, int]] = []
    unconfirmed = warned = 0
    for p, before in enumerate(previous):
        without_record = [_attention(before, later) for later in scenes]
        scan = scan_of(previous=before)
        for n, now in enumerate(scenes):
            plan = mcp_scan.plan_update(replace(scan, inventory=now), now=NOW)
            if plan.needs_confirmation:
                continue
            unconfirmed += 1
            key = tuple(plan.new_baseline.entries.values())
            if key not in recorded_as:
                recorded_as[key] = [_attention(plan.new_baseline, later) for later in scenes]
            for m, (lost, kept) in enumerate(
                zip(without_record, recorded_as[key], strict=True)
            ):
                warned += bool(lost)
                if not lost <= kept:
                    broken.append((p, n, m))
    assert unconfirmed and warned
    # (이전 기준값, 지금, 나중) 의 번호
    assert broken[:5] == []


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"command": "/usr/local/bin/op"}, "op"),
        ({"command": None, "command_hash": "h"}, "(숨김)"),
        ({"command": None, "transport": "http", "url_host": "h.example"}, "h.example"),
        ({"command": "srv", "transport": "sse", "url_host": "h.example"}, "h.example"),
        ({"command": "/bin/srv", "transport": "http"}, "srv"),
        ({"command": "srv", "url_host": "h.example"}, "srv"),
        ({"command": None, "url_host": "h.example"}, "h.example"),
        ({"command": None}, None),
    ],
)
def test_executable_is_a_file_name_or_a_host(
    fields: dict[str, Any], shown: str | None
) -> None:
    plan = mcp_scan.plan_update(scan_of(entry("x", **fields)), now=NOW)
    document: Any = mcp_scan.plan_to_json(
        plan, status=BaselineStatus.ABSENT, applied=False, refused=None
    )
    assert [change["executable"] for change in document["changes"]] == [shown]


def test_utc_now_is_the_current_time_in_utc() -> None:
    before = datetime.now(UTC)
    now = mcp_scan.utc_now()
    assert before <= now <= datetime.now(UTC) and now.tzinfo is UTC
