# repoforge/task_01

Add alternative subcommand names (aliases) for `click` groups.

| Field | Value |
| --- | --- |
| Repository | pallets/click |
| Base commit | `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` (tag `8.5.1`) |
| Language / runner | Python / pytest |
| Harbor | 0.25.x (`schema_version = "1.4"`) |
| Verifier mode | `shared` (tests must run against the code the agent modified) |

## Files

```
task_01/
├── instruction.md          # only file visible to the evaluated coding agent
├── task.toml               # metadata incl. base_commit
├── environment/Dockerfile  # builds Click at the base commit
├── solution/
│   ├── solve.sh            # applies the reference implementation (oracle)
│   └── subcommand_aliases.patch
└── tests/
    ├── test.sh                     # verifier entry point, writes reward.txt
    ├── test_feature_aliases.py     # new feature tests (fail_to_pass)
    ├── fail_to_pass.json           # 11 feature test node ids
    └── pass_to_pass.json           # 2459 pre-existing regression node ids
```

## Validation contract

`tests/test.sh` runs two suites and writes a single reward:

1. `fail_to_pass.json` — the 11 feature tests. They fail on the untouched base commit and
   pass only with the reference implementation.
2. `pass_to_pass.json` — the 2459 pre-existing tests collected from the baseline checkout
   (2350 passed, 108 skipped, 1 xfailed at the base commit).

Reward `1.0` requires **both** runs to exit 0; otherwise the reward is `0.0`.

Expected results:

```bash
harbor run -p generated_tasks/task_01 -a nop    -k 1 -o <out_dir> --no-delete -y   # 0.0
harbor run -p generated_tasks/task_01 -a oracle -k 1 -o <out_dir> --no-delete -y   # 1.0
```

Logs land in `/logs/verifier/` inside the environment and are copied back into the job
directory: `feature_tests.log`, `regression_tests.log`, `ctrf.json`, `reward.txt`.
