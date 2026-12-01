"""Pipeline stage machine with persistence and invalidation rules.

Rules enforced here (see reports/failure_cases.md for why nothing may be
assumed from earlier runs):

* stages advance one step at a time - nothing can be skipped;
* redoing an earlier stage marks every stage after it *stale*: those stages
  must be produced again before the pipeline can move past them;
* state is written atomically to ``data/pipeline_state.json`` so an
  interrupted run can be resumed and inspected.
"""

from __future__ import annotations

import os
from pathlib import Path

from repoforge.config import DATA_DIR
from repoforge.schemas import STAGE_COMMAND, STAGE_ORDER, PipelineState, Stage, utcnow

DEFAULT_STATE_PATH = DATA_DIR / "pipeline_state.json"


class PipelineStageError(RuntimeError):
    """Raised on an illegal stage transition or unmet prerequisite."""


class StateMachine:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or DEFAULT_STATE_PATH
        self.state = self._load()

    # --- persistence --------------------------------------------------------

    def _load(self) -> PipelineState:
        if self.path.is_file():
            return PipelineState.model_validate_json(
                self.path.read_text(encoding="utf-8")
            )
        return PipelineState()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(self.state.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # --- queries ------------------------------------------------------------

    @staticmethod
    def index(stage: Stage) -> int:
        return STAGE_ORDER.index(stage)

    def next_command(self) -> str | None:
        """The CLI command that would produce the next stage, if any."""
        idx = self.index(self.state.stage)
        if idx + 1 >= len(STAGE_ORDER):
            return None
        return STAGE_COMMAND[STAGE_ORDER[idx + 1]]

    def is_complete(self) -> bool:
        return self.state.stage is Stage.REPORTED

    # --- transitions --------------------------------------------------------

    def advance(
        self,
        stage: Stage,
        *,
        artifacts: dict[str, str] | None = None,
        note: str = "",
    ) -> PipelineState:
        target = self.index(stage)
        current = self.index(self.state.stage)

        if target > current + 1:
            missing = STAGE_ORDER[current + 1]
            raise PipelineStageError(
                f"cannot jump to '{stage.value}': run "
                f"'repoforge {STAGE_COMMAND[missing]}' first"
            )

        if target < current:
            invalidated = [s.value for s in STAGE_ORDER[target + 1 : current + 1]]
            self.state.stale = sorted(set(self.state.stale) | set(invalidated))

        # everything at or below the stage just produced is valid again
        self.state.stale = [s for s in self.state.stale if self._idx_str(s) > target]
        self.state.stage = stage
        if artifacts:
            self.state.artifacts.update(artifacts)
        self.state.updated_at = utcnow()
        self.state.history.append(
            {"stage": stage.value, "at": self.state.updated_at.isoformat(), "note": note}
        )
        self.save()
        return self.state

    @staticmethod
    def _idx_str(name: str) -> int:
        return STAGE_ORDER.index(Stage(name))

    def require(self, stage: Stage) -> None:
        """Raise unless *stage* has been completed and not invalidated."""
        if self.index(self.state.stage) < self.index(stage):
            reached = self.state.stage.value
            raise PipelineStageError(
                f"'{stage.value}' has not been produced yet (current stage: "
                f"'{reached}'). Run 'repoforge {STAGE_COMMAND[stage]}' first."
            )

    def require_not_stale(self, stage: Stage) -> None:
        if stage.value in self.state.stale:
            raise PipelineStageError(
                f"'{stage.value}' is stale because an earlier stage was redone. "
                f"Re-run 'repoforge {STAGE_COMMAND[stage]}'."
            )
