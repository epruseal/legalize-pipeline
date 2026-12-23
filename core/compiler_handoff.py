"""Validate compiler baselines before an incremental update has side effects."""

import json
import os
from pathlib import Path
import re
import subprocess

from .attachments import rendering_root
from .process_status import exit_status
from .publication import PublicationReadError, _KEYS, _publications, discard_state, publication_state, source_tip


class CompilerHandoffError(PublicationReadError):
    """The repository does not meet the compiler handoff contract."""


def require_repeal_sources(repo: Path) -> None:
    """Reject missing raw identities and contradictory explicit repeal metadata."""
    from admrules.converter import is_repeal_revision

    state = publication_state(repo)
    for (identity, serial), sources in state.repeal_sources.items():
        for raw_ids, amendments, codes in sources:
            if raw_ids != (identity.encode(),) or not identity:
                raise CompilerHandoffError("Compiler repeal has no raw publication identity")
            if len(amendments) > 1 or len(codes) > 1:
                raise CompilerHandoffError("Compiler repeal metadata is ambiguous")
            amendment = amendments[0].decode() if amendments else ""
            code = codes[0].decode() if codes else ""
            if (amendment or code) and not is_repeal_revision({"제개정구분": amendment, "제개정구분코드": code}):
                raise CompilerHandoffError("Compiler repeal kind contradicts explicit metadata")


def _git(repo: Path, *args: str) -> bytes:
    """Run ``git args`` in ``repo`` and return its standard output.

    A failure names the command and its exit status. Other arguments and the standard error are not
    in the message.
    """
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    if result.returncode:
        raise CompilerHandoffError(f"Cannot read compiler baseline Git evidence: git {args[0]}"
                                   f"{exit_status(result.returncode)}")
    return result.stdout


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise CompilerHandoffError("Duplicate compiler manifest key")
        value[key] = item
    return value


def _enforcement(repo: Path, tip: str) -> None:
    if not tip:
        return
    paths = _git(repo, "ls-tree", "-r", "--name-only", "-z", tip).split(b"\0")
    if any(path.startswith((b".legalize/date-index/", b".legalize/candidates/")) for path in paths):
        raise CompilerHandoffError("Enforcement repositories do not support publication-date updates; "
                                     "use python -m core.enforcement_update")
    messages = _git(repo, "log", "--format=%B%x00", tip).split(b"\0")
    for message in messages:
        if (re.search(rb"^Effective-Date: \d{4}-\d{2}-\d{2}$", message, re.M)
                and (re.search(rb"^revision: .+$", message, re.M)
                     and re.search(rb"^event_date: .+$", message, re.M)
                     and re.search(rb"^status: .+$", message, re.M)
                     or message.lstrip().startswith(b"Record date snapshot "))):
            raise CompilerHandoffError("Enforcement history does not support publication-date updates; "
                                         "use python -m core.enforcement_update")


def require_compiler_handoff(
    repo: Path, corpus: str, *, manifest: Path | None = None,
    attachments: str | None = None, full_commit: bool = True, planned_rendering: bool | None = None,
) -> bool:
    """Check the explicit baseline and reject definitive enforcement evidence.

    Return True for the first update of an explicit baseline: HEAD is the commit that the compiler built.
    """
    repo = Path(repo)
    explicit = manifest is not None or attachments is not None
    if (repo / ".git").exists():
        config = _git(repo, "config", "--list").decode().lower().splitlines()
        if any(line.startswith("extensions.partialclone=") or re.match(r"remote\..*\.(promisor|partialclonefilter)=", line) for line in config):
            raise CompilerHandoffError("Compiler handoff refuses partial or promisor repositories")
        if explicit:
            if _git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
                raise CompilerHandoffError("Compiler handoff requires complete Git history")
            for name in ("shallow", "info/grafts"):
                path = Path(_git(repo, "rev-parse", "--git-path", name).decode().strip())
                path = path if path.is_absolute() else repo / path
                if path.exists() or path.is_symlink():
                    raise CompilerHandoffError("Compiler handoff refuses alternate ancestry")
            if _git(repo, "for-each-ref", "--format=%(refname)", "refs/replace").strip():
                raise CompilerHandoffError("Compiler handoff refuses replace references")
    tip = source_tip(repo)
    _enforcement(repo, tip)
    if not explicit:
        return False
    if manifest is None or attachments not in {"on", "off"}:
        raise CompilerHandoffError("Compiler handoff requires a manifest and an explicit attachment mode")
    actual_rendering = rendering_root() is not None if planned_rendering is None else planned_rendering
    if actual_rendering != (attachments == "on"):
        raise CompilerHandoffError("Compiler attachment declaration differs from the update rendering mode")
    if not full_commit:
        raise CompilerHandoffError("Compiler administrative-rule handoff requires an unfiltered commit run")
    try:
        value = json.loads(Path(manifest).read_text(encoding="utf-8"), object_pairs_hook=_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise CompilerHandoffError("Cannot read compiler manifest") from exc
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int or value["schema_version"] not in {1}:
        raise CompilerHandoffError("Unsupported compiler manifest schema")
    index = value.get("date_index")
    if not isinstance(index, dict) or type(index.get("schema_version")) is not int or index["schema_version"] not in {1}:
        raise CompilerHandoffError("Unsupported compiler date-index schema")
    build = value.get("head_commit_sha")
    if (value.get("output_kind") != "bare" or not isinstance(build, str)
            or not re.fullmatch(r"[0-9a-f]{40}", build) or index.get("head_commit_sha") != build
            or value.get("commit_date_basis") != "promulgation" or index.get("basis") != "promulgation"
            or index.get("dataset") != corpus
            or value.get("source_date_field") != {"laws": "공포일자", "admrules": "발령일자"}[corpus]):
        raise CompilerHandoffError("Compiler manifest mode, dataset or build HEAD differs")
    if corpus == "admrules" and (value.get("current_snapshot_policy") != "required_for_full_build"
                                    or type(value.get("current_snapshot_applied")) is not bool):
        raise CompilerHandoffError("Compiler administrative-rule baseline is not a verified full build")
    if not tip or _git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise CompilerHandoffError("Compiler handoff requires complete Git history")
    _git(repo, "cat-file", "-e", build + "^{commit}")
    _git(repo, "merge-base", "--is-ancestor", build, tip)
    _git(repo, "fsck", "--connectivity-only", "--no-dangling", tip)
    revisions = index.get("revisions")
    if not isinstance(revisions, list) or not revisions:
        raise CompilerHandoffError("Compiler baseline has no revision identities")
    _check_build_revisions(repo, corpus, build, tip, revisions)
    identity_key, revision_key = _KEYS[corpus]
    current = publication_state(repo)
    if corpus == "admrules":
        require_repeal_sources(repo)
    for fields in current.fields.values():
        if not fields.get(identity_key) or not fields.get(revision_key):
            raise CompilerHandoffError("Compiler historical body has no publication identity")
    return build == tip


def _check_build_revisions(repo: Path, corpus: str, build: str, tip: str, revisions: list) -> None:
    """Finish the build check before the caller loads the current history."""
    if build != tip:
        # The CLI can already have cached the current history before the API call.
        discard_state(repo)
    try:
        state = publication_state(repo) if build == tip else _publications(str(repo.resolve()), build)
    except Exception as exc:
        raise CompilerHandoffError("Cannot read compiler baseline publications") from exc
    declared = []
    for revision in revisions:
        if (not isinstance(revision, dict) or not isinstance(revision.get("identity"), str)
                or not revision["identity"] or not isinstance(revision.get("revision"), str)
                or not revision["revision"]):
            raise CompilerHandoffError("Compiler revision has no verified publication identity")
        kind = corpus
        if corpus == "admrules":
            if type(revision.get("repeal")) is not bool:
                raise CompilerHandoffError("Compiler revision has no explicit repeal kind")
            repeal = ("admrules_repeal", revision["identity"], revision["revision"]) in state.records
            if revision["repeal"] != repeal:
                raise CompilerHandoffError("Compiler revision repeal kind differs from publication evidence")
            kind = "admrules_repeal" if repeal else corpus
        record = (kind, revision["identity"], revision["revision"])
        if record not in state.records:
            raise CompilerHandoffError("Compiler revision has no verified publication identity")
        declared.append(record)
    expected = {item for item in state.records if item[0] == corpus}
    if corpus == "admrules":
        expected = {item for item in state.records if item[0] == "admrules_repeal" or
                    (item[0] == corpus and ("admrules_repeal", item[1], item[2]) not in state.records)}
    if len(declared) != len(set(declared)) or set(declared) != expected:
        raise CompilerHandoffError("Compiler manifest revisions differ from the complete build publications")


def add_compiler_arguments(parser) -> None:
    parser.add_argument("--compiler-manifest", type=Path, help="Explicit external manifest of the compiler baseline")
    parser.add_argument("--compiler-attachments", choices=("on", "off"), help="Declare the compiler attachment mode")
