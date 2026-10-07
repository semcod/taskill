"""Command-line interface for taskill.

Commands:
  taskill            — autonomously run pending tasks via koru/coru (no subcommand)
  taskill koru       — same as bare taskill, with --dry-run / -y / --limit flags
  taskill run        — execute the pipeline (respects triggers; --force overrides)
  taskill status     — show what would happen without running
  taskill init       — write a starter taskill.yaml + .env.example
  taskill release    — promote [Unreleased] CHANGELOG block to a versioned heading
  taskill clean-todo — wipe TODO.md (use after manually moving items elsewhere)
"""

from __future__ import annotations

import json
import logging
import signal
import sys
from pathlib import Path

import click
import yaml
from rich.console import Console
from rich.table import Table

from taskill import __version__
from taskill.bulk import bulk_run, find_repos
from taskill.config import load_config
from taskill.core import Taskill
from taskill.filters import (
    analyze_project,
    create_extension_filter,
    create_language_filter,
    create_manifest_filter,
    create_name_filter,
)
from taskill.updaters.changelog import release_unreleased
from taskill.updaters.todo import empty_todo

console = Console()


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="taskill")
@click.option("--verbose", "-v", is_flag=True, help="Verbose logging")
@click.option(
    "--config",
    "-c",
    default="taskill.yaml",
    show_default=True,
    help="Path to taskill.yaml",
)
@click.pass_context
def main(ctx: click.Context, verbose: bool, config: str) -> None:
    """taskill — execute the tasks on your list, autonomously.

    Run with no subcommand to hand pending tasks (from TODO/planfile/task file)
    to koru/coru for autonomous execution. Subcommands (run/status/init/…) keep
    the original doc-hygiene behavior.
    """
    try:
        from taskill.autoupdate import check_for_updates
        check_for_updates("taskill")
    except Exception:
        pass
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config
    if ctx.invoked_subcommand is None:
        _run_autopilot(ctx, dry_run=False, yes=False, limit=None)


def _resolve_capped(config, limit: int | None):
    """Resolve pending tasks for a project and apply the max-tasks cap."""
    from taskill.autopilot import resolve_tasks

    tasks, source = resolve_tasks(config)
    cap = limit if limit is not None else config.koru.max_tasks
    if cap is not None:
        tasks = tasks[:cap]
    return tasks, source


def _execute_tasks(config, tasks, source, *, dry_run: bool):
    """Run each resolved task for one project; verify, then tick TODO on success."""
    from taskill.autopilot import mark_task_done, run_task_verified

    todo_path = config.project_root / config.files.get("todo", "TODO.md")
    runs = []
    for t in tasks:
        console.rule(f"[bold]coru ▸ {t}")
        result = run_task_verified(t, config, dry_run=dry_run)
        runs.append(result)
        if result.ok:
            if config.koru.verify and not dry_run:
                console.print("[green]✓ verification passed[/green]")
            if not dry_run and source == "todo" and config.koru.mark_done:
                if mark_task_done(todo_path, t):
                    console.print(f"[green]✓ marked done in TODO:[/green] {t}")
        elif not result.skipped:
            detail = f" ({result.reason})" if result.reason else ""
            rolled = " — rolled back" if result.rolled_back else ""
            console.print(f"[red]✗ task failed{detail}{rolled}[/red]")
    return runs


def _print_summary(runs, *, dry_run: bool, prefix: str = "") -> int:
    """Print an ok/failed summary; return the number of failed tasks."""
    if dry_run:
        console.print(
            f"\n[bold]{prefix}Autopilot (dry-run):[/bold] "
            f"{len(runs)} task(s) previewed, nothing executed."
        )
        return 0
    ok = [r for r in runs if r.ok]
    failed = [r for r in runs if not r.ok and not r.skipped]
    summary = f"\n[bold]{prefix}Autopilot summary:[/bold] [green]{len(ok)} ok[/green]"
    if failed:
        summary += f", [red]{len(failed)} failed[/red]"
    console.print(summary)
    for r in failed:
        console.print(f"  [red]✗ (rc={r.returncode})[/red] {r.task}")
    return len(failed)


def _run_autopilot(
    ctx: click.Context, *, dry_run: bool, yes: bool, limit: int | None
) -> None:
    """Single-project: resolve pending tasks in cwd and run each via koru/coru."""
    config = load_config(ctx.obj["config_path"])
    if not config.koru.enabled:
        console.print(
            "[yellow]koru autonomous execution is disabled[/yellow] "
            "(set koru.enabled: true in taskill.yaml)."
        )
        return

    tasks, source = _resolve_capped(config, limit)
    if not tasks:
        console.print(
            "[yellow]No pending tasks found[/yellow] "
            "(looked at TODO checkboxes, planfile tickets, and the task file)."
        )
        return

    console.print(
        f"[cyan]Tasks to run ({len(tasks)}) from [bold]{source}[/bold]:[/cyan]"
    )
    for t in tasks:
        console.print(f"  • {t}")
    console.print(f"[dim]Each runs: {' '.join(config.koru.command)}[/dim]")

    if not dry_run and not (yes or config.koru.auto_confirm):
        if not click.confirm(
            f"Run coru autonomously on these {len(tasks)} task(s)?", default=True
        ):
            console.print("[red]Aborted.[/red]")
            raise SystemExit(1)

    runs = _execute_tasks(config, tasks, source, dry_run=dry_run)
    if _print_summary(runs, dry_run=dry_run) > 0:
        raise SystemExit(1)


def _expand_project_dirs(paths) -> list[str]:
    """Expand path/glob arguments into a sorted, de-duplicated list of dirs."""
    from glob import glob

    dirs: list[str] = []
    seen: set[str] = set()
    for p in paths:
        matches = glob(p) if any(c in p for c in "*?[") else [p]
        if not matches and Path(p).is_dir():
            matches = [p]
        for m in matches:
            path = Path(m)
            key = str(path.resolve())
            if path.is_dir() and key not in seen:
                seen.add(key)
                dirs.append(str(path))
    return sorted(dirs)


def _run_autopilot_fleet(
    ctx: click.Context, paths, *, dry_run: bool, yes: bool, limit: int | None
) -> None:
    """Fleet: run the autopilot in every project directory under the given paths."""
    config_name = Path(ctx.obj["config_path"]).name  # e.g. "taskill.yaml"

    plan = []  # (dir, config, tasks, source)
    for d in _expand_project_dirs(paths):
        cfg = load_config(Path(d) / config_name, project_root=Path(d).resolve())
        if not cfg.koru.enabled:
            continue
        tasks, source = _resolve_capped(cfg, limit)
        if tasks:
            plan.append((d, cfg, tasks, source))

    if not plan:
        console.print(
            "[yellow]No projects with pending tasks found[/yellow] under the given paths."
        )
        return

    total = sum(len(tasks) for _, _, tasks, _ in plan)
    console.print(
        f"[cyan]Projects with pending tasks ({len(plan)}), {total} task(s) total:[/cyan]"
    )
    for d, _cfg, tasks, source in plan:
        console.print(f"  [bold]{d}[/bold] ({len(tasks)} from {source})")
        for t in tasks:
            console.print(f"      • {t}")

    if not dry_run and not yes:
        if not click.confirm(
            f"Run coru autonomously across {len(plan)} project(s) ({total} task(s))?",
            default=True,
        ):
            console.print("[red]Aborted.[/red]")
            raise SystemExit(1)

    any_failed = 0
    per_project = []
    for d, cfg, tasks, source in plan:
        console.rule(f"[bold cyan]▸ {d}")
        runs = _execute_tasks(cfg, tasks, source, dry_run=dry_run)
        failed = _print_summary(runs, dry_run=dry_run, prefix=f"{d} · ")
        per_project.append((d, len(runs), failed))
        any_failed += failed

    console.print("\n[bold]Fleet summary:[/bold]")
    for d, n, failed in per_project:
        status = "[green]ok[/green]" if failed == 0 else f"[red]{failed} failed[/red]"
        console.print(f"  {d}: {n} task(s) — {status}")
    if any_failed and not dry_run:
        raise SystemExit(1)


@main.command(name="koru")
@click.argument("paths", nargs=-1)
@click.option(
    "--dry-run", is_flag=True, help="List tasks and the command without executing"
)
@click.option("--yes", "-y", is_flag=True, help="Skip the batch confirmation")
@click.option("--limit", type=int, default=None, help="Max tasks to run per project")
@click.pass_context
def koru_cmd(
    ctx: click.Context, paths, dry_run: bool, yes: bool, limit: int | None
) -> None:
    """Autonomously execute pending tasks via coru (natural-language planner).

    With no PATHS, runs on the current project (same as bare ``taskill``). With
    PATHS (directories or globs), sweeps every project under them — running the
    autopilot in each folder that has pending tasks, e.g. ``taskill koru ./*``.
    """
    if paths:
        _run_autopilot_fleet(ctx, paths, dry_run=dry_run, yes=yes, limit=limit)
    else:
        _run_autopilot(ctx, dry_run=dry_run, yes=yes, limit=limit)


def _print_run_result(result) -> None:
    if not result.ran:
        console.print(f"[yellow]✗ Did not run.[/yellow] {result.trigger_eval.summary()}")
        if result.errors:
            for e in result.errors:
                console.print(f"  [red]error:[/red] {e}")
        return

    console.print(f"[green]✓ Ran via [bold]{result.provider_used}[/bold][/green]")
    if result.docs and result.docs.summary:
        console.print(f"  [dim]{result.docs.summary}[/dim]")

    table = Table(show_header=False, box=None, padding=(0, 1))
    n_changelog = len(result.docs.changelog_entries) if result.docs else 0
    table.add_row("Changelog entries", str(n_changelog))
    table.add_row("TODO completed", str(len(result.docs.todo_completed) if result.docs else 0))
    table.add_row("TODO new", str(len(result.docs.todo_new) if result.docs else 0))
    table.add_row("Files changed", ", ".join(result.files_changed) or "(none)")
    console.print(table)

    if result.errors:
        console.print("[dim]Provider fallthrough:[/dim]")
        for e in result.errors:
            console.print(f"  [dim]- {e}[/dim]")


def _format_output(data: dict, output_format: str) -> str:
    """Format output data according to specified format.

    Supported formats:
    - table: Rich table (not applicable here, handled separately)
    - json: JSON format
    - yaml: YAML format
    - markdown: YAML wrapped in markdown code block
    """
    fmt = output_format.lower()

    # Handle legacy --json flag
    if fmt == "json":
        return json.dumps(data, indent=2, default=str)

    if fmt == "yaml":
        return yaml.safe_dump(data, indent=2, default_flow_style=False, sort_keys=False)

    if fmt == "markdown":
        yaml_content = yaml.safe_dump(data, indent=2, default_flow_style=False, sort_keys=False)
        return f"```yaml\n{yaml_content}```"

    return json.dumps(data, indent=2, default=str)


@main.command()
@click.argument("directory", required=False, default=".")
@click.option("--force", is_flag=True, help="Run even if triggers say no")
@click.option("--dry-run", is_flag=True, help="Don't write files or persist state")
@click.option(
    "--json", "as_json", is_flag=True, help="Output result as JSON (deprecated: use --format json)"
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["table", "json", "yaml", "markdown"], case_sensitive=False),
    default="table",
    help="Output format: table (default), json, yaml, or markdown (yaml in codeblock)",
)
@click.option(
    "--manifest",
    "-m",
    "manifests",
    multiple=True,
    help="Filter: require specific manifest file (repeatable). E.g. -m pyproject.toml -m package.json",
)
@click.option(
    "--language",
    "-l",
    "languages",
    multiple=True,
    help="Filter: project language - python, javascript, typescript, rust, go, java, etc. (repeatable)",
)
@click.option(
    "--ext",
    "-e",
    "extensions",
    multiple=True,
    help="Filter: require files with extension (repeatable). E.g. -e .py -e .js",
)
@click.option(
    "--name-filter",
    "-n",
    "name_filters",
    multiple=True,
    help="Filter: repo name contains substring (repeatable)",
)
@click.option(
    "--max-depth",
    "-d",
    default=2,
    show_default=True,
    type=int,
    help="Max depth to scan for repos when filters are used",
)
@click.option(
    "--max-projects",
    default=0,
    show_default=True,
    type=int,
    help="Max projects to process when scanning (0 = unlimited)",
)
@click.pass_context
def run(
    ctx: click.Context,
    directory: str,
    force: bool,
    dry_run: bool,
    as_json: bool,
    output_format: str,
    manifests: tuple[str, ...],
    languages: tuple[str, ...],
    extensions: tuple[str, ...],
    name_filters: tuple[str, ...],
    max_depth: int,
    max_projects: int,
) -> None:
    """Execute the update pipeline.

    DIRECTORY is the target project directory (default: current directory).
    Use filters to scan and run on multiple matching repos.

    Examples:
      taskill run                    # run on current directory
      taskill run ../my-project      # run on specific directory
      taskill run .. -l python       # scan and run on Python projects
      taskill run .. -m pyproject.toml -l python  # filter by manifest + language
      taskill run .. -e .py -e .rs   # filter by file extensions
    """
    project_root = Path(directory).resolve()

    # Handle legacy --json flag (override format if --json was used)
    effective_format = "json" if as_json else output_format

    # Check if any filters are specified
    has_filters = any([manifests, languages, extensions, name_filters])

    if not has_filters:
        # Simple case: run on single directory
        cfg = load_config(ctx.obj["config_path"], project_root=project_root)
        if dry_run:
            cfg.dry_run = True
        tk = Taskill(config=cfg)
        result = tk.run(force=force)

        if effective_format != "table":
            click.echo(_format_output(result.as_dict(), effective_format))
            sys.exit(0 if result.ran or not result.errors else 1)

        _print_run_result(result)
        sys.exit(0 if result.ran else 0)

    # Filter case: scan for repos and run on matching ones
    repos = find_repos(project_root, max_depth=max_depth)

    # Apply filters
    filtered_repos: list[Path] = []
    skipped: list[tuple[Path, str]] = []

    for repo in repos:
        # Check name filter
        if name_filters and not create_name_filter(list(name_filters))(repo):
            skipped.append((repo, "name filter mismatch"))
            continue

        # Check manifest filter
        if manifests and not create_manifest_filter(list(manifests))(repo):
            skipped.append((repo, f"missing manifests: {manifests}"))
            continue

        # Check language filter
        if languages and not create_language_filter(list(languages))(repo):
            skipped.append((repo, f"language filter mismatch: {languages}"))
            continue

        # Check extension filter
        if extensions and not create_extension_filter(list(extensions))(repo):
            skipped.append((repo, f"missing extensions: {extensions}"))
            continue

        filtered_repos.append(repo)

    # Apply max_projects limit
    if max_projects > 0 and len(filtered_repos) > max_projects:
        limit_skipped = filtered_repos[max_projects:]
        filtered_repos = filtered_repos[:max_projects]
        skipped.extend((repo, "max_projects limit") for repo in limit_skipped)

    # Run on filtered repos
    if not filtered_repos:
        console.print("[yellow]No matching repositories found.[/yellow]")
        sys.exit(1)

    console.print(f"[cyan]Found {len(filtered_repos)} matching repo(s)[/cyan]:")
    for repo in filtered_repos:
        info = analyze_project(repo)
        lang_str = ", ".join(info.detected_languages[:3]) or "unknown"
        console.print(f"  • [bold]{repo.name}[/bold] ({lang_str})")
    console.print()

    results: dict[Path, Any] = {}
    errors: list[tuple[Path, str]] = []

    for repo in filtered_repos:
        try:
            cfg = load_config(ctx.obj["config_path"], project_root=repo)
            if dry_run:
                cfg.dry_run = True
            tk = Taskill(config=cfg)
            result = tk.run(force=force)
            results[repo] = result

            if effective_format != "table":
                continue

            console.print(f"\n[bold cyan]{repo.name}:[/bold cyan]")
            _print_run_result(result)

        except Exception as e:
            errors.append((repo, str(e)))
            if effective_format == "table":
                console.print(f"\n[red]Error in {repo.name}:[/red] {e}")

    if effective_format != "table":
        output = {
            "repos": {str(r): res.as_dict() for r, res in results.items()},
            "skipped": [{"path": str(p), "reason": r} for p, r in skipped],
            "errors": [{"path": str(p), "error": e} for p, e in errors],
        }
        click.echo(_format_output(output, effective_format))

    if errors:
        sys.exit(1)


@main.command()
@click.argument("directory", required=False, default=".")
@click.option(
    "--json", "as_json", is_flag=True, help="Output as JSON (deprecated: use --format json)"
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["table", "json", "yaml", "markdown"], case_sensitive=False),
    default="table",
    help="Output format: table (default), json, yaml, or markdown (yaml in codeblock)",
)
@click.pass_context
def status(ctx: click.Context, directory: str, as_json: bool, output_format: str) -> None:
    """Show what taskill would do without running it.

    DIRECTORY is the target project directory (default: current directory).
    """
    project_root = Path(directory).resolve()
    cfg = load_config(ctx.obj["config_path"], project_root=project_root)
    tk = Taskill(config=cfg)
    info = tk.status()

    # Handle legacy --json flag
    effective_format = "json" if as_json else output_format

    if effective_format != "table":
        click.echo(_format_output(info, effective_format))
        return

    table = Table(title="taskill status", show_header=True, header_style="bold cyan")
    table.add_column("Field")
    table.add_column("Value")
    color = "green" if info["would_run"] else "yellow"
    table.add_row("Would run?", f"[{color}]{info['would_run']}[/{color}]")
    _SHA_DISPLAY_LEN = 12
    table.add_row("HEAD", str(info["head"] or "—")[:_SHA_DISPLAY_LEN])
    table.add_row("Pending commits", str(info["commits_pending"]))
    table.add_row("Coverage", f"{info['coverage']:.1f}%" if info["coverage"] else "—")
    failed = info["failed_tests"]
    table.add_row("Failed tests", str(failed) if failed is not None else "—")
    table.add_row("Last run", str(info["last_run"] or "never"))
    console.print(table)

    if info["reasons"]:
        console.print("[green]Reasons to run:[/green]")
        for r in info["reasons"]:
            console.print(f"  • {r}")
    if info["skipped_because"]:
        console.print("[yellow]Why not running:[/yellow]")
        for r in info["skipped_because"]:
            console.print(f"  • {r}")


@main.command()
@click.option("--force", is_flag=True, help="Overwrite existing taskill.yaml")
def init(force: bool) -> None:
    """Generate a starter taskill.yaml + .env.example in the current directory."""
    yml = Path("taskill.yaml")
    env = Path(".env.example")

    if yml.exists() and not force:
        console.print(f"[yellow]{yml} already exists — use --force to overwrite[/yellow]")
        sys.exit(1)

    yml.write_text(STARTER_YAML, encoding="utf-8")
    if not env.exists():
        env.write_text(STARTER_ENV, encoding="utf-8")

    console.print(f"[green]✓[/green] Wrote {yml} and {env}")
    console.print(
        "Next: copy [bold].env.example[/bold] → [bold].env[/bold] and add your OpenRouter key,"
    )
    console.print(
        "then run [cyan]taskill status[/cyan] to inspect, [cyan]taskill run[/cyan] to execute."
    )


@main.command()
@click.argument("version")
@click.option(
    "--changelog",
    default="CHANGELOG.md",
    show_default=True,
    help="Path to CHANGELOG.md",
)
def release(version: str, changelog: str) -> None:
    """Promote [Unreleased] section to a versioned [VERSION] heading."""
    p = Path(changelog)
    if release_unreleased(p, version):
        console.print(f"[green]✓[/green] Released v{version} in {p}")
    else:
        console.print(f"[yellow]Nothing to release in {p}[/yellow]")
        sys.exit(1)


def _print_bulk_table(result) -> None:
    console.print(f"[bold cyan]Bulk run:[/bold cyan] {result.root}")
    console.print(f"[dim]{result.summary()}[/dim]\n")

    if not result.per_repo and not result.skipped and not result.errors:
        console.print("[yellow]No repos found.[/yellow]")
        return

    table = Table(title="Per-repo results", show_header=True, header_style="bold cyan")
    table.add_column("Repo")
    table.add_column("Ran")
    table.add_column("Provider")
    table.add_column("Files changed")
    table.add_column("Note")

    for repo_path, repo_result in result.per_repo.items():
        ran_color = "green" if repo_result.ran else "yellow"
        ran_str = f"[{ran_color}]{repo_result.ran}[/{ran_color}]"
        provider = repo_result.provider_used or "—"
        files = ", ".join(repo_result.files_changed) or "—"
        note = ""
        if not repo_result.ran:
            note = repo_result.trigger_eval.summary()
        elif repo_result.errors:
            note = f"{len(repo_result.errors)} provider fallthroughs"
        table.add_row(repo_path.name, ran_str, provider, files, note)

    for repo_path, reason in result.skipped:
        table.add_row(repo_path.name, "[dim]skip[/dim]", "—", "—", reason)

    for repo_path, error in result.errors:
        table.add_row(repo_path.name, "[red]error[/red]", "—", "—", error)

    console.print(table)

    if result.errors:
        sys.exit(1)


@main.command("bulk-run")
@click.option(
    "--root",
    "-r",
    default=".",
    show_default=True,
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="Parent directory to scan for repos",
)
@click.option(
    "--shared-config",
    "-s",
    default=None,
    type=click.Path(exists=False),
    help="Optional shared taskill.yaml used as base for repos without their own config",
)
@click.option(
    "--max-depth",
    default=2,
    show_default=True,
    type=int,
    help="Max directory levels to descend looking for git repos",
)
@click.option(
    "--max-projects",
    default=0,
    show_default=True,
    type=int,
    help="Maximum number of projects to process (0 = unlimited)",
)
@click.option("--force", is_flag=True, help="Run even if triggers say no")
@click.option("--dry-run", is_flag=True, help="Don't write files or persist state")
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON")
@click.option(
    "--filter",
    "-f",
    "repo_filter",
    multiple=True,
    help="Only run on repos whose name contains this substring (repeatable)",
)
@click.option(
    "--require-file",
    "required_files",
    multiple=True,
    help="Only run on repos that contain this file (repeatable). E.g. --require-file pyproject.toml",
)
def bulk_run_cmd(
    root: str,
    shared_config: str | None,
    max_depth: int,
    max_projects: int,
    force: bool,
    dry_run: bool,
    as_json: bool,
    repo_filter: tuple[str, ...],
    required_files: tuple[str, ...],
) -> None:
    """Run taskill across all git repos under a directory.

    Useful for fleet-wide hygiene: keep README/CHANGELOG/TODO in sync
    across many self-hosted projects with a single shared config.
    """

    def _on_term(_s, _f):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_term)
    result = bulk_run(
        root=Path(root),
        shared_config=Path(shared_config) if shared_config else None,
        max_depth=max_depth,
        max_projects=max_projects,
        force=force,
        dry_run=dry_run,
        repo_filter=list(repo_filter) if repo_filter else None,
        required_files=list(required_files) if required_files else None,
    )

    if as_json:
        click.echo(json.dumps(result.as_dict(), indent=2, default=str))
        sys.exit(0 if not result.errors else 1)

    _print_bulk_table(result)


@main.command("clean-todo")
@click.option("--todo", default="TODO.md", show_default=True)
@click.confirmation_option(prompt="This will erase TODO.md content. Continue?")
def clean_todo(todo: str) -> None:
    """Reset TODO.md to an empty header. Use after a release."""
    empty_todo(Path(todo))
    console.print(f"[green]✓[/green] {todo} reset")


# ─── starter templates ──────────────────────────────────────────────────

STARTER_YAML = """# taskill.yaml — daily project hygiene config
# Run: taskill status   (preview)
#      taskill run      (execute when triggers fire)
#      taskill run --force --dry-run   (preview the actual output)

# Files taskill manages
files:
  readme: README.md
  changelog: CHANGELOG.md
  todo: TODO.md
  sumd: SUMD.md
  sumr: SUMR.md

# When should taskill run?  (OR semantics by default — any one true → run)
triggers:
  min_hours_since_last_run: 24
  min_commits_since_last_run: 1
  changed_files_threshold: 1
  coverage_change_pct: 2.0      # absolute pp; null to disable
  failed_tests_changed: true
  watch_files: [SUMD.md, SUMR.md]
  require_all: false            # set true for AND semantics

# Provider chain — first one that succeeds wins.
# Comment out any provider you don't want.
providers:
  - name: windsurf_mcp
    enabled: true
    options:
      endpoint: stdio
      command: ["windsurf", "mcp", "serve"]
      tool_name: complete
  - name: openrouter
    enabled: true
    options:
      base_url: https://openrouter.ai/api/v1
      temperature: 0.2
      max_tokens: 4096
      timeout: 120
  - name: algorithmic
    enabled: true     # always-on safety net; keep this on

# Optional: reuse other tools in your stack (loose coupling — subprocess calls)
reuse:
  pyqual: true
  llx: false
  prefact: false

# Where state lives (tracks last run, last sha, last coverage…)
state_file: .taskill/state.json

# CI/VCS integrations — read by `taskill ci-config` (stub for now)
integrations:
  github: {}
  gitlab: {}
  ansible: {}

dry_run: false

# Autonomous task execution — `taskill` (no subcommand) or `taskill koru`
# resolves pending tasks from a list and runs each through coru autonomously.
koru:
  enabled: true
  command: ["coru", "text", "{task}", "--llm"]  # {task} => the task text
  source: auto            # auto | todo | planfile | file
  task_file: TASK.md      # used when source is "file" (one task per line)
  max_tasks: 1            # cap tasks per invocation (null = no cap)
  auto_confirm: false     # true => never prompt (like always passing -y)
  mark_done: true         # tick the "- [ ]" checkbox in TODO.md on success
  # Verification gate: commands run after each task. Any non-zero exit =>
  # task FAILED (not marked done). String => shell; list => argv; {task} subst.
  verify: []              # e.g. ["pytest -q", "pyqual"]
  rollback_on_fail: true  # on failure, revert tracked changes + drop new files
"""

STARTER_ENV = """# Copy this file to .env and fill in your credentials.
# .env is loaded automatically by taskill (process env wins on conflict).

OPENROUTER_API_KEY=

# Default: openrouter/qwen/qwen3-coder-next
# (taskill auto-strips the openrouter/ prefix for the OpenRouter REST API)
LLM_MODEL=openrouter/qwen/qwen3-coder-next

# Optional: explicit Windsurf MCP endpoint (otherwise auto-discovered)
# WINDSURF_MCP_ENDPOINT=ws://localhost:7777
"""


if __name__ == "__main__":
    main()
