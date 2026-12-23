"""vanta-local-mcp 점검 — 지금 켜진 로컬 Vanta MCP 접근 경로가 있는지."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.checks.vanta_local_mcp import SUGGEST_BLOCK, VantaLocalMcpCheck
from anvyc.core import mcp_scan
from anvyc.core.doctor import _REGISTRY, run_doctor
from anvyc.core.mcp_baseline import BaselineLoad, BaselineStatus, baseline_path
from anvyc.core.mcp_exceptions import ExceptionsLoad, load_exceptions
from anvyc.core.mcp_inventory import InventoryPaths
from anvyc.core.mcp_model import McpEntry, PluginFact, ReadFailure, State
from anvyc.core.mcp_scan import McpScan, build_scan

from ._mcp_env import (
    OP_REF,
    PLANTED,
    add_user_server,
    block_exec,
    claude_profile,
    count_calls,
    deny,
    entry,
    exception,
    fake_home,
    full_fixture,
    inventory,
    make_worktree,
    record_baseline,
    run_drift,
    run_vanta,
    tree_digest,
    use_test_paths,
    write_exceptions,
    write_json,
    write_text,
)

SCRIPT = "/h/.local/bin/start-vanta-mcp.sh"
LOCAL = {"command": SCRIPT}
REMOTE = {"type": "http", "url": "https://api.vanta.com/mcp"}
ID = "claude:claude:user:-:"
WARN = f"로컬 Vanta MCP 켜짐(active): {ID}vanta"
ONE_LAYER = (
    f"차단이 한 겹만 남음: {ID}vanta — deniedMcpServers 에 serverName·serverCommand 두 항목을 둔다"
)
POLICY = "Vanta 접근 정책: 접근 경로 아님, 켜려면 예외 승인 — "
PLUGIN = "vanta@claude-plugins-official"
UNCONFIRMED = (
    "예외 미확인: `anvyc mcp baseline` 미리보기 뒤 사용자가 터미널에서 `--apply` — "
)
UNREAD = "미확인: 읽지 못함 — Vanta 등록 여부 판정 불가"


def _messages(results: list[CheckResult]) -> list[tuple[Severity, str]]:
    return [(r.severity, r.message) for r in results]


def _home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    servers: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> Path:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings=settings or {}, state={"mcpServers": servers or {}})
    return home


def test_registered() -> None:
    assert isinstance(_REGISTRY["vanta-local-mcp"], VantaLocalMcpCheck)


def test_no_vanta_has_no_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_vanta(fake_home(tmp_path, monkeypatch), monkeypatch) == []
    home = _home(tmp_path, monkeypatch, {"plain": {"command": "node"}})
    assert run_vanta(home, monkeypatch) == []


def test_active_local_vanta_warns_without_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    add_user_server(home, "vanta", LOCAL)
    (r,) = run_vanta(home, monkeypatch)
    assert (r.severity, r.message) == (Severity.WARNING, WARN)
    assert r.check_name == "vanta-local-mcp"
    assert r.suggestion == SUGGEST_BLOCK and r.location == home / ".claude.json"


@pytest.mark.parametrize("text", [None, "{"])
def test_local_vanta_warns_whatever_the_baseline_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    if text is None:
        record_baseline(home, monkeypatch)
    else:
        write_text(baseline_path(), text)
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.WARNING, WARN)]


def test_unknown_transport_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": {"type": "ws", "url": "wss://h.example"}})
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.WARNING, WARN)]


def test_block_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    both = [{"serverName": "vanta"}, {"serverCommand": [SCRIPT]}]
    claude_profile(home, settings={"deniedMcpServers": both})
    assert run_vanta(home, monkeypatch) == []

    deny(home, "vanta")
    (name_only,) = run_vanta(home, monkeypatch)
    assert (name_only.severity, name_only.message) == (Severity.INFO, ONE_LAYER)
    assert name_only.suggestion is None and name_only.location == home / ".claude.json"

    claude_profile(home, settings={"deniedMcpServers": both[1:]})
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.INFO, ONE_LAYER)]

    deny(home)
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.WARNING, WARN)]


def test_codex_disabled_is_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = home / ".codex" / "config.toml"
    write_text(config, f'[mcp_servers.vanta]\ncommand = "{SCRIPT}"\nenabled = false\n')
    assert run_vanta(home, monkeypatch) == []
    write_text(config, f'[mcp_servers.vanta]\ncommand = "{SCRIPT}"\n')
    assert _messages(run_vanta(home, monkeypatch)) == [
        (Severity.WARNING, "로컬 Vanta MCP 켜짐(active): codex:codex:user:-:vanta")
    ]


@pytest.mark.parametrize("kind", ["http", "sse"])
def test_blocked_remote_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": {**REMOTE, "type": kind}})
    deny(home, "vanta")
    assert run_vanta(home, monkeypatch) == []


def test_allowlist_only_block_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL}, {"allowedMcpServers": []})
    assert run_vanta(home, monkeypatch) == []


def test_one_deny_layer_with_allowlist_is_still_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = {"allowedMcpServers": [], "deniedMcpServers": [{"serverName": "vanta"}]}
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL}, settings)
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.INFO, ONE_LAYER)]


def test_pending_and_unknown_warn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo = home / "dev" / "repo"
    (repo / ".git").mkdir(parents=True)
    write_json(repo / ".mcp.json", {"mcpServers": {"vanta": LOCAL}})
    claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
    write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"vanta": LOCAL}})
    results = run_vanta(home, monkeypatch)
    assert [r.severity for r in results] == [Severity.WARNING, Severity.WARNING]
    project, cursor = (r.message for r in results)
    assert project.startswith("로컬 Vanta MCP 켜짐(pending): claude:claude:project:")
    assert project.endswith(":vanta")
    assert cursor == "로컬 Vanta MCP 켜짐(unknown): cursor:-:user:-:vanta"


def test_official_plugin_and_remote_are_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(
        tmp_path,
        monkeypatch,
        {"vanta": REMOTE, "vanta-sse": {**REMOTE, "type": "sse"}},
        {"enabledPlugins": {PLUGIN: True, "vanta@off": False}},
    )
    results = run_vanta(home, monkeypatch)
    assert _messages(results) == [
        (Severity.INFO, f"{POLICY}{ID}vanta"),
        (Severity.INFO, f"{POLICY}{ID}vanta-sse"),
        (Severity.INFO, f"{POLICY}플러그인 {PLUGIN} (claude)"),
    ]
    assert all(r.suggestion is None for r in results)
    assert results[2].location == home / ".claude" / "settings.json"


def _two_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """두 프로필이 같은 프로젝트를 알고, 그 프로젝트가 플러그인을 켠다."""
    home = fake_home(tmp_path, monkeypatch)
    repo = home / "dev" / "repo"
    (repo / ".git").mkdir(parents=True)
    write_json(repo / ".claude" / "settings.json", {"enabledPlugins": {PLUGIN: True}})
    state: dict[str, object] = {"projects": {str(repo): {}}}
    claude_profile(home, ".claude-work", settings={}, state=state)
    claude_profile(home, settings={}, state=state)
    return home


def test_same_plugin_file_is_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _two_profiles(tmp_path, monkeypatch)
    (r,) = run_vanta(home, monkeypatch)
    assert r.message == f"{POLICY}플러그인 {PLUGIN} (claude, claude-work)"
    assert r.location == home / "dev" / "repo" / ".claude" / "settings.json"


def test_plugin_lines_split_by_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _two_profiles(tmp_path, monkeypatch)
    item = exception(plugin=PLUGIN, profile="claude-work")
    del item["name"]
    record_baseline(home, monkeypatch, confirmed=write_exceptions(home, item))
    assert _messages(run_vanta(home, monkeypatch)) == [
        (Severity.INFO, f"{POLICY}플러그인 {PLUGIN} (claude)"),
        (Severity.INFO, f"승인 예외(만료 2027-01-15): 플러그인 {PLUGIN} (claude-work)"),
    ]


def test_same_plugin_in_different_files_stays_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    for dirname in (".claude", ".claude-work"):
        claude_profile(home, dirname, settings={"enabledPlugins": {PLUGIN: True}}, state={})
    # 줄 순서는 plugin_id 다음에 파일 경로라 `.claude-work/` 가 `.claude/` 보다 앞이다
    assert [r.message for r in run_vanta(home, monkeypatch)] == [
        f"{POLICY}플러그인 {PLUGIN} (claude-work)",
        f"{POLICY}플러그인 {PLUGIN} (claude)",
    ]


def test_exception_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(
        tmp_path, monkeypatch, {"vanta": LOCAL}, {"enabledPlugins": {PLUGIN: True}}
    )
    plugin = exception(plugin=PLUGIN)
    del plugin["name"]
    confirmed = write_exceptions(home, exception("vanta"), plugin)
    record_baseline(home, monkeypatch, confirmed=confirmed)
    approved = [
        (Severity.INFO, f"승인 예외(만료 2027-01-15): {ID}vanta"),
        (Severity.INFO, f"승인 예외(만료 2027-01-15): 플러그인 {PLUGIN} (claude)"),
    ]
    results = run_vanta(home, monkeypatch)
    assert _messages(results) == approved
    assert all(r.suggestion is None for r in results)

    # 만료일 당일까지는 유효하다
    last = CheckContext(memo={"mcp_scan": build_scan(today=date(2027, 1, 15))})
    assert _messages(run_vanta(home, monkeypatch, ctx=last)) == approved

    later = CheckContext(memo={"mcp_scan": build_scan(today=date(2027, 1, 16))})
    assert _messages(run_vanta(home, monkeypatch, ctx=later)) == [
        (Severity.WARNING, WARN),
        (Severity.INFO, f"{POLICY}플러그인 {PLUGIN} (claude)"),
        (Severity.INFO, "예외 만료, 설정에서 정리: claude name=vanta (만료 2027-01-15)"),
        (Severity.INFO, f"예외 만료, 설정에서 정리: claude plugin={PLUGIN} (만료 2027-01-15)"),
    ]


def test_unconfirmed_exception_is_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    write_exceptions(home, exception("vanta"))
    record_baseline(home, monkeypatch)
    assert _messages(run_vanta(home, monkeypatch)) == [
        (Severity.WARNING, WARN),
        (Severity.INFO, f"{UNCONFIRMED}claude name=vanta (만료 2027-01-15)"),
    ]


def test_invalid_and_ignored_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    write_exceptions(home, exception("vanta", scope="nowhere"))
    work = tmp_path / "work"
    write_json(work / "anvyc.yaml", {"doctor": {"mcp_exceptions": [exception("vanta")]}})
    record_baseline(
        home,
        monkeypatch,
        confirmed=frozenset(e.fingerprint for e in load_exceptions(home=work, cwd=work).valid),
    )
    results = run_vanta(home, monkeypatch, cwd=work)
    assert _messages(results) == [
        (Severity.WARNING, WARN),
        (
            Severity.INFO,
            "예외 형식 오류(#1): scope: user·local·project·managed 중 하나여야 한다",
        ),
        (Severity.INFO, f"작업 폴더 설정의 예외는 무시함: {work / 'anvyc.yaml'}"),
    ]
    assert results[2].location == work / "anvyc.yaml" and results[2].suggestion is None


def test_exception_for_another_profile_keeps_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, ".claude-team", settings={}, state={"mcpServers": {"vanta": LOCAL}})
    confirmed = write_exceptions(home, exception("vanta", profile="claude-work"))
    record_baseline(home, monkeypatch, confirmed=confirmed)
    assert _messages(run_vanta(home, monkeypatch)) == [
        (Severity.WARNING, "로컬 Vanta MCP 켜짐(active): claude:claude-team:user:-:vanta")
    ]


def test_unreadable_home_config_drops_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    confirmed = write_exceptions(home, exception("vanta"))
    record_baseline(home, monkeypatch, confirmed=confirmed)
    broken = write_text(home / ".anvyc" / "anvyc.testhost.yaml", "[")
    results = run_vanta(home, monkeypatch)
    assert _messages(results) == [
        (Severity.WARNING, WARN),
        (Severity.INFO, f"홈 설정을 읽지 못해 예외를 적용하지 않음: {broken}"),
    ]
    assert results[1].location == broken


@pytest.mark.parametrize("text", ["d: 2026-02-30\n", "- a\n"], ids=["date", "list"])
@pytest.mark.parametrize("name", ["anvyc.yaml", "anvyc.testhost.yaml"])
def test_doctor_reports_unloadable_home_config_and_goes_on(
    name: str, text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D23
    home = fake_home(tmp_path, monkeypatch)
    # overlay 는 기본 파일이 있어야 읽힌다
    write_text(home / ".anvyc" / "anvyc.yaml", "other: 1\n")
    broken = write_text(home / ".anvyc" / name, text)
    use_test_paths(monkeypatch, home)
    monkeypatch.chdir(home)
    block_exec(monkeypatch)
    report = run_doctor(
        only=[
            "project-claude-account-mapping",
            "project-gh-account-mapping",
            "project-aws-profile-mapping",
            "project-pulumi-backend-mapping",
            "unused-aws-profiles",
            "cursor-projects-suggest",
            "mcp-registration-drift",
            "vanta-local-mcp",
        ]
    )
    assert len(report.runs) == 8
    assert (Severity.INFO, f"홈 설정을 읽지 못해 예외를 적용하지 않음: {broken}") in _messages(
        report.results
    )


def test_vantage_is_not_target_but_script_path_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = {"command": "/h/bin/vantage", "args": ["--advantage"], "env": {"VANTAGE": "1"}}
    home = _home(
        tmp_path, monkeypatch, {"vantage": other, "wrapped": {"command": "/h/bin/vanta-start"}}
    )
    assert _messages(run_vanta(home, monkeypatch)) == [
        (Severity.WARNING, f"로컬 Vanta MCP 켜짐(active): {ID}wrapped")
    ]


def test_unreadable_vanta_is_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL, "vanta-remote": REMOTE})
    write_text(home / ".claude" / "settings.json", "{")
    results = run_vanta(home, monkeypatch)
    assert _messages(results) == [
        (Severity.INFO, f"미확인: {ID}vanta"),
        (Severity.INFO, f"미확인: {ID}vanta-remote"),
    ]
    assert all(r.suggestion is None for r in results)


def test_source_failure_is_one_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    broken = write_text(home / ".cursor" / "mcp.json", "{")
    (r,) = run_vanta(home, monkeypatch)
    assert (r.severity, r.message, r.location) == (Severity.INFO, UNREAD, broken)
    assert r.suggestion is None


def test_state_failure_is_per_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL, "plain": {"command": "node"}})
    write_text(home / ".claude" / "settings.json", "{")
    assert _messages(run_vanta(home, monkeypatch)) == [(Severity.INFO, f"미확인: {ID}vanta")]


def test_broken_managed_settings_without_vanta_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    use_test_paths(monkeypatch, home)
    managed = InventoryPaths.default().managed_dir
    assert managed is not None and managed.is_relative_to(tmp_path)
    broken = write_text(managed / "managed-settings.json", "{")
    (r,) = run_vanta(home, monkeypatch)
    assert (r.message, r.location) == (UNREAD, broken)


def test_broken_settings_of_profile_without_vanta_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    claude_profile(home, ".claude-team", settings={}, state={})
    broken = write_text(home / ".claude-team" / "settings.json", "{")
    results = run_vanta(home, monkeypatch)
    assert _messages(results) == [(Severity.WARNING, WARN), (Severity.INFO, UNREAD)]
    assert results[1].location == broken


def test_failure_coverage_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """수집기가 만들기 어려운 조합은 스캔을 직접 넣어 본다."""
    home = fake_home(tmp_path, monkeypatch)
    hidden = entry(
        "vanta", scope="user", vanta_related=True, state=State.UNREADABLE, source="/s"
    )
    covering = ("claude:other:", "claude:claude:")
    failures = (
        # 덮는 접두사가 있어도 원본 실패는 알린다
        ReadFailure("/source", "source", covering),
        ReadFailure("/covered", "state", covering),
        ReadFailure("/both", "source", ()),
        ReadFailure("/both", "state", ()),
        # "미확인" 항목이 있어도 그 접두사 밖의 상태 파일 실패는 알린다
        ReadFailure("/elsewhere", "state", ("claude:none:",)),
    )
    scan = McpScan(
        load=BaselineLoad(BaselineStatus.ABSENT, None, home / "b"),
        salt="s",
        inventory=inventory(hidden, failures=failures),
        exceptions=ExceptionsLoad((), (), (), ()),
        today=date(2026, 12, 20),
    )
    results = run_vanta(home, monkeypatch, ctx=CheckContext(memo={"mcp_scan": scan}))
    assert [(r.message, r.location) for r in results] == [
        (f"미확인: {hidden.entry_id}", Path("/s")),
        (UNREAD, Path("/source")),
        (UNREAD, Path("/both")),
        (UNREAD, Path("/elsewhere")),
    ]


def test_one_layer_is_only_for_blocked_claude_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)

    def one_deny(name: str, client: str, state: State) -> McpEntry:
        return entry(
            name,
            client=client,
            state=state,
            blocked_by=("deny:name",),
            vanta_related=True,
        )

    scan = McpScan(
        load=BaselineLoad(BaselineStatus.ABSENT, None, home / "b"),
        salt="s",
        inventory=inventory(
            one_deny("vanta-a", "codex", State.BLOCKED),
            one_deny("vanta-b", "claude", State.DISABLED),
            one_deny("vanta-c", "claude", State.REJECTED),
            one_deny("vanta-d", "claude", State.BLOCKED),
        ),
        exceptions=ExceptionsLoad((), (), (), ()),
        today=date(2026, 12, 20),
    )
    (r,) = run_vanta(home, monkeypatch, ctx=CheckContext(memo={"mcp_scan": scan}))
    assert r.message.startswith("차단이 한 겹만 남음: ") and ":vanta-d " in r.message


def test_unprintable_text_is_escaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(
        tmp_path,
        monkeypatch,
        {"vanta\x1b[2K": LOCAL},
        {"enabledPlugins": {"vanta@\x1b[2K": True}},
    )
    results = run_vanta(home, monkeypatch)
    assert len(results) == 2
    for r in results:
        assert "\x1b" not in r.message and "\x1b" not in str(r.location)


def test_each_exception_notice_comes_from_one_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_exceptions(home, exception("vanta"), exception("op-srv"))
    notices = [
        r.message
        for r in run_drift(home, monkeypatch) + run_vanta(home, monkeypatch)
        if r.message.startswith("예외 ")
    ]
    assert notices == [
        f"{UNCONFIRMED}claude name=op-srv (만료 2027-01-15)",
        f"{UNCONFIRMED}claude name=vanta (만료 2027-01-15)",
    ]


def test_each_format_error_comes_from_one_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_exceptions(
        home, exception("vanta", scope="nowhere"), exception("op-srv", scope="nowhere")
    )
    problem = "scope: user·local·project·managed 중 하나여야 한다"
    assert [r.message for r in run_drift(home, monkeypatch)] == [f"예외 형식 오류(#2): {problem}"]
    assert [r.message for r in run_vanta(home, monkeypatch)] == [f"예외 형식 오류(#1): {problem}"]


def test_vanta_check_is_read_only_and_secret_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    deny(home)
    add_user_server(
        home,
        "vanta-planted",
        {"command": f"run {PLANTED}", "args": [PLANTED, OP_REF], "env": {"SAMPLE": OP_REF}},
    )
    before = tree_digest(home)
    block_exec(monkeypatch)
    results = run_vanta(home, monkeypatch)
    assert tree_digest(home) == before
    assert any(r.severity is Severity.WARNING for r in results)
    text = json.dumps([r.to_dict() for r in results])
    assert PLANTED not in text and OP_REF not in text


def _clones(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    main: Mapping[str, object],
    linked: Mapping[str, object],
    *,
    approved: tuple[bool, bool] = (True, True),
    settings: dict[str, Any] | None = None,
    name: str = "vanta",
) -> tuple[Path, Path]:
    """메인 클론과 worktree 가 `.mcp.json` 의 같은 이름을 각자 정의한 홈. 두 `.mcp.json` 을 돌려준다."""
    home = fake_home(tmp_path, monkeypatch)
    folders = make_worktree(tmp_path)
    files = []
    projects: dict[str, object] = {}
    for folder, raw, ok in zip(folders, (main, linked), approved, strict=True):
        files.append(write_json(folder / ".mcp.json", {"mcpServers": {name: raw}}))
        projects[str(folder)] = {"enabledMcpjsonServers": [name] if ok else []}
    claude_profile(home, settings=settings or {}, state={"projects": projects})
    return files[0], files[1]


def _head(message: str) -> str:
    """project key 는 임시 폴더 경로라 앞뒤만 비교한다."""
    head, _, rest = message.partition("claude:claude:project:")
    assert rest.endswith(":vanta")
    return head


@pytest.mark.parametrize("remote_is_main", [True, False])
def test_local_behind_remote_clone_is_judged_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote_is_main: bool
) -> None:
    pair = (REMOTE, LOCAL) if remote_is_main else (LOCAL, REMOTE)
    main_file, linked_file = _clones(tmp_path, monkeypatch, *pair)
    results = run_vanta(tmp_path / "home", monkeypatch)
    assert [(r.severity, _head(r.message)) for r in results] == [
        (Severity.WARNING, "로컬 Vanta MCP 켜짐(active): "),
        (Severity.INFO, POLICY),
    ]
    local_file, remote_file = (
        (linked_file, main_file) if remote_is_main else (main_file, linked_file)
    )
    assert [r.location for r in results] == [local_file, remote_file]


def test_pending_local_is_not_hidden_by_active_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clones(tmp_path, monkeypatch, REMOTE, LOCAL, approved=(True, False))
    results = run_vanta(tmp_path / "home", monkeypatch)
    assert [(r.severity, _head(r.message)) for r in results] == [
        (Severity.WARNING, "로컬 Vanta MCP 켜짐(pending): "),
        (Severity.INFO, POLICY),
    ]


def test_non_vanta_clone_does_not_open_a_blocked_local_vanta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clones(
        tmp_path,
        monkeypatch,
        {"command": "node"},
        LOCAL,
        name="tool",
        settings={"deniedMcpServers": [{"serverCommand": [SCRIPT]}]},
    )
    (r,) = run_vanta(tmp_path / "home", monkeypatch)
    assert r.severity is Severity.INFO and r.message.startswith("차단이 한 겹만 남음: ")


@pytest.mark.parametrize(
    ("raw", "severity"), [(LOCAL, Severity.WARNING), (REMOTE, Severity.INFO)]
)
def test_same_vanta_in_both_clones_is_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: Mapping[str, object],
    severity: Severity,
) -> None:
    _clones(tmp_path, monkeypatch, raw, raw)
    (r,) = run_vanta(tmp_path / "home", monkeypatch)
    assert r.severity is severity


def test_result_groups_keep_their_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_exceptions(home, exception("vanta"))
    loaded = load_exceptions(home=home, cwd=home)
    server = entry("vanta", scope="user", vanta_related=True)
    plugin = PluginFact(
        client="claude",
        profile="claude",
        plugin_id=PLUGIN,
        enabled=True,
        scope="user",
        project=None,
        source="/p",
    )
    scan = McpScan(
        load=BaselineLoad(BaselineStatus.ABSENT, None, home / "b"),
        salt="s",
        inventory=inventory(
            server, plugins=(plugin,), failures=(ReadFailure("/f", "source", ()),)
        ),
        exceptions=replace(loaded, ignored_files=("/i",), unreadable_files=("/u",)),
        today=date(2026, 12, 20),
    )
    results = run_vanta(home, monkeypatch, ctx=CheckContext(memo={"mcp_scan": scan}))
    assert [r.message for r in results] == [
        f"로컬 Vanta MCP 켜짐(active): {server.entry_id}",
        f"{POLICY}플러그인 {PLUGIN} (claude)",
        UNREAD,
        f"{UNCONFIRMED}claude name=vanta (만료 2027-01-15)",
        "작업 폴더 설정의 예외는 무시함: /i",
        "홈 설정을 읽지 못해 예외를 적용하지 않음: /u",
    ]


def test_suggestion_avoids_forbidden_advice() -> None:
    for word in ("/mcp", "재연결", "재시작", "restart", "op read", "op run", "op signin"):
        assert word not in SUGGEST_BLOCK


def test_non_vanta_op_server_is_untouched(  # 설계 시험 7
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    add_user_server(home, "secrets", {"command": "op", "args": ["run", "--", "srv"]})
    record_baseline(home, monkeypatch)
    assert run_vanta(home, monkeypatch) == [] and run_drift(home, monkeypatch) == []
    assert "op-references-valid" in _REGISTRY


def test_both_checks_share_one_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, {"vanta": LOCAL})
    use_test_paths(monkeypatch, home)
    monkeypatch.chdir(home)
    calls = count_calls(monkeypatch, mcp_scan, "collect")
    report = run_doctor(
        ctx=CheckContext(), only=["mcp-registration-drift", "vanta-local-mcp"]
    )
    assert calls == [1]
    assert [r.check_name for r in report.results if r.severity is Severity.WARNING] == [
        "mcp-registration-drift",
        "vanta-local-mcp",
    ]
