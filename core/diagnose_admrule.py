"""Check one fixed detail path without saving the reconstructed bytes."""
import argparse
import hashlib
import json
import re
import xml.parsers.expat as xp
from pathlib import Path

LIMIT = 1024 * 1024
UNKNOWN = 'unconfirmed'
STATUS = 'status_only_Y_to_N'
ROOT = 'AdmRulService'
INFO = '행정규칙기본정보'
FIELD = '현행여부'
OPEN = f'<{FIELD}>'.encode()
LITERAL = OPEN + f'N</{FIELD}>'.encode()


def classify(src: bytes, expected: str) -> str:
    if len(src) > LIMIT or not re.fullmatch('[0-9a-f]{64}', expected):
        return UNKNOWN
    parser = xp.ParserCreate(namespace_separator='|')
    stack = []
    info_seen = False
    pos = None

    def reject(*args):
        raise ValueError('ambiguous detail')

    def start(name, attrs):
        nonlocal info_seen, pos
        local = name.rsplit('|', 1)[-1]
        if not stack and name != ROOT:
            reject()
        if local == INFO:
            if info_seen or name != INFO or stack != [ROOT]:
                reject()
            info_seen = True
        if local == FIELD:
            if name != FIELD or stack != [ROOT, INFO] or pos is not None or attrs:
                reject()
            if not src.startswith(LITERAL, parser.CurrentByteIndex):
                reject()
            pos = parser.CurrentByteIndex + len(OPEN)
        stack.append(name)

    parser.StartDoctypeDeclHandler = reject
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: stack.pop()
    try:
        parser.Parse(src, True)
    except (xp.ExpatError, ValueError, LookupError):
        return UNKNOWN
    if pos is None:
        return UNKNOWN
    candidate = src[:pos] + b'Y' + src[pos + 1:]
    return STATUS if hashlib.sha256(candidate).hexdigest() == expected else UNKNOWN


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate date index field')
    return fields


def diagnose(repo: Path, cache: Path, source: str) -> str:
    """Use the exact cache key from the main branch of a small local baseline."""
    if not re.fullmatch(r'(?:retired/)?[0-9]+\.xml', source):
        return UNKNOWN
    try:
        from .enforcement_update import Git, MAIN, read_index

        path = cache / source
        if cache.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return UNKNOWN
        class DiagnosticGit(Git):
            def objects(self, names):
                # Validate the same bytes that read_index consumes.
                objects = super().objects(names)
                for kind, raw in objects:
                    if kind != 'blob':
                        raise ValueError('invalid index object')
                    json.loads(raw, object_pairs_hook=_unique_fields)
                return objects

        git = DiagnosticGit(repo, {'GIT_OPTIONAL_LOCKS': '0', 'GIT_ALLOW_PROTOCOL': 'file',
                                   'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_CEILING_DIRECTORIES': str(repo.resolve().parent)})
        if Path(git.text('rev-parse', '--absolute-git-dir')).resolve() != repo.resolve():
            return UNKNOWN
        head = git.text('show-ref', '--verify', '--hash', MAIN)
        if git.text('cat-file', '-t', head) != 'commit':
            return UNKNOWN
        index = read_index(git, head, 'admrules')
        key = index.sources[source]
        occurrences = index.revisions[key]['occurrences']
        if sum(item['source_path'] == source for item in occurrences) != 1:
            return UNKNOWN
        with path.open('rb') as stream:
            return classify(stream.read(LIMIT + 1), key[2])
    except Exception:
        # Do not expose file names, XML fragments or Git diagnostics.
        return UNKNOWN


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--repo', type=Path, required=True)
    args.add_argument('--cache', type=Path, required=True)
    args.add_argument('--source', required=True)
    options = args.parse_args()
    print(diagnose(options.repo, options.cache, options.source))
