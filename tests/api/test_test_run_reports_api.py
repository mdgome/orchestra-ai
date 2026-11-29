"""E2 WP2: how a Project Test Run (mode TEST_ONLY) appears in the report and artifact views, and what stays exactly as it was
for a workflow task. A test run has no plan, review or implementation: those are NOT APPLICABLE (data), not missing; its
completion is not judged by the workflow Definition of Done.

Real pytest runs in a temporary project; no agent and no real CLI."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.container import Container
from app.main import create_app
from app.services.project_service import ProjectService
from app.services.report_service import ReportService
from app.validation import policies as P
from app.validation.exceptions import NotFound
from tests.api.test_api import assert_envelope
from tests.api.test_reports_api import run as workflow_run
from tests.harness import Harness

PASSING = {"test_ok.py": "def test_ok():\n    assert True\n"}
FAILING = {"test_bad.py": "def test_bad():\n    assert False\n"}
KEY = "idem-key-ABC-123456"
WORKFLOW_REPORT_KEYS = {"task", "outcome", "outcome_note", "plan", "design_review", "implementation", "tests", "code_review",
                        "iterations", "human_gates", "historical_completion", "current_re_evaluation", "last_transition",
                        "next_actions", "runtime", "sanitization"}
WORKFLOW_RE_EVALUATION_KEYS = {"evaluated_at", "evaluation_basis", "all_met", "conditions", "note"}


async def project_of(h: Harness, tmp_path: Path, files: dict, name: str = "svc"):
    root = tmp_path / "projects" / name
    root.mkdir(parents=True)
    for rel, content in files.items():
        (root / rel).write_text(content, encoding="utf-8")
    return await ProjectService(h.db, None, clone_root=tmp_path / "clones", protected=(h.guard.root,)).create_project(
        name=name, workspace_path=str(root))


def client_for(db, h: Harness):
    container = Container(settings=Settings(), db=db, guard=h.guard, executor=None, events=h.events, tasks=h.tasks,
                          gates=h.gates, runner=h.runner, providers={"CLAUDE": h.claude, "CODEX": h.codex},
                          reports=ReportService(db))
    app = create_app(container=container, run_preflight=False)
    app.state.container = container
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), app


async def finished_run(db, tmp_path, files, *, key=None):
    h = Harness(db, tmp_path / "ws")
    project = await project_of(h, tmp_path, files)
    run, _ = await h.tasks.create_test_run(project.id, idempotency_key=key)
    outcome = await h.run_until_idle()
    client, app = client_for(db, h)
    return client, app, h, project, run, outcome


async def test_a_passing_test_run_reports_what_does_not_apply_instead_of_leaving_it_missing(db, tmp_path, monkeypatch):
    client, _app, h, project, run, outcome = await finished_run(db, tmp_path, PASSING, key=KEY)
    assert outcome == ["COMPLETED"]

    def must_not_run(*_a, **_k):
        raise AssertionError("the workflow Definition of Done is not applied to a test run")
    monkeypatch.setattr("app.services.report_service.evaluate_definition_of_done", must_not_run)

    report = (await client.get(f"/tasks/{run.id}/report")).json()
    assert report["task"]["mode"] == "TEST_ONLY" and report["outcome"] == "COMPLETED"
    assert report["not_applicable"] == ["plan", "design_review", "implementation", "code_review"]
    assert all(report[s] is None for s in report["not_applicable"])
    assert report["tests"]["passed"] is True and report["tests"]["run_by"] == "ORCHESTRATOR"
    assert report["tests"]["orchestrator_run"]["recorded"] is True
    evaluation = report["current_re_evaluation"]
    assert evaluation["applicable"] is False and evaluation["all_met"] is None and evaluation["conditions"] == []
    assert "Not applicable" in evaluation["note"]
    assert report["historical_completion"]["recorded"] is True and report["historical_completion"]["conditions"] == "UNKNOWN"
    assert [a["code"] for a in report["next_actions"]] == ["VIEW_RESULT"]
    assert f"/projects/{project.id}/test-runs" in report["next_actions"][0]["text"]
    assert "review the changes yourself" not in report["outcome_note"]          # the workflow wording does not apply
    assert KEY not in json.dumps(report)                                         # the client's idempotency key never leaves


async def test_the_artifacts_of_a_test_run_are_its_test_step_only_and_the_other_kinds_are_marked_not_applicable(db, tmp_path):
    client, _app, h, _project, run, _ = await finished_run(db, tmp_path, PASSING, key=KEY)
    listing = (await client.get(f"/tasks/{run.id}/artifacts")).json()
    assert {i["kind"] for i in listing["items"]} == {"TEST"} and listing["total"] == 1
    assert listing["not_applicable_kinds"] == ["PLAN", "DESIGN_REVIEW", "DEVELOP", "CODE_REVIEW"]
    plan = (await client.get(f"/tasks/{run.id}/artifacts", params={"kind": "PLAN"})).json()
    assert plan["items"] == [] and plan["total"] == 0 and "PLAN" in plan["not_applicable_kinds"]      # not an error
    artifact = (await client.get(f"/tasks/{run.id}/artifacts/{listing['items'][0]['id']}")).json()
    assert artifact["kind"] == "TEST" and artifact["status"] == "SUCCEEDED" and KEY not in json.dumps(artifact)
    assert_envelope(await client.get(f"/tasks/{run.id}/artifacts", params={"kind": "NOPE"}), 422)


async def test_a_failed_test_run_points_at_its_result_and_a_cancelled_one_at_a_new_run(db, tmp_path):
    client, _app, h, project, run, outcome = await finished_run(db, tmp_path, FAILING)
    assert outcome == ["FAILED"]
    report = (await client.get(f"/tasks/{run.id}/report")).json()
    assert report["task"]["failure_reason"] == P.TEST_RUN_TESTS_FAILED and report["tests"]["passed"] is False
    assert [a["code"] for a in report["next_actions"]] == ["INSPECT_TEST_RESULT"]
    assert report["current_re_evaluation"]["applicable"] is False

    again, _ = await h.tasks.create_test_run(project.id)
    await h.tasks.request_cancellation(again.id)
    assert await h.run_until_idle() == ["CANCELLED"]
    cancelled = (await client.get(f"/tasks/{again.id}/report")).json()
    assert cancelled["outcome"] == "CANCELLED" and cancelled["tests"] is None
    assert [a["code"] for a in cancelled["next_actions"]] == ["START_NEW_TEST_RUN"]


@pytest.mark.parametrize("reason,code", [(P.TEST_RUN_TESTS_FAILED, "INSPECT_TEST_RESULT"),
                                         (P.TEST_RUN_NO_JUNIT, "INSPECT_TEST_RESULT"),
                                         (P.TEST_RUN_TOO_FEW_TESTS, "INSPECT_TEST_RESULT"),
                                         (P.TEST_RUN_TESTS_TIMEOUT, "INSPECT_TEST_RESULT"),
                                         (P.TEST_RUN_PROJECT_BUSY, "RETRY_TEST_RUN"),
                                         (P.TEST_RUN_TEST_POLICY_CHANGED, "START_NEW_TEST_RUN"),
                                         (P.TEST_RUN_CANCEL_REQUESTED, "START_NEW_TEST_RUN")])
def test_the_next_action_of_a_failed_test_run_follows_its_failure_reason(reason, code):
    task = SimpleNamespace(status="FAILED", failure_reason=reason, project_id="p1")
    (action,) = ReportService._test_run_final_actions(task)
    assert action["code"] == code and "/projects/p1/test-runs" in action["text"]


async def test_a_workflow_task_keeps_every_existing_field_and_gets_the_exact_new_values(db, tmp_path):
    h_client, h, task = await workflow_run(db, tmp_path)
    report = (await h_client.get(f"/tasks/{task.id}/report")).json()
    assert WORKFLOW_REPORT_KEYS <= set(report) and set(report) - WORKFLOW_REPORT_KEYS == {"not_applicable"}
    assert report["not_applicable"] == [] and report["task"]["mode"] == "WORKFLOW"
    evaluation = report["current_re_evaluation"]
    assert WORKFLOW_RE_EVALUATION_KEYS <= set(evaluation) and set(evaluation) - WORKFLOW_RE_EVALUATION_KEYS == {"applicable"}
    assert evaluation["applicable"] is True and isinstance(evaluation["all_met"], bool) and evaluation["conditions"]
    assert report["plan"] is not None and report["code_review"] is not None             # still present for a workflow task
    assert [a["code"] for a in report["next_actions"]] == ["REVIEW_CHANGES"]
    listing = (await h_client.get(f"/tasks/{task.id}/artifacts")).json()
    assert listing["not_applicable_kinds"] == [] and {i["kind"] for i in listing["items"]} >= {"PLAN", "TEST"}


async def test_the_openapi_declares_all_met_nullable_and_the_new_fields():
    schemas = create_app(run_preflight=False).openapi()["components"]["schemas"]
    all_met = schemas["ReEvaluationOut"]["properties"]["all_met"]
    assert {t.get("type") for t in all_met["anyOf"]} == {"boolean", "null"}
    assert "applicable" in schemas["ReEvaluationOut"]["properties"]
    assert "not_applicable" in schemas["ReportOut"]["properties"] and "mode" in schemas["TaskSummaryOut"]["properties"]
    assert "not_applicable_kinds" in schemas["ArtifactListOut"]["properties"]


async def test_the_test_run_read_model_summarises_the_result_and_hides_process_identity(db, tmp_path):
    client, _app, h, _project, run, _ = await finished_run(db, tmp_path, PASSING, key=KEY)
    detail = await ReportService(db).test_run(run.id)
    assert detail["run"]["mode"] == "TEST_ONLY" and detail["run"]["status"] == "COMPLETED"
    assert detail["tests"]["passed"] is True and detail["tests"]["orchestrator_run"]["recorded"] is True
    process = detail["process"]
    assert process["commands"] >= 1 and process["unfinished"] == 0 and process["finished"] == process["commands"]
    assert set(process) == {"commands", "finished", "unfinished", "terminated_recorded"}        # no pid, no create time
    assert KEY not in json.dumps(detail, default=str)
    ordinary = await h.tasks.create_task(requirements="implement add(a, b)")
    with pytest.raises(NotFound):
        await ReportService(db).test_run(ordinary.id)
