# 현재 구현 불변 조건과 알려진 제한

이 문서는 현재 구현을 빠르게 확인하기 위한 기준이며 영구적인 설계 규칙이 아니다. 관련 코드가 바뀌면 기존 항목을 그대로 적용하지 말고 실제 구현을 다시 확인한다. 코드와 다르면 코드가 최종 기준이다.
항목이 틀렸을 때만 갱신한다. 표현 선호나 한 작업에만 필요한 예외는 누적하지 않는다. 제한이 해소되거나 새로 생기면 이 파일과 관련 `docs/workflow` 문서를 함께 검토한다.

## 심볼 기록과 확인
- 심볼은 파일 경로와 이름으로만 기록하고 고정 line number는 저장하지 않는다.
- 사용 전 확인: 파일 존재, 클래스·함수 이름, `async def` 여부, 실제 호출자와 책임, 관련 테스트.
- 검색은 `async def`와 `def`를 모두 포함한다. 예: `rg "^\s*(async )?def <name>\b" app`. 결과의 line number는 검증 근거일 뿐이다.
- HTTP URI와 상태 코드는 `app/routers/`에서, 상태 값은 `app/models/states.py`에서 직접 확인한다.

## 구현 기준 위치
변경과 관련된 파일만 읽는다.
- 상태·Enum: `app/models/states.py`
- API: `app/routers/`
- 실행: `app/services/`의 `runner.py`, `workflow_service.py`, `step_runner.py`
- 소유권·Session·Gate: `lease_service.py`, `session_service.py`, `human_gate_service.py`
- Project·write lock·terminal 정리: `project_service.py`, `project_lock_service.py`, `project_terminal.py`, `task_finalizer.py`, `recovery_effects.py`, `project_recovery_effect.py`, `app/infra/workspace_fingerprint.py`
- 테스트·완료: `test_policy_service.py`, `test_policy_resolver.py`, `completion_checker.py`
- Provider: `app/providers/`, 프로세스·이벤트: `app/infra/process_control.py`, `app/infra/event_bus.py`
- tracked 실행(Windows Job Object): `app/infra/command_executor.py`, `app/infra/windows_job.py`, `app/services/tracked_classifier.py`, `lease_service.py`(`retained_job_verdict`)
- 백그라운드·위험 옵션: `background_supervisor.py`, `orphan_sweeper.py`, `process_risk_worker.py`, `dirty_gate_options.py`

## 현재 불변 조건
아래는 2026-11 시점에 코드와 `docs/workflow`에서 확인한 사실이다. 개수는 맞춰야 할 목표가 아니다.
- Workflow는 `app/services/runner.py`의 `Runner`가 `execution_requests`를 처리해 실행한다. `TaskService`는 Task 생성과 Execution Request 저장만 한다(`create_task`와 `request_execution`이 분리되어 있다).
- PostgreSQL이 Task, Session, Approval, Checkpoint의 Source of Truth다. Redis는 구현되어 있지 않다.
- 별도의 `RecoveryService`와 `InvalidationService` 클래스는 없다. Recovery 책임은 `Runner`, `WorkflowService`, `HumanGateService`, `LeaseService`, `StepRunner`, 백그라운드 `OrphanSweeper`와 `ProcessRiskWorker`(`BackgroundSupervisor`가 소유)에 분산되어 있다. 무효화는 각 `_do_*` Step 진입 시 hash 비교로 이루어진다.
- Design Review PASS 뒤에는 일반 Human Gate 판정 없이 Development로 진행한다. Gate는 명시적 요청, 권한 요청 또는 Recovery 불확실 조건에서만 열린다.
- `ApprovalType`은 `DESIGN`, `PERMISSION`, `RECOVERY`로 구분되며 처리 경로가 다르다.
- Tester Agent 단계(`TaskState.TESTING`의 Tester 실행)와 Orchestrator 독립 테스트(`TestPolicyService.run`)는 별도다.
- Completion은 `app/services/completion_checker.py`의 `check_definition_of_done`이 검증한다.
- `EventBus`는 단일 프로세스 in-memory이며 best-effort다. 복구 경로는 REST 조회다.
- `WorkspaceSnapshot`은 변경 감지 전용이며 복원 수단이 아니다.
- `Runner`는 한 프로세스 안에서 여러 Task를 병렬 실행한다(`MAX_CONCURRENT_TASKS`, 프로젝트별 `MAX_TASKS_PER_PROJECT`). 슬롯을 확인한 뒤 claim하고, claim마다 `claim_token`을 발급해 이후 쓰기를 fence한다. 전역 advisory lock은 Runner 프로세스 단일화 보호다.
- Task 상태 변경은 `state_service.change_task_state` 한 곳이며, terminal 전이는 같은 트랜잭션에서 `project_terminal.release_on_terminal`이 Project write lock과 write baseline을 정리한다. `ProjectLockService`에는 일반 release가 없다.
- `tasks.mode`는 `WORKFLOW`(기본)와 `TEST_ONLY`(Project Test Run)다. `TEST_ONLY`는 `TaskService.create_test_run`만 만들며(`POST /projects/{id}/test-runs`가 호출하고 body는 `idempotency_key`뿐이다) 생성은 `create_task`처럼 project 행 잠금 아래에서 project root 검증과 정책 해석을 하므로 DB 전용이 아니다. 전이는 `check_task_transition(current, target, mode)`가 판정하고 `TASK_TRANSITIONS`는 `WORKFLOW`용 그대로이며 `TEST_ONLY_EXTRA_TRANSITIONS`(`PENDING→TESTING`, `TESTING→COMPLETED`)가 더해진다. `WorkflowService.run_task`는 `(mode, state)`로 handler를 고르고(`_do_pending_test_only`, `_do_test_only`) step key는 일반 `TEST`다. 완료는 `completion_checker.evaluate_test_only_completion`이 판정하고(`check_definition_of_done`은 쓰지 않음), `release_on_terminal`은 `TEST_ONLY`가 어떤 terminal 상태여도 accepted baseline을 옮기지 않는다. 만료된 Human Gate에서 대기하는 `TEST_ONLY` Task는 recovery pass가 `gate_expired`로 취소하며(Task 잠금 아래에서 같은 approval·상태·대기 request 부재를 다시 읽고 approval은 잠그지 않는다), 새 결정도 `TEST_ONLY`에 한해 Task 잠금 뒤 gate가 아직 결정 가능한지 다시 확인한다. 기본 task 목록은 `?mode=` 생략 시 `WORKFLOW`만 돌려준다.
- 프로젝트 Task의 변경 Step과 Code Review는 Step attempt 생성 전에 Project write lock을 획득·검증한다. `workspace_state=DIRTY_UNRESOLVED`이면 RECOVERY Gate(`reason_code=PROJECT_DIRTY`)가 먼저 열린다.
- Recovery 종류는 Approval의 `reason_code`로 구분하고 효과는 `RecoveryEffects`가 맡는다. 측정이 필요한 결정과 terminal 전이는 트랜잭션 밖에서 `FingerprintProof`를 측정하고 행 잠금 아래에서 owner·`write_epoch`를 검증하며, stale이면 롤백 후 재시도(최대 3회), 이후 `UNMEASURED`로 `DIRTY_UNRESOLVED` 처리한다.
- Project fingerprint는 `WORKSPACE_FINGERPRINT_V1`(`workspace_fingerprint.py`)이며 Step 재사용용 `code_fingerprint`(`take_snapshot`)와 별개다.
- Test Policy preset(pytest/maven/gradle)은 Task 생성 시 하나의 명령으로 해석되고, JUnit 결과는 삭제하지 않으며 이번 실행에서 새로 생기거나 바뀐 파일만 결과로 쓴다.

## 알려진 제한
- Advisory Lock 연결 상실을 지속 감시하지 않는다.
- Runner 수명 상태(`STOPPED/STARTING/RUNNING/STOPPING/STOP_INCOMPLETE`)는 프로세스 내부 값이며, recovery는 STARTING(startup)/RUNNING(주기)에서만 허용된다. lifecycle 허용 검사와 recovery task의 등록·회수는 `_lifecycle_lock` 아래에서 수행하고, recovery DB I/O는 lifecycle lock 밖에서 수행한다. Runner별 recovery operation은 하나만 등록된다(등록 자체가 단일 실행 gate). unresolved recovery(live task, commit 결과 불명, connection 정리 미확인)는 `STOP_INCOMPLETE`와 advisory lock 유지의 원인이 된다. `STOP_INCOMPLETE`는 살아 있는 in-flight Task, 미해결 recovery 또는 정리가 확인되지 않은 runtime connection이 남은 상태이며 start·recovery를 거부하고 stop 재호출만 허용한다(advisory lock이 반드시 남는다고 단정하지 않는다). advisory connection close 등 bound를 두지 않은 구간이 있으므로 stop 전체가 bounded라고 쓰지 않는다.
- Snapshot 실패는 이미 기록된 CLI 결과를 바꾸지 않고 `SNAPSHOT_FAILED`로 fail-closed 한다. Terminal 트랜잭션과 ExecutionRequest `DONE`은 별도 트랜잭션이다.
- untracked 프로세스(Agent CLI)의 종료 신원은 `(pid, create_time)`에 한정된다. tracked 행(`detail.tracked`)은 Job 증거(`JOB_EMPTY`) 또는 kill-on-close 가정으로 판정한다.
- tracked 행의 pid 없는 열린 행은 takeover·`OrphanSweeper`·`ProcessRiskWorker`가 모두 `retained_job_verdict`로 먼저 판정한다. 같은 프로세스의 보유 Job이 비었다고 입증되지 않았으면 `NEVER_RAN`이 아니라 `SPAWNED_PROCESS_UNPROVEN`이다(이전 잔여 위험은 같은 프로세스 보유 Job에 한해 해소됨).
- CP2(spawn 직후, Job 할당 전)는 행으로 구별할 수 없어 suspended 프로세스가 `NEVER_RAN` 종료 뒤 살아남을 수 있다. 설계상 수용이며 보유 Job 경우로 확장하지 않는다. Runner 재시작 뒤에는 레지스트리가 비어 있고 `KILL_ON_JOB_CLOSE`(가정 스위치)에 의존한다.
- `SPAWNED_PROCESS_UNPROVEN` pid 없는 행은 지원되는 해소 경로가 없다. 유효한 수용 기록에는 pid가 필요하므로(`risk_acceptance_pid_valid`, classifier와 공유) 대상 집합에 pid 없는 행이 하나라도 있으면 gate가 `accept_unproven_risk`를 `TARGET_WITHOUT_PID`로 숨기고, 직접 제출은 409 `OPTION_NOT_AVAILABLE`이며 아무것도 기록하지 않는다. `abort`는 Task만 종료하고 `DIRTY_UNRESOLVED`는 `continue`(미해결·이상 행 없음)로만 해소된다.
- 검증 범위: 실제 Job Object 동작은 Windows 테스트로만 검증했다. POSIX는 정책(`UNSUPPORTED_PLATFORM`은 untracked, `UNKNOWN`/`UNAVAILABLE`은 fail-closed)만 있고 런타임은 미검증이다. 테스트 개수는 문서에 쓰지 않는다.
- Codex 역할의 PERMISSION 승인은 `enforceable=false`이면 RESUME이 생성되지 않아 Task가 `WAITING_APPROVAL`에 남고 자동 복구 경로가 없다.
- `SessionConflict` 이후의 복구 경로는 테스트로 검증되지 않았다.
- 외부 부수 효과 판단이 stdout/stderr tail의 정규식에 의존한다.
- Windows `ACCESS_DENIED` 종료 실패는 시뮬레이션으로만 검증됐다.
- Runner(Coordinator) 프로세스는 하나만 지원한다(병렬성은 한 프로세스 안의 asyncio Task). 정확히 한 번 실행은 보장하지 않는다(at-least-once + 변경 감지).
- 활성 Project Task 중의 외부 파일 수정은 지원하지 않으며 fingerprint로도 완전 탐지되지 않는다. `write_epoch`는 외부 변경을 감지하지 않는다.
- Maven·Gradle 실제 빌드와 Windows 파일 symlink 경로는 환경 제약으로 실행 검증하지 못했다.

## reference가 오래되었을 때
1. 실제 코드와 관련 테스트를 확인한다.
2. `docs/workflow`를 현재 구현에 맞춘다.
3. 갱신 권한이 있으면 오래된 항목을 수정하고, 근거를 최종 보고에 기록한다.

권한 판단:
- 코드와 reference가 달라도 코드 변경을 되돌리거나 reference에 맞춰 코드를 바꾸지 않는다.
- 요청의 허용 범위에 reference 수정이 포함되면 오래된 항목을 함께 갱신한다.
- 사용자가 범위를 `docs/workflow`로 명시 제한했거나 reference 수정 권한이 불명확하면 reference를 수정하지 않는다. 이미 허용된 `docs/workflow` 수정은 계속 진행한다.
- 이 경우 최종 보고에 오래된 reference 경로, 불일치 내용, 권장 수정사항을 기록한다.
- reference 불일치 때문에 안전하게 문서를 작성할 수 없는 경우에만 해당 변경을 보류하고 사용자 지시를 요청한다.
