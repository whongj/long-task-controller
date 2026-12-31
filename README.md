# Long Task Controller

A local controller for evidence-based progress, bounded execution and handover to an operator. This preview has two parts.

- **Loop reducer** accepts a fixed target and validated progress events. It checks evidence binding, detects repeated lack of progress and enforces handoff checkpoints. A result of `TARGET_MET` is an input to the operator's review.
- **Execution supervisor** reserves one local verification at a time, keeps a durable ledger, stops owned work at the deadline and exposes the state for human review. It has an offline fixture and a foreground-only Codex adapter.

## Run the offline walkthrough

Use macOS or Linux and Node.js 22.13 or newer. No package install, network, or credentials are needed. Use Python 3.9 or newer for the standalone Loop state tools. The legacy scripts require PowerShell 7.4 or newer.

From the repository root:

```sh
run_dir=$(mktemp -d)
node cli.mjs init "$run_dir/demo.db" test/demo-plan.json fixture
node cli.mjs authorize "$run_dir/demo.db" 1 1
node cli.mjs run "$run_dir/demo.db"
node cli.mjs status "$run_dir/demo.db"
```

The first command under supervision sleeps for two seconds. The one-second grant expires, the owned process is cancelled, and the receipt records `DEADLINE`. Read the latest state and sequence (the number of receipts) before making a decision. A background supervisor can also be stopped with `node cli.mjs stop "$run_dir/demo.db"` from another terminal.

```sh
node cli.mjs review "$run_dir/demo.db" 4 resume 'Verified the fixture process exited and made no changes'
node cli.mjs authorize "$run_dir/demo.db" 5 10
node cli.mjs run "$run_dir/demo.db"
node cli.mjs review "$run_dir/demo.db" 10 close 'Reviewed both synthetic fixture results'
node --test
```

The supervisor marks fixture results as `SYNTHETIC`. Run the standalone Loop tests
from the repository root using Python 3.9 or newer.

```sh
python3 -IBS test/loop_test.py
python3 -IBS test/migration_test.py -v
```

The first suite checks evidence, handoffs and stalls. The second exercises the
migration CLI, including a child process that exits between the state and report
writes. Both use temporary workspaces and the Python standard library. GitHub
Actions runs both suites and `node --test` on Linux and macOS. The legacy
PowerShell regression remains available in `test/loop.test.ps1`.

## Run the Loop reducer

Use the [Loop schemas](schemas/) and the [fixture](test/loop_test.py) to prepare a
workspace. Set `workspace` to its absolute path. Create
`governance/workflow-transitions.json` there with the allowed stages, for example
`{"stages":["Build"]}`. Trusted mode also requires an evidence index rooted in
that workspace. Set the path variables below to distinct files. Use fresh paths
for outputs and reports.

```sh
python3 -IBS loop/controller.py -Root "$workspace" -ControllerPath "$state" \
  -EventPath "$event" -OutputPath "$next" -ReportPath "$report"
```

Omit `-EventPath` to validate a state without appending an event. Check the
exit code first. A failed command can leave an earlier report intact. On
success, match the controller and event paths, loop ID, event ID and terminal
status to the request and output. For a new event, also check the last ledger
entry's ID, iteration and action. A terminal target still requires independent
review.

## Migrate a 1.1.1 state to 1.2.0

Keep the original state and its initialization snapshot. A loop with progress
requires the original unstarted snapshot. For an unstarted loop, omit
`-InitialControllerPath` and its value.

```sh
python3 -IBS loop/migrate.py -Root "$workspace" -ControllerPath "$legacy" \
  -InitialControllerPath "$initial" -OutputPath "$converted" -ReportPath "$migration_report"
```

Before continuing, verify a successful exit, a `PASS` report, and matching file
paths and SHA-256 digests for the source, snapshot and converted state. If the
state was saved but the report is missing, inspect the saved state and verify
its SHA-256 digest. Repeat the same command with
`--recover-output-sha256 "$verified_digest"`. Recovery checks that the inputs
reproduce the saved bytes exactly and writes only the missing report. Preserve
existing files on any conflict. To roll back, return to the untouched original.

## Operator decisions

| Flow | Example | Decision |
|---|---|---|
| HOTL (human supervises) | A pre-authorized local verification with a live deadline | The supported adapter may continue within the grant. The operator can inspect or stop it. |
| HOTL with review | Review all validated steps at the end of a batch | The operator checks evidence before closing the run. |
| HITL (human decides before execution) | A local candidate requiring separate judgment, scope change, deadline, unknown outcome, or safety signal | The supervisor pauses. The operator reviews the exact run and receipt sequence. |

A plan fixes the goal, workspace, ordered steps, permitted action types and acceptance text. A plan change starts a separate, intentionally reviewed run. A fresh grant requires a finite positive number of seconds and the current receipt sequence. A process that restarts after dispatch cannot silently repeat in-flight work. When an abandoned owner is gone, `review <db> <sequence> reconcile "<evidence>"` records an unknown outcome. Inspect the workspace and confirm the previous execution and its effects before using `resume`; then grant time again if the host supports unattended execution. A platform safety pause can be closed after review. Its restricted action is never automatically retried.

### Goal admission

Write the goal in your own words. A reader examines the intended result, authorized scope or stopping point, and observable acceptance. Record a short finding and exact supporting quote for each in the plan's `goalReview.checks` (`outcome`, `scope`, `acceptance`). One sentence may support several findings. Keep unresolved conflicts in `goalReview.blockers`; use an empty list only when they are resolved. See the [working fixture](test/demo-plan.json) for the machine representation. The user need not write this JSON.

Run `node cli.mjs check-goal --plan plan.json` to display the SHA-256 of the exact UTF-8 goal string and check the embedded review. For free-form text use `node cli.mjs check-goal goal.txt` and then `node cli.mjs check-goal goal.txt review.json`. Put that hash in `goalSha256` after reading the goal. Missing or stale reviews, unsupported quotes and unresolved issues return `BLOCKED` and a nonzero exit status. The reader judges meaning and consistency. The machine validates the evidence binding. A `READY` result leaves all existing action and authorization limits in force.

For goals that depend on existing project evidence, bind the files the review actually used. Set `goalReview.workspace` to the canonical absolute execution root and `goalReview.sources` to a list of objects with a workspace-relative `path` and the SHA-256 of the original file bytes in `sha256`. Self-contained goals need neither field. Text-mode checks use the current working directory, and plan checks use the plan's workspace. An in-workspace symlink may point to another file inside that same root. A change of workspace, changed file, missing source or link to a different root blocks dispatch. When an upstream criterion has legitimately changed, review it again and start a new run so earlier evidence remains attached to its original run.

Initialization, authorization and dispatch enforce admission. To attach a review to a prior ledger with a suitable unchanged goal, use `node cli.mjs admit-goal run.db <latest-receipt-sequence> review.json` while it is ready and has no outstanding grant. Prior receipts, in-flight recovery and the immutable plan are preserved. Resolve any outstanding execution or grant using the existing stop/review commands first. If the objective itself needs correction, preserve the old run and initialize a new one with the corrected plan.

## Host coverage

| Host | Allowed operation | Evidence |
|---|---|---|
| Offline fixture | Unattended with an explicit grant or foreground | Process-group cancellation and synthetic events, tested locally |
| Codex CLI | Foreground terminal `step <db> <timeout-seconds>` for an authorized local read-only check | Structured CLI events where available, followed by operator verification. Use `review ... accept "<evidence>"` only for a result you independently verified. Unknown or failed runs remain paused. |
| Codex desktop Goal | Observation and handoff through the operator's existing workflow | The CLI supervisor does not control desktop tasks. |

Run Codex only in trusted projects. The native read-only sandbox and approval policy govern host permissions. The plan's working directory sets the initial location and does not restrict all reads to that directory. The wrapper stops for observed structured policy signals and generic errors. Codex CLI versions and platform surfaces can expose different signals. An error, refusal, ambiguous result, or lack of independent evidence cannot drive automatic continuation. See [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive).

Process exit is separate from action outcome. Owned process groups provide bounded local cancellation, with limitations for escaped descendants, abrupt host loss and any previously issued external request. Treat the account running this tool and the local SQLite ledger as trusted operator resources. The digest detects accidental drift and does not defend against someone who can modify both the ledger and the program. See [design decisions](docs/decisions.md) and [security reporting](SECURITY.md).

For the sources behind the project and the changes we made, see [Sources and changes](docs/decisions.md#sources-and-changes). For what happens when Codex raises a safety concern and how to verify the stop behavior, see [Codex safety and operator response](SECURITY.md#codex-safety-and-operator-response).
