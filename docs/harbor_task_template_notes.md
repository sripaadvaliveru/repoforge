# Harbor 0.25.x template notes (verified against the installed package)

These are the facts observed from the **installed** `harbor==0.25.0` package — CLI help,
`harbor init` scaffold, `harbor task schema`, lint rules and package source. They replace
guesswork about the task format; any future change must be re-verified the same way.

Recorded: 2026-11-30 · Package: `harbor 0.25.0` (Python >= 3.12 required) · `harbor lint`
run against the sample task (now `reference_task/`, then `generated_tasks/task_01`).
The `harbor init` call below is the historical one that produced it; factory output
(`generated_tasks/task_01..05`) is built from templates instead of `harbor init`.

## 1. Scaffolding

```bash
harbor init repoforge/task_01 --task --description "..." -o generated_tasks
```

produces:

```
task_01/
├── .gitignore
├── README.md
├── instruction.md
├── task.toml
├── environment/Dockerfile
├── solution/solve.sh
└── tests/
    ├── Dockerfile      # only used when verifier.environment_mode = "separate"
    ├── test.sh
    └── test_outputs.py
```

> Windows note: `harbor init` crashed **after** writing all files with
> `UnicodeEncodeError: 'charmap' codec can't encode character '\u2713'` because rich writes
> to a cp1252 console. Set `PYTHONIOENCODING=utf-8` before invoking the Harbor CLI on
> Windows. The scaffold itself is produced correctly.

## 2. task.toml

- `harbor task schema` prints the JSON Schema of the task config; our copy is at
  `docs/harbor_task_schema.json` (top-level properties: `schema_version`, `artifacts`,
  `agent`, `environment`, `metadata`, `multi_step_reward_strategy`, `solution`, `source`,
  `steps`, `task`, `verifier`).
- `schema_version = "1.4"` is what 0.25.0 scaffolds.
- `[task]` is `PackageInfo`: `authors` is a list of **objects** (`{"name": ...}`), not
  strings. Passing `authors = ["RepoForge AI"]` fails `harbor lint` with
  `invalid-task-config`.
- `[metadata]` is a free-form object (`additionalProperties: true`) — this is where
  `base_commit`, `repository`, `license` and generator provenance go.
- `harbor lint` runs a rule set (`invalid-task-config`, `unknown-config-field`,
  `unpinned-image`, `shared-verifier`, `root-agent`, `verifier-network-download`, ...).

## 3. Verifier modes — the decisive detail

`resolve_task_verifier_mode()` (package source) falls back to **SHARED** when
`[verifier].environment_mode` is unset and no `[verifier.environment]` is present.
`harbor init` scaffolds `environment_mode = "separate"` plus `tests/Dockerfile`.

In **separate** mode a *fresh* container is built from the environment definition and only
`[artifacts]` are copied across (`trial.py::_run_separate_verifier` uploads artifacts,
nothing else). **The agent's modified source code never reaches the verifier**, so a code
editing task would score the same reward with and without the solution.

For SWE-style tasks where the verifier must test the code the agent changed, the correct
setting is:

```toml
[verifier]
environment_mode = "shared"
```

`tests/Dockerfile` is then unused and should be deleted. `harbor lint` reports one finding
for this (`shared-verifier` — advisory: "verifier shares the agent sandbox"). The
alternative lint-clean design (separate mode + `artifacts` exporting the worktree, with
`test.sh` copying it back into the container) is documented as a fallback in
`docs/architecture.md`; it is more complex and was not needed for validation.

## 4. Runtime contract

| Phase | Mechanism |
| --- | --- |
| `nop` agent | does nothing (`agents/nop.py`) |
| `oracle` agent | uploads `solution/` to `/solution` and executes `solution/solve.sh` |
| verifier | uploads `tests/` to `/tests`, runs `tests/test.sh`, stdout → `/logs/verifier/test-stdout.txt` |
| reward | `test.sh` must always (re)write `/logs/verifier/reward.txt` (a finite number). `reward.json` takes precedence if present. |
| CTRF | optional `--ctrf /logs/verifier/ctrf.json`; read by `harbor view`, not by the reward parser |

Execution is `(<script>) > <stdout>` — the working directory is the image `WORKDIR`, so
scripts should `cd` explicitly.

## 5. Version-specific warnings

- The public Harbor docs on the web describe newer versions than 0.25.x — use the
  installed CLI/schema as the authority (per the participant guide).
- `harbor run ... --no-delete` keeps the container for inspection; job output lands in
  `-o <dir>/<timestamp>/` with `result.json`, `job.log` and per-trial
  `verifier/{reward.txt,ctrf.json,feature_tests.log,regression_tests.log}`.
