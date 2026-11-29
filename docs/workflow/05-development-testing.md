# Development, Testing and Code Review

> 한국어: [05-development-testing_ko.md](05-development-testing_ko.md)

> This flow is organized based on the current implementation code. Behavior that is not confirmed by code or has not been verified is categorized as a current implementation limitation.

This document is divided into two diagrams. The first covers from DEVELOPING through the test result verdict, and the second covers from REVIEWING through termination/retry/replanning. The central class is `WorkflowService` (`_do_develop`, `_do_test`, `_do_code_review`, `_review_transition`, `_to_retry`).

## 1. Development and Testing

Shows the normal flow and the Tester-violation/test-failure branches. The Tester Agent execution and the Orchestrator's independent test execution are performed sequentially within the same `TESTING` Step, but are shown as separate regions.

```mermaid
flowchart TD
    subgraph DEVELOPMENT["1. Development"]
        direction TB
        A(["DEVELOPING"]) --> B{"Does the Design Review PASS match the current Basis?"}
        B -->|"Yes"| PG["Project Task - ProjectLockService.ensure_for_step - acquire write lock or BLOCKED or PROJECT_DIRTY Gate - before Step attempt creation"]
        PG --> C["Claude Developer - separate Native Session"]
        C --> D{"human_gate_request?"}
    end

    subgraph TESTER["2. Tester work"]
        direction TB
        T(["TESTING"]) --> E["Claude Tester - only test path modifications per test preset and the corresponding test command are allowed"]
        E --> F{"Snapshot diff has changes outside test files?"}
        F -->|"Yes"| PV["TESTER_MODIFIED_NON_TEST_FILES - FAILED"]
    end

    subgraph ORCH["3. Orchestrator independent test run"]
        direction TB
        G["TestPolicyService.run - independent execution of required tests - exit code and JUnit"] --> H{"Tests PASS?"}
    end

    DR(["Return to DESIGN_REVIEWING"])
    HG["DESIGN Human Gate - checkpoint DEVELOP"]
    HGT["DESIGN Human Gate - checkpoint TEST"]
    RT["RETRYING - continues into diagram 2 below"]
    R(["REVIEWING - continues into diagram 2"])

    B -->|"No"| DR
    D -->|"Yes"| HG
    D -->|"No"| T
    F -->|"No"| TG{"Tester human_gate_request?"}
    TG -->|"Yes"| HGT
    TG -->|"No"| G
    H -->|"No"| RT
    H -->|"Yes"| R
```

- The Developer runs only when there is a valid Design Review PASS (matching the current Basis). If it does not match, the flow does not go to Development but returns to DESIGN_REVIEWING.
- The Tester may modify only test files, and `WorkflowService._do_test` verifies this via the Snapshot diff. A violation halts the task with `TESTER_MODIFIED_NON_TEST_FILES`. This check is performed before the Tester's Gate request.
- Required tests are run independently by the Orchestrator (`TestPolicyService.run`), not by the Tester Agent. It is not a PASS if the exit code is non-zero, if zero tests were executed, if all were skipped, if **this run produced no (new or changed) JUnit results**, or if the results cannot be parsed.
- The change Steps (Developer, Tester) of a Project Task and the Code Review are executed only by the Task that holds the Project write lock. If another Task holds it, the Step attempt is not created and the request is requeued with a delay (`BLOCKED`); if a prior Task left unresolved changes, the PROJECT_DIRTY Gate opens first ([08](08-human-gate.md)). Ownership is re-verified (`assert_owner`) immediately before the Orchestrator's test execution as well.

### Test Policy and presets

The Test Policy is owned by the Orchestrator and cannot be changed by the Agent (the hash is included in all Tester inputs). Priority is Task > Project > default, and **at Task creation it is resolved into a single executable command and copied onto the Task** (`test_policy_resolver.resolve_test_policy`; `test_policy_hash` is based on the resolved value).

| preset | command (static args) | JUnit result | Tester write path |
|---|---|---|---|
| `pytest` (default) | `python -m pytest -q --junitxml=reports/junit.xml` | `reports/junit.xml` | `tests/**` |
| `maven` | the project's `mvnw`/`mvnw.cmd`, or the system `mvn` if absent + `-B -q test` | `**/target/surefire-reports/TEST-*.xml` | `**/src/test/**` |
| `gradle` | the project's `gradlew`/`gradlew.bat`, or the system `gradle` if absent + `cleanTest test --console=plain --no-build-cache` | `**/build/test-results/test/TEST-*.xml` | `**/src/test/**` |

- The wrapper takes priority; if absent, the tool on `PATH` is used. If neither exists, Task creation is rejected with 422 (it does not fail mid-workflow). The argv does not retain alternatives such as "mvn or mvnw." The wrapper must be a regular file directly under the Workspace (symlinks are rejected), and on POSIX it must have execute permission. `.cmd`/`.bat` is allowed only for the wrapper resolved by the preset, and is rejected for a directly specified command. In no case is it executed as a shell string.
- The `gradle` preset runs `cleanTest` first and disables the build cache so the `test` task is neither UP-TO-DATE nor FROM-CACHE and rewrites its XML on every run. `cleanTest` clears only Gradle's own test-results directory; the freshness rule below is unchanged and is not relaxed. Because the resolved command is part of `test_policy_hash`, Tasks created after this change get a different hash than the same `gradle` preset produced before; a Task already created keeps the command copied onto it, so it is unaffected.
- Result files are **not deleted** (`target/`, `build/`, `reports/` are user-owned areas). Before execution, `(path, size, mtime_ns, sha256)` is recorded, and after execution only files that are newly created or changed are counted as this run's results. If only XML from a previous run exists, it fails.
- CLI authentication variables (such as `ANTHROPIC_API_KEY`) are not passed to the test process; only the toolchain variables explicitly named by the preset (some subset of `JAVA_HOME`, `MAVEN_HOME`, `M2_HOME`, `GRADLE_HOME`, `GRADLE_USER_HOME`) are added. Wildcards are not allowed.
- The Tester's allowed change scope (`is_test_path`) and CLI tool permissions (`permissions_for`) vary by preset. Build files and wrappers (`pom.xml`, `mvnw`, `build.gradle`, `gradlew`, ...) cannot be changed by the Tester (`TESTER_MODIFIED_NON_TEST_FILES`). For `maven`/`gradle` a path under `src/main` is never a test path, even when its name looks like a test (`FooTest.java`); the first `src/test` or `src/main` segment of the path decides, and the test-name pattern applies only to paths under neither. The CLI edit glob is `**/src/test/**`, so a module path such as `mod/src/test/...` is writable too; the Orchestrator's `is_test_path` check on the snapshot diff remains the final guard (a name-pattern test file outside `src/` such as `mod/FooIT.java` passes that check but is not covered by the CLI glob).
- **Known limitation (Tester Bash patterns):** the Tester's CLI Bash allow-list is prefix based (`Bash(mvn test:*)`, `Bash(./mvnw test:*)`, `Bash(gradle test:*)`, ...), so only commands that start with `<tool> test` match. A multi-module invocation such as `mvn -pl <module> test` (or `mvn -B test`) does not match and is not allowed for the Tester. The permission was deliberately not widened for this: the Tester can run the full `<tool> test`, and the Developer's `Bash(mvn:*)` is unaffected. Completion never depends on the Tester's own run — the Orchestrator independently runs the preset's resolved command (`-B -q test`) and examines the JUnit results. Supporting a module-scoped Tester command would need an explicit, reviewed pattern and is a possible follow-up.
- If the `requirements_hash`, `test_policy_hash`, and `code_fingerprint` of a previous SUCCEEDED test result all match the current ones, the Tester is not re-run and the result is reused ([10](10-invalidation.md)).
- Test-weakening signals (such as a decrease in required test IDs) are passed to the Code Reviewer via `test_signals`.
- For paths resumed from a Gate, see [08](08-human-gate.md).

### Project Test Run (no agent)

A Project Test Run ([11](11-task-lifecycle.md)) runs the same Orchestrator test policy and the same tracked commands as the Tester step, but there is no Tester agent, no session, no prompt and no provider: the `TEST` step records the Orchestrator's own result (`agent_summary` is empty). Nothing here makes a run change code on purpose; any file it leaves behind decides whether the project ends `CLEAN` or `DIRTY_UNRESOLVED` ([11](11-task-lifecycle.md)).

## 2. Code Review, Definition of Done, and Improvement/Replanning

Covers the Code Review verdict after tests pass, and the resulting COMPLETED / improvement / replan / FAILED paths. The initial run is iteration 0, and improvement iterations run up to `max_workflow_iterations` (default 3) times.

```mermaid
flowchart TD
    subgraph CODEREVIEW["1. Code Review"]
        direction TB
        R(["REVIEWING"]) --> S{"Is this a test result produced with the current code_fingerprint?"}
        S -->|"Yes"| I["Codex Code Reviewer - read-only"]
        I --> J{"verdict"}
    end

    subgraph DOD["2. Definition of Done"]
        direction TB
        K["Call to check_definition_of_done within Code Review PASS handling"] --> L{"Completion conditions satisfied?"}
    end

    subgraph IMPROVE["3. Improvement"]
        direction TB
        RT["RETRYING - Review failure handling or test failure"] --> M{"Is workflow_iteration less than max_workflow_iterations?"}
        M -->|"Yes - increment workflow_iteration"| N["DEVELOPING - previous test and review feedback passed along"]
    end

    subgraph REPLAN["4. Replan"]
        direction TB
        PL["plan_defect - WorkflowService._to_retry replan"] --> PM{"Is replan_count less than max_replans?"}
        PM -->|"Yes - increment replan_count and plan_revision"| PLAN(["PLANNING"])
    end

    subgraph TERMINAL["Terminal states"]
        direction TB
        DONE(["COMPLETED"])
        FAIL(["FAILED - MAX_ITERATIONS_EXCEEDED"])
        FAIL2(["FAILED - MAX_REPLANS_EXCEEDED"])
    end

    TST(["TESTING"])
    HG2["DESIGN Human Gate - checkpoint DEVELOP"]

    S -->|"No"| TST
    J -->|"NEEDS_HUMAN_REVIEW"| HG2
    J -->|"PASS"| K
    L -->|"Yes"| DONE
    L -->|"No - treat verdict as FAIL"| RT
    J -->|"FAIL"| RT
    J -->|"plan_defect"| PL
    M -->|"No"| FAIL
    PM -->|"No"| FAIL2
```

- Both test failure and Code Review failure (`FAIL` or DoD not satisfied) are improvement iterations that increment `workflow_iteration`.
- If the Code Reviewer returns `plan_defect`, the flow moves not to an improvement iteration but to the replan path (`replan_count` and `plan_revision` incremented, `resume_step_key=PLAN`, through `RETRYING` to PLANNING). The limit is `max_replans`; exceeding it results in FAILED with `MAX_REPLANS_EXCEEDED`.
- Even a Code Review `PASS` is treated as `FAIL` if there is a CRITICAL issue or a `test_policy_concern`.
- The Completion Checker is not a separate Agent. It is the `check_definition_of_done` function called by `WorkflowService._review_transition` while handling a Code Review PASS; the check conditions are in [11](11-task-lifecycle.md).
- Only test results produced with the current code (`code_fingerprint`) are passed to the Reviewer. On a mismatch, execution resumes from TESTING.
- The `RETRYING`/`REVIEWING` nodes in diagram 1 are the entry points into this diagram.

## Profile Completion Criteria

When the task's profile snapshot defines `completion_criteria`, the code review schema gains a required `profile_criteria` (`{id, met, evidence}` per criterion) and the stored review carries `profile_hash`. `check_definition_of_done` then adds **one more condition** (`profile_criteria_met`), evaluated deterministically on that stored evaluation: it must be for the current profile, cover exactly the current ids once each, and every entry must be `met` with non-empty `evidence`; otherwise the review is treated as `FAIL` (`Definition of Done: ...`) and the usual improvement loop applies. Whether a criterion is really satisfied is the reviewer's judgement; the orchestrator does not verify it. No other condition is weakened.

## Tracked Test Commands (Windows Job Object)

The commands the Orchestrator runs itself in `TESTING` (the pytest `--collect-only` before and after, and the test run; `WorkflowService._tracked` creates one `TrackedCommandSession` per command group) run as **tracked commands**. The Agent CLI calls of the Planner, Developer, Tester and Reviewers are not tracked; they keep the `(pid, create_time)` identity.

- **Capability gate** (`TrackedCommandSession.check_capability`, before any process): `SUPPORTED` runs tracked; `UNSUPPORTED_PLATFORM` (every non-Windows host) degrades to an untracked run and the Orchestrator test Execution records `tracking = UNTRACKED_PLATFORM`; `UNKNOWN` and `UNAVAILABLE` raise `ProcessTrackingUnavailable`, so the Task ends `FAILED` with `PROCESS_TRACKING_UNAVAILABLE` and no command runs. The capability comes from the Runner's start self-test ([03](03-task-runner.md), [11](11-task-lifecycle.md)).
- **Registration**: a transaction (Task row lock, Lease check, Task not terminal, project write-lock owner check) inserts an `executions` row (`outcome=STARTING`, `detail` with `tracked=true`, `v`, `checkpoint_step_key`, `runner_process`). Execution facts are kept in `executions.detail`, not in new columns.
- **Spawn protocol** (`CommandExecutor` with `TrackedRun`, `app/infra/windows_job.py` `TreeJob`): spawn suspended (`CREATE_SUSPENDED`) → assign to an anonymous, non-inheritable Job Object with kill-on-close and no breakaway → capture the identity → persist `pid` and `process_create_time` in a fenced update (`IdentityFenced` when the row is closed or the Lease is lost: the suspended process is killed and nothing runs) → resume the primary thread. A failure before the resume is `SPAWN_FAILED`: the command did not run. An infrastructure reason (`JOB_CREATE_FAILED`, `JOB_ASSIGN_FAILED`, `IDENTITY_UNAVAILABLE`, `IDENTITY_PERSIST_FAILED`, `IDENTITY_FENCED`, `RESUME_FAILED`) fails the Task closed with `PROCESS_TRACKING_UNAVAILABLE`; it is never reported as a failed test. A cancel before the resume is a cancellation, not a failed test.
- **Tree settlement**: after a natural exit the Job is polled for a short window so a transient helper is not mistaken for a survivor; survivors and cancelled or timed-out commands are killed with `TerminateJobObject` (fixed exit code) before the pipes are drained. The tree is proven empty only when `ActiveProcesses` reaches 0 within the grace period. Otherwise the result is `TERMINATION_UNCONFIRMED`: the Job handle is retained in this process, `TerminationUnconfirmed` is raised and the Task goes to the RECOVERY path ([09](09-recovery.md)); nothing is parsed as a pass.
- **Row closing** (`TrackedCommandSession`, in a shielded `finally`, one UPDATE that does not depend on the Lease, proof JSONB-merged into `detail`): an exited or terminated command with an empty tree gets proof `JOB_EMPTY`; `SPAWN_FAILED` or never-started gets `NEVER_RAN`; `TERMINATION_UNCONFIRMED`, a missing result (`RESULT_MISSING`) or a missing lifecycle (`LIFECYCLE_MISSING`) leaves the row **open** (unresolved). If the closing write fails the row also stays open, and the sweeper and the terminal rules handle it ([09](09-recovery.md)).
- `ProcessLifecycle` (`NOT_STARTED`, `STARTING`, `RUNNING`, `EXITED`, `CANCEL_REQUESTED`, `TERMINATING`, `TERMINATED`, `TERMINATION_UNCONFIRMED`, `SPAWN_FAILED`) and `TreeProof` (`EMPTY`, `NOT_EMPTY`, `UNKNOWN`) are descriptive; release decisions read `detail.proof`, not `TreeProof`.

## Current Implementation Limitations

- Verification scope of the tracked-command behaviour: **verified** on Windows with real Job Objects, real children and grandchildren (`tests/unit/test_windows_job.py`, `tests/integration_pg/test_never_ran_crash_points.py`, `tests/integration_pg/test_tracked_services.py`). The POSIX policy exists in code only (`UNSUPPORTED_PLATFORM` degrades to untracked, `UNKNOWN`/`UNAVAILABLE` fail closed) and POSIX runtime behaviour is **not verified**. **Not verified**: POSIX runtime, real Gradle/Maven builds, real CLI E2E, random race stress, EXPLAIN/generic plan, real deadlock tests.
- CP2 residual: if the Runner dies after the process was spawned (suspended) but before it was assigned to the Job and before its identity was written, the row has no `pid` and is closed `NEVER_RAN`; the suspended process may survive that close. This is accepted by design (`SUSPENDED_ORPHAN_POSSIBLE`).
- On a non-Windows host the Orchestrator test commands run untracked; none of the tracking guarantees above apply there.
- The Maven/Gradle presets' JUnit parsing, wrapper resolution (including Windows `mvnw.cmd`), and permission/environment rules have been verified only by unit tests. This environment has no JDK/Maven/Gradle, so **actual Maven/Gradle builds could not be run.**
- Presets other than pytest do not perform test ID collection (`collect_ids`), so there is no "decrease in test count" signal (`removed_test_ids`). Test file changes are reported only via the Snapshot diff.
- The default pytest preset's JUnit file (`reports/junit.xml`) also remains in the external Workspace (a consequence of the no-delete policy).
