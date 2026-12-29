"""Bind ambiguous administrative publications to this update's detail responses."""

import json
import logging
import os
import shutil
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha1, sha256
from pathlib import Path
from threading import Lock
from uuid import uuid4

import yaml

from core import attachments as files
from core import quota_budget as budget
from core.atomic_io import atomic_write_bytes, atomic_write_text
from core.attachments import effective_rendering
from core.publication import document_fields, revision_evidence

from . import cache
from .api_client import Hold
from .config import CONTENT_SOURCES, VALID_ADMRULE_TYPES
from .converter import admrule_identity, get_admrule_path, has_current_content, is_repeal_revision, xml_to_markdown
from .detail_xml import parse_detail
from .publication import CheckoutIncomplete, identity as branch_identity
from .snapshot import SNAPSHOT_NAME, RebuildRequired, _repeal_facts

active: ContextVar['SourceRun | None'] = ContextVar('admrule_update', default=None)
# False only while a full fetch skips the daily limit at the request of the caller.
check_daily_limit: ContextVar[bool] = ContextVar('admrule_check_daily_limit', default=True)
_budget_lock = Lock()
HELD_RULE_LIMIT = 10  # With more held rules, the source or this pipeline is wrong about more than single rules (#190).
KEPT_UNPUBLISHED = 3  # The folders of unpublished collections, with the one of this collection (#200).


def check_budget(count: int, *, charge: bool = False) -> None:
    """Serialize the check and charge across detail workers, including retries."""
    with _budget_lock:
        path = budget.STATE_FILE
        # Never reload through the permissive shared reader after validation.
        try:
            path.lstat()
        except FileNotFoundError:
            ledger = {}
        else:
            ledger = json.loads(path.read_bytes())
        day = budget.today_key()
        today = ledger.get(day, {}) if isinstance(ledger, dict) else None
        if not isinstance(today, dict) or any(type(value) is not int or value < 0 for value in today.values()):
            raise RuntimeError('Invalid administrative request ledger')
        budget.check_headroom(sum(today.values()), count, corpus='admrules', daily_budget=budget.DEFAULT_DAILY_BUDGET)
        if charge:
            budget.record_in_ledger(ledger, day, count, corpus='admrules', path=path)


def check_refetch_budget(count: int) -> None:
    """Check both limits without charging the batch or reserving retries."""
    try:
        from core.quota_run import current_run
    except ModuleNotFoundError as exc:
        if exc.name != 'core.quota_run':
            raise
        run = None
    else:
        run = current_run()

    if run is not None:
        if run.owner != os.getpid():
            raise RuntimeError(f'Foreign request reservation: count={count}')
        with run.lock:
            if (run.failed or type(run.used) is not int or type(run.amount) is not int
                    or not 0 <= run.used <= run.amount):
                raise RuntimeError(f'Invalid request reservation: count={count}')
            remaining = run.amount - run.used
            if remaining < count:
                raise RuntimeError(f'Insufficient request reservation: count={count} remaining={remaining}')
    try:
        check_budget(count)
    except RuntimeError as exc:
        raise RuntimeError(f'Published detail budget check failed: count={count}: {exc}') from exc


def charge_attempt() -> None:
    check_budget(1, charge=True)


def record_attempt() -> None:
    """Count one attempt of a full fetch that skips the daily limit."""
    with _budget_lock:
        budget.record_requests(1, corpus='admrules')


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def replay(directory: Path, serial: str, expected: str) -> tuple[bytes, bytes]:
    """Check one archived observation against its independently retained receipt digest."""
    if not serial.isascii() or not serial.isdecimal():
        raise RebuildRequired('Invalid source serial')
    receipt = (directory / f'{serial}.json').read_bytes()
    record = json.loads(receipt)
    xml = (directory / f'{serial}.xml').read_bytes()
    markdown = (directory / f'{serial}.md').read_bytes()
    if (digest(receipt) != expected or record['run'] != directory.name or record['serial'] != serial
            or digest(xml) != record['xml'] or digest(markdown) != record['markdown']):
        raise RebuildRequired(f'Invalid source evidence: {serial}')
    return xml, markdown


def verify_attachments(raw: bytes, content: bytes) -> list:
    from .converter import _attachment_nodes, _plain_text, _source_attachment_nodes

    items = document_fields(content, cached=False).get('첨부파일') or []
    if not effective_rendering():
        return []
    root, _ = parse_detail(raw, context='source attachments')
    original = _attachment_nodes(root, include_unlinked=True)
    if not _plain_text(root):
        original += _source_attachment_nodes(root, include_unlinked=True)
    if len(items) != len(original):
        raise RebuildRequired('Missing attachment evidence')
    hashes = []
    for source, item in zip(original, items):
        key = files.attachment_key(source)
        if not key or key != item.get('원문키') or not item.get('원문sha256'):
            raise RebuildRequired('Invalid attachment link or metadata')
        path = files.key_dir(files.rendering_root(), key) / 'file.bin'
        if not files._file_matches(path, item['원문sha256'], item['원문크기']):
            raise RebuildRequired(f'Changed attachment bytes: {key}')
        hashes.append(item['원문sha256'])
    return hashes


def checked_metadata(raw: bytes) -> dict:
    """Reject a detail that cannot change the current tree: it does not have one rule ID and one known status."""
    from .import_admrules import metadata_from_raw

    root, _ = parse_detail(raw, context='admrule source observation')
    metadata = metadata_from_raw(raw)
    ids, statuses = ({(node.text or '').strip() for node in root.iter(tag)} for tag in ('행정규칙ID', '현행여부'))
    if ids != {metadata['행정규칙ID']} or statuses not in ({'Y'}, {'N'}):
        raise RebuildRequired(f"Invalid source detail: {metadata['행정규칙ID']}/{metadata['행정규칙일련번호']}")
    return metadata


def can_correct(metadata: dict, identity: str) -> bool:
    """Tell whether a detail can correct the current document of rule ``identity``."""
    return (metadata['행정규칙ID'] == identity and bool(metadata['행정규칙명'].strip())
            and metadata['행정규칙종류'] in VALID_ADMRULE_TYPES and not is_repeal_revision(metadata))


def blob_id(content: bytes) -> bytes:
    """Return the Git blob ID of ``content``. Two bodies with the same ID are the same bytes."""
    return sha1(b'blob %d\0' % len(content) + content, usedforsecurity=False).hexdigest().encode()


class Detail:
    """What an update needs from one detail. After the first rendering, it keeps neither the XML nor the body."""

    def __init__(self, serial: str, raw: bytes):
        from .import_admrules import metadata_from_raw

        self.serial = serial
        self.metadata = metadata_from_raw(raw)
        self.has_content = has_current_content(raw)
        self._xml = digest(raw)
        self._raw = raw
        self._blob = None

    def render(self) -> bytes:
        """Render the body. A second rendering reads the XML again, and must give the same body."""
        raw, self._raw = self._raw, None
        if raw is None:
            raw = cache.get_validated_detail(self.serial)
            if raw is None or digest(raw) != self._xml:
                raise RebuildRequired(f'Changed source XML: {self.serial}')
        content = xml_to_markdown(raw).encode()
        if self._blob not in (None, blob_id(content)):
            raise RebuildRequired(f'Changed source rendering: {self.serial}')
        self._blob = blob_id(content)
        return content

    @property
    def blob(self) -> bytes:
        """The blob ID of the rendered body."""
        if self._blob is None:
            self.render()
        return self._blob

    def forget_rendering(self) -> None:
        self._blob = None


class SourceRun:
    def __init__(self, state, repo: Path | None = None):
        from .identity_reissue import find_reissued

        self.fields = {}  # The front matter by blob ID. The ID names the bytes, so an entry never becomes stale.

        # Serials with a reissued rule ID (#116). Keep only this summary, not the publication state.
        self.reissued = {} if repo is None else find_reissued(repo, state, revision_evidence(state))
        self.cycled_on = None  # The last day whose part of the current details was complete. See refresh_in_turn().
        self.collections = 0  # The update counts each collection of the source.
        # The rule IDs that the lists of all collections give for each revision without a publication, by serial (#272).
        self.listed_ids = {}
        self.restart()

    def restart(self) -> None:
        """Start one collection without the responses and the decisions of an earlier one."""
        unpublished = self._unpublished()
        for directory in sorted(unpublished.glob('*'), key=lambda path: path.stat().st_mtime_ns)[:1 - KEPT_UNPUBLISHED]:
            shutil.rmtree(directory, ignore_errors=True)
        self.directory = unpublished / uuid4().hex
        self.observed = {}
        self.missing = set()
        self.withdrawn = set()  # Held revisions that have no detail and that no history list has.
        self.details = {}  # The Detail of each serial that this collection has read. See remember().
        self.rows = []  # The rows of the lists.
        self.no_detail = {}  # The issue date in the list of each held revision without a live detail, by serial (#272).
        self.unclear = []  # The rules without a decision: their IDs, the serials of the answers, and the reason.
        self.holds = []  # The rules that restore_held() puts back, with one item for all connected IDs.
        self.answers = {}  # The Detail of each answer of the source, by serial. See restore_held().
        self.forget_decisions()

    def forget_decisions(self) -> None:
        """Decide again about each rule, for example after a hold. The responses stay."""
        self.snapshot = None  # The next selection must read the snapshot of the previous update, not this one.
        self.decisions = {}
        self.removals = []  # The documents of the rules that left the current selection.
        self.leaving = set()
        # The selected revisions that this run corrects: the rule ID by serial, and the originals by key.
        # A reissued serial has None until capture() sets the source ID.
        self.targets = {}
        self.originals = {}
        self.kept = {}  # The path and blob ID of each selected document that is already right, by key.
        self.reregistered = {}  # The originals of the same issue, by smaller serial. See find_reregistered().

    @staticmethod
    def _unpublished() -> Path:
        """The parent of the folders that no publication needs. No run reads the folder of another run."""
        return cache.CACHE_DIR / 'source-evidence' / 'unpublished'

    def _move(self, parent: Path) -> None:
        self.directory = self.directory.rename(parent / self.directory.name)
        if self.snapshot is not None:
            self.snapshot = self.directory / self.snapshot.name

    def remember(self, serial: str, raw: bytes) -> None:
        """Read one detail for all the later steps, so that none of them reads the file again (#201)."""
        detail = Detail(serial, raw)
        try:
            rendered = detail.render()
            self._keep_fields(detail.blob, rendered)
        except Exception:
            # Not each step needs the rendered body. A step that needs it renders again and reports the error.
            detail.forget_rendering()
        self.details[serial] = detail

    def detail(self, serial: str) -> Detail | None:
        if serial not in self.details and (raw := cache.get_validated_detail(serial)) is not None:
            self.remember(serial, raw)
        return self.details.get(serial)

    def forget_rendering(self) -> None:
        """Render each detail again on its next use. The attachment cache is an input of the renderer."""
        for detail in self.details.values():
            detail.forget_rendering()

    def _keep_fields(self, blob: bytes, content: bytes) -> None:
        from .import_admrules import document_front_matter

        # Do not fill the shared parse cache. The attachment list is the only large field, and no step reads it here.
        self.fields[blob] = document_front_matter(content, yaml.safe_load)
        self.fields[blob].pop('첨부파일', None)

    def documents(self, repo: Path):
        """Give the path and the front matter of each document in HEAD. A known blob needs no read."""
        from core.publication import publication_state, read_blob

        for path, blob in list(publication_state(repo).paths.items()):
            if blob not in self.fields:
                self._keep_fields(blob, read_blob(repo, blob))
            yield path.decode(), self.fields[blob]

    def capture(self, serial: str, raw: bytes) -> None:
        """Keep one response of this run. The active cache gets it when the run publishes."""
        if serial in self.observed:
            if self.read(serial) != raw:
                raise RebuildRequired(f'Conflicting source responses: {serial}')
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.directory / f'{serial}.xml', raw)
        self.observed[serial] = (digest(raw), datetime.now(timezone.utc).isoformat())
        self.details.pop(serial, None)
        self.answers.pop(serial, None)  # A hold of another rule can have read the cached detail.

    @property
    def held_ids(self) -> set[str]:
        return {identity for item in self.holds for identity in item['ids']}

    @property
    def held_serials(self) -> set[str]:
        return {serial for item in self.holds for serial in item['serials']}

    def is_held(self, entry: dict) -> bool:
        """Tell whether a list row is about a held rule."""
        return bool(self.holds) and (admrule_identity(entry) in self.held_ids or entry.get('행정규칙일련번호') in self.held_serials)

    def hold(self, exc: Hold, repo: Path) -> None:
        """Hold the rules of ``exc``, or stop the update."""
        if exc.retry and self.collections == 1:
            raise exc  # The lists and the details can come from two versions of the source. Collect them again.
        self.unclear.append((exc.identities, exc.serials, str(exc)))
        if not self.restore_held(repo, exc):
            raise RebuildRequired(f'The update cannot hold a rule: {exc}') from exc

    def restore_held(self, repo: Path, cause: Hold | None = None) -> bool:
        """Put each unclear rule back to its published document, or stop the update (#190).

        A hold has all rule IDs and serials that the lists, the details and the documents connect. Each answer about
        them must be valid by itself, and a cached detail must still give each published document.
        Return whether this changed the held rules, because a later answer can connect another rule to a hold.
        """
        from core.publication import publication_state, read_blob
        from .import_admrules import _current_documents

        if not self.unclear:
            return False
        before = self.held_ids, self.held_serials
        state = publication_state(repo)
        evidence = revision_evidence(state)
        documents = [(identity, path, fields, str(fields.get('행정규칙일련번호') or '')) for identity, path, fields in _current_documents(repo)]
        # An answer is a detail of this run, or a cached detail of a revision that history does not have.
        listed = {row['행정규칙일련번호'] for row in self.rows}
        asked = {serial for _, serials, _ in self.unclear for serial in serials}
        for serial in {*listed, *asked, *self.observed} - self.answers.keys():
            if (serial in self.observed or serial in asked or serial not in evidence) and (detail := self.detail(serial)):
                self.answers[serial] = detail
        links = {}
        pairs = [(admrule_identity(row), row['행정규칙일련번호']) for row in self.rows]
        pairs += [(identity, serial) for identity, _, _, serial in documents if serial]
        pairs += [(admrule_identity(detail.metadata), serial) for serial, detail in self.answers.items()]
        for identity, serial in pairs:
            links.setdefault(('id', identity), set()).add(('serial', serial))
            links.setdefault(('serial', serial), set()).add(('id', identity))
        self.holds, groups = [], []
        for identities, serials, reason in self.unclear:
            group, reasons = {*(('id', identity) for identity in identities), *(('serial', serial) for serial in serials)}, [reason]
            todo = list(group)
            while todo:
                found = links.get(todo.pop(), set()) - group
                group |= found
                todo += found
            for other in [other for other in groups if other[0] & group]:
                groups.remove(other)
                group |= other[0]
                reasons = other[1] + reasons
            groups.append((group, reasons))
        # Without the detail, no answer shows that the IDs of a group are one rule, so count each of them (#272).
        count = sum(sum(kind == 'id' for kind, _ in group) if any(('serial', serial) in group for serial in self.no_detail) else 1
                    for group, _ in groups)
        if count > HELD_RULE_LIMIT:
            raise RebuildRequired(f'Too many held administrative rules: count={count} limit={HELD_RULE_LIMIT}') from cause
        for group, reasons in groups:
            identities, serials = ({value for kind, value in group if kind == wanted} for wanted in ('id', 'serial'))
            own = [document for document in documents if document[0] in identities]
            bodies = {identity for identity, _, fields, _ in own if fields.get('본문출처') in CONTENT_SOURCES}
            for serial in sorted(serials & self.answers.keys()):
                metadata = self.answers[serial].metadata
                if serial in self.observed:
                    checked_metadata(self.read(serial))
                    del self.observed[serial]  # The cache keeps the detail of the document.
                    self.details.pop(serial, None)
                    (self.directory / f'{serial}.xml').rename(self.directory / f'{serial}.held.xml')  # The evidence of the hold.
                issued, effective, *_ = _repeal_facts(metadata)
                repeal = is_repeal_revision(metadata)
                if not metadata['행정규칙ID'] or serial not in evidence and (issued is None or repeal and effective is None):
                    raise RebuildRequired(f'Invalid source detail: {serial}') from cause
                if not self.answers[serial].has_content and (bodies and not repeal or any(
                        document_fields(read_blob(repo, blob), cached=False).get('본문출처') in CONTENT_SOURCES
                        for identity in identities for _, blob in state.originals.get((identity, serial), ()))):
                    raise RebuildRequired(f"Current admrule body regression: {metadata['행정규칙ID']}/{serial}") from cause
            for identity, path, _, serial in own:
                if (detail := self.detail(serial)) is None or detail.blob != state.paths[path.encode()]:
                    raise RebuildRequired(f'Cannot hold admrule {identity}/{serial}: no cached detail gives its document') from cause
            self.holds.append(dict(
                ids=identities, serials=serials, reason='; '.join(dict.fromkeys(reasons)), bodies=bodies,
                rules={identity: serial for identity, _, _, serial in own}, name=next((fields['행정규칙명'] for _, _, fields, _ in own), ''),
                unpublished={serial: self.answers[serial].metadata['발령일자'] for serial in sorted(serials & self.answers.keys()) if serial not in evidence}
                | {serial: self.no_detail[serial] for serial in sorted(serials & self.no_detail.keys())}))
        return before != (self.held_ids, self.held_serials)

    def held_state(self, previous: dict, observed_on: str) -> tuple[list[dict], list[dict]]:
        """Return the records of the held rules, and of the revisions that this run releases.

        A process that stops between the write of the snapshot and the commits loses neither.
        """
        held, before = [], previous.get('held', [])
        for item in self.holds:
            since = min([old['since'] for old in before if item['ids'] & set(old['ids'])], default=observed_on)
            held.append(dict(ids=sorted(item['ids']), rules=item['rules'], name=item['name'], reason=item['reason'],
                             unpublished=item['unpublished'], since=since))
        released = [old | {'unpublished': rest} for old in before if (rest := {
            serial: issued for serial, issued in old['unpublished'].items() if serial not in self.held_serials | self.withdrawn})]
        return held, released

    def keep_released(self, selection: dict, published, candidate: Path, deferred: set[str]) -> None:
        """Keep the last records of the released revisions that this run publishes for the first time (#278).

        The last update can have stopped before its commits, and this one can stop there too. The other revisions need
        no record. HEAD, the recovery ledger or a new hold has them, history has their issue, or the source withdrew
        them. Use this after verify_candidate(), which has the same arguments and finds a lost revision.
        """
        from core.publication import publication_state

        if not (last := self._last_snapshot().get('released')):
            return
        new = revision_evidence(publication_state(candidate)).keys() - published - deferred - self.reregistered.keys()
        kept = [old | {'unpublished': rest} for old in last if (rest := {
            serial: issued for serial, issued in old['unpublished'].items() if serial in new})]
        if kept:
            selection['released'] = kept + selection.get('released', [])
            atomic_write_text(self.snapshot, json.dumps(selection, ensure_ascii=False, indent=2) + '\n')

    @staticmethod
    def _last_snapshot() -> dict:
        """Return the snapshot of the last update. load_current_snapshot() gives the snapshot of this run."""
        path = cache.CACHE_DIR / SNAPSHOT_NAME  # The publication replaces it.
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def published_documents(self, repo: Path) -> dict[str, tuple[str, bytes, str]]:
        """Return the path, the blob ID and the serial of each document, by rule ID."""
        from core.publication import publication_state
        from .import_admrules import _current_documents

        paths = publication_state(repo).paths
        return {identity: (path, paths[path.encode()], str(fields.get('행정규칙일련번호') or ''))
                for identity, path, fields in _current_documents(repo)}

    def verify_candidate(self, documents: dict, published, candidate: Path, deferred: set[str]) -> None:
        """Compare the candidate with HEAD, and stop the update if it breaks a hold (#190).

        Use only the list rows, the responses and the last snapshot, not the connections of restore_held(). Thus an
        error in the decisions cannot delete the document of a held rule, or lose a revision that is not published.
        ``deferred`` has the serials of the recovery ledger. The import writes a revision there if it comes too late.
        History already has the issue of a reregistered revision (#271).
        """
        from core.publication import publication_state
        from .import_admrules import metadata_from_raw

        last = self._last_snapshot()
        waiting = {serial for item in [*last.get('held', []), *last.get('released', [])] for serial in item['unpublished']}
        if not self.holds and not waiting:
            return
        named = {}  # The rule IDs that the lists and the responses give for each serial.
        for row in self.rows:
            named.setdefault(row['행정규칙일련번호'], set()).add(admrule_identity(row))
        for path in self.directory.glob('*.xml'):
            named.setdefault(path.name.partition('.')[0], set()).add(admrule_identity(metadata_from_raw(path.read_bytes())))
        ids, serials = self.held_ids, self.held_serials
        after, evidence, wrong = self.published_documents(candidate), revision_evidence(publication_state(candidate)), []
        for identity, document in documents.items():
            if identity in ids or document[2] in serials:
                if after.get(identity) != document:
                    wrong.append(f'changed document {identity}/{document[2]}')
            elif identity not in after and any(serial in serials or owners & ids for serial, owners in named.items()
                                               if serial == document[2] or identity in owners):
                wrong.append(f'deleted document {identity}/{document[2]}')
        for serial in evidence.keys() - published:
            if serial in serials or ids & (named.get(serial, set()) | {identity for _, identity in evidence[serial]}):
                wrong.append(f'published revision {serial}')
        kept = {serial for item in self.holds for serial in item['unpublished']}
        wrong += [f'lost revision {serial}' for serial in waiting - evidence.keys() - kept - self.withdrawn - deferred - self.reregistered.keys()]
        if wrong:
            raise RebuildRequired(f'The candidate breaks a hold of administrative rules: {sorted(wrong)}')

    def verify_target(self, serial: str) -> None:
        """Reject a response that cannot correct a current document."""
        raw, identity = self.read(serial), self.targets[serial]
        metadata = checked_metadata(raw)
        if serial in self.reissued:
            identity = self.targets[serial] = metadata['행정규칙ID']
            if not self.reissued[serial].accepts(serial, identity, xml_to_markdown(raw).encode()):
                raise RebuildRequired(f'Invalid source detail: {identity}/{serial}')
        if not can_correct(metadata, identity):
            raise RebuildRequired(f'Invalid source detail: {identity}/{serial}')

    def read(self, serial: str) -> bytes:
        raw = (self.directory / f'{serial}.xml').read_bytes()
        if digest(raw) != self.observed[serial][0]:
            raise RebuildRequired(f'Changed source XML: {serial}')
        return raw

    def find_reregistered(self, repo: Path, serials) -> None:
        """Find each revision without an original that is a published issue with a smaller serial (#232).

        The source registered the issue again. History already has it, and cannot take a smaller serial after it.
        The rule ID and the edition fields must agree. A larger serial is a new revision. A serial that history
        gives to a repeal or to another rule ID is not such a revision.
        """
        from core.publication import publication_state, read_blob
        from .identity_reissue import edition

        self.reregistered = {}  # An earlier call can have used an older detail.
        state = publication_state(repo)
        originals, evidence = {serial for _, serial in state.originals}, revision_evidence(state)
        candidates = [(serial, detail) for serial in dict.fromkeys(serials) if serial not in originals
                      and (detail := self.detail(serial)) is not None and not is_repeal_revision(detail.metadata)
                      and evidence.get(serial, set()) <= {("admrules", detail.metadata['행정규칙ID'])}]
        published = {detail.metadata['행정규칙ID']: {} for _, detail in candidates}
        for (identity, serial), entries in state.originals.items():
            if identity in published:
                published[identity][serial] = entries
        for serial, detail in candidates:
            identity = detail.metadata['행정규칙ID']
            larger = [entry for other, entries in published[identity].items()
                      if other.isdecimal() and int(other) > int(serial) for entry in entries]
            if not larger or (issue := edition(detail.render())) is None:
                continue
            if same := frozenset(entry for entry in larger if edition(read_blob(repo, entry[1])) == issue):
                checked_metadata(cache.get_validated_detail(serial))  # The run does not publish it, so no later step checks it.
                self.reregistered[serial] = same
                logging.getLogger(__name__).warning("Admrule %s/%s is a published issue with a smaller serial; the history stays",
                                                    identity, serial)

    def select_corrections(self, repo: Path, snapshot: dict) -> None:
        """Find each published current revision that differs from its originals and from its current document.

        The response of this run corrects the current document. History does not change.
        """
        from core.publication import publication_state, read_blob
        from .api_client import SourceChanged, get_admrule_detail
        from .identity_reissue import edition
        from .import_admrules import _current_documents

        state = publication_state(repo)
        evidence = revision_evidence(state)
        documents = {identity: path for identity, path, _ in _current_documents(repo)}
        for identity, serial in snapshot["rules"].items():
            if serial not in evidence and serial not in self.reregistered:
                continue
            blob = self.detail(serial).blob
            if identity in documents and state.paths.get(documents[identity].encode()) == blob:
                # The import can replace it with a revision or a repeal that is not in force yet.
                self.kept[identity, serial] = (documents[identity], blob)
                continue
            entries = state.originals.get((identity, serial))
            if entries and len({path for path, _ in entries}) == 1 and blob in [blob_id(read_blob(repo, oid)) for _, oid in entries]:
                continue
            published = {key: value for key, value in state.originals.items() if key[1] == serial}
            if serial in self.reissued:
                self.targets[serial] = None
                self.originals.update((key, frozenset(value)) for key, value in published.items())
                continue
            if len(published) > 1:
                raise RebuildRequired(f"Ambiguous source identity: {identity}/{serial}")
            if serial in self.reregistered:
                entries = self.reregistered[serial]
            elif not entries:
                # The source changed only the rule ID (#123). Correct the document, and do not publish it again.
                entries = next(iter(published.values()), set())
                content = self.detail(serial).render()
                if edition(content) is None or {edition(read_blob(repo, oid)) for _, oid in entries} != {edition(content)}:
                    raise Hold(f"published serial identity changed: {identity}/{serial}", {identity, *(key[0] for key in published)},
                               {serial}, retry=False)
            self.originals[identity, serial] = frozenset(entries)
            self.targets[serial] = identity
            logging.getLogger(__name__).warning("Correct the current document of admrule %s/%s from the source", identity, serial)
        for serial in self.targets:
            cached = cache.get_validated_detail(serial)
            if get_admrule_detail(serial, refresh=True) != cached:
                raise SourceChanged(f"Current admrule detail changed after the selection: {serial}")
            self.verify_target(serial)
            if not has_current_content(cached) and any(
                    document_fields(read_blob(repo, oid), cached=False).get("본문출처") in CONTENT_SOURCES
                    for key, entries in self.originals.items() if key[1] == serial for _, oid in entries):
                raise RebuildRequired(f"Current admrule body regression: {self.targets[serial]}/{serial}")

    def log_revised_history(self, repo: Path, selection: dict) -> None:
        """Name the published past revisions that this run received again with another body."""
        from core.publication import publication_state, read_blob

        originals = {}
        for (_, serial), entries in publication_state(repo).originals.items():
            if serial in self.observed:
                originals.setdefault(serial, set()).update(oid for _, oid in entries)
        changed = sorted(serial for serial in originals.keys() - set(selection.values())
                         if self.detail(serial).blob not in [blob_id(read_blob(repo, oid)) for oid in originals[serial]])
        if changed:
            logging.getLogger(__name__).warning("The source changed published past revisions; the history stays: count=%s serials=%s",
                                                len(changed), ",".join(changed[:50]))

    def decide(self, repo: Path, selection: dict) -> None:
        """Set the path of each correction and keep its receipt."""
        from .import_admrules import _current_documents, metadata_from_raw
        from core.publication import publication_state

        registry = {}
        if self.targets:
            registry.update((path, identity) for identity, path, _ in _current_documents(repo) if path not in self.removals)
            originals = publication_state(repo).originals
            for key in selection.items():  # A rule that comes back can need its original path.
                if key not in self.originals and originals.get(key):
                    registry.setdefault(next(iter(originals[key]))[0].decode(), key[0])
        for serial, identity in sorted(self.targets.items()):
            raw = self.read(serial)
            path = get_admrule_path(metadata_from_raw(raw), registry=registry)
            content = xml_to_markdown(raw).encode()
            hashes = verify_attachments(raw, content)
            xml_hash, observed_at = self.observed[serial]
            record = dict(run=self.directory.name, observed_at=observed_at, identity=identity, serial=serial,
                          xml=xml_hash, path=path, markdown=digest(content), rendering=effective_rendering(),
                          attachments=hashes)
            receipt = json.dumps(record, sort_keys=True).encode()
            atomic_write_bytes(self.directory / f'{serial}.md', content)
            atomic_write_bytes(self.directory / f'{serial}.json', receipt)
            self.decisions[identity, serial] = (path, digest(receipt))
            logging.getLogger(__name__).info('Source receipt run=%s id=%s serial=%s sha256=%s',
                                             self.directory.name, identity, serial, digest(receipt))

    def finalize(self) -> None:
        for key, (_, expected) in self.decisions.items():
            serial = key[1]
            raw, content = replay(self.directory, serial, expected)
            verify_attachments(raw, content)
            if xml_to_markdown(raw).encode() != content:
                raise RebuildRequired(f'Changed source rendering: {serial}')

    @contextmanager
    def staged_details(self, repo: Path):
        """Restore active files on a write error or a rejected publication. Keep the folder only for the receipts."""
        backups = {}
        branch = branch_identity(repo)
        if self.targets or self.holds:
            # Move it before the publication, so that a process that stops after the commits keeps their receipts.
            self._move(self._unpublished().parent)
        try:
            for serial in self.observed:
                target = cache.CACHE_DIR / f'{serial}.xml'
                backup = self.directory / f'{serial}.previous'
                if target.exists():
                    atomic_write_bytes(backup, target.read_bytes())
                backups[target] = backup
                cache.put_detail(serial, self.read(serial))
            if self.snapshot is not None:
                target = cache.CACHE_DIR / SNAPSHOT_NAME
                backup = self.directory / 'snapshot.previous'
                if target.exists():
                    atomic_write_bytes(backup, target.read_bytes())
                backups[target] = backup
                atomic_write_bytes(target, self.snapshot.read_bytes())
            yield
        except BaseException as exc:
            # If the commits are on the branch, the old snapshot does not have the last record of the held rules (#190).
            if not (self.holds and isinstance(exc, CheckoutIncomplete)):
                for target, backup in reversed(backups.items()):
                    if backup.exists():
                        backup.replace(target)
                    else:
                        target.unlink(missing_ok=True)
            if self.targets or self.holds:
                # The receipts stay if the branch can have their commits (CheckoutIncomplete), or if Git cannot tell.
                # Compare the name of the branch too. Another branch can still have the old commit.
                with suppress(Exception):
                    if branch_identity(repo) == branch:
                        self._move(self._unpublished())
            raise
        if self.targets or self.holds:
            receipts = {f'{serial}.{kind}' for serial in self.targets for kind in ('xml', 'md', 'json')}
            for path in self.directory.iterdir():
                if path.name not in receipts and not path.name.endswith('.held.xml'):
                    path.unlink()  # The active cache has it now.
        shutil.rmtree(self._unpublished(), ignore_errors=True)


def read_detail(serial: str) -> Detail | None:
    """Return the detail that this run has read, or read it now."""
    run = active.get()
    if run is not None:
        return run.detail(serial)
    raw = cache.get_validated_detail(serial)
    return None if raw is None else Detail(serial, raw)


def read_metadata(serial: str) -> dict:
    """Return the metadata of a cached detail. Do not render or keep a detail that this run has not read."""
    from .import_admrules import metadata_from_raw

    run = active.get()
    if run is not None and serial in run.details:
        return run.details[serial].metadata
    return metadata_from_raw(cache.get_validated_detail(serial))


class CurrentDocuments:
    """The current documents: those of HEAD in a run, because it publishes commits. Else the files of the work tree."""

    def __init__(self, repo: Path):
        from core.publication import publication_state

        self.repo = repo
        self.paths = publication_state(repo).paths if active.get() is not None else None

    def text(self, path: str) -> str:
        from core.publication import read_blob

        if self.paths is None:
            return (self.repo / path).read_text(encoding='utf-8')
        return read_blob(self.repo, self.paths[path.encode()]).decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')

    def has(self, path: str | None, detail: Detail) -> bool:
        """Tell whether the document at ``path`` is the rendered body of ``detail``. Always render a new detail."""
        if self.paths is not None:
            return detail.blob == (None if path is None else self.paths.get(path.encode()))
        content = detail.render().decode('utf-8')
        return path is not None and (self.repo / path).exists() and self.text(path) == content


def canonical_identity(serial: str) -> str | None:
    """Return the rule ID that this run's source detail gave to a reissued serial."""
    run = active.get()
    return run.targets.get(serial) if run is not None and serial in run.reissued else None


def resolved_path(key, entries, detail: Detail | None = None) -> str | None:
    run = active.get()
    # A reissued serial can have a decision and one original. The caller then compares the original bytes.
    if run is None or key not in run.decisions or key not in run.originals:
        return None
    if run.originals[key] != entries:
        raise RebuildRequired(f'Changed publication evidence: {key}')
    path, expected = run.decisions[key]
    if detail is not None and blob_id(replay(run.directory, key[1], expected)[1]) != detail.blob:
        raise RebuildRequired(f'Changed verified source bytes: {key}')
    return path
