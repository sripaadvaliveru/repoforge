"""Feature tests: alternative subcommand names (aliases) for click groups.

RepoForge AI sample_task_01. Every test in this file fails on the untouched
repository at the recorded base commit and passes with the reference
implementation applied. Only public Click behaviour is exercised.
"""

import click
from click.testing import CliRunner


def build_cli():
    """A group with two aliased commands and one plain command."""

    @click.group()
    def cli():
        """Sample CLI."""

    @cli.command("revert", aliases=["rb", "undo"])
    def revert():
        """Revert changes."""
        click.echo("reverted")

    @cli.command()
    def status():
        """Show status."""
        click.echo("status ok")

    return cli


def build_nested_cli():
    """A group whose subgroup and subcommand both declare aliases."""

    @click.group()
    def cli():
        """Outer CLI."""

    @cli.group("mod", aliases=["m"])
    def mod():
        """Inner group."""

    @mod.command("run", aliases=["r"])
    def run():
        """Run the module."""
        click.echo("ran")

    return cli


def test_alias_invokes_the_command():
    result = CliRunner().invoke(build_cli(), ["rb"])
    assert result.exit_code == 0
    assert "reverted" in result.output


def test_second_alias_invokes_the_command():
    result = CliRunner().invoke(build_cli(), ["undo"])
    assert result.exit_code == 0
    assert "reverted" in result.output


def test_canonical_name_still_invokes_the_command():
    result = CliRunner().invoke(build_cli(), ["revert"])
    assert result.exit_code == 0
    assert "reverted" in result.output


def test_alias_passes_options_and_arguments_through():
    @click.group()
    def cli():
        """CLI with an option."""

    @cli.command("greet", aliases=["hi"])
    @click.option("--count", type=int, default=1)
    @click.argument("name")
    def greet(count, name):
        click.echo(f"{name}:{count}")

    via_alias = CliRunner().invoke(cli, ["hi", "--count", "3", "bob"])
    assert via_alias.exit_code == 0
    assert "bob:3" in via_alias.output

    via_name = CliRunner().invoke(cli, ["greet", "--count", "2", "ann"])
    assert via_name.exit_code == 0
    assert "ann:2" in via_name.output


def test_aliases_work_at_any_nesting_depth():
    cli = build_nested_cli()
    runner = CliRunner()

    for argv in (["m", "r"], ["m", "run"], ["mod", "r"], ["mod", "run"]):
        result = runner.invoke(cli, argv)
        assert result.exit_code == 0, f"{argv} -> {result.output!r}"
        assert "ran" in result.output


def test_exact_name_wins_over_a_conflicting_alias():
    @click.group()
    def cli():
        """CLI where an alias collides with another command's name."""

    @cli.command("revert")
    def revert():
        click.echo("reverted")

    @cli.command("status", aliases=["revert", "st"])
    def status():
        click.echo("status ok")

    runner = CliRunner()

    exact = runner.invoke(cli, ["revert"])
    assert exact.exit_code == 0
    assert "reverted" in exact.output

    unrelated_alias = runner.invoke(cli, ["st"])
    assert unrelated_alias.exit_code == 0
    assert "status ok" in unrelated_alias.output


def test_aliases_are_exposed_as_a_tuple_attribute():
    cli = build_cli()
    assert tuple(cli.commands["revert"].aliases) == ("rb", "undo")
    assert tuple(cli.commands["status"].aliases) == ()


def test_list_commands_excludes_aliases():
    cli = build_cli()
    ctx = click.Context(cli)
    names = cli.list_commands(ctx)
    assert "revert" in names
    assert "status" in names
    assert "rb" not in names
    assert "undo" not in names


def test_help_lists_canonical_names_only():
    result = CliRunner().invoke(build_cli(), ["--help"])
    assert result.exit_code == 0
    assert "revert" in result.output
    assert "rb" not in result.output
    assert "undo" not in result.output


def test_unknown_name_still_reports_no_such_command():
    result = CliRunner().invoke(build_cli(), ["does-not-exist"])
    assert result.exit_code != 0
    assert "No such command" in result.output


def test_direct_command_construction_supports_aliases():
    def deploy():
        click.echo("deployed")

    cli = click.Group("cli")
    cli.add_command(click.Command("deploy", callback=deploy, aliases=["d"]))

    result = CliRunner().invoke(cli, ["d"])
    assert result.exit_code == 0
    assert "deployed" in result.output

    listed = cli.list_commands(click.Context(cli))
    assert listed == ["deploy"]
