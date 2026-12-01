"""Git analysis: pin verification, cleanliness, remote, tag resolution.

The knowledge base must prove it describes the *pinned* base commit - an
analyzer running against a drifted clone would silently poison every later
stage, so mismatches raise instead of warning.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from repoforge.config import Settings
from repoforge.schemas import GitInfo


def git(clone: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(clone),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {clone}: {(proc.stderr or proc.stdout).strip()}"
        )
    return (proc.stdout or "").strip()


def resolve_commit(clone: Path, settings: Settings) -> str:
    """Return the commit the clone must be on, verifying HEAD matches it.

    BASE_COMMIT from ``.env`` wins; when only REPO_TAG is set the tag is
    resolved to a hash here (the only place a tag may be expanded).
    """
    head = git(clone, "rev-parse", "HEAD")
    requested = settings.base_commit
    if not requested:
        if not settings.repo_tag:
            raise RuntimeError("neither BASE_COMMIT nor REPO_TAG is configured")
        requested = git(clone, "rev-parse", f"refs/tags/{settings.repo_tag}^{{commit}}")
    if head != requested:
        raise RuntimeError(
            f"clone HEAD {head} is not the pinned commit {requested}; "
            f"run: git -C {clone} checkout {requested}"
        )
    return head


def analyze_git(clone: Path, settings: Settings) -> GitInfo:
    commit = resolve_commit(clone, settings)
    porcelain = git(clone, "status", "--porcelain")
    remote = git(clone, "config", "--get", "remote.origin.url", check=False)
    tag = git(clone, "describe", "--tags", "--exact-match", check=False)

    notes: list[str] = []
    if settings.repo_url.rstrip(".git") not in remote.replace(".git", ""):
        notes.append(f"remote origin {remote!r} differs from REPO_URL {settings.repo_url!r}")

    return GitInfo(
        commit=commit,
        requested_commit=settings.base_commit,
        head_matches_pinned=True,  # resolve_commit raised otherwise
        working_tree_clean=not porcelain,
        remote_url=remote,
        tag=tag if tag and "fatal" not in tag else "",
        notes=notes,
    )
