"""CLI tests: status output, stage gating, honest unimplemented messages."""

from __future__ import annotations

import pytest

from repoforge.cli import build_parser, main


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert "repoforge" in capsys.readouterr().out


def test_status_reports_created_stage_and_next_command(capsys, tmp_path):
    rc = main(["--state-file", str(tmp_path / "state.json"), "status"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "stage      : created" in out
    assert "next       : repoforge analyze" in out


def test_stage_command_is_honest_about_missing_phase(capsys, tmp_path):
    rc = main(["--state-file", str(tmp_path / "state.json"), "analyze"])

    assert rc == 2  # distinct from validation failures (1)
    assert "Phase 3" in capsys.readouterr().out


def test_pipeline_command_gates_on_stage(capsys, tmp_path):
    rc = main(["--state-file", str(tmp_path / "state.json"), "discover"])

    assert rc == 1
    assert "analyze" in capsys.readouterr().err


def test_doctor_runs_and_returns_a_verdict(capsys):
    rc = main(["doctor"])
    out = capsys.readouterr().out

    assert rc in (0, 1)
    assert "RepoForge doctor" in out
    assert "checks:" in out


def test_unknown_command_is_rejected():
    with pytest.raises(SystemExit) as exc:
        main(["frobnicate"])
    assert exc.value.code == 2


def test_every_pipeline_stage_has_a_subcommand():
    parser = build_parser()
    actions = [a for a in parser._subparsers._group_actions if hasattr(a, "choices")]
    choices = actions[0].choices

    for name in (
        "doctor",
        "status",
        "run-all",
        "analyze",
        "discover",
        "review",
        "generate",
        "validate",
        "report",
    ):
        assert name in choices
