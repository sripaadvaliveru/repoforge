"""CLI tests: status output, stage gating, honest unimplemented messages."""

from __future__ import annotations

import json

import pytest

from repoforge.cli import build_parser, main
from repoforge.schemas import Stage
from repoforge.state import StateMachine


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


def test_stage_command_gates_on_stage(capsys, tmp_path):
    rc = main(["--state-file", str(tmp_path / "state.json"), "discover"])

    assert rc == 1
    assert "analyze" in capsys.readouterr().err


def test_analyze_produces_the_knowledge_base(capsys, tmp_path):
    rc = main(["--state-file", str(tmp_path / "state.json"), "analyze"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "knowledge base:" in out
    assert "stage 'analyzed'" in out
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["stage"] == "analyzed"
    assert "knowledge_base" in state["artifacts"]


def test_unimplemented_stage_is_reported_honestly(capsys, tmp_path):
    # The dispatch contract itself: a stage whose module does not exist must
    # be reported as not-yet-implemented (exit 2), never as success - even
    # when every shipped phase is already implemented.
    from argparse import Namespace

    from repoforge.cli import _dispatch
    from repoforge.config import load_settings

    state_file = tmp_path / "state.json"
    machine = StateMachine(state_file)
    for stage in (Stage.ANALYZED, Stage.DISCOVERED, Stage.REVIEWED, Stage.GENERATED, Stage.VALIDATED):
        machine.advance(stage)

    rc = _dispatch(
        "phantom",
        required=Stage.VALIDATED,
        produces=Stage.REPORTED,
        phase="Phase 99",
        module="repoforge.phantom_phase",
        state=machine,
        settings=load_settings(),
        options=Namespace(),
    )

    assert rc == 2  # distinct from validation failures (1)
    assert "Phase 99" in capsys.readouterr().out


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
