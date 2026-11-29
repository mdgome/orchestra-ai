"""E2 WP5: the diagnostics item CHANGE_TRACKING_MODE says how WORKSPACE_FINGERPRINT_V1 will measure the workspace, using the very
decision the fingerprint makes (not `git rev-parse --is-inside-work-tree`, which is true in a linked worktree where the
fingerprint falls back to content hashing). CONTENT is a WARN that blocks nothing; "could not be decided in time" is UNKNOWN."""
import subprocess
from pathlib import Path

import pytest

from app.infra import workspace_fingerprint as wf
from app.infra.workspace_fingerprint import TrackingModeUndetermined, compute_fingerprint, tracking_mode
from app.services.diagnostics_service import Status
from tests.unit.test_diagnostics_service import by_code, make, workspace

GIT_AVAILABLE = subprocess.run(["git", "--version"], capture_output=True, check=False).returncode == 0
needs_git = pytest.mark.skipif(not GIT_AVAILABLE, reason="git is not installed")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def repo(tmp_path: Path, name: str = "repo") -> Path:
    root = workspace(tmp_path, name)
    git(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    git(root, "add", "a.txt")
    git(root, "commit", "-q", "-m", "first")
    return root


def linked_worktree(tmp_path: Path) -> Path:
    main = repo(tmp_path, "main")
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked))
    return linked


@needs_git
async def test_a_plain_in_tree_repository_passes_and_is_cached(tmp_path):
    svc, projects, ex, _ = make(tmp_path)
    row = projects.add(repo(tmp_path))
    item = by_code(await svc.diagnose(row.id))["CHANGE_TRACKING_MODE"]
    assert item.status is Status.PASS and not item.blocks_execution and "git" in item.cause
    assert compute_fingerprint(Path(row.workspace_path)).mode == "GIT"
    assert (await svc.diagnose(row.id)).cached is True                      # a decided mode is a complete report
    assert ex.calls == [["git", "--version"]]                               # still only the tool's version probe


async def test_a_directory_without_a_repository_warns_without_blocking(tmp_path):
    svc, projects, _ex, _ = make(tmp_path)
    row = projects.add(workspace(tmp_path))
    report = await svc.diagnose(row.id)
    item = by_code(report)["CHANGE_TRACKING_MODE"]
    assert item.status is Status.WARN and not item.blocks_execution and "content hashing" in item.cause
    assert report.can_start and "CHANGE_TRACKING_MODE" not in report.blockers
    assert compute_fingerprint(Path(row.workspace_path)).mode == "CONTENT"


@needs_git
async def test_a_linked_worktree_is_content_for_the_fingerprint_and_therefore_a_warning_here(tmp_path):
    """`.git` is a FILE here. git itself says it is inside a work tree, yet the fingerprint measures it by content: the
    diagnostics must follow the fingerprint, not git's own answer."""
    linked = linked_worktree(tmp_path)
    assert (linked / ".git").is_file()
    assert git(linked, "rev-parse", "--is-inside-work-tree").strip() == "true"       # what a naive check would have said
    svc, projects, *_ = make(tmp_path)
    item = by_code(await svc.diagnose(projects.add(linked).id))["CHANGE_TRACKING_MODE"]
    assert item.status is Status.WARN and "plain in-tree directory" in item.cause
    assert compute_fingerprint(linked).mode == "CONTENT"


@needs_git
@pytest.mark.parametrize("kind", ["plain", "none", "linked", "core_worktree"])
def test_the_mode_always_equals_the_one_the_fingerprint_chooses(tmp_path, kind):
    if kind == "plain":
        root = repo(tmp_path)
    elif kind == "none":
        root = workspace(tmp_path)
    elif kind == "linked":
        root = linked_worktree(tmp_path)
    else:
        root = repo(tmp_path)
        git(root, "config", "core.worktree", str(root))
    mode, why = tracking_mode(root, timeout=30)
    assert mode == compute_fingerprint(root).mode
    assert (why == "") == (mode == "GIT")


async def test_a_machine_without_a_usable_git_is_content_hashed_and_warns(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "_git_version", lambda: None)
    svc, projects, *_ = make(tmp_path)
    row = projects.add(workspace(tmp_path))
    item = by_code(await svc.diagnose(row.id))["CHANGE_TRACKING_MODE"]
    assert item.status is Status.WARN and "unavailable or too old" in item.cause
    assert compute_fingerprint(Path(row.workspace_path)).mode == "CONTENT"


@needs_git
def test_git_that_does_not_answer_in_time_is_undetermined_not_content(tmp_path):
    root = repo(tmp_path)
    with pytest.raises(TrackingModeUndetermined):
        tracking_mode(root, timeout=0.0001)                              # a real git process cannot finish in 0.1 ms


async def test_a_mode_that_could_not_be_decided_is_unknown_blocks_nothing_and_is_not_cached(tmp_path, monkeypatch):
    def stalled(root, *, timeout):
        raise TrackingModeUndetermined("git config timed out")
    monkeypatch.setattr("app.services.diagnostics_service.tracking_mode", stalled)
    svc, projects, *_ = make(tmp_path)
    report = await svc.diagnose(projects.add(workspace(tmp_path)).id)
    item = by_code(report)["CHANGE_TRACKING_MODE"]
    assert item.status is Status.UNKNOWN and not item.blocks_execution and report.can_start
    assert svc._cache == {}                                              # a partial report is never cached


async def test_a_workspace_that_could_not_be_inspected_gives_an_unknown_mode(tmp_path):
    svc, projects, *_ = make(tmp_path)
    report = await svc.diagnose(projects.add(tmp_path / "gone").id)
    assert by_code(report)["CHANGE_TRACKING_MODE"].status is Status.UNKNOWN


async def test_the_overall_deadline_leaves_the_mode_unknown(tmp_path, monkeypatch):
    from app.validation import policies as P
    monkeypatch.setattr(P, "DIAGNOSTICS_DEADLINE_SECONDS", 0.0)
    svc, projects, *_ = make(tmp_path)
    item = by_code(await svc.diagnose(projects.add(workspace(tmp_path)).id))["CHANGE_TRACKING_MODE"]
    assert item.status is Status.UNKNOWN and svc._cache == {}


@needs_git
def test_the_original_callers_of_git_still_fall_back_to_content_on_a_timeout(tmp_path, monkeypatch):
    """`_GitTimeout` is a `_GitUnusable`: the fingerprint's own fallback to the content walk is unchanged."""
    root = repo(tmp_path)

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 1)
    monkeypatch.setattr(subprocess, "run", slow)
    monkeypatch.setattr(wf, "_git_version", lambda: (2, 45))
    with pytest.raises(wf._GitUnusable):
        wf._git(root, ["status"])
    with pytest.raises(wf._GitTimeout):
        wf._git(root, ["status"])
