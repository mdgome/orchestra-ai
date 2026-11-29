"""E2 WP1: `TaskOut.mode` and the `?mode=` filter of the two task lists. Omitted = WORKFLOW only; TEST_ONLY and ALL are opt-in;
the filter is in the query, so limit/offset page over the filtered set."""
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.container import Container
from app.main import create_app
from app.services.project_service import ProjectService
from tests.api.test_api import assert_envelope
from tests.harness import Harness

PASSING = {"test_ok.py": "def test_ok():\n    assert True\n"}


@pytest.fixture
async def env(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    container = Container(settings=Settings(), db=db, guard=h.guard, executor=None, events=h.events, tasks=h.tasks,
                          gates=h.gates, runner=h.runner, providers={"CLAUDE": h.claude, "CODEX": h.codex})
    app = create_app(container=container, run_preflight=False)
    app.state.container = container
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, h, tmp_path


async def project_of(h: Harness, tmp_path: Path, name: str = "svc"):
    root = tmp_path / "projects" / name
    root.mkdir(parents=True)
    for rel, content in PASSING.items():
        (root / rel).write_text(content, encoding="utf-8")
    return await ProjectService(h.db, None, clone_root=tmp_path / "clones", protected=(h.guard.root,)).create_project(
        name=name, workspace_path=str(root))


async def seed(h: Harness, project, workflow: int, test_runs: int):
    """`workflow` ordinary tasks and `test_runs` finished test runs (a project allows one ACTIVE run, so earlier ones end)."""
    ordinary = [await h.tasks.create_task(requirements=f"task {i}", project_id=project.id) for i in range(workflow)]
    runs = []
    for _ in range(test_runs):
        run, _ = await h.tasks.create_test_run(project.id)
        await h.tasks.request_cancellation(run.id)
        assert await h.runner._cancel_idle_tasks() == 1   # nobody runs it: the idle cancellation ends it
        runs.append(run)
    return ordinary, runs


async def test_the_mode_filter_defaults_to_workflow_and_accepts_test_only_and_all(env):
    client, h, tmp_path = env
    project = await project_of(h, tmp_path)
    ordinary, runs = await seed(h, project, 2, 2)
    ids = lambda r: {t["id"] for t in r.json()}  # noqa: E731
    for base in ("/tasks", f"/projects/{project.id}/tasks"):
        default = await client.get(base)
        assert default.status_code == 200 and ids(default) == {str(t.id) for t in ordinary}
        assert {t["mode"] for t in default.json()} == {"WORKFLOW"}
        only = await client.get(base, params={"mode": "TEST_ONLY"})
        assert ids(only) == {str(t.id) for t in runs} and {t["mode"] for t in only.json()} == {"TEST_ONLY"}
        both = await client.get(base, params={"mode": "ALL"})
        assert ids(both) == {str(t.id) for t in ordinary + runs}
        assert {t["mode"] for t in both.json()} == {"WORKFLOW", "TEST_ONLY"}
        explicit = await client.get(base, params={"mode": "WORKFLOW"})
        assert ids(explicit) == ids(default)


@pytest.mark.parametrize("bad", ["", "test_only", "WORKFLOWS", "ALL ", "1"])
async def test_an_unknown_mode_is_a_422_on_both_lists(env, bad):
    client, h, tmp_path = env
    project = await project_of(h, tmp_path)
    for base in ("/tasks", f"/projects/{project.id}/tasks"):
        error = assert_envelope(await client.get(base, params={"mode": bad}), 422)
        assert error["details"]["allowed"] == ["WORKFLOW", "TEST_ONLY", "ALL"]


async def test_limit_and_offset_page_over_the_filtered_set(env):
    """Three workflow tasks and two test runs interleaved by time: a page of the default list is never shortened by a run."""
    client, h, tmp_path = env
    project = await project_of(h, tmp_path)
    ordinary, runs = await seed(h, project, 3, 2)
    newest_first = [str(t.id) for t in reversed(sorted(ordinary, key=lambda t: t.created_at))]
    for base in ("/tasks", f"/projects/{project.id}/tasks"):
        first = await client.get(base, params={"limit": 2, "offset": 0})
        second = await client.get(base, params={"limit": 2, "offset": 2})
        assert [t["id"] for t in first.json()] == newest_first[:2]
        assert [t["id"] for t in second.json()] == newest_first[2:]            # one task left, not a short page of runs
        beyond = await client.get(base, params={"limit": 2, "offset": 3})
        assert beyond.json() == []
        runs_page = await client.get(base, params={"mode": "TEST_ONLY", "limit": 1, "offset": 1})
        assert len(runs_page.json()) == 1 and runs_page.json()[0]["mode"] == "TEST_ONLY"
        assert {t["id"] for t in (await client.get(base, params={"mode": "TEST_ONLY", "limit": 5})).json()} == \
            {str(t.id) for t in runs}


async def test_the_mode_filter_combines_with_status_and_an_unknown_project_is_still_404(env):
    client, h, tmp_path = env
    project = await project_of(h, tmp_path)
    _ordinary, runs = await seed(h, project, 1, 1)
    cancelled = await client.get("/tasks", params={"mode": "TEST_ONLY", "status": "CANCELLED"})
    assert [t["id"] for t in cancelled.json()] == [str(runs[0].id)]
    assert (await client.get("/tasks", params={"mode": "TEST_ONLY", "status": "PENDING"})).json() == []
    assert_envelope(await client.get("/projects/00000000-0000-0000-0000-000000000000/tasks"), 404)


async def test_task_out_carries_the_mode_and_the_existing_fields_are_unchanged(env):
    client, h, tmp_path = env
    project = await project_of(h, tmp_path)
    created = (await client.post(f"/projects/{project.id}/tasks", json={"requirements": "implement add(a, b)"})).json()
    detail = (await client.get(f"/tasks/{created['id']}")).json()
    assert created["mode"] == "WORKFLOW" and detail["mode"] == "WORKFLOW"
    earlier = {"id", "conversation_id", "project_id", "status", "requirements", "limits", "plan_revision",
               "workflow_iteration", "replan_count", "cli_invocations", "run_seconds", "failure_reason",
               "cancel_requested_at", "profile_version", "profile_hash", "created_at", "updated_at"}
    assert earlier <= set(created) and set(created) - earlier == {"mode"}      # only the one additive field
    run, _ = await h.tasks.create_test_run(project.id)
    assert (await client.get(f"/tasks/{run.id}")).json()["mode"] == "TEST_ONLY"
