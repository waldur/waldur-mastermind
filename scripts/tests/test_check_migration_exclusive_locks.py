"""The exclusive-lock check, against the migrations that deadlocked and small fixtures."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_migration_exclusive_locks as checker  # noqa: E402

EXPAND = ROOT / "src/waldur_mastermind/proposal/migrations/0093_call_workflow_expand.py"
CONTRACT = (
    ROOT / "src/waldur_mastermind/proposal/migrations/0095_call_workflow_contract.py"
)


def _migration(app: str, name: str, body: str):
    path = Path(f"src/waldur_mastermind/{app}/migrations/{name}.py")
    return checker.parse_source(path, body)


def _tables(*infos):
    return checker.existing_tables(list(infos))


def _violations(*infos):
    return checker.collect_violations(list(infos))


def test_expand_and_contract_lock_more_than_one_existing_table():
    expand = checker.parse_migration(EXPAND)
    contract = checker.parse_migration(CONTRACT)

    assert expand.errors == []
    assert contract.errors == []
    assert not expand.squash
    assert not contract.squash

    expand_tables = _tables(expand)[expand.path]
    contract_tables = _tables(contract)[contract.path]

    assert "proposal.call" in expand_tables
    assert "proposal.requestedoffering" in expand_tables
    assert "proposal.callnotificationoverride" not in expand_tables
    assert len(expand_tables) > 1

    assert "proposal.proposal" in contract_tables
    assert "proposal.callworkflowstep" in contract_tables
    assert "proposal.reviewerstats" in contract_tables
    assert len(contract_tables) > 1

    assert _violations(expand)
    assert _violations(contract)


def test_one_existing_table_passes():
    info = _migration(
        "proposal",
        "0100_call_only",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
        migrations.AlterField(model_name="call", name="a", field=models.BooleanField()),
        migrations.AddField(
            model_name="call",
            name="owner",
            field=models.ForeignKey(to="marketplace.offering"),
        ),
    ]
""",
    )

    assert _tables(info)[info.path] == {"proposal.call"}
    assert _violations(info) == []


def test_creating_tables_passes():
    info = _migration(
        "proposal",
        "0101_new_tables",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="CallPanel", fields=[]),
        migrations.CreateModel(
            name="CallTemplate",
            fields=[("call", models.ForeignKey(to="proposal.call"))],
        ),
        migrations.AddField(model_name="callpanel", name="name", field=models.TextField()),
    ]
""",
    )

    assert _tables(info)[info.path] == set()
    assert _violations(info) == []


def test_a_model_created_anywhere_in_the_diff_is_not_existing():
    created = _migration(
        "proposal",
        "0102_create_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="CallPanel", fields=[]),
    ]
""",
    )
    altered = _migration(
        "proposal",
        "0103_fill_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="callpanel", name="name", field=models.TextField()),
        migrations.AddField(model_name="call", name="panel", field=models.ForeignKey(to="proposal.callpanel")),
    ]
""",
    )

    assert _tables(created, altered)[altered.path] == {"proposal.call"}
    assert _violations(created, altered) == []


def test_ignored_operations_do_not_count():
    info = _migration(
        "proposal",
        "0104_ignored",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddIndex(model_name="call", index=models.Index(fields=["name"])),
        migrations.AddIndex(model_name="proposal", index=models.Index(fields=["name"])),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AlterModelOptions(name="round", options={"ordering": ["start"]}),
    ]
""",
    )

    assert _tables(info)[info.path] == set()
    assert _violations(info) == []


def test_database_side_of_separate_database_and_state_counts():
    state_only = _migration(
        "proposal",
        "0105_state",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AddField(model_name="call", name="slug", field=models.SlugField()),
                migrations.AddField(model_name="proposal", name="slug", field=models.SlugField()),
            ],
        ),
    ]
""",
    )
    database = _migration(
        "proposal",
        "0106_database",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[],
            database_operations=[
                migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
                migrations.RemoveField(model_name="proposal", name="old"),
            ],
        ),
    ]
""",
    )

    assert _tables(state_only)[state_only.path] == set()
    assert _violations(state_only) == []
    assert _tables(database)[database.path] == {"proposal.call", "proposal.proposal"}
    assert _violations(database)


def test_two_renames_are_two_existing_tables():
    info = _migration(
        "proposal",
        "0107_two_renames",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.RenameModel(old_name="Call", new_name="ProposalCall"),
        migrations.RenameModel(old_name="Round", new_name="ProposalRound"),
    ]
""",
    )

    assert _tables(info)[info.path] == {"proposal.call", "proposal.round"}
    assert _violations(info)


def test_renaming_a_model_created_in_the_diff_does_not_make_it_existing():
    created = _migration(
        "proposal",
        "0107_create_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="CallPanel", fields=[]),
    ]
""",
    )
    renamed = _migration(
        "proposal",
        "0108_rename_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.RenameModel(old_name="CallPanel", new_name="Panel"),
        migrations.AddField(model_name="panel", name="title", field=models.TextField()),
        migrations.AddField(model_name="call", name="panel", field=models.ForeignKey(to="proposal.panel")),
    ]
""",
    )

    assert _tables(created, renamed)[renamed.path] == {"proposal.call"}
    assert _violations(created, renamed) == []


def test_create_then_rename_in_the_same_file_is_not_existing():
    info = _migration(
        "proposal",
        "0107_create_and_rename",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="CallPanel", fields=[]),
        migrations.RenameModel(old_name="CallPanel", new_name="Panel"),
        migrations.AddField(model_name="panel", name="title", field=models.TextField()),
        migrations.AddField(model_name="call", name="panel", field=models.ForeignKey(to="proposal.panel")),
    ]
""",
    )

    assert _tables(info)[info.path] == {"proposal.call"}
    assert _violations(info) == []


def test_a_later_file_follows_the_rename_of_a_new_model():
    renamed = _migration(
        "proposal",
        "0107_rename_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel(name="CallPanel", fields=[]),
        migrations.RenameModel(old_name="CallPanel", new_name="Panel"),
    ]
""",
    )
    used = _migration(
        "proposal",
        "0108_use_panel",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="panel", name="title", field=models.TextField()),
        migrations.AddField(model_name="call", name="owner", field=models.ForeignKey(to="proposal.panel")),
    ]
""",
    )

    assert _tables(renamed, used)[used.path] == {"proposal.call"}
    assert _violations(renamed, used) == []


def test_rename_of_one_table_stays_one_table():
    info = _migration(
        "proposal",
        "0107_rename",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.RenameModel(old_name="CallManager", new_name="CallManagingOrganisation"),
        migrations.AddField(
            model_name="callmanagingorganisation",
            name="label",
            field=models.TextField(),
        ),
    ]
""",
    )

    assert _tables(info)[info.path] == {"proposal.callmanager"}
    assert _violations(info) == []


def test_squash_is_skipped():
    info = _migration(
        "proposal",
        "0001_squashed",
        """
class Migration(migrations.Migration):
    replaces = [("proposal", "0001_initial"), ("proposal", "0002_more")]

    operations = [
        migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
        migrations.AddField(model_name="proposal", name="b", field=models.BooleanField()),
    ]
""",
    )

    assert info.squash
    assert _violations(info) == []


def test_allow_comment_needs_a_justification():
    body = """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
        migrations.DeleteModel(name="Round"),
    ]
"""
    bare = _migration(
        "proposal",
        "0108_bare",
        "# migration-lock-allow:\n" + body,
    )
    explained = _migration(
        "proposal",
        "0109_explained",
        "# migration-lock-allow: the unique key spans both tables and cannot be split\n"
        + body,
    )
    mentioned_in_a_string = _migration(
        "proposal",
        "0110_string",
        '"""\n# migration-lock-allow: this is documentation, not a comment\n"""\n'
        + body,
    )

    bare_violations = _violations(bare)
    assert bare_violations
    assert "justification" in bare_violations[0].message
    assert _violations(explained) == []
    assert _violations(mentioned_in_a_string)


def test_each_exclusive_operation_on_two_tables_fails():
    operations = [
        'migrations.AddField(model_name="call", name="a", field=1)',
        'migrations.AlterField(model_name="call", name="a", field=1)',
        'migrations.RemoveField(model_name="call", name="a")',
        'migrations.RenameField(model_name="call", old_name="a", new_name="b")',
        'migrations.AddConstraint(model_name="call", constraint=1)',
        'migrations.RemoveConstraint(model_name="call", name="c")',
        'migrations.RemoveIndex(model_name="call", name="i")',
        'migrations.AlterUniqueTogether(name="call", unique_together=set())',
        'migrations.AlterModelTable(name="call", table="proposal_call")',
        'migrations.DeleteModel(name="call")',
        'migrations.AlterOrderWithRespectTo(name="call", order_with_respect_to="round")',
    ]
    for operation in operations:
        other = operation.replace('"call"', '"round"', 1)
        info = _migration(
            "proposal",
            "0112_ops",
            f"""
class Migration(migrations.Migration):
    operations = [
        {operation},
        {other},
    ]
""",
        )
        assert info.errors == [], operation
        assert _tables(info)[info.path] == {"proposal.call", "proposal.round"}, (
            operation
        )
        assert _violations(info), operation


def test_same_model_in_another_app_is_a_different_table():
    proposal = _migration(
        "proposal",
        "0111_call",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
    ]
""",
    )
    marketplace = _migration(
        "marketplace",
        "0400_call",
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=models.BooleanField()),
    ]
""",
    )

    assert _violations(proposal, marketplace) == []


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "checker@example.com")
    _git(path, "config", "user.name", "checker")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _quiet_env(monkeypatch):
    monkeypatch.delenv("GITLAB_CI", raising=False)
    monkeypatch.delenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", raising=False)


def test_only_migrations_added_since_the_base_are_checked(tmp_path, monkeypatch):
    _quiet_env(monkeypatch)
    repo = _repo(tmp_path / "repo")
    migrations = repo / "src" / "proposal" / "migrations"
    migrations.mkdir(parents=True)
    old = migrations / "0001_old.py"
    old.write_text(
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=1),
        migrations.AddField(model_name="round", name="b", field=1),
    ]
"""
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    old.write_text(old.read_text() + "# touched\n")
    (migrations / "0002_new.py").write_text(
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="c", field=1),
    ]
"""
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "one table")
    assert checker.main(["--base", base, "--root", str(repo)]) == 0

    (migrations / "0003_both.py").write_text(
        """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="d", field=1),
        migrations.AddField(model_name="round", name="e", field=1),
    ]
"""
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "two tables")
    assert checker.main(["--base", base, "--root", str(repo)]) == 2


def test_a_new_migration_git_pairs_with_a_deleted_one_is_checked(tmp_path, monkeypatch):
    _quiet_env(monkeypatch)
    repo = _repo(tmp_path / "repo")
    migrations = repo / "src" / "proposal" / "migrations"
    migrations.mkdir(parents=True)
    source = """
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(model_name="call", name="a", field=1),
        migrations.AddField(model_name="round", name="b", field=1),
    ]
"""
    (migrations / "0001_old.py").write_text(source)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    # Same content under a new name: git reports it as a rename, not an add.
    _git(
        repo,
        "mv",
        "src/proposal/migrations/0001_old.py",
        "src/proposal/migrations/0002_new.py",
    )
    _git(repo, "commit", "-m", "replace")
    assert "R" in _git(repo, "diff", "--name-status", base, "HEAD")

    assert checker.main(["--base", base, "--root", str(repo)]) == 2


def test_a_broken_repository_exits_1(tmp_path, monkeypatch):
    _quiet_env(monkeypatch)
    assert checker.main(["--base", "not-a-commit", "--root", str(tmp_path)]) == 1


def test_bad_arguments_exit_1():
    assert checker.main(["--nope"]) == 1


def test_a_flag_without_its_value_exits_1():
    assert checker.main(["--base"]) == 1


def test_ci_without_a_merge_request_base_exits_1(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_CI", "true")
    monkeypatch.delenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", raising=False)
    repo = _repo(tmp_path / "repo")
    assert checker.main(["--root", str(repo)]) == 1
