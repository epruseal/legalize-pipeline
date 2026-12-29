"""Run the shell steps of the workflows with real and failed commands (#93, #99, #108, #110, #118, #137).

Each test reads the step script from the workflow YAML and runs it with ``bash -e``.
GitHub Actions uses that command for a ``run`` step without ``shell`` on Linux.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from precedents.git_engine import commit_precedent
from tests.git_fault import (FAILURES, assert_maintenance_ended, damage_head_ref, git, make_maintenance_due, new_repo,
                             wrap_git)
from tests.test_python_version import minimum_versions, self_hosted_workflows

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
PUSH_WORKFLOWS = ["daily-admrule-update.yml", "daily-laws-update.yml",
                  "daily-ordinance-update.yml", "daily-precedent-update.yml"]
STALE_STEP = "Remove stale metadata.json and stats.json from precedent repo"
LENGTH_STEP = "Validate filename byte-length invariant (NAME_MAX)"
# Exit status of bash for each failure action in FAILURES.
FAILURE_STATUS = {"kill -KILL $$": "137", "kill -TERM $$": "143", "exit 128": "128"}
assert sorted(FAILURE_STATUS) == sorted(action for action, _ in FAILURES)
# A git log that prints one line and then fails must not push either.
LOG_FAILURE_STATUS = {**FAILURE_STATUS, "echo 0123abc partial; exit 128": "128"}


def load(name: str) -> dict:
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def steps(name: str) -> list[dict]:
    (job,) = load(name)["jobs"].values()
    return job["steps"]


def step_script(name: str, *, title: str | None = None, command: str | None = None) -> str:
    """Return the run script of the one step with this name or command."""
    (step,) = [s for s in steps(name)
               if (title is not None and s.get("name") == title)
               or (command is not None and command in s.get("run", ""))]
    # The test runs `bash -e`, the command of a run step without `shell`.
    assert "shell" not in step
    return step["run"]


def run_step(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-e", "-c", script], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, **env})


@pytest.fixture
def identity(monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


def clone_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    """Return a clone that tracks origin/main and its bare origin, both at one commit."""
    seed = new_repo(tmp_path / "seed", commit="initial")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    return work, origin


def origin_tip(origin: Path) -> str:
    return git(origin, "rev-parse", "refs/heads/main")


# --- push step -------------------------------------------------------------------------


@pytest.mark.parametrize("workflow", PUSH_WORKFLOWS)
def test_push_step_skips_without_new_commits(tmp_path, identity, workflow):
    work, origin = clone_with_origin(tmp_path)
    before = origin_tip(origin)
    result = run_step(step_script(workflow, command="git push"), work)
    assert result.returncode == 0, result.stderr
    assert "No new commits to push" in result.stdout
    assert origin_tip(origin) == before


@pytest.mark.parametrize("workflow", PUSH_WORKFLOWS)
def test_push_step_pushes_new_commits(tmp_path, identity, workflow):
    work, origin = clone_with_origin(tmp_path)
    git(work, "commit", "-q", "--allow-empty", "-m", "update")
    result = run_step(step_script(workflow, command="git push"), work)
    assert result.returncode == 0, result.stderr
    assert "No new commits to push" not in result.stdout
    assert origin_tip(origin) == git(work, "rev-parse", "HEAD")


@pytest.mark.parametrize("action", LOG_FAILURE_STATUS)
@pytest.mark.parametrize("workflow", PUSH_WORKFLOWS)
def test_push_step_fails_when_git_log_fails(tmp_path, identity, monkeypatch, workflow, action):
    # #93: before, an empty output from a failed `git log` read as "no new commits".
    work, origin = clone_with_origin(tmp_path)
    git(work, "commit", "-q", "--allow-empty", "-m", "update")
    before = origin_tip(origin)
    wrap_git(tmp_path, monkeypatch, '*" log origin/main..HEAD "*', action)
    result = run_step(step_script(workflow, command="git push"), work)
    assert result.returncode != 0
    assert "No new commits to push" not in result.stdout
    assert f"::error::Cannot list the commits to push: git log exited with status {LOG_FAILURE_STATUS[action]}" in result.stdout
    assert origin_tip(origin) == before


@pytest.mark.parametrize("workflow", PUSH_WORKFLOWS)
def test_push_step_fails_on_a_damaged_remote_reference(tmp_path, identity, workflow):
    work, origin = clone_with_origin(tmp_path)
    git(work, "commit", "-q", "--allow-empty", "-m", "update")
    before = origin_tip(origin)
    git(work, "pack-refs", "--all")
    (work / ".git" / "packed-refs").write_text("garbage\n")
    result = run_step(step_script(workflow, command="git push"), work)
    assert result.returncode != 0
    assert "No new commits to push" not in result.stdout
    assert "::error::Cannot list the commits to push: git log exited with status 128" in result.stdout
    assert origin_tip(origin) == before


# --- stale metadata step ---------------------------------------------------------------


def precedent_repo(tmp_path: Path, *, tracked: bool, ignored: bool) -> Path:
    repo = new_repo(tmp_path / "precedent-kr", commit="initial")
    if ignored:
        (repo / ".gitignore").write_text("metadata.json\nstats.json\n")
        git(repo, "add", ".gitignore")
    if tracked:
        for name in ("metadata.json", "stats.json"):
            (repo / name).write_text("{}\n")
        git(repo, "add", "-f", "metadata.json", "stats.json")
    if ignored or tracked:
        git(repo, "commit", "-q", "-m", "fixture")
    return repo


def tracked(repo: Path) -> set[str]:
    return set(git(repo, "ls-files").splitlines())


def committed(repo: Path) -> set[str]:
    return set(git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())


def run_stale_step(repo: Path) -> subprocess.CompletedProcess:
    return run_step(step_script("daily-precedent-update.yml", title=STALE_STEP), repo,
                    PIPELINE_REPO=str(WORKFLOWS.parents[1]), PRECEDENT_KR_REPO=str(repo))


def test_stale_step_removes_tracked_files(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    before = git(repo, "rev-parse", "HEAD")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert git(repo, "rev-parse", "HEAD^") == before
    assert tracked(repo) == {".gitignore"}
    assert (repo / ".gitignore").read_text().splitlines() == ["metadata.json", "stats.json"]


def test_stale_step_ends_after_the_maintenance(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    make_maintenance_due(repo)
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert_maintenance_ended(repo)


def test_stale_step_keeps_an_untracked_and_ignored_repository(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=False, ignored=True)
    before = git(repo, "rev-parse", "HEAD")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert "metadata.json/stats.json already absent and gitignored" in result.stdout
    assert git(repo, "rev-parse", "HEAD") == before


def test_stale_step_ignores_untracked_files(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=False, ignored=False)
    before = git(repo, "rev-parse", "HEAD")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert git(repo, "rev-parse", "HEAD^") == before
    assert tracked(repo) == {".gitignore"}


@pytest.mark.parametrize("action", FAILURE_STATUS)
def test_stale_step_fails_when_ls_files_fails(tmp_path, identity, monkeypatch, action):
    # #93: before, every `ls-files` failure read as "not tracked".
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    before = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, '*" ls-files --error-unmatch "*', action)
    result = run_stale_step(repo)
    assert result.returncode != 0
    assert ("::error::Cannot read the Git index for metadata.json: "
            f"git ls-files exited with status {FAILURE_STATUS[action]}") in result.stdout
    assert git(repo, "rev-parse", "HEAD") == before
    assert {"metadata.json", "stats.json"} <= tracked(repo)


def test_stale_step_fails_on_a_damaged_index(tmp_path, identity):
    # The files are tracked and also in .gitignore. Before #93, a failed ls-files made the
    # step report "already absent and gitignored" and end with 0.
    repo = precedent_repo(tmp_path, tracked=True, ignored=True)
    before = git(repo, "rev-parse", "HEAD")
    ignore = (repo / ".gitignore").read_text()
    (repo / ".git" / "index").write_bytes(b"garbage")
    result = run_stale_step(repo)
    assert result.returncode != 0
    assert ("::error::Cannot read the Git index for metadata.json: "
            "git ls-files exited with status 128") in result.stdout
    assert "index file" in result.stdout  # Git's own message
    assert "already absent" not in result.stdout
    assert git(repo, "rev-parse", "HEAD") == before
    assert (repo / ".gitignore").read_text() == ignore


@pytest.mark.parametrize("cut", ["issue-60-bytes", "inside-the-last-name", "in-zero-file-times", "in-untracked-cache"])
def test_stale_step_fails_on_a_truncated_index(tmp_path, identity, cut):
    # #110: Git reads these indexes with status 0 or 1. Before, the step reported "already absent",
    # or it committed stats.json under the name stats.js.
    repo = precedent_repo(tmp_path, tracked=True, ignored=True)
    if cut == "in-zero-file-times":
        # read-tree writes zero file times, so the cut index ends in zeros.
        git(repo, "read-tree", "--empty")
        git(repo, "read-tree", "HEAD")
    if cut == "in-untracked-cache":
        # The entries stay complete, and the cut index ends in the zeros of this extension.
        git(repo, "update-index", "--untracked-cache")
        git(repo, "update-index", "--force-write-index")
    before = git(repo, "rev-parse", "HEAD")
    ignore = (repo / ".gitignore").read_text()
    index = repo / ".git" / "index"
    data = index.read_bytes()
    length = {"issue-60-bytes": 60, "inside-the-last-name": data.index(b"stats.json") + len("stats.js"),
              "in-zero-file-times": 32,
              "in-untracked-cache": data.find(bytes(20), data.find(b"UNTR")) + 20}[cut]
    assert length < len(data)
    index.write_bytes(data[:length])
    lookup = subprocess.run(["git", "ls-files", "--error-unmatch", "metadata.json"], cwd=repo, capture_output=True)
    assert lookup.returncode == (0 if cut in ("inside-the-last-name", "in-untracked-cache") else 1)
    result = run_stale_step(repo)
    assert result.returncode == 1
    assert "::error::Cannot read the Git index for metadata.json: the index check failed" in result.stdout
    assert "Cannot read the Git index: " in result.stderr
    assert "file is truncated" in result.stderr
    assert "already absent" not in result.stdout
    assert git(repo, "rev-parse", "HEAD") == before
    assert (repo / ".gitignore").read_text() == ignore
    assert (repo / "metadata.json").exists() and (repo / "stats.json").exists()
    assert index.read_bytes() == data[:length]


def commit_documents(repo: Path) -> None:
    for name in ("a.md", "b.md"):
        (repo / name).write_text(name)
    git(repo, "add", "a.md", "b.md")
    git(repo, "commit", "-q", "-m", "documents")


def test_stale_step_commits_only_its_own_files(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    commit_documents(repo)
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == tracked(repo) == {".gitignore", "a.md", "b.md"}


def test_stale_step_accepts_a_file_that_only_the_index_has(tmp_path, identity):
    # After `git rm`, metadata.json is not in HEAD or in the index, so git commit refuses it as a path.
    repo = precedent_repo(tmp_path, tracked=False, ignored=False)
    commit_documents(repo)
    (repo / "metadata.json").write_text("{}\n")
    git(repo, "add", "metadata.json")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == tracked(repo) == {".gitignore", "a.md", "b.md"}


def test_stale_step_commits_a_staged_removal(tmp_path, identity):
    # The index does not have the files, but HEAD and the work tree do.
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    commit_documents(repo)
    git(repo, "rm", "-q", "--cached", "metadata.json", "stats.json")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == tracked(repo) == {".gitignore", "a.md", "b.md"}


def test_stale_step_fails_on_a_missing_index(tmp_path, identity):
    # #137: before, the step committed the deletion of every file and ended with 0.
    repo = precedent_repo(tmp_path, tracked=False, ignored=False)
    commit_documents(repo)
    before = git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "index").unlink()
    result = run_stale_step(repo)
    assert result.returncode == 1
    assert "::error::Cannot read the Git index for metadata.json: the index check failed" in result.stdout
    assert "Cannot read the Git index: the file is missing, " in result.stderr
    assert git(repo, "rev-parse", "HEAD") == before
    assert not (repo / ".gitignore").exists()
    assert not (repo / ".git" / "index").exists()


def test_stale_step_fails_on_a_missing_index_and_a_damaged_head(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=False, ignored=False)
    commit_documents(repo)
    (repo / ".git" / "index").unlink()
    damage_head_ref(repo)
    result = run_stale_step(repo)
    assert result.returncode == 1
    assert "::error::Cannot read the Git index for metadata.json: the index check failed" in result.stdout
    assert not (repo / ".gitignore").exists()
    assert not (repo / ".git" / "index").exists()


def test_stale_step_keeps_local_files_that_git_does_not_track(tmp_path, identity):
    repo = precedent_repo(tmp_path, tracked=False, ignored=False)
    for name in ("metadata.json", "stats.json"):
        (repo / name).write_text("local")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == {".gitignore"}
    assert [(repo / name).read_text() for name in ("metadata.json", "stats.json")] == ["local"] * 2


def test_stale_step_accepts_a_repository_without_a_commit(tmp_path, identity):
    repo = new_repo(tmp_path / "precedent-kr")
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == {".gitignore"}


def test_stale_step_keeps_the_files_that_the_index_lost(tmp_path, identity):
    # #137: without an index file, the update step commits its file correctly and leaves an index with
    # only that file. The index check accepts it, so the commit of the stale step must name its paths.
    repo = precedent_repo(tmp_path, tracked=True, ignored=False)
    commit_documents(repo)
    (repo / ".git" / "index").unlink()
    (repo / "new.md").write_text("new")
    assert commit_precedent("new.md", {"판례정보일련번호": "1", "선고일자": "20260101"}, cwd=repo)
    assert tracked(repo) == {"new.md"}
    result = run_stale_step(repo)
    assert result.returncode == 0, result.stderr
    assert committed(repo) == {".gitignore", "a.md", "b.md", "new.md"}


# --- filename length step --------------------------------------------------------------


LENGTH_CHECK_ERROR = "::error::Cannot check the filename lengths: find | awk exited with status"
LONG_NAMES_ERROR = "::error::Filename(s) exceed 255 bytes (NAME_MAX):"


def length_script() -> str:
    return step_script("daily-precedent-update.yml", title=LENGTH_STEP)


def fake_find(tmp_path: Path, monkeypatch, body: str) -> None:
    """Put a ``find`` first on PATH that runs the shell ``body``."""
    bin_dir = tmp_path / "find-bin"
    bin_dir.mkdir()
    (bin_dir / "find").write_text(f"#!/bin/sh\n{body}\n")
    (bin_dir / "find").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_length_step_accepts_names_up_to_255_bytes(tmp_path):
    repo = new_repo(tmp_path / "precedent-kr")
    (repo / "민사").mkdir()
    (repo / "민사" / ("가" * 85)).write_text("x")  # 255 bytes in UTF-8
    result = run_step(length_script(), repo)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_length_step_reports_only_the_long_names(tmp_path, monkeypatch):
    # Linux file systems refuse a name of more than 255 bytes. A fake find prints one.
    long = "./dir/" + "a" * 256
    fake_find(tmp_path, monkeypatch, f"echo ./dir/{'b' * 255}; echo {long}")
    result = run_step(length_script(), tmp_path)
    assert result.returncode == 1
    assert result.stdout == f"{LONG_NAMES_ERROR}\n{long}\n"


@pytest.mark.parametrize("output", ["", "echo ./short; ", f"echo ./{'a' * 256}; "],
                         ids=["no-output", "short-name", "long-name"])
@pytest.mark.parametrize("action, status", [*FAILURE_STATUS.items(), ("exit 1", "1")])
def test_length_step_fails_when_find_fails(tmp_path, monkeypatch, action, status, output):
    # #108: before, an empty output from a failed `find` read as "no long filenames".
    fake_find(tmp_path, monkeypatch, output + action)
    result = run_step(length_script(), tmp_path)
    assert result.returncode == 1
    assert result.stdout == f"{LENGTH_CHECK_ERROR} {status}\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory without permissions")
def test_length_step_fails_on_an_unreadable_directory(tmp_path):
    repo = new_repo(tmp_path / "precedent-kr")
    locked = repo / "locked"
    locked.mkdir(mode=0)
    try:
        result = run_step(length_script(), repo)
    finally:
        locked.chmod(0o755)
    assert result.returncode == 1
    assert result.stdout == f"{LENGTH_CHECK_ERROR} 1\n"
    assert "locked" in result.stderr  # find's own message


# --- result of the precedent job --------------------------------------------------------


UPDATE_STEP = "Run precedent update"


def run_precedent_job(tmp_path: Path, monkeypatch, update_status: int) -> tuple[bool, list[str], str, Path, Path]:
    """Run the steps from the update step to the last step with the step conditions of Actions.

    The update is a fake ``python`` that commits one document and exits with ``update_status``.
    This function applies only the default condition ``success()``, ``always()`` and
    ``continue-on-error``. It refuses every other condition and expression.
    Return the success of the job, the names of the steps that ran, the output, the clone and its origin.
    """
    work, origin = clone_with_origin(tmp_path)
    activate = tmp_path / "root" / ".venv" / "bin" / "activate"
    activate.parent.mkdir(parents=True)
    activate.write_text(f"python() {{ (cd '{work}' && echo new > new.md && git add new.md && git commit -qm new)"
                        f" && return {update_status}; }}\n")
    for name, value in {"WORKSPACE_ROOT": str(tmp_path / "root"), "PRECEDENT_KR_REPO": str(work),
                        "PIPELINE_REPO": str(WORKFLOWS.parents[1])}.items():
        monkeypatch.setenv(name, value)
    job = steps("daily-precedent-update.yml")
    names = [step.get("name") for step in job]
    outcomes: dict[str, str] = {}

    def expand(match: re.Match) -> str:
        if default := re.fullmatch(r"inputs\.\w+ \|\| '(\d+)'", match[1]):
            return default[1]
        kind, step_id, field = match[1].split(".")
        assert (kind, field) == ("steps", "outcome")
        return outcomes[step_id]

    success, ran, output = True, [], ""
    for step in job[names.index(UPDATE_STEP):]:
        condition = step.get("if", "success()")
        assert condition in ("success()", "always()")
        assert "shell" not in step
        outcome = "skipped"
        if success or condition == "always()":
            folder = {"${{ env.PIPELINE_REPO }}": WORKFLOWS.parents[1], "${{ env.PRECEDENT_KR_REPO }}": work,
                      None: tmp_path}[step.get("working-directory")]
            result = run_step(re.sub(r"\$\{\{ (.+?) \}\}", expand, step["run"]), folder)
            outcome = "failure" if result.returncode else "success"
            ran.append(step["name"])
            output += result.stdout + result.stderr
            success = success and (outcome == "success" or step.get("continue-on-error") == "true")
        if "id" in step:
            outcomes[step["id"]] = outcome
    return success, ran, output, work, origin


UPDATE_ERROR = "::error::The precedent update failed"


@pytest.mark.parametrize("status", [0, 1, 137])
def test_precedent_job_pushes_the_commits_of_a_failed_update(tmp_path, identity, monkeypatch, status):
    # #118: before, a failed update skipped the push, and the next checkout dropped the good commits.
    success, ran, output, work, origin = run_precedent_job(tmp_path, monkeypatch, status)
    assert success == (status == 0), output
    assert (UPDATE_ERROR in output) == (status != 0)
    assert {LENGTH_STEP, STALE_STEP} <= set(ran)
    assert origin_tip(origin) == git(work, "rev-parse", "HEAD")
    # The stale step runs before the push, so its commit is there too.
    assert set(git(origin, "ls-tree", "--name-only", "main").splitlines()) == {".gitignore", "new.md"}


@pytest.mark.parametrize("check", [LENGTH_STEP, STALE_STEP])
@pytest.mark.parametrize("status", [0, 1])
def test_precedent_job_does_not_push_when_a_check_fails(tmp_path, identity, monkeypatch, status, check):
    if check == LENGTH_STEP:
        fake_find(tmp_path, monkeypatch, f"echo ./{'a' * 256}")
    else:
        wrap_git(tmp_path, monkeypatch, '*" ls-files --error-unmatch "*', "exit 128")
    success, ran, output, work, origin = run_precedent_job(tmp_path, monkeypatch, status)
    assert not success
    assert (UPDATE_ERROR in output) == (status != 0)
    assert check in ran and "Push changes" not in ran
    assert git(work, "log", "-1", "--format=%s") == "new"
    assert git(origin, "log", "-1", "--format=%s", "main") == "initial"


def test_only_the_precedent_update_continues_after_a_failure():
    # The other push workflows stop at a failed update. A failed setup step stops this one too.
    assert [(name, step["name"]) for name in PUSH_WORKFLOWS for step in steps(name) if "continue-on-error" in step] \
        == [("daily-precedent-update.yml", UPDATE_STEP)]


# --- venv step --------------------------------------------------------------------------


@pytest.fixture
def venv_step(tmp_path, monkeypatch):
    """Return a function that runs the venv step with a fake ``python3`` and ``pip``.

    The fake ``python3`` runs the ``-c`` code of the step in this Python with another version.
    It records the ``-m venv`` call. ``activate`` and ``pip`` record their calls.
    """
    calls = tmp_path / "calls"
    calls.touch()
    root = tmp_path / "root"
    bin_dir = tmp_path / "python-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("PIPELINE_REPO", "pipeline")

    def write(name: str, body: str) -> None:
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)

    def run(workflow: str, version: str | None) -> tuple[subprocess.CompletedProcess, list[str]]:
        info = version and tuple(int(part) for part in version.split("."))
        write("pip", f'echo "pip $*" >> "{calls}"')
        write("python3", "echo broken python3 >&2; exit 127" if version is None else f"""case "$1" in
  -c) shift
      exec "{sys.executable}" -c 'import sys; sys.version_info = {info}; exec(sys.argv.pop(1))' "$@" ;;
  -V) echo "Python {version}" ;;
  -m) echo "python3 $*" >> "{calls}"; mkdir -p "$3/bin"
      echo 'echo activate >> "{calls}"' > "$3/bin/activate" ;;
esac""")
        result = run_step(step_script(workflow.rpartition("/")[2], command="-m venv"), tmp_path)
        return result, calls.read_text().splitlines()

    return run


@pytest.mark.parametrize("version", ["3.9.20", "3.11.4", None])
@pytest.mark.parametrize("workflow", self_hosted_workflows())
def test_venv_step_fails_below_the_minimum_python(venv_step, workflow, version):
    # 3.9 is above 3.11 in a string comparison. None is a python3 that cannot run.
    result, calls = venv_step(workflow, version)
    assert result.returncode == 1
    found = "broken python3" if version is None else f"Python {version}"
    minimum = minimum_versions()["AGENTS.md"]
    assert result.stdout == f"::error::Python {minimum} or later is required, but python3 is {found}\n"
    assert calls == []


@pytest.mark.parametrize("version", ["3.11.5", "3.13.0"])
@pytest.mark.parametrize("workflow", self_hosted_workflows())
def test_venv_step_accepts_the_minimum_python(venv_step, tmp_path, workflow, version):
    result, calls = venv_step(workflow, version)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert calls == [f"python3 -m venv {tmp_path}/root/.venv", "activate",
                     "pip install -r pipeline/requirements.txt"]


# --- exit code of the law update (#215) --------------------------------------------------


@pytest.mark.parametrize("code, status, output", [
    (0, 0, ""), (3, 0, "incomplete=true\n"), (1, 1, ""), (2, 2, ""), (137, 137, "")])
def test_law_update_step_continues_only_for_an_incomplete_update(tmp_path, code, status, output):
    from laws.update import INCOMPLETE_EXIT_CODE

    assert INCOMPLETE_EXIT_CODE == 3
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "activate").write_text(f'PATH="{bin_dir}:$PATH"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/calls"\nexit {code}\n')
    (bin_dir / "python").chmod(0o755)
    result = tmp_path / "output"
    result.touch()
    script = step_script("daily-laws-update.yml", title="Run update")
    done = run_step(script, tmp_path, WORKSPACE_ROOT=str(tmp_path), GITHUB_OUTPUT=str(result))
    assert (done.returncode, result.read_text()) == (status, output)
    assert (tmp_path / "calls").read_text() == "-m laws.update --days 14 --backfill-missing-from-cache\n"


@pytest.mark.parametrize("code, audit, last, pushed, status", [
    (0, 0, "Push law changes", True, 0),
    (3, 0, "Report incomplete update", True, 1),
    (1, 0, "Run update", False, 1),
    (3, 1, "Validate", False, 1),
])
def test_law_update_job_pushes_the_other_laws_before_it_fails(tmp_path, identity, code, audit, last, pushed, status):
    """Run the steps from the update to the end as the runner does. Only the last step has a condition."""
    work, origin = clone_with_origin(tmp_path)
    before = origin_tip(origin)
    git(work, "commit", "-q", "--allow-empty", "-m", "another law")
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "activate").write_text(f'PATH="{bin_dir}:$PATH"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\ncase "$2" in laws.update) exit {code};; *) exit {audit};; esac\n')
    (bin_dir / "python").chmod(0o755)
    result = tmp_path / "output"
    result.touch()

    rows = steps("daily-laws-update.yml")
    rows = rows[[step.get("name") for step in rows].index("Run update"):]
    assert rows[0]["id"] == "update" and not any("continue-on-error" in step for step in rows)
    assert [step.get("if") for step in rows] == [None] * (len(rows) - 1) + ["${{ steps.update.outputs.incomplete == 'true' }}"]
    ran, returncode = [], 0
    for step in rows:
        if "if" in step and result.read_text() != "incomplete=true\n":
            continue
        done = run_step(step["run"], work, WORKSPACE_ROOT=str(tmp_path), GITHUB_OUTPUT=str(result))
        ran.append(step["name"])
        returncode = done.returncode
        if returncode:
            break
    assert (ran[-1], returncode) == (last, status)
    assert (origin_tip(origin) == git(work, "rev-parse", "HEAD")) == pushed
    assert (origin_tip(origin) == before) != pushed
    if pushed:
        assert ran[:6] == ["Run update", "Validate", "Audit cache against law repo", "Audit history MSTs against git",
                           "Report import failures", "Push law changes"]


@pytest.mark.parametrize("code, invalid, last, pushed, status", [
    (0, 0, "Push changes", True, 0),
    (3, 0, "Report incomplete update", True, 1),
    (1, 0, "Run ordinances update", False, 1),
    (3, 1, "Validate Markdown after revision coverage passes", False, 1),
])
def test_ordinance_update_job_pushes_the_other_ordinances_before_it_fails(tmp_path, identity, code, invalid, last, pushed, status):
    """The update holds an ordinance with an HTTP 404 (#256)."""
    from ordinances.update import INCOMPLETE_EXIT_CODE

    assert INCOMPLETE_EXIT_CODE == 3
    work, origin = clone_with_origin(tmp_path)
    git(work, "commit", "-q", "--allow-empty", "-m", "another ordinance")
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "activate").write_text(f'PATH="{bin_dir}:$PATH"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\ncase "$2" in ordinances.update) exit {code};; ordinances.validate) exit {invalid};; esac\n')
    (bin_dir / "python").chmod(0o755)
    result = tmp_path / "output"
    result.touch()

    rows = steps("daily-ordinance-update.yml")
    rows = rows[[step.get("name") for step in rows].index("Run ordinances update"):]
    assert rows[0]["id"] == "update" and not any("continue-on-error" in step for step in rows)
    assert [step.get("if") for step in rows[:-1]] == [None, None, "${{ inputs.limit == '' }}"]
    assert rows[-1]["if"] == "${{ steps.update.outputs.incomplete == 'true' }}"
    ran, returncode = [], 0
    for step in rows:
        if step is rows[-1] and result.read_text() != "incomplete=true\n":
            continue
        done = run_step(step["run"], work, WORKSPACE_ROOT=str(tmp_path), GITHUB_OUTPUT=str(result),
                        ORDINANCE_KR_REPO=str(work), LIMIT="")
        ran.append(step["name"])
        returncode = done.returncode
        if returncode:
            break
    assert (ran[-1], returncode) == (last, status)
    assert (origin_tip(origin) == git(work, "rev-parse", "HEAD")) == pushed
