"""Stage machine tests: ordering, invalidation, persistence."""

from __future__ import annotations

import pytest

from repoforge.schemas import STAGE_ORDER, Stage
from repoforge.state import PipelineStageError, StateMachine


def machine(tmp_path) -> StateMachine:
    return StateMachine(tmp_path / "state.json")


def test_fresh_state_is_created(tmp_path):
    sm = machine(tmp_path)

    assert sm.state.stage is Stage.CREATED
    assert sm.state.stale == []
    assert sm.next_command() == "analyze"
    assert not sm.is_complete()


def test_advance_persists_and_reloads(tmp_path):
    sm = machine(tmp_path)
    sm.advance(Stage.ANALYZED, artifacts={"analysis": "data/analysis.json"}, note="first")

    reloaded = StateMachine(tmp_path / "state.json")

    assert reloaded.state.stage is Stage.ANALYZED
    assert reloaded.state.artifacts["analysis"] == "data/analysis.json"
    assert reloaded.state.history[-1]["stage"] == "analyzed"
    assert reloaded.next_command() == "discover"


def test_stages_cannot_be_skipped(tmp_path):
    sm = machine(tmp_path)

    with pytest.raises(PipelineStageError, match="run 'repoforge analyze'"):
        sm.advance(Stage.GENERATED)


def test_require_reports_missing_prerequisite(tmp_path):
    sm = machine(tmp_path)

    with pytest.raises(PipelineStageError, match="has not been produced yet"):
        sm.require(Stage.ANALYZED)


def test_redoing_a_stage_invalidates_everything_after_it(tmp_path):
    sm = machine(tmp_path)
    for stage in (Stage.ANALYZED, Stage.DISCOVERED, Stage.REVIEWED):
        sm.advance(stage)

    sm.advance(Stage.ANALYZED, note="discovery inputs changed")

    assert sm.state.stage is Stage.ANALYZED
    assert set(sm.state.stale) == {"discovered", "reviewed"}


def test_pipeline_cannot_jump_past_a_stale_stage(tmp_path):
    sm = machine(tmp_path)
    for stage in (Stage.ANALYZED, Stage.DISCOVERED, Stage.REVIEWED):
        sm.advance(stage)
    sm.advance(Stage.ANALYZED)

    with pytest.raises(PipelineStageError, match="discover"):
        sm.advance(Stage.REVIEWED)


def test_redoing_a_stage_clears_it_from_stale(tmp_path):
    sm = machine(tmp_path)
    for stage in (Stage.ANALYZED, Stage.DISCOVERED, Stage.REVIEWED):
        sm.advance(stage)
    sm.advance(Stage.ANALYZED)

    sm.advance(Stage.DISCOVERED)
    assert "discovered" not in sm.state.stale
    assert "reviewed" in sm.state.stale

    sm.advance(Stage.REVIEWED)
    assert sm.state.stale == []


def test_require_rejects_a_stale_stage(tmp_path):
    sm = machine(tmp_path)
    sm.advance(Stage.ANALYZED)
    sm.advance(Stage.DISCOVERED)

    # redo analyze -> discovered becomes stale, then re-advance to discovered
    # so the stage value is reachable again; the stale marker must survive only
    # for stages above the current one.
    sm.advance(Stage.ANALYZED)
    with pytest.raises(PipelineStageError, match="has not been produced yet"):
        sm.require(Stage.DISCOVERED)


def test_complete_pipeline_reaches_reported(tmp_path):
    sm = machine(tmp_path)
    for stage in STAGE_ORDER[1:]:
        sm.advance(stage)

    assert sm.is_complete()
    assert sm.next_command() is None
