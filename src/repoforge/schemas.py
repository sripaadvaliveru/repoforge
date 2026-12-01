"""Pydantic contracts exchanged between pipeline stages.

Every artifact the factory produces or consumes is modelled here, so stages
communicate through validated data instead of ad-hoc dictionaries. Nothing in
this module contains repository-, commit- or feature-specific values: all such
values arrive at runtime from ``.env`` / earlier stages.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- Pipeline stage machine -------------------------------------------------


class Stage(str, Enum):
    """Ordered stages of one factory run. Values are persisted to JSON."""

    CREATED = "created"
    ANALYZED = "analyzed"
    DISCOVERED = "discovered"
    REVIEWED = "reviewed"
    GENERATED = "generated"
    VALIDATED = "validated"
    REPORTED = "reported"


STAGE_ORDER: list[Stage] = [
    Stage.CREATED,
    Stage.ANALYZED,
    Stage.DISCOVERED,
    Stage.REVIEWED,
    Stage.GENERATED,
    Stage.VALIDATED,
    Stage.REPORTED,
]

# The CLI command that produces each stage.
STAGE_COMMAND: dict[Stage, str] = {
    Stage.ANALYZED: "analyze",
    Stage.DISCOVERED: "discover",
    Stage.REVIEWED: "review",
    Stage.GENERATED: "generate",
    Stage.VALIDATED: "validate",
    Stage.REPORTED: "report",
}


class PipelineState(BaseModel):
    """Persisted state of the pipeline (data/pipeline_state.json)."""

    stage: Stage = Stage.CREATED
    updated_at: datetime = Field(default_factory=utcnow)
    # stage name -> path of the artifact it produced
    artifacts: dict[str, str] = Field(default_factory=dict)
    # stages that were completed but invalidated by redoing an earlier stage
    stale: list[str] = Field(default_factory=list)
    history: list[dict[str, str]] = Field(default_factory=list)


# --- Repository analysis (Phase 3 output) -----------------------------------


class ModuleInfo(BaseModel):
    name: str
    path: str
    docstring: str | None = None
    classes: list[str] = Field(default_factory=list)
    functions: list[str] = Field(default_factory=list)
    public_api: list[str] = Field(default_factory=list)


class TestInventory(BaseModel):
    files: list[str] = Field(default_factory=list)
    total_tests: int = 0
    command: str = ""
    # sample of collected node ids (exact ids live in the baseline manifest)
    sample: list[str] = Field(default_factory=list)


class RepoAnalysis(BaseModel):
    repository: str
    repository_url: str
    commit: str
    language: str
    source_dirs: list[str] = Field(default_factory=list)
    test_dirs: list[str] = Field(default_factory=list)
    docs_files: list[str] = Field(default_factory=list)
    modules: list[ModuleInfo] = Field(default_factory=list)
    test_inventory: TestInventory = Field(default_factory=TestInventory)
    existing_behaviors: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=utcnow)

    @field_validator("commit")
    @classmethod
    def commit_is_full_hash(cls, v: str) -> str:
        if len(v) != 40 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError(f"commit must be a 40-char lowercase hex hash, got {v!r}")
        return v


# --- Feature discovery (Phase 4 output) -------------------------------------


class NoveltyVerdict(str, Enum):
    PENDING = "pending"
    ABSENT = "absent"  # probed the source: feature does not exist
    EXISTS = "exists"  # already implemented -> candidate rejected
    UNCLEAR = "unclear"


class CandidateStatus(str, Enum):
    PROPOSED = "proposed"
    REJECTED = "rejected"
    APPROVED = "approved"


class FeatureCandidate(BaseModel):
    id: str
    title: str
    summary: str
    motivation: str = ""
    api_surface: list[str] = Field(default_factory=list)
    files_affected: list[str] = Field(default_factory=list)
    novelty: NoveltyVerdict = NoveltyVerdict.PENDING
    novelty_evidence: str = ""
    # candidate id -> similarity in [0, 1]; used by the diversity check
    similarity_to: dict[str, float] = Field(default_factory=dict)
    status: CandidateStatus = CandidateStatus.PROPOSED
    rejection_reason: str | None = None


class CandidatePool(BaseModel):
    """The discovery stage's deliverable: candidates before human review."""

    repository: str
    base_commit: str
    generated_at: datetime = Field(default_factory=utcnow)
    candidates: list[FeatureCandidate] = Field(default_factory=list)

    @field_validator("base_commit")
    @classmethod
    def commit_is_full_hash(cls, v: str) -> str:
        if len(v) != 40:
            raise ValueError(f"base_commit must be a 40-char hash, got {v!r}")
        return v


# --- Task generation (Phase 5 output) ---------------------------------------


class TaskSpec(BaseModel):
    """Everything the Harbor builder needs to materialise one task package."""

    id: str
    title: str
    repository: str
    repository_url: str
    base_commit: str
    candidate_id: str
    task_dir: str
    instruction_path: str
    solution_patch: str
    feature_tests: list[str] = Field(default_factory=list)  # paths in tests/
    fail_to_pass: list[str] = Field(default_factory=list)  # pytest node ids
    pass_to_pass: list[str] = Field(default_factory=list)  # pytest node ids
    status: str = "draft"

    @field_validator("base_commit")
    @classmethod
    def commit_is_full_hash(cls, v: str) -> str:
        if len(v) != 40:
            raise ValueError(f"base_commit must be a 40-char hash, got {v!r}")
        return v


class TaskSet(BaseModel):
    repository: str
    base_commit: str
    generated_at: datetime = Field(default_factory=utcnow)
    tasks: list[TaskSpec] = Field(default_factory=list)


# --- Validation (Phase 6 output) --------------------------------------------


class AgentKind(str, Enum):
    NOP = "nop"
    ORACLE = "oracle"


class ValidationRun(BaseModel):
    task_id: str
    agent: AgentKind
    reward: float
    expected_reward: float
    passed: bool
    feature_tests_ok: bool = False
    regression_tests_ok: bool = False
    job_dir: str = ""
    runtime_sec: float | None = None
    ran_at: datetime = Field(default_factory=utcnow)


class TaskValidationReport(BaseModel):
    task_id: str
    runs: list[ValidationRun] = Field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return bool(self.runs) and all(r.passed for r in self.runs)


# --- LLM usage (Phase 4/5 telemetry) ----------------------------------------


class LLMUsage(BaseModel):
    purpose: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    attempt: int = 1
    ok: bool = True
    error: str | None = None
    at: datetime = Field(default_factory=utcnow)
