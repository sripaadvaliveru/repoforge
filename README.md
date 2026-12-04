# RepoForge AI — Autonomous Software Engineering Task Factory

Python pipeline that turns one pinned open-source repository into validated Harbor 0.25.x
feature-development tasks (Innodata AI Hackathon, Track 1).

## About

Writing a high-quality software-engineering benchmark task by hand takes a
day or more: invent a feature that doesn't exist yet, implement it, write
tests that fail before and pass after, prove the old behaviour survived, and
package everything so an automated evaluator can score it. RepoForge AI
automates that loop end to end.

Given **one** pinned repository (here: `pallets/click` @ `8.5.1`), the
factory proposes *genuinely new* feature candidates, screens them with
novelty and diversity gates, has a **human approve exactly five**, and turns
each into a complete Harbor task package: an `instruction.md` (the only file
the evaluated agent ever sees), a reference solution patch, feature tests
verified to fail on the base commit and pass with the solution, and
regression protection for everything that already worked.

Three principles shape the design:

- **Nothing is hardcoded.** No feature lists, test cases or task text live in
  the source code — every task is generated per-repository at runtime from
  `.env` inputs, and the tests are derived from that task's own instruction.
- **A human is always in the loop.** The pipeline stops at the approval gate;
  a person picks the five features before any task is built.
- **Every claim is falsifiable.** Nothing is "trusted": tasks must score
  **NOP 0.0** (agent does nothing → fail) and **Oracle 1.0** (reference
  solution → pass) through real `harbor run` executions, quality is gated by
  a weighted score, and reference solutions are mutation-tested to prove the
  feature tests actually detect broken implementations.

Two audiences interact with the project differently: **builders** drive the
CLI (`repoforge doctor` → … → `repoforge report`), while **evaluators** never
need RepoForge at all — they take a generated task folder and run
`harbor run -p generated_tasks/task_0X -a <agent>`. Humans read the results
in `reports/submission.md`.

**Current status — Phases 0–7 built, live run in progress:** foundation
frozen, the reference task passes the full NOP/Oracle matrix, and the factory
core, repository analyzer, feature discovery, task generator, Harbor
packager/validator and the Phase 7 reporter (mutation testing, weighted
quality scoring, metrics, submission docs) are implemented with **132 unit
tests** (git-worktree gates, in-image manifest collection, an end-to-end NOP
0.0 / Oracle 1.0 smoke through real Harbor, and mutation scoring on a
synthetic repo). The Phase 4 live run is **complete**: a 15-candidate pool
novelty/diversity-screened, five features human-approved. Phase 5 generation
is **running now** against a free-tier model gateway, with prompt-size
budgets tuned to its limits (`GEN_MAX_*` in `.env`) and a self-healing edit
gate that quotes the real source back to the model whenever it misquotes a
snippet.

## Repository and base commit (frozen)

| Field | Value |
| --- | --- |
| Target repository | `pallets/click` (one of the three permitted repos) |
| Base commit | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` |
| Release tag | `8.5.1` |
| Language / runner | Python / pytest |
| Baseline | host: `2350 passed, 108 skipped, 1 xfailed` · task image: `2434 passed, 24 skipped, 1 xfailed` |
| Harbor | `0.25.0` (mandatory `0.25.*`) |
| Factory language | Python 3.12 |

Every generated task must start from that exact commit.

## Prerequisites

- Docker Desktop running (`docker info` succeeds)
- `git`
- [uv](https://docs.astral.sh/uv/) (or any Python 3.12 interpreter)
- Model API key (needed from Phase 4 discovery onward; see `.env.example`)

## Setup

```powershell
copy .env.example .env      # then fill in your API keys; .env is gitignored
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt   # harbor==0.25.*
uv pip install --python .venv\Scripts\python.exe -e .                  # repoforge CLI
.venv\Scripts\harbor.exe --version                                     # 0.25.0
.venv\Scripts\repoforge.exe doctor                                     # 10/10 checks

# target repository + baseline
git clone https://github.com/pallets/click.git vendor/click
git -C vendor\click checkout 8.5.1
git -C vendor\click rev-parse HEAD          # cf19179e8e2fd54c601378cec9e0d21bb12b6fb1
uv venv --python 3.11 vendor\.click-venv
uv pip install --python vendor\.click-venv\Scripts\python.exe -e vendor/click pytest==8.4.1 pytest-json-ctrf==0.3.5
Set-Location vendor\click; python -m pytest -q; Set-Location ..\..
```

On Windows set `PYTHONIOENCODING=utf-8` before running the Harbor CLI (see
`reports/failure_cases.md`).

## Validating the reference task

`reference_task/` is the hand-built Phase 1 sample (formerly
`generated_tasks/task_01`; that name now belongs to factory output).

```powershell
$env:PYTHONIOENCODING="utf-8"
.venv\Scripts\harbor.exe run -p reference_task -a nop     -k 1 -o reports\task_01\nop     --no-delete -y
.venv\Scripts\harbor.exe run -p reference_task -a oracle  -k 1 -o reports\task_01\oracle  --no-delete -y
```

Expected and observed (2026-11-30):

| Run | Feature tests | Regression tests | Reward |
| --- | --- | --- | --- |
| `nop` | 11 failed (as required) | 2434 passed, 24 skipped, 1 xfailed | **0.0** |
| `oracle` | 11 passed | 2434 passed, 24 skipped, 1 xfailed | **1.0** |

Evidence: `reports/validation_summary.json`, `reports/task_01/<nop|oracle>/<timestamp>/`.
Failures found and fixed along the way: `reports/failure_cases.md`.

Task package contract: `tests/fail_to_pass.json` (11 feature tests),
`tests/pass_to_pass.json` (2459 baseline tests), `tests/test.sh` (reward = 1 only when
both suites pass).

## CLI

```powershell
repoforge doctor    # verify tools, .env, clone pin, baseline, LLM access
repoforge status    # current pipeline stage, artifacts, next command
repoforge analyze   # Phase 3  -> stage "analyzed"
repoforge discover  # Phase 4  -> stage "discovered"
repoforge review    # Phase 4  -> stage "reviewed"   (novelty/diversity + approval)
repoforge generate  # Phase 5  -> stage "generated"
repoforge validate  # Phase 6  -> stage "validated"  (NOP 0.0 / Oracle 1.0 gate)
repoforge report    # Phase 7  -> stage "reported"
repoforge run-all   # runs every pending stage in order, stops on first failure
```

State lives in `data/pipeline_state.json`: stages advance one step at a time,
redoing an earlier stage marks everything after it stale (it must be produced
again), so no run can silently reuse outdated artifacts. Stage modules are
imported lazily — until their phase lands the CLI says so (exit 2) instead of
pretending to succeed. `python -m repoforge ...` works too.

The factory's own tests: `python -m pytest` (132 tests).

## Layout

```
src/repoforge/        factory package: config, schemas, state machine, llm client,
                      cli + stage modules: analyzer/, discovery/ (Phases 3-4),
                      generator/, harbor/, quality/, reporting/ (Phases 5-7)
tests/                factory unit tests
reference_task/       hand-built Phase 1 sample (formerly generated_tasks/task_01)
generated_tasks/      factory output: task_01..task_05 (from Phase 5 onward)
  task_0X/
    instruction.md    the only file the evaluated agent sees
    task.toml         metadata incl. base_commit (schema_version 1.4)
    environment/      Dockerfile: repo at the base commit
    solution/         solve.sh + reference patch (oracle)
    tests/            test.sh, feature tests, fail_to_pass.json, pass_to_pass.json
data/                 repository_baseline.json, knowledge_base.json,
                      candidate_pool.json, approved_specs.json, pipeline_state.json
docs/                 harbor_task_template_notes.md, harbor_task_schema.json
reports/              baseline + container logs, validation summaries, failure cases
vendor/               local clones/venvs (git-ignored)
```

## Verified Harbor facts (do not re-derive)

Read `docs/harbor_task_template_notes.md` before touching packaging. Key points:

- `harbor task schema` output is checked in as `docs/harbor_task_schema.json`;
  `[task].authors` are objects, `[metadata]` is free-form.
- `environment_mode = "separate"` builds a **fresh** container and transfers only
  `artifacts` — the agent's edits would never reach the verifier, so code-editing tasks
  must use `"shared"` (one advisory lint finding, documented).
- `nop` does nothing; `oracle` runs `solution/solve.sh`; the verifier runs `tests/test.sh`
  and reads `/logs/verifier/reward.txt`.

## Roadmap

1. ✅ Phase 0 — foundation: tooling, pinned commit, baseline evidence
2. ✅ Phase 1 — one manual Harbor task, NOP 0.0 / Oracle 1.0 (now `reference_task/`)
3. ✅ Phase 2 — factory core: schemas, stage machine, LLM client, CLI
4. ✅ Phase 3 — repository analyzer → `data/knowledge_base.json`
5. ✅ Phase 4 — discovery live run complete: 15-candidate pool screened by the
   novelty/diversity gates, five features human-approved (`data/approved_specs.json`)
6. 🔄 Phase 5 — generator live run in progress (free-tier gateway: prompt-size
   budgets tuned, self-healing edit gate quotes real source back on misquotes;
   `task_01` generated, remaining tasks in flight)
7. ✅ Phase 6 — Harbor packager/validator built + proven end-to-end
   (NOP 0.0 / Oracle 1.0 through real Harbor); first run on generated tasks
   follows generation
8. ⏳ Phase 7 — quality scoring, mutation testing, metrics, submission docs
   built + tested; live report runs after validation
