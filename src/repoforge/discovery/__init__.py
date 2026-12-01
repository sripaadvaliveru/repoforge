"""Phase 4 - feature discovery, novelty, diversity, human approval.

``discover`` produces ``data/candidate_pool.json``: candidates proposed by the
model, each carrying local/batched evidence of novelty and a deterministic
diversity decision. ``review`` is the human gate - it never approves anything
itself; without ``--approve`` it only lists the pool and returns ``None`` so
the stage machine stays put.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from repoforge.analyzer import KNOWLEDGE_BASE
from repoforge.config import DATA_DIR, Settings, clone_dir
from repoforge.discovery import diversity, novelty, prompts
from repoforge.llm import LLMClient, LLMError
from repoforge.schemas import (
    ApprovedSpecs,
    CandidatePool,
    CandidateStatus,
    FeatureCandidate,
    NoveltyVerdict,
    RepoAnalysis,
)
from repoforge.state import StateMachine

CANDIDATE_POOL = DATA_DIR / "candidate_pool.json"
APPROVED_SPECS = DATA_DIR / "approved_specs.json"

_ID_SLUG = re.compile(r"^[a-z][a-z0-9_]*$")


# --- discovery ---------------------------------------------------------------


def _parse_candidates(raw: object, notes: list[str]) -> list[FeatureCandidate]:
    if not isinstance(raw, list):
        raise LLMError(f"expected a JSON array of candidates, got {type(raw).__name__}")

    candidates: list[FeatureCandidate] = []
    seen_ids: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            notes.append(f"dropped item #{i}: not an object")
            continue
        cid = str(item.get("id", "")).strip().lower()
        title = str(item.get("title", "")).strip()
        summary = str(item.get("summary", "")).strip()
        if not _ID_SLUG.match(cid) or not title or not summary:
            notes.append(f"dropped item #{i}: bad id/title/summary")
            continue
        if cid in seen_ids:
            notes.append(f"dropped duplicate id '{cid}'")
            continue
        seen_ids.add(cid)

        def str_list(key: str) -> list[str]:
            value = item.get(key, [])
            if not isinstance(value, list):
                return []
            return [str(v).strip() for v in value if str(v).strip()]

        candidates.append(
            FeatureCandidate(
                id=cid,
                title=title,
                summary=summary,
                motivation=str(item.get("motivation", "")).strip(),
                api_surface=str_list("api_surface"),
                files_affected=str_list("files_affected"),
            )
        )
    return candidates


def _generate(
    client: LLMClient, kb: RepoAnalysis, n: int, notes: list[str]
) -> list[FeatureCandidate]:
    messages = prompts.discovery_messages(kb, n)
    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            raw = client.chat_json(f"discovery-{attempt}", messages)
            candidates = _parse_candidates(raw, notes)
            if candidates:
                return candidates
            last_error = LLMError("model returned an empty candidate list")
        except LLMError as e:
            last_error = e
            notes.append(f"discovery attempt {attempt} failed: {e}")
            messages = messages + [
                {"role": "user", "content": "Your previous reply was not usable. "
                 "Return ONLY a valid JSON array as specified."}
            ]
    raise RuntimeError(f"feature discovery failed: {last_error}")


def discover(settings: Settings, state: StateMachine, options=None) -> dict[str, str]:
    kb_path = Path(state.state.artifacts.get("knowledge_base", str(KNOWLEDGE_BASE)))
    if not kb_path.is_file():
        raise RuntimeError("knowledge base missing - run 'repoforge analyze' first")
    kb = RepoAnalysis.model_validate_json(kb_path.read_text(encoding="utf-8"))
    root = clone_dir(settings)

    notes: list[str] = []
    client = LLMClient(settings)
    try:
        candidates = _generate(client, kb, settings.num_candidates, notes)
        notes.append(f"model proposed {len(candidates)} candidates")

        # 1. Novelty: local probe first, one batched LLM call only for the rest.
        unclear_items: list[dict[str, str]] = []
        for candidate in candidates:
            verdict, evidence, unclear = novelty.local_probe(candidate, kb, root)
            candidate.novelty = verdict
            candidate.novelty_evidence = evidence
            if verdict is NoveltyVerdict.UNCLEAR:
                unclear_items.extend(unclear)

        if unclear_items:
            judgments = novelty.llm_probe(unclear_items, client, kb)
            for candidate in candidates:
                if candidate.id not in judgments:
                    continue
                exists, evidence = judgments[candidate.id]
                if exists:
                    candidate.novelty = NoveltyVerdict.EXISTS
                else:
                    candidate.novelty = NoveltyVerdict.ABSENT
                candidate.novelty_evidence = evidence

        for candidate in candidates:
            if candidate.novelty is NoveltyVerdict.EXISTS:
                candidate.status = CandidateStatus.REJECTED
                candidate.rejection_reason = "already exists"
        notes.append(
            f"novelty: {sum(c.novelty is NoveltyVerdict.ABSENT for c in candidates)} absent, "
            f"{sum(c.novelty is NoveltyVerdict.EXISTS for c in candidates)} already exist, "
            f"{sum(c.novelty is NoveltyVerdict.UNCLEAR for c in candidates)} unclear"
        )

        # 2. Diversity: deterministic selection down to NUM_CANDIDATES.
        proposed = [c for c in candidates if c.status is CandidateStatus.PROPOSED]
        selected, selection_notes = diversity.select_diverse(
            proposed, settings.num_candidates, settings.diversity_threshold
        )
        notes.extend(selection_notes)
        selected_ids = {c.id for c in selected}
        for candidate in candidates:
            if (
                candidate.status is CandidateStatus.PROPOSED
                and candidate.id not in selected_ids
            ):
                candidate.status = CandidateStatus.REJECTED
                candidate.rejection_reason = "no diversity slot"

        if len(selected) < settings.num_tasks:
            raise RuntimeError(
                f"only {len(selected)} distinct, novel candidates survived "
                f"(NUM_TASKS={settings.num_tasks}); refine the discovery prompt "
                f"or lower DIVERSITY_THRESHOLD"
            )

        # 3. Record the full similarity matrix on every surviving candidate.
        matrix = diversity.pairwise(selected + [
            c for c in candidates if c.status is CandidateStatus.REJECTED
        ])
        for candidate in candidates:
            candidate.similarity_to = matrix.get(candidate.id, {})
    finally:
        client.close()

    pool = CandidatePool(
        repository=settings.repo_name,
        base_commit=kb.commit,
        candidates=candidates,
        diversity_threshold=settings.diversity_threshold,
        discovery_notes=notes,
    )
    CANDIDATE_POOL.parent.mkdir(parents=True, exist_ok=True)
    CANDIDATE_POOL.write_text(pool.model_dump_json(indent=2), encoding="utf-8")

    print(
        f"candidate pool: {len(candidates)} candidates "
        f"({sum(c.status is CandidateStatus.PROPOSED for c in candidates)} proposed, "
        f"{sum(c.status is CandidateStatus.REJECTED for c in candidates)} rejected)"
    )
    return {"candidate_pool": str(CANDIDATE_POOL)}


# --- human review -------------------------------------------------------------


def _print_pool(pool: CandidatePool, settings: Settings) -> None:
    proposed = [c for c in pool.candidates if c.status is CandidateStatus.PROPOSED]
    rejected = [c for c in pool.candidates if c.status is CandidateStatus.REJECTED]
    print(f"Candidate pool: {len(proposed)} proposed, {len(rejected)} rejected")
    print(f"  (threshold={pool.diversity_threshold}, NUM_TASKS={settings.num_tasks})")
    print()
    print("  id                      novelty   maxsim  title")
    for candidate in proposed:
        others = [
            score
            for other_id, score in candidate.similarity_to.items()
            if other_id != candidate.id
            and any(c.id == other_id for c in proposed)
        ]
        worst = max(others) if others else 0.0
        print(
            f"  {candidate.id:<23} {candidate.novelty.value:<9} {worst:5.2f}   "
            f"{candidate.title}"
        )
    if rejected:
        print()
        print("  rejected:")
        for candidate in rejected:
            print(f"    {candidate.id}: {candidate.rejection_reason or 'n/a'}")
    print()
    print(
        "Approve exactly "
        f"{settings.num_tasks} with: repoforge review --approve "
        + ",".join(c.id for c in proposed[: settings.num_tasks])
    )


def review(settings: Settings, state: StateMachine, options=None) -> dict[str, str] | None:
    pool_path = Path(
        state.state.artifacts.get("candidate_pool", str(CANDIDATE_POOL))
    )
    if not pool_path.is_file():
        raise RuntimeError("candidate pool missing - run 'repoforge discover' first")
    pool = CandidatePool.model_validate_json(pool_path.read_text(encoding="utf-8"))

    approve = (getattr(options, "approve", "") or "").strip()
    if not approve:
        _print_pool(pool, settings)
        return None

    errors: list[str] = []
    ids = [i.strip() for i in approve.split(",") if i.strip()]
    if len(set(ids)) != len(ids):
        errors.append("--approve contains duplicate ids")
    if len(ids) != settings.num_tasks:
        errors.append(
            f"--approve needs exactly {settings.num_tasks} ids (NUM_TASKS), got {len(ids)}"
        )

    by_id = {c.id: c for c in pool.candidates}
    chosen: list[FeatureCandidate] = []
    for cid in ids:
        candidate = by_id.get(cid)
        if candidate is None:
            errors.append(f"unknown candidate id '{cid}'")
            continue
        if candidate.status is CandidateStatus.REJECTED:
            errors.append(
                f"'{cid}' was rejected: {candidate.rejection_reason or 'no reason recorded'}"
            )
            continue
        if candidate.novelty is NoveltyVerdict.EXISTS or not candidate.novelty_evidence:
            errors.append(f"'{cid}' lacks novelty evidence")
            continue
        chosen.append(candidate)

    if len(chosen) == settings.num_tasks:
        offenders = diversity.violates_threshold(
            chosen, settings.diversity_threshold
        )
        errors.extend(f"too similar: {o}" for o in offenders)

    if errors:
        raise RuntimeError("review rejected: " + "; ".join(errors))

    for candidate in chosen:
        candidate.status = CandidateStatus.APPROVED

    approved = ApprovedSpecs(
        repository=settings.repo_name,
        base_commit=pool.base_commit,
        diversity_threshold=settings.diversity_threshold,
        specs=chosen,
    )
    APPROVED_SPECS.parent.mkdir(parents=True, exist_ok=True)
    APPROVED_SPECS.write_text(approved.model_dump_json(indent=2), encoding="utf-8")
    # Persist approval status back onto the pool as the audit trail.
    pool_path.write_text(pool.model_dump_json(indent=2), encoding="utf-8")

    print(f"approved {len(chosen)} specs: {', '.join(c.id for c in chosen)}")
    return {"approved_specs": str(APPROVED_SPECS)}
