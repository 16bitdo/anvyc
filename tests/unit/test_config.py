"""AnvycConfig 파싱 단위 테스트."""
from __future__ import annotations

from pathlib import Path

import pytest

from anvyc.core.backup import run_backup
from anvyc.core.config import (
    YAML_LOAD_ERRORS,
    AnvycConfig,
    load_anvyc_config,
    tolerate_unloadable_yaml,
)

from ._mcp_env import block_exec, fake_home, write_text

UNLOADABLE = pytest.mark.parametrize(
    "line",
    [
        "since: 2026-02-30",
        "d: 1" + ":0" * 200 + ".0",
        'd: "\\UFFFFFFFF"',
        "d: !!timestamp x",
        "d: " + "[" * 100_000,
    ],
    ids=["date", "sexagesimal", "codepoint", "tag", "deep"],
)


def test_config_parses_projects_and_excludes(tmp_path: Path) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(
        "projects:\n  - ~/work/x\nexclude_projects:\n  - ~/dev/archived\n"
    )
    cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == ["~/work/x"]
    assert cfg.exclude_projects == ["~/dev/archived"]


@UNLOADABLE
def test_config_with_unloadable_value_reads_as_defaults(line: str, tmp_path: Path) -> None:
    # PyYAML 은 이런 값에 YAMLError 가 아닌 예외를 그대로 낸다
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(f"projects: [x]\n{line}\n")
    with tolerate_unloadable_yaml():
        cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == []
    assert cfg.source == cfg_file


@UNLOADABLE
def test_config_with_unloadable_value_raises_outside_doctor(
    line: str, tmp_path: Path
) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(f"projects: [x]\n{line}\n")
    with pytest.raises(YAML_LOAD_ERRORS):
        load_anvyc_config(cfg_file)


def test_list_document_is_tolerated_only_inside(tmp_path: Path) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text("- a\n")
    with tolerate_unloadable_yaml():
        cfg = load_anvyc_config(cfg_file)
    assert (cfg.projects, cfg.source) == ([], cfg_file)
    with pytest.raises(AttributeError):
        load_anvyc_config(cfg_file)


def test_tolerance_ends_when_the_block_raises(tmp_path: Path) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text("d: 2026-02-30\n")
    with pytest.raises(RuntimeError), tolerate_unloadable_yaml():
        raise RuntimeError
    with pytest.raises(ValueError):
        load_anvyc_config(cfg_file)


def test_backup_stops_on_unloadable_home_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".anvyc" / "anvyc.yaml", "d: 2026-02-30\n")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    block_exec(monkeypatch)
    with pytest.raises(ValueError):
        run_backup()
    assert not (work / ".anvyc").exists()


def test_config_defaults_projects_empty() -> None:
    cfg = AnvycConfig()
    assert cfg.projects == [] and cfg.exclude_projects == []
