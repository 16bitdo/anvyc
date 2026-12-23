# tests/unit/_mcp_env.py
"""MCP 시험이 함께 쓰는 가짜 홈·파일 작성·실행 차단·접근 기록·항목 생성 도우미."""
from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import subprocess
from collections.abc import Callable
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn

import pytest

from anvyc.checks.base import CheckContext, CheckResult
from anvyc.checks.mcp_registration_drift import McpRegistrationDriftCheck
from anvyc.checks.vanta_local_mcp import VantaLocalMcpCheck
from anvyc.core import mcp_scan
from anvyc.core.mcp_baseline import Baseline, save_baseline
from anvyc.core.mcp_exceptions import load_exceptions
from anvyc.core.mcp_inventory import InventoryPaths
from anvyc.core.mcp_model import Inventory, McpEntry, State, make_entry_id

PLANTED = "PLANTED-MARKER-9c1e"
OP_REF = "op://vault-x/item-y/field-z"

# 사람이 아니라 에이전트가 실행 중임을 알리는 env (D19)
_AGENT_ENV = (
    "CLAUDE_CODE_CHILD_SESSION",
    "CODEX_THREAD_ID",
    "CODEX_TOOL_CALL_ID",
    "CODEX_SANDBOX",
)


def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("ANVYC_STATE_DIR", str(home / ".config" / "anvyc" / "state"))
    monkeypatch.setenv("ANVYC_HOSTNAME", "testhost")
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", *_AGENT_ENV):
        monkeypatch.delenv(name, raising=False)
    return home


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_json(path: Path, data: object) -> Path:
    return write_text(path, json.dumps(data))


def claude_profile(
    home: Path,
    dirname: str = ".claude",
    *,
    settings: object = None,
    state: object = None,
) -> Path:
    profile = home / dirname
    profile.mkdir(parents=True, exist_ok=True)
    if settings is not None:
        write_json(profile / "settings.json", settings)
    if state is not None:
        # 기본 프로필만 상태 파일이 프로필 폴더 밖(홈)에 있다
        base = home if dirname == ".claude" else profile
        write_json(base / ".claude.json", state)
    return profile


CODEX = """
[mcp_servers.vanta]
command = "/h/.local/bin/start-vanta-mcp.sh"
enabled = false
[mcp_servers.anvyc]
command = "anvyc"
args = ["mcp", "serve"]
env_vars = ["A", { name = "B" }]
[mcp_servers.remote]
url = "https://r.example/mcp"
bearer_token_env_var = "TOK"
"""


def full_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """주의 대상(켜진 Vanta·켜진 op 의존)과 읽기 실패가 없는 보통 머신. 네 클라이언트가 다 있다."""
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(
        home / ".local" / "bin" / "start-vanta-mcp.sh",
        f"#!/bin/sh\nop read '{OP_REF}'\nop item get item-y\n",
    )
    vanta = {"command": str(script)}
    blocked: list[dict[str, object]] = [{"serverName": "vanta"}, {"serverCommand": [str(script)]}]
    planted = {
        "planted-stdio": {
            # 공백이 든 command 는 원문 대신 해시로 남는다
            "command": f"run {PLANTED}",
            "args": [PLANTED, OP_REF],
            "env": {"SAMPLE_PLAIN": PLANTED, "SAMPLE_REF": OP_REF},
        },
        "planted-http": {
            "type": "http",
            "url": f"https://h.example/{PLANTED}?q={OP_REF}",
            "headers": {"X-Sample": PLANTED, "X-Ref": OP_REF},
        },
    }
    plain: dict[str, object] = {"command": "node", "env": {"SAMPLE_PLAIN": PLANTED}}

    repo = home / "dev" / "repo"
    (repo / ".git").mkdir(parents=True)
    write_json(repo / ".mcp.json", {"mcpServers": {"build": plain}})
    write_json(repo / ".cursor" / "mcp.json", {"mcpServers": {"lint": plain}})
    write_text(repo / ".codex" / "config.toml", '[mcp_servers.check]\ncommand = "node"\n')

    claude_profile(
        home,
        settings={"deniedMcpServers": [*blocked, *({"serverName": n} for n in planted)]},
        state={
            "mcpServers": {"vanta": vanta, **planted},
            "projects": {str(repo): {"enabledMcpjsonServers": ["build"]}},
        },
    )
    claude_profile(
        home,
        ".claude-team",
        settings={"deniedMcpServers": blocked},
        state={"mcpServers": {"vanta": vanta}},
    )
    write_text(
        home / ".codex" / "config.toml",
        f'{CODEX}[projects."{repo}"]\ntrust_level = "trusted"\n',
    )
    write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"docs": plain}})
    write_json(home / "_desktop.json", {"mcpServers": {"files": plain}})
    return home


def block_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("외부 명령을 실행하면 안 된다")

    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, refuse)
    for name in dir(os):
        if name == "system" or name.startswith(("exec", "spawn", "posix_spawn")):
            monkeypatch.setattr(os, name, refuse)


def spy_paths(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """파일 시스템에 접근한 경로를 기록한다. 원래 함수는 그대로 부른다."""
    seen: list[str] = []

    def wrap(original: Callable[..., Any]) -> Callable[..., Any]:
        def spy(*args: Any, **kwargs: Any) -> Any:
            target = args[0] if args else kwargs.get("path", kwargs.get("file"))
            if target is not None and not isinstance(target, int):
                seen.append(str(target))
            return original(*args, **kwargs)

        return spy

    for name in ("stat", "lstat", "access", "open", "scandir", "listdir", "readlink"):
        monkeypatch.setattr(os, name, wrap(getattr(os, name)))
    # pathlib 의 open·read_text·read_bytes 는 builtins.open 이 아니라 io.open 을 부른다
    monkeypatch.setattr(builtins, "open", wrap(builtins.open))
    monkeypatch.setattr(io, "open", wrap(io.open))
    return seen


def tree_digest(root: Path, *, exclude: Path | None = None) -> dict[str, tuple[str, int]]:
    """root 아래 상태의 요약 — 점검 전후가 같으면 아무것도 만들거나 고치지 않은 것이다."""
    digest: dict[str, tuple[str, int]] = {}

    def walk(folder: Path) -> None:
        with os.scandir(folder) as entries:
            children = sorted(entries, key=lambda e: e.name)
        for child in children:
            path = Path(child.path)
            if exclude is not None and path == exclude:
                continue
            # exclude 를 만들 때 함께 생기는 상위 폴더는 기록하지 않는다
            above_excluded = exclude is not None and path in exclude.parents
            key = path.relative_to(root).as_posix()
            if child.is_symlink():
                digest[key] = (os.readlink(path), child.stat(follow_symlinks=False).st_mtime_ns)
            elif child.is_dir():
                if not above_excluded:
                    digest[key] = ("dir", 0)
                walk(path)
            elif child.is_file():
                content = hashlib.sha256(path.read_bytes()).hexdigest()
                digest[key] = (content, child.stat().st_mtime_ns)
            else:
                digest[key] = ("other", child.stat().st_mtime_ns)

    walk(root)
    return digest


def use_test_paths(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """수집 위치를 가짜 홈으로, 오늘을 고정 날짜로 바꾼다. 실제 날짜에 예외가 만료되지 않게 한다."""
    monkeypatch.setattr(
        InventoryPaths, "default", classmethod(lambda cls: InventoryPaths.for_home(home))
    )
    monkeypatch.setattr(mcp_scan, "_today", lambda: date(2026, 12, 20))


def run_drift(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    cwd: Path | None = None,
    ctx: CheckContext | None = None,
) -> list[CheckResult]:
    use_test_paths(monkeypatch, home)
    monkeypatch.chdir(cwd or home)
    return McpRegistrationDriftCheck().run(ctx or CheckContext())


def run_vanta(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    cwd: Path | None = None,
    ctx: CheckContext | None = None,
) -> list[CheckResult]:
    use_test_paths(monkeypatch, home)
    monkeypatch.chdir(cwd or home)
    return VantaLocalMcpCheck().run(ctx or CheckContext())


def deny(home: Path, *names: str) -> None:
    """기본 프로필의 차단 목록을 이름 항목으로 바꿔 쓴다."""
    claude_profile(home, settings={"deniedMcpServers": [{"serverName": n} for n in names]})


def exception(name: str = "op-srv", expires_on: str = "2027-01-15", **kw: str) -> dict[str, str]:
    item = {
        "client": "claude",
        "name": name,
        "reason": "r",
        "approved_on": "2026-12-01",
        "expires_on": expires_on,
    }
    item.update(kw)
    return item


def write_exceptions(home: Path, *items: object) -> frozenset[str]:
    """홈 설정에 예외를 적고, 형식이 맞는 것들의 지문을 돌려준다."""
    write_json(home / ".anvyc" / "anvyc.yaml", {"doctor": {"mcp_exceptions": list(items)}})
    return frozenset(e.fingerprint for e in load_exceptions(home=home, cwd=home).valid)


def add_user_server(home: Path, name: str, raw: object, dirname: str = ".claude") -> None:
    """프로필의 상태 파일에 user 서버 하나를 더한다. 다른 내용은 그대로 둔다."""
    base = home if dirname == ".claude" else home / dirname
    path = Path(os.path.abspath(base / ".claude.json"))
    assert path.is_relative_to(home), "가짜 홈 밖에는 쓰지 않는다"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("mcpServers", {})[name] = raw
    write_json(path, data)


def record_baseline(
    home: Path, monkeypatch: pytest.MonkeyPatch, confirmed: frozenset[str] = frozenset()
) -> Baseline:
    """시험 전용 — 사람 확인 없이 지금 목록을 기준값으로 저장한다."""
    use_test_paths(monkeypatch, home)
    scan = mcp_scan.build_scan(cwd=home)
    baseline = sample_baseline(
        salt=scan.salt,
        entries={
            e.entry_id: e for e in scan.inventory.entries if e.state is not State.UNREADABLE
        },
        confirmed_exceptions=confirmed,
    )
    save_baseline(baseline)
    return baseline


def count_calls(monkeypatch: pytest.MonkeyPatch, module: ModuleType, name: str) -> list[int]:
    """원래 함수를 그대로 부르면서 호출 횟수만 센다."""
    calls = [0]
    original = getattr(module, name)

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


def make_worktree(tmp_path: Path, name: str = "wt", repo: str = "repo") -> tuple[Path, Path]:
    """git 을 실행하지 않고 저장소와 그 linked worktree 의 파일 모양만 만든다."""
    home = tmp_path / "home"
    main = home / "dev" / repo
    gitdir = main / ".git" / "worktrees" / name
    write_text(gitdir / "commondir", "../..\n")
    linked = home / "worktrees" / name
    write_text(linked / ".git", f"gitdir: {gitdir}\n")
    return main, linked


def entry(name: str, **kw: Any) -> McpEntry:
    """수집기를 거치지 않고 만드는 등록. path 와 fp 는 한 개짜리 목록이 된다."""
    fields: dict[str, Any] = {
        "client": "claude",
        "profile": "claude",
        "scope": "project",
        "project_key": None,
        "project_paths": (),
        "name": name,
        "transport": "stdio",
        "command": "cmd",
        "command_hash": None,
        "args_hash": "args-0",
        "n_args": 0,
        "args_op_refs": 0,
        "args_op_call": False,
        "env_keys": (),
        "env_op_refs": 0,
        "env_passthrough": (),
        "header_keys": (),
        "url_host": None,
        "script": None,
        "op_dependent": False,
        "vanta_related": False,
        "state": State.ACTIVE,
        "blocked_by": (),
        "disabled_in": (),
        "launch_fps": ("fp-0",),
        "source": "test",
    }
    if "path" in kw:
        kw["project_paths"] = (kw.pop("path"),)
    if "fp" in kw:
        kw["launch_fps"] = (kw.pop("fp"),)
    fields.update(kw)
    fields["entry_id"] = make_entry_id(
        fields["client"], fields["profile"], fields["scope"], fields["project_key"], name
    )
    return McpEntry(**fields)


def inventory(*entries: McpEntry, **kw: Any) -> Inventory:
    """수집 결과. 읽기 실패와 프로젝트 경로는 kw 로 넣는다."""
    fields: dict[str, Any] = {
        "entries": entries,
        "registrations": entries,
        "plugins": (),
        "failures": (),
        "skipped_paths": (),
        "claude_project_paths": {},
    }
    fields.update(kw)
    return Inventory(**fields)


def baseline_of(*entries: McpEntry, confirmed: frozenset[str] = frozenset()) -> Baseline:
    """주어진 등록이 기록된 기준값."""
    return sample_baseline(
        entries={e.entry_id: e for e in entries}, confirmed_exceptions=confirmed
    )


def sample_baseline(**kw: Any) -> Baseline:
    """등록 하나가 든 기준값. 필드는 kw 로 바꾼다."""
    one = entry("sample")
    fields: dict[str, Any] = {
        "salt": "salt-0",
        "created_at": "2026-12-16T00:00:00Z",
        "updated_at": "2026-12-16T00:00:00Z",
        "anvyc_version": "0.0.0",
        "hostname": "testhost",
        "entries": {one.entry_id: one},
        "confirmed_exceptions": frozenset(),
    }
    fields.update(kw)
    return Baseline(**fields)
