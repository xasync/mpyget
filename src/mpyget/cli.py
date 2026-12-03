import shutil
import time
from pathlib import Path
from typing import Annotated

import typer

from mpyget import __version__
from mpyget.fetcher import (
    DEFAULT_INDEX,
    MAX_WORKERS,
    MpyGetError,
    PackageFetcher,
    get_config_file,
    get_default_cache_dir,
    load_config,
)

HELP_CONTEXT = {"help_option_names": ["--help", "-h"]}
PROJECT_MARKERS = (
    "pyproject.toml",
    ".git",
    ".idea",
    ".vscode",
    "main.py",
    "boot.py",
    "lib",
)

app = typer.Typer(
    name="mpyget",
    help="Fetch MicroPython (mip) packages directly into local ./lib without a connected device.",
    no_args_is_help=True,
    add_completion=False,
    context_settings=HELP_CONTEXT,
)
cache_app = typer.Typer(
    help="Manage the global package cache (~/.mpyget/cache).",
    no_args_is_help=True,
    context_settings=HELP_CONTEXT,
)
config_app = typer.Typer(
    help="Manage global configuration (~/.mpyget/config.toml).",
    no_args_is_help=True,
    context_settings=HELP_CONTEXT,
)
app.add_typer(cache_app, name="cache")
app.add_typer(config_app, name="config")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"mpyget {__version__}")
        raise typer.Exit()


def _ensure_project_context(target: Path, force: bool) -> None:
    """Guard against accidentally creating ./lib outside a valid project directory."""
    if force or target != Path("./lib"):
        return

    cwd = Path.cwd().resolve()
    if cwd == Path.home().resolve():
        typer.secho(
            "Refusing to create ./lib directly in your home directory. "
            "Navigate to a project folder or pass --force.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    has_marker = any((cwd / marker).exists() for marker in PROJECT_MARKERS)
    if not has_marker:
        typer.secho(
            f"No project markers found in {cwd} (e.g., main.py, pyproject.toml, .git, .idea).\n"
            "Run inside a project directory, specify --target, or pass --force to proceed anyway.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)


@app.callback()
def common_options(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-v",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = None,
) -> None:
    """Global options for mpyget."""


@app.command("add")
@app.command("install", hidden=True)
@app.command("i", hidden=True)
def add(
    packages: Annotated[
        list[str],
        typer.Argument(help="Package name(s) (e.g., usb-device-hid, urequests@latest, github:org/repo)."),
    ],
    target: Annotated[
        Path,
        typer.Option("--target", "-t", help="Target directory."),
    ] = Path("./lib"),
    index: Annotated[
        str | None,
        typer.Option("--index", help=f"Custom package index URL (default: {DEFAULT_INDEX})."),
    ] = None,
    proxy: Annotated[
        str | None,
        typer.Option("--proxy", help="GitHub mirror proxy prefix (e.g., https://gh-proxy.com)."),
    ] = None,
    jobs: Annotated[
        int,
        typer.Option("--jobs", "-j", min=1, max=32, help="Max concurrent download threads."),
    ] = MAX_WORKERS,
    no_cache: Annotated[
        bool,
        typer.Option("--no-cache", help="Bypass cache and force fresh download."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Force installation even if no project markers are detected."),
    ] = False,
) -> None:
    """Add one or more packages and their dependencies to ./lib."""
    _ensure_project_context(target, force)

    start = time.perf_counter()
    fetcher = PackageFetcher(
        target_dir=target,
        index_url=index,
        github_proxy=proxy,
        workers=jobs,
        use_cache=not no_cache,
    )
    try:
        fetcher.install_many(packages)
        elapsed = time.perf_counter() - start
        typer.echo(
            f"\nDone in {elapsed:.2f}s. ({fetcher.downloaded_count} downloaded, {fetcher.cached_count} cached)"
        )
    except MpyGetError as e:
        typer.secho(f"\nError: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from e
@app.command("remove")
@app.command("rm", hidden=True)
@app.command("uninstall", hidden=True)
def remove(
    packages: Annotated[
        list[str],
        typer.Argument(help="Package name(s) to remove."),
    ],
    target: Annotated[
        Path,
        typer.Option("--target", "-t", help="Target directory."),
    ] = Path("./lib"),
    index: Annotated[
        str | None,
        typer.Option("--index", help="Custom package index URL."),
    ] = None,
    proxy: Annotated[
        str | None,
        typer.Option("--proxy", help="GitHub mirror proxy prefix."),
    ] = None,
    with_deps: Annotated[
        bool,
        typer.Option("--with-deps", help="Also remove transitive dependencies."),
    ] = False,
) -> None:
    """Remove installed package files from ./lib."""
    fetcher = PackageFetcher(target_dir=target, index_url=index, github_proxy=proxy)
    try:
        fetcher.uninstall_many(packages, include_deps=with_deps)
        typer.echo(f"\nRemoved {fetcher.removed_count} file(s).")
    except MpyGetError as e:
        typer.secho(f"\nError: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from e

@app.command("list")
@app.command("ls", hidden=True)
def list_packages(
    target: Annotated[
        Path,
        typer.Option("--target", "-t", help="Target directory."),
    ] = Path("./lib"),
    files: Annotated[
        bool,
        typer.Option("--files", "-f", help="Show individual file paths instead of packages."),
    ] = False,
) -> None:
    """List installed packages and scan unmanaged files in the target directory."""
    fetcher = PackageFetcher(target_dir=target)
    state = fetcher.load_project_state()
    unmanaged = fetcher.scan_unmanaged_files(state)

    if files:
        resolved = target.resolve()
        if not resolved.exists():
            typer.echo(f"Target directory does not exist: {resolved}")
            return
        all_files = sorted(p.relative_to(resolved).as_posix() for p in resolved.rglob("*") if p.is_file())
        if not all_files:
            typer.echo(f"No files found in {resolved}")
            return
        typer.echo(f"Files in {resolved} ({len(all_files)}):")
        for f in all_files:
            typer.echo(f"  {f}")
        return

    packages = state.get("packages", {})
    if not packages and not unmanaged:
        typer.echo(f"No packages or files found in {target.resolve()}.")
        return

    if packages:
        typer.echo(f"{'Package':<28} {'Version':<10} {'Source':<10} {'Files'}")
        typer.echo(f"{'-'*28} {'-'*10} {'-'*10} {'-'*12}")
        for pkg_name, meta in sorted(packages.items()):
            ver = meta.get("version", "latest")
            src = meta.get("source", "official")
            file_cnt = len(meta.get("files", []))
            tag = "" if meta.get("direct", True) else " (dep)"
            typer.echo(f"{pkg_name:<28} {ver:<10} {src:<10} {file_cnt}{tag}")

    if unmanaged:
        if packages:
            typer.echo("")
        typer.secho(
            f"Unmanaged files in {target.resolve()}: {len(unmanaged)} (run 'mpyget list --files' to inspect)",
            fg=typer.colors.YELLOW,
        )


@cache_app.command("clean")
def cache_clean() -> None:
    """Clear all cached files."""
    cache_dir = get_default_cache_dir()
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
        typer.echo(f"Cleared global cache: {cache_dir}")
    else:
        typer.echo("Global cache is already empty.")


@cache_app.command("dir")
def cache_dir_cmd() -> None:
    """Show the global cache directory path."""
    typer.echo(get_default_cache_dir())


@cache_app.command("info")
def cache_info() -> None:
    """Show cached file count and total disk usage."""
    cache_dir = get_default_cache_dir()
    if not cache_dir.exists():
        typer.echo(f"Cache directory: {cache_dir} (empty)")
        return

    blobs = [p for p in cache_dir.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in blobs)
    typer.echo(f"Cache directory : {cache_dir}")
    typer.echo(f"Cached blobs    : {len(blobs)}")
    typer.echo(f"Disk usage      : {total_bytes / 1024:.2f} KB")


@config_app.command("set")
def config_set(
    key: Annotated[str, typer.Argument(help="Config key (index_url or github_proxy).")],
    value: Annotated[str, typer.Argument(help="Config value.")],
) -> None:
    """Save a persistent option in ~/.mpyget/config.toml."""
    allowed_keys = {"index_url", "github_proxy"}
    if key not in allowed_keys:
        typer.secho(
            f"Unsupported key '{key}'. Allowed keys: {', '.join(sorted(allowed_keys))}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    cfg = load_config()
    cfg[key] = value
    cfg_file = get_config_file()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'{k} = "{v}"' for k, v in cfg.items()]
    cfg_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    typer.echo(f"Updated {key} = {value} in {cfg_file}")


@config_app.command("list")
def config_list() -> None:
    """Show current global configuration."""
    cfg_file = get_config_file()
    cfg = load_config()
    if not cfg:
        typer.echo(f"No custom configuration set ({cfg_file}).")
        return
    typer.echo(f"Configuration ({cfg_file}):")
    for k, v in cfg.items():
        typer.echo(f"  {k} = {v}")


@config_app.command("clear")
def config_clear() -> None:
    """Reset all custom configurations to default."""
    cfg_file = get_config_file()
    if cfg_file.exists():
        cfg_file.unlink()
        typer.echo(f"Removed configuration file: {cfg_file}")
    else:
        typer.echo("Configuration is already default.")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
