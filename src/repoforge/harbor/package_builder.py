"""Phase 6 - assemble a Harbor task package from a validated draft.

Every Harbor-required file comes from a template in ``templates/``; this
module only supplies placeholders from Settings, the TaskSpec, the approved
candidate and the baseline record. No task content lives in code.
"""

from __future__ import annotations

import json
import re
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from repoforge.config import BASELINE_RECORD, Settings, clone_dir
from repoforge.schemas import FeatureCandidate, TaskSpec

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

# Competition policy (not task content): the track every package is filed under.
HACKATHON = "Innodata AI Hackathon - Track 1"

# Words too generic to be useful as search keywords.
_STOPWORDS = {
    "for", "the", "and", "with", "that", "this", "from", "into", "can",
    "may", "new", "via", "all", "any", "use", "using", "when", "does",
}


def render(template_name: str, context: dict[str, str]) -> str:
    """Substitute ``{{PLACEHOLDER}}``s and fail on any that remain."""
    text = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
    for key, value in context.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = sorted(set(re.findall(r"\{\{[A-Z0-9_]+\}\}", text)))
    if leftover:
        raise RuntimeError(f"{template_name}: unresolved placeholders {leftover}")
    return text


def _toml_str(value: str) -> str:
    """Escape a value for a TOML basic string (no raw newlines/quotes)."""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _single_line(value: str) -> str:
    return " ".join(value.split())


def generator_version() -> str:
    try:
        return version("repoforge")
    except PackageNotFoundError:
        return "dev"


def baseline_record() -> dict:
    if BASELINE_RECORD.is_file():
        try:
            return json.loads(BASELINE_RECORD.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def image_python_tag(settings: Settings, baseline: dict) -> str:
    """Major.minor of the Python the baseline suite actually ran under.

    Derived from the recorded container baseline so the image cannot drift
    from the evidence; falls back to PYTHON_VERSION when no record exists.
    """
    container = str(baseline.get("tooling", {}).get("baseline_python_container", ""))
    match = re.match(r"(\d+\.\d+)", container)
    return match.group(1) if match else settings.python_version


def _test_runner(settings: Settings, baseline: dict) -> str:
    recorded = str(baseline.get("test_runner", "")).strip()
    if recorded:
        return recorded
    return "pytest" if "pytest" in settings.test_cmd else "unknown"


def _license(settings: Settings) -> str:
    """SPDX id from the target repo's pyproject (PEP 639 string or PEP 621 table)."""
    pyproject = clone_dir(settings) / "pyproject.toml"
    if not pyproject.is_file():
        return ""
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    lic = data.get("project", {}).get("license")
    if isinstance(lic, str):
        return lic
    if isinstance(lic, dict):
        return str(lic.get("text", ""))
    return ""


def keywords_for(candidate: FeatureCandidate, settings: Settings) -> list[str]:
    """Search keywords: repo name + title words + api tokens (all runtime data)."""
    words: list[str] = []

    def add(token: str) -> None:
        token = token.lower()
        if len(token) >= 3 and token not in _STOPWORDS and token not in words:
            words.append(token)

    add(settings.repo_name.rsplit("/", 1)[-1])
    for token in re.findall(r"[A-Za-z0-9_]+", candidate.title):
        add(token)
    for api in candidate.api_surface[:4]:
        add(api.split("_")[0])
    return words[:8]


def _context(
    spec: TaskSpec,
    candidate: FeatureCandidate,
    settings: Settings,
    *,
    test_dir: str,
    baseline: dict,
    f2p_count: int | None = None,
    p2p_count: int | None = None,
) -> dict[str, str]:
    feature_basename = Path(spec.feature_tests[0]).name
    patch_file = Path(spec.solution_patch).name
    feature_relative = f"{test_dir}/{feature_basename}"
    context = {
        "TASK_ID": spec.id,
        "TASK_NAME": f"repoforge/{spec.id}",
        "TITLE": _single_line(spec.title),
        "DESCRIPTION": _toml_str(candidate.summary),
        "KEYWORDS": ", ".join(f'"{w}"' for w in keywords_for(candidate, settings)),
        "REPOSITORY": settings.repo_name,
        "REPOSITORY_URL": settings.repo_url,
        "BASE_COMMIT": spec.base_commit,
        "REPO_TAG": settings.repo_tag,
        "LANGUAGE": settings.language,
        "TEST_RUNNER": _test_runner(settings, baseline),
        "LICENSE": _license(settings),
        "HACKATHON": HACKATHON,
        "GENERATOR": f"RepoForge AI {generator_version()}",
        "FEATURE_TEST_FILE": feature_relative,
        "FEATURE_BASENAME": feature_basename,
        "FEATURE_RELATIVE": feature_relative,
        "PATCH_FILE": patch_file,
        "PYTHON_IMAGE_TAG": image_python_tag(settings, baseline),
        "APT_PACKAGES": settings.apt_packages,
        "PIP_PACKAGES": settings.pip_packages,
        "NOP_REWARD": str(settings.expected_nop_reward),
        "ORACLE_REWARD": str(settings.expected_oracle_reward),
    }
    if f2p_count is not None:
        context["F2P_COUNT"] = str(f2p_count)
    if p2p_count is not None:
        context["P2P_COUNT"] = str(p2p_count)
    return context


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def build_package(
    spec: TaskSpec,
    candidate: FeatureCandidate,
    settings: Settings,
    *,
    test_dir: str = "tests",
    baseline: dict | None = None,
) -> Path:
    """Render Dockerfile/task.toml/test.sh/solve.sh/.gitignore into the task dir.

    ``instruction.md``, the patch and the feature test were already written by
    Phase 5 and are left untouched.
    """
    task_dir = Path(spec.task_dir)
    if not (task_dir / "instruction.md").is_file():
        raise RuntimeError(f"{spec.id}: instruction.md missing - run 'repoforge generate' first")
    if not Path(spec.solution_patch).is_file():
        raise RuntimeError(f"{spec.id}: solution patch missing at {spec.solution_patch}")

    baseline = baseline if baseline is not None else baseline_record()
    ctx = _context(spec, candidate, settings, test_dir=test_dir, baseline=baseline)

    _write(task_dir / "environment" / "Dockerfile", render("Dockerfile.tmpl", ctx))
    _write(task_dir / "task.toml", render("task.toml.tmpl", ctx))
    _write(task_dir / "tests" / "test.sh", render("test.sh.tmpl", ctx))
    _write(task_dir / "solution" / "solve.sh", render("solve.sh.tmpl", ctx))
    _write(task_dir / ".gitignore", render("gitignore.tmpl", ctx))
    return task_dir


def write_readme(
    spec: TaskSpec,
    candidate: FeatureCandidate,
    settings: Settings,
    *,
    test_dir: str = "tests",
    f2p_count: int,
    p2p_count: int,
    baseline: dict | None = None,
) -> Path:
    """README carries the manifest counts, so it is rendered after Phase 6's
    in-image collection."""
    baseline = baseline if baseline is not None else baseline_record()
    ctx = _context(
        spec,
        candidate,
        settings,
        test_dir=test_dir,
        baseline=baseline,
        f2p_count=f2p_count,
        p2p_count=p2p_count,
    )
    path = Path(spec.task_dir) / "README.md"
    _write(path, render("README.tmpl", ctx))
    return path
