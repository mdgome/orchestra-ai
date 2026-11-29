# Cancellation, Streaming and Completion

> 한국어: [11-task-lifecycle_ko.md](11-task-lifecycle_ko.md)

> This flow is organized based on the current implementation code. Behavior that has not been confirmed in code or has not been verified is distinguished as a current implementation limitation.

The three diagrams in this document (Cancellation, Event Streaming, Completion) are independent of each other, with no connecting lines between the diagrams. Each can be read separately.

## Cancellation

`POST /tasks/{id}/cancellation-requests` only records `tasks.cancel_requested_at` and returns 202. It does not directly change the state to CANCELLED. The actual transition is performed after CLI termination is confirmed. The diagram below shows the two paths after a cancellation request (an active Run, no active Run) and the outcome of the termination check; the central classes are `WorkflowService._finalize_cancel` and `Runner._cancel_idle_tasks`.

```mermaid
flowchart TD
    subgraph REQUEST["Cancellation Request"]
        direction TB
        A["POST cancellation-requests"] --> B["Stores only cancel_requested_at - 202"]
        B --> C{"Task state"}
    end

    subgraph RUNNING["Active Run Path"]
        direction TB
        D["StepRunner's watcher or _preconditions detects cancellation and provider.cancel"]
        D --> E["WorkflowService._finalize_cancel"]
    end

    subgraph IDLE["Idle or WAITING_APPROVAL Path"]
        direction TB
        I["Runner._cancel_idle_tasks - every loop iteration, independent of execution slots"] --> J{"No active Run and no unterminated Execution?"}
    end

    subgraph CONFIRM["Termination Check"]
        direction TB
        F{"No unterminated Execution - termination confirmed?"}
    end

    subgraph RESULT["CANCELLED or Recovery"]
        direction TB
        G["Step CANCELLED and Task CANCELLED and Session CLOSED and Lease returned"]
        H["RECOVERY Gate - does not transition to CANCELLED"]
        K["Pending request DONE and Session CLOSED and Step CANCELLED and Task CANCELLED - Project write lock released in the same transaction"]
        L["No cancellation on this path - termination not yet proven"]
    end

    C -->|"CLI running"| D
    C -->|"WAITING_APPROVAL or no active Run"| I
    E --> F
    F -->|"Yes"| G
    F -->|"No"| H
    J -->|"Yes"| K
    J -->|"No"| L
```

- If cancellation occurs while waiting for Approval, the transition completes once it is confirmed there is no active Run and no unterminated Execution.
- If termination is uncertain, the flow moves not to CANCELLED but to the RECOVERY Gate ([09](09-recovery.md)).
- `_cancel_idle_tasks` runs inside `Runner.recover` at Runner startup and on every loop iteration. It runs even when execution slots are full, so cancellation of a Task holding the write lock in `WAITING_APPROVAL` is not starved.

## Terminal Transitions and Project Write Lock Cleanup

All terminal transitions of a Task (`COMPLETED`, `FAILED`, `CANCELLED`) pass through a single point, `state_service.change_task_state`, and for project Tasks, `project_terminal.release_on_terminal` performs Project cleanup within the same transaction (lock release + write baseline cleanup + `write_epoch` increment + `workspace_state` recording). This transaction does not include `DONE` processing of the ExecutionRequest (`Runner.process` handles it in a separate transaction, and any omission is cleaned up by startup recovery). This function is the sole owner of terminal cleanup, and `ProjectLockService` has no general release (only `reconcile`, which is reconcile-only).

Project Task terminal call sites (failure termination `_fail`, cancellation `_finalize_cancel`, `max_replans`/iteration limits, COMPLETED, RECOVERY abort/rejection, idle/parked cancellation) all pass through `TaskFinalizer.finalize_task_with_proof` or a step-completion wrapper that uses the same retry rules (`WorkflowService._complete_succeeded`, `HumanGateService.decide`).

```mermaid
flowchart TD
    subgraph MEASURE["1. Outside the Transaction"]
        direction TB
        A["ProjectLockService.measure_for_task - reads owner and write_epoch and measures Workspace fingerprint"] --> P["FingerprintProof"]
    end

    subgraph TXN["2. Short Transaction - No Measurement"]
        direction TB
        B["Lock Task row then lock Project row"] --> C["change_task_state - terminal transition"]
        C --> D["project_terminal.release_on_terminal - verifies owner and write_epoch match the proof"]
        D --> E{"Proof valid?"}
        E -->|"Yes"| F["Lock released and write baseline cleaned up - records CLEAN or DIRTY_UNRESOLVED - lease and request reflected - commit"]
    end

    subgraph RETRY["3. Retry"]
        direction TB
        R1["FingerprintProofStale - roll back the entire transaction"] --> R2{"More than 3 times?"}
        R2 -->|"No"| A
        R2 -->|"Yes"| U["UNMEASURED termination - single transaction: Task terminal + if owner, DIRTY_UNRESOLVED and lock release + Lease and Request handling"]
    end

    P --> B
    E -->|"No"| R1
```

- `CLEAN` determination: if the measurement is valid and the outcome is `COMPLETED`, the final fingerprint becomes the new `baseline_fingerprint`. For `FAILED`/`CANCELLED`, it is `CLEAN` only when the current fingerprint matches the `write_baseline_fingerprint` (recorded at lock acquisition); otherwise it is `DIRTY_UNRESOLVED`. If there is no proof or it is `UNMEASURED`, even `COMPLETED` does not end as `CLEAN`, and if the fingerprint version of the write baseline differs from the current one, comparison is not possible for `FAILED`/`CANCELLED`, so it becomes `DIRTY_UNRESOLVED`.
- A `TEST_ONLY` Task (a Project Test Run) never moves the accepted baseline, whatever its terminal state. With a valid proof it is `CLEAN` only if the current fingerprint matches the `write_baseline_fingerprint`; a changed tracked file, an untracked by-product, a missing proof or `UNMEASURED` make it `DIRTY_UNRESOLVED`, even when the Task is `COMPLETED`. A test run therefore never adopts build by-products silently; the next Task meets the `PROJECT_DIRTY` Gate.
- A Task that is not the owner (a legacy Task, a project Task that never acquired the lock) passes through the same path without a proof and makes no changes to the Project.
- In an `UNMEASURED` termination, if the owner has already changed to a different Task, that Project lock is not released; only the current Task is terminal-processed. Re-execution on an already-terminal Task does nothing.
- Task terminal processing and Project cleanup are not split across different transactions, so no intermediate state in which only one side is visible can be observed by another session (confirmed by integration tests).

## Event Streaming

This is the flow by which Workflow state changes are recorded in PostgreSQL and delivered to WebSocket clients via the in-memory EventBus. The EventBus is best-effort, and loss is recovered via REST queries.

```mermaid
flowchart TD
    subgraph CHANGE["State Change"]
        direction TB
        H["Workflow state change"] --> I[("PostgreSQL - source of truth")]
    end

    subgraph BUS["EventBus"]
        direction TB
        J["In-memory EventBus publish - best-effort"]
    end

    subgraph WS["WebSocket"]
        direction TB
        K["WebSocket /tasks/id/event-stream"] --> L["Client"]
    end

    subgraph REST["REST Recovery"]
        direction TB
        M{"Connection lost or event lost?"}
        M -->|"Yes"| N["REST query: GET /tasks/id, /tasks/id/executions, /tasks/id/state-transitions"]
    end

    H --> J
    J --> K
    L --> M
    N --> I
```

- The Event Bus is best-effort and does not guarantee redelivery. The recovery path is a PostgreSQL REST query.

## Completion (Definition of Done)

The Completion Checker is not a separate Agent or Service. It is the `check_definition_of_done` function that `WorkflowService._review_transition` calls via `_dod_problems` when processing a Code Review `PASS`. The diagram below groups that check into three sections; if even one is not met, the Task does not immediately become FAILED — instead, the Review outcome is treated as `FAIL`, leading to `WorkflowService._to_retry`. The central function is `check_definition_of_done`.

```mermaid
flowchart TD
    subgraph TESTEV["Test Evidence"]
        direction TB
        O["Code Review verdict PASS"] --> T1{"Test results exist and required tests PASS?"}
        T1 -->|"Yes"| T2{"JUnit valid and actually executed tests exist?"}
        T2 -->|"Yes"| T3{"Test results match the current code_fingerprint, requirements, and test policy?"}
    end

    subgraph REVIEWEV["Review Evidence"]
        direction TB
        R1{"Review verdict PASS and review also based on the current code_fingerprint?"}
        R1 -->|"Yes"| R2{"No CRITICAL Issue and no Test Policy Concern?"}
    end

    subgraph BASISZ["Design Basis and Pending Approval"]
        direction TB
        B1{"PASS against the current Design Review Basis?"}
        B1 -->|"Yes"| B2{"No pending Approval?"}
    end

    subgraph OUTCOME["Outcome"]
        direction TB
        DONE(["Task COMPLETED"])
        UNMET["DoD not met - treated as Review failure - verdict changed to FAIL"]
        UNMET --> TR["WorkflowService._to_retry"]
        TR --> NEXT["Improvement needed - RETRYING or Replan"]
        NEXT --> LIMIT{"Iteration limit or replan limit exceeded?"}
        LIMIT -->|"Yes"| FAILED(["Task FAILED - MAX_ITERATIONS_EXCEEDED or MAX_REPLANS_EXCEEDED"])
    end

    T1 -->|"No"| UNMET
    T2 -->|"No"| UNMET
    T3 -->|"No"| UNMET
    T3 -->|"Yes"| R1
    R1 -->|"No"| UNMET
    R2 -->|"No"| UNMET
    R2 -->|"Yes"| B1
    B1 -->|"No"| UNMET
    B2 -->|"No"| UNMET
    B2 -->|"Yes"| DONE
```

The check conditions are the items actually verified by `check_definition_of_done` in `app/services/completion_checker.py`, divided into three groups.

- Test evidence: test results exist, required tests PASS, JUnit validity and executed tests exist (`executed - skipped >= 1`), match with the current code fingerprint, match with the current requirements / test policy
- Review evidence: Code Review PASS, no CRITICAL Issue, no Test Policy Concern, review also based on the current code fingerprint
- Design Basis and Pending Approval: PASS against the current Design Review Basis, no pending Approval

If anything is unmet, the Review outcome is changed to `FAIL`, moving to an improvement iteration (`RETRYING`); if it is a `plan_defect`, it moves to replanning. The only cases where this check results in FAILED are exceeding the iteration limit (`max_workflow_iterations`) or the replan limit (`max_replans`) ([05](05-development-testing.md)). (A project Task can also become FAILED for other reasons such as `PROJECT_WORKSPACE_UNSTABLE`, `PROJECT_DIRTY_ABORTED`/`PROJECT_DIRTY_REJECTED`, which are unrelated to the Completion check.)
- Project cleanup at the moment of becoming COMPLETED (accepting the final fingerprint as the baseline) follows the "Terminal Transitions and Project Write Lock Cleanup" section above.

### Test-only Task (Project Test Run)

A Task with `mode = TEST_ONLY` does not use the Definition of Done above: no plan, Design Review, Code Review or profile criterion applies. `completion_checker.evaluate_test_only_completion` evaluates its conditions in the transaction that completes the test step (the Task row is locked and the Lease verified, so the cancel request and the tracked executions are read in the same transaction that decides the outcome):

- the test policy hash is the one the Task was created with, and no cancellation was requested
- no test command timed out and every command succeeded
- a usable JUnit result exists, no test failed, and at least `min_tests_executed` tests actually ran
- the Orchestrator's own verdict is `passed`, and no tracked execution of the Task is left unproven

All met → `COMPLETED`. Otherwise the Task is `FAILED` and `failure_reason` is the first unmet condition, in this order: `TEST_POLICY_CHANGED`, `CANCEL_REQUESTED`, `TESTS_TIMEOUT`, `TESTS_FAILED` (a command that did not succeed, or a failed test), `NO_JUNIT`, `TOO_FEW_TESTS`. A run that waited too long for a busy project ends `FAILED` with `PROJECT_BUSY` ([03](03-task-runner.md)). An unproven process tree is not a failure reason: it fails closed. A failing test run is never retried by an improvement loop: nothing improves it, so it never enters `RETRYING`.

### Starting and reading a test run (public API)

- `POST /projects/{id}/test-runs` records a test run and returns **202** (a new run) or **200** (`replayed: true`: the same `idempotency_key` and the same meaning already created it, finished or not). The body takes only `idempotency_key`; any other field is 422, so no command, path, environment, interpreter or policy can be sent. The key is never echoed in a response. A project has at most one active run: another key while one is active is 409 `TEST_RUN_ACTIVE` (with the active run's id), the same key with a changed project policy is 409 `IDEMPOTENCY_KEY_REUSED`, an `ARCHIVED` project is 409. Creating one only records it; the Runner runs it, and it is cancelled with the ordinary `POST /tasks/{id}/cancellation-requests`.
- `GET /projects/{id}/test-runs` lists a project's runs (newest first, `total`, `has_more`, `next_offset`, all for the same filters). `GET /test-runs/{id}` shows one run: its stored result, a summary of its command executions (counts only, no pid or process identity) and the next actions; a task that is not a test run is 404.
- `GET /tasks` and `GET /projects/{id}/tasks` take `?mode=`: omitted = `WORKFLOW` only, so existing clients never see test runs; `TEST_ONLY` and `ALL` opt in; anything else is 422. The filter is part of the query, so `limit` and `offset` page over the filtered set. `TaskOut` gained the additive field `mode`.
- In the report and the artifact list a test run has no plan, design review, implementation or code review: they are listed in `not_applicable` / `not_applicable_kinds` (data, not a missing or failed item). Its `current_re_evaluation` is `applicable: false` with `all_met: null`: the workflow Definition of Done is not called, and the conditions a run was judged by were not stored, so nothing is re-evaluated. (`all_met` is `bool | null` in the OpenAPI schema; for a workflow task it is always a bool.) `historical_completion` still shows the stored transition with `conditions: "UNKNOWN"`. `next_actions` for a finished run point at `tests` and at a new `POST /projects/{id}/test-runs`.
- A run parked on a Human Gate whose approval has expired is cancelled by the Runner's recovery pass ([09](09-recovery.md)); start a new run.
- The diagnostics item `CHANGE_TRACKING_MODE` says whether the workspace is measured by git or by content hashing (the same decision the fingerprint makes). Content hashing cannot tell a test run's build output from a change of yours, so it is a `WARN` (never blocking): the run may end `DIRTY_UNRESOLVED`.

## Reading the Result: Artifacts and Report

`GET /tasks/{id}/artifacts`, `GET /tasks/{id}/artifacts/{artifact_id}` and `GET /tasks/{id}/report` read what is already stored; they run no agent, command or LLM and write nothing. `COMPLETED` means the orchestrator's completion conditions were met, not that the result was accepted, merged or deployed. The stored COMPLETED transition is shown as `historical_completion` (its Definition-of-Done detail was never stored: `UNKNOWN`); `current_re_evaluation` evaluates the same conditions now (`evaluate_definition_of_done`, the function behind `check_definition_of_done`) and neither confirms nor cancels it. The three counters stay separate in every artifact: `plan_revision`, `workflow_iteration`, `step_attempt`.

```mermaid
flowchart TD
    A["task_steps / executions / approvals / state_transitions"] --> B["ArtifactRepository (manifests deferred)"]
    B --> C["ReportService: validity, latest, iterations, gates, re-evaluation"]
    C --> D["Sanitizer: known session ids, credentials, denied keys, bounds"]
    D --> E["Strict validation, size check, reserved-field cuts, bounded fallback"]
    E --> F["JSON response with sanitization info"]
```

Besides the artifacts, `GET /tasks/{id}/changes` shows what the task changed in the workspace since it took the write lock: the live workspace compared with the stored baseline (paths and hashes, bodies only where git can supply the old content). It is a live comparison, not a snapshot: `lock_consistency` (DB) and `workspace_consistency` (files, two measurements, `verify_workspace=true`) are reported separately, and a task that no longer owns the project does not get a settled diff. A task with no baseline (`NO_BASELINE`), no project (`NO_PROJECT`) or an `UNAVAILABLE` baseline says so with the reason.

## Runner Readiness and Diagnostics

`POST /tasks/{id}/execution-requests` only stores a `PENDING` request; it answers 202 whether or not a Runner will pick it up. Whether one will is answered by `GET /health` (`ready`, `runner.blockers`) and `GET /projects/{id}/diagnostics` (`RUNNER_STATE`), both read-only. `runner_active` and `ready` are derived from `Runner.lifecycle`; the reasons a Runner never started (`PREFLIGHT_FAILED`, `ADVISORY_LOCK_HELD`) come from the `StartupOutcome` the lifespan records. A pending request is not lost: the next Runner that starts picks it up. `START_FAILED` is reserved until a general `Runner.start` failure stops aborting the API lifespan.

```mermaid
flowchart TD
    A["POST /tasks/{id}/execution-requests"] --> B["ExecutionRequest PENDING (202)"]
    B --> C{"Runner.lifecycle == RUNNING and no blocker?"}
    C -- yes --> D["Runner claims and executes it"]
    C -- no --> E["Request waits PENDING; /health runner.blockers explains why"]
    E --> F["A Runner becomes ready: it claims the request"]
    F --> D
```

### Process Tracking, Background and Tracked-Execution Diagnostics

All of this is read-only; a lookup starts, restarts or writes nothing.

- **`/health` body**: `status`, `runner_active`, `ready`, `warnings`, and `runner` (`lifecycle`, `startup_outcome`, `blockers`, `background_degraded`, `sweeper`). `warnings` holds fixed codes only (`SWEEPER_STALLED`, `SWEEPER_CONFIG_INVALID`, `BACKGROUND_COMPONENT_DEGRADED`, sorted). `runner.sweeper` holds `stalled`, `consecutive_failures`, `last_failure_code`, `last_failure_at`, `next_retry_at`, `config_invalid_active`, `clearance_pending`. A degraded supervisor adds the blocker `SUPERVISOR_DEGRADED` (and so `ready=false`); a degraded sweeper, risk worker or capability unit only sets `background_degraded` and the warning. The derived display states of [03](03-task-runner.md) never appear in `/health`.
- **Report**: `GET /tasks/{id}/report` carries a `runtime` object with `state` (`KNOWN` or `UNKNOWN`), `ready`, `blockers`, `warnings`, `sweeper` and `background_degraded` (the same fixed values).
- **`PROCESS_TRACKING` item** of `GET /projects/{id}/diagnostics`: the tracking capability of the Runner. A Runner that is `RUNNING` in this process reports its own memory; an unsupported platform is decided locally; otherwise the stored `runtime_capabilities` row is trusted only if its state is not `UNKNOWN`, it is fresh (`CAPABILITY_TTL_SECONDS`) and the Runner advisory lock is held by the backend the row names. Anything else, including a failing read, is a fail-closed unknown. `SUPPORTED` is `PASS`; `UNSUPPORTED_PLATFORM` is `WARN` (`PROCESS_TRACKING_UNSUPPORTED_PLATFORM`: Tasks still run, untracked); `UNAVAILABLE` is `FAIL` (`PROCESS_TRACKING_UNAVAILABLE`: the self-test failed, tracked test commands fail closed); an unreadable capability is `UNKNOWN` (`PROCESS_TRACKING_STATUS_UNKNOWN`). Every state except `SUPPORTED` adds `blocks_features: ["TEST_RUN"]`; the key is absent for `SUPPORTED`.
- **`TRACKED_EXECUTIONS` item**: a list of `causes` (each with `reason_code`, `severity`, `blocks_execution`, `cause`, `recommendation` and bounded related execution and request ids); the item status is the highest severity, and normal progress is only information in the text. Row causes come from the project's U and A rows ([09](09-recovery.md)): `TRACKED_EXECUTION_ANOMALY` (`FAIL`), `TASK_TERMINAL_WITH_UNRESOLVED`, `NO_OWNING_RUN`, `TASK_NOT_EXECUTING`, `LEASE_EXPIRED`, `RUNNER_MISMATCH`, `EXECUTION_TOO_OLD`, `CLOSED_UNPROVEN` (`WARN`). Request causes come from the open `process_risk_requests` and the capability: `REQUEST_WITHOUT_WORKER`, `REQUEST_CLAIM_TIMEOUT`, `REQUEST_RETRY_STUCK`, `CAPABILITY_MISMATCH` (`WARN`).
- **`RUNNER_STATE` causes**: `BACKGROUND_COMPONENT_DEGRADED` (`FAIL` and blocking only for the supervisor, otherwise `WARN`), `BACKGROUND_COMPONENT_DERIVED` (`WARN`, display only, only while the lifecycle is `RUNNING`), `SWEEPER_STALLED` and `SWEEPER_CONFIG_INVALID` (`WARN`). The item keeps the highest severity of its base status and its causes.
- `DIAGNOSTICS_POLICY_VERSION` is 2 and is part of the diagnostics cache key, so a change of the set of checks never serves an older cached answer.

## Current Implementation Limitations

- Verification scope of the process-tracking diagnostics: the readers are **verified** by unit and embedded-PostgreSQL tests (`tests/unit/test_tracked_causes.py`, `tests/integration_pg/test_tracked_diagnostics.py`); the capability itself comes from a real Windows Job Object self-test only on Windows. The POSIX policy exists in code only (`UNSUPPORTED_PLATFORM`, `WARN`, untracked) and POSIX runtime behaviour is **not verified**. **Not verified**: POSIX runtime, real Gradle/Maven builds, real CLI E2E, random race stress, EXPLAIN/generic plan, real deadlock tests.
- `COMPONENT_EXCEPTION` and `EXTERNAL_OR_UNKNOWN` are internal `last_failure` codes (and log text), not API codes; the unit reason codes in the diagnostics are the `DEGRADED` ones of [03](03-task-runner.md).

- The Completion Checker does not check for unterminated Executions via a separate query. The three groups of checks above are all there is.
- The Event Bus is single-process in-memory. Events published by the Runner or by a different process may not be delivered and must be confirmed via REST query.
- A `TEST_ONLY` Task (Project Test Run) is created only by `TaskService.create_test_run` (reached through `POST /projects/{id}/test-runs`). Creating it validates the project root and resolves the test policy under the project row lock, exactly like `create_task`; it is not a database-only operation. It was verified on Windows only; the POSIX runtime of its tracked commands, real Maven/Gradle builds and a real CLI were not run. `GET /tasks/{id}/changes` was checked for a finished run with a by-product file, not with large workspaces; its response-size reduction is unchanged.
