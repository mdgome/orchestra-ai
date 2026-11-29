"""Project Test Runs: run the project's own test policy on its shared workspace (D4). A test run is an ordinary task with
mode TEST_ONLY; creating one only records it, the Runner executes it. Cancelling one is the ordinary
POST /tasks/{id}/cancellation-requests."""
import uuid

from fastapi import APIRouter, Body, Depends, Query, Response, status

from app.container import Container
from app.routers.deps import get_container, get_reports
from app.schemas.api import (ProjectTestRunListOut, ProjectTestRunOut, TestRunCreate, build_test_run,
                             build_test_run_list)
from app.schemas.reports import TestRunDetailOut, render_test_run
from app.services.report_service import ReportService

router = APIRouter(tags=["test-runs"])


@router.post("/projects/{project_id}/test-runs", response_model=ProjectTestRunOut,
             status_code=status.HTTP_202_ACCEPTED)
async def create_test_run(project_id: uuid.UUID, response: Response, body: TestRunCreate = Body(default_factory=TestRunCreate),
                          c: Container = Depends(get_container)):
    """202: a new run was recorded. 200: the same idempotency key and request already created this run (`replayed`)."""
    task, replayed = await c.tasks.create_test_run(project_id, idempotency_key=body.idempotency_key)
    if replayed:
        response.status_code = status.HTTP_200_OK
    else:
        c.runner.notify()
    return build_test_run(task, replayed)


@router.get("/projects/{project_id}/test-runs", response_model=ProjectTestRunListOut)
async def list_test_runs(project_id: uuid.UUID, status_filter: str | None = Query(None, alias="status"),
                         limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                         c: Container = Depends(get_container)):
    runs, total = await c.tasks.list_test_runs(project_id, status_filter, limit, offset)
    return build_test_run_list(runs, total, limit, offset)


@router.get("/test-runs/{task_id}", response_model=TestRunDetailOut)
async def read_test_run(task_id: uuid.UUID, reports: ReportService = Depends(get_reports)):
    """One test run as recorded: result, a pid-free process summary and next actions. A task that is not a test run is 404."""
    return render_test_run(await reports.test_run(task_id))
