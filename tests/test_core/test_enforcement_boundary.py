"""Differential tests for the cache input boundary of core.enforcement_update.

Each case changes an adopted cache, then runs the real compiler full build and the incremental
update on the same cache. A case outside the supported input domain (links, special files,
non-UTF-8 names, a folder with a source name, a folder that is not a real folder or cannot be
listed) must be refused before any change. Inside the domain, the incremental update accepts
exactly when the full build succeeds, with the same history. A refusal leaves the repository and
the state reference unchanged. Inside the domain, a refusal of an input that the full build
accepts is allowed only for the documented policy refusals (README):

- the full build changes an existing revision or the order of existing revisions;
- an event-date refusal, and the full build changes the commit SHAs of existing revisions;
- history nesting beyond the Python JSON reader limit;
- an undated revision with more than one source copy.

Set LEGALIZE_BOUNDARY_LOG to a file path to record one JSON line per case.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import unicodedata

import pytest

from core import enforcement_update
from core.enforcement_update import EnforcementUpdateError, update

from .test_enforcement_update import (  # noqa: F401
    LAWS, RULES, add, baseline, compiler, git, history_log, law, options, repository_state, root, rule,
)

HISTORY = [{'법령일련번호': '601', '제개정구분명': '일부개정'}]
NEW_LAW = law('000021', '경계법', '999', '20261202', '20261218', '경계 본문')
NEW_RULE = rule('R7', '7001', '경계 지침', '20261202', '20261218', '경계 본문', ministry='법무부')
HTML = b'<html>error</html>'
POLICY = ('A published source changed', 'missing from the cache', 'changes the existing revision',
          'Law history changed for a published revision',
          'A new source changes an existing revision', 'An existing source changes its revision copy',
          'A new source removes an existing revision')
ORDER_POLICY = 'Subset order differs from the baseline date group'
# Event-date refusals: the full build puts the preservation commit of undated copies elsewhere, so
# it changes the commit SHAs of existing revisions.
EVENT_POLICY = ('A new source has no event date', 'A new source moves the first event date of undated copies',
                'A new source changes the order of undated copies')
# The Python JSON reader has a nesting limit; serde has none for ignored values.
NESTING_POLICY = 'Law history nesting exceeds the reader limit'
# The preservation order check supports only undated revisions with a single source copy. This
# refusal counts as policy only when the baseline has such a revision.
SINGLE_COPY_POLICY = enforcement_update.SINGLE_COPY_POLICY
# Refusals of the existing-data invariant (_check_existing): the full build changes existing
# commit SHAs.
INVARIANT = ('A new source changes the existing revision', 'A new source changes the existing date-index record',
             'Subset commit differs from the existing revision commit', 'A new source changes the order of undated copies')
COMPILER_REFUSALS = ('Compiler subset build failed', 'The compiler refuses the law history cache')
DOMAIN_REFUSAL = 'Unsupported cache input'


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


def unix_socket(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # A socket address is short, so bind a relative name inside the parent folder.
    here = os.getcwd()
    os.chdir(path.parent)
    try:
        server = socket.socket(socket.AF_UNIX)
        server.bind(path.name)
        server.close()
    finally:
        os.chdir(here)


def label(mst, amendment):
    return [{'법령일련번호': mst, '제개정구분명': amendment}]


def replace_with_link(path):
    target = path.parent / (path.name + '-real')
    path.rename(target)
    link(path, target)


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
    'socket_named_xml': lambda c: unix_socket(c / 'detail/993.xml'),
    'socket_with_other_name': lambda c: unix_socket(c / 'detail/sock'),
    'link_with_other_name': lambda c: link(c / 'detail/notes', c / 'detail/601.xml'),
    'detail_folder_is_link': lambda c: replace_with_link(c / 'detail'),
    'detail_folder_unreadable': lambda c: (c / 'detail').chmod(0o300),
    'history_folder_is_link': lambda c: replace_with_link(c / 'history'),
    'history_folder_unreadable': lambda c: (c / 'history').chmod(0o300),
    'history_socket': lambda c: unix_socket(c / 'history/s.json'),
    'history_non_utf8_name_order': lambda c: (
        write(Path(os.fsdecode(bytes(c / 'history') + b'/\xff.json')), json.dumps(label('601', '폐지'), ensure_ascii=False)),
        history(c, 'Ａ.json', label('601', '일부개정'))),
    'history_two_files_last_one_wins_repeal': lambda c: (history(c, 'z.json', label('601', '폐지'))),
    'history_two_files_last_one_wins_same': lambda c: (history(c, 'a.json', label('601', '폐지'))),
    'history_utf8_name_order_fullwidth': lambda c: (
        history(c, 'x.json', label('601', '폐지')), history(c, 'Ａ.json', label('601', '일부개정'))),
    'history_invalid_utf8_in_unknown_value': lambda c: history(
        c, 'n.json', '[{"법령일련번호": "999", "제개정구분명": "제정", "x": "'.encode() + b'\xff"}]'),
    'history_long_integer_in_unknown_field': lambda c: history(c, 'n.json', '[{"법령일련번호": "999", "x": ' + '1' * 5000 + '}]'),
    'history_long_float_in_unknown_field': lambda c: history(c, 'n.json', '[{"법령일련번호": "999", "x": 1.' + '5' * 5000 + 'e3}]'),
    'history_published_label_whole_revision': lambda c: history(c, 'h.json', label('601', '전부개정')),
    'history_published_label_other_law': lambda c: history(c, 'h.json', label('601', '타법개정')),
    'history_published_label_enactment': lambda c: history(c, 'h.json', label('601', '제정')),
    'history_published_label_empty': lambda c: history(c, 'h.json', label('601', '')),
    'new_copy_of_published_bytes': lambda c: write(c / 'detail/999.xml', LAWS['601']),
    'new_source_without_publication_date': lambda c: write(
        c / 'detail/999.xml', law('000021', '경계법', '999', '', '20270101', '경계 본문')),
    'history_deep_nesting_in_unknown_field': lambda c: history(
        c, 'n.json', '[{"법령일련번호": "999", "x": ' + '[' * 12000 + ']' * 12000 + '}]'),
    'new_undated_revision': lambda c: write(c / 'detail/999.xml', law('000040', '미정법', '999', '', '', '미정 본문')),
    'new_name_in_nfd_of_published_name': lambda c: write(
        c / 'detail/999.xml', law('000041', unicodedata.normalize('NFD', '나법'), '999', '20261202', '20261218', 'NFD 본문')),
    'new_name_differs_only_in_case': lambda c: write(c / 'detail/999.xml', law('000042', 'Abc법', '999', '20261202',
                                                                              '20261218', '대소문자 본문')),
    'new_path_under_a_published_file': lambda c: write(
        c / 'detail/999.xml', law('000043', '나법/법률.md/별표', '999', '20261202', '20261218', '조상 본문')),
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
    'new_undated_revision': lambda c: write(
        c / '6001.xml', rule('R6', '6001', '미정 지침', '00000000', '99991231', '내용', ministry='법무부')),
    'new_name_in_nfd_of_published_name': lambda c: write(
        c / '7006.xml', rule('R8', '7006', unicodedata.normalize('NFD', '나 지침'), '20261202', '20261218', 'NFD 본문')),
    'socket_named_xml': lambda c: unix_socket(c / '7005.xml'),
    'retired_link_with_other_name': lambda c: link(c / 'retired/notes', c / '2001.xml'),
    'retired_unreadable': lambda c: folder(c / 'retired') or (c / 'retired').chmod(0o300),
    'retired_unparsable_copy_of_every_active': lambda c: [write(c / f'retired/{n}.xml', HTML) for n in ('1001', '1003', '2001')],
    'current_snapshot_file': lambda c: write(c / 'current_snapshot.json', b'{"schema_version": 1}'),
    'other_regular_file_in_root': lambda c: write(c / 'notes.txt', b'x'),
    'published_active_becomes_folder': lambda c: ((c / '2001.xml').unlink(), folder(c / '2001.xml')),
    'published_active_unparsable': lambda c: write(c / '2001.xml', HTML),
    'published_active_removed': lambda c: (c / '2001.xml').unlink(),
}


OUT_OF_DOMAIN = {
    ('laws', name) for name in (
        'new_folder_named_xml', 'new_folder_named_xml_with_file', 'broken_link', 'link_to_valid_file',
        'link_to_folder', 'non_utf8_name', 'published_source_becomes_folder', 'socket_named_xml',
        'socket_with_other_name', 'link_with_other_name', 'detail_folder_is_link', 'detail_folder_unreadable',
        'history_folder_named_json', 'history_non_utf8_name',
        'history_broken_link', 'history_folder_becomes_file', 'history_folder_is_link', 'history_folder_unreadable',
        'history_socket', 'history_non_utf8_name_order', 'accepted_history_becomes_folder',
        'ignored_empty_file_becomes_folder', 'ignored_unparsable_file_becomes_broken_link')
} | {
    ('admrules', name) for name in (
        'new_folder_named_xml', 'broken_link_active', 'non_utf8_name', 'retired_regular_file', 'retired_broken_link',
        'retired_link_to_folder', 'retired_unshadowed_folder', 'retired_shadowed_folder',
        'retired_shadowed_broken_link', 'published_active_becomes_folder', 'socket_named_xml', 'retired_unreadable',
        'retired_link_with_other_name',
        'ignored_shadowed_copy_becomes_folder')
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


def existing_order_changed(repo, full, corpus):
    base = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', corpus)
    other = enforcement_update.read_index(enforcement_update.Git(full), 'refs/heads/main', corpus)
    orders = enforcement_update._rank_orders(base), enforcement_update._rank_orders(other)
    return any([key for key in after if key in base.ranks] != before
               for before, after in zip(orders[0], orders[1]))


def existing_commits_changed(repo, full):
    """Return True when the full build lacks a commit SHA of the baseline history."""
    before = {line.split()[0] for line in history_log(repo).splitlines()}
    return not before <= {line.split()[0] for line in history_log(full).splitlines()}


def undated_pair(repo, corpus):
    """Return True when the baseline has an undated revision copy with more than one source."""
    index = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', corpus)
    copies = [index.sources[okey[2]] for okey in index.undated]
    return len(copies) != len(set(copies))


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
    try:
        full = subprocess.run([str(binary), str(cache), '-o', str(full_dir), '--manifest', str(root / 'full.json'),
                               '--commit-date-basis', 'enforcement'], capture_output=True)
        before = repository_state(repo)
        try:
            stats = update(options(root, corpus, repo, cache))
            outcome, message = 'accepted', json.dumps({k: v for k, v in stats.items() if k != 'head'})
        except EnforcementUpdateError as exc:
            outcome, message = 'refused', str(exc)
    finally:
        subprocess.run(['chmod', '-R', 'u+rwX', str(cache)], check=False)
    domain = 'outside' if (corpus, case) in OUT_OF_DOMAIN else 'inside'
    entry = {'corpus': corpus, 'case': case, 'domain': domain, 'full_exit': full.returncode,
             'full_error': full.stderr.decode(errors='replace').strip().splitlines()[-1:] if full.returncode else [],
             'incremental': outcome, 'message': message}
    if outcome == 'refused':
        entry['repository_unchanged'] = repository_state(repo) == before
    if domain == 'outside':
        record(entry)
        assert outcome == 'refused' and message.startswith(DOMAIN_REFUSAL) and entry['repository_unchanged']
        assert not list((root / 'work').glob('run-*'))
        return entry
    if outcome == 'accepted':
        entry['same_history'] = full.returncode == 0 and history_log(repo) == history_log(full_dir)
        record(entry)
        assert entry['same_history']
        return entry
    if full.returncode == 0:
        entry['policy_refusal'] = (
            (any(text in message for text in POLICY) and existing_revision_changed(repo, full_dir, corpus))
            or (message == ORDER_POLICY and existing_order_changed(repo, full_dir, corpus))
            or (message in EVENT_POLICY and existing_commits_changed(repo, full_dir))
            or (any(message.startswith(text) for text in INVARIANT) and existing_commits_changed(repo, full_dir))
            or (message == SINGLE_COPY_POLICY and undated_pair(repo, corpus))
            or message == NESTING_POLICY)
    record(entry)
    assert entry['repository_unchanged']
    assert full.returncode != 0 or entry['policy_refusal']
    # Inside the domain, a refusal comes from a compiler run or a policy, never from the domain check.
    assert (message.startswith(COMPILER_REFUSALS) or message in (ORDER_POLICY, NESTING_POLICY, SINGLE_COPY_POLICY, *EVENT_POLICY)
            or any(text in message for text in POLICY) or any(message.startswith(text) for text in INVARIANT))
    assert not list((root / 'work').glob('run-*'))
    return entry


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



def test_new_file_at_an_ancestor_of_a_published_path_is_refused_like_the_full_build(root):
    # The baseline holds kr/차법/법률.md/법률.md. A new law at kr/차법/법률.md needs a file where a
    # folder is, so the full build fails. The update must refuse without a change.
    repo, manifest, cache = baseline(root, 'laws', {**LAWS, '901': law('000044', '차법/법률.md', '901', '20200110',
                                                                       '20200210', '자손 본문')}, history=HISTORY)
    update(options(root, 'laws', repo, cache, manifest))
    write(cache / 'detail/999.xml', law('000045', '차법', '999', '20261202', '20261218', '조상 본문'))
    entry = compare(root, repo, cache, 'laws', 'new_file_at_an_ancestor_of_a_published_path')
    assert entry['full_exit'] != 0 and entry['incremental'] == 'refused'


def test_new_path_under_a_published_file_is_refused_like_the_full_build(root):
    repo, cache = adopt(root, 'laws')
    LAW_CASES['new_path_under_a_published_file'](cache)
    entry = compare(root, repo, cache, 'laws', 'new_path_under_a_published_file')
    assert entry['full_exit'] != 0 and entry['incremental'] == 'refused'


# An admrules fetch run archives a withdrawn rule to retired/ (admrules.cache.prune_details). A
# later refresh fetch writes the same serial at the cache root (put_detail), and the archived copy
# stays. The baseline holds the archived copy only.
RETIRED = rule('RA', '2001', '같은 지침', '20200115', '20200301', 'A 본문')
REFETCH = {
    'same_bytes': (RETIRED, 'refused'),
    'other_bytes_same_identity': (rule('RA', '2001', '같은 지침', '20200115', '20200301', 'A 본문 변경'), 'accepted'),
    'other_identity': (rule('R9', '2001', '새 지침', '20261202', '20261218', '새 본문', ministry='법무부'), 'accepted'),
    'moves_the_path_claim': (rule('RC', '2001', '다른 지침', '20261202', '20261218', 'C 본문', ministry='법무부'), 'refused'),
}


@pytest.mark.parametrize('case', sorted(REFETCH))
def test_admrules_refetch_of_an_archived_serial_matches_the_compiler(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    sources = {'1001': RULES['1001'], '1003': RULES['1003'], 'retired/2001': RETIRED}
    if case == 'moves_the_path_claim':
        sources['3001'] = rule('RB', '3001', '같은 지침', '20200601', '20200701', 'B 본문')
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    raw, expected = REFETCH[case]
    admrule_cache.put_detail('2001', raw)
    assert admrule_cache.prune_details({'1001', '1003', '2001', '3001'}) == []
    entry = compare(root, repo, cache, 'admrules', 'refetch_' + case)
    assert entry['incremental'] == expected and entry['full_exit'] == 0


MINISTRIES = ['행정안전부', '법무부', '국토교통부', '환경부', '교육부', '국방부']


def copy_chain(pairs):
    """Return same-name active and retired copies of other identities that link directories."""
    sources = {}
    for index in range(pairs):
        serial = str(8101 + 100 * index)
        sources[serial] = rule(f'B{index}', serial, f'B{index} 지침', f'2019{index + 1:02d}01',
                               f'2019{index + 1:02d}15', f'B{index} 본문', ministry=MINISTRIES[index])
        sources['retired/' + serial] = rule(f'C{index}', serial, f'C{index} 지침', f'2018{index + 1:02d}01',
                                            f'2018{index + 1:02d}15', f'C{index} 본문', ministry=MINISTRIES[index + 1])
    return sources


@pytest.mark.parametrize('pairs', [2, 5])
def test_admrules_subset_range_reaches_a_fixed_point(root, pairs):
    repo, manifest, cache = baseline(root, 'admrules', {**RULES, **copy_chain(pairs)})
    update(options(root, 'admrules', repo, cache, manifest))
    write(cache / '9001.xml', rule('RN', '9001', '새 지침', '20261202', '20261218', '새 본문'))
    entry = compare(root, repo, cache, 'admrules', f'copy_chain_{pairs}')
    assert entry['incremental'] == 'accepted'


def test_laws_tie_with_a_published_non_numeric_number(root):
    sources = {**LAWS, '8601': law('000030', '사법', 'abc', '20200111', '20200401', 'x 본문1')}
    repo, manifest, cache = baseline(root, 'laws', sources, history=HISTORY)
    update(options(root, 'laws', repo, cache, manifest))
    write(cache / 'detail/999.xml', law('000031', '사법', '999', '20200111', '20261218', 'y 본문'))
    entry = compare(root, repo, cache, 'laws', 'tie_published_non_numeric')
    assert entry['full_exit'] == 101 and entry['incremental'] == 'refused'


# A date neighbor has a qualified path in the baseline. Without the claimant of the plain path in
# the subset build, the neighbor would get the plain path there. The laws compiler orders a date
# group by the path when the serials tie and one source of the group has no promulgation date.
@pytest.mark.parametrize('variant', ['qualified_neighbor', 'plain_neighbor', 'all_published'])
def test_date_neighbor_brings_its_directory(root, variant):
    name = '마법' if variant == 'plain_neighbor' else '가법'
    sources = {**LAWS, '951': law('000007', name, '951', '20261201', '20261220', '다른 본문')}
    repo, manifest, cache = baseline(root, 'laws', sources, history=HISTORY)
    update(options(root, 'laws', repo, cache, manifest))
    date = '20261201' if variant == 'all_published' else ''
    write(cache / 'detail/0951.xml', law('000050', name + '/법률-x', '77', date, '20261220', 'N 본문'))
    entry = compare(root, repo, cache, 'laws', 'date_neighbor_' + variant)
    assert entry['incremental'] == 'accepted'


def path_holders(repo, path):
    """Return the identities with a revision at ``path``."""
    index = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', 'laws')
    return {identity for identity, paths in index.paths.items() if path in paths}


# The laws compiler gives a third law of one name its own path when it has a law ID (compiler#60). A
# law without a law ID still shares the qualified path; its identity is its MST. A new revision that
# writes that path between two commits of other identities changes what the later repeal deletes, so
# every identity on that path replays from the subset build. The repeal 302 has the explicit law ID
# '301', so it belongs to the identity of the revision 301 and deletes its path. The collector does not
# store a response without a law ID (#205), so only a test makes this input.
def test_identities_on_a_shared_path_replay_from_the_subset(root):
    def entry(identity, serial, day, amendment='일부개정'):
        date = f'202101{day:02d}'
        return law(identity, '공통법', serial, date, date, serial, amendment=amendment)

    sources = {'101': entry('000001', '101', 1), '201': entry('000002', '201', 2), '301': entry('', '301', 3),
               '202': entry('000002', '202', 4, '폐지'), '302': entry('301', '302', 6, '폐지')}
    repo, manifest, cache = baseline(root, 'laws', sources)
    update(options(root, 'laws', repo, cache, manifest))
    assert path_holders(repo, 'kr/공통법/법률(법률).md') == {'000002', '301'}
    write(cache / 'detail/401.xml', entry('', '401', 5))
    entry_ = compare(root, repo, cache, 'laws', 'shared_qualified_path')
    assert entry_['incremental'] == 'accepted' and path_holders(repo, 'kr/공통법/법률(법률).md') == {'000002', '301', '401'}
    assert not git(repo, 'ls-tree', '-r', 'refs/heads/main', '--', 'kr/공통법/법률(법률).md').strip()


# Production shape (admrules): RQ claims the plain path of '공통 지침' in 국토교통부 first in compiler
# file order, so the revision 1002 of RM gets a '_제1002호' suffix there. RM has another revision
# in 법무부. A new rule that joins 법무부 makes RM a directory member, but RQ stays out of the
# subset, so 1002 gets the plain path in the subset build. The update compares 1002 without its
# path, and the published history keeps the baseline commit with the suffix path.
Q = rule('RQ', '1001', '공통 지침', '20200101', '20200201', 'Q 본문', ministry='국토교통부')
M1 = rule('RM', '1002', '공통 지침', '20200301', '20200401', 'M 본문1', ministry='국토교통부')
M2 = rule('RM', '1003', '공통 지침', '20210301', '20210401', 'M 본문2', ministry='법무부')
D = rule('RD', '1500', '날짜 지침', '20261201', '20261218', 'D 본문', ministry='법무부')
SPREAD = {
    'direct': ({'1001': Q, '1002': M1, '1003': M2},
               rule('RN', '9001', '새 지침', '20261202', '20261218', 'N 본문', ministry='법무부')),
    # Round-7 variant: the new rule is in another ministry and meets 법무부 through a date neighbor.
    'date_neighbor': ({'1001': Q, '1002': M1, '1003': M2, '1500': D},
                      rule('RN', '9001', '새 지침', '20261203', '20261218', 'N 본문', ministry='교육부')),
    # The date neighbor is also a directory neighbor of RM, and RM itself is a date neighbor.
    'date_and_directory_overlap': ({'1001': Q, '1002': M1, '1003': M2, '1500': D},
                                   rule('RN', '9001', '새 지침', '20210301', '20210401', 'N 본문', ministry='법무부')),
    'later_suffix_revision': ({'1001': Q, '1002': rule('RM', '1002', '공통 지침', '20261201', '20261225', 'M 본문1',
                                                        ministry='국토교통부'), '1003': M2},
                              rule('RN', '9001', '새 지침', '20261202', '20261218', 'N 본문', ministry='법무부')),
    'later_member_revision': ({'1001': Q, '1002': M1, '1003': M2,
                               '1005': rule('RM', '1005', '공통 지침', '20261210', '20261225', 'M 본문3', ministry='법무부')},
                              rule('RN', '9001', '새 지침', '20261202', '20261218', 'N 본문', ministry='법무부')),
    'control_plain_path': ({'1004': rule('RQ', '1004', '공통 지침', '20200101', '20200201', 'Q 본문', ministry='국토교통부'),
                            '1002': M1, '1003': M2},
                           rule('RN', '9001', '새 지침', '20261202', '20261218', 'N 본문', ministry='법무부')),
}


@pytest.mark.parametrize('case', sorted(SPREAD))
def test_admrules_directory_member_with_a_suffix_path_elsewhere(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    sources, new = SPREAD[case]
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail('9001', new)
    before = set(git(repo, '-c', 'core.quotepath=false', 'log', '--format=', '--name-only', 'refs/heads/main').splitlines())
    entry = compare(root, repo, cache, 'admrules', 'suffix_elsewhere_' + case)
    assert entry['incremental'] == 'accepted'
    after = set(git(repo, '-c', 'core.quotepath=false', 'log', '--format=', '--name-only', 'refs/heads/main').splitlines())
    # No subset path leaks: the history only adds the paths of the new rule.
    assert {path for path in after - before if '새 지침' not in path and not path.startswith('.legalize/')} == set()


# Round-9 counterexample (admrules): a refetch of the archived undated serial 2001 shadows the
# retired copy. The compiler then lists the retired copy after the other undated copy 3001, so the
# full build writes the preservation commits in another order and changes their SHAs. Every
# undated identity is a subset member, so the subset shows the new order and the update refuses
# before publication, also when 3001 is in another directory. The controls keep the order: the
# other undated copy 1500 comes first in both builds, or the new rule shadows nothing.
OTHER_UNDATED = {
    'two_undated_copies': ('3001', '행정안전부'),
    'two_undated_copies_other_ministry': ('3001', '교육부'),
    'control_order_kept_by_shadow': ('1500', '행정안전부'),
    'control_new_serial': ('3001', '행정안전부'),
    'control_one_undated_copy': (None, None),
}


@pytest.mark.parametrize('case', sorted(OTHER_UNDATED))
def test_admrules_refetch_that_reorders_undated_copies(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    sources = {'1001': rule('RA', '1001', '기준 지침', '20200101', '20200201', '기준'),
               'retired/2001': rule('RB', '2001', '미정 지침', '00000000', '99991231', '미정')}
    serial, ministry = OTHER_UNDATED[case]
    if serial:
        sources[serial] = rule('RC', serial, '다른 미정 지침', '00000000', '99991231', '다른 본문', ministry=ministry)
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    state = git(repo, 'rev-parse', 'refs/legalize/enforcement-state').strip()
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    new = '9001' if case == 'control_new_serial' else '2001'
    admrule_cache.put_detail(new, rule('RD', new, '새 지침', '20260101', '20260201', '새 본문', ministry='법무부'))
    entry = compare(root, repo, cache, 'admrules', 'undated_order_' + case)
    assert entry['full_exit'] == 0
    if case.startswith('two_undated_copies'):
        assert entry['incremental'] == 'refused' and entry['message'] == 'A new source changes the order of undated copies'
        assert entry['repository_unchanged'] and entry['policy_refusal']
        assert git(repo, 'rev-parse', 'refs/legalize/enforcement-state').strip() == state
    else:
        assert entry['incremental'] == 'accepted' and entry['same_history']


# Round-9 counterexample (laws): the revision 201 has an empty law ID, so its identity is its MST
# '201'. The revision 401 has the explicit law ID '201' in another directory. The identity '201'
# then spans 공통법 and 별개법, and shares the path of C. A new revision of C must rebuild that closure
# and compare the whole directories of all core members, or the update refuses an input that the
# full build accepts.
def test_laws_empty_law_id_shares_an_identity_with_an_explicit_law_id(root):
    def entry(identity, name, serial, day):
        date = f'202101{day:02d}'
        return law(identity, name, serial, date, date, serial)

    sources = {'101': entry('A', '공통법', '101', 1), '201': entry('', '공통법', '201', 3),
               '301': entry('C', '공통법', '301', 2), '401': entry('201', '별개법', '401', 4)}
    repo, manifest, cache = baseline(root, 'laws', sources)
    update(options(root, 'laws', repo, cache, manifest))
    assert path_holders(repo, 'kr/공통법/법률(법률).md') == {'C', '201'}
    write(cache / 'detail/302.xml', entry('C', '공통법', '302', 5))
    assert compare(root, repo, cache, 'laws', 'empty_law_id_identity')['incremental'] == 'accepted'


# Round-9 verifier probes (admrules). claim_spread: the new rule RN takes the plain path of RJ,
# which also has a revision in another ministry. The full build moves the RJ path, so the update
# refuses with a policy message; RJ is rebuilt and thus a core member, so its other directory is
# whole and the defensive refusal stays unreachable. stale_member: RK is a member from an earlier
# round only, and its revision 3010 after the start date has a subset path that differs from the
# baseline. That path must not reach the published history.
VERIFIER9 = {
    'claim_spread': (
        {'2001': rule('RJ', '2001', '공통 지침', '20200101', '20200201', 'J 본문1', ministry='법무부'),
         '2002': rule('RJ', '2002', '공통 지침', '20210101', '20210201', 'J 본문2', ministry='국토교통부')},
        ('2000', rule('RN', '2000', '공통 지침', '20261202', '20261218', 'N 본문', ministry='국토교통부'))),
    'stale_member': (
        {'1000': rule('RA', '1000', '환경 지침', '20190101', '20190201', 'A 본문', ministry='환경부'),
         '3001': rule('RJ', '3001', '공통 지침', '20200101', '20200201', 'J 본문1', ministry='국토교통부'),
         '3005': rule('RJ', '3005', '법무 지침', '20210101', '20210201', 'J 본문2', ministry='법무부'),
         '3006': rule('RK', '3006', '기타 지침', '20210301', '20210401', 'K 본문1', ministry='법무부'),
         '3009': rule('RL', '3009', '교육 지침', '20200501', '20200601', 'L 본문', ministry='교육부'),
         '3010': rule('RK', '3010', '교육 지침', '20261201', '20261225', 'K 본문2', ministry='교육부')},
        ('3100', rule('RN', '3100', '공통 지침', '20261202', '20261218', 'N 본문', ministry='국토교통부'))),
}


@pytest.mark.parametrize('case', sorted(VERIFIER9))
def test_admrules_claim_moves_and_stale_members(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    sources, (serial, raw) = VERIFIER9[case]
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail(serial, raw)
    log = ('-c', 'core.quotepath=false', 'log', '--format=', '--name-only', 'refs/heads/main')
    before = set(git(repo, *log).splitlines())
    entry = compare(root, repo, cache, 'admrules', 'verifier9_' + case)
    if case == 'claim_spread':
        assert entry['incremental'] == 'refused' and entry['policy_refusal']
        assert entry['message'] == 'A new source changes the existing revision 2002 of RJ'
    else:
        assert entry['incremental'] == 'accepted'
        added = {path for path in set(git(repo, *log).splitlines()) - before if path and not path.startswith('.legalize/')}
        assert added and all('공통 지침_제3100호' in path for path in added)


# Round-10 counterexamples (admrules). A normal refetch of the same bytes after an archive gives
# one undated revision RB two source copies, 2001.xml and retired/2001.xml. The compiler writes a
# preservation commit for each copy (the second one is empty), but the date index points the body
# to the first commit only. A later dated refetch of 3001 moves the shadowed retired/3001.xml
# after the empty commit, so the full build changes the existing commit SHAs. The update refuses
# every input with such a revision (policy: single source copies only), also when the full build
# keeps the history (new_serial).
REPEATED = rule('RB', '2001', '미정 지침', '00000000', '99991231', '미정')
PAIR = {'1001': rule('RA', '1001', '기준 지침', '20200101', '20200201', '기준'), '2001': REPEATED,
        'retired/2001': REPEATED,
        'retired/3001': rule('RC', '3001', '다른 미정 지침', '00000000', '99991231', '다른 본문', ministry='교육부')}
PAIR_CASES = {
    'same_identity_refetch': ('3001', rule('RC', '3001', '다른 미정 지침', '20260101', '20260201', '새 본문', ministry='교육부')),
    'other_identity_refetch': ('3001', rule('RD', '3001', '새 지침', '20260101', '20260201', '새 본문', ministry='법무부')),
    'new_serial': ('9001', rule('RC', '9001', '다른 미정 지침', '20260101', '20260201', '새 본문', ministry='교육부')),
}


@pytest.mark.parametrize('case', sorted(PAIR_CASES))
def test_admrules_undated_revision_with_two_copies_is_refused(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    repo, manifest, cache = baseline(root, 'admrules', PAIR)
    update(options(root, 'admrules', repo, cache, manifest))
    state = git(repo, 'rev-parse', 'refs/legalize/enforcement-state').strip()
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    serial, raw = PAIR_CASES[case]
    admrule_cache.put_detail(serial, raw)
    entry = compare(root, repo, cache, 'admrules', 'undated_pair_' + case)
    assert entry['full_exit'] == 0
    assert entry['incremental'] == 'refused' and entry['message'] == SINGLE_COPY_POLICY
    assert entry['repository_unchanged']
    assert git(repo, 'rev-parse', 'refs/legalize/enforcement-state').strip() == state
    # The preservation sequence alone also tells the refetch cases apart: the full build moves the
    # empty commit, and only then changes the existing commit SHAs.
    sequences = []
    for target_dir in (repo, root / 'full.git'):
        target = enforcement_update.Git(target_dir)
        head = git(target_dir, 'rev-parse', 'refs/heads/main').strip()
        sequences.append(enforcement_update._preservation(target, enforcement_update.read_index(target, head, 'admrules'), head))
    moved = case != 'new_serial'
    assert (sequences[0] != sequences[1]) == moved == existing_commits_changed(repo, root / 'full.git')


def test_preservation_sequence_keeps_empty_commits(root):
    """The preservation sequence lists every copy commit, empty ones included, without the whole history."""
    repo, manifest, cache = baseline(root, 'admrules', PAIR)
    target = enforcement_update.Git(repo)
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    index = enforcement_update.read_index(target, head, 'admrules')
    sequence = enforcement_update._preservation(target, index, head)
    assert len(sequence) == 3 and () in sequence and all(len(changes) <= 1 for changes in sequence)
    assert enforcement_update._preservation(target, index, head) == sequence


# Round-11 counterexample (admrules): RA has two dated revisions, retired/2001.xml and 3001.xml. A
# refetch of serial 2001 with another identity shadows the retired copy, and the compiler lists it
# after 3001.xml. The revisions array of RA changes from [2001, 3001] to [3001, 2001], so the
# date-index file of RA and the existing commit SHAs change from 2021-02-01. A new serial keeps it.
ORDER_SOURCES = {'retired/2001': rule('RA', '2001', '기존 지침', '20200101', '20200201', '원본1'),
                 '3001': rule('RA', '3001', '기존 지침', '20210101', '20210201', '원본2'),
                 '1001': rule('RU', '1001', '미정 지침', '00000000', '99991231', '미정')}


@pytest.mark.parametrize('serial', ['2001', '9001'])
def test_admrules_refetch_that_reorders_the_revisions_of_an_identity(root, monkeypatch, serial):
    from admrules import cache as admrule_cache
    repo, manifest, cache = baseline(root, 'admrules', ORDER_SOURCES)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail(serial, rule('RB', serial, '새 지침', '20260101', '20260201', '신규', ministry='법무부'))
    entry = compare(root, repo, cache, 'admrules', 'revision_array_order_' + serial)
    if serial == '2001':
        assert entry['incremental'] == 'refused' and entry['policy_refusal']
        assert entry['message'] == 'A new source changes the existing date-index record of RA'
    else:
        assert entry['incremental'] == 'accepted' and entry['same_history']


# Round-11 verifier probe: RB has two undated copies with other bytes (two revision copies with one
# source each). The single-copy refusal does not apply: a new serial is accepted, and a refetch
# that moves a preservation commit is refused by the invariant.
TWO_COPIES = {'1001': rule('RA', '1001', '기준 지침', '20200101', '20200201', '기준'),
              '2001': rule('RB', '2001', '미정 비', '00000000', '99991231', '미정 본문'),
              'retired/2001': rule('RB', '2001', '미정 비', '00000000', '99991231', '보관 본문'),
              'retired/3001': rule('RC', '3001', '미정 씨', '00000000', '99991231', '씨 본문', ministry='교육부')}


@pytest.mark.parametrize('case', ['new_serial', 'refetch_3001'])
def test_admrules_undated_revision_with_two_copies_of_other_bytes(root, monkeypatch, case):
    from admrules import cache as admrule_cache
    repo, manifest, cache = baseline(root, 'admrules', TWO_COPIES)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    serial = '9001' if case == 'new_serial' else '3001'
    admrule_cache.put_detail(serial, rule('RC' if serial == '3001' else 'R9', serial, '미정 씨' if serial == '3001' else '새 지침',
                                          '20260101', '20260201', '새 본문', ministry='교육부' if serial == '3001' else '법무부'))
    entry = compare(root, repo, cache, 'admrules', 'two_other_copies_' + case)
    if case == 'new_serial':
        assert entry['incremental'] == 'accepted' and entry['same_history']
    else:
        assert entry['incremental'] == 'refused' and entry['policy_refusal']
        assert entry['message'] != SINGLE_COPY_POLICY


# Round-12 lead ruling: one invariant (_check_existing) catches the refusal classes of rounds 7 to
# 11. With the single-copy refusal disabled, each reproduction is refused by the invariant before
# publication, and the full build changes existing commit SHAs.
def reproduction(name):
    from admrules import cache as admrule_cache
    if name == 'round9_undated_order':
        return ({'1001': rule('RA', '1001', '기준 지침', '20200101', '20200201', '기준'),
                 'retired/2001': rule('RB', '2001', '미정 지침', '00000000', '99991231', '미정'),
                 '3001': rule('RC', '3001', '다른 미정 지침', '00000000', '99991231', '다른 본문', ministry='교육부')},
                ('2001', rule('RD', '2001', '새 지침', '20260101', '20260201', '새 본문', ministry='법무부')))
    if name.startswith('round10_pair'):
        return PAIR, PAIR_CASES['same_identity_refetch' if name.endswith('same') else 'other_identity_refetch']
    if name == 'round11_revision_order':
        return ORDER_SOURCES, ('2001', rule('RB', '2001', '새 지침', '20260101', '20260201', '신규', ministry='법무부'))
    if name == 'round9_claim_spread':
        sources, new = VERIFIER9['claim_spread']
        return sources, new
    raise KeyError(name)


@pytest.mark.parametrize('name', ['round9_undated_order', 'round9_claim_spread', 'round10_pair_same',
                                  'round10_pair_other', 'round11_revision_order'])
def test_one_invariant_refuses_every_reproduction(root, monkeypatch, name):
    from admrules import cache as admrule_cache
    sources, (serial, raw) = reproduction(name)
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail(serial, raw)
    monkeypatch.setattr(enforcement_update, '_check_single_copy', lambda plan: None)
    called = []
    plan_update = enforcement_update.plan_update
    monkeypatch.setattr(enforcement_update, 'plan_update', lambda *args: called.append(1) or plan_update(*args))
    entry = compare(root, repo, cache, 'admrules', 'invariant_' + name)
    assert called and entry['incremental'] == 'refused' and entry['full_exit'] == 0
    assert any(entry['message'].startswith(text) for text in INVARIANT)
    assert entry['repository_unchanged'] and existing_commits_changed(repo, root / 'full.git')


# Round-12 verifier counterexample. RX has two existing revisions in the date group 2021-01-01.
# The non-member RZ has no promulgation date, so the full build orders the group by serial, while
# a subset without RZ orders it by promulgation date. The subset commits of the rebuilt RX then
# delete other paths. Such a group now joins whole. The controls give RZ a promulgation date.
PARTIAL = {'1001': rule('RX', '1001', '가 규정', '20190101', '20190201', '본문0'),
           '1300': rule('RX', '1300', '나 규정', '20200301', '20210101', '본문1'),
           '1200': rule('RX', '1200', '다 규정', '20200601', '20210101', '본문2')}
PARTIAL_LAWS = {'100': law('LX', '엑스법', '100', '20200601', '20210101', '엑스 본문1'),
                '200': law('LX', '엑스법', '200', '20200301', '20210101', '엑스 폐지', amendment='폐지')}
PARTIAL_CASES = {
    'admrules_insert': ('admrules', {**PARTIAL, '9001': rule('RZ', '9001', '제트 규정', '00000000', '20210101', '제트', ministry='법무부')},
                        {'1400': rule('RX', '1400', '가 규정', '20201101', '20201201', '본문3')}),
    'admrules_insert_control': ('admrules', {**PARTIAL, '9001': rule('RZ', '9001', '제트 규정', '20200101', '20210101', '제트', ministry='법무부')},
                                {'1400': rule('RX', '1400', '가 규정', '20201101', '20201201', '본문3')}),
    'admrules_append': ('admrules', {**PARTIAL, '9001': rule('RZ', '9001', '제트 규정', '00000000', '20210101', '제트', ministry='법무부')},
                        {'1400': rule('RX', '1400', '가 규정', '20210601', '20210701', '본문3')}),
    'admrules_append_control': ('admrules', {**PARTIAL, '9001': rule('RZ', '9001', '제트 규정', '20200101', '20210101', '제트', ministry='법무부')},
                                {'1400': rule('RX', '1400', '가 규정', '20210601', '20210701', '본문3')}),
    'laws_insert': ('laws', {**PARTIAL_LAWS, '300': law('LZ', '제트법', '300', '', '20210101', '제트 본문')},
                    {'400': law('LX', '엑스법', '400', '20190101', '20220101', '엑스 본문3')}),
    'laws_insert_control': ('laws', {**PARTIAL_LAWS, '300': law('LZ', '제트법', '300', '20200101', '20210101', '제트 본문')},
                            {'400': law('LX', '엑스법', '400', '20190101', '20220101', '엑스 본문3')}),
}


@pytest.mark.parametrize('case', sorted(PARTIAL_CASES))
def test_partial_date_group_of_a_rebuilt_identity_joins_whole(root, case):
    corpus, sources, new = PARTIAL_CASES[case]
    repo, manifest, cache = baseline(root, corpus, sources)
    update(options(root, corpus, repo, cache, manifest))
    add(cache, corpus, new)
    entry = compare(root, repo, cache, corpus, 'partial_group_' + case)
    assert entry['incremental'] == 'accepted' and entry['same_history']


# Round-12 codex counterexamples of false refusals: the commit comparison now ignores what path
# claims decide (status, order, deletions) for reused identities.
@pytest.mark.parametrize('copy', ['same', 'xml_only', 'body', 'single'])
def test_admrules_dated_copies_of_one_serial_accept_a_new_serial(root, monkeypatch, copy):
    from admrules import cache as admrule_cache
    raw = rule('RA', '2001', '기존 지침', '20200101', '20200201', '기존')
    inputs = root / 'inputs'
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', inputs)
    admrule_cache.put_detail('2001', raw)
    if copy != 'single':
        assert admrule_cache.prune_details(set()) == ['2001']
        changed = {'same': raw, 'xml_only': raw + b'\n', 'body': raw.replace('기존</조문'.encode(), '다른</조문'.encode())}[copy]
        admrule_cache.put_detail('2001', changed)
    sources = {str(path.relative_to(inputs).with_suffix('')): path.read_bytes() for path in inputs.rglob('*.xml')}
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail('9001', rule('RB', '9001', '새 지침', '20260101', '20260201', '신규'))
    entry = compare(root, repo, cache, 'admrules', 'dated_copies_' + copy)
    assert entry['incremental'] == 'accepted' and entry['same_history']


@pytest.mark.parametrize('variant', ['order_flip', 'collapse', 'control'])
def test_admrules_reused_commit_outside_whole_directories(root, monkeypatch, variant):
    from admrules import cache as admrule_cache
    other = {'order_flip': '공통0', 'collapse': '공통_제2001호', 'control': '별개'}[variant]
    sources = {}
    for identity, serial, name, year, ministry in [('RA', '1001', '공통', 2018, '법무부'), ('RB', '2001', '공통', 2019, '법무부'),
                                                   ('RB', '2002', other, 2020, '법무부'), ('RB', '2003', '외부', 2021, '교육부')]:
        sources[serial] = rule(identity, serial, name, f'{year}0101', f'{year}0201', serial, ministry=ministry)
    repo, manifest, cache = baseline(root, 'admrules', sources)
    update(options(root, 'admrules', repo, cache, manifest))
    monkeypatch.setattr(admrule_cache, 'CACHE_DIR', cache)
    admrule_cache.put_detail('9001', rule('RC', '9001', '새 지침', '20260101', '20260201', '신규', ministry='교육부'))
    entry = compare(root, repo, cache, 'admrules', 'reused_outside_whole_' + variant)
    assert entry['incremental'] == 'accepted' and entry['same_history']


# The m86 counterexample: two law identities share a qualified path and are repealed in turn. The
# later inline repeal commit deletes the file in the subset, but the baseline has no file left to
# delete. The full build keeps the history, so the update must accept. The repeal 302 has the explicit
# law ID '301', so it belongs to the identity of the revision 301, which has no law ID.
def test_laws_inline_repeal_of_a_shared_qualified_path(root):
    def entry(identity, serial, name, day, repeal=False):
        date = f'202101{day:02d}'
        return law(identity, name, serial, date, date, serial, amendment='폐지' if repeal else '일부개정')

    sources = {'801': entry('', '801', '이웃법', 1), '101': entry('PA', '101', '공통법', 2),
               '201': entry('801', '201', '공통법', 3), '301': entry('', '301', '공통법', 4),
               '302': entry('301', '302', '공통법', 5, True), '202': entry('801', '202', '공통법', 7, True)}
    repo, manifest, cache = baseline(root, 'laws', sources)
    update(options(root, 'laws', repo, cache, manifest))
    assert path_holders(repo, 'kr/공통법/법률(법률).md') == {'801', '301'}
    write(cache / 'detail/901.xml', law('Y', '이웃법 시행령', '901', '20210106', '20210106', '신규', kind='대통령령'))
    entry_ = compare(root, repo, cache, 'laws', 'inline_repeal_shared_path')
    assert entry_['incremental'] == 'accepted' and entry_['same_history']


# Two rebuilt identities on one qualified path have one key each in the date group 2021-01-10. The
# non-member Z has no promulgation date, so the full build orders the group by serial (B, C), and a
# subset without Z orders it by promulgation date (C, B). The group joins whole because it holds
# two keys of rebuilt identities, not only two keys of one identity.
def test_laws_partial_group_of_two_rebuilt_identities_joins_whole(root):
    sources = {'101': law('000001', '공통법', '101', '20210101', '20210101', '101'),
               '201': law('', '공통법', '201', '20210105', '20210110', '201'),
               '301': law('000003', '공통법', '301', '20210102', '20210110', '301'),
               '501': law('000009', '다른법', '501', '', '20210110', '501')}
    repo, manifest, cache = baseline(root, 'laws', sources)
    update(options(root, 'laws', repo, cache, manifest))
    assert path_holders(repo, 'kr/공통법/법률(법률).md') == {'201', '000003'}
    write(cache / 'detail/401.xml', law('', '공통법', '401', '20210120', '20210120', '401'))
    entry = compare(root, repo, cache, 'laws', 'partial_group_two_rebuilt_identities')
    assert entry['incremental'] == 'accepted' and entry['same_history']
