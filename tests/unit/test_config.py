"""AnvycConfig 파싱 단위 테스트."""
from __future__ import annotations

from pathlib import Path

from anvyc.core.config import AnvycConfig, load_anvyc_config


def test_config_parses_projects_and_excludes(tmp_path: Path) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(
        "projects:\n  - ~/work/x\nexclude_projects:\n  - ~/dev/archived\n"
    )
    cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == ["~/work/x"]
    assert cfg.exclude_projects == ["~/dev/archived"]


def test_config_with_nonexistent_date_reads_as_defaults(tmp_path: Path) -> None:
    # PyYAML 은 없는 날짜를 YAMLError 가 아닌 ValueError 로 낸다
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text("projects: [x]\nsince: 2026-02-30\n")
    cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == []
    assert cfg.source == cfg_file


def test_config_defaults_projects_empty() -> None:
    cfg = AnvycConfig()
    assert cfg.projects == [] and cfg.exclude_projects == []
