"""Phase 4 tests: novelty probe, diversity rules, discovery and review gates."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import load_settings
from repoforge.discovery import discover, diversity, novelty, review
from repoforge.discovery.prompts import discovery_messages, knowledge_digest
from repoforge.schemas import (
    CandidatePool,
    CandidateStatus,
    FeatureCandidate,
    ModuleInfo,
    NoveltyVerdict,
    RepoAnalysis,
    Stage,
    TestInventory,
)
from repoforge.state import StateMachine


def cand(cid: str, title: str, summary: str, **kwargs) -> FeatureCandidate:
    return FeatureCandidate(id=cid, title=title, summary=summary, **kwargs)


def synthetic_kb(root) -> RepoAnalysis:
    src = root / "src" / "pkg"
    src.mkdir(parents=True)
    (src / "core.py").write_text(
        "def echo_via_pager(text): ...\n"
        "class Widget:\n"
        "    def render(self): ...\n",
        encoding="utf-8",
    )
    return RepoAnalysis(
        repository="x/y",
        repository_url="https://github.com/x/y.git",
        commit="a" * 40,
        language="Python",
        source_dirs=["src/pkg"],
        definitions=["echo_via_pager", "Widget", "Widget.render"],
        modules=[ModuleInfo(name="pkg.core", path="src/pkg/core.py")],
        test_inventory=TestInventory(files=[], total_tests=0),
    )


# --- novelty -----------------------------------------------------------------


def test_local_probe_flags_defined_names_as_existing(tmp_path):
    kb = synthetic_kb(tmp_path)
    candidate = cand("c1", "Reuse the pager", "s", api_surface=["echo_via_pager"])

    verdict, evidence, unclear = novelty.local_probe(candidate, kb, tmp_path)

    assert verdict is NoveltyVerdict.EXISTS
    assert "echo_via_pager" in evidence
    assert unclear == []


def test_local_probe_finds_absent_feature(tmp_path):
    kb = synthetic_kb(tmp_path)
    candidate = cand(
        "c2", "Quantum flip mode", "s", api_surface=["quantum_flip_mode_enabled"]
    )

    verdict, evidence, unclear = novelty.local_probe(candidate, kb, tmp_path)

    assert verdict is NoveltyVerdict.ABSENT
    assert "quantum_flip_mode_enabled" in evidence
    assert unclear == []


def test_local_probe_marks_text_mentions_as_unclear(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(
        "We dream of zzz_flurble support one day.\n", encoding="utf-8"
    )
    kb = synthetic_kb(tmp_path)
    kb.docs_files = ["docs/guide.md"]
    candidate = cand("c3", "Flurble", "s", api_surface=["zzz_flurble"])

    verdict, evidence, unclear = novelty.local_probe(candidate, kb, tmp_path)

    assert verdict is NoveltyVerdict.UNCLEAR
    assert "guide.md" in evidence
    assert unclear and unclear[0]["id"] == "c3"
    assert "zzz_flurble" in unclear[0]["evidence"]


def test_probe_tokens_drop_generic_api_vocabulary():
    candidate = cand(
        "c4", "Title", "s", api_surface=["cli.add_command(the_new_thing)"]
    )
    tokens = novelty.probe_tokens(candidate)
    assert "the_new_thing" in tokens
    assert "cli" not in tokens  # stopword


def test_llm_probe_fail_closed_when_model_unavailable(tmp_path):
    kb = synthetic_kb(tmp_path)

    class BrokenClient:
        def chat_json(self, *a, **k):
            from repoforge.llm import LLMError

            raise LLMError("boom")

    results = novelty.llm_probe(
        [{"id": "x", "title": "t", "summary": "s", "api_surface": "[]", "evidence": "e"}],
        BrokenClient(),
        kb,
    )
    assert results["x"][0] is True  # exists=True => candidate rejected, not approved


def test_llm_probe_reads_judgments(tmp_path):
    kb = synthetic_kb(tmp_path)

    class FakeClient:
        def chat_json(self, *a, **k):
            return {"x": {"exists": False, "evidence": "not implemented"}}

    results = novelty.llm_probe(
        [{"id": "x", "title": "t", "summary": "s", "api_surface": "[]", "evidence": "e"}],
        FakeClient(),
        kb,
    )
    assert results["x"] == (False, "not implemented")


# --- diversity ---------------------------------------------------------------


def test_similarity_is_jaccard_over_content():
    a = cand("a", "Add shell completion", "new completion API", api_surface=["complete"])
    b = cand("b", "Add shell completion", "new completion API", api_surface=["complete"])
    c = cand("c", "Structured log export", "write logs as jsonl", api_surface=["export_logs"])

    assert diversity.similarity(a, b) == 1.0
    assert diversity.similarity(a, c) == 0.0


def test_select_diverse_holds_back_near_duplicates():
    a = cand("a", "Shell completion", "complete things")
    b = cand("b", "Shell completion v2", "complete things again")  # near-dup of a
    c = cand("c", "JSON log export", "export logs")

    selected, notes = diversity.select_diverse([a, b, c], limit=2, threshold=0.5)

    ids = [s.id for s in selected]
    assert ids == ["a", "c"]
    assert any("held back 'b'" in n for n in notes)


def test_violates_threshold_catches_similar_pairs():
    a = cand("a", "Shell completion", "complete things")
    b = cand("b", "Shell completion v2", "complete things again")
    c = cand("c", "JSON log export", "export logs")

    offenders = diversity.violates_threshold([a, b, c], threshold=0.5)
    assert offenders and offenders[0].startswith("a ~ b")
    assert diversity.violates_threshold([a, c], threshold=0.5) == []


# --- prompts -----------------------------------------------------------------


def test_discovery_prompt_is_built_from_the_knowledge_base():
    kb = RepoAnalysis(
        repository="x/y",
        repository_url="https://github.com/x/y.git",
        commit="a" * 40,
        language="Python",
        source_dirs=["src/pkg"],
        modules=[
            ModuleInfo(
                name="pkg.core",
                path="src/pkg/core.py",
                public_api=["echo_via_pager"],
            )
        ],
        existing_behaviors=["Doing things"],
        definitions=["echo_via_pager"],
    )
    messages = discovery_messages(kb, n=7)

    assert messages[0]["role"] == "system"
    body = messages[1]["content"]
    assert "x/y" in body
    assert "src/pkg/core.py" in body
    assert "exactly 7 DISTINCT" in body
    assert "echo_via_pager" in body


# --- discover (mocked model) -------------------------------------------------

def _proposal(cid: str, title: str, summary: str, api: str) -> dict:
    return {
        "id": cid,
        "title": title,
        "summary": summary,
        "motivation": "users asked for it",
        "api_surface": [api],
        "files_affected": ["src/pkg/core.py"],
    }


FAKE_PROPOSALS = [
    _proposal(
        "quantum_flip_mode",
        "Quantum flip mode",
        "Flip output quantum states.",
        "quantum_flip_mode_enabled",
    ),
    _proposal(
        "batch_export",
        "Batch export",
        "Export many records at once.",
        "batch_export_records",
    ),
    _proposal(
        "incremental_index",
        "Incremental index",
        "Rebuild only the changed index rows.",
        "incremental_index_update",
    ),
    _proposal(
        "trace_sampler",
        "Trace sampler",
        "Sample a fraction of traces for export.",
        "trace_sampler_rate",
    ),
    _proposal(
        "schema_registry",
        "Schema registry",
        "Register and version payload schemas.",
        "schema_registry_entry",
    ),
    _proposal(
        "rate_limiter",
        "Rate limiter",
        "Throttle requests per client identity.",
        "rate_limiter_allow",
    ),
    {
        "id": "bad id!",
        "title": "Invalid",
        "summary": "dropped",
    },
    {"id": "quantum_flip_mode", "title": "Dup", "summary": "dropped duplicate"},
]


class FakeLLM:
    def __init__(self, *args, **kwargs):
        self.purposes: list[str] = []

    def chat_json(self, purpose, messages, **kwargs):
        self.purposes.append(purpose)
        return FAKE_PROPOSALS

    def close(self):
        pass


def test_discover_writes_a_validated_pool(tmp_path, monkeypatch):
    monkeypatch.setattr("repoforge.discovery.LLMClient", FakeLLM)
    monkeypatch.setattr(
        "repoforge.discovery.CANDIDATE_POOL", tmp_path / "candidate_pool.json"
    )
    settings = load_settings()
    state = StateMachine(tmp_path / "state.json")
    state.advance(Stage.ANALYZED, artifacts={"knowledge_base": str(KNOWLEDGE_BASE)})

    artifacts = discover(settings, state, options=None)

    pool = CandidatePool.model_validate_json(
        (tmp_path / "candidate_pool.json").read_text(encoding="utf-8")
    )
    assert artifacts["candidate_pool"].endswith("candidate_pool.json")
    assert pool.repository == settings.repo_name
    ids = [c.id for c in pool.candidates]
    # invalid id + duplicate id dropped by schema validation
    assert len(ids) == 6 and len(set(ids)) == 6
    assert "quantum_flip_mode" in ids and "rate_limiter" in ids
    assert all(c.novelty is NoveltyVerdict.ABSENT for c in pool.candidates)
    assert all(c.novelty_evidence for c in pool.candidates)
    assert all(c.status is CandidateStatus.PROPOSED for c in pool.candidates)


# --- review gate --------------------------------------------------------------


def _pool_with(n: int = 6) -> CandidatePool:
    topics = [
        ("shell completion", "complete typed input", "complete_input"),
        ("json log export", "write structured logs", "export_logs"),
        ("config reload", "reload config live", "reload_config"),
        ("metrics endpoint", "expose prometheus metrics", "serve_metrics"),
        ("dry run mode", "preview without effects", "dry_run"),
        ("session cache", "cache session data", "session_cache"),
    ]
    candidates = []
    for i in range(n):
        title, summary, api = topics[i]
        candidates.append(
            cand(
                f"cand_{i}",
                title.title(),
                summary,
                api_surface=[api],
                novelty=NoveltyVerdict.ABSENT,
                novelty_evidence=f"no definition or mention of {api}",
            )
        )
    candidates[5].status = CandidateStatus.REJECTED
    candidates[5].rejection_reason = "already exists"
    return CandidatePool(
        repository="x/y", base_commit="a" * 40, candidates=candidates
    )


def _review_state(tmp_path, pool: CandidatePool) -> StateMachine:
    pool_path = tmp_path / "pool.json"
    pool_path.write_text(pool.model_dump_json(indent=2), encoding="utf-8")
    state = StateMachine(tmp_path / "state.json")
    state.advance(Stage.ANALYZED)
    state.advance(Stage.DISCOVERED, artifacts={"candidate_pool": str(pool_path)})
    return state


def test_review_without_approve_lists_and_does_not_advance(tmp_path, capsys):
    settings = load_settings()
    state = _review_state(tmp_path, _pool_with())

    result = review(settings, state, options=SimpleNamespace(approve=""))

    assert result is None  # no-op: the human gate cannot be skipped
    assert state.state.stage is Stage.DISCOVERED
    out = capsys.readouterr().out
    assert "Candidate pool" in out and "repoforge review --approve" in out


def test_review_approves_exactly_num_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "repoforge.discovery.APPROVED_SPECS", tmp_path / "approved.json"
    )
    settings = load_settings()
    state = _review_state(tmp_path, _pool_with())
    approve = ",".join(f"cand_{i}" for i in range(settings.num_tasks))

    artifacts = review(
        settings, state, options=SimpleNamespace(approve=approve)
    )

    assert artifacts and "approved_specs" in artifacts
    data = json.loads((tmp_path / "approved.json").read_text(encoding="utf-8"))
    assert len(data["specs"]) == settings.num_tasks
    assert data["approved_by"] == "human"
    assert all(s["status"] == "approved" for s in data["specs"])
    # pool audit trail persisted
    pool = json.loads(
        (tmp_path / "pool.json").read_text(encoding="utf-8")
    )
    approved_ids = {s["id"] for s in data["specs"]}
    assert {c["id"] for c in pool["candidates"] if c["status"] == "approved"} == approved_ids


def test_review_rejects_wrong_count(tmp_path):
    settings = load_settings()
    state = _review_state(tmp_path, _pool_with())

    with pytest.raises(RuntimeError, match="exactly 5 ids"):
        review(settings, state, options=SimpleNamespace(approve="cand_0,cand_1"))


def test_review_rejects_rejected_candidate(tmp_path):
    settings = load_settings()
    state = _review_state(tmp_path, _pool_with())
    approve = "cand_0,cand_1,cand_2,cand_3,cand_5"  # cand_5 was rejected

    with pytest.raises(RuntimeError, match="was rejected"):
        review(settings, state, options=SimpleNamespace(approve=approve))


def test_review_rejects_insufficiently_diverse_set(tmp_path):
    settings = load_settings()
    pool = _pool_with()
    # make cand_1 a near-duplicate of cand_0 (same title, summary and API)
    pool.candidates[1].title = pool.candidates[0].title
    pool.candidates[1].summary = pool.candidates[0].summary
    pool.candidates[1].api_surface = list(pool.candidates[0].api_surface)
    state = _review_state(tmp_path, pool)
    approve = ",".join(f"cand_{i}" for i in range(5))

    with pytest.raises(RuntimeError, match="too similar"):
        review(settings, state, options=SimpleNamespace(approve=approve))
