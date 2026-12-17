from pathlib import Path

from typer.testing import CliRunner

from finance_worker.cli import app


def test_offline_commands_and_migration(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/finance.db")
    cli = CliRunner()
    before = cli.invoke(app, ["status"])
    assert before.exit_code == 1
    assert "migrate" in before.output
    assert cli.invoke(app, ["migrate"]).exit_code == 0
    assert cli.invoke(app, ["status"]).exit_code == 0
    for group, command in (
        ("transactions", "failed"),
        ("accounts", "mappings"),
        ("transactions", "pending-review"),
    ):
        assert cli.invoke(app, [group, command]).exit_code == 0
    usage = cli.invoke(app, ["--help"]).output
    assert all(name in usage for name in ("run", "sync", "bootstrap", "reconcile"))
    assert all(name not in usage for name in ("serve", "events"))


def test_saved_alias_commands(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/finance.db")
    cli = CliRunner()
    assert cli.invoke(app, ["migrate"]).exit_code == 0
    assert cli.invoke(app, ["counterparties", "alias", "add", "Shop BR", "Shop"]).exit_code == 0
    assert '"shop br": "Shop"' in cli.invoke(app, ["counterparties", "aliases"]).output
    assert cli.invoke(app, ["counterparties", "alias", "remove", "SHOP BR"]).exit_code == 0
    assert cli.invoke(app, ["counterparties", "aliases"]).output.strip() == "{}"
    assert cli.invoke(app, ["savings", "mappings"]).output.strip() == "[]"
