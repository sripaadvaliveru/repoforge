"""Novelty checker: does the proposed feature already exist?

Two tiers, cheapest first:

1. Local probe - definitions from the knowledge base plus word-boundary
   searches over the actual source and documentation text. A name that is
   *defined* means the feature exists; a name that is only *mentioned* leaves
   the question open; no hits at all means the feature is absent.
2. Batched LLM probe - only for the (usually few) candidates the local probe
   could not decide, quoting the exact evidence lines so the judgement is made
   on repository facts, not model memory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from repoforge.llm import LLMClient, LLMError
from repoforge.schemas import FeatureCandidate, NoveltyVerdict, RepoAnalysis

# Generic API vocabulary that says nothing about whether a feature exists.
_STOPWORDS = {
    "click",
    "cli",
    "command",
    "commands",
    "group",
    "groups",
    "option",
    "options",
    "argument",
    "arguments",
    "context",
    "parameter",
    "parameters",
    "decorator",
    "function",
    "class",
    "method",
    "value",
    "values",
    "name",
    "names",
    "data",
    "type",
    "types",
    "help",
    "version",
    "parser",
    "runner",
    "output",
    "format",
    "formats",
}

_MIN_TOKEN_LEN = 4
_EXCERPT_SPAN = 1
_MAX_EXCERPT_FILES = 40


def probe_tokens(candidate: FeatureCandidate) -> list[str]:
    """Identifiers a candidate's api_surface claims to introduce."""
    identifiers: list[str] = []
    for entry in candidate.api_surface:
        identifiers.extend(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", entry))
    if not identifiers:
        identifiers = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", candidate.title)

    unique: list[str] = []
    seen: set[str] = set()
    for ident in identifiers:
        lowered = ident.lower()
        if lowered in _STOPWORDS or lowered in seen:
            continue
        seen.add(lowered)
        unique.append(ident)
    return unique


def _definition_hits(tokens: list[str], definitions: list[str]) -> list[str]:
    lower_defs = [d.lower() for d in definitions]
    hits: list[str] = []
    for token in tokens:
        t = token.lower()
        for d in lower_defs:
            if d == t or d.endswith("." + t) or d.endswith("_" + t):
                hits.append(token)
                break
    return hits


def _text_hits(
    tokens: list[str], texts: list[tuple[str, str]]
) -> list[tuple[str, str, str]]:
    """Returns (token, file, excerpt) for every token mentioned anywhere."""
    found: list[tuple[str, str, str]] = []
    for token in tokens:
        pattern = re.compile(rf"\b{re.escape(token)}\b", re.IGNORECASE)
        for rel, text in texts:
            match = pattern.search(text)
            if match:
                line_no = text.count("\n", 0, match.start())
                lines = text.splitlines()
                start = max(0, line_no - _EXCERPT_SPAN)
                excerpt = " / ".join(
                    ln.strip() for ln in lines[start : line_no + _EXCERPT_SPAN + 1] if ln.strip()
                )
                found.append((token, rel, excerpt[:300]))
                break  # first file is enough evidence
    return found


def _read_texts(root: Path, rel_files: list[str]) -> list[tuple[str, str]]:
    texts: list[tuple[str, str]] = []
    for rel in rel_files[:_MAX_EXCERPT_FILES]:
        path = root / rel
        try:
            texts.append((rel, path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return texts


def local_probe(
    candidate: FeatureCandidate, kb: RepoAnalysis, root: Path
) -> tuple[NoveltyVerdict, str, list[dict[str, str]]]:
    """Tier 1. Returns (verdict, evidence, unclear_items_for_llm)."""
    tokens = probe_tokens(candidate)
    if not tokens:
        return (
            NoveltyVerdict.UNCLEAR,
            "candidate declares no probeable identifiers",
            [_item(candidate, "no identifiers to probe")],
        )

    defined = _definition_hits(tokens, kb.definitions)
    if defined:
        return (
            NoveltyVerdict.EXISTS,
            f"already defined in source: {', '.join(sorted(set(defined)))}",
            [],
        )

    source_files = (
        [m.path for m in kb.modules] + kb.docs_files + kb.test_inventory.files
    )
    texts = _read_texts(root, source_files)
    mentioned = _text_hits(tokens, texts)
    if mentioned:
        evidence = "; ".join(f"{t} in {f}" for t, f, _ in mentioned)
        return (
            NoveltyVerdict.UNCLEAR,
            f"mentioned but not defined: {evidence}",
            [
                _item(
                    candidate,
                    "\n".join(f"{f}: {e}" for _, f, e in mentioned),
                )
            ],
        )

    return (
        NoveltyVerdict.ABSENT,
        f"no definition or mention of {', '.join(tokens)} in source or docs",
        [],
    )


def _item(candidate: FeatureCandidate, evidence: str) -> dict[str, str]:
    return {
        "id": candidate.id,
        "title": candidate.title,
        "summary": candidate.summary,
        "api_surface": json.dumps(candidate.api_surface, ensure_ascii=False),
        "evidence": evidence,
    }


def llm_probe(
    unclear_items: list[dict[str, str]],
    client: LLMClient,
    kb: RepoAnalysis,
) -> dict[str, tuple[bool, str]]:
    """Tier 2. One batched call; returns {id: (exists, evidence)}."""
    from repoforge.discovery.prompts import novelty_probe_messages

    if not unclear_items:
        return {}
    try:
        answer = client.chat_json(
            "novelty-probe", novelty_probe_messages(unclear_items)
        )
    except LLMError as e:
        # Fail closed: a candidate whose novelty cannot be verified must not
        # slip through the human gate as "absent".
        return {item["id"]: (True, f"novelty probe failed: {e}") for item in unclear_items}

    if not isinstance(answer, dict):
        return {item["id"]: (True, "novelty probe returned non-object") for item in unclear_items}

    results: dict[str, tuple[bool, str]] = {}
    for item in unclear_items:
        row = answer.get(item["id"])
        if not isinstance(row, dict):
            results[item["id"]] = (True, "novelty probe omitted this candidate")
            continue
        results[item["id"]] = (
            bool(row.get("exists", True)),
            str(row.get("evidence", "")),
        )
    return results
