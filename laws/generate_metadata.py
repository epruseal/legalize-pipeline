"""Generate metadata.json index at repository root."""

import hashlib
import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .config import KR_DIR, LAW_REPO

logger = logging.getLogger(__name__)

METADATA_FILE = LAW_REPO / "metadata.json"
STATS_FILE = LAW_REPO / "stats.json"
ANOMALIES_FILE = LAW_REPO / "anomalies.json"


def classify_directories() -> dict:
    """Scan kr/ for child-only directories and quarantined stale files.

    Dotfiles (including '.법률.md.stale') are ignored when checking for
    'present 법률.md' AND tracked separately as quarantined. This means
    a directory with ONLY '.법률.md.stale' + '시행령.md' is classified
    child_only (stale doesn't count as present).
    """
    child_only_dirs: list[str] = []
    quarantined_stale: list[str] = []

    if not KR_DIR.exists():
        return {"child_only_dirs": [], "quarantined_stale": []}

    for law_dir in sorted(p for p in KR_DIR.iterdir() if p.is_dir()):
        files = list(law_dir.iterdir())
        non_hidden = [f for f in files if f.is_file() and not f.name.startswith(".")]
        hidden_stale = [
            f for f in files
            if f.is_file() and f.name.startswith(".") and f.name.endswith(".stale")
        ]

        documents = {f.name for f in non_hidden if f.suffix == ".md"}
        children = {name for name in documents if re.fullmatch(
            r"(?:시행령|시행규칙)(?:\([^/]*\)(?:_[A-Za-z0-9_-]+)?)?\.md", name
        )}
        has_child = bool(children)
        has_parent = bool(documents - children)

        if has_child and not has_parent:
            child_only_dirs.append(str(law_dir.relative_to(LAW_REPO)))

        for st in hidden_stale:
            quarantined_stale.append(str(st.relative_to(LAW_REPO)))

    return {
        "child_only_dirs": child_only_dirs,
        "quarantined_stale": quarantined_stale,
    }


def _yaml_text(raw: bytes) -> str | None:
    text = raw.decode("utf-8")
    if not text.startswith("---"):
        return None
    yaml_str, _body = text.replace("\r\n", "\n").removeprefix("---\n").split("\n---\n", 1)
    return yaml_str


def parse_frontmatter(file_path: Path, *, strict: bool = False, raw: bytes | None = None) -> dict | None:
    """Extract YAML frontmatter from a Markdown file."""
    try:
        yaml_str = _yaml_text(file_path.read_bytes() if raw is None else raw)
    except (OSError, UnicodeError) as e:
        if strict:
            from core.publication import PublicationReadError
            raise PublicationReadError("Cannot read metadata document") from e
        logger.warning(f"Cannot read {file_path}: {e}")
        return None
    except ValueError as exc:
        if strict:
            from core.publication import PublicationReadError
            raise PublicationReadError("Invalid metadata frontmatter") from exc
        return None
    return _load_yaml(file_path, yaml_str, strict=strict)


def _load_yaml(file_path: Path, yaml_str: str | None, *, strict: bool) -> dict | None:
    if yaml_str is None:
        return None
    try:
        value = yaml.safe_load(yaml_str)
        if value is not None and not isinstance(value, dict):
            raise yaml.YAMLError("Frontmatter must contain an object")
        return value
    except yaml.YAMLError as e:
        if strict:
            from core.publication import PublicationReadError
            raise PublicationReadError("Invalid metadata YAML") from e
        logger.warning(f"Invalid YAML in {file_path}: {e}")
        return None


def generate(*, strict: bool = False, documents: dict | None = None) -> dict:
    """Scan all law files and generate metadata index.

    Returns dict keyed by 법령MST with metadata for each law.

    Raises ``RuntimeError`` if two .md files share a single 법령MST: the
    MST-keyed dict would silently overwrite one entry, hiding the duplicate
    from metadata.json so that ``laws.validate`` rejects the survivor as an
    "orphan" file. Failing fast here surfaces the regression at the step
    that introduced it (e.g. ``laws.update`` writing a new canonical path
    without removing the previously qualified file) instead of one CI step
    later.
    """
    paths = documents if documents is not None else KR_DIR.rglob("*.md")

    def read(path):
        return parse_frontmatter(path, strict=strict, raw=documents[path] if documents is not None else None)

    return _generate(paths, read)


def _generate(paths, read) -> dict:
    metadata = {}
    seen_paths: dict[str, str] = {}
    for md_file in sorted(paths):
        fm = read(md_file)
        if fm is None:
            continue

        mst = str(fm.get("법령MST", ""))
        if not mst:
            logger.warning(f"No 법령MST in {md_file}")
            continue

        rel_path = str(md_file.relative_to(LAW_REPO))

        if mst in seen_paths:
            raise RuntimeError(
                f"Duplicate 법령MST={mst} across files: "
                f"{seen_paths[mst]} and {rel_path}. "
                f"One file is an orphan (likely from a path migration that "
                f"failed to remove the prior file). Resolve by deleting the "
                f"stale file before regenerating metadata."
            )
        seen_paths[mst] = rel_path

        metadata[mst] = {
            "path": rel_path,
            "제목": fm.get("제목", ""),
            "법령구분": fm.get("법령구분", ""),
            "법령구분코드": fm.get("법령구분코드", ""),
            "소관부처": fm.get("소관부처", []),
            "공포일자": str(fm.get("공포일자", "")),
            "시행일자": str(fm.get("시행일자", "")),
            "상태": fm.get("상태", ""),
        }

    return metadata


def count_law_commits(*, strict: bool = False) -> int:
    """Count total law-related git commits (commits touching kr/ directory)."""
    try:
        result = subprocess.run(
            ["git", "log", "--oneline", "--", "kr/"],
            capture_output=True, text=True, cwd=LAW_REPO,
        )
        if result.returncode == 0:
            return len(result.stdout.strip().splitlines())
    except OSError as exc:
        if strict:
            from core.publication import PublicationReadError
            raise PublicationReadError("Cannot read law commit statistics") from exc
        logger.warning("git not found, skipping commit count")
    if strict:
        from core.publication import PublicationReadError
        raise PublicationReadError("Cannot read law commit statistics")
    return 0


def _count_recovery_classifications(failed: dict) -> tuple[int, int]:
    """Return (empty_history_accepted, empty_body_accepted) from the failures ledger.

    empty_history_accepted = MSTs marked failed with reason starting with
    'empty_history' that appear in the history allowlist.
    empty_body_accepted = MSTs listed in the known_empty_body allowlist.
    """
    from .empty_body_allowlist import load_allowlist as load_empty_body

    empty_body_allow = load_empty_body()
    empty_body_accepted = sum(1 for mst in empty_body_allow if mst in failed)
    empty_history_accepted = sum(
        1 for v in failed.values() if str(v.get("reason", "")).startswith("empty_history")
    )
    return empty_history_accepted, empty_body_accepted


def _count_missing_parent_with_child(child_only_dirs: list[str]) -> int:
    """Directories with 시행령/시행규칙 but no 법률.md at all."""
    missing = 0
    for rel in child_only_dirs:
        law_dir = LAW_REPO / rel
        if not law_dir.exists():
            continue
        names = {f.name for f in law_dir.iterdir() if f.is_file()}
        if "법률.md" not in names:
            missing += 1
    return missing


def build_stats(metadata: dict, *, ledgers: dict | None = None) -> dict:
    """Build summary statistics from metadata."""
    from collections import Counter

    from .failures import get_failed_msts, get_search_misses

    type_counts = Counter(m.get("법령구분", "") for m in metadata.values())
    dirs = classify_directories()
    failed = ledgers["failed_msts"] if ledgers is not None else get_failed_msts()
    misses = ledgers["search_misses"] if ledgers is not None else get_search_misses()
    empty_history_accepted, empty_body_accepted = _count_recovery_classifications(failed)
    missing_parent_with_child = _count_missing_parent_with_child(dirs["child_only_dirs"])

    return {
        "total": len(metadata),
        "amendments": count_law_commits(strict=ledgers is not None and (LAW_REPO / ".git").exists()),
        "types": dict(type_counts),
        "classifications": {
            "child_only_count": len(dirs["child_only_dirs"]),
            "child_only_total": len(dirs["child_only_dirs"]),
            "failed_count": len(failed),
            "search_miss_count": len(misses),
            "quarantined_stale_count": len(dirs["quarantined_stale"]),
            "empty_history_accepted": empty_history_accepted,
            "empty_body_accepted": empty_body_accepted,
            "missing_parent_with_child": missing_parent_with_child,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def save_if_published(repo: Path) -> None:
    """Retry metadata finalization when the publication repository has a HEAD."""
    if not (repo / ".git").exists():
        return
    from core.publication import source_tip
    if source_tip(repo):
        save()


def _head_blobs(repo: Path, oids: list[str]):
    """Yield the exact bytes of each blob through one Git process."""
    process = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for oid in oids:
            process.stdin.write(oid.encode("ascii") + b"\n")
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[0].decode("ascii") != oid or header[1] != b"blob":
                raise subprocess.CalledProcessError(1, "git cat-file --batch")
            size = int(header[2])
            raw = process.stdout.read(size)
            if len(raw) != size or process.stdout.read(1) != b"\n":
                raise subprocess.CalledProcessError(1, "git cat-file --batch")
            yield raw
        process.stdin.close()
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, "git cat-file --batch")
    finally:
        process.stdout.close()
        if not process.stdin.closed:
            process.stdin.close()
        if process.poll() is None:
            process.terminate()
            process.wait()


# The source check runs before each law candidate. HEAD changes only when a
# revision is committed, so the HEAD listing is kept for one tip. A blob is
# read from Git once and compared byte for byte with the document. After that
# match, the same document bytes give the same blob ID, so later checks hash
# the document and compare the ID. Git uses the same ID to name the bytes.
_SOURCE_CACHE: dict = {"repo": None, "tip": None, "tracked": {}, "verified": set(), "identities": {}}
_UNREADABLE = object()


def _source_cache(repo: Path) -> dict:
    key = str(Path(repo).resolve())
    if _SOURCE_CACHE["repo"] != key:
        _SOURCE_CACHE.update(repo=key, tip=None, tracked={}, verified=set(), identities={})
    return _SOURCE_CACHE


def _head_tree(repo: Path, tip: str, cache: dict) -> dict[str, str]:
    """Return the HEAD blob ID of each tracked Markdown path under kr/."""
    if cache["tip"] == tip:
        return cache["tracked"]
    from core.publication import PublicationReadError
    listing = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", tip, "--", "kr"], capture_output=True, check=True)
    tracked = {}
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        header, name = record.split(b"\t", 1)
        relative = name.decode("utf-8")
        if relative.endswith(".md"):
            kind, oid = header.split()[1:3]
            if kind != b"blob":
                raise PublicationReadError("Metadata document is not a blob at HEAD")
            tracked[relative] = oid.decode("ascii")
    cache.update(tip=tip, tracked=tracked)
    return tracked


def _blob_id(raw: bytes, oid: str) -> str:
    digest = hashlib.sha256() if len(oid) == 64 else hashlib.sha1()
    digest.update(b"blob %d\0" % len(raw))
    digest.update(raw)
    return digest.hexdigest()


def _document_identity(raw: bytes):
    from core.publication import document_fields
    try:
        raw.decode("utf-8")
    except UnicodeError:
        return _UNREADABLE
    return str(document_fields(raw).get("법령ID") or "")


def _verify_source(repo: Path, *, keep_documents: bool, identities: bool, headers_only: bool = False):
    """Check that kr/ documents equal HEAD and return what the caller asks for.

    The result is (documents, occupied). The documents map holds bytes by default.
    With headers_only, it holds YAML text or a deferred error instead.
    occupied maps each relative path to its 법령ID or an empty string. It returns None
    when the repository has no commit.
    """
    from .import_laws import strict_ledgers, PathCollision
    from core.publication import source_tip
    strict_ledgers()
    if not (repo / ".git").exists():
        return None
    tip = source_tip(repo)
    if not tip:
        return None
    from core.publication import PublicationReadError
    cache = _source_cache(repo)
    try:
        tracked = _head_tree(repo, tip, cache)
        actual = {str(path.relative_to(repo)): path for path in (repo / "kr").rglob("*.md")}
        if set(actual) != set(tracked):
            raise PathCollision("Metadata document paths differ from HEAD")
        verified = cache["verified"]
        unseen = {relative for relative in actual if tracked[relative] not in verified}
        blobs = _head_blobs(repo, [tracked[relative] for relative in actual if relative in unseen]) if unseen else iter(())
        documents = {}
        occupied = {}
        unreadable = False
        for relative, path in actual.items():
            oid = tracked[relative]
            raw = path.read_bytes()
            if relative in unseen:
                if raw != next(blobs):
                    raise PathCollision("Metadata document bytes differ from HEAD")
                verified.add(oid)
            elif _blob_id(raw, oid) != oid:
                raise PathCollision("Metadata document bytes differ from HEAD")
            if keep_documents:
                documents[path] = _verified_header(raw) if headers_only else raw
            if identities:
                identity = cache["identities"].get(oid)
                if identity is None:
                    identity = cache["identities"][oid] = _document_identity(raw)
                if identity is _UNREADABLE:
                    unreadable = True
                else:
                    occupied[relative] = identity
        # Finish the Git process so that its exit status is checked.
        for _ in blobs:
            raise subprocess.CalledProcessError(1, "git cat-file --batch")
        changed = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD", "--", "kr"], capture_output=True, check=True)
        if any(path.endswith(b".md") for path in changed.stdout.split(b"\0")):
            raise PathCollision("Metadata document index differs from HEAD")
    except (OSError, UnicodeError, StopIteration, subprocess.CalledProcessError) as exc:
        raise PublicationReadError("Cannot verify metadata source") from exc
    if unreadable:
        raise PublicationReadError("Cannot read occupied law document")
    return documents, occupied


def _verified_header(raw: bytes):
    # Defer errors until sorted generation. An exception can retain the entire document.
    from core.publication import PublicationReadError
    try:
        return _yaml_text(raw)
    except UnicodeError:
        return PublicationReadError("Cannot read metadata document")
    except ValueError:
        return PublicationReadError("Invalid metadata frontmatter")


def _generate_verified(headers: dict) -> dict:
    from core.publication import PublicationReadError

    def read(path):
        header = headers[path]
        if isinstance(header, PublicationReadError):
            raise header
        return _load_yaml(path, header, strict=True)

    return _generate(headers, read)


def _require_metadata_source(repo: Path) -> dict | None:
    result = _verify_source(repo, keep_documents=True, identities=False)
    return result[0] if result is not None else None


def verified_occupied_paths(repo: Path) -> dict[str, str] | None:
    """Check the documents against HEAD and return each path's 법령ID.

    It returns None when the repository has no commit to check against.
    """
    result = _verify_source(repo, keep_documents=False, identities=True)
    return result[1] if result is not None else None


def save(metadata: dict | None = None) -> int:
    """Generate and save metadata.json, stats.json, and anomalies.json. Returns count of entries."""
    source = _verify_source(LAW_REPO, keep_documents=metadata is None, identities=False, headers_only=True)
    from .failures import _load

    ledgers = _load(strict=True)
    if metadata is None:
        metadata = generate(strict=True) if source is None else _generate_verified(source[0])
    del source
    stats = build_stats(metadata, ledgers=ledgers)
    dirs = classify_directories()
    anomalies = {
        "schema_version": 1,
        "child_only_dirs": dirs["child_only_dirs"],
        "failed_msts": [{"mst": k, **v} for k, v in ledgers["failed_msts"].items()],
        "search_misses": [{"name": k, **v} for k, v in ledgers["search_misses"].items()],
        "quarantined_stale": dirs["quarantined_stale"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    outputs = [
        (METADATA_FILE, json.dumps(metadata, ensure_ascii=False, indent=2)),
        (STATS_FILE, json.dumps(stats, ensure_ascii=False, indent=2)),
        (ANOMALIES_FILE, json.dumps(anomalies, ensure_ascii=False, indent=2)),
    ]
    for path, content in outputs:
        path.write_text(content, encoding="utf-8")

    logger.info(f"Generated metadata.json with {len(metadata)} entries")
    logger.info(f"Generated stats.json: {stats}")
    logger.info(
        f"Generated anomalies.json: child_only={len(dirs['child_only_dirs'])}, "
        f"failed={len(anomalies['failed_msts'])}, "
        f"search_misses={len(anomalies['search_misses'])}, "
        f"quarantined={len(dirs['quarantined_stale'])}"
    )
    return len(metadata)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    count = save()
    print(f"Generated metadata.json with {count} entries")
