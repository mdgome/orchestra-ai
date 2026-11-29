"""E2 WP3: the public Project Test Run endpoints over HTTP, against a real database and a real (temporary) pytest project.

POST /projects/{id}/test-runs (202 new / 200 replay), GET /projects/{id}/test-runs, GET /test-runs/{id}, and the ordinary
cancellation endpoint. No agent and no real CLI runs: a test run never calls a provider."""
import asyncio
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.container import Container
from app.main import create_app
from app.services.project_service import ProjectService
from app.services.report_service import ReportService
from tests.api.test_api import assert_envelope
from tests.harness import Harness

PASSING = {"test_ok.py": "def test_ok():\n    assert True\n"}
KEY = "idem-key-ABC-123456"
ZERO = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
async def env(db, tmp_path):
    h = Harness(db, tmp_path / "ws")
    service = ProjectService(db, None, clone_root=tmp_path / "clones", protected=(h.guard.root,))
    container = Container(settings=Settings(), db=db, guard=h.guard, executor=None, events=h.events, tasks=h.tasks,
                          gates=h.gates, runner=h.runner, providers={"CLAUDE": h.claude, "CODEX": h.codex},
                          projects=service, reports=ReportService(db))
    app = create_app(container=container, run_preflight=False)
    app.state.container = container
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, h, service, tmp_path


async def make_project(service: ProjectService, tmp_path: Path, files: dict = PASSING, name: str = "svc"):
    root = tmp_path / "projects" / name
    root.mkdir(parents=True)
    for rel, content in files.items():
        (root / rel).write_text(content, encoding="utf-8")
    return await service.create_project(name=name, workspace_path=str(root))


def no_agent_ran(h: Harness) -> None:
    assert h.claude.calls == [] and h.codex.calls == []


async def test_a_new_run_is_202_a_repeat_of_the_same_request_is_200_and_a_run_is_followed_to_completion(env):
    client, h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    created = await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": KEY})
    assert created.status_code == 202, created.text
    run = created.json()
    assert run["mode"] == "TEST_ONLY" and run["status"] == "PENDING" and run["replayed"] is False
    assert run["project_id"] == str(project.id) and KEY not in created.text and "idempotency" not in created.text
    again = await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": KEY})
    assert again.status_code == 200 and again.json()["id"] == run["id"] and again.json()["replayed"] is True

    assert await h.run_until_idle() == ["COMPLETED"]
    no_agent_ran(h)
    detail = await client.get(f"/test-runs/{run['id']}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["run"]["status"] == "COMPLETED" and body["run"]["mode"] == "TEST_ONLY"
    assert body["tests"]["passed"] is True and body["process"]["unfinished"] == 0 and KEY not in detail.text
    finished_replay = await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": KEY})
    assert finished_replay.status_code == 200 and finished_replay.json()["status"] == "COMPLETED"
    assert finished_replay.json()["id"] == run["id"]
    next_run = await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "another-key-2"})
    assert next_run.status_code == 202 and next_run.json()["id"] != run["id"]


async def test_the_body_is_optional_and_only_an_idempotency_key_is_accepted(env):
    client, _h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    for extra in ({"command": ["rm", "-rf", "/"]}, {"cwd": "/"}, {"env": {"A": "1"}}, {"interpreter": "python"},
                  {"test_policy": {"preset": "pytest"}}, {"mode": "WORKFLOW"}):
        assert_envelope(await client.post(f"/projects/{project.id}/test-runs", json=extra), 422)
    assert (await client.get(f"/projects/{project.id}/test-runs")).json()["total"] == 0           # nothing was created
    assert_envelope(await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": " bad key "}), 422)
    assert (await client.post(f"/projects/{project.id}/test-runs")).status_code == 202            # no body at all is fine


async def test_error_codes_reach_the_http_body(env):
    client, _h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    first = (await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "k-first"})).json()
    busy = assert_envelope(await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "k-second"}), 409,
                           "TEST_RUN_ACTIVE")
    assert busy["details"]["test_run_id"] == first["id"]
    assert_envelope(await client.post(f"/projects/{ZERO}/test-runs"), 404)
    archived = await make_project(service, tmp_path, name="old")
    assert (await client.patch(f"/projects/{archived.id}", json={"status": "ARCHIVED"})).status_code == 200
    assert_envelope(await client.post(f"/projects/{archived.id}/test-runs"), 409)
    assert_envelope(await client.get(f"/projects/{ZERO}/test-runs"), 404)


async def test_the_same_key_and_request_racing_makes_one_run_a_202_and_a_200(env):
    client, _h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    responses = await asyncio.gather(*[client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "race-1"})
                                       for _ in range(2)])
    assert sorted(r.status_code for r in responses) == [200, 202]
    assert len({r.json()["id"] for r in responses}) == 1
    assert sorted(r.json()["replayed"] for r in responses) == [False, True]
    assert (await client.get(f"/projects/{project.id}/test-runs")).json()["total"] == 1


async def test_different_keys_racing_while_no_run_is_active_make_one_run_and_one_409(env):
    client, _h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    responses = await asyncio.gather(*[client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": k})
                                       for k in ("race-a", "race-b")])
    assert sorted(r.status_code for r in responses) == [202, 409]
    loser = next(r for r in responses if r.status_code == 409)
    winner = next(r for r in responses if r.status_code == 202)
    assert loser.json()["error"]["code"] == "TEST_RUN_ACTIVE"
    assert loser.json()["error"]["details"]["test_run_id"] == winner.json()["id"]
    assert (await client.get(f"/projects/{project.id}/test-runs")).json()["total"] == 1


async def test_the_same_key_after_the_project_policy_changed_is_a_409_key_reuse(env):
    client, _h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    first = await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "policy-key"})
    assert first.status_code == 202
    changed = await client.patch(f"/projects/{project.id}", json={"test_policy": {"preset": "pytest", "min_tests_executed": 2}})
    assert changed.status_code == 200, changed.text
    reused = assert_envelope(await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "policy-key"}),
                             409, "IDEMPOTENCY_KEY_REUSED")
    assert reused["details"]["test_run_id"] == first.json()["id"]
    # a different key is judged by the other rule: the first run is still active
    assert_envelope(await client.post(f"/projects/{project.id}/test-runs", json={"idempotency_key": "policy-key-2"}),
                    409, "TEST_RUN_ACTIVE")


async def test_a_test_run_is_cancelled_with_the_ordinary_endpoint_and_the_next_run_can_start(env):
    client, h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    run = (await client.post(f"/projects/{project.id}/test-runs")).json()
    cancel = await client.post(f"/tasks/{run['id']}/cancellation-requests")
    assert cancel.status_code == 202 and cancel.json()["mode"] == "TEST_ONLY"
    assert await h.run_until_idle() == ["CANCELLED"]
    body = (await client.get(f"/test-runs/{run['id']}")).json()
    assert body["run"]["status"] == "CANCELLED" and body["tests"] is None
    assert [a["code"] for a in body["next_actions"]] == ["START_NEW_TEST_RUN"]
    assert (await client.post(f"/projects/{project.id}/test-runs")).status_code == 202


async def test_the_list_pages_with_a_total_that_follows_the_same_filters(env):
    client, h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    ids = []
    for _ in range(3):
        run = (await client.post(f"/projects/{project.id}/test-runs")).json()
        await client.post(f"/tasks/{run['id']}/cancellation-requests")
        assert await h.run_until_idle() == ["CANCELLED"]
        ids.append(run["id"])
    other = await make_project(service, tmp_path, name="other")
    await client.post(f"/projects/{other.id}/test-runs")                       # another project's run is never listed
    await h.tasks.create_task(requirements="implement add(a, b)", project_id=project.id)   # nor is a workflow task
    first = (await client.get(f"/projects/{project.id}/test-runs", params={"limit": 2})).json()
    assert first["total"] == 3 and first["returned"] == 2 and first["has_more"] is True and first["next_offset"] == 2
    assert [i["id"] for i in first["items"]] == list(reversed(ids))[:2]
    second = (await client.get(f"/projects/{project.id}/test-runs", params={"limit": 2, "offset": first["next_offset"]})).json()
    assert second["returned"] == 1 and second["has_more"] is False and second["next_offset"] is None
    assert second["items"][0]["id"] == ids[0]
    cancelled = (await client.get(f"/projects/{project.id}/test-runs", params={"status": "CANCELLED"})).json()
    assert cancelled["total"] == 3
    none = (await client.get(f"/projects/{project.id}/test-runs", params={"status": "PENDING"})).json()
    assert none["total"] == 0 and none["items"] == [] and none["has_more"] is False


async def test_a_task_that_is_not_a_test_run_is_404_at_the_test_run_endpoint(env):
    client, h, service, tmp_path = env
    project = await make_project(service, tmp_path)
    ordinary = await h.tasks.create_task(requirements="implement add(a, b)", project_id=project.id)
    assert_envelope(await client.get(f"/test-runs/{ordinary.id}"), 404)
    assert_envelope(await client.get(f"/test-runs/{ZERO}"), 404)
    assert (await client.get(f"/tasks/{ordinary.id}")).status_code == 200                  # still an ordinary task


async def test_the_changes_of_a_finished_test_run_are_readable_and_name_what_the_run_left_behind(db, tmp_path):
    """The Changes view works for a test run as for any task: it compares the workspace with the baseline the run took. A
    test that writes a file leaves that file as an addition, and the answer stays within the existing response limits."""
    from app.services.change_service import ChangeService
    h = Harness(db, tmp_path / "ws")
    service = ProjectService(db, None, clone_root=tmp_path / "clones", protected=(h.guard.root,))
    writer = {"test_ok.py": ("from pathlib import Path\n\n\ndef test_ok():\n"
                             "    Path(__file__).with_name('byproduct.txt').write_text('x')\n    assert True\n")}
    project = await make_project(service, tmp_path, writer)
    container = Container(settings=Settings(), db=db, guard=h.guard, executor=None, events=h.events, tasks=h.tasks,
                          gates=h.gates, runner=h.runner, providers={"CLAUDE": h.claude, "CODEX": h.codex},
                          projects=service, reports=ReportService(db), changes=ChangeService(db))
    app = create_app(container=container, run_preflight=False)
    app.state.container = container
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        run = (await client.post(f"/projects/{project.id}/test-runs")).json()
        assert await h.run_until_idle() == ["COMPLETED"]
        changes = await client.get(f"/tasks/{run['id']}/changes")
        assert changes.status_code == 200, changes.text
        assert len(changes.content) < 1024 * 1024
        assert "byproduct.txt" in changes.text


async def test_the_openapi_has_the_three_endpoints_and_post_tasks_still_takes_no_mode(env):
    client, *_ = env
    spec = (await client.get("/openapi.json")).json()
    assert "post" in spec["paths"]["/projects/{project_id}/test-runs"] and "get" in spec["paths"]["/projects/{project_id}/test-runs"]
    assert "get" in spec["paths"]["/test-runs/{task_id}"]
    assert "mode" not in spec["components"]["schemas"]["TaskCreate"]["properties"]
    assert set(spec["components"]["schemas"]["TestRunCreate"]["properties"]) == {"idempotency_key"}
