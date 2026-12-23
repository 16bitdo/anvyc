"""AnvycConfig 파싱 단위 테스트."""
from __future__ import annotations

from pathlib import Path

import pytest

from anvyc.core.config import AnvycConfig, load_anvyc_config


def test_config_parses_projects_and_excludes(tmp_path: Path) -> None:
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(
        "projects:\n  - ~/work/x\nexclude_projects:\n  - ~/dev/archived\n"
    )
    cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == ["~/work/x"]
    assert cfg.exclude_projects == ["~/dev/archived"]


@pytest.mark.parametrize(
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
def test_config_with_unloadable_value_reads_as_defaults(line: str, tmp_path: Path) -> None:
    # PyYAML 은 이런 값에 YAMLError 가 아닌 예외를 그대로 낸다
    cfg_file = tmp_path / "anvyc.yaml"
    cfg_file.write_text(f"projects: [x]\n{line}\n")
    cfg = load_anvyc_config(cfg_file)
    assert cfg.projects == []
    assert cfg.source == cfg_file


def test_config_defaults_projects_empty() -> None:
    cfg = AnvycConfig()
    assert cfg.projects == [] and cfg.exclude_projects == []
