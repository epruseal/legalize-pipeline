"""Check native Git recovery without a full-tree replay."""

import io
import subprocess

import pytest

from core.history_recovery import RecoveryInputError, rewrite, validate_plan, verify_witnesses


def git(repo, *args, data=None):
    return subprocess.check_output(["git", "-C", str(repo), *args], input=data)


@pytest.mark.parametrize("delete", [False, True])
def test_native_deltas_keep_inserted_body_and_original_variants(tmp_path, delete):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    old_body = "---\n법령ID: 'A'\n법령MST: '1'\n---\nold\n"
    new_body = "---\n법령ID: 'A'\n법령MST: '3'\n---\nnew\n"
    missing_body = "---\n법령ID: 'A'\n법령MST: '2'\n---\nmissing\n"
    (repo / "A").write_text(old_body)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "old")
    parent = git(repo, "rev-parse", "HEAD").strip().decode()
    old_blob = git(repo, "rev-parse", "HEAD:A").strip().decode()
    (repo / "B").write_bytes(b"binary\x00data\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "unrelated")
    before = git(repo, "rev-parse", "HEAD").strip().decode()
    git(repo, "commit", "--allow-empty", "--cleanup=verbatim", "-F", "-", data=b"empty without trailing newline")
    if delete:
        (repo / "A").unlink()
    else:
        (repo / "A").write_text(new_body)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "new")
    restore = git(repo, "rev-parse", "HEAD").strip().decode()
    new_blob = None if delete else git(repo, "rev-parse", "HEAD:A").strip().decode()
    missing = git(repo, "hash-object", "-w", "--stdin", data=missing_body.encode()).strip().decode()
    plan = [{"before": before, "parent": parent, "restore": restore, "blob": missing,
             "restore_blob": new_blob, "parent_tree": git(repo, "rev-parse", parent + "^{tree}").strip().decode(),
             "parent_identity_paths": ["A"], "restore_identity_paths": [] if delete else ["A"], "path": "A", "corpus": "laws", "identity": "A", "revision": "2", "message": "missing revision\n",
             "author": "Author <author@example.invalid> 1700000000 +0900",
             "committer": "Committer <committer@example.invalid> 1700000001 -0500"}]
    validate_plan(repo, plan)
    wrong = [dict(plan[0], identity="other")]
    with pytest.raises(RecoveryInputError):
        validate_plan(repo, wrong)
    exported = git(repo, "fast-export", "--show-original-ids", "--no-data",
                   "--refspec=refs/heads/main:refs/heads/recovered", "main")
    result = io.BytesIO()
    marks = rewrite(io.BytesIO(exported), result, plan, "refs/heads/recovered")
    git(repo, "fast-import", "--export-marks=" + str(tmp_path / "marks"), data=result.getvalue())
    mapping = dict(line.split() for line in (tmp_path / "marks").read_text().splitlines())
    commits = git(repo, "rev-list", "--reverse", "recovered").decode().splitlines()
    assert len(commits) == 5
    assert git(repo, "show", commits[1] + ":A") == missing_body.encode()
    assert git(repo, "show", commits[2] + ":A") == missing_body.encode()
    assert git(repo, "show", commits[3] + ":A") == missing_body.encode()
    assert git(repo, "show", commits[2] + ":B") == b"binary\x00data\n"
    assert git(repo, "rev-parse", "main").strip().decode() == restore
    assert git(repo, "rev-parse", "recovered^{tree}") == git(repo, "rev-parse", "main^{tree}")
    assert git(repo, "rev-parse", mapping[':' + str(marks[parent])] + ":A").strip().decode() == old_blob
    if not delete:
        assert git(repo, "rev-parse", mapping[':' + str(marks[restore])] + ":A").strip().decode() == new_blob
    import json
    witnesses = [{"witness": parent, "path": "A", "blob_oid": old_blob, "corpus": "laws", "identity": "A", "revision": "1"}]
    if not delete:
        witnesses.append({"witness": "HEAD", "path": "A", "blob_oid": new_blob, "corpus": "laws", "identity": "A", "revision": "3"})
    assert verify_witnesses(repo, io.BytesIO(('\n'.join(json.dumps(row) for row in witnesses)).encode()), marks, mapping, restore) == len(witnesses)
    witnesses[0]["path"] = "B"
    with pytest.raises(RecoveryInputError):
        verify_witnesses(repo, io.BytesIO(json.dumps(witnesses[0]).encode()), marks, mapping, restore)
    for old, mark in marks.items():
        new = mapping[':' + str(mark)]
        assert git(repo, "show", "-s", "--format=%an%n%ae%n%aI%n%cn%n%ce%n%cI%n%B", old) == git(repo, "show", "-s", "--format=%an%n%ae%n%aI%n%cn%n%ce%n%cI%n%B", new)


def test_same_day_mst_uses_integer_order():
    from admrules.import_admrules import _sort_key

    rows = [{"metadata": {"발령일자": "20261130", "행정규칙일련번호": serial}, "rel_path": "same"}
            for serial in ["10", "2", "2100000288946", "2100000288938"]]
    assert [row["metadata"]["행정규칙일련번호"] for row in sorted(rows, key=_sort_key)] == ["2", "10", "2100000288938", "2100000288946"]


@pytest.mark.parametrize("command", [b"merge :2\n", b"deleteall\n", b"R A B\n"])
def test_unsupported_commands_fail(command):
    record = (b"commit refs/heads/recovered\nmark :1\noriginal-oid " + b"1" * 40 +
              b"\ncommitter A <a@example.invalid> 1700000000 +0000\ndata 2\nx\n" + command + b"\n")
    with pytest.raises(RecoveryInputError):
        rewrite(io.BytesIO(record), io.BytesIO(), [], "refs/heads/recovered")


def test_expected_ancestry_rejects_missing_empty_commit():
    root = b"1" * 40
    tip = b"3" * 40
    def record(oid, mark, parent=b""):
        return (b"commit refs/heads/recovered\nmark :" + str(mark).encode() +
                b"\noriginal-oid " + oid + b"\ncommitter A <a@example.invalid> 1700000000 +0000\ndata 2\nx\n" + parent + b"\n")
    stream = record(root, 1) + record(tip, 2, b"from :1\n")
    expected = [(root.decode(), []), ("2" * 40, [root.decode()]), (tip.decode(), ["2" * 40])]
    with pytest.raises(RecoveryInputError, match="complete fixed ancestry"):
        rewrite(io.BytesIO(stream), io.BytesIO(), [], "refs/heads/recovered", expected)
