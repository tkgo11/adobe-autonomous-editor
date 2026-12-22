# Execution plans and recovery

Run a trusted local plan through the same job runtime used during initialization. Select the editor policy at initialization and use that value in the plan. Execution recursively applies the policy to operations, fallbacks, and verifiers. A plan must contain at least one action.

```bash
python runtime/execute_plan.py JOB/plans/edit.json --job-root JOB --skill-root .
```

Each mutating action requires a typed verifier. An engine's command exit, transport response, and output path are intermediate observations. The analysis, transcription, review, and QC engines have built-in acceptance checks that read fresh output evidence. Other engines require explicit `verify` probes. The planner selects postconditions that measure the intended editorial change. A project path assertion verifies the project path. A timeline change additionally needs assertions about the affected clips, their identities, and their time ranges.

Premiere operations on existing projects use an inspected `projectGuid`. The planner supplies an inspected `sequenceGuid` for sequence operations and an `itemSelector` from `listTimeline` for clip mutations. After Effects actions resolve writes against the job's managed root and can use `expectedProjectPath` to bind the active project.

This probe checks a JSON snapshot already created inside the job.

```json
{
  "engine": "artifact",
  "path": "qc/timeline.json",
  "format": "json",
  "assertions": [
    {"path": "/exists", "op": "eq", "value": true},
    {"path": "/data/clips", "op": "count", "value": 1},
    {"path": "/data/clips/0/id", "op": "eq", "value": "clip-a"},
    {"path": "/data/clips/0/end", "op": "approx", "value": 2.0, "tolerance": 0.001}
  ]
}
```

Assertions address fields with JSON Pointer. Supported operators are `eq`, `count`, `contains`, `gte`, `lte`, and `approx`. Artifact probes expose file existence and size, a SHA-256 digest on request, and parsed JSON for files up to 16 MiB. Compare native Premiere response fields under `/result` and After Effects inspection fields under `/actions`. Verification probes run without Premiere activation and may inspect native state with read-only operations. Nested verifier actions require assertions and run without their own fallback.

A fallback inherits the parent's acceptance criteria. A mutation can try another engine after confirmed non-dispatch, such as an unavailable executable. A transport timeout, rejected unconfirmed mutation, or failed postcondition stops execution with `UNKNOWN_OUTCOME`. Any fallback-specific verifier adds evidence to the inherited check.

Use `acceptance` for portable checks when candidates produce different editable project formats. With this field, the primary and every fallback must pass the common acceptance checks. Each candidate can add its own `verify` checks for its native project or engine-specific evidence. Plans with only `verify` inherit those checks on fallback as before.

FilmCraft and EffectCraft structured actions use `engine`, a catalog command ID in `op`, and an `args` object with `params` and the command's applicable job-local `project` or `checkpoint`. Query the `find_crafting_commands` MCP tool for the job's initialized catalogs and command schemas. The executor checks the trusted binary and its current catalog before dispatching a managed command. A command can appear in discovery before it has a locally audited execution contract. Supply a durable artifact check for each declared output and a native read-only inspection with assertions for the saved checkpoint. Legacy local argument lists require the explicit `--allow-crafting-argv` operator flag.

Use the `inspect_crafting` MCP tool for managed read-only commands on job-local checkpoints. Inspection and catalog tools both enforce the initialized editor policy. Write operations use the execution plan and its journal.

Run the Windows-compatible, opt-in dispatcher smoke with the state directory containing both official CLI installations.

```text
python tests/structured_crafting_smoke.py --state-dir PATH_TO_MACHINE_STATE
```

On Windows with FilmCraft CLI 0.21.1 and EffectCraft CLI 0.27.0, the smoke reopened both native checkpoints and checked their names and dimensions before confirming journaled resume. It also interrupted the executor after a real FilmCraft save and reconciled the checkpoint on restart. A separate run intentionally failed the reopened width assertion and verified that the alternate engine stayed undispatched across resume.

## Resume

The job's SQLite journal records mutation intent before dispatch and commits verified evidence immediately. A kernel-managed lock serializes executors for the same job. The default operation key identifies the plan path and action index. Supply a stable `idempotencyKey` when preparing resumable operations across plan moves. Reusing a key with a different action or editor policy fails before execution. Rerunning the same plan reads the journal and skips verified operations.

Set `reconcileOnResume: true` on a mutation with an exhaustive postcondition when recovery can safely establish the intended state from fresh inspection. The initial execution captures a measurable unsatisfied postcondition before dispatch. On resume, the executor can reconcile that unresolved operation when the same independent probe observes the expected state. An inconclusive observation leaves it blocked. Use sufficiently specific assertions to distinguish the intended edit from other changes to the same object.

The report at `logs/execution-report.json` records plan-level `EXECUTING`, `VERIFYING`, `FAILED`, `UNKNOWN_OUTCOME`, and `PLAN_VERIFIED` status. Deliverable quality, native editability, and creative acceptance remain separate production gates.

Actions with the `shell` engine require operator authorization through `--allow-shell` and a `crafting-first` job policy. Reports are JSON files under the job's `logs` directory. A resumed verification compares artifact hashes and the media, specification, and caption input hashes recorded by analysis or QC. A mismatch returns `STALE_EVIDENCE` without invoking the mutation again. Set `durable: false` for an intermediate artifact deliberately replaced by later operations, and supply independent durable verification for every deliverable.

Premiere export plans supply the exact job-scoped output path and a durable typed artifact check that refers to that file. The execution report distinguishes Premiere accepting the request from a new nonempty output file being observed. Technical media validation remains part of delivery acceptance.
