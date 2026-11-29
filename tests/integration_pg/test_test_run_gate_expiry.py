"""E2 WP4: (1) a Project Test Run parked on an EXPIRED Human Gate is cancelled by the Runner's recovery pass, and nothing else
is; (2) the race between that cancellation and a late decision cannot leave a half state; (3) the TEST_ONLY branches of the
interrupted-step and retry safety checks that E1 left without a direct test.

Time is injected (`runner._now`, `gates._now`), real PostgreSQL, no agent and no real CLI."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from app.infra.workspace_snapshot import take_snapshot
from app.models.states import STEP_DEVELOP, STEP_TEST
from app.models.tables import Approval, ApprovalDecision, Execution, ExecutionRequest, Project, StateTransition, Task, TaskStep
from app.validation import policies as P
from app.validation.exceptions import Gone
from tests.harness import Harness
from tests.integration_pg.test_test_only_task import PASSING, dirty_project_with_a_run, make_project, project_row


def later() -> datetime:
    """A moment after every approval created now has expired."""
    return datetime.now(UTC) + timedelta(seconds=P.APPROVAL_TTL_SECONDS + 60)


async def rows_of(h: Harness, model, **where):
    async with h.db.transaction() as s:
        return list((await s.execute(select(model).filter_by(**where))).scalars())


async def last_reason(h: Harness, task_id) -> str | None:
    return [t.reason for t in await h.transitions(task_id) if t.kind == "TASK_STATE"][-1]


# --- 1. the sweep ------------------------------------------------------------------------------------------------------------
async def test_an_expired_gate_cancels_the_waiting_test_run_and_a_new_run_can_start(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    assert await h.runner._cancel_expired_test_run_gates() == 0               # not expired yet: untouched
    assert (await h.task(run.id)).status == "WAITING_APPROVAL"
    h.runner._now = later
    assert await h.runner._cancel_expired_test_run_gates() == 1
    task = await h.task(run.id)
    assert task.status == "CANCELLED" and await last_reason(h, run.id) == "gate_expired"
    assert (await project_row(h, project.id)).write_owner_task_id is None
    assert await h.runner._cancel_expired_test_run_gates() == 0               # idempotent: nothing left to cancel
    again, replayed = await h.tasks.create_test_run(project.id)               # the parked run held no lock and no slot
    assert not replayed and again.id != run.id


async def test_the_recovery_pass_runs_the_expiry_sweep_and_reports_it(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    h.runner._now = later
    summary = await h.runner._recover_rest({"requeued": 0})
    assert summary["expired_gates"] == 1 and (await h.task(run.id)).status == "CANCELLED"


async def test_a_workflow_task_on_an_expired_gate_is_not_touched(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    project, _root = await make_project(h, tmp_path, PASSING)
    task = await h.tasks.create_task(requirements="implement add(a, b)", project_id=project.id)
    async with db.transaction() as s:
        await s.execute(update(Task).where(Task.id == task.id).values(status="WAITING_APPROVAL"))
        s.add(Approval(id=uuid.uuid4(), task_id=task.id, type="RECOVERY", status="PENDING", target={}, scope="TASK",
                       request_payload={}, basis={}, checkpoint_step_key="PLAN",
                       valid_until=datetime.now(UTC) - timedelta(days=1)))
    h.runner._now = later
    assert await h.runner._cancel_expired_test_run_gates() == 0
    assert (await h.task(task.id)).status == "WAITING_APPROVAL"


async def test_a_run_with_a_queued_resume_or_a_live_execution_is_skipped(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    [approval] = await h.approvals(run.id)
    h.runner._now = later
    async with db.transaction() as s:                                          # something is queued for the task
        s.add(ExecutionRequest(id=uuid.uuid4(), task_id=run.id, kind="RESUME", status="PENDING"))
    assert await h.runner._cancel_one_idle(run.id, reason="gate_expired", expired_approval_id=approval.id) == 0
    assert (await h.task(run.id)).status == "WAITING_APPROVAL"
    async with db.transaction() as s:
        await s.execute(text("update execution_requests set status='DONE' where task_id=:t"), {"t": run.id})
        s.add(Execution(id=uuid.uuid4(), task_id=run.id, role="TESTER", provider="LOCAL", outcome="STARTING"))
    assert await h.runner._cancel_expired_test_run_gates() == 0                # an unfinished execution: not ours to cancel
    assert (await h.task(run.id)).status == "WAITING_APPROVAL"


# --- 2. the race with a decision ----------------------------------------------------------------------------------------------
async def test_a_valid_decision_that_committed_first_keeps_its_resume(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    [approval] = await h.approvals(run.id)
    assert (await h.decide(approval.id, "APPROVED", "continue", key="k-first")).created
    h.runner._now = later
    # the candidate was chosen BEFORE the decision committed: the decisive check under the task lock must see the decision
    assert await h.runner._cancel_one_idle(run.id, reason="gate_expired", expired_approval_id=approval.id) == 0
    assert await h.runner._cancel_expired_test_run_gates() == 0
    assert (await h.task(run.id)).status == "WAITING_APPROVAL"
    resume = [r for r in await rows_of(h, ExecutionRequest, task_id=run.id) if r.kind == "RESUME"]
    assert [r.status for r in resume] == ["PENDING"]
    [decided] = await h.approvals(run.id)
    assert decided.status == "DECIDED"
    assert await h.run_until_idle() == ["COMPLETED"]                            # and the run still completes


async def test_a_late_decision_after_the_expiry_cancellation_changes_nothing(db, tmp_path):
    """The runner's clock is ahead of the decision's: the decision's own expiry check passes, then it waits for the task row
    and finds the run already cancelled by the sweep. It must be refused with nothing written."""
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    [approval] = await h.approvals(run.id)
    h.runner._now = later
    assert await h.runner._cancel_expired_test_run_gates() == 1
    before = await h.task(run.id)
    transitions = len(await h.transitions(run.id))
    with pytest.raises(Gone):
        await h.decide(approval.id, "APPROVED", "continue", key="k-late")
    after = await h.task(run.id)
    assert (after.status, after.updated_at, after.row_version) == (before.status, before.updated_at, before.row_version)
    [still] = await h.approvals(run.id)
    assert still.status == "PENDING"
    assert await rows_of(h, ApprovalDecision, approval_id=approval.id) == []
    assert [r for r in await rows_of(h, ExecutionRequest, task_id=run.id) if r.kind == "RESUME"] == []
    assert len(await h.transitions(run.id)) == transitions


async def test_an_already_stored_decision_is_still_replayed_after_the_expiry(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    [approval] = await h.approvals(run.id)
    first = await h.decide(approval.id, "APPROVED", "continue", key="k-same")
    h.gates._now = later                                                        # the gate has expired by now
    replay = await h.decide(approval.id, "APPROVED", "continue", key="k-same")  # the same stored decision: idempotent replay
    assert first.created and not replay.created and replay.decision.id == first.decision.id


@pytest.mark.parametrize("round_", range(3))
async def test_a_decision_racing_the_sweep_ends_in_exactly_one_consistent_state(db, tmp_path, round_):
    """Whichever side wins: either (decision stored + RESUME queued + task not cancelled) or (task cancelled + no decision +
    no RESUME). Never a mixture."""
    h = Harness(db, tmp_path / "ws")
    _project, _root, run = await dirty_project_with_a_run(h, tmp_path)
    [approval] = await h.approvals(run.id)
    h.runner._now = later
    swept, decided = await asyncio.gather(h.runner._cancel_expired_test_run_gates(),
                                          h.decide(approval.id, "APPROVED", "continue", key=f"k-race-{round_}"),
                                          return_exceptions=True)
    task = await h.task(run.id)
    decisions = await rows_of(h, ApprovalDecision, approval_id=approval.id)
    resumes = [r for r in await rows_of(h, ExecutionRequest, task_id=run.id) if r.kind == "RESUME"]
    [row] = await h.approvals(run.id)
    if task.status == "CANCELLED":
        assert isinstance(decided, Gone) and swept == 1
        assert decisions == [] and resumes == [] and row.status == "PENDING"
    else:
        assert task.status == "WAITING_APPROVAL" and not isinstance(decided, Exception) and decided.created
        assert swept == 0 and len(decisions) == 1 and [r.status for r in resumes] == ["PENDING"] and row.status == "DECIDED"


# --- 3. interrupted-step safety for a test run (E1 left these branches without a direct test) -----------------------------------
async def interrupted_step(h: Harness, task, step_key, root):
    """A RUNNING step whose starting snapshot is the workspace as it was, followed by a change of the workspace."""
    before = await asyncio.to_thread(take_snapshot, root)
    step = TaskStep(id=uuid.uuid4(), task_id=task.id, plan_revision=task.plan_revision, workflow_iteration=task.workflow_iteration,
                    step_key=step_key, step_attempt=1, status="RUNNING", input_hash="x", snapshot_before=before)
    async with h.db.transaction() as s:
        s.add(step)
    (root / "build_output.txt").write_text("a build legitimately changed the workspace\n", encoding="utf-8")
    return step


async def run_context(h: Harness, task, root):
    from app.services.workflow_service import RunContext
    lease = (await h.leases.acquire(task.id)).lease
    return RunContext(lease, root, workspace_root=root)


async def test_an_interrupted_test_run_is_not_sent_to_a_human_just_because_the_workspace_changed(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    project, root = await make_project(h, tmp_path, PASSING)
    run, _ = await h.tasks.create_test_run(project.id)
    await interrupted_step(h, await h.task(run.id), STEP_TEST, root)
    ctx = await run_context(h, await h.task(run.id), root)
    assert await h.workflow._interrupted_needs_human(ctx, await h.task(run.id), STEP_TEST, True) is False
    assert ctx.parked is False and [a for a in await h.approvals(run.id)] == []       # no recovery gate was opened


async def test_the_same_interruption_of_a_workflow_task_still_needs_a_human(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    project, root = await make_project(h, tmp_path, PASSING)
    task = await h.tasks.create_task(requirements="implement add(a, b)", project_id=project.id)
    async with db.transaction() as s:                                           # the task was DEVELOPING when it was interrupted
        await s.execute(update(Task).where(Task.id == task.id).values(status="DEVELOPING"))
    await interrupted_step(h, await h.task(task.id), STEP_DEVELOP, root)
    ctx = await run_context(h, await h.task(task.id), root)
    assert await h.workflow._interrupted_needs_human(ctx, await h.task(task.id), STEP_DEVELOP, True) is True
    assert ctx.parked is True
    [gate] = await h.approvals(task.id)
    assert "workspace changed during the interrupted step" in gate.request_payload["problem"]


async def retry_approval(step) -> Approval:
    return Approval(id=uuid.uuid4(), task_id=step.task_id, type="RECOVERY", status="DECIDED", scope="STEP",
                    target={"step_id": str(step.id)}, request_payload={}, basis={}, checkpoint_step_key=step.step_key,
                    valid_until=datetime.now(UTC) + timedelta(days=1))


async def test_retry_of_a_test_run_ignores_a_changed_workspace_but_a_workflow_retry_does_not(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    project, root = await make_project(h, tmp_path, PASSING)
    run, _ = await h.tasks.create_test_run(project.id)
    test_step = await interrupted_step(h, await h.task(run.id), STEP_TEST, root)
    async with db.transaction() as s:
        assert await h.workflow._recovery_unsafe(s, await h.task(run.id), await retry_approval(test_step), "retry", root) is None
    other, other_root = await make_project(h, tmp_path, PASSING, name="other")
    task = await h.tasks.create_task(requirements="implement add(a, b)", project_id=other.id)
    dev_step = await interrupted_step(h, await h.task(task.id), STEP_DEVELOP, other_root)
    async with db.transaction() as s:
        why = await h.workflow._recovery_unsafe(s, await h.task(task.id), await retry_approval(dev_step), "retry", other_root)
    assert why == "retry requested but the workspace differs from the step's starting snapshot"


@pytest.mark.parametrize("option", ["retry", "continue"])
async def test_an_unproven_process_stops_the_automatic_rerun_of_a_test_run(db, tmp_path, option):
    """A command of the run that never reported a finish blocks the re-run whatever the snapshot says, and a RESUME that hits
    it only parks the task on a new gate: no step is started and no test command runs."""
    h = Harness(db, tmp_path / "ws")
    project, root = await make_project(h, tmp_path, PASSING)
    run, _ = await h.tasks.create_test_run(project.id)
    step = await interrupted_step(h, await h.task(run.id), STEP_TEST, root)
    async with db.transaction() as s:
        s.add(Execution(id=uuid.uuid4(), task_id=run.id, step_id=step.id, role="TESTER", provider="LOCAL", outcome="STARTING"))
    steps_before = len(await h.steps_of(run.id))
    executions_before = len(await h.executions(run.id))
    requests_before = len(await rows_of(h, ExecutionRequest, task_id=run.id))
    async with db.transaction() as s:
        why = await h.workflow._recovery_unsafe(s, await h.task(run.id), await retry_approval(step), option, root)
    assert why == "a CLI execution is still not proven terminated"
    assert len(await h.steps_of(run.id)) == steps_before and len(await h.executions(run.id)) == executions_before
    assert len(await rows_of(h, ExecutionRequest, task_id=run.id)) == requests_before
    assert (await h.task(run.id)).status == "PENDING" and not (root / "reports").exists()
