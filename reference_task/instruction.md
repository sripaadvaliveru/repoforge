# Add alternative subcommand names (aliases) for groups

## Background

Click is a Python toolkit for building composable command line interfaces. A `click.Group`
holds its subcommands in `cli.commands`, a mapping from command name to command object.
When a group is invoked, the first non-option argument is looked up in that mapping and the
matching subcommand is executed.

Today every subcommand has exactly one name: the key it was registered under, whether that
came from `@cli.command("revert")`, from the function name (`@cli.command()`), from
`cli.add_command(cmd, name)`, or from `click.Command("revert", ...)`.

Real command line tools frequently want a second, shorter name for a command they expect
users to type often — for example `revert` also reachable as `rb`, or a nested `checkout`
subgroup also reachable as `co`. Users of this library currently have to register the same
command twice, which duplicates entries in `list_commands()` and in `--help`, and doubles
the bookkeeping when the command changes.

## Objective

Allow a subcommand to declare alternative names, called aliases, so that a group can be
invoked with an alias exactly as if the canonical name had been typed.

## Requirements

1. The `click.Command` constructor accepts an optional argument `aliases`: a sequence of
   non-empty strings, or `None` (the default).

2. The declared aliases are exposed on the instance as `Command.aliases`, a `tuple` of
   strings in declaration order. A command declared without aliases exposes an empty tuple.

3. The decorator forms accept the same argument and pass it through to the created
   command:
   - `@cli.command("revert", aliases=["rb", "undo"])`
   - `@cli.command(aliases=["rb"])` (name inferred from the function)
   - `@cli.group("mod", aliases=["m"])` for nested groups
   - `@click.command(aliases=["rb"])`

4. When a group resolves a subcommand name, it must first try the registered command
   names, and if none matches, it must resolve the name against the aliases of its
   registered subcommands. This applies to ordinary invocation
   (`cli(["rb", ...])`, `Group.invoke`, `Group.resolve_command`) and to
   `Group.get_command(ctx, name)` itself.

5. An exact registered name always wins. If a token equals both a registered command name
   and an alias declared on a different command, the command with that exact name is
   executed.

6. Alias resolution works at every nesting level: a subgroup may declare aliases, its
   subcommands may declare aliases, and both resolve when the outer group is invoked.

7. Aliases are never advertised. `Group.list_commands()` returns only canonical names, and
   the group's `--help` output lists only canonical names (no extra rows, no alias entries).

8. Unknown names keep today's behaviour: `NoSuchCommand` is raised with the same
   `"No such command"` message and the same exit code.

9. Commands declared without aliases behave exactly as they do today, and existing public
   behaviour must not change.

## Expected behaviour

For a group where `revert` is declared with `aliases=["rb", "undo"]` and `status` is a plain
command:

- `runner.invoke(cli, ["rb"])`, `runner.invoke(cli, ["undo"])` and
  `runner.invoke(cli, ["revert"])` all execute the same callback with the same options,
  arguments, exit code and output.
- Options and arguments are passed through unchanged, for example
  `["hi", "--count", "3", "bob"]` reaches the command behind the alias `hi` exactly as
  `["greet", "--count", "3", "bob"]` does.
- `cli.list_commands(ctx)` returns `["revert", "status"]` — no alias appears.
- `--help` shows the `revert` and `status` entries only.
- `cli.commands["revert"].aliases == ("rb", "undo")` and
  `cli.commands["status"].aliases == ()`.
- Invoking a name that is neither a registered command nor an alias fails with
  `No such command 'does-not-exist'.`
- If `status` declares an alias `revert` that collides with the real `revert` command,
  invoking `revert` still executes `revert`.

## Constraints

- No new third-party dependencies; the library must keep working on Python 3.11 and later.
- Existing tests are regression tests: the complete existing test suite must keep passing.
  Do not delete, skip or weaken existing tests to make your change pass.
- You may add new tests covering the new behaviour.
- Follow the existing code style and type-annotation conventions of the codebase.
- Keep the change localized: no unrelated refactoring, no behaviour changes for commands
  that do not declare aliases, and no new runtime configuration files.

## Acceptance criteria

1. `click.Command("deploy", aliases=["d"])` works and `Command.aliases == ("d",)`.
2. `@cli.command(..., aliases=[...])` and `@cli.group(..., aliases=[...])` work, including
   one level of nesting below the root group.
3. Invoking a group with an alias runs the canonical command with identical options,
   arguments, output and exit code.
4. Exact names take precedence over aliases declared on other commands.
5. `list_commands()` and `--help` show canonical names only.
6. An unknown subcommand name still reports `No such command`.
7. The full pre-existing test suite still passes.
