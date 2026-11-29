# E2 구현 계획 — Project Test Run 공개 API, 조회 모델, gate 만료, 문서

상태: **결정 5개 확정(§4), 보완 반영(§2 표 아래, §3, §6)됨.** 구현은 WP1부터 이 순서대로 진행한다. 이 문서는 구현 결과 절(§8)을 WP6에서 추가한다.
기준: [D4-test-only-task_ko.md](D4-test-only-task_ko.md) v3.1(결정 G1–G10 확정), [E1-implementation-plan_ko.md](E1-implementation-plan_ko.md)(구현·커밋 완료).
기준 HEAD: `fbffaf7`(E1 7개 커밋 위). 마지막 전체 실행: 3310 passed, 12 skipped, 7 deselected(Windows).

## 1. 범위

E1은 `mode=TEST_ONLY` Task를 **내부에서** 만들고 끝까지 실행하는 경로까지 구현했다. E2는 그것을 **공개**하고, 읽는 쪽(리포트·artifact·목록·진단)이 TEST_ONLY를 올바르게 표현하게 하며, 영원히 대기할 수 있는 gate 하나를 닫는다.

**E2에 포함**

| 항목 | 결정 | 내용 |
|---|---|---|
| `POST /projects/{id}/test-runs` | D4 §8 | 202 새 run, 200 replay. body는 `idempotency_key`뿐 |
| `GET /projects/{id}/test-runs` | D4 §8 | 페이지네이션. `{items,total,returned,has_more,next_offset,limit,offset}` 계약 |
| `GET /test-runs/{id}` | D4 §8 | `mode=TEST_ONLY`가 아니면 404. 결과·실패 사유·프로세스 요약 |
| `TaskOut.mode`, `?mode=` 필터 | G2 | additive. 기본은 TEST_ONLY 제외 |
| 리포트/artifact `NOT_APPLICABLE` | D4 §5 | 누락이 아니라 "해당 없음" |
| diagnostics 경고 | G8 | CONTENT mode(비 git) workspace에서 test run의 CLEAN/DIRTY가 약하다는 경고 |
| gate 만료 sweep | G6 | TEST_ONLY에 한정. WORKFLOW 불변 |
| 문서 | D4 §11 | workflow 05·07·09·11, README, ARCHITECTURE(영·한), D4 상태 줄, 불변식 reference |

**E2에 포함하지 않음**
- D5(interpreter). 기본은 계속 `sys.executable`.
- 새 reason code, 새 approval 종류, 새 lock 종류, 새 migration. **E2는 migration이 없다**(E1의 `0006`으로 충분).
- `POST /tasks`에 `mode` 추가(금지, 아키텍처 테스트가 고정).
- 명령·인자·환경·경로·interpreter를 요청에서 받는 것.
- `/tasks/{id}/changes`의 응답 크기 축소(§4 결정 4).

## 2. 읽어서 확인한 접점

- [app/routers/projects.py](../../app/routers/projects.py): 프로젝트 하위 resource가 여기에 있다. 신규 POST가 replay에서 200을 내는 선례가 `profile-versions`(`response.status_code = 200`)에 이미 있다.
- [app/routers/tasks.py](../../app/routers/tasks.py): `GET /tasks`는 필터가 `status`뿐. 취소는 `POST /tasks/{id}/cancellation-requests`(이미 TEST_ONLY에서 동작).
- [app/services/task_service.py](../../app/services/task_service.py): `create_test_run(project_id, *, idempotency_key) -> (task, replayed)`가 있다(E1). `list_tasks(status, limit, offset, project_id)`에는 mode 필터가 없다. `request_execution`은 PENDING TEST_ONLY에도 그대로 동작한다.
- [app/repositories/task_repository.py](../../app/repositories/task_repository.py): `list()`에 mode 조건이 없고, test-run 전용 페이지 조회·count는 없다.
- [app/schemas/api.py](../../app/schemas/api.py): `TaskOut`에 `mode` 없음. 리포트의 `TestRunOut`은 이미 존재하므로(`app/schemas/reports.py`) 새 응답 이름은 `ProjectTestRunOut`을 쓴다.
- [app/services/report_service.py](../../app/services/report_service.py), [app/schemas/reports.py](../../app/schemas/reports.py): 없는 step은 `None`이다. `_re_evaluation`은 `evaluate_definition_of_done`을 호출하는데 TEST_ONLY에는 설계 리뷰가 없어 `design_ok=False`가 되고 `all_met=false`가 나온다 — **오해를 부르는 거짓 실패**이므로 반드시 고쳐야 한다. `_next_actions`도 `COMPLETED → REVIEW_CHANGES`("수정 사항을 직접 검토하라")처럼 WORKFLOW 전제의 문구를 낸다.
- [app/services/runner.py](../../app/services/runner.py): `_recover_rest`가 주기적으로 `_cancel_idle_tasks`를 부르고 `_cancel_one_idle`이 `finalize_task_with_proof`로 취소한다. 이유 문자열은 `"cancelled"`로 고정되어 있다. 주기 recover는 이미 존재한다(`recover(startup=False)`).
- [app/services/human_gate_service.py](../../app/services/human_gate_service.py): 만료 후 결정은 `Gone`. 만료된 pending approval을 다시 여는 곳은 없다. `ApprovalStatus`는 `PENDING|DECIDED`뿐이라 새 상태는 만들지 않는다.
- [app/services/diagnostics_service.py](../../app/services/diagnostics_service.py): `GIT_AVAILABLE`은 `git --version`만 본다. **workspace가 GIT/CONTENT 중 무엇으로 측정되는지**를 알려 주는 항목은 없다. 판별 기준은 `infra/workspace_fingerprint.py`의 `_git_usable`이다: git 2.32 이상, `.git`이 **링크가 아닌 in-tree 디렉터리**(gitfile·linked worktree·외부 gitdir은 CONTENT), `commondir`/`alternates` 없음, `core.worktree` 없음. `git rev-parse --is-inside-work-tree`는 이 기준과 다르다(linked worktree에서도 성공하지만 fingerprint는 CONTENT). 그래서 진단은 **이 판별을 재사용**한다(§3 WP5). 판별 함수는 아직 공개되어 있지 않고, `_git`이 timeout을 일반 "사용 불가"로 바꾼다.
- [app/services/human_gate_service.py](../../app/services/human_gate_service.py) `_decide_once`: approval 행을 잠근 뒤 **같은 approval의 기존 결정 비교 → 만료 검사 → Task 잠금** 순서다. 만료 검사(`valid_until <= now`)는 Task 잠금 **전에** 한 번만 한다. 그래서 새 결정이 만료 직전 검사를 통과한 뒤 Task 잠금을 기다리는 동안 sweep이 먼저 취소를 확정하면, 결정이 취소된 Task에 DECIDED와 RESUME을 남길 수 있다(§3 WP4가 닫는다).
- **D4 "생성은 DB 전용" 문구와 현행 코드의 차이.** `TaskService.create_test_run`은 `_resolve_policy`를 부르고, 이것이 `resolve_project_root`(workspace 경로 검증)와 `resolve_test_policy(…, project_root)`(preset 해석, 프로젝트 파일을 읽음)를 **project 행 잠금을 쥔 채** 수행한다. `create_task`와 같은 동작이며 E1에서 이미 구현·시험되었다. E2는 **이 경로 검증을 그대로 보존**하고 POST에 git 탐지·진단·새 파일 접근을 추가하지 않는다. 생성을 엄격한 DB 전용으로 바꾸는 일(정책 해석을 잠금 밖으로 옮기거나 저장된 해석 결과를 쓰는 일)은 `create_task`와 archive 직렬화에 영향을 주므로 **별도 설계 결정**으로 남긴다(§4 항목 6). D4 문서 §8의 문구는 WP6에서 "DB 쓰기는 하나의 짧은 transaction이고, project root 검증과 preset 해석은 `create_task`와 같이 잠금 안에서 한다"로 정정한다.
- [tests/architecture/test_rules.py](../../tests/architecture/test_rules.py): 라우터는 loop·raise·repository/infra/validators/policies import 금지. URI는 명사만. `test_expected_resource_endpoints_exist`는 목록 확인형이라 추가만 하면 된다.

## 3. 작업 단위 (순서대로, 각 단위는 별도 커밋, 각 커밋 시점에 전체 스위트 통과)

노출 순서가 중요하다. **공개 endpoint(WP3)는 읽는 쪽이 TEST_ONLY를 올바르게 표현한 뒤(WP1·WP2)에 연다.**

### WP0 — 기준선
`git status`, 현재 HEAD(`fbffaf7`)의 작업 트리(미추적 `docs/console-gateway-architecture_ko.md`, `scratchpad/`만 있음), `.git/REBASE_HEAD` 잔재와 scratchpad의 외부 worktree 5개(`split/wt1~wt5`)는 **건드리지 않는다**. `tests/`에서 `TaskOut`·진단 item 코드 집합·endpoint 목록을 **고정하는 테스트를 검색**했다(결과: `TaskOut`의 key 집합을 고정하는 테스트와 진단 item 코드 전체 목록·개수를 고정하는 테스트는 없다. `GIT_AVAILABLE`은 개별 항목 단언만, `test_expected_resource_endpoints_exist`는 목록 포함 확인형). 따라서 갱신 대상은 additive 추가뿐이다.

### WP1 — `TaskOut.mode`와 `?mode=` 필터 (G2)
- `TaskOut.mode: str = "WORKFLOW"` additive. `TaskDetailOut`은 상속.
- `validators.py`에 `validate_task_mode_filter(value) -> "WORKFLOW" | "TEST_ONLY" | "ALL"`(기본 `WORKFLOW`, 그 외 422).
- `TaskRepository.list(..., mode=)`, `TaskService.list_tasks(..., mode)`. `GET /tasks`와 `GET /projects/{id}/tasks`에 `mode` query. **`mode` 생략 시 WORKFLOW만**이므로 기존 client가 보는 목록은 TEST_ONLY가 생겨도 변하지 않는다. 지원 값은 `WORKFLOW`·`TEST_ONLY`·`ALL`, 그 외는 422.
- 필터는 SQL의 `WHERE`에 넣어 **`LIMIT/OFFSET` 앞에서** 적용한다(조회 후 파이썬에서 거르지 않는다). 두 기존 endpoint는 배열을 반환하며 total이 없다 — 이 응답 모양은 바꾸지 않는다. total이 있는 새 test-run 목록(WP3)의 `total`과 `has_more`는 **같은 조건(project·mode=TEST_ONLY·status)** 의 count로 계산한다.
- 테스트: 기본은 TEST_ONLY 제외, `mode=TEST_ONLY`, `mode=ALL`, 잘못된 값 422(두 endpoint 모두), `TaskOut.mode`, **페이지 경계**(WORKFLOW 3건과 TEST_ONLY 2건이 섞여 있을 때 `limit`·`offset`이 필터된 집합 안에서 동작하고 TEST_ONLY가 페이지 슬롯을 차지하지 않음). OpenAPI 테스트(URI 명사, GET에 body 없음) 유지.

### WP2 — 리포트·artifact의 `NOT_APPLICABLE`과 test-run 조회 모델
`ReportService` 변경이다(새 서비스 클래스 없음 — `_Clean` sanitizer와 `_tests` 구성을 그대로 쓴다).

- `TaskSummaryOut.mode` 추가. `ReportOut.not_applicable: list[str]`: TEST_ONLY면 `["plan","design_review","implementation","code_review"]`, WORKFLOW면 `[]`. 해당 section 자체는 계속 `None`이지만 "없다"가 아니라 "해당 없다"를 **데이터로** 알려 준다.
- `ArtifactListOut.not_applicable_kinds` 같은 이름의 additive 필드. TEST_ONLY에서 `?kind=PLAN`은 오류가 아니라 빈 목록 + 이 필드. `validate_artifact_kind`는 변경하지 않는다.
- `current_re_evaluation`: TEST_ONLY에서는 DoD를 호출하지 않는다. `ReEvaluationOut`에 `applicable: bool = True`를 추가하고 TEST_ONLY는 `applicable=false`, `all_met=null`, `conditions=[]`, 설명 note. `all_met`이 `bool`에서 `bool | None`이 되는 것이 이 계약의 유일한 타입 완화이며 WORKFLOW 응답에는 영향이 없다.
- `historical_completion`: 변경 없음. 저장된 COMPLETED 전이를 보여 주고 조건 상세는 `UNKNOWN`(E1은 조건을 영속화하지 않는다 — 사실대로 유지).
- `next_actions`: TEST_ONLY 전용 분기. `COMPLETED → "VIEW_RESULT"`(테스트 통과를 알리되 "변경 검토" 문구 없음), `FAILED`는 `failure_reason`별(`TESTS_FAILED` → 실패 목록 확인, `PROJECT_BUSY`/`TEST_POLICY_CHANGED` → 새 run 요청, `CANCELLED` → 새 run). 모든 경우에 새 run은 `POST /projects/{id}/test-runs`로 안내한다.
- `GET /test-runs/{id}` 읽기 모델(`ReportService.test_run(task_id)`): `{run(요약), tests(기존 TestRunOut 재사용), failure_reason, process(B2 요약: lifecycle·tree 상태만, pid/identity 없음), next_actions, sanitization}`. TEST_ONLY가 아니면 `NotFound`. B2 요약이 `executions` 컬럼(`0005`)에서 무엇을 읽을 수 있는지는 착수 시 확인하고 **저장된 값만** 노출한다(조건 상세를 재구성하지 않는다).
- 응답은 기존 `finalize`/크기 상한 계약을 통과해야 한다(새 `P.*` 상한이 필요하면 `policies.py`에 두고 `validate_response_limits`에 포함).
- **호환성 기준(필드를 추가하므로 "응답 전체 바이트 동일"은 기준이 아니다).** 세 가지를 따로 검증한다: (a) WORKFLOW 응답에서 **기존 필드**의 값·타입·의미가 그대로다(기존 report/artifact API 시험이 그대로 통과하고, 변경 전 필드 집합이 새 응답의 부분집합임을 단언), (b) **새 필드**의 정확한 값(WORKFLOW: `not_applicable=[]`, `mode="WORKFLOW"`, `applicable=true`, `not_applicable_kinds=[]`; TEST_ONLY: 위 표의 값), (c) OpenAPI schema에서 `ReEvaluationOut.all_met`이 nullable(`bool | null`)로 선언되고 `applicable`이 있으며, **WORKFLOW의 `all_met`은 실제 응답에서 항상 bool**이다.
- 테스트: 위 각 필드, 종료된 TEST_ONLY의 리포트·artifact(E1 스모크는 예외 없음만 확인했다), TEST_ONLY의 `current_re_evaluation`이 DoD를 호출하지 않음(`evaluate_definition_of_done` spy 0회), sanitizer가 `idempotency_key`를 응답에 싣지 않음.

### WP3 — 공개 endpoint
- `routers/test_runs.py`(새 파일, `main.py`에 `include_router`). 라우터는 얇게: 한 서비스 호출, loop·raise 없음, validators·policies import 없음.
  - `POST /projects/{project_id}/test-runs` → `body: TestRunCreate{idempotency_key: str | None}` → `c.tasks.create_test_run`. 새 run이면 202 + `c.runner.notify()`, replay면 200(알림 없음). body에 다른 필드가 오면 422(`extra="forbid"`).
  - `GET /projects/{project_id}/test-runs` → 새 `TaskService.list_test_runs` + `TaskRepository.test_runs_page`(page+total). `status` 필터 선택.
  - `GET /test-runs/{task_id}` → `c.reports.test_run`.
- 응답 `ProjectTestRunOut{id, project_id, status, mode, replayed, failure_reason, created_at, updated_at}`. **`idempotency_key`는 응답에 싣지 않는다**(비밀로 취급되는 필드명 규칙과 일치).
- 오류 코드는 E1에서 이미 정의됨: `TEST_RUN_ACTIVE`(409, 활성 run id 포함), `IDEMPOTENCY_KEY_REUSED`(409), ARCHIVED → 409, 프로젝트 없음 → 404, 키 형식 → 422. 오류 변환(`AppError` → HTTP)이 이 코드들을 그대로 싣는지 **테스트로 확인**한다.
- 아키텍처 테스트: `test_expected_resource_endpoints_exist`에 세 경로 추가, `POST /tasks`에 `mode`·`idempotency_key`가 없다는 기존 테스트 유지, URI 명사 규칙(`test-runs`) 통과 확인.
- 생성 경로는 §2의 차이 기록대로 **E1의 `create_test_run`을 그대로 호출**한다. POST에 git 탐지·진단·추가 파일 접근을 넣지 않는다.
- API 테스트(MockProvider 하네스, 실제 CLI 없음). 동시성은 서로 다른 세 시나리오를 따로 검증한다:
  1. **같은 키·같은 요청 동시 POST 둘** → 202 신규 한 건과 200 replay 한 건, **Task는 하나**, 두 응답의 id 동일, 하나만 `replayed=false`.
  2. **다른 키 동시 POST 둘**(첫 run이 활성인 동안) → 202 한 건과 409 `TEST_RUN_ACTIVE` 한 건(오류 detail에 활성 run id), Task는 하나.
  3. **같은 키, 정책 지문이 달라진 요청**(첫 run 생성 뒤 project의 test policy를 바꾸고 같은 키로 POST) → 409 `IDEMPOTENCY_KEY_REUSED`(1·2와 별개의 시험).
  나머지: 202→run 완료까지 폴링→200 replay(종료된 run, 같은 키), 취소(기존 endpoint), 목록 페이지네이션(total·has_more·next_offset이 같은 필터), `GET /test-runs/{일반 Task id}` → 404, ARCHIVED 409, 알 수 없는 body 필드 422, 오류 코드가 HTTP 본문에 실림.

### WP4 — gate 만료 sweep (G6)
- `Runner._cancel_expired_test_run_gates()`를 `_recover_rest`에서 `_cancel_idle_tasks` 다음에 호출한다. 후보 조건(가벼운 사전 조회): `Task.mode='TEST_ONLY'`, `status=WAITING_APPROVAL`, `PENDING` approval 중 `valid_until <= now`, running run 없음, 미종료 execution 없음.
- 취소는 **기존** `_cancel_one_idle` 경로를 재사용한다. 이유 문자열을 매개변수로 받게 해(`reason="cancelled"` 기본값 유지) 만료는 `"gate_expired"`로 기록한다. WORKFLOW 호출자는 인자를 넘기지 않아 동작이 불변이다.
- **sweep의 재확인(Task 행 잠금 아래).** 후보 선택 시 본 approval의 **ID**를 기억하고, `work` 안에서 Task 잠금을 쥔 채 다음을 모두 다시 확인한다. 하나라도 어긋나면 **아무것도 바꾸지 않고** 건너뛴다: (1) Task가 아직 `WAITING_APPROVAL`이고 `mode=TEST_ONLY`, (2) **같은 ID**의 approval이 아직 `PENDING`이고 `valid_until <= now`(`now`는 이 시점에 새로 읽음), (3) 활성 run 없음, (4) 미종료 execution 없음, (5) **열린 execution request(PENDING/CLAIMED, 특히 RESUME)가 없음**. approval 행은 sweep에서 **잠그지 않고 일반 SELECT**로만 읽는다(새 lock edge 금지: `_decide_once`가 A→T, `before_spawn`이 T→A로 이미 역전되어 있어 FOR UPDATE를 더하면 순서가 하나 더 생긴다 — D4 §10의 "TEST_ONLY는 새 lock edge를 추가하지 않는다"를 지킨다). READ COMMITTED이므로 Task 잠금을 얻은 뒤의 SELECT는 그 사이 커밋된 결정(DECIDED + RESUME)을 본다.
- **새 결정 쪽의 재확인.** `HumanGateService._decide_once`는 **Task 잠금을 얻은 뒤**(기존 순서 A→T 유지, 새 lock 없음) `task.mode == TEST_ONLY`이면 gate가 여전히 결정 가능한지 다시 확인한다: Task가 `WAITING_APPROVAL`이고, 같은 approval이 여전히 `PENDING`이며 `valid_until > now`(새로 읽은 `now`). 아니면 `Gone("approval expired")`로 거부하며 이 시점에는 아무것도 쓰지 않았으므로 transaction 전체가 롤백된다(결정·상태 변경·RESUME 없음). **이미 저장된 동일 결정의 멱등 재생은 기존 (2) 단계에서 먼저 반환되므로 그대로 유지된다**(재확인은 NEW 결정 경로에만 있다). WORKFLOW Task의 결정 경로는 바꾸지 않는다.
- approval 행 자체는 새 상태를 만들지 않고 그대로 둔다. **착수 시 확인:** 기존 idle-cancel이 WAITING_APPROVAL Task의 PENDING approval을 어떻게 다루는지를 읽고, 만료 취소 후 리포트의 `pending_approvals` 집계·`DECIDE_GATE` 안내가 취소된 Task에서 오도하지 않는지 테스트로 확인한다.
- **PostgreSQL 시험(두 순서를 제어한다).** 시계를 주입해 순서를 고정한다. (가) **유효한 결정이 먼저 확정**: 만료 전에 결정(DECIDED + RESUME) 커밋 → 시계를 만료 뒤로 → sweep → Task는 취소되지 않고 RESUME 요청이 `PENDING`으로 보존된다. (나) **만료 취소가 먼저 확정**: 시계를 만료 뒤로 → sweep으로 `CANCELLED`(reason `gate_expired`) → 결정 경로의 첫 만료 검사는 통과하도록 시계 열을 `[만료 전, 만료 후…]`로 구성한 늦은 결정 → `Gone`, approval은 `PENDING` 그대로, 결정 행·RESUME 없음, Task 상태·`updated_at` 불변. (다) 같은 gate에 대해 결정과 sweep을 `asyncio.gather`로 동시에 돌려 **어느 순서가 이겨도 두 종료 상태 중 하나만** 성립함(`DECIDED + RESUME + 비취소` 또는 `CANCELLED + 결정·RESUME 없음`)을 단언(비결정적 순서, 불변식 시험).
- 그 외 시험: 만료된 PROJECT_DIRTY gate의 TEST_ONLY → `CANCELLED`, 이후 새 POST 성공(parking된 Task는 lock이 없다); 만료 전 pending은 건드리지 않음; 같은 상태의 **WORKFLOW Task는 취소되지 않음**(회귀); sweep 반복 호출 멱등; 열린 RESUME이 있는 Task는 건너뜀; 활성 run·미종료 execution이 있으면 건너뜀.
- **E1에서 직접 검증하지 않은 recovery 분기(결정 5).** `_interrupted_needs_human`과 `_recovery_unsafe`의 TEST_ONLY 완화를 직접 시험한다: (1) TEST_ONLY는 step의 `snapshot_before`와 workspace가 달라도(빌드가 정당하게 파일을 바꿨다) `_interrupted_needs_human`이 snapshot 불일치만으로 gate를 열지 않고, `_recovery_unsafe(retry)`가 snapshot 차이만으로 retry를 거부하지 않는다. (2) **같은 입력의 WORKFLOW Task는 기존 판정 그대로**(snapshot 불일치 → needs human / retry 거부, 회귀). (3) **프로세스 종료가 확정되지 않은 TEST_ONLY는 snapshot 완화와 무관하게 자동 재실행되지 않는다**: 미종료 execution이 있으면 `_recovery_unsafe(retry)`는 거부되고 recovery gate만 열린다(조용한 재실행 없음). 단언은 반환값뿐 아니라 새 execution request/step이 생기지 않음까지 확인한다.

### WP5 — diagnostics 경고 (G8)
- 새 item `CHANGE_TRACKING_MODE`. **기준은 fingerprint가 실제로 고르는 GIT/CONTENT와 같아야 한다**(`git rev-parse --is-inside-work-tree`가 아니다). `infra/workspace_fingerprint.py`에 읽기 전용 `tracking_mode(root, *, timeout)`을 추가하고 기존 `_git_usable`을 그대로 재사용한다(판정 로직을 복제하지 않는다). `_git`이 timeout을 일반 "사용 불가"로 바꾸므로 `subprocess.TimeoutExpired`는 `_GitUnusable`의 하위 예외(`_GitTimeout`)로 구분하여, 기존 호출자의 동작(CONTENT로 fallback)은 그대로 두고 진단만 "판별 불가"를 알 수 있게 한다. 이 변경은 fingerprint 알고리즘·entry·digest를 바꾸지 않으며 기존 `test_workspace_fingerprint` 골든이 그대로 통과해야 한다.
- 표시: **GIT** → `PASS`. **CONTENT가 확인됨**(`.git` 없음, gitfile/linked worktree, 외부 gitdir, `commondir`/`alternates`, `core.worktree`, git 없음/구버전) → `WARN`, `blocks_execution=false`: "이 workspace는 content hash로 측정된다. test run 뒤 빌드 산출물과 사용자 변경을 구별할 수 없어 `DIRTY_UNRESOLVED`가 남을 수 있다." 사유(링크된 worktree인지, git 없음인지)를 cause에 구분해 적는다. **제한 시간 안에 판별할 수 없음**(timeout·busy·deadline·파일 검사 실패) → `UNKNOWN`. 생성은 거부하지 않는다(G8).
- 실행 위치: 기존 `_fs` 경계(worker thread 1개/project, 전역 상한, cooperative timeout)를 사용하는 **별도 stage**로 실행하고, git 하위 프로세스는 stage timeout(`min(item timeout, 남은 시간)`)을 `subprocess.run(timeout=)`으로 받아 강제 종료된다. 판별 불가면 보고서는 partial이므로 캐시하지 않는다. 진단의 "provider·installer·프로젝트 테스트 명령 실행 0회" 불변식을 유지한다. 한계: `_git_usable` 통과 뒤 `ls-files`가 실패해 측정 시 CONTENT로 떨어지는 경우까지는 예측하지 않는다(문서화).
- WP0 검색 결과 item 코드 집합을 고정하는 테스트는 없다. 항목을 추가해도 기존 단언은 영향이 없으며, 새 코드를 모르는 client는 무시해야 한다는 한 줄을 문서에 남긴다.
- 테스트: in-tree `.git` 디렉터리 → PASS, `.git` 없음 → WARN(비 git), **`.git`이 파일인 linked worktree → WARN이며 `compute_fingerprint(...).mode == "CONTENT"`와 일치**(진단과 fingerprint가 같은 판정임을 같은 fixture에서 단언), git 실행 불가 → WARN(CONTENT), git 판별 timeout → UNKNOWN(캐시 안 됨), 전체 deadline 도달 → UNKNOWN, 캐시 키·singleflight 계약 불변.

### WP6 — 문서 (영·한 쌍, `workflow-docs-sync` 사용)
- `docs/workflow/05`(테스트 단계 — TEST_ONLY는 에이전트 없는 테스트), `07`(lease/lock — test run의 lock 규칙), `09`(recovery — gate 만료 sweep, G5), `11`(API 표, 리포트 `NOT_APPLICABLE`, 목록 필터), `03`/`11`의 "구현되지 않음" 문구 제거.
- `README.md`/`README_ko.md`: API 표 세 줄, `?mode=`, "Project Test Run" 절(CONTENT mode 경고 포함). `docs/ARCHITECTURE.md`/`_ko.md`.
- D4 영·한 상태 줄: "E1·E2 구현됨"과 E2 결과 절. 이 파일에 §7(구현 결과와 계획과의 차이)을 추가한다. `implementation-invariants.md`의 TEST_ONLY 불변식 줄 갱신(gate 만료 sweep 포함).
- 영↔한 heading·code fence·링크 일치를 스크립트로 비교. 구현되지 않은 것(D5, 실제 CLI 미검증 등)은 「현재 구현 제한」으로 남긴다.

## 4. 결정 (사용자 확정)

| # | 결정 | 확정 내용 |
|---|---|---|
| 1 | 리포트 필드명 | `conditions` 유지(`historical_conditions`로 바꾸지 않음) |
| 2 | `?mode=` | `GET /tasks`와 `GET /projects/{id}/tasks` 모두 생략 시 WORKFLOW만. `TEST_ONLY`·`ALL` 지원, 잘못된 값 422. 페이지네이션과 total 집계에 같은 필터 |
| 3 | TEST_ONLY의 `current_re_evaluation` | WORKFLOW DoD를 호출하지 않고 `applicable=false`, `all_met=null`, `conditions=[]`. WORKFLOW의 `all_met`은 계속 bool |
| 4 | `/changes` 응답 크기 축소 방식 | **후속 항목.** E2에서는 TEST_ONLY의 `/changes`가 기존 상한 안에서 동작하는지 시험만 한다 |
| 5 | E1에서 직접 검증하지 않은 recovery 분기 | WP4에서 `_interrupted_needs_human`·`_recovery_unsafe`의 TEST_ONLY 분기를 시험하고 WORKFLOW 기존 판정과 종료 미확정 시 자동 재실행 차단을 함께 단언 |
| 6 | **(열린 결정, 후속)** 생성을 엄격한 DB 전용으로 바꾸는 일 | E2에서 하지 않음. §2의 차이 기록 참조. 별도 설계 결정으로 남김 |

## 4.1 변경된 계약의 설계 검토 (계획 확정 전, 작성자 본인의 검토)

이 검토는 구현 전에 변경된 계약만 대상으로 했다. **작성자가 직접 한 검토이며 독립된 검토자의 결과가 아니다.**

1. **결정 경로 재확인(WP4)** — lock 순서는 기존 A→T 그대로이고 새 잠금이 없다. 재확인은 NEW 결정에만 있고 멱등 재생은 앞 단계에서 반환하므로 "이미 저장된 동일 결정" 계약이 유지된다. 재확인이 거부하는 시점에는 아무것도 쓰지 않았으므로 부분 상태가 남지 않는다. 남는 위험: 결정이 먼저 Task 잠금을 얻은 뒤 sweep이 기다리는 경우, sweep은 T 잠금 뒤 읽기에서 DECIDED + RESUME을 보고 건너뛴다(READ COMMITTED). 이 두 방향 모두 §3 WP4 시험이 직접 다룬다.
2. **sweep의 approval 무잠금 읽기** — approval 행은 읽기만 하고 쓰지 않는다. 쓰는 쪽(결정)은 항상 approval과 Task를 모두 잠그므로 sweep이 보는 상태는 결정이 커밋되기 전(PENDING, 이때 결정은 T에서 기다리다 Gone)이거나 후(DECIDED)뿐이다. 찢어진 상태는 없다.
3. **`all_met` nullable(WP2)** — 타입 완화가 WORKFLOW 응답에는 영향이 없으나, 엄격한 타입의 client 코드 생성에는 영향을 줄 수 있다. 이를 문서의 호환성 절에 명시한다. WORKFLOW는 값이 항상 bool임을 시험으로 고정한다.
4. **`tracking_mode`(WP5)** — 판정을 복제하지 않고 `_git_usable`을 재사용하므로 진단과 fingerprint가 어긋날 수 있는 경로는 `_git_usable` 이후의 `ls-files` 실패뿐이며 문서화한다. `_GitTimeout`은 기존 `_GitUnusable` 하위 예외라 기존 `except _GitUnusable` 호출자의 동작이 바뀌지 않는다.
5. **새 endpoint의 오류 표면(WP3)** — 오류 코드는 E1 서비스가 이미 정의했고 새 코드가 없다. 본문의 `idempotency_key`를 응답에 싣지 않는 선택은 sanitizer의 deny 규칙과 일치한다.

## 5. 커밋 계획 (6개, 구현 후 별도 승인 시)

**이 계획서의 승인 범위는 계획서 한 파일의 커밋까지다.** 구현(WP1~WP6)은 작업 트리에 남기고, 아래 분할은 이후 커밋을 지시받을 때 쓰는 제안이다.

1. WP1: `TaskOut.mode`, `?mode=` 필터.
2. WP2: 리포트·artifact `NOT_APPLICABLE`, `GET /test-runs/{id}`용 읽기 모델.
3. WP3: 공개 endpoint 세 개, 아키텍처·API 테스트.
4. WP4: gate 만료 sweep + recovery 완화 직접 테스트.
5. WP5: diagnostics `CHANGE_TRACKING_MODE`.
6. WP6: 영·한 문서와 D4·불변식 갱신.

각 커밋은 (a) targeted 테스트 (b) 아키텍처 규칙 (c) 격리된 worktree 체크아웃의 전체 스위트로 확인한다. 커밋·push는 지시가 있을 때만 한다. 1→2→3 순서는 바꾸지 않는다(WP3이 먼저 나가면 TEST_ONLY 리포트가 거짓 `all_met=false`를 내는 상태가 공개된다).

## 6. 위험과 미확인

- **거짓 실패 리포트(WP2 선행 필요):** 위 §2대로 TEST_ONLY의 현재 `current_re_evaluation`은 `all_met=false`를 낸다. WP2 전에는 endpoint를 열지 않는다.
- **진단 item 추가의 계약 영향(WP5):** 기존 client가 item 목록의 길이나 정확한 코드 집합에 의존하면 깨진다. 저장소의 시험에는 그런 고정이 없음을 확인했으나(WP0), 외부 client는 알 수 없다. 문서에 "알 수 없는 코드는 무시"를 남긴다.
- **D4 "생성은 DB 전용" 문구 불일치:** §2에 기록. E2는 현행 경로 검증을 보존한다(§4 항목 6).
- **gate 만료와 동시 결정 경합(WP4):** Task 행 lock 아래 재확인으로 닫지만, 실제 동시성은 통합 테스트(결정 도착 직전/직후)로만 확인된다.
- **리포트 크기(WP2):** TEST_ONLY는 section이 적어 문제 가능성이 낮으나 `output_tail`이 큰 경우를 상한 테스트에 포함한다.
- **미확인(E1에서 이어짐):** 실제 Claude CLI의 `**/src/test/**` glob, 실제 Gradle/Maven 빌드, POSIX 런타임. 현재 검증은 Windows뿐이며 E2도 동일하다. E2의 API 테스트는 MockProvider·실제 pytest 프로젝트로 수행하며 실제 CLI E2E(`-m e2e_cli`)는 돌리지 않는다.
- **D5 미해결:** test run은 `sys.executable`로 pytest를 돌린다. 대상 프로젝트의 의존성이 그 interpreter에 없으면 `TESTS_FAILED`가 나온다 — 진단의 `PYTHON_INTERPRETER` 항목이 이미 발견값/선택값을 분리해 보여 준다.

## 7. 완료 기준

- 공개 endpoint 세 개가 위 표대로 동작하고 오류 코드가 E1의 것과 일치한다.
- TEST_ONLY Task의 리포트·artifact·상세에서 해당 없는 section이 `NOT_APPLICABLE`(데이터)로 표현되고 거짓 `all_met=false`가 없다.
- 기본 목록은 기존 client에게 변화가 없다(WORKFLOW만).
- 만료된 TEST_ONLY gate가 취소되어 새 run이 가능하고, WORKFLOW Task는 영향이 없다.
- 전체 스위트가 격리 체크아웃에서 통과하고, 실행하지 못한 검증(실제 CLI·Gradle/Maven·POSIX)은 통과로 쓰지 않는다.
- 영·한 문서가 구현과 일치하고 구조 비교를 통과한다.

## 8. 구현 결과와 계획과의 차이 (작업 트리, 미커밋)

- 전체 회귀(unit·architecture·API·integration_pg, 작업 트리에서 실행): **3372 passed, 12 skipped, 7 deselected** (E1 기준 3310에서 +62). 실패 없음. Windows에서만 실행했다.
- WP1~WP6 모두 계획대로 구현했다. 새 시험: `tests/api/test_task_mode_api.py`(9), `test_test_run_reports_api.py`(13), `test_test_runs_api.py`(11), `tests/integration_pg/test_test_run_gate_expiry.py`(15), `tests/unit/test_diagnostics_tracking_mode.py`(13).
- 변이 검사: 결정 쪽 재확인 제거 → 늦은 결정·경합 시험 4건 실패, sweep 쪽 재확인 제거 → 선확정 결정·대기 중 RESUME 시험 2건 실패(원복 확인).
- 계획과 달라진 점: 진단은 별도 `_fs` stage로 실행하며(기존 stage 시간 계산 시험 불변), `GET /tasks` 정렬에 `id` tie-breaker를 더했다. 만료 경합 시험은 시계 주입으로 두 순서를 고정하고, 동시 실행은 불변식 시험으로만 확인했다(어느 쪽이 이기는지는 비결정적이며 실제로는 sweep이 먼저 이겼다).
- 미실행/미검증: 실제 CLI E2E, 실제 Gradle/Maven, POSIX, 큰 workspace의 `/changes`. 진단은 `_git_usable` 이후 `ls-files` 실패로 측정 시 CONTENT가 되는 경우를 예측하지 않는다.
- 남은 결정: 엄격한 DB 전용 생성(§4 항목 6), `/changes` 응답 크기 축소(항목 4).
