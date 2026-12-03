"""Install the latest version from GitHub, after showing what's new."""

from __future__ import annotations

import json
import shutil
import subprocess
from importlib.metadata import PackageNotFoundError, distribution
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from rich.markup import escape

from . import watcher
from .setup import _choose, _in_terminal, console

REPO = "xerxes-on/tgmcp"
MAX_LISTED = 15


def _installed() -> tuple[str | None, str | None]:
    """Return (commit, local folder) that this copy was installed from, if known."""
    try:
        source = json.loads(distribution("xerxes-tg").read_text("direct_url.json") or "{}")
    except (PackageNotFoundError, ValueError):
        return None, None
    folder = unquote(urlsplit(source.get("url", "")).path) if "dir_info" in source else None
    return source.get("vcs_info", {}).get("commit_id"), folder


def _github(path: str) -> dict:
    request = Request(f"https://api.github.com/repos/{REPO}/{path}", headers={"User-Agent": "xerxes-tg"})
    with urlopen(request, timeout=15) as response:  # noqa: S310 — fixed https URL
        return json.load(response)


def _title(commit: dict) -> str:
    first_line = commit["commit"]["message"].partition("\n")[0]
    return escape("".join(c for c in first_line if c.isprintable()))


def run_update() -> int:
    if not _in_terminal():
        return 1
    uv = shutil.which("uv")
    if uv is None:
        console.print("  [red]uv is needed to update:[/red] https://docs.astral.sh/uv/")
        return 1

    current, folder = _installed()
    try:
        latest = _github("commits/main")
        target = latest["sha"]
        if current == target:
            console.print("  [bright_green]✓[/bright_green] Already up to date.")
            return 0
        try:
            new = _github(f"compare/{current}...{target}")["commits"] if current else []
        except HTTPError:
            new = []  # GitHub doesn't know the installed commit: offer the latest anyway
    except (URLError, TimeoutError, ValueError, KeyError) as e:
        console.print(f"  [red]Could not check for updates:[/red] {escape(str(e))}")
        return 1

    console.print()
    if new:
        console.print(f"  [bold]Update available:[/bold] {len(new)} new change(s) from {REPO}", highlight=False)
        for commit in reversed(new[-MAX_LISTED:]):
            console.print(f"  • {_title(commit)}", highlight=False)
        if len(new) > MAX_LISTED:
            console.print(f"  [dim]… and {len(new) - MAX_LISTED} more[/dim]")
    else:
        console.print(f"  [bold]Latest version from {REPO}:[/bold] {_title(latest)}", highlight=False)
    if folder:
        console.print(f"  [yellow]This replaces the copy installed from {escape(folder)}[/yellow]", highlight=False)
    console.print()
    if _choose("Install it? (y/n)", "y", "n") == "n":
        console.print("  [dim]Nothing changed.[/dim]")
        return 0

    watching = watcher.is_running()
    # Install exactly the commit shown above, even if main has moved on since.
    source = f"git+https://github.com/{REPO}.git@{target}"
    if subprocess.run([uv, "tool", "install", "--force", "--reinstall", source], check=False).returncode:  # noqa: S603
        console.print("  [red]Update failed. You still have the version you had.[/red]")
        return 1

    if watching:
        # The running watcher still has the old code loaded.
        watcher.stop_process()
        command = shutil.which("xerxes-tg") or "xerxes-tg"
        subprocess.run([command, "watcher", "start"], check=False, stdout=subprocess.DEVNULL)  # noqa: S603
    console.print("  [bright_green]✓[/bright_green] Updated. Your login, chats and settings are unchanged.")
    console.print("  [yellow]Restart your coding agents to use the new version.[/yellow]")
    return 0


__all__ = ["run_update"]
