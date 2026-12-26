"""Prepare the attachments of new and changed source files (#197).

The ledger has one line for each source file with complete attachments: the source path that the
compiler uses, a tab, and the SHA-256 of the file. A file without an equal line is a target. The
ledger has no local path and no time, so it is also valid for a copy of the cache.
"""

import argparse
import hashlib
import math
import re
import sys
import time
from collections import Counter
from pathlib import Path

from .atomic_io import atomic_write_bytes
from .attachments import (
    AttachmentCacheError, Corpus, Fetcher, PreparationOptions, _count_status, _existing_cache_root, _Preparer,
    _waits_after_404, attachment_key, candidate_link, default_cache_root, key_dir, read_meta,
)
from .enforcement_update import EnforcementUpdateError, SourceDigests, check_input_domain, list_sources

_LINE = re.compile(r"((?:detail/|retired/)?[^/\t\n]+\.xml)\t([0-9a-f]{64}|-)")
# The first run reads every source file for hours. Keep its progress.
SAVE_SECONDS = 300


class Ledger:
    """The source files with complete attachments. The last line of a source wins, and ``-`` removes it."""

    def __init__(self, corpus: Corpus):
        self.path = _ledger_path(corpus)
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raise AttachmentCacheError(f"{self.path}: missing. Make it with prepare-new --all") from None
        # An interrupted run can leave a last line without its end. Ignore that line.
        self.size = raw.rfind(b"\n") + 1
        self.partial = self.size < len(raw)
        self.digests: dict[str, str] = {}
        for number, line in enumerate(raw[:self.size].split(b"\n")[:-1], 1):
            try:
                match = _LINE.fullmatch(line.decode("utf-8"))
            except UnicodeDecodeError:
                match = None
            if match is None:
                raise AttachmentCacheError(f"{self.path}: line {number} is damaged")
            self.digests[match.group(1)] = match.group(2)

    def add(self, source: str, digest: str) -> None:
        line = _line(source, digest)
        with open(self.path, "r+b" if self.partial else "ab") as file:
            if self.partial:
                file.seek(self.size)
                file.truncate()
                self.partial = False
            file.write(line)


def _line(source: str, digest: str) -> bytes:
    line = f"{source}\t{digest}"
    if _LINE.fullmatch(line) is None:
        raise AttachmentCacheError(f"The ledger cannot hold the source name {source!r}")
    return f"{line}\n".encode()


def _ledger_path(corpus: Corpus) -> Path:
    return default_cache_root() / f"prepared-{corpus.name}.tsv"


def forget(corpus: Corpus, ids: list[str]) -> None:
    """Remove documents from the ledger before a command changes their final attachment states."""
    if corpus.attachments_in is None or not _ledger_path(corpus).exists():
        return
    ledger = Ledger(corpus)
    selected = set(ids)
    for source, digest in ledger.digests.items():
        if digest != "-" and Path(source).stem in selected:
            ledger.add(source, "-")


def _sources(corpus: Corpus) -> dict[str, Path]:
    root = corpus.source_root().resolve()
    check_input_domain(corpus.name, root)
    return list_sources(corpus.name, root)


def _targets(corpus: Corpus, ledger: Ledger, *, save: bool) -> dict[str, Path]:
    """Return the sources whose content is not in the ledger. Read only the files that changed."""
    digests = SourceDigests(default_cache_root() / f"source-digests-{corpus.name}.json")
    targets = {}
    saved = time.monotonic()
    for source, path in _sources(corpus).items():
        if digests.digest(source, path) != ledger.digests.get(source):
            targets[source] = path
        if save and time.monotonic() - saved > SAVE_SECONDS:
            digests.save(partial=True)
            saved = time.monotonic()
    if save:
        digests.save()
    return targets


def _read(corpus: Corpus, path: Path) -> tuple[str, list[str], int]:
    """Return the digest, the attachment keys and the number of link errors of one source file."""
    raw = path.read_bytes()
    attachments = corpus.attachments_in(raw, path.stem)
    keys = [attachment_key(attachment) for attachment in attachments]
    link_errors = sum(key is None and candidate_link(attachment) != "" for key, attachment in zip(keys, attachments))
    return hashlib.sha256(raw).hexdigest(), [key for key in dict.fromkeys(keys) if key is not None], link_errors


def _error(source: str, exc: Exception) -> None:
    print(f"error: {source}: {exc}", file=sys.stderr)


def _write_new_ledger(corpus: Corpus) -> int:
    """Check every source without a request or a conversion, and write the complete ones."""
    root = _existing_cache_root(default_cache_root())
    ready: dict[str, bool] = {}
    lines = []
    sources = _sources(corpus)
    errors = 0
    for source, path in sources.items():
        try:
            digest, keys, _ = _read(corpus, path)
            for key in keys:
                if key not in ready:
                    directory = key_dir(root, key)
                    counts: Counter = Counter()
                    _count_status(directory, key, counts, Counter())
                    ready[key] = not (counts["미수집"] or counts["미변환"]
                                      or _waits_after_404(directory, read_meta(directory, key)))
            line = _line(source, digest)
        except Exception as exc:  # A broken cache file must not stop the other documents.
            _error(source, exc)
            errors += 1
            continue
        if all(ready[key] for key in keys):
            lines.append(line)
    atomic_write_bytes(_ledger_path(corpus), b"".join(lines))
    print(f"documents={len(sources)} done={len(lines)} errors={errors}")
    return 1 if errors else 0


def _prepare_new(corpus: Corpus, options: PreparationOptions, delay: float) -> int:
    ledger = Ledger(corpus)
    targets = _targets(corpus, ledger, save=True)
    outcomes: dict[str, str] = {}  # by key. Documents can share a key, and one try for each run is enough.
    documents: Counter = Counter()
    failures: Counter = Counter()
    not_found: dict[str, str] = {}  # The first document of each key that gets its second try after the others.
    later = []  # The documents that wait for these second tries.

    def finish(source: str, digest: str, keys: list[str], link_errors: int) -> None:
        states = {outcomes[key] for key in keys}
        if "error" in states:
            documents["errors"] += 1
        elif states & {"pending", "waiting"}:
            documents["pending"] += 1
        else:
            ledger.add(source, digest)
            documents["done"] += 1
            failures["링크오류"] += link_errors

    with _Preparer(corpus, default_cache_root(), options, Fetcher(delay=delay), wait_after_404=True) as preparer:
        for source, path in targets.items():
            try:
                digest, keys, link_errors = _read(corpus, path)
                _line(source, digest)
            except Exception as exc:  # A broken cache file must not stop the other documents.
                _error(source, exc)
                documents["errors"] += 1
                continue
            new = [key for key in keys if key not in outcomes]
            stopped = False
            try:
                for key in new:
                    preparer.check(key)
                for key in new:
                    outcomes[key] = preparer.prepare(key, source, failures)
                    if outcomes[key] == "not_found":
                        not_found[key] = source
                    if outcomes[key] == "not_tried":
                        stopped = True
                        break
            except (AttachmentCacheError, OSError) as exc:
                _error(source, exc)
                documents["errors"] += 1
                continue
            if stopped:
                break
            if any(outcomes[key] == "not_found" for key in keys):
                later.append((source, digest, keys, link_errors))
            else:
                finish(source, digest, keys, link_errors)
        # Also record the 404 of a document that had an error or that the response limit stopped.
        for key, source in not_found.items():
            try:
                outcomes[key] = preparer.prepare(key, source, failures)
            except (AttachmentCacheError, OSError) as exc:
                _error(source, exc)
                outcomes[key] = "error"
        for document in later:
            finish(*document)
    states = Counter(outcomes.values())
    details = ", ".join(f"{label}={count}" for label, count in sorted((+failures).items()))
    print(f"new={len(targets)} done={documents['done']} pending={documents['pending']} errors={documents['errors']} "
          f"not_tried={len(targets) - documents.total()} fetched={states['fetched']} "
          f"pending_attachments={states['pending'] + states['waiting']} failures=({details or 'none'})")
    return 1 if documents["errors"] else 0


def run(corpus: Corpus, args: argparse.Namespace) -> int:
    """Run the prepare-new command."""
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SystemExit("--timeout must be positive and finite")
    try:
        if args.all:
            return _write_new_ledger(corpus)
        if args.list:
            for source in _targets(corpus, Ledger(corpus), save=False):
                print(source.removeprefix("detail/").removesuffix(".xml"))
            return 0
        return _prepare_new(corpus, PreparationOptions(kordoc=args.kordoc, timeout=args.timeout), args.delay)
    except (AttachmentCacheError, EnforcementUpdateError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
