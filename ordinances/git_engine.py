"""Ordinance-specific shim for shared historical-date commits."""

import datetime
import os
import re
import subprocess
from pathlib import Path

from core.config import BOT_AUTHOR
from core.git_engine import commit_with_historical_date
from core.process_status import exit_status


def _plain_history(repo: Path) -> bool:
    """Reject alternate ancestry and uncertain Git views."""
    if any(name in os.environ for name in (
        "GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_NAMESPACE",
    )):
        return False
    try:
        # Git resolves linked worktrees, packed refs and the active ref backend.
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir",
             "--is-shallow-repository", "--glob=refs/replace/*"],
            cwd=repo, capture_output=True, check=True,
        )
        if result.returncode or result.stderr or not result.stdout:
            return False
        common, shallow = result.stdout.decode().splitlines()
        directory = Path(common)
        if shallow != "false" or not directory.is_absolute() or not directory.is_dir():
            return False
        for path in (directory / "info" / "grafts", directory / "shallow"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return False
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return True


class SerialIndex:
    """Prove absence only for numeric keys on the indexed ancestry."""

    def __init__(self):
        self.tip = ""
        self.keys = set()

    def add(self, message: str) -> None:
        self.keys.update(re.findall(r"^자치법규일련번호: [0-9]+$", message, re.M))

    def absent(self, repo: Path, tip: str, key: str) -> bool:
        if not self.tip or not tip or not re.fullmatch(r"자치법규일련번호: [0-9]+", key):
            return False
        if not _plain_history(repo):
            self.tip = ""
            return False
        # Check HEAD at the same point as the original grep, after path checks.
        try:
            raw = subprocess.check_output(
                ["git", "log", "-1", "--format=%H%n%P%n%B", "HEAD"], cwd=repo, stderr=subprocess.PIPE,
            )
            current, _, record = raw.decode().partition("\n")
            parent, sep, message = record.partition("\n")
        except (OSError, UnicodeError, subprocess.CalledProcessError):
            return False
        if not _plain_history(repo):
            self.tip = ""
            return False
        if current != tip or not sep:
            return False
        if current != self.tip:
            if parent != self.tip:
                return False
            self.add(message)
            self.tip = current
        return key not in self.keys


def commit_ordinance(
    repo_dir: Path,
    file_path: str,
    message: str,
    date: str,
    ordinance_id: str,
    serial_no: str,
    *,
    skip_dedup: bool = False,
    index: SerialIndex | None = None,
    stale_paths: list[str] | None = None,
) -> bool:
    del ordinance_id
    key = None if skip_dedup else f"자치법규일련번호: {serial_no}"
    paths = [Path(file_path), *[Path(path) for path in stale_paths or []]]
    return commit_with_historical_date(
        repo_dir, paths, message, date, author=BOT_AUTHOR, dedup_grep_key=key,
        known_absent=index.absent if index else None,
    )


def commit_ordinance_deletion(
    repo_dir: Path,
    file_paths: list[str],
    message: str,
    date: str,
    serial_no: str,
    *,
    skip_dedup: bool = False,
    index: SerialIndex | None = None,
    preserve_message: bool = False,
) -> bool:
    key = None if skip_dedup else f"자치법규일련번호: {serial_no}"
    return commit_with_historical_date(
        repo_dir,
        [Path(path) for path in file_paths],
        message,
        date,
        author=BOT_AUTHOR,
        dedup_grep_key=key,
        known_absent=index.absent if index else None,
        allow_empty=not file_paths,
        preserve_message=preserve_message,
    )


def committed_metadata(
    repo: Path, *, index: SerialIndex | None = None, moved: tuple[str, str] | None = None,
) -> tuple[set[str], dict[str, tuple[str, int]]]:
    """Return the committed serials and the newest version of each ordinance.

    ``moved`` is the ID and the serial of a revision that the source later gave to another ordinance. It is not a version
    of this one (#299).
    """
    if not (repo / ".git").exists():
        return set(), {}
    if index:
        index.tip = ""
        index.keys.clear()
        if not _plain_history(repo):
            index = None
    result = subprocess.run(
        ["git", "log", "-z", "HEAD", "--format=%H%n%as%n%B" if index else "--format=%as%n%B", "--"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # An unborn HEAD and a damaged HEAD reference both end ``git log HEAD`` with 128.
        from core.publication import PublicationReadError, source_tip
        if result.returncode == 128 and not source_tip(repo):
            return set(), {}
        raise PublicationReadError(f"Cannot read ordinance history: git log{exit_status(result.returncode)}")
    serial_prefix = "자치법규일련번호: "
    identity_prefix = "자치법규ID: "
    serials = set()
    latest = {}
    for record in result.stdout.split("\0"):
        if index and record:
            oid, _, record = record.partition("\n")
            if not index.tip:
                index.tip = oid
            index.add(record)
        date, _, message = record.partition("\n")
        identity = serial = ""
        for line in message.splitlines():
            if line.startswith("공포일자: ") and line[6:].strip():
                source_date = line[6:].strip()
                try:
                    date = datetime.date.fromisoformat(source_date).isoformat()
                except ValueError:
                    pass
            elif line.startswith(identity_prefix) and not identity:
                identity = line[len(identity_prefix):].strip()
            elif line.startswith(serial_prefix) and not serial:
                serial = line[len(serial_prefix):].strip()
            if identity and serial:
                break
        if serial:
            serials.add(serial)
        if identity and (identity, serial) != moved:
            version = date, int(serial) if serial.isdecimal() else 2**63 - 1
            latest[identity] = max(latest.get(identity, version), version)
    if index and (result.stderr or not _plain_history(repo)):
        index.tip = ""
    return serials, latest
