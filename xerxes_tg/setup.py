# ruff: noqa: T201
"""Interactive setup wizard for xerxes-tg — with terminal animations."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import signal
import sys
import time
import tomllib
from collections.abc import Coroutine
from getpass import getpass
from importlib import import_module
from pathlib import Path
from typing import Any, TypeVar

from rich.align import Align
from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text
from telethon import TelegramClient  # type: ignore[import-untyped]
from telethon.errors import RPCError, SessionPasswordNeededError  # type: ignore[import-untyped]
from telethon.sessions import StringSession  # type: ignore[import-untyped]
from telethon.tl.types import User  # type: ignore[import-untyped]
from .telegram import CONFIG_DIR, CONFIG_ENV, create_client, replace_file  # noqa: F401 — CONFIG_DIR kept for external importers

console = Console()
_T = TypeVar("_T")

# Installed from Git because the package is not published on PyPI.
_PACKAGE_SOURCE = "git+https://github.com/xerxes-on/tgmcp.git@main"
_LAUNCH_CMD = f"set -a && . {CONFIG_ENV} && set +a && uvx --from {_PACKAGE_SOURCE} xerxes-tg run"


# ---------------------------------------------------------------------------
# Animations
# ---------------------------------------------------------------------------

SETUP_BANNER = r"""
  ╔═══════════════════════════════════════╗
  ║        xerxes-tg  ·  setup            ║
  ╚═══════════════════════════════════════╝
"""

COLORS_CYAN = ["00d4ff", "00b4d8", "0096c7", "0077b6", "023e8a"]
COLORS_GREEN = ["00ff87", "00e676", "00c853", "009624"]
COLORS_GOLD = ["ffd700", "ffb300", "ff8f00", "ff6f00"]
COLORS_PINK = ["ff6b9d", "c084fc", "818cf8", "6366f1"]

STEP_ART = {
    1: "  🔑",
    2: "  📱",
    3: "  🛡️ ",
    4: "  🤖",
}


def _play_effect(text: str, effect_name: str = "decrypt", colors: list[str] | None = None) -> None:
    """Play a TTE effect on the given text."""
    try:
        from terminaltexteffects.utils.graphics import Color

        module = import_module(f"terminaltexteffects.effects.effect_{effect_name}")
        # Adjust the effect's own config: building one directly leaves every
        # option we don't pass unset, which makes the effect crash.
        effect = getattr(module, effect_name.title())(text)
        cfg = effect.effect_config
        cfg.final_gradient_stops = tuple(Color(c) for c in (colors or COLORS_CYAN))
        cfg.final_gradient_steps = 8
        if effect_name == "decrypt":
            cfg.typing_speed = 4
            cfg.ciphertext_colors = tuple(Color(c) for c in (colors or COLORS_GREEN))
            # Decrypt runs for ~700 frames; at the default 60 fps that is 12 seconds.
            effect.terminal_config.frame_rate = 480
        else:
            effect.terminal_config.frame_rate = 120

        with effect.terminal_output() as terminal:
            for frame in effect:
                terminal.print(frame)
    except Exception:
        # Fallback if TTE fails (e.g. weird terminal)
        print(text)


def _step_header(step: int, total: int, title: str) -> None:
    """Render animated step header."""
    art = STEP_ART.get(step, "  ▸")
    bar_filled = "━" * step
    bar_empty = "╌" * (total - step)
    progress = f"[bold cyan]{bar_filled}[/bold cyan][dim]{bar_empty}[/dim]"

    console.print()
    console.rule(style="dim cyan")
    back = "   b = back" if step > 1 else ""
    console.print(f"  {progress}  [dim]step {step}/{total}{back}[/dim]")
    console.print(f"{art}  [bold bright_cyan]{title}[/bold bright_cyan]")
    console.print()


def _success_box(text: str) -> None:
    """Render a success panel with gradient style."""
    console.print()
    console.print(
        Panel(
            Align.center(Text(text, style="bold bright_green")),
            border_style="bright_green",
            padding=(0, 2),
        )
    )


def _typewriter(text: str, delay: float = 0.02) -> None:
    """Print text with typewriter effect."""
    for char in text:
        sys.stdout.write(char)
        sys.stdout.flush()
        time.sleep(delay)
    sys.stdout.write("\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Agent registry
# ---------------------------------------------------------------------------

class _Agent:
    name: str
    display: str
    icon: str = "⬡"
    servers_key: str = "mcpServers"

    def _load_servers(self) -> dict:
        return _read_json_config(self.global_path()).get(self.servers_key) or {}

    def connection(self) -> str | None:
        """Return "ok" or "outdated" if connected for all projects, else None."""
        try:
            entry = self._load_servers().get("xerxes-tg")
        except (OSError, ValueError, AttributeError):
            return None
        if entry is None:
            return None
        # Older setups wrote a launcher for a package that is not on PyPI.
        return "outdated" if "--from xerxes-tg xerxes-tg" in json.dumps(entry) else "ok"

    def global_path(self) -> Path:
        raise NotImplementedError

    def project_path(self, project_dir: Path) -> Path:
        raise NotImplementedError

    def write_config(self, path: Path) -> None:
        raise NotImplementedError

    def _ensure_parent(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)


def _read_json_config(path: Path) -> dict:
    """Load an agent's config, refusing files we could not write back intact."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"{path} is not plain JSON (comments?), left unchanged") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object, left unchanged")
    return data


def write_json_config(path: Path, data: dict) -> None:
    replace_file(path, json.dumps(data, indent=4) + "\n")


class _JsonAgent(_Agent):
    def _server_entry(self) -> dict:
        return {"command": "bash", "args": ["-c", _LAUNCH_CMD]}

    def write_config(self, path: Path) -> None:
        self._ensure_parent(path)
        data = _read_json_config(path)
        servers = data.setdefault(self.servers_key, {})
        servers.pop("mcp-telegram", None)  # drop legacy key
        servers["xerxes-tg"] = self._server_entry()
        write_json_config(path, data)


class ClaudeCode(_JsonAgent):
    name = "claude-code"
    display = "Claude Code"
    icon = "◈"
    def global_path(self) -> Path:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".mcp.json"


class Cursor(_JsonAgent):
    name = "cursor"
    display = "Cursor"
    icon = "⌁"
    def global_path(self) -> Path:
        return Path.home() / ".cursor" / "mcp.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".cursor" / "mcp.json"


class Windsurf(_JsonAgent):
    name = "windsurf"
    display = "Windsurf"
    icon = "◉"
    def global_path(self) -> Path:
        return Path.home() / ".codeium" / "windsurf" / "mcp_config.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".windsurf" / "mcp.json"


class VSCode(_JsonAgent):
    name = "vscode"
    display = "VS Code (Copilot)"
    icon = "⬢"
    servers_key = "servers"
    def _server_entry(self) -> dict:
        return {"type": "stdio", "command": "bash", "args": ["-c", _LAUNCH_CMD]}
    def global_path(self) -> Path:
        if platform.system() == "Darwin":
            return Path.home() / "Library/Application Support/Code/User/settings.json"
        return Path.home() / ".config/Code/User/settings.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".vscode" / "mcp.json"


class Zed(_Agent):
    name = "zed"
    display = "Zed"
    icon = "⚡"
    servers_key = "context_servers"
    def global_path(self) -> Path:
        if platform.system() == "Darwin":
            return Path.home() / "Library/Application Support/Zed/settings.json"
        return Path.home() / ".config/zed/settings.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".zed" / "settings.json"
    def write_config(self, path: Path) -> None:
        self._ensure_parent(path)
        data = _read_json_config(path)
        servers = data.setdefault("context_servers", {})
        servers.pop("mcp-telegram", None)  # drop legacy key
        servers["xerxes-tg"] = {
            "source": "custom",
            "command": "bash",
            "args": ["-c", _LAUNCH_CMD],
        }
        write_json_config(path, data)


class Amp(_JsonAgent):
    name = "amp"
    display = "Amp (Sourcegraph)"
    icon = "△"
    def global_path(self) -> Path:
        return Path.home() / ".amp" / "settings.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".amp" / "settings.json"


class CodexCLI(_Agent):
    name = "codex"
    display = "Codex CLI (OpenAI)"
    icon = "◆"
    def _load_servers(self) -> dict:
        return tomllib.loads(self.global_path().read_text()).get("mcp_servers") or {}
    def global_path(self) -> Path:
        return Path.home() / ".codex" / "config.toml"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".codex" / "config.toml"
    def write_config(self, path: Path) -> None:
        self._ensure_parent(path)
        lines = path.read_text().splitlines() if path.exists() else []

        # Remove existing xerxes-tg / mcp-telegram block (header + all following
        # key=value lines until next [header])
        legacy_headers = {
            '[mcp_servers."mcp-telegram"]',
            "[mcp_servers.mcp-telegram]",
            '[mcp_servers."xerxes-tg"]',
            "[mcp_servers.xerxes-tg]",
        }
        cleaned: list[str] = []
        skip = False
        for line in lines:
            stripped = line.strip()
            if stripped in legacy_headers:
                skip = True
                continue
            if skip:
                if stripped.startswith("["):
                    skip = False  # new section, stop skipping
                else:
                    continue
            cleaned.append(line)

        # Remove trailing blank lines
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()

        # Append new block
        cleaned.append("")
        cleaned.append('[mcp_servers."xerxes-tg"]')
        cleaned.append('command = "bash"')
        cleaned.append(f'args = ["-c", "{_LAUNCH_CMD}"]')
        cleaned.append("")

        path.write_text("\n".join(cleaned))


class GeminiCLI(_JsonAgent):
    name = "gemini"
    display = "Gemini CLI"
    icon = "✦"
    def global_path(self) -> Path:
        return Path.home() / ".gemini" / "settings.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".gemini" / "settings.json"


class OpenCode(_JsonAgent):
    name = "opencode"
    display = "OpenCode"
    icon = "⬟"
    servers_key = "mcp"
    def global_path(self) -> Path:
        return Path.home() / ".config" / "opencode" / "opencode.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / "opencode.json"


class RooCode(_JsonAgent):
    name = "roo-code"
    display = "Roo Code / Cline"
    icon = "◎"
    def global_path(self) -> Path:
        if platform.system() == "Darwin":
            base = Path.home() / "Library/Application Support/Code/User/globalStorage"
        else:
            base = Path.home() / ".config/Code/User/globalStorage"
        return base / "rooveterinaryinc.roo-cline" / "settings" / "mcp_settings.json"
    def project_path(self, project_dir: Path) -> Path:
        return project_dir / ".roo" / "mcp.json"


ALL_AGENTS: list[_Agent] = [
    ClaudeCode(), CodexCLI(), GeminiCLI(), Cursor(), VSCode(),
    Windsurf(), Zed(), Amp(), OpenCode(), RooCode(),
]


# ---------------------------------------------------------------------------
# Config file helpers
# ---------------------------------------------------------------------------

def _load_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not CONFIG_ENV.exists():
        return cfg
    for line in CONFIG_ENV.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip()
    return cfg


def _save_config(cfg: dict[str, str]) -> None:
    """Update the given settings, keeping every other line in the file as is."""
    CONFIG_ENV.parent.mkdir(parents=True, exist_ok=True)
    existing = CONFIG_ENV.read_text().splitlines() if CONFIG_ENV.exists() else []
    lines = [line for line in existing if line.partition("=")[0].strip() not in cfg]
    for k, v in cfg.items():
        # Quote values that contain spaces or special shell characters
        if v and (" " in v or "'" in v or '"' in v or "#" in v or ";" in v):
            # Use single quotes, escaping any existing single quotes
            escaped = v.replace("'", "'\\''")
            lines.append(f"{k}='{escaped}'")
        else:
            lines.append(f"{k}={v}")
    # Private because it holds API credentials. Never half-written, because
    # losing the access lists would mean unrestricted access.
    replace_file(CONFIG_ENV, "\n".join(lines) + "\n", private=True)


# ---------------------------------------------------------------------------
# Interactive helpers
# ---------------------------------------------------------------------------

class _Back(Exception):  # noqa: N818 — control flow, not an error
    """The user wants the previous question. Selectors attach what was ticked."""


def _input(prompt: str, default: str = "", *, back: bool = False) -> str:
    """Ask for text. With ``back``, answering "b" raises ``_Back``."""
    shown = f" [bright_cyan]{escape(f'[{default}]')}[/bright_cyan]" if default else ""
    console.print(f"  [dim]{escape(prompt)}[/dim]{shown} ", end="")
    value = input("").strip()
    if back and value.lower() == "b":
        raise _Back
    return value or default


def _choose(prompt: str, *keys: str) -> str:
    """Ask until the answer is one of ``keys`` ("" is Enter). "b" raises ``_Back``."""
    while True:
        answer = _input(prompt, back="b" in keys).lower()
        if answer in keys:
            return answer
        console.print("  [yellow]Please use one of the options above.[/yellow]")


def _confirm_save() -> bool:
    return _choose("Save these changes? (y = save, b = back, n = cancel, then Enter)", "y", "n", "b") == "y"


PAGE_SIZE = 20

# ---------------------------------------------------------------------------
# Raw keyboard input
# ---------------------------------------------------------------------------

def _readkey() -> str:
    """Read a single keypress. Returns 'up','down','left','right','space','enter','w','/','a','esc', or the char."""
    import tty
    import termios

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            ch2 = sys.stdin.read(1)
            if ch2 == "[":
                ch3 = sys.stdin.read(1)
                return {"A": "up", "B": "down", "C": "right", "D": "left"}.get(ch3, "")
            return "esc"
        if ch == " ":
            return "space"
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# ---------------------------------------------------------------------------
# Interactive multi-select (keyboard driven)
# ---------------------------------------------------------------------------

_CSI = "\033["
_HIDE_CURSOR = f"{_CSI}?25l"
_SHOW_CURSOR = f"{_CSI}?25h"
_SAVE_CURSOR = f"{_CSI}s"
_RESTORE_CURSOR = f"{_CSI}u"
_ERASE_BELOW = f"{_CSI}J"
_WRAP_OFF = f"{_CSI}?7l"
_WRAP_ON = f"{_CSI}?7h"


def _interactive_select(
    items: list[tuple[str, str]],  # (display_name, extra_info)
    noun: str,
    preselected: set[int] | None = None,  # indices (0-based)
    pre_write: set[int] | None = None,  # indices with write access
    allow_write: bool = False,  # show 'w' to toggle write
    allow_all: bool = True,  # show 'a' to pick everything
    required: bool = False,  # refuse an empty selection
    back: bool = False,  # show 'b', which raises _Back(selected, write_set)
    page_size: int = PAGE_SIZE,
) -> tuple[set[int], set[int] | None]:
    """
    Arrow-key driven multi-select.
    Returns (selected_indices, write_indices) — write_indices is None if allow_write=False.
    selected = all chats with ANY access (read or write).
    write_indices = subset of selected that also have write.
    Special returns: selected={-1} means 'all/unrestricted'.
    """
    selected: set[int] = set(preselected or set())
    write_set: set[int] = set(pre_write or set())
    cursor = 0
    page = 0
    search_query = ""
    search_mode = False
    total = len(items)

    def _view() -> list[int]:
        if not search_query:
            return list(range(total))
        q = search_query.lower()
        return [i for i in range(total) if q in items[i][0].lower()]

    last_lines = [0]
    notice = ""

    # Leave room for the selector's own header/help/search lines and the
    # instructions printed above it, so the list never scrolls them away.
    page_size = max(3, min(page_size, shutil.get_terminal_size().lines - 8))

    def _rewind() -> str:
        """Move to the start of the previous render and erase it."""
        # The cursor rests on the last rendered line, hence one line less.
        up = f"{_CSI}{last_lines[0] - 1}A" if last_lines[0] > 1 else ""
        return f"\r{up}{_ERASE_BELOW}"

    def _render(view_idx: list[int], extra_line: str = "") -> None:
        """Move up over previous render, erase, and redraw."""
        sys.stdout.write(_rewind())

        tp = max(1, (len(view_idx) + page_size - 1) // page_size)
        p = min(page, tp - 1)
        start = p * page_size
        page_items = view_idx[start : start + page_size]

        out: list[str] = []

        # Nav bar
        nav = f"  \033[2m◂\033[0m page {p + 1}/{tp} \033[2m▸\033[0m"
        if allow_write:
            r_only = len(selected - write_set)
            rw = len(selected & write_set)
            w_only = len(write_set - selected)
            total_sel = r_only + rw + w_only
            if total_sel:
                parts = []
                if r_only:
                    parts.append(f"\033[32m{r_only} read\033[0m")
                if rw:
                    parts.append(f"\033[38;2;0;200;255m{rw} read+write\033[0m")
                if w_only:
                    parts.append(f"\033[38;2;0;200;255m{w_only} write\033[0m")
                nav += "  │  " + "  ".join(parts)
            else:
                nav += f"  │  \033[2m0 selected\033[0m"
        elif selected:
            nav += f"  │  \033[32m{len(selected)} selected\033[0m"
        else:
            nav += f"  │  \033[2m0 selected\033[0m"
        nav += f"  │  \033[2m{len(view_idx)} total\033[0m"
        if search_query:
            nav += f"  │  \033[36m/{search_query}\033[0m"
        out.append(nav)
        out.append("")

        for vi_pos, idx in enumerate(page_items):
            global_pos = start + vi_pos
            is_cursor = global_pos == cursor
            name, extra = items[idx]

            has_read = idx in selected
            has_write = allow_write and idx in write_set
            if has_read and has_write:
                mark = "\033[1;32m●\033[0m\033[1;38;2;0;200;255m◆\033[0m"
                name_fmt = f"\033[38;2;0;200;255m{name}\033[0m"
            elif has_write:
                mark = " \033[1;38;2;0;200;255m◆\033[0m"
                name_fmt = f"\033[38;2;0;200;255m{name}\033[0m"
            elif has_read:
                mark = "\033[1;32m●\033[0m "
                name_fmt = f"\033[32m{name}\033[0m"
            else:
                mark = "\033[2m· \033[0m"
                name_fmt = f"\033[2m{name}\033[0m" if not is_cursor else name

            if is_cursor:
                pointer = "\033[1;36m▸\033[0m"
                # highlight row background
                bg = "\033[48;2;20;30;50m" if is_cursor else ""
                bg_end = "\033[0m" if is_cursor else ""
            else:
                pointer = " "
                bg = ""
                bg_end = ""

            row = f"{bg}  {pointer} {mark}  {name_fmt}"
            if extra:
                row += f"  \033[2m{extra}\033[0m"
            row += bg_end
            out.append(row)

        out.append("")

        # Help line
        help_parts = ["\033[36m↑↓\033[0;2m move"]
        help_parts.append("\033[0;36mspace\033[0;2m select")
        if allow_write:
            help_parts.append("\033[0;36mw\033[0;2m write")
        help_parts.append("\033[0;36m←→\033[0;2m page")
        help_parts.append("\033[0;36m/\033[0;2m search")
        if allow_all:
            help_parts.append("\033[0;36ma\033[0;2m all")
        if back:
            help_parts.append("\033[0;36mb\033[0;2m back")
        help_parts.append("\033[0;36m⏎\033[0;2m done\033[0m")
        out.append("  " + "  ".join(help_parts))

        if extra_line:
            out.append(extra_line)

        content = "\n".join(out)
        sys.stdout.write(content)
        sys.stdout.flush()
        last_lines[0] = len(out)

    # Hide cursor during selection; cut long names off instead of wrapping them,
    # since wrapped rows would break the line count used for redrawing.
    sys.stdout.write(_HIDE_CURSOR + _WRAP_OFF)
    sys.stdout.flush()

    try:
        while True:
            view_idx = _view()
            tp = max(1, (len(view_idx) + page_size - 1) // page_size)

            if search_mode:
                _render(view_idx, f"  \033[36m/\033[0m{search_query}\033[5m_\033[0m")
                key = _readkey()
                if key == "enter" or key == "esc":
                    search_mode = False
                elif key == "space":
                    search_query += " "
                elif len(key) == 1 and key.isprintable():
                    search_query += key
                elif key in ("\x7f", "\x08"):  # backspace
                    search_query = search_query[:-1]
                    if not search_query:
                        search_mode = False
                continue

            _render(view_idx, notice)
            notice = ""
            key = _readkey()

            if key == "up":
                if cursor > 0:
                    cursor -= 1
                    if cursor < page * page_size:
                        page = max(0, page - 1)
            elif key == "down":
                if cursor < len(view_idx) - 1:
                    cursor += 1
                    if cursor >= (page + 1) * page_size:
                        page = min(tp - 1, page + 1)
            elif key == "left":
                page = max(0, page - 1)
                cursor = page * page_size
            elif key == "right":
                page = min(tp - 1, page + 1)
                cursor = page * page_size
            elif key == "space":
                # Toggle read independently
                if view_idx:
                    idx = view_idx[cursor]
                    if idx in selected:
                        selected.discard(idx)
                    else:
                        selected.add(idx)
            elif key == "w" and allow_write:
                # Toggle write independently
                if view_idx:
                    idx = view_idx[cursor]
                    if idx in write_set:
                        write_set.discard(idx)
                    else:
                        write_set.add(idx)
            elif key == "b" and back:
                raise _Back(selected, write_set)
            elif key == "a" and allow_all:
                if allow_write:
                    _render(view_idx, f"  \033[33mAllow read and write in all {total} {noun}, plus any new ones? (y/n)\033[0m")
                    if _readkey().lower() != "y":
                        continue
                return ({-1}, None)
            elif key == "/":
                search_mode = True
                search_query = ""
                cursor = 0
                page = 0
            elif key == "enter":
                if required and not selected and not write_set:
                    or_all = ", or press a to allow all" if allow_all else ""
                    notice = f"  \033[33mSelect at least one of the {noun}{or_all}.\033[0m"
                    continue
                break
            elif key == "esc":
                if search_query:
                    search_query = ""
                    cursor = 0
                    page = 0
    finally:
        # Erase the selector and show cursor
        sys.stdout.write(_rewind() + _WRAP_ON + _SHOW_CURSOR)
        sys.stdout.flush()

    return (selected, write_set if allow_write else None)


# ---------------------------------------------------------------------------
# Chat selector (wraps _interactive_select)
# ---------------------------------------------------------------------------

def _select_chats(
    dialogs: list[tuple[int, str]],
    prev_read: list[int],
    prev_write: list[int],
    *,
    back: bool = False,
) -> tuple[list[int] | None, list[int] | None]:
    """
    Select read/write chats in one pass.
    space = toggle read, w = toggle write (write implies read).
    Returns (read_ids, write_ids) — None means unrestricted.
    """
    items = [(name, str(cid)) for cid, name in dialogs]
    pre_read_set = set()
    pre_write_set = set()
    for i, (cid, _) in enumerate(dialogs):
        if cid in prev_read or cid in prev_write:
            pre_read_set.add(i)
        if cid in prev_write:
            pre_write_set.add(i)

    def to_ids(selected: set[int], write: set[int] | None) -> tuple[list[int], list[int]]:
        return [dialogs[i][0] for i in sorted(selected)], [dialogs[i][0] for i in sorted(write or ())]

    try:
        selected, write_idx = _interactive_select(
            items,
            noun="chats",
            preselected=pre_read_set,
            pre_write=pre_write_set,
            allow_write=True,
            # An empty access list is saved as "unrestricted", so never
            # let an empty selection through by accident.
            required=True,
            back=back,
        )
    except _Back as e:
        raise _Back(*to_ids(*e.args)) from None

    if -1 in selected:
        return (None, None)
    # READ_CHATS = chats with read access (● or ●◆)
    # WRITE_CHATS = chats with write access (◆ or ●◆)
    return to_ids(selected, write_idx)


# ---------------------------------------------------------------------------
# Agent selector (wraps _interactive_select)
# ---------------------------------------------------------------------------

def _select_agents(preselected: list[_Agent] | None = None, *, back: bool = False) -> list[_Agent]:
    items = [(a.display, str(a.global_path())) for a in ALL_AGENTS]
    ticked = {ALL_AGENTS.index(a) for a in preselected or []}
    try:
        selected, _ = _interactive_select(items, noun="agents", preselected=ticked, back=back)
    except _Back as e:
        raise _Back([ALL_AGENTS[i] for i in sorted(e.args[0])]) from None
    if -1 in selected:
        return list(ALL_AGENTS)
    return [ALL_AGENTS[i] for i in sorted(selected)]


def _select_project_dirs(*, back: bool = False) -> list[Path]:
    console.print()
    console.print("  [dim]Enter absolute paths separated by commas.[/dim]")
    console.print()
    raw = _input("project dirs ▸", back=back)
    if not raw:
        return []
    dirs: list[Path] = []
    for part in raw.split(","):
        p = Path(part.strip()).expanduser().resolve()
        if p.is_dir():
            dirs.append(p)
            console.print(f"  [bright_green]  + {p}[/bright_green]")
        else:
            console.print(f"  [yellow]  ✗ {part.strip()} (not found)[/yellow]")
    return dirs


async def _fetch_dialogs(client: TelegramClient) -> list[tuple[int, str]]:
    dialogs: list[tuple[int, str]] = []
    async for d in client.iter_dialogs():
        # Names come from other people: drop characters that could control the terminal.
        name = "".join(c for c in d.name or "" if c.isprintable()).strip()
        dialogs.append((d.id, name or f"(unnamed {d.id})"))
    return dialogs


def _parse_aliases_str(raw: str) -> dict[str, int]:
    aliases: dict[str, int] = {}
    if not raw or not raw.strip():
        return aliases
    for pair in raw.split(","):
        pair = pair.strip()
        if ":" in pair:
            name, _, cid = pair.partition(":")
            name = name.strip().lower()
            if name and cid.strip().lstrip("-").isdigit():
                aliases[name] = int(cid.strip())
    return aliases


def _parse_ids(raw: str) -> list[int]:
    if not raw or not raw.strip():
        return []
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


async def _load_dialogs(client: TelegramClient) -> list[tuple[int, str]]:
    """Connect just long enough to fetch the chats."""
    with console.status("  [cyan]fetching chats...[/cyan]", spinner="dots"):
        await client.connect()
        try:
            dialogs = await _fetch_dialogs(client)
        finally:
            await client.disconnect()
    console.print(f"  [bright_green]✓[/bright_green] found [bold]{len(dialogs)}[/bold] chats")
    return dialogs


def _pick_chats(
    dialogs: list[tuple[int, str]], read_ids: list[int], write_ids: list[int], *, back: bool = False,
) -> tuple[list[int] | None, list[int] | None]:
    console.print()
    console.print("  [bright_cyan]space[/bright_cyan] = toggle read    [bright_cyan]w[/bright_cyan] = toggle write    [bright_cyan]a[/bright_cyan] = all    [bright_cyan]enter[/bright_cyan] = done")
    console.print("  [green]●[/green] read    [green]●[/green][bright_cyan]◆[/bright_cyan] read+write    [bright_cyan]◆[/bright_cyan] write    [dim]· none[/dim]")
    return _select_chats(dialogs, read_ids, write_ids, back=back)


def _access_settings(read_ids: list[int] | None, write_ids: list[int] | None) -> dict[str, str]:
    return {
        "TELEGRAM_READ_CHATS": ",".join(map(str, read_ids or [])),
        "TELEGRAM_WRITE_CHATS": ",".join(map(str, write_ids or [])),
    }


def _print_access(read_ids: list[int] | None, write_ids: list[int] | None) -> None:
    if read_ids is None and write_ids is None:
        console.print("  [yellow]ACL: unrestricted[/yellow]")
    else:
        r_count = len(read_ids) if read_ids is not None else "all"
        w_count = len(write_ids) if write_ids is not None else "all"
        console.print(f"  [cyan]read:[/cyan] {r_count}  [cyan]write:[/cyan] {w_count}")


# ---------------------------------------------------------------------------
# Main wizard
# ---------------------------------------------------------------------------

def _write_agent_configs(
    agents: list[_Agent], project_dirs: list[Path] | None,
) -> list[tuple[str, str, bool]]:
    """Connect agents for all projects, or only ``project_dirs``. Returns (agent, path or error, ok)."""
    results: list[tuple[str, str, bool]] = []
    for agent in agents:
        paths = [agent.global_path()] if project_dirs is None else [agent.project_path(d) for d in project_dirs]
        for path in paths:
            try:
                agent.write_config(path)
                results.append((agent.display, str(path), True))
            except Exception as e:  # noqa: BLE001 — one broken agent must not stop the others
                results.append((agent.display, str(e), False))
    return results


def _print_agent_results(results: list[tuple[str, str, bool]]) -> None:
    table = Table(
        show_header=True,
        header_style="bold bright_cyan",
        border_style="dim cyan",
        padding=(0, 1),
        show_edge=False,
    )
    table.add_column("", width=2)
    table.add_column("Agent", min_width=20)
    table.add_column("Path", style="dim")
    for agent_name, path_str, ok in results:
        icon = "[bright_green]✓[/bright_green]" if ok else "[red]✗[/red]"
        table.add_row(icon, agent_name, escape(path_str))
    console.print(table)


def _account_name(me: object) -> str:
    return (isinstance(me, User) and (me.first_name or me.username)) or "User"


class _Wizard:
    """Setup as a list of screens. Answers live here until the review saves them.

    A screen raises ``_Back`` to return to the previous one, and returns False
    when it has nothing to ask.
    """

    STEPS = 6

    def __init__(self, existing: dict[str, str]) -> None:
        self.existing = existing
        self.api_id = existing.get("TELEGRAM_API_ID", "")
        self.api_hash = existing.get("TELEGRAM_API_HASH", "")
        self.client: TelegramClient | None = None
        self.account = ""
        self.dialogs: list[tuple[int, str]] = []
        self.read_ids: list[int] | None = _parse_ids(existing.get("TELEGRAM_READ_CHATS", ""))
        self.write_ids: list[int] | None = _parse_ids(existing.get("TELEGRAM_WRITE_CHATS", ""))
        self.aliases = _parse_aliases_str(existing.get("TELEGRAM_ALIASES", ""))
        self.connections = {a.name: a.connection() for a in ALL_AGENTS}
        self.agents = [a for a in ALL_AGENTS if self.connections[a.name]]
        self.project_dirs: list[Path] | None = None  # None = all projects
        self.auto = self._load_auto_config()
        self.auto_on = bool(self.auto and self.auto.chats)
        self.watched = {c.id: c.tone for c in self.auto.chats} if self.auto else {}
        self.services = list(self.auto.owned_services) if self.auto else []
        self.anthropic_key = ""
        self.new_login = False
        self.going_back = False
        self.confirmed = False

    @staticmethod
    def _load_auto_config():  # noqa: ANN205
        import yaml

        from .agent.config import AgentConfig

        try:
            return AgentConfig.load()
        except (ValueError, yaml.YAMLError):
            return None  # unreadable: leave the file alone

    async def run(self) -> None:
        screens = [
            self.credentials, self.login,
            self.chats, self.chat_names,
            self.apps, self.app_scope,
            self.auto_switch, self.auto_chats, self.auto_tones, self.auto_services, self.auto_key,
            self.review,
        ]
        index = 0
        while index < len(screens):
            try:
                if await screens[index]() is not False:
                    self.going_back = False
            except _Back:
                self.going_back = True
            index = max(0, index + (-1 if self.going_back else 1))

    # ── Step 1: API credentials ──────────────────────────────────────────
    async def credentials(self) -> None:
        _step_header(1, self.STEPS, "Telegram API credentials")
        if self.api_id and self.api_hash:
            console.print(f"  [bright_green]✓[/bright_green] saved (API ID {self.api_id})")
            if _choose("Enter = continue, e = edit", "", "e") == "":
                return
        console.print("  [dim]Get yours at[/dim] [link=https://my.telegram.org/apps]https://my.telegram.org/apps[/link]")
        console.print()

        keep = " (Enter keeps the current one)" if self.api_hash else ""
        while True:
            api_id = _input("API ID", self.api_id, back=True)
            api_hash = _input(f"API Hash{keep}", back=True) or self.api_hash
            if api_id.isdigit() and api_hash:
                break
            console.print("  [yellow]The API ID must be a number, and the hash is required.[/yellow]")
        if (api_id, api_hash) != (self.api_id, self.api_hash):
            self.api_id, self.api_hash = api_id, api_hash
            self.account, self.dialogs = "", []

    # ── Step 2: Login ────────────────────────────────────────────────────
    async def login(self) -> None:
        from . import session as _session

        _step_header(2, self.STEPS, "Telegram login")
        if not self.account:
            client = TelegramClient(_session.load_session(), self.api_id, self.api_hash)
            await client.connect()
            try:
                if await client.is_user_authorized():
                    _session.save_session(client)
                    self.client, self.account = client, _account_name(await client.get_me())
            finally:
                await client.disconnect()

        while True:
            if self.account:
                console.print(f"  [bright_green]✓[/bright_green] logged in as [bold]{escape(self.account)}[/bold]")
                if _choose("Enter = continue, e = use another account, b + Enter = back", "", "e", "b") == "":
                    return
            try:
                await self._log_in()
                return
            except _Back:
                if not self.account:
                    raise  # nothing to fall back to: previous step

    async def _log_in(self) -> None:
        """Log in with a fresh session. The saved one is replaced only on success."""
        from . import session as _session

        client = TelegramClient(StringSession(), self.api_id, self.api_hash)
        await client.connect()
        try:
            while not await self._try_sign_in(client):
                pass
            _session.save_session(client)
            if self.account:
                console.print("  [dim]The old login stays listed in Telegram under Settings → Devices.[/dim]")
            self.client, self.account = client, _account_name(await client.get_me())
            self.dialogs = []
            self.new_login = True
            console.print(f"  [bright_green]✓[/bright_green] logged in as [bold]{escape(self.account)}[/bold]")
        finally:
            await client.disconnect()

    @staticmethod
    async def _try_sign_in(client: TelegramClient) -> bool:
        phone = _input("Phone number (with country code)", back=True)
        if not re.search(r"\d", phone):
            return False
        try:
            with console.status("  [cyan]sending code...[/cyan]", spinner="dots"):
                sent = await client.send_code_request(phone)
            code = ""
            while not code:
                code = _input("Login code from Telegram (b = change number)")
            if code.lower() == "b":
                return False
            try:
                with console.status("  [cyan]verifying...[/cyan]", spinner="dots"):
                    await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                password = getpass("  2FA password (Enter alone = start over): ")
                if not password:
                    return False
                with console.status("  [cyan]verifying 2FA...[/cyan]", spinner="dots"):
                    await client.sign_in(password=password)
        except RPCError as e:
            console.print(f"  [red]{escape(str(e))}[/red]")
            return False
        return True

    # ── Step 3: Chat access ──────────────────────────────────────────────
    async def chats(self) -> None:
        _step_header(3, self.STEPS, "Chat access control")
        console.print("  [dim]Choose which chats the MCP server can read/write.[/dim]")
        if not self.dialogs:
            self.dialogs = await _load_dialogs(self.client)
        try:
            self.read_ids, self.write_ids = _pick_chats(
                self.dialogs, self.read_ids or [], self.write_ids or [], back=True,
            )
        except _Back as e:
            self.read_ids, self.write_ids = e.args
            raise

    async def chat_names(self) -> bool:
        ids = sorted({*(self.read_ids or []), *(self.write_ids or [])})
        if not ids or self.going_back:  # going back from the apps leads to the chat list
            return False
        console.print()
        console.print("  [bold bright_cyan]Name your chats[/bold bright_cyan] [dim](aliases let agents use names instead of IDs)[/dim]")
        console.print("  [dim]Press Enter to keep the current name or skip. To go back to the list, type b and press Enter.[/dim]")
        console.print()
        names = dict(self.dialogs)
        for cid in ids:
            current = next((a for a, aid in self.aliases.items() if aid == cid), "")
            answer = _input(f"  {names.get(cid, cid)}", current, back=True)
            if answer == current:
                continue
            # Saved as "name:id,name:id", so keep only characters that survive that.
            alias = re.sub(r"[^\w-]+", "-", answer.lower()).strip("-")
            if alias:
                # Names for chats that weren't re-selected stay intact.
                self.aliases = {a: c for a, c in self.aliases.items() if c != cid}
                self.aliases[alias] = cid
        return True

    # ── Step 4: Connected apps ───────────────────────────────────────────
    async def apps(self) -> None:
        _step_header(4, self.STEPS, "Coding agent integration")
        console.print("  [dim]Select which agents should get xerxes-tg access. Untick one to disconnect it.[/dim]")
        console.print()
        try:
            self.agents = _select_agents(self.agents, back=True)
        except _Back as e:
            self.agents = e.args[0]
            raise

    def _new_agents(self) -> list[_Agent]:
        return [a for a in self.agents if not self.connections[a.name]]

    async def app_scope(self) -> bool:
        new = self._new_agents()
        if not new:
            return False
        console.print(f"  Connect {', '.join(a.display for a in new)} in:", highlight=False)
        self.project_dirs = None
        if _choose("Enter = all projects, p = only some projects, b + Enter = back", "", "p", "b") == "p":
            while not self.project_dirs:
                self.project_dirs = _select_project_dirs(back=True)
        return True

    # ── Step 5: Autonomous agent ─────────────────────────────────────────
    async def auto_switch(self) -> None:
        _step_header(5, self.STEPS, "Autonomous agent")
        console.print("  [dim]Reads the chats you choose and replies in them by itself.[/dim]")
        if self.auto is None:
            console.print("  [yellow]agent.yaml can't be read, so it will be left as it is.[/yellow]")
            _choose("Enter = continue, b + Enter = back", "", "b")
            return
        state = "on" if self.auto_on else "off"
        answer = _choose(f"Turn it on? (y/n, Enter = keep it {state}, b + Enter = back)", "y", "n", "", "b")
        self.auto_on = answer == "y" or (answer == "" and self.auto_on)

    async def auto_chats(self) -> bool:
        if not self.auto_on:
            return False
        console.print()
        console.print("  [bold bright_cyan]Which chats should the agent watch?[/bold bright_cyan]")
        console.print()

        def tones(selected: set[int]) -> dict[int, str]:
            ids = [self.dialogs[i][0] for i in sorted(selected)]
            # Auto-guess tone: groups → professional, DMs → friendly
            return {cid: self.watched.get(cid, "professional" if cid < 0 else "friendly") for cid in ids}

        try:
            selected, _ = _interactive_select(
                [(name, "group" if cid < 0 else "dm") for cid, name in self.dialogs],
                "chats",
                preselected={i for i, (cid, _) in enumerate(self.dialogs) if cid in self.watched},
                allow_all=False,
                required=True,
                back=True,
            )
        except _Back as e:
            self.watched = tones(e.args[0])
            raise
        self.watched = tones(selected)
        return True

    async def auto_tones(self) -> bool:
        if not self.auto_on:
            return False
        names = dict(self.dialogs)
        for cid, tone in self.watched.items():
            while True:
                answer = _input(f"Tone for '{names[cid]}' (professional/friendly)", tone, back=True).lower()
                if answer in ("professional", "friendly"):
                    break
            self.watched[cid] = answer
        return True

    async def auto_services(self) -> bool:
        if not self.auto_on:
            return False
        console.print()
        console.print("  [bold bright_cyan]Keywords[/bold bright_cyan] [dim](your projects or topics, separated by commas)[/dim]")
        console.print("  [dim]In groups, the agent also looks at messages that mention one of these.[/dim]")
        enter = "keep these, - = none" if self.services else "none"
        raw = _input(f"Keywords (Enter = {enter}, b + Enter = back)", ",".join(self.services), back=True)
        self.services = [] if raw == "-" else [s.strip() for s in raw.split(",") if s.strip()]
        return True

    async def auto_key(self) -> bool:
        if not self.auto_on:
            return False
        from .agent.daemon import _resolve_anthropic_key

        saved = self.anthropic_key or _resolve_anthropic_key()
        console.print("  [dim]Anthropic API key, from[/dim] https://console.anthropic.com")
        enter = "keep the saved one" if saved else "add it later"
        answer = getpass(f"  API key, hidden as you type (Enter = {enter}, b + Enter = back): ").strip()
        if answer.lower() == "b":
            raise _Back
        self.anthropic_key = answer or self.anthropic_key
        return True

    # ── Step 6: Review ───────────────────────────────────────────────────
    def _auto_chats_config(self) -> list[dict]:
        if not self.auto_on:
            return []
        return [
            {"id": cid, "type": "group" if cid < 0 else "dm", "tone": tone}
            for cid, tone in self.watched.items()
        ]

    def _auto_changed(self) -> bool:
        if self.auto is None:
            return False
        chats = [c.model_dump() for c in self.auto.chats]
        by_id = lambda c: c["id"]  # noqa: E731
        return sorted(chats, key=by_id) != sorted(self._auto_chats_config(), key=by_id) or (
            self.auto_on and self.services != self.auto.owned_services
        )

    def _changes(self) -> list[str]:
        lines = []
        saved = self.existing
        if (self.api_id, self.api_hash) != (saved.get("TELEGRAM_API_ID"), saved.get("TELEGRAM_API_HASH")):
            lines.append("[cyan]Change:[/cyan] Telegram API details")
        lines += _access_changes(self.dialogs, saved, self.read_ids, self.write_ids)
        if self.aliases != _parse_aliases_str(saved.get("TELEGRAM_ALIASES", "")):
            lines.append(f"[cyan]Chat names:[/cyan] {escape(', '.join(self.aliases))}")

        where = "" if self.project_dirs is None else f" (only in {', '.join(map(str, self.project_dirs))})"
        for agent in ALL_AGENTS:
            connection = self.connections[agent.name]
            if agent not in self.agents:
                if connection:
                    lines.append(f"[red]Disconnect:[/red] {agent.display}")
            elif not connection:
                lines.append(f"[green]Connect:[/green] {agent.display}{escape(where)}")
            elif connection == "outdated":
                lines.append(f"[cyan]Repair:[/cyan] {agent.display}")

        if self._auto_changed():
            if self.auto_on:
                names = dict(self.dialogs)
                watched = escape(", ".join(names[cid] for cid in self.watched))
                lines.append(f"[yellow]Autonomous agent:[/yellow] replies by itself in {watched}")
            else:
                lines.append("[yellow]Autonomous agent:[/yellow] off")
        if self.anthropic_key:
            lines.append("[cyan]Change:[/cyan] Anthropic API key")
        return lines

    async def review(self) -> None:
        _step_header(6, self.STEPS, "Review")
        changes = self._changes()
        if not changes:
            console.print("  [dim]No changes.[/dim]")
            _choose("Enter = finish, b + Enter = back", "", "b")
            return
        for line in changes:
            console.print(f"  {line}", highlight=False)
        console.print()
        self.confirmed = _confirm_save()
        if not self.confirmed:
            kept = " Your new Telegram login was kept." if self.new_login else ""
            console.print(f"  [yellow]Cancelled. Your settings were not changed.{kept}[/yellow]")

    def save(self) -> None:
        settings = {
            "TELEGRAM_API_ID": self.api_id,
            "TELEGRAM_API_HASH": self.api_hash,
            **_access_settings(self.read_ids, self.write_ids),
            "TELEGRAM_ALIASES": ",".join(f"{name}:{cid}" for name, cid in self.aliases.items()),
        }
        if self.anthropic_key:
            settings["ANTHROPIC_API_KEY"] = self.anthropic_key
        _save_config(settings)
        console.print()
        console.print(f"  [bright_green]✓[/bright_green] config saved to [dim]{CONFIG_ENV}[/dim]")
        _print_access(self.read_ids, self.write_ids)

        self._save_agents()
        if self._auto_changed():
            self._save_auto()

    def _save_agents(self) -> None:
        from .uninstall import _clean_agent

        results = _write_agent_configs(self._new_agents(), self.project_dirs)
        results += _write_agent_configs(
            [a for a in self.agents if self.connections[a.name] == "outdated"], None,
        )
        for agent in ALL_AGENTS:
            if self.connections[agent.name] and agent not in self.agents:
                for path, removed in _clean_agent(agent):
                    results.append((f"{agent.display} (disconnected)", str(path), removed))
        if results:
            console.print()
            _print_agent_results(results)

    def _save_auto(self) -> None:
        import yaml

        from .agent.config import AGENT_YAML

        data = self.auto.model_dump() | {"chats": self._auto_chats_config()}
        if self.auto_on:
            data["owned_services"] = self.services
        AGENT_YAML.parent.mkdir(parents=True, exist_ok=True)
        replace_file(AGENT_YAML, yaml.safe_dump(data, sort_keys=False, default_flow_style=False))
        console.print()
        console.print(f"  [bright_green]✓[/bright_green] agent config saved to [dim]{AGENT_YAML}[/dim]")
        if self.auto_on:
            console.print("  [dim]Start the agent with:[/dim]  [bold]xerxes-tg agent start[/bold]")
        else:
            console.print("  [dim]If it is running, stop it with:[/dim]  [bold]xerxes-tg agent stop[/bold]")


async def _run_setup() -> None:
    _play_effect(SETUP_BANNER.strip("\n"), "decrypt", COLORS_CYAN)
    time.sleep(0.2)

    wizard = _Wizard(_load_config())
    await wizard.run()
    if wizard.confirmed:
        wizard.save()
        _finish_animation()


def _finish_animation() -> None:
    """Play the completion animation."""
    console.print()

    done_text = """
  ┌──────────────────────────────────────┐
  │                                      │
  │     ✓  setup complete                │
  │                                      │
  │     restart your coding agents       │
  │     to pick up changes               │
  │                                      │
  └──────────────────────────────────────┘
"""
    _play_effect(done_text.strip("\n"), "wipe", COLORS_GREEN)

    console.print()
    console.print(f"  [dim]config:[/dim]  {CONFIG_ENV}")
    console.print()


def _in_terminal() -> bool:
    """Access is the user's call, so don't let an agent drive it from a script."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        return True
    console.print("  [yellow]Run this yourself in a terminal. Nothing changed.[/yellow]")
    return False


def _run_interactive(main: Coroutine[Any, Any, _T]) -> _T:
    async def run() -> _T:
        # asyncio holds back the first Ctrl+C while a prompt waits for an answer,
        # so setup would carry on. Make it stop right away instead.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        return await main

    return asyncio.run(run())


def run_setup() -> None:
    if not _in_terminal():
        raise SystemExit(1)
    _run_interactive(_run_setup())


def _access_changes(
    dialogs: list[tuple[int, str]],
    existing: dict[str, str],
    read_ids: list[int] | None,
    write_ids: list[int] | None,
) -> list[str]:
    """Describe how the new selection differs from the saved one."""

    def levels(read: list[int], write: list[int]) -> dict[int, str]:
        # Write access implies read access.
        return {**dict.fromkeys(read, "read"), **dict.fromkeys(write, "read + write")}

    old = levels(
        _parse_ids(existing.get("TELEGRAM_READ_CHATS", "")),
        _parse_ids(existing.get("TELEGRAM_WRITE_CHATS", "")),
    )
    new = levels(read_ids or [], write_ids or [])
    first_time = not existing.get("TELEGRAM_API_ID")
    if not new:
        if not old and not first_time:
            return []
        return ["[yellow]Allow:[/yellow] read + write in ALL chats, plus any new ones"]

    lines = [] if old or first_time else ["[red]Remove:[/red] every chat except the ones below"]
    names = dict(dialogs)
    for cid in dict.fromkeys([*new, *old]):
        if old.get(cid) == new.get(cid):
            continue
        name = escape(names.get(cid, f"{cid} (no longer in your chats)"))
        if cid not in new:
            lines.append(f"[red]Remove:[/red] {name}")
        elif cid not in old:
            lines.append(f"[green]Add:[/green] {name} ({new[cid]})")
        else:
            lines.append(f"[cyan]Change:[/cyan] {name} ({old[cid]} → {new[cid]})")
    return lines


async def _run_chats() -> int:
    console.print()
    console.print("[bold bright_cyan]xerxes-tg chats[/bold bright_cyan]  [dim](chat access)[/dim]")
    console.print("  [dim]Choose which chats the MCP server can read/write.[/dim]")

    if not _in_terminal():
        return 1

    existing = _load_config()
    if not existing.get("TELEGRAM_API_ID") or not existing.get("TELEGRAM_API_HASH"):
        console.print("  [yellow]Not set up yet. Run[/yellow] [bold]xerxes-tg setup[/bold] [yellow]first.[/yellow]")
        return 1

    client = create_client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        console.print("  [yellow]Not logged in. Run[/yellow] [bold]xerxes-tg setup[/bold] [yellow]first.[/yellow]")
        return 1

    if not existing.get("TELEGRAM_READ_CHATS") and not existing.get("TELEGRAM_WRITE_CHATS"):
        console.print("  [yellow]No chat list is saved, so agents can currently use ALL your chats.[/yellow]")

    dialogs = await _load_dialogs(client)
    read_ids: list[int] | None = _parse_ids(existing.get("TELEGRAM_READ_CHATS", ""))
    write_ids: list[int] | None = _parse_ids(existing.get("TELEGRAM_WRITE_CHATS", ""))
    while True:
        read_ids, write_ids = _pick_chats(dialogs, read_ids or [], write_ids or [])
        console.print()
        changes = _access_changes(dialogs, existing, read_ids, write_ids)
        if not changes:
            console.print("  [dim]No changes.[/dim]")
            return 0
        for line in changes:
            console.print(f"  {line}", highlight=False)
        console.print()
        try:
            if _confirm_save():
                break
        except _Back:
            continue
        console.print("  [yellow]Cancelled. Nothing changed.[/yellow]")
        return 0
    _save_config(_access_settings(read_ids, write_ids))

    console.print("  [bright_green]✓[/bright_green] chat access saved")
    _print_access(read_ids, write_ids)
    console.print("  [yellow]Restart your coding agents now: until then they keep the old access.[/yellow]")
    return 0


def run_chats() -> int:
    """Edit which chats agents can read/write, without the rest of setup."""
    return _run_interactive(_run_chats())


def run_install_agents() -> int:
    """Interactive agent (re)selection — can be run any time post-setup."""
    console.print()
    console.print("[bold bright_cyan]xerxes-tg install[/bold bright_cyan]  [dim](coding agent integration)[/dim]")
    console.print("  [dim]Select which agents should get xerxes-tg access.[/dim]")
    console.print()

    agents = _select_agents()
    if not agents:
        console.print("  [yellow]No agents selected. Nothing changed.[/yellow]")
        return 0

    console.print()
    install_global = _input("Install globally? (y/n)", "y").lower() == "y"

    project_dirs: list[Path] = []
    if not install_global:
        console.print()
        console.print("  [bold bright_cyan]Project directories[/bold bright_cyan] [dim](adds project-scoped config)[/dim]")
        project_dirs = _select_project_dirs()

    console.print()
    results = _write_agent_configs(agents, None if install_global else project_dirs)
    _print_agent_results(results)
    console.print()
    console.print("  [dim]restart your coding agents to pick up changes.[/dim]")
    return 0 if all(ok for _, _, ok in results) else 1
