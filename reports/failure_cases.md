# Failure cases and fixes (Phases 0, 1 + 6)

Every issue below was found by running the real tooling, not by inspection. Each one would
have invalidated the submission if discovered at the end instead of now.

## 1. Harbor 0.25.x cannot be installed on Python 3.11

**Symptom:** `pip install "harbor==0.25.*"` → `ERROR: Could not find a version that
satisfies the requirement harbor==0.25.*`. All 0.25.x builds require `Requires-Python
>=3.12`; the host only had Python 3.11.9.

**Fix:** `uv python install 3.12` and build the factory venv with 3.12
(`uv venv --python 3.12 .venv`). The target repository still runs on its own 3.11 venv,
matching `requires-python = ">=3.11"`.

## 2. Harbor CLI crashes on Windows cp1252 consoles

**Symptom:** `harbor init` raised `UnicodeEncodeError: 'charmap' codec can't encode
character '\u2713'` from rich's `legacy_windows_render` — *after* writing the scaffold.

**Fix:** `PYTHONIOENCODING=utf-8` before every Harbor CLI invocation on Windows. Recorded
in `docs/harbor_task_template_notes.md`.

## 3. Reference patch written as UTF-16

**Symptom:** `git diff > patch` under Windows PowerShell writes UTF-16, so
`git apply --check` failed with `error: No valid patches in input`.

**Fix:** use git's own `git diff --output=<file>`. Verified afterwards with
`git apply --check` against the pristine checkout (applies cleanly, tree stays clean).

## 4. Parametrized test ids are platform-specific (first NOP run)

**Symptom:** NOP reported reward 0.0, but `regression_tests.log` showed
`ERROR: not found: ...test_detect_program_name[\\foo\\bar\\example.py-None-example.py]`
followed by `collected 2456 items / no tests ran`.

**Cause:** the id comes from `str(pathlib.Path("/foo/bar/example.py"))`, which renders
with `\` on Windows and `/` on Linux. The manifest was collected on Windows, so 3 of 2459
ids could not resolve in the Linux container. A single collection error aborts the whole
pytest session (exit 4), so *nothing* ran — the 0.0 reward was correct by accident, not by
test evidence.

**Fix:** regenerated `pass_to_pass.json` from `pytest --collect-only -q` **inside the task
image**, and recorded the platform diff in `reports/collect_baseline.txt` vs
`reports/collect_linux.txt` (exactly 3 differing ids). Re-ran NOP: reward 0.0 with
`11 failed` on feature tests and `2434 passed, 24 skipped, 1 xfailed` on regression tests.

**Lesson:** manifests must be produced on the platform that executes them. The first NOP
job directory is kept on purpose as evidence of the failed attempt.

## 5. Missing `less` broke 24 baseline tests in the container

**Symptom:** running the full suite inside `python:3.12-slim` gave
`24 failed, 2410 passed` — all failures in `tests/test_utils/test_echo_via_pager.py`
(`PAGER=less` cases). The tests skip on Windows, so the host baseline never exposed this.

**Fix:** install `less` in `environment/Dockerfile`. Container baseline is now
`2434 passed, 24 skipped, 1 xfailed`, 0 failures.

**Lesson:** the baseline must be re-established *inside* the task environment; a host
baseline is not sufficient evidence.

## 6. Bugs in the draft feature tests (caught before packaging)

Two of the 11 feature tests were wrong, not the implementation: an alias-collision test
that asserted the wrong command won, and a test constructing `click.Command(...)` without
a callback (nothing to print). Fixed in `tests/test_feature_aliases.py` before the
manifests were generated; the corrected file was then re-verified to fail 11/11 on base
and pass 11/11 with the reference patch.

## 7. CRLF patch on the LF image (`git apply` fails in solve.sh)

The Phase 6 end-to-end smoke scored Oracle 0.0: `git apply` reported
`patch does not apply` even though the same diff applied on the host. Cause:
the patch file had been written with Python's default Windows text mode
(CRLF line endings), while the Linux task image checks the repository out as
LF (`core.autocrlf=true` on the factory host converts the *worktree*, but a
patch file's raw bytes are compared as-is inside the image). The factory
already writes every task file with `newline="\n"` (`generator._write`,
`package_builder._write`), git-produced diffs (`git diff --output=`) are LF
by construction, and `strip_code_fences` now normalizes CRLF to LF for model
output. Lesson: task files must be byte-LF regardless of the host OS.

## Resource notes

- Docker Desktop was not running at the start (`com.docker.service` stopped) — start it
  before any validation run.
- Full NOP/Oracle cycles take ~1 minute each once the image is cached (first build ≈ 3
  minutes).
