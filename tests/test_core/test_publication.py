"""Check actual publications instead of message-only revision markers."""
import errno
import gc
import os
import signal
import subprocess
import time

import pytest

from core.publication import published


@pytest.mark.parametrize('message,expected', [
    ('행정규칙ID:\n행정규칙일련번호: 123\n', [b'']),
    ('행정규칙ID: \t\r\n행정규칙일련번호: 123\r\n', [b'']),
    ('고시: 시험\n\n행정규칙ID: A\n행정규칙일련번호: 123', [b'A']),
    ('행정규칙ID: A\n행정규칙일련번호: 123', [b'A']),
    ('설명 행정규칙ID: A\n행정규칙일련번호: 123', []),
    ('행정규칙ID: A\n혼합 설명\n행정규칙일련번호: 123', []),
    ('행정규칙ID: A\n\n혼합 설명\n행정규칙일련번호: 123', []),
    ('고시: 시험\n\n행정규칙ID: A\n행정규칙ID: B', [b'A', b'B']),
])
def test_exact_supported_commit_marker_forms(message, expected):
    from core.publication import _markers
    assert _markers(message.encode(), '행정규칙ID') == expected


def test_original_blobs_distinguish_publication_and_projection(tmp_path):
    from core import publication
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / "A" / "본문.md"
    path.parent.mkdir()
    def commit(body, message):
        previous = publication.source_tip(repo)
        path.write_text("---\n행정규칙ID: 'A'\n행정규칙일련번호: '10'\n---\n" + body)
        git("add", ".")
        git("commit", "-qm", message)
        publication.remember_commit(repo, previous, [path])
        incremental = publication.publication_state(repo).originals
        fresh = publication._publications(str(repo.resolve()), publication.source_tip(repo)).originals
        assert incremental == fresh
        return fresh
    assert commit("projection only", "현행 투영") == {}
    assert published(repo, "admrules", "A", "10")
    original = commit("original", "고시: A\n\n행정규칙ID: A\n행정규칙일련번호: 10")
    assert len(original[("A", "10")]) == 1
    assert commit("different projection", "현행 투영") == original
    multiple = commit("another original", "고시: A\n\n행정규칙ID: A\n행정규칙일련번호: 10")
    assert len({blob for _, blob in multiple[("A", "10")]}) == 2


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


def test_merge_invalidates_cache_once_and_reads_resolution(tmp_path, monkeypatch):
    from core import publication
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL)
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / "kr/A.md"
    path.parent.mkdir()
    def commit(serial):
        path.write_text("---\n법령ID: 'A'\n법령MST: '" + serial + "'\n---\nbody\n")
        git("add", ".")
        git("commit", "-m", "body")
    commit("10")
    git("checkout", "-b", "side")
    commit("20")
    git("checkout", "main")
    commit("30")
    calls = []
    original = publication._publications
    def scan(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(publication, "_publications", scan)
    assert published(repo, "laws", "A", "30")
    previous = publication.source_tip(repo)
    result = subprocess.run(["git", "-C", str(repo), "merge", "--no-commit", "side"], capture_output=True)
    assert result.returncode == 1
    commit("40")
    publication.remember_commit(repo, previous, [path])
    assert published(repo, "laws", "A", "40")
    assert published(repo, "laws", "A", "20")
    assert published(repo, "laws", "A", "30")
    assert len(calls) == 2
    cached = publication._SESSION_RECORDS.pop(str(repo.resolve()))
    assert original(str(repo.resolve()), cached.tip).records == cached.records


def test_non_document_change_is_not_an_empty_repeal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "README.md").write_text("changed")
    git("add", ".")
    git("commit", "-m", "행정규칙일련번호: 10\n행정규칙ID: A\n제개정구분: 폐지")
    assert not published(repo, "admrules_repeal", "A", "10")


def test_repeal_parent_occupancy_and_incremental_match(tmp_path):
    from core import publication
    from core.git_engine import commit_with_historical_date
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    first, other = repo / "first/본문.md", repo / "other/본문.md"
    first.parent.mkdir()
    other.parent.mkdir()
    body = "---\n행정규칙ID: A\n행정규칙일련번호: 1\n---\nbody\n"
    first.write_text(body)
    other.write_text(body)
    git("add", ".")
    git("commit", "-m", "body")
    assert published(repo, "admrules", "A", "1")
    def commit(serial, paths):
        message = f"행정규칙ID: A\n행정규칙일련번호: {serial}\n제개정구분: 폐지\n제개정구분코드: 200404"
        assert commit_with_historical_date(repo, paths, message, "2024-01-01", allow_empty=not paths,
                                           author="Fixture <fixture@example.invalid>")
        current = publication._SESSION_RECORDS[str(repo.resolve())]
        fresh = publication._publications(str(repo.resolve()), current.tip)
        assert fresh.records == current.records
    first.unlink()
    commit("2", [first])
    assert not published(repo, "admrules_repeal", "A", "2")
    other.unlink()
    commit("3", [other])
    assert published(repo, "admrules_repeal", "A", "3")
    commit("4", [])
    assert published(repo, "admrules_repeal", "A", "4")


def test_merge_same_as_one_parent_is_not_empty_repeal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL)
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "root")
    git("checkout", "-b", "side")
    (repo / "README.md").write_text("side")
    git("add", ".")
    git("commit", "-m", "side")
    git("checkout", "main")
    git("commit", "--allow-empty", "-m", "main")
    git("merge", "--no-ff", "-s", "ours", "side", "-m", "행정규칙ID: A\n행정규칙일련번호: 10\n제개정구분: 폐지")
    assert not published(repo, "admrules_repeal", "A", "10")


def test_merge_deletion_from_second_parent_is_publication(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL)
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "root")
    git("checkout", "-b", "side")
    path = repo / "A/본문.md"
    path.parent.mkdir()
    path.write_text("---\n행정규칙ID: A\n행정규칙일련번호: 1\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "body")
    git("checkout", "main")
    git("commit", "--allow-empty", "-m", "main")
    git("merge", "--no-ff", "-s", "ours", "side", "-m",
        "행정규칙ID: A\n행정규칙일련번호: 10\n제개정구분: 폐지")
    assert b"D" in git("diff", "--name-status", "HEAD^2", "HEAD")
    assert published(repo, "admrules_repeal", "A", "10")


def test_history_read_and_new_commit_do_not_fill_front_matter_cache(tmp_path):
    from core import frontmatter, publication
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
    for mst in ("10", "20"):
        path.write_text(f"---\n법령ID: 'A'\n법령MST: '{mst}'\n---\nbody\n")
        git("add", ".")
        git("commit", "-m", f"법령MST: {mst}")
    publication._SESSION_RECORDS.pop(str(repo.resolve()), None)
    frontmatter._load.cache_clear()
    assert published(repo, "laws", "A", "20")
    path.write_text("---\n법령ID: 'A'\n법령MST: '30'\n---\nbody\n")
    assert commit_with_historical_date(repo, [path], "법령MST: 30", "2024-01-01")
    assert published(repo, "laws", "A", "30")
    assert frontmatter._load.cache_info().currsize == 0


def test_rebuild_after_untracked_commit_drops_the_stale_state_first(tmp_path, monkeypatch):
    """A commit outside remember_commit forces a rebuild. The old state must not stay alive beside it."""
    from core import publication
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "a").mkdir()
    (repo / "a/본문.md").write_text("---\n행정규칙ID: A\n행정규칙일련번호: 1\n---\nbody\n")
    git("add", ".")
    git("commit", "-m", "first")
    key = str(repo.resolve())
    publication._SESSION_RECORDS.pop(key, None)
    assert published(repo, "admrules", "A", "1")
    (repo / "a/본문.md").write_text("---\n행정규칙ID: A\n행정규칙일련번호: 2\n---\nbody\n")
    git("commit", "-am", "second")
    held = []
    original = publication._publications
    monkeypatch.setattr(publication, "_publications",
                        lambda name, tip: held.append(name in publication._SESSION_RECORDS) or original(name, tip))
    assert published(repo, "admrules", "A", "2")
    assert held == [False]
    publication._SESSION_RECORDS.pop(key, None)


LEGACY_MESSAGE = ("고시: A (일부개정)\n\n"
                  "행정규칙: https://www.law.go.kr/DRF/lawService.do?target=admrul&ID={serial}\n"
                  "발령일자: 2026-07-08\n발령번호: 1\n소관부처명: 시험부\n행정규칙일련번호: {serial}\n")


@pytest.mark.parametrize('front,message,original', [
    # Legacy message without an identity line, body names the identity (#50).
    ("행정규칙ID: 'A'\n행정규칙일련번호: '10'\n", LEGACY_MESSAGE.format(serial='10'), True),
    # The message serial must match the body serial.
    ("행정규칙ID: 'A'\n행정규칙일련번호: '10'\n", LEGACY_MESSAGE.format(serial='11'), False),
    # The body must name the identity.
    ("행정규칙일련번호: '10'\n", LEGACY_MESSAGE.format(serial='10'), False),
    # A message identity line must still match the body.
    ("행정규칙ID: 'A'\n행정규칙일련번호: '10'\n", "고시: A\n\n행정규칙ID: B\n행정규칙일련번호: 10", False),
    # A message without a serial marker is not an original publication.
    ("행정규칙ID: 'A'\n행정규칙일련번호: '10'\n", "Maintenance import", False),
    # Two serial markers are ambiguous.
    ("행정규칙ID: 'A'\n행정규칙일련번호: '10'\n", LEGACY_MESSAGE.format(serial='10') + "행정규칙일련번호: 10\n", False),
])
def test_legacy_message_original_needs_body_identity_and_serial(tmp_path, front, message, original):
    from core import publication
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / "A" / "본문.md"
    path.parent.mkdir()
    path.write_text("---\n" + front + "---\nbody\n")
    git("add", ".")
    git("commit", "-qm", message)
    state = publication._publications(str(repo.resolve()), publication.source_tip(repo))
    identity = "A" if "행정규칙ID" in front else "10"
    assert (("admrules", identity, "10") in state.records)
    assert ((identity, "10") in state.originals) is original


# A reader process that ignores SIGTERM and lives for 30 seconds. The answer comes first (#114).
LIVES_ON = "trap '' TERM\n{answer}i=0\nwhile [ $i -lt 300 ]; do sleep 0.1 >/dev/null; i=$((i+1)); done\n"
# The history answer also closes the output, because the buffered read of the history waits for its end.
WRONG_ANSWER = {'history': "printf 'bad\\0'\nexec >&-\n", 'blobs': "read line\necho 'bad header'\n"}
WRONG_ANSWER['metadata'] = WRONG_ANSWER['blobs']
WRONG_ANSWER_ERROR = {
    'history': (RuntimeError, 'Invalid publication change record'),
    'blobs': (RuntimeError, 'Publication object is not a blob'),
    'metadata': (subprocess.CalledProcessError, "'git cat-file --batch' returned non-zero exit status 1"),
}
BLOB_READERS = ['blobs', 'metadata']  # ``metadata`` reads the HEAD blobs in laws/generate_metadata.py (#125)
READERS = ['history', *BLOB_READERS]


@pytest.fixture
def reader(tmp_path, monkeypatch):
    """Run one publication reader on a fake ``git`` script. ``started`` gets each process it starts."""
    from core import publication
    started = []

    class Popen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    def run(kind, script, setup=lambda process: None):
        fake = tmp_path / 'bin' / 'git'
        fake.parent.mkdir()
        fake.write_text('#!/bin/sh\n' + script)
        fake.chmod(0o755)
        monkeypatch.setenv('PATH', f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

        def start(*args, **kwargs):
            process = Popen(*args, **kwargs)
            setup(process)
            return process

        monkeypatch.setattr(publication.subprocess, 'Popen', start)
        if kind == 'history':
            return publication._read_commits(str(tmp_path), 'HEAD')
        if kind == 'metadata':
            from laws import generate_metadata
            return list(generate_metadata._head_blobs(tmp_path, ['1' * 40]))
        commit = publication._Commit('c', [], 't', b'', [(b'kr/a.md', b'0' * 40, b'1' * 40)])
        return publication._read_fields(str(tmp_path), {'c': commit}, {})

    run.started = started
    yield run
    for process in started:  # the test can replace ``kill`` or ``wait`` of the object, and ``subprocess.Popen``
        Popen.kill(process)
        Popen.wait(process)


@pytest.fixture
def interrupt_read():
    """Return a setup that raises its ``interrupt`` in the first blocked read of the reader.

    SIGALRM stands in for Ctrl-C, so only this process gets it. The timer starts in the read call. A slow
    start of the process thus cannot move the interrupt to a point before the read (#114).

    In CPython 3.12 and later, a signal that stops a blocked read first runs a due garbage collection. If
    the collection deletes a ``Popen`` of an earlier test, the handler runs in ``Popen.__del__``, and
    Python drops the interrupt. The fixture thus keeps the collector off and collects the garbage before
    the timer starts (#138).
    """
    def setup(process):
        stdout = process.stdout

        def armed(read):
            def call(*args):
                gc.collect()
                signal.setitimer(signal.ITIMER_REAL, 0.2)
                return read(*args)
            return call

        class Output:
            closed = property(lambda self: stdout.closed)

        process.stdout = output = Output()
        output.read, output.readline, output.close = armed(stdout.read), armed(stdout.readline), stdout.close

    def handler(signum, frame):
        raise setup.interrupt

    setup.interrupt = KeyboardInterrupt()
    collecting = gc.isenabled()
    gc.disable()
    previous = signal.signal(signal.SIGALRM, handler)
    yield setup
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, previous)
    if collecting:
        gc.enable()


def pipes_closed(process):
    return process.stdout.closed and (process.stdin is None or process.stdin.closed)


@pytest.mark.parametrize('kind', READERS)
def test_read_error_does_not_wait_for_a_process_that_ignores_sigterm(reader, kind):
    start = time.monotonic()
    error, message = WRONG_ANSWER_ERROR[kind]
    with pytest.raises(error, match=message):
        reader(kind, LIVES_ON.format(answer=WRONG_ANSWER[kind]))
    assert time.monotonic() - start < 15  # the process lives for 30 seconds
    [process] = reader.started
    assert process.returncode == -signal.SIGKILL and pipes_closed(process)


@pytest.mark.parametrize('kind', READERS)
def test_ctrl_c_does_not_wait_for_a_process_that_ignores_sigterm(reader, interrupt_read, kind):
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, LIVES_ON.format(answer=''), interrupt_read)
    assert error.value is interrupt_read.interrupt
    assert time.monotonic() - start < 15
    [process] = reader.started
    assert process.returncode == -signal.SIGKILL and pipes_closed(process)


@pytest.mark.parametrize('kind', READERS)
def test_reap_wait_of_a_reader_has_a_time_limit(reader, interrupt_read, monkeypatch, kind):
    # The kill does not end the process at once, for example because the process is stuck in the kernel.
    from core import publication
    monkeypatch.setattr(publication, 'EXIT_GRACE', 0.2)

    def setup(process):
        interrupt_read(process)
        process.kill = lambda: None

    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, LIVES_ON.format(answer=''), setup)
    assert error.value is interrupt_read.interrupt
    assert time.monotonic() - start < 15
    [process] = reader.started
    assert process.returncode is None and pipes_closed(process)


@pytest.mark.parametrize('step,failure', [('kill', PermissionError), ('wait', ChildProcessError)])
@pytest.mark.parametrize('kind', READERS)
def test_cleanup_error_keeps_the_interrupt_of_a_reader(reader, interrupt_read, kind, step, failure):
    def refuse(*args, **kwargs):
        raise failure

    def setup(process):
        interrupt_read(process)
        setattr(process, step, refuse)

    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, LIVES_ON.format(answer=''), setup)
    assert error.value is interrupt_read.interrupt
    assert pipes_closed(reader.started[0])


@pytest.mark.parametrize('kind', READERS)
def test_output_close_error_keeps_the_interrupt_and_reaps_the_reader(reader, interrupt_read, kind):
    # A failed close of the output does not replace the interrupt, and the other cleanup steps still run.
    def setup(process):
        interrupt_read(process)
        close = process.stdout.close

        def fail():
            close()
            raise OSError(errno.EBADF, 'Bad file descriptor')

        process.stdout.close = fail

    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, LIVES_ON.format(answer=''), setup)
    assert error.value is interrupt_read.interrupt
    [process] = reader.started
    assert process.returncode == -signal.SIGKILL and pipes_closed(process)


def interrupt_flush(process, interrupt, before):
    """Make the first flush of the input raise ``interrupt`` after ``before`` runs. The bytes stay unsent."""
    stdin = process.stdin

    class Input:
        closed = property(lambda self: stdin.closed)
        write, fileno, close = stdin.write, stdin.fileno, stdin.close

        def flush(self):
            before(stdin)
            raise interrupt

    process.stdin = Input()


@pytest.mark.parametrize('kind', BLOB_READERS)
def test_unsent_input_to_an_ended_process_keeps_the_interrupt(reader, kind):
    # A terminal Ctrl-C also ends Git. The unsent request then cannot go out when the input closes (#114).
    interrupt = KeyboardInterrupt()

    def setup(process):
        interrupt_flush(process, interrupt, lambda stdin: process.wait())

    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, 'exit 0\n', setup)
    assert error.value is interrupt
    assert pipes_closed(reader.started[0])


@pytest.mark.parametrize('kind', BLOB_READERS)
def test_full_input_does_not_hold_the_interrupt(reader, kind):
    # A flush that waits would block until the process ends, because the process does not read its input.
    interrupt = KeyboardInterrupt()

    def fill(stdin):
        os.set_blocking(stdin.fileno(), False)
        try:
            while True:
                os.write(stdin.fileno(), b'x')
        except BlockingIOError:
            pass
        os.set_blocking(stdin.fileno(), True)

    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as error:
        reader(kind, LIVES_ON.format(answer=''), lambda process: interrupt_flush(process, interrupt, fill))
    assert error.value is interrupt
    assert time.monotonic() - start < 15
    [process] = reader.started
    assert process.returncode == -signal.SIGKILL and pipes_closed(process)
