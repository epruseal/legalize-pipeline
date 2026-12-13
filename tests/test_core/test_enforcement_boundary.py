"""Differential tests for the cache input boundary of core.enforcement_update.

Each case changes an adopted cache, then runs the real compiler full build and the incremental
update on the same cache. The incremental update accepts exactly when the full build succeeds,
with the same history. A refusal leaves the repository and the state reference unchanged. A
refusal of an input that the full build accepts is allowed only for the documented policy
refusals, and only when the full build really changes an existing revision.

Set LEGALIZE_BOUNDARY_LOG to a file path to record one JSON line per case.
"""
import json
import os
from pathlib import Path
import subprocess

import pytest

from core import enforcement_update
from core.enforcement_update import EnforcementUpdateError, update

from .test_enforcement_update import (  # noqa: F401
    LAWS, RULES, baseline, compiler, git, history_log, law, options, repository_state, root, rule,
)

HISTORY = [{'법령일련번호': '601', '제개정구분명': '일부개정'}]
NEW_LAW = law('000021', '경계법', '999', '20261202', '20261218', '경계 본문')
NEW_RULE = rule('R7', '7001', '경계 지침', '20261202', '20261218', '경계 본문', ministry='법무부')
HTML = b'<html>error</html>'
POLICY = ('A published source changed', 'missing from the cache', 'changes the existing revision',
          'shadows a published retired source', 'Law history changed for a published revision',
          'A new source changes an existing revision', 'An existing source changes its revision copy',
          'A new source removes an existing revision')
# The admrules compiler records a non-UTF-8 name with lossy replacement in the date index, so the
# name cannot identify the file. The update refuses it; README documents this one exception.
NAME_POLICY = 'A cache entry name is not valid UTF-8'
COMPILER_REFUSALS = ('Compiler subset build failed', 'The compiler refuses the law history cache')


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


def folder(path, inner=None):
    path.mkdir(parents=True)
    if inner:
        write(path / inner[0], inner[1])


def link(path, target):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path)


def unreadable(path, data):
    write(path, data)
    path.chmod(0)


def history(cache, name, data):
    write(cache / 'history' / name, data if isinstance(data, (bytes, str)) else json.dumps(data, ensure_ascii=False))


def replace_with_file(path):
    for child in path.iterdir():
        child.unlink()
    path.rmdir()
    write(path, b'not a folder')


LAW_CASES = {
    # Source entries in detail/.
    'new_valid_source': lambda c: write(c / 'detail/999.xml', NEW_LAW),
    'new_unparsable_source': lambda c: write(c / 'detail/999.xml', HTML),
    'new_empty_file': lambda c: write(c / 'detail/999.xml', b''),
    'new_folder_named_xml': lambda c: folder(c / 'detail/998.xml'),
    'new_folder_named_xml_with_file': lambda c: folder(c / 'detail/998.xml', ('a.xml', NEW_LAW)),
    'name_is_only_extension': lambda c: write(c / 'detail/.xml', NEW_LAW),
    'name_starts_with_two_dots': lambda c: write(c / 'detail/..xml', NEW_LAW),
    'upper_case_extension': lambda c: write(c / 'detail/999.XML', NEW_LAW),
    'trailing_dot_name': lambda c: write(c / 'detail/999.xml.', NEW_LAW),
    'other_extension': lambda c: write(c / 'detail/999.xml.bak', HTML),
    'nested_folder': lambda c: folder(c / 'detail/sub', ('999.xml', NEW_LAW)),
    'broken_link': lambda c: link(c / 'detail/996.xml', c / 'nowhere.xml'),
    'link_to_valid_file': lambda c: (write(c / 'outside.bin', NEW_LAW), link(c / 'detail/999.xml', c / 'outside.bin')),
    'link_to_folder': lambda c: (folder(c / 'outside'), link(c / 'detail/995.xml', c / 'outside')),
    'unreadable_file': lambda c: unreadable(c / 'detail/994.xml', NEW_LAW),
    'non_utf8_name': lambda c: write(Path(os.fsdecode(bytes(c / 'detail') + b'/\xff.xml')), NEW_LAW),
    'published_source_becomes_folder': lambda c: ((c / 'detail/601.xml').unlink(), folder(c / 'detail/601.xml')),
    'published_source_emptied': lambda c: write(c / 'detail/601.xml', b''),
    'published_source_removed': lambda c: (c / 'detail/601.xml').unlink(),
    'published_source_unreadable': lambda c: (c / 'detail/601.xml').chmod(0),
    # History entries in history/.
    'history_integer_serial_new': lambda c: history(c, 'n.json', [{'법령일련번호': 999, '제개정구분명': '제정'}]),
    'history_integer_serial_published': lambda c: history(c, 'h.json', [{'법령일련번호': 601, '제개정구분명': '일부개정'}]),
    'history_float_serial': lambda c: history(c, 'n.json', [{'법령일련번호': 9.5}]),
    'history_null_amendment': lambda c: history(c, 'n.json', [{'법령일련번호': '999', '제개정구분명': None}]),
    'history_missing_amendment': lambda c: history(c, 'n.json', [{'법령일련번호': '999'}]),
    'history_missing_serial': lambda c: history(c, 'n.json', [{'제개정구분명': '제정'}]),
    'history_extra_field': lambda c: history(c, 'n.json', [{'법령일련번호': '999', '제개정구분명': '제정', 'x': 1}]),
    'history_duplicate_field': lambda c: history(c, 'n.json', '[{"법령일련번호": "999", "법령일련번호": "998"}]'),
    'history_object_not_list': lambda c: history(c, 'n.json', {'법령일련번호': '999'}),
    'history_array_entry': lambda c: history(c, 'n.json', [['999', '제정']]),
    'history_array_entry_one_field': lambda c: history(c, 'n.json', [['999']]),
    'history_array_entry_three_fields': lambda c: history(c, 'n.json', [['999', '제정', 'x']]),
    'history_array_entry_empty': lambda c: history(c, 'n.json', [[]]),
    'history_nested_array': lambda c: history(c, 'n.json', [[['999']]]),
    'history_published_as_array': lambda c: history(c, 'h.json', [['601', '일부개정']]),
    'history_published_repeal_as_array': lambda c: history(c, 'h.json', [['601', '폐지']]),
    'history_published_amendment_changed': lambda c: history(c, 'h.json', [{'법령일련번호': '601', '제개정구분명': '폐지'}]),
    'history_published_in_place_duplicate_field': lambda c: history(
        c, 'h.json', '[{"법령일련번호": "601", "제개정구분명": "일부개정", "제개정구분명": "일부개정"}]'),
    'history_published_entry_removed': lambda c: history(c, 'h.json', []),
    'history_empty_list': lambda c: history(c, 'n.json', []),
    'history_empty_file': lambda c: history(c, 'n.json', b''),
    'history_byte_order_mark': lambda c: history(c, 'n.json', '﻿[]'.encode()),
    'history_invalid_utf8': lambda c: history(c, 'n.json', b'[{"\xff": 1}]'),
    'history_folder_named_json': lambda c: folder(c / 'history/d.json'),
    'history_name_is_only_extension': lambda c: history(c, '.json', b'not json'),
    'history_upper_case_extension': lambda c: history(c, 'n.JSON', b'not json'),
    'history_name_like_empty_diagnostic': lambda c: history(c, 'no valid XML entries.json', '[{"법령일련번호": "1", "법령일련번호": "2"}]'),
    'history_non_utf8_name': lambda c: write(Path(os.fsdecode(bytes(c / 'history') + b'/\xff.json')), b'[]'),
    'history_broken_link': lambda c: link(c / 'history/b.json', c / 'nowhere.json'),
    'history_unreadable': lambda c: unreadable(c / 'history/u.json', b'[]'),
    'history_folder_becomes_file': lambda c: replace_with_file(c / 'history'),
    'history_with_new_source': lambda c: (write(c / 'detail/999.xml', NEW_LAW),
                                         history(c, 'n.json', [['999', '제정']])),
    'history_bad_with_new_source': lambda c: (write(c / 'detail/999.xml', NEW_LAW),
                                             history(c, 'n.json', [{'법령일련번호': 999}])),
}

RULE_CASES = {
    'new_valid_source': lambda c: write(c / '7001.xml', NEW_RULE),
    'new_unparsable_active': lambda c: write(c / '7001.xml', HTML),
    'new_empty_active': lambda c: write(c / '7001.xml', b''),
    'new_folder_named_xml': lambda c: folder(c / '7002.xml'),
    'name_is_only_extension': lambda c: write(c / '.xml', NEW_RULE),
    'name_starts_with_two_dots': lambda c: write(c / '..xml', NEW_RULE),
    'upper_case_extension': lambda c: write(c / '7001.XML', HTML),
    'nested_folder': lambda c: folder(c / 'sub', ('7001.xml', HTML)),
    'broken_link_active': lambda c: link(c / '7003.xml', c / 'nowhere.xml'),
    'unreadable_active': lambda c: unreadable(c / '7004.xml', NEW_RULE),
    'non_utf8_name': lambda c: write(Path(os.fsdecode(bytes(c) + b'/\xff.xml')), NEW_RULE),
    'retired_regular_file': lambda c: write(c / 'retired', b'not a folder'),
    'retired_broken_link': lambda c: link(c / 'retired', c / 'nowhere'),
    'retired_link_to_folder': lambda c: (folder(c / 'archive', ('7001.xml', NEW_RULE)), link(c / 'retired', c / 'archive')),
    'retired_new_valid_copy': lambda c: write(c / 'retired/7001.xml', NEW_RULE),
    'retired_unshadowed_unparsable': lambda c: write(c / 'retired/7001.xml', HTML),
    'retired_unshadowed_folder': lambda c: folder(c / 'retired/7001.xml'),
    'retired_shadowed_unparsable': lambda c: write(c / 'retired/2001.xml', HTML),
    'retired_shadowed_empty': lambda c: write(c / 'retired/2001.xml', b''),
    'retired_shadowed_folder': lambda c: folder(c / 'retired/2001.xml'),
    'retired_shadowed_broken_link': lambda c: link(c / 'retired/2001.xml', c / 'nowhere.xml'),
    'retired_shadowed_same_copy': lambda c: write(c / 'retired/1001.xml', RULES['1001']),
    'retired_nested_folder': lambda c: folder(c / 'retired/sub', ('7001.xml', HTML)),
    'retired_shadowed_with_unrelated_source': lambda c: (write(c / 'retired/2001.xml', HTML), write(c / '7001.xml', NEW_RULE)),
    'published_active_becomes_folder': lambda c: ((c / '2001.xml').unlink(), folder(c / '2001.xml')),
    'published_active_unparsable': lambda c: write(c / '2001.xml', HTML),
    'published_active_removed': lambda c: (c / '2001.xml').unlink(),
}


def adopt(root, corpus):
    if corpus == 'laws':
        repo, manifest, cache = baseline(root, 'laws', LAWS, history=HISTORY)
    else:
        repo, manifest, cache = baseline(root, 'admrules', RULES)
    update(options(root, corpus, repo, cache, manifest))
    return repo, cache


def existing_revision_changed(repo, full, corpus):
    base = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', corpus)
    other = enforcement_update.read_index(enforcement_update.Git(full), 'refs/heads/main', corpus)
    normalized = enforcement_update._normalized
    return any(key not in other.revisions or normalized(value, True) != normalized(other.revisions[key], True)
               for key, value in base.revisions.items())


def record(entry):
    path = os.environ.get('LEGALIZE_BOUNDARY_LOG')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')


@pytest.mark.parametrize('corpus,case', [('laws', name) for name in LAW_CASES] + [('admrules', name) for name in RULE_CASES])
def test_incremental_accepts_exactly_what_the_compiler_accepts(root, corpus, case):
    repo, cache = adopt(root, corpus)
    (LAW_CASES if corpus == 'laws' else RULE_CASES)[case](cache)
    compare(root, repo, cache, corpus, case)


def compare(root, repo, cache, corpus, case):
    """Run the full build and the update on one cache, record both and check that they agree."""
    binary, _ = compiler(corpus)
    full_dir = root / 'full.git'
    full = subprocess.run([str(binary), str(cache), '-o', str(full_dir), '--manifest', str(root / 'full.json'),
                           '--commit-date-basis', 'enforcement'], capture_output=True)
    before = repository_state(repo)
    try:
        stats = update(options(root, corpus, repo, cache))
        outcome, message = 'accepted', json.dumps({k: v for k, v in stats.items() if k != 'head'})
    except EnforcementUpdateError as exc:
        outcome, message = 'refused', str(exc)
    entry = {'corpus': corpus, 'case': case, 'full_exit': full.returncode,
             'full_error': full.stderr.decode(errors='replace').strip().splitlines()[-1:] if full.returncode else [],
             'incremental': outcome, 'message': message}
    if outcome == 'accepted':
        entry['same_history'] = full.returncode == 0 and history_log(repo) == history_log(full_dir)
        record(entry)
        assert entry['same_history']
        return
    entry['repository_unchanged'] = repository_state(repo) == before
    if full.returncode == 0:
        entry['policy_refusal'] = message == NAME_POLICY or (
            any(text in message for text in POLICY) and existing_revision_changed(repo, full_dir, corpus))
    record(entry)
    assert entry['repository_unchanged']
    assert full.returncode != 0 or entry['policy_refusal']
    # The pipeline does not judge an input itself: a refusal comes from a compiler run or a policy.
    assert message in COMPILER_REFUSALS or message == NAME_POLICY or any(text in message for text in POLICY)
    work = root / 'work'
    assert not list(work.glob('run-*'))


SEQUENCES = {
    ('laws', 'ignored_empty_file_becomes_folder'): (
        lambda c: write(c / 'detail/999.xml', b''),
        lambda c: ((c / 'detail/999.xml').unlink(), folder(c / 'detail/999.xml'))),
    ('laws', 'ignored_unparsable_file_becomes_broken_link'): (
        lambda c: write(c / 'detail/999.xml', HTML),
        lambda c: ((c / 'detail/999.xml').unlink(), link(c / 'detail/999.xml', c / 'nowhere.xml'))),
    ('laws', 'ignored_empty_file_becomes_valid'): (
        lambda c: write(c / 'detail/999.xml', b''),
        lambda c: write(c / 'detail/999.xml', NEW_LAW)),
    ('laws', 'accepted_history_becomes_folder'): (
        lambda c: history(c, 'n.json', []),
        lambda c: ((c / 'history/n.json').unlink(), folder(c / 'history/n.json'))),
    ('admrules', 'ignored_shadowed_copy_becomes_folder'): (
        lambda c: write(c / 'retired/2001.xml', b''),
        lambda c: ((c / 'retired/2001.xml').unlink(), folder(c / 'retired/2001.xml'))),
    ('admrules', 'ignored_shadowed_copy_loses_shadow'): (
        lambda c: write(c / 'retired/2001.xml', HTML),
        lambda c: (c / '2001.xml').unlink()),
}


@pytest.mark.parametrize('corpus,case', sorted(SEQUENCES))
def test_second_day_change_of_an_accepted_entry_matches_the_compiler(root, corpus, case):
    repo, cache = adopt(root, corpus)
    first, second = SEQUENCES[(corpus, case)]
    first(cache)
    update(options(root, corpus, repo, cache))
    second(cache)
    compare(root, repo, cache, corpus, case)

