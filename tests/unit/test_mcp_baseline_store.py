"""MCP 기준값 파일의 읽기 판정과 원자적 기록."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import pytest

from anvyc.core.mcp_baseline import (
    SCHEMA,
    Baseline,
    BaselineLoad,
    BaselineStatus,
    baseline_path,
    load_baseline,
    prev_path,
    save_baseline,
    state_dir,
)
from anvyc.core.mcp_inventory import InventoryPaths, collect

from ._mcp_env import (
    OP_REF,
    PLANTED,
    entry,
    fake_home,
    full_fixture,
    sample_baseline,
    write_json,
    write_text,
)

_STATE_NAMES = ["mcp-baseline.json", "mcp-baseline.json.prev"]


def _names(folder: Path) -> list[str]:
    return sorted(x.name for x in folder.iterdir())


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _document(**changes: object) -> dict[str, object]:
    """파일에 놓이는 모양 그대로의 정상 문서에 changes 를 덮어쓴다."""
    document = sample_baseline().to_json()
    document.update(changes)
    return document


def test_paths_default_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    expected = home / ".config" / "anvyc" / "state" / "mcp-baseline.json"
    assert baseline_path() == expected
    monkeypatch.delenv("ANVYC_STATE_DIR")
    assert baseline_path() == expected
    assert state_dir() == expected.parent
    monkeypatch.setenv("ANVYC_STATE_DIR", "")
    assert baseline_path() == expected
    monkeypatch.setenv("ANVYC_STATE_DIR", str(tmp_path / "elsewhere"))
    assert baseline_path() == tmp_path / "elsewhere" / "mcp-baseline.json"
    assert prev_path(baseline_path()) == tmp_path / "elsewhere" / "mcp-baseline.json.prev"


@pytest.mark.parametrize(
    ("setup", "status"),
    [
        ("none", BaselineStatus.ABSENT),
        ("prev-only", BaselineStatus.VANISHED),
        ("prev-dangling-link", BaselineStatus.VANISHED),
        ("dangling-link", BaselineStatus.CORRUPT),
        ("dangling-link-with-prev", BaselineStatus.CORRUPT),
        ("bad-json", BaselineStatus.CORRUPT),
        ("bad-utf8", BaselineStatus.CORRUPT),
        ("utf16", BaselineStatus.CORRUPT),
        ("too-deep", BaselineStatus.CORRUPT),
        ("directory", BaselineStatus.CORRUPT),
        ("parent-is-file", BaselineStatus.CORRUPT),
        ("schema-2", BaselineStatus.CORRUPT),
        ("bad-entry", BaselineStatus.CORRUPT),
        ("ok", BaselineStatus.OK),
    ],
)
def test_load_statuses(
    setup: str, status: BaselineStatus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    p.parent.mkdir(parents=True)
    good = json.dumps(_document())
    if setup == "prev-only":
        write_text(prev_path(p), good)
    elif setup == "prev-dangling-link":
        prev_path(p).symlink_to(tmp_path / "nowhere")
    elif setup == "dangling-link":
        p.symlink_to(tmp_path / "nowhere")
    elif setup == "dangling-link-with-prev":
        p.symlink_to(tmp_path / "nowhere")
        write_text(prev_path(p), good)
    elif setup == "bad-json":
        p.write_text(good[:-5], encoding="utf-8")
    elif setup == "bad-utf8":
        p.write_bytes(b'{"salt": "\xff"}')
    elif setup == "utf16":
        p.write_bytes(good.encode("utf-16"))
    elif setup == "too-deep":
        p.write_text("[" * 200_000, encoding="utf-8")
    elif setup == "directory":
        p.mkdir()
    elif setup == "parent-is-file":
        p.parent.rmdir()
        p.parent.write_text("x", encoding="utf-8")
    elif setup == "schema-2":
        write_json(p, _document(schema=2))
    elif setup == "bad-entry":
        write_json(p, _document(entries={"id": {"client": "claude"}}))
    elif setup == "ok":
        p.write_text(good, encoding="utf-8")

    loaded = load_baseline()

    assert loaded.status is status
    assert loaded.path == p
    if status is BaselineStatus.OK:
        assert loaded.baseline == sample_baseline()
    else:
        assert loaded.baseline is None


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": True},
        {"schema": 1.0},
        {"schema": "1"},
        {"salt": ""},
        {"salt": 7},
        # 짝 없는 서로게이트는 해시할 때 인코딩이 멈춘다
        {"salt": "\ud800"},
        {"salt": "é"},
        {"created_at": 7},
        {"updated_at": None},
        {"anvyc_version": 7},
        {"hostname": []},
        {"entries": []},
        {"entries": {"id": []}},
        {"confirmed_exceptions": "abc"},
        {"confirmed_exceptions": ["abc", 7]},
        {"confirmed_exceptions": {"abc": 1}},
    ],
)
def test_load_rejects_wrong_field_types(
    changes: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    write_json(baseline_path(), _document(**changes))
    assert load_baseline() == BaselineLoad(BaselineStatus.CORRUPT, None, baseline_path())


@pytest.mark.parametrize("key", sorted(sample_baseline().to_json()))
def test_load_rejects_missing_key(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    document = _document()
    del document[key]
    write_json(baseline_path(), document)
    assert load_baseline().status is BaselineStatus.CORRUPT


@pytest.mark.parametrize("document", [[], "text", 1, None])
def test_load_rejects_non_mapping_document(
    document: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    write_json(baseline_path(), document)
    assert load_baseline().status is BaselineStatus.CORRUPT


def test_load_ignores_unknown_top_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    write_json(baseline_path(), _document(added_later={"x": 1}))
    assert load_baseline().baseline == sample_baseline()


def test_load_permission_denied_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 는 권한과 무관하게 읽는다")
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    save_baseline(sample_baseline())
    p.chmod(0o000)
    assert load_baseline().status is BaselineStatus.CORRUPT
    # 폴더에 들어갈 수 없으면 파일이 있는지도 알 수 없다 — 없음으로 넘기지 않는다
    p.parent.chmod(0o000)
    try:
        assert load_baseline().status is BaselineStatus.CORRUPT
    finally:
        p.parent.chmod(0o700)


def test_load_does_not_open_fifo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    p.parent.mkdir(parents=True)
    os.mkfifo(p)

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("FIFO 를 열면 쓰는 쪽을 기다리며 멈춘다")

    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert load_baseline().status is BaselineStatus.CORRUPT


def test_to_json_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    prints = [f"{n:02d}" for n in range(12)]
    first, second = entry("one"), entry("two")
    baseline = sample_baseline(
        salt="s",
        created_at="c",
        updated_at="u",
        anvyc_version="v",
        hostname="h",
        entries={first.entry_id: first, second.entry_id: second},
        confirmed_exceptions=frozenset(prints),
    )
    assert SCHEMA == 1
    assert baseline.to_json() == {
        "schema": 1,
        "created_at": "c",
        "updated_at": "u",
        "anvyc_version": "v",
        "hostname": "h",
        "salt": "s",
        "entries": {first.entry_id: first.to_dict(), second.entry_id: second.to_dict()},
        "confirmed_exceptions": prints,
    }


def test_save_then_load_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    # 짝 없는 서로게이트는 UTF-8 로 못 읽는 파일 이름에서 온다
    odd = replace(
        entry("서버"), project_key="/w/저장소", project_paths=("/w/저장소", "/w/\udcff")
    )
    plain = entry("other")
    baseline = sample_baseline(
        entries={odd.entry_id: odd, plain.entry_id: plain},
        confirmed_exceptions=frozenset({"b", "a"}),
    )
    save_baseline(baseline)

    assert load_baseline() == BaselineLoad(BaselineStatus.OK, baseline, baseline_path())
    expected = json.dumps(baseline.to_json(), ensure_ascii=True, indent=2, sort_keys=True)
    assert baseline_path().read_bytes() == (expected + "\n").encode("utf-8")


def test_explicit_path_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    custom = tmp_path / "other" / "b.json"
    save_baseline(sample_baseline(salt="a"), custom)
    save_baseline(sample_baseline(salt="b"), custom)

    assert _names(custom.parent) == ["b.json", "b.json.prev"]
    assert load_baseline(custom) == BaselineLoad(
        BaselineStatus.OK, sample_baseline(salt="b"), custom
    )
    assert not baseline_path().parent.exists()


def test_save_modes_and_prev_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    save_baseline(sample_baseline(salt="a"))
    first = p.read_bytes()
    assert _mode(p) == 0o600
    assert _mode(p.parent) == 0o700
    assert not prev_path(p).exists()
    save_baseline(sample_baseline(salt="a", updated_at="2026-12-17T00:00:00Z"))
    assert prev_path(p).read_bytes() == first
    assert p.read_bytes() != first
    assert _mode(prev_path(p)) == 0o600
    assert _names(p.parent) == _STATE_NAMES
    second = p.read_bytes()
    save_baseline(sample_baseline(salt="c"))
    assert prev_path(p).read_bytes() == second


def test_save_changes_only_state_folder_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    folder = baseline_path().parent
    folder.mkdir(parents=True)
    parents = [home, home / ".config", home / ".config" / "anvyc"]
    for path in [*parents, folder]:
        path.chmod(0o755)
    save_baseline(sample_baseline())
    assert [_mode(path) for path in parents] == [0o755, 0o755, 0o755]
    assert _mode(folder) == 0o700


def test_save_modes_do_not_depend_on_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    p.parent.mkdir(parents=True)
    old = os.umask(0o277)
    try:
        save_baseline(sample_baseline(salt="a"))
        save_baseline(sample_baseline(salt="b"))
        assert _mode(p) == 0o600
        assert _mode(prev_path(p)) == 0o600
    finally:
        os.umask(old)


def test_save_does_not_chmod_the_replaced_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 자리를 바꾼 뒤에 실패하면 기록은 됐는데 명령만 실패로 끝난다
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    real_chmod = Path.chmod

    def refuse(path: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        if path == p:
            raise PermissionError(path)
        real_chmod(path, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "chmod", refuse)
    save_baseline(sample_baseline(salt="a"))
    assert _mode(p) == 0o600
    assert load_baseline(p).status is BaselineStatus.OK


def test_save_syncs_before_replace_with_named_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    save_baseline(sample_baseline(salt="a"))
    real_fsync, real_replace = os.fsync, os.replace
    synced: set[int] = set()
    moved: list[tuple[str, Path, bool]] = []

    def fsync(fd: int) -> None:
        synced.add(os.fstat(fd).st_ino)
        real_fsync(fd)

    def move(src: str, dst: Path) -> None:
        moved.append((Path(src).name, Path(dst), os.stat(src).st_ino in synced))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", move)
    save_baseline(sample_baseline(salt="b"))

    assert [(dst, done) for _, dst, done in moved] == [(prev_path(p), True), (p, True)]
    assert all(name.startswith("mcp-baseline.json.") for name, _, _ in moved)


def test_save_moves_corrupt_file_to_prev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    p.parent.mkdir(parents=True)
    broken = b'{"schema": 1, \xff'
    p.write_bytes(broken)
    assert load_baseline().status is BaselineStatus.CORRUPT

    save_baseline(sample_baseline())

    assert prev_path(p).read_bytes() == broken
    assert load_baseline().status is BaselineStatus.OK


def test_save_after_vanished_keeps_prev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    write_text(prev_path(p), "older")
    save_baseline(sample_baseline())
    assert prev_path(p).read_text(encoding="utf-8") == "older"
    assert _names(p.parent) == _STATE_NAMES


def test_save_replaces_fifo_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    p.parent.mkdir(parents=True)
    os.mkfifo(p)

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("FIFO 를 읽으면 멈춘다")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", refuse)
        save_baseline(sample_baseline())

    assert load_baseline().status is BaselineStatus.OK
    assert _names(p.parent) == ["mcp-baseline.json"]


@pytest.mark.parametrize("failing", ["mcp-baseline.json", "mcp-baseline.json.prev"])
def test_save_failure_keeps_existing(
    failing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    save_baseline(sample_baseline(salt="a"))
    before = p.read_bytes()
    real = os.replace
    failure = OSError("disk full")

    def boom(src: str, dst: Path) -> None:
        if Path(dst) == p.parent / failing:
            raise failure
        real(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError) as caught:
        save_baseline(sample_baseline(salt="b"))

    assert caught.value is failure
    assert p.read_bytes() == before
    # .prev 교체에서 실패하면 .prev 는 아직 없다
    expected = _STATE_NAMES if failing == "mcp-baseline.json" else ["mcp-baseline.json"]
    assert _names(p.parent) == expected


def test_save_failure_writing_new_content_keeps_prev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home(tmp_path, monkeypatch)
    p = baseline_path()
    save_baseline(sample_baseline(salt="a"))
    save_baseline(sample_baseline(salt="salt-b"))
    current, older = p.read_bytes(), prev_path(p).read_bytes()
    real = os.fsync

    def boom(fd: int) -> None:
        if b"salt-new" in os.pread(fd, 1 << 16, 0):
            raise OSError("disk full")
        real(fd)

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        save_baseline(sample_baseline(salt="salt-new"))

    assert p.read_bytes() == current
    assert prev_path(p).read_bytes() == older
    assert _names(p.parent) == _STATE_NAMES


def test_saved_file_has_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    inventory = collect("salt-0", paths=InventoryPaths.for_home(home))
    entries = {e.entry_id: e for e in inventory.entries}
    # 표식이 든 등록이 실제로 저장 대상이어야 아래 단언이 뜻을 갖는다
    assert {"planted-stdio", "planted-http", "vanta"} <= {e.name for e in entries.values()}
    baseline: Baseline = sample_baseline(entries=entries)
    save_baseline(baseline)
    save_baseline(baseline)

    for path in (baseline_path(), prev_path(baseline_path())):
        text = path.read_text(encoding="utf-8")
        assert "planted-stdio" in text
        assert PLANTED not in text
        assert OP_REF not in text
        assert "op://" not in text
