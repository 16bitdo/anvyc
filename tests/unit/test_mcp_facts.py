"""MCP 등록 사실 추출과 공통 모델."""
from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from anvyc.core.mcp_facts import inspect_script, is_vanta, salted_hash, server_facts
from anvyc.core.mcp_model import (
    OFF_STATES,
    LaunchFacts,
    McpEntry,
    ScriptInfo,
    State,
    make_entry_id,
    printable,
    state_rank,
)
from tests.unit._mcp_env import (
    OP_REF,
    PLANTED,
    block_exec,
    fake_home,
    spy_paths,
    tree_digest,
    write_text,
)


def _facts(raw: dict[str, object], home: Path, *, salt: str = "s") -> LaunchFacts:
    facts = server_facts("x", raw, salt=salt, home=home)
    assert facts is not None
    return facts


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("vanta", True),
        ("VANTA_REGION", True),
        ("start-vanta-mcp.sh", True),
        ("api.vanta.com", True),
        ("my_vanta", True),
        ("vantage", False),
        ("advantage", False),
    ],
)
def test_vanta_word_match(text: str, hit: bool) -> None:
    assert is_vanta(text) is hit


def test_vanta_related_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = "/h/.local/bin/start-vanta-mcp.sh"
    assert _facts({"command": "bash", "args": [script]}, home).vanta_related
    assert _facts({"command": "node", "env": {"VANTA_REGION": "v"}}, home).vanta_related
    assert _facts({"url": "https://api.vanta.com/mcp"}, home).vanta_related
    # env 값은 보지 않는다
    assert not _facts({"command": "node", "env": {"K": "vanta"}}, home).vanta_related
    # Codex env_vars 의 변수 이름도 env 이름이다
    for names in (["VANTA_REGION"], [{"name": "VANTA_REGION"}], ["\x1bVANTA"]):
        assert _facts({"command": "node", "env_vars": names}, home).vanta_related
    assert not _facts({"command": "node", "env_vars": ["REGION"]}, home).vanta_related


def test_op_dependency_signals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert _facts({"command": "op", "args": ["run", "--", "x"]}, home).op_dependent
    assert _facts({"command": "/h/.local/bin/op"}, home).op_dependent
    env_ref = _facts({"command": "node", "env": {"T": OP_REF}}, home)
    assert env_ref.env_op_refs == 1
    assert env_ref.op_dependent
    arg_ref = _facts({"command": "node", "args": [OP_REF]}, home)
    assert (arg_ref.args_op_refs, arg_ref.args_op_call) == (1, False)
    assert arg_ref.op_dependent
    arg_call = _facts({"command": "sh", "args": ["-c", "op run -- srv"]}, home)
    assert arg_call.args_op_call
    assert arg_call.op_dependent
    script = write_text(home / "bin" / "l.sh", "op read a\nop item get b\n")
    facts = _facts({"command": str(script)}, home)
    assert facts.script == ScriptInfo("ok", hashlib.sha256(script.read_bytes()).hexdigest(), 2)
    assert facts.op_dependent
    assert not _facts({"command": "node", "args": ["srv.js"]}, home).op_dependent


def test_op_call_needs_word_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert not _facts({"command": "x", "args": ["stop run"]}, home).args_op_call
    assert _facts({"command": "env", "args": ["op", "run", "--", "srv"]}, home).args_op_call
    script = write_text(home / "bin" / "l.sh", "/opt/homebrew/bin/op read x\nstop run\n")
    assert inspect_script(str(script), [], home) == ScriptInfo(
        "ok", hashlib.sha256(script.read_bytes()).hexdigest(), 1
    )


def test_op_ref_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    facts = _facts(
        {
            "command": "srv",
            "args": [f"--t={OP_REF}", OP_REF, "plain"],
            "env": {"A": OP_REF, "B": f"x {OP_REF}"},
        },
        home,
    )
    assert (facts.args_op_refs, facts.env_op_refs, facts.n_args) == (2, 1, 3)


def test_key_names_are_collected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    facts = _facts(
        {
            "url": "https://H.Example/mcp",
            "headers": {"B": "1"},
            "http_headers": {"A": "2"},
            "env_http_headers": {"C": "VAR_C"},
            "bearer_token_env_var": "VAR_D",
            "env_vars": ["E2", {"name": "E1"}, 3, {"other": "n"}],
            "env": {"Z": "1", "Y": "2"},
        },
        home,
    )
    assert facts.header_keys == ("A", "B", "C", "VAR_D")
    assert facts.env_passthrough == ("E1", "E2")
    assert facts.env_keys == ("Y", "Z")
    assert facts.url_host == "h.example"


def test_command_kept_only_when_simple(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    plain = _facts({"command": "/usr/local/bin/srv"}, home)
    odd = _facts({"command": "/opt/My App/srv"}, home)
    assert (plain.command, plain.command_hash) == ("/usr/local/bin/srv", None)
    assert odd.command is None
    assert odd.command_hash is not None and len(odd.command_hash) == 64
    assert "/opt/My App/srv" not in json.dumps(dataclasses.asdict(odd))
    assert _facts({"command": "/opt/My App/srv"}, home).launch_fp == odd.launch_fp
    assert _facts({"command": "/opt/My App/other"}, home).launch_fp != odd.launch_fp


def test_facts_hold_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    facts = _facts(
        {
            "command": "srv",
            "args": [PLANTED, OP_REF],
            "env": {"TOKEN": PLANTED, "REF": OP_REF},
            "url": f"https://h.example/p/{PLANTED}?q={PLANTED}",
            "headers": {"Authorization": PLANTED},
        },
        home,
    )
    dumped = json.dumps(dataclasses.asdict(facts))
    assert PLANTED not in dumped and OP_REF not in dumped and "/p/" not in dumped
    assert "TOKEN" in dumped and "Authorization" in dumped and "h.example" in dumped


def test_args_hash_depends_on_salt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    raw: dict[str, object] = {"command": "srv", "args": ["a"]}
    first = _facts(raw, home, salt="s1")
    assert first.args_hash == _facts(raw, home, salt="s1").args_hash
    assert first.args_hash != _facts(raw, home, salt="s2").args_hash
    assert first.launch_fp != _facts(raw, home, salt="s2").launch_fp


def test_launch_fp_follows_script_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(home / "bin" / "l.sh", "echo a\n")
    before = _facts({"command": str(script)}, home).launch_fp
    write_text(script, "echo b\n")
    assert _facts({"command": str(script)}, home).launch_fp != before


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "dangling",
        "unreadable",
        "large",
        "binary",
        "symlink",
        "directory",
        "fifo",
        "nul",
    ],
)
def test_inspect_script_cases(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    target = home / "bin" / "s.sh"
    target.parent.mkdir(parents=True)
    path = str(target)
    if case == "missing":
        assert inspect_script(path, [], home) == ScriptInfo("missing")
    elif case == "dangling":
        target.symlink_to(home / "bin" / "gone")
        assert inspect_script(path, [], home) == ScriptInfo("missing")
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root 는 권한과 무관하게 읽는다")
        write_text(target, "op read x\n")
        target.chmod(0)
        assert inspect_script(path, [], home) == ScriptInfo("unreadable")
    elif case in ("large", "binary"):
        # large 는 첫 읽기(1 MiB+1) 뒤에도 남아야 이어 읽기 해시를 거친다
        data = b"a" * (2 * 1024 * 1024) + b"tail" if case == "large" else b"\0op read x\n"
        target.write_bytes(data)
        assert inspect_script(path, [], home) == ScriptInfo(
            "ok", hashlib.sha256(data).hexdigest(), None
        )
    elif case == "symlink":
        real = write_text(home / "bin" / "real.sh", "op read x\n")
        target.symlink_to(real)
        assert inspect_script(path, [], home) == ScriptInfo(
            "ok", hashlib.sha256(real.read_bytes()).hexdigest(), 1
        )
    elif case == "directory":
        target.mkdir()
        assert inspect_script(path, [], home) == ScriptInfo("unreadable")
    elif case == "fifo":
        os.mkfifo(target)
        assert inspect_script(path, [], home) == ScriptInfo("unreadable")
    else:
        assert inspect_script(path + "\0x", [], home) == ScriptInfo("unreadable")


@pytest.mark.parametrize(("extra", "op_calls"), [(0, 1), (1, None)])
def test_script_text_limit_boundary(
    extra: int, op_calls: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    head = b"op read x\n"
    data = head + b"a" * (1024 * 1024 - len(head) + extra)
    script = home / "s.sh"
    script.write_bytes(data)
    assert inspect_script(str(script), [], home) == ScriptInfo(
        "ok", hashlib.sha256(data).hexdigest(), op_calls
    )


def test_vanta_related_by_name_and_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    by_name = server_facts("vanta", {"command": "node"}, salt="s", home=home)
    assert by_name is not None and by_name.vanta_related
    assert _facts({"command": "/opt/vanta/bin/srv"}, home).vanta_related
    # 원문을 저장하지 않는 command 도 판정은 원문으로 한다
    assert _facts({"command": "/opt/My Vanta/srv"}, home).vanta_related


def test_launch_fp_components(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(home / "bin" / "l.sh", "echo a\n")
    # 스크립트 인자로 실행해 command 를 바꿔도 스크립트 성분은 그대로 둔다
    base: dict[str, object] = {
        "type": "stdio",
        "command": "bash",
        "args": [str(script)],
        "url": "https://a.example",
        "env": {"A": "1"},
    }
    fp = _facts(base, home).launch_fp
    changed: list[dict[str, object]] = [
        {"command": "zsh"},
        {"args": [str(script), "x"]},
        {"type": "sse"},
        {"url": "https://b.example"},
    ]
    for change in changed:
        assert _facts({**base, **change}, home).launch_fp != fp, change
    assert _facts({**base, "env": {"B": "2"}}, home).launch_fp == fp
    write_text(script, "echo b\n")
    assert _facts(base, home).launch_fp != fp


def test_script_paths_resolve_home_and_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / "bin" / "v.sh", "op read x\n")
    for command, args in (("~/bin/v.sh", []), ("bash", ["~/bin/v.sh"])):
        info = inspect_script(command, args, home)
        assert info is not None and info.op_calls == 1
    assert inspect_script("node", ["srv.js"], home) is None
    assert inspect_script("~other/bin/v.sh", [], home) is None


def test_interpreter_by_absolute_path_uses_first_arg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(home / "bin" / "v.sh", "op read x\n")
    interpreter = write_text(home / "venv" / "bin" / "python", "plain\n")
    info = inspect_script(str(interpreter), [str(script)], home)
    assert info == ScriptInfo("ok", hashlib.sha256(script.read_bytes()).hexdigest(), 1)
    # 첫 인자가 경로가 아니면 command 자체를 본다
    info = inspect_script(str(interpreter), ["-m", "srv"], home)
    assert info == ScriptInfo("ok", hashlib.sha256(interpreter.read_bytes()).hexdigest(), 0)


def test_unprotected_script_access_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(home / "bin" / "l.sh", "echo\n")
    opened = spy_paths(monkeypatch)
    inspect_script(str(script), [], home)
    assert str(script) in opened


def test_spy_paths_records_pathlib_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened_file = write_text(tmp_path / "opened", "x")
    read_file = write_text(tmp_path / "read", "x")
    seen = spy_paths(monkeypatch)
    # 둘 다 stat 없이 io.open 만 거친다
    with opened_file.open("rb"):
        pass
    read_file.read_text(encoding="utf-8")
    assert str(opened_file) in seen and str(read_file) in seen


@pytest.mark.parametrize("rel", ["Documents/l.sh", "dev/../Documents/l.sh"])
def test_protected_script_is_not_opened(
    rel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    # 대상이 있어야 보호가 깨졌을 때 open 까지 간다
    write_text(home / "Documents" / "l.sh", "op read x\n")
    (home / "dev").mkdir()
    opened = spy_paths(monkeypatch)
    assert inspect_script(f"{home}/{rel}", [], home) == ScriptInfo("skipped")
    assert not [p for p in opened if "Documents" in p]


def test_double_slash_volumes_script_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    opened = spy_paths(monkeypatch)
    assert inspect_script("/bin/bash", ["//Volumes/x/run.sh"], home) == ScriptInfo("skipped")
    assert not [p for p in opened if "Volumes" in p]


@pytest.mark.parametrize(
    ("raw", "transport"),
    [
        ({"type": "sse", "url": "https://a"}, "sse"),
        ({"url": "https://a"}, "http"),
        ({"command": "x"}, "stdio"),
        ({"type": "ws", "url": "https://a"}, "unknown"),
        ({"type": "streamable-http", "url": "https://a"}, "http"),
    ],
)
def test_transport(
    raw: dict[str, object],
    transport: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert _facts(raw, home).transport == transport


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"command": "x", "args": "x"},
        {"command": "x", "env": ["A"]},
        {"command": ""},
        {"command": 3, "url": None},
    ],
)
def test_malformed_raw_returns_none(
    raw: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert server_facts("x", raw, salt="s", home=home) is None


def test_odd_values_do_not_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    day = datetime.date(2026, 1, 2)
    facts = _facts({"command": "x", "args": [1, None, day], "env": {"A": 1, "B": day}}, home)
    assert facts.n_args == 3
    assert facts.args_hash == salted_hash("s", ["1", "None", "2026-01-02"])
    assert _facts({"url": "https://[::1"}, home).url_host is None
    lone = _facts({"command": "\ud800", "args": ["\ud800"]}, home)
    assert lone.command is None and lone.command_hash is not None
    shapes = _facts(
        {
            "command": "x",
            "headers": ["a"],
            "http_headers": "a",
            "env_http_headers": 1,
            "env_vars": "A",
            "bearer_token_env_var": ["A"],
        },
        home,
    )
    assert shapes.header_keys == () and shapes.env_passthrough == ()


def test_keys_and_host_are_printable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    facts = _facts(
        {
            "url": "https://h\x1b\ud800.example/mcp",
            "env": {"\x1bVANTA_REGION": "v", "K\ud800": "v"},
            "headers": {"H\x1b": "v", "H\ud800": "v"},
            "bearer_token_env_var": "B\x1b",
            "env_vars": ["E\x1b", {"name": "E\ud800"}],
        },
        home,
    )
    assert facts.env_keys == ("K\\ud800", "\\x1bVANTA_REGION")
    assert facts.header_keys == ("B\\x1b", "H\\ud800", "H\\x1b")
    assert facts.env_passthrough == ("E\\ud800", "E\\x1b")
    assert facts.url_host == "h\\x1b\\ud800.example"
    json.dumps(dataclasses.asdict(facts), ensure_ascii=False).encode("utf-8")
    # 판정은 바꾸기 전 글자로 한다. 바꾼 글자에서는 vanta 앞이 `b` 라 놓친다
    assert facts.vanta_related


def test_launch_fp_uses_original_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    raw_host = _facts({"url": "https://h\x1b.example"}, home)
    literal_host = _facts({"url": "https://h\\x1b.example"}, home)
    assert raw_host.url_host == literal_host.url_host
    assert raw_host.launch_fp != literal_host.launch_fp


def test_state_rank() -> None:
    assert frozenset({State.BLOCKED, State.DISABLED, State.REJECTED}) == OFF_STATES
    assert [state_rank(s) for s in State] == [2, 1, 1, 0, 0, 0, None]


def _entry(raw: dict[str, object], home: Path, name: str = "srv") -> McpEntry:
    return McpEntry.from_facts(
        client="claude",
        profile="claude-work",
        scope="local",
        project_key="repo",
        project_path="/Users/u/dev/repo",
        name=name,
        facts=_facts(raw, home),
        state=State.ACTIVE,
        blocked_by=("deny",),
        source="/Users/u/.claude.json",
    )


def test_from_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    entry = _entry({"command": "x"}, home)
    assert entry.entry_id == "claude:claude-work:local:repo:srv"
    assert entry.entry_id == make_entry_id("claude", "claude-work", "local", "repo", "srv")
    assert make_entry_id("codex", "p", "user", None, "n") == "codex:p:user:-:n"
    assert entry.project_paths == ("/Users/u/dev/repo",)
    assert entry.launch_fps == (_facts({"command": "x"}, home).launch_fp,)
    assert entry.disabled_in == ()


def test_entry_name_is_printable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert printable("a b 한글 [red]") == "a b 한글 [red]"
    entry = _entry({"command": "x"}, home, name="a\x1b[2K\u202eb\ud800\n")
    assert entry.name == "a\\x1b[2K\\u202eb\\ud800\\n"
    assert entry.entry_id.endswith(f":{entry.name}")


@pytest.mark.parametrize("with_project", [True, False])
def test_entry_dict_roundtrip(
    with_project: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    script = write_text(home / "bin" / "l.sh", "op read a\n")
    entry = _entry({"command": str(script), "env": {"A": "1"}}, home)
    if not with_project:
        entry = dataclasses.replace(entry, project_key=None, project_paths=(), script=None)
    data = entry.to_dict()
    assert "entry_id" not in data
    assert (data["project"] is None) is not with_project
    assert McpEntry.from_dict(entry.entry_id, data) == entry
    assert McpEntry.from_dict(entry.entry_id, json.loads(json.dumps(data))) == entry
    assert McpEntry.from_dict(entry.entry_id, {**data, "extra": 1}) == entry
    for key in data:
        with pytest.raises(ValueError):
            McpEntry.from_dict(entry.entry_id, {k: v for k, v in data.items() if k != key})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("n_args", True),
        ("n_args", "1"),
        ("args_op_call", 0),
        ("name", None),
        ("command", 1),
        ("env_keys", "A"),
        ("env_keys", [1]),
        ("state", "nope"),
        ("script", "x"),
        ("script", {"status": "nope", "sha256": None, "op_calls": None}),
        ("script", {"status": "ok", "sha256": None, "op_calls": True}),
        ("project", []),
        ("project", {"key": 1, "paths": []}),
    ],
)
def test_from_dict_rejects_wrong_types(
    key: str, value: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    entry = _entry({"command": "x"}, home)
    with pytest.raises(ValueError):
        McpEntry.from_dict(entry.entry_id, {**entry.to_dict(), key: value})


@pytest.mark.parametrize("data", [None, [], "x", 1])
def test_from_dict_rejects_non_mapping(data: object) -> None:
    with pytest.raises(ValueError):
        McpEntry.from_dict("id", cast("Mapping[str, object]", data))


def test_block_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    block_exec(monkeypatch)
    with pytest.raises(AssertionError):
        subprocess.run(["true"])
    with pytest.raises(AssertionError):
        os.system("true")
    with pytest.raises(AssertionError):
        os.posix_spawn("/bin/true", ["true"], {})


def test_tree_digest_sees_changes_outside_excluded(tmp_path: Path) -> None:
    write_text(tmp_path / "a" / "f", "1")
    (tmp_path / "link").symlink_to("a")
    excluded = tmp_path / "state" / "deep" / "base.json"
    before = tree_digest(tmp_path, exclude=excluded.parent)
    write_text(excluded, "{}")
    assert tree_digest(tmp_path, exclude=excluded.parent) == before
    assert set(before) == {"a", "a/f", "link"}
    assert before["a"] == ("dir", 0) and before["link"][0] == "a"
    write_text(tmp_path / "a" / "f", "2")
    assert tree_digest(tmp_path, exclude=excluded.parent) != before
