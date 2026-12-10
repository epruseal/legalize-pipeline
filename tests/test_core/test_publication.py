"""Check actual publications instead of message-only revision markers."""
import subprocess

from core.publication import published


def test_publications_require_current_branch_body_and_identity(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / "kr/A.md"
    path.parent.mkdir()
    path.write_text("---\n법령ID: 'A'\n법령MST: '10'\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "No revision marker")
    git("commit", "--allow-empty", "-m", "법령MST: 20")
    path.write_text("---\n법령ID: 'B'\n법령MST: '30'\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "법령MST: 30")
    git("checkout", "-b", "side")
    path.write_text("---\n법령ID: 'A'\n법령MST: '40'\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "법령MST: 40")
    git("checkout", "main")
    assert published(repo, "laws", "A", "10")
    assert not published(repo, "laws", "A", "20")
    assert not published(repo, "laws", "A", "30")
    assert not published(repo, "laws", "A", "40")
    assert published(repo, "laws", "B", "30")


def test_empty_repeal_uses_explicit_repeal_contract(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "행정규칙일련번호: 10\n행정규칙ID: A\n제개정구분: 폐지\n제개정구분코드: 200404")
    git("commit", "--allow-empty", "-m", "행정규칙일련번호: 20\n행정규칙ID: A")
    assert published(repo, "admrules", "A", "10")
    assert not published(repo, "admrules", "A", "20")


def test_candidates_and_new_commits_reuse_one_history_read(tmp_path, monkeypatch):
    from core import publication
    from core.git_engine import commit_with_historical_date
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / "kr/A.md"
    path.parent.mkdir()
    path.write_text("---\n법령ID: 'A'\n법령MST: '10'\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "root")
    calls = []
    original = publication._publications
    def scan(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(publication, "_publications", scan)
    assert published(repo, "laws", "A", "10")
    for serial in range(20, 40):
        assert not published(repo, "laws", "A", str(serial))
    path.write_text("---\n법령ID: 'A'\n법령MST: '20'\n---\nbody\n")
    assert commit_with_historical_date(repo, [path], "new", "2024-01-01", author="Fixture <fixture@example.invalid>")
    assert published(repo, "laws", "A", "20")
    assert len(calls) == 1
