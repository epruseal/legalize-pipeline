"""Incremental administrative-rule update entrypoint."""

import argparse
import logging
import subprocess
from collections.abc import Container
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from core.attachments import PreparationOptions, add_preparation_arguments, apply_preparation_arguments, configure_preparation_rendering, effective_rendering, log_attachment_failures, prepare_attachments
from .attachments import CORPUS as ATTACHMENT_CORPUS
from core.git_engine import require_own_repository
from core.github_actions import report_partial_fetch
from core.recovery import pending

from . import absent_published_details, source_run
from .api_client import Hold
from .config import ADMRULE_REPO, CONCURRENT_WORKERS
from .fetch_cache import fetch_all_current, fetch_details, listed_history, missing_details, recover_details, refresh_in_turn, retry_source_change
from .import_admrules import admrule_identity, import_from_cache, verify_history
from .snapshot import RebuildRequired, check_publishable, commit_current_tree, reconcile_current_snapshot, require_current_snapshot, write_current_snapshot

logger = logging.getLogger(__name__)


def _date_range(days: int) -> str:
    today = datetime.now(ZoneInfo("Asia/Seoul"))
    since = today - timedelta(days=days)
    return f"{since:%Y%m%d}~{today:%Y%m%d}"


def _current_serials(entries: list[dict], limit: int | None = None) -> list[str]:
    serials = []
    seen = set()
    for entry in entries:
        serial = str(entry.get("행정규칙일련번호", ""))
        if serial and serial not in seen:
            seen.add(serial)
            serials.append(serial)
    return serials[:limit] if limit is not None else serials


def _require_published_details(cache, evidence) -> set[str]:
    """Refetch only the absent published details, then name the serials the source lacks.

    Return the listed source-absent serials that the check skips. See absent_published_details.
    """
    if not evidence:
        return set()
    absent = set(evidence) - set(cache.list_cached_serials())
    exempt = absent & absent_published_details.SOURCE_ABSENT_PUBLISHED_SERIALS
    if exempt:
        logger.warning("published admrule details absent from the source and the cache are exempt; count=%s", len(exempt))
    absent = sorted(absent - exempt)
    if absent:
        source_run.check_refetch_budget(len(absent))
        logger.warning("published admrule details are absent from the cache; refetching count=%s", len(absent))
        recover_details(absent)
    missing = [serial for serial in absent if cache.get_detail(serial) is None]
    if missing:
        shown = ",".join(missing[:50]) + (",..." if len(missing) > 50 else "")
        raise RebuildRequired("Administrative rule rebuild required: published detail input is absent: "
                              f"count={len(missing)} serials={shown}")
    return exempt


def _confirm_leaving(repo: Path, selection: dict, serials: list[str]) -> tuple[list[str], set[str]]:
    """Confirm each rule that has a document, or gets one in this run, and that is not in the selection.

    A repeal in force ends its rule (#181). A revision before one that the source moved to another ID is not current (#239).
    Otherwise the live detail must show that the rule is not current.
    Return the documents to remove before the import, and the confirmed rules.
    """
    from datetime import date
    from core.publication import publication_state, revision_evidence
    from . import cache
    from .import_admrules import _current_documents, _document_key, admrule_identity, is_repeal_revision, metadata_from_raw
    from .snapshot import REASSIGNED, ending_repeal, repeal_details
    from .source_run import checked_metadata

    rules = selection["rules"]
    moved = {}
    for entry in selection.get("excluded", []):
        if entry["reason"] == REASSIGNED:
            moved.setdefault(entry["id"], set()).add(entry["serial"])
    state = publication_state(repo)
    evidence = revision_evidence(state)
    documents, bodies, repeals = {}, {}, {}
    for identity, path, fields in _current_documents(repo):
        if identity not in rules:
            documents[identity] = path
            bodies[identity] = [fields]
    new = [metadata_from_raw(raw) for serial in serials if serial not in evidence and (raw := cache.get_validated_detail(serial))]
    for metadata in new:
        identity = admrule_identity(metadata) or metadata["행정규칙일련번호"]
        if identity not in rules:
            (repeals if is_repeal_revision(metadata) else bodies).setdefault(identity, []).append(metadata)
    today = date.fromisoformat(selection["observed_on"])
    removals, leaving = [], set()
    for identity, revisions in sorted(bodies.items()):
        newest = max(revisions, key=lambda fields: _document_key(fields)[1])
        # Ask about each newer repeal, because the source can also move its effective date forward.
        last = ending_repeal(newest, repeal_details(state.repeals.get(identity, {})) + repeals.get(identity, []), date.max)
        ended = last is not None and ending_repeal(newest, _live_repeal(identity, last), today) is not None
        revision = revisions[0] if identity in documents else newest  # The document must not be current.
        if ended:
            reason = "repeal in force"
        elif identity not in documents and any(
                _document_key(metadata_from_raw(cache.get_validated_detail(serial)))[1] > _document_key(revision)[1]
                for serial in moved.get(identity, ())):
            checked_metadata(cache.get_validated_detail(revision["행정규칙일련번호"]))
            reason = "earlier than a revision that moved to another ID"
        else:
            reason = _not_current(identity, revision, rules, moved.get(identity, ()))
        logger.warning("Admrule %s/%s is not in the current tree: %s", identity, revision["행정규칙일련번호"], reason)
        leaving.add(identity)
        if identity in documents and not (ended and last in repeals.get(identity, [])):  # A new repeal deletes its document.
            removals.append(documents[identity])
    return removals, leaving


def _live_repeal(identity: str, fields: dict) -> list[dict]:
    """Return the repeal that the source has now. It can change the date of a published repeal, or withdraw it."""
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import admrule_identity, is_repeal_revision
    from .source_run import checked_metadata

    try:
        metadata = checked_metadata(get_admrule_detail(fields["행정규칙일련번호"], refresh=True))
    except NoResultError:
        return []
    return [metadata] if admrule_identity(metadata) == identity and is_repeal_revision(metadata) else []


def _not_current(identity: str, fields: dict, rules: dict, moved: Container[str] = ()) -> str:
    """Return the reason that the live detail gives, or stop the update.

    ``moved`` has the revisions whose move from ``identity`` an earlier selection confirmed.
    """
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import admrule_identity, is_repeal_revision
    from .snapshot import _source_date
    from .source_run import checked_metadata

    serial = str(fields["행정규칙일련번호"])
    try:
        metadata = checked_metadata(get_admrule_detail(serial, refresh=True))
    except NoResultError:
        issued = {_source_date(fields, "발령일자원문" if fields.get("발령일자원문") else "발령일자")}
        if listed_history({serial}, issued):
            raise NoResultError(f"Missing live details still listed: {[serial]}", {serial: issued})
        return "no result"
    live, status = admrule_identity(metadata), metadata["현행여부"]
    if not is_repeal_revision(metadata):
        if live == identity and status == "N":
            return "non-current"
        if live != identity and (status == ("Y" if rules[live] == serial else "N") if live in rules
                                 else status == "N" and serial in moved):
            return f"moved to ID {live}"
    raise Hold(f"current identity set differs: {identity}/{serial}", {identity, live}, {serial}, retry=False)


def _last_holds() -> list[dict]:
    """Return the records of the last update about the revisions that a hold kept unpublished."""
    from .snapshot import load_current_snapshot

    previous = load_current_snapshot() or {}
    return [*previous.get("held", []), *previous.get("released", [])]


def _find_held(run: source_run.SourceRun, published: Container[str], listed: set[str], recheck: dict[str, set]) -> list[dict]:
    """Find the revisions that a hold kept unpublished, also after they left the date window (#190).

    Return their list rows. A rule stays held while no list has such a revision but the source still has its detail.
    The source can change an issue date, so read the detail before the search ends.
    ``recheck`` has the issue dates of the revisions without a detail in an earlier collection of this run. Each one
    can also leave its date (#272).
    """
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import metadata_from_raw
    from .snapshot import _source_date

    rows, items = [], _last_holds()
    known = {serial for item in items for serial in item["unpublished"]}
    items += [{"ids": [], "unpublished": {serial: f"{next(iter(dates)) or ''}"}} for serial, dates in recheck.items() if serial not in known]
    for item in items:
        for serial, stored in item["unpublished"].items():
            if serial in listed or serial in published:
                continue
            issued = _source_date({"발령일자": stored}, "발령일자")
            found = listed_history({serial}, {issued}) if issued else []
            if not found:
                try:
                    present = metadata_from_raw(get_admrule_detail(serial, refresh=True))["발령일자"]
                except NoResultError:
                    if found := listed_history({serial}, {None}):  # The source can also have changed the issue date.
                        rows += found
                        continue
                    logger.warning("The source withdrew the held admrule revision %s", serial)
                    run.withdrawn.add(serial)
                    continue
                if (changed := _source_date({"발령일자": present}, "발령일자")) and changed != issued:
                    found = listed_history({serial}, {changed})
                if not found:
                    run.unclear.append((item["ids"], [serial], f"no list has the unpublished revision {serial}"))
            rows += found
    return rows


def _hold_missing(run: source_run.SourceRun, serials: set[str], entries: list[dict], ready: set[str]) -> None:
    """Hold the rule of each listed revision without a live detail (#272).

    ``ready`` has the revisions without a publication that also had no result before this collection.
    A revision in the recovery ledger is no exception. The import could still publish it after a later revision.
    """
    if serials - ready or len(serials) > source_run.HELD_RULE_LIMIT:
        raise missing_details(serials - ready or serials, entries)
    from .snapshot import _source_date

    for serial in sorted(serials):
        rows = [row for row in entries if row.get("행정규칙일련번호") == serial]
        if not all(_source_date(row, "발령일자") for row in rows):
            raise missing_details({serial}, entries)
        run.no_detail[serial] = rows[0]["발령일자"]
        # Without the detail, each rule of an earlier list or of the last hold can still have this revision.
        identities = run.listed_ids[serial].union(*(item["ids"] for item in _last_holds() if serial in item["unpublished"]))
        run.unclear.append((identities, {serial}, f"the listed revision {serial} has no live detail"))


def _require_clean_worktree(repo: Path) -> None:
    if subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"]):
        raise RuntimeError("Administrative rule update requires a clean worktree")


def _publish_incremental(repo: Path, serials: list[str], selection: dict, *, expected=None, compiler_mode: bool = False,
                         first_handoff: bool = False) -> dict[str, int]:
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    _require_clean_worktree(repo)
    from core.publication import publication_state, revision_evidence, source_tip
    # Only a HEAD that Git reports as unborn is missing. Any other failure to read it refuses the update.
    base = source_tip(repo)
    if not base:
        raise RebuildRequired("Administrative rule rebuild required: daily updates require an existing HEAD")
    from .publication import identity, publish
    expected = identity(repo) if expected is None else expected
    if identity(repo) != expected:
        raise RuntimeError("Administrative rule branch changed after handoff")
    state = publication_state(repo)
    # The candidate takes over the cached state and adds its commits to it. Copy the base originals first.
    originals = {key: set(blobs) for key, blobs in state.originals.items()}
    evidence = revision_evidence(state)
    del state
    from . import cache
    # History keeps each published revision. Import only the others (#180).
    run = source_run.active.get()
    documents = run.published_documents(repo) if run else {}
    known = evidence.keys() | (run.reregistered.keys() if run else set())
    serials = [serial for serial in dict.fromkeys([*serials, *selection["rules"].values()]) if serial not in known]
    exempt = _require_published_details(cache, evidence)
    if first_handoff:
        verify_history(repo, originals, evidence, selected=set(selection["rules"].values()), exempt=exempt)
    # Keep the candidate tree and the import spool on the data disk. /tmp can be RAM-backed.
    with TemporaryDirectory(prefix=".admrule-update-", dir=repo.parent) as temporary:
        candidate = Path(temporary) / "candidate"
        git("worktree", "add", "--detach", str(candidate), base)
        from core.publication import hand_over_state
        try:
            hand_over_state(repo, candidate)
            if run and run.removals:
                # Remove them before the import, so that a new document can take a free path (#123).
                commit_current_tree(candidate, run.removals, {}, selection["observed_on"])
            stats = import_from_cache(candidate, commit=True, serials=serials, skip_dedup=True, recovery_repo=repo,
                                      original_publications=originals,
                                      selected_serials=set(selection["rules"].values()))
            if not stats["errors"]:
                from .snapshot import reconcile_published_selection
                stats.update(reconcile_published_selection(candidate, selection))
                if run and run.removals:
                    stats["snapshot_deleted"] += len(run.removals)
                    stats["snapshot_committed"] += 1
                require_current_snapshot(candidate, selection)
                head = subprocess.check_output(["git", "-C", str(candidate), "rev-parse", "HEAD"]).decode().strip()
                if compiler_mode:
                    from core.compiler_handoff import require_repeal_sources
                    require_repeal_sources(candidate)
                if run:
                    deferred = {key.partition(":")[2] for key in pending(repo)}
                    run.verify_candidate(documents, evidence.keys(), candidate, deferred)
                    run.keep_released(selection, evidence.keys(), candidate, deferred)
                    run.finalize()
                    with run.staged_details(repo):
                        publish(repo, expected, head)
                else:
                    publish(repo, expected, head)
            return stats
        finally:
            try:
                hand_over_state(candidate, repo)
            finally:
                git("worktree", "remove", "--force", str(candidate))


def run(
    *,
    repo: Path = ADMRULE_REPO,
    limit: int | None = None,
    workers: int = CONCURRENT_WORKERS,
    commit: bool = False,
    knd: list[str] | None = None,
    org: str = "",
    days: int = 14,
    attachment_preparation: PreparationOptions | None = None,
    compiler_manifest: Path | None = None,
    compiler_attachments: str | None = None,
) -> dict[str, int]:
    if commit:
        # The full update imports into a candidate worktree, then moves the branch of this repository.
        require_own_repository(repo)
    from core.compiler_handoff import require_compiler_handoff
    first_handoff = require_compiler_handoff(
        repo, "admrules", manifest=compiler_manifest, attachments=compiler_attachments,
        full_commit=commit and limit is None and knd is None and not org,
        planned_rendering=effective_rendering(prepare=attachment_preparation is not None))
    if attachment_preparation is not None:
        configure_preparation_rendering()
    from .publication import identity
    initial = identity(repo) if commit and limit is None and knd is None and not org else None
    if initial is None:
        return _collect(repo, limit, workers, commit, knd, org, days, attachment_preparation, compiler_manifest, initial, first_handoff)
    _require_clean_worktree(repo)  # The run reads the current documents from HEAD.
    from core.publication import publication_state
    run = source_run.SourceRun(publication_state(repo), repo)
    token = source_run.active.set(run)
    try:
        return _collect(repo, limit, workers, commit, knd, org, days, attachment_preparation, compiler_manifest, initial, first_handoff)
    finally:
        source_run.active.reset(token)


def _prepare_attachments(serials: list[str], options: PreparationOptions):
    """Prepare the attachments of the revisions with a detail. The import also skips a revision without one (#301)."""
    from . import cache
    # Read the detail as the import does. A folder that cannot be listed must not hide a detail.
    available = [serial for serial in dict.fromkeys(serials) if cache.get_detail(serial) is not None]
    return prepare_attachments(ATTACHMENT_CORPUS, available, options)


def _decide(run: source_run.SourceRun, repo: Path, serials: list[str], selection: dict, unpublished: set[str],
            attachment_preparation):
    """Decide what the run changes for each rule, and return the attachment failures. A ``Hold`` names a rule without a decision."""
    run.find_reregistered(repo, [*serials, *selection["rules"].values()])
    check_publishable(repo, selection["rules"], serials, datetime.fromisoformat(selection["observed_on"]).date())
    run.removals, run.leaving = _confirm_leaving(repo, selection, serials)
    failures = None
    if attachment_preparation is not None:
        # A published past revision is not rendered again.
        selected = [serial for serial in serials if serial in unpublished]
        failures = _prepare_attachments([*selected, *selection["rules"].values()], attachment_preparation)
        run.forget_rendering()
    run.select_corrections(repo, selection)
    return failures


@retry_source_change
def _collect(repo, limit, workers, commit, knd, org, days, attachment_preparation, compiler_manifest, initial, first_handoff, *,
             _recheck=None):
    run = source_run.active.get()
    if run is not None:
        run.restart()  # A retry must not mix the responses of two source versions.
        run.collections += 1
    date_range = _date_range(days)
    logger.info("searching administrative rules in date range %s", date_range)
    entries = fetch_all_current(knd_values=knd, org=org, max_entries=limit, date_range=date_range)
    full_run = limit is None and knd is None and not org
    current = fetch_all_current(history=False) if full_run else []
    current_serials = _current_serials(entries + current, limit)
    _recheck = _recheck or {}
    if gone := _recheck.keys() - set(current_serials):
        # A revision without a detail left the lists of this run. The history list can still have it.
        entries = entries + listed_history(gone, set().union(*(_recheck[serial] for serial in gone)))
        current_serials = _current_serials(entries + current, limit)
    if run is not None:
        from core.publication import publication_state, revision_evidence
        entries = entries + _find_held(run, revision_evidence(publication_state(repo)), set(current_serials), _recheck)
        current_serials = _current_serials(entries + current, limit)
    unpublished = None
    if full_run and commit:
        # Use the publication evidence. A commit message alone does not prove a publication.
        from core.publication import publication_state, revision_evidence
        unpublished = set(current_serials) - revision_evidence(publication_state(repo)).keys()
    import_serials, recheck = current_serials, set(_recheck)
    if run is not None:
        # A cached detail must not end a hold. The source can have withdrawn the detail (#272).
        recheck |= {serial for item in _last_holds() for serial in item["unpublished"]} & unpublished
        for row in entries + current:
            if (serial := row.get("행정규칙일련번호")) in unpublished:
                run.listed_ids.setdefault(serial, set()).add(admrule_identity(row))
    no_result = set()
    fetch_counter = fetch_details(entries + current, workers=workers, limit=limit, refresh_current=full_run,
                                  unpublished=unpublished,
                                  recheck=recheck, no_result=no_result if run is not None else None)
    cached, fetched, fetch_errors = fetch_counter.snapshot()
    if no_result:
        _hold_missing(run, no_result, entries + current, unpublished & _recheck.keys())
        fetch_errors = 0  # Else, no_result is empty.
    if full_run and fetch_errors:
        raise RuntimeError(f"Incomplete administrative rule update: {fetch_errors} detail failures")
    if full_run and commit:
        # Recover absent published details before the snapshot rechecks earlier selections.
        from core.publication import publication_state, revision_evidence
        from . import cache
        _require_published_details(cache, revision_evidence(publication_state(repo)))
    if run is not None:
        # Request no optional detail before the necessary ones.
        refresh_in_turn(repo, current, datetime.now(ZoneInfo("Asia/Seoul")).date())
        run.rows = entries + current
        run.restore_held(repo)
    while full_run:
        try:
            selection = write_current_snapshot(current, history_entries=entries, repo=repo, workers=workers,
                                               read_history=listed_history)
            if run is not None:
                import_serials = [serial for serial in current_serials if serial not in run.held_serials]
                attachment_failures = _decide(run, repo, import_serials, selection, unpublished, attachment_preparation)
            if run is None or not run.restore_held(repo):
                break
        except Hold as exc:
            if run is None:
                raise
            run.hold(exc, repo)
        # Decide about all rules again without the held ones. This asks the source only what no earlier step asked.
        run.forget_decisions()
    if run is None and attachment_preparation is not None:
        # A published past revision is not rendered again.
        selected = [serial for serial in import_serials if unpublished is None or serial in unpublished]
        attachment_failures = _prepare_attachments([*selected, *(selection["rules"].values() if full_run else [])],
                                                   attachment_preparation)
    if run is not None:
        for item in selection.get("held", []):
            logger.warning("Hold admrule id=%s serial=%s (%s) since=%s unpublished=%s: %s", ",".join(item["ids"]),
                           ",".join(item["rules"].values()), item["name"], item["since"], ",".join(item["unpublished"]), item["reason"])
        run.log_revised_history(repo, selection["rules"])
        run.decide(repo, selection["rules"])
        import_stats = _publish_incremental(repo, import_serials, selection, expected=initial,
                                            compiler_mode=compiler_manifest is not None, first_handoff=first_handoff)
    else:
        import_stats = import_from_cache(repo, limit=None, commit=commit, serials=import_serials, skip_dedup=commit)
        if full_run and not import_stats["errors"]:
            import_stats.update(reconcile_current_snapshot(repo))
    if full_run:
        import_stats["snapshot_refetched"] = selection["refreshed_details"]
    stats = {
        "cached": cached,
        "fetched": fetched,
        "fetch_errors": fetch_errors,
        **import_stats,
    }
    if full_run and (held := len(selection.get("held", []))):
        stats["held"] = held
    recovery_count = len(pending(repo))
    if recovery_count:
        stats["recovery_pending"] = recovery_count
    logger.info("admrule update done: %s", stats)
    if attachment_preparation is not None:
        log_attachment_failures(ATTACHMENT_CORPUS, attachment_failures)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and import administrative rules")
    parser.add_argument("--repo", type=Path, default=ADMRULE_REPO)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--knd", action="append", help="행정규칙종류 code. Repeatable.")
    parser.add_argument("--org", default="", help="Optional law.go.kr org code filter")
    parser.add_argument("--days", type=int, default=14, help="Look back this many days for daily updates")
    from core.compiler_handoff import add_compiler_arguments
    add_compiler_arguments(parser)
    add_preparation_arguments(parser)
    args = parser.parse_args()
    from core.compiler_handoff import require_compiler_handoff
    require_compiler_handoff(args.repo, "admrules", manifest=args.compiler_manifest,
                             attachments=args.compiler_attachments,
                             full_commit=args.commit and args.limit is None and args.knd is None and not args.org,
                             planned_rendering=effective_rendering(prepare=args.prepare_attachments, requested=args.attachments))
    attachment_preparation = apply_preparation_arguments(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        stats = run(
            repo=args.repo,
            limit=args.limit,
            workers=args.workers,
            commit=args.commit,
            knd=args.knd,
            org=args.org,
            days=args.days,
            attachment_preparation=attachment_preparation,
            compiler_manifest=args.compiler_manifest,
            compiler_attachments=args.compiler_attachments,
        )
    except RebuildRequired as exc:
        raise SystemExit(str(exc)) from exc
    report_partial_fetch("Administrative rules", stats)
    # A full run stops at a fetch error. A partial update publishes the other rules, and then fails (#301).
    if stats.get("errors") or stats.get("fetch_errors") or stats.get("recovery_pending") or stats.get("held"):
        raise SystemExit(f"Administrative rule update incomplete: {stats}")


if __name__ == "__main__":
    main()
