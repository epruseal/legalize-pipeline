"""#168: a command of the laws or the precedents does not commit to a parent repository."""

import sys

import pytest

import laws.config
from laws import import_laws, migrate_ministry_paths, rebuild, update as law_update
from precedents import import_precedents, update as precedent_update
from tests.git_fault import git, new_repo
from tests.test_core.test_import_targets import folder, unchanged

__all__ = ["folder"]


def _main(module, *options):
    """Run the command line of a module of the laws."""
    def run(repo, monkeypatch, dry_run):
        monkeypatch.setattr(sys, "argv", [module.__name__, *options, *["--dry-run"] * dry_run])
        module.main()
    return run


COMMANDS = {
    "laws.update": _main(law_update),
    "laws.update --prepare-attachments": _main(law_update, "--prepare-attachments"),
    "laws.import_laws": _main(import_laws),
    "laws.import_laws --law-name": _main(import_laws, "--law-name", "법"),
    "laws.import_laws --from-cache": _main(import_laws, "--from-cache"),
    "laws.import_laws --search-api": _main(import_laws, "--from-cache", "--search-api", "--missing-laws-list", "names.txt"),
    "laws.import_laws --csv": _main(import_laws, "--csv", "laws.csv"),
    "laws.rebuild": _main(rebuild),
    "precedents.update": lambda repo, monkeypatch, dry_run: precedent_update.run(dry_run=dry_run, output_dir=repo),
    "precedents.import_precedents --git": lambda repo, monkeypatch, dry_run: import_precedents.run(git=True, dry_run=dry_run, output_dir=repo),
}


class Started(Exception):
    """The command passed the check and started to read its source."""


@pytest.fixture
def commands(monkeypatch):
    """Send each command to a folder, and stop it at the first read of its source."""
    def start(*args, **kwargs):
        raise Started

    for module, name in ((law_update, "get_last_update"), (law_update, "apply_preparation_arguments"), (import_laws, "_run_search_api_recovery"), (import_laws, "fetch_all_laws"), (import_laws, "get_law_history"),
                         (import_laws.cache, "list_cached_msts"), (import_laws, "parse_csv"), (rebuild, "load_and_sort_entries"),
                         (precedent_update, "_collect_recent_ids")):
        monkeypatch.setattr(module, name, start)
    monkeypatch.setattr(import_precedents, "PREC_CACHE_DIR", type("Cache", (), {"glob": start})())
    for module in (law_update, import_laws):
        monkeypatch.setattr(module, "LAW_API_KEY", "key")

    def run(command, repo, *, dry_run=False):
        for module in (laws.config, import_laws, law_update, rebuild, migrate_ministry_paths):
            monkeypatch.setattr(module, "KR_DIR", repo / "kr", raising=False)
            monkeypatch.setattr(module, "LAW_REPO", repo, raising=False)
        return COMMANDS[command](repo, monkeypatch, dry_run)
    return run


@pytest.mark.parametrize("command", COMMANDS)
def test_command_does_not_start_in_a_parent_repository(commands, folder, command):
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        commands(command, folder)
    assert unchanged(folder)


@pytest.mark.parametrize("command", COMMANDS)
def test_preview_accepts_a_folder_of_a_parent_repository(commands, folder, command):
    with pytest.raises(Started):
        commands(command, folder, dry_run=True)


@pytest.mark.parametrize("command", COMMANDS)
def test_command_starts_in_a_linked_worktree(commands, tmp_path, command):
    parent = new_repo(tmp_path / "parent", commit="parent")
    git(parent, "worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    with pytest.raises(Started):
        commands(command, tmp_path / "linked")


def test_precedent_import_without_git_accepts_a_folder_of_a_parent_repository(commands, folder):
    with pytest.raises(Started):
        import_precedents.run(output_dir=folder)


def test_migration_does_not_commit_to_a_parent_repository(monkeypatch, folder):
    monkeypatch.setattr(migrate_ministry_paths, "LAW_REPO", folder)
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        migrate_ministry_paths.apply_ops(migrate_ministry_paths.MigrationReport())
    assert unchanged(folder)
