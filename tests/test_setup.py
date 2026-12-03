from __future__ import annotations

import asyncio
import io
import json
import os
import re
import signal
import tempfile
import time
import unittest
from contextlib import nullcontext, redirect_stdout
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types
from telethon.errors import PhoneCodeInvalidError, PhoneNumberInvalidError, SessionPasswordNeededError
from terminaltexteffects.engine.terminal import Terminal

from xerxes_tg.agent import config as agent_config

# The package attribute `setup` is the CLI command, so import the module by name.
setup = import_module("xerxes_tg.setup")

_ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|[78])")


class BannerTests(unittest.TestCase):
    def _play(self, play) -> str:
        """Run an animation and return its last frame without colors."""
        frames: list[str] = []
        with (
            patch.object(Terminal, "print", lambda _self, frame: frames.append(frame)),
            redirect_stdout(io.StringIO()),
        ):
            play()
        self.assertTrue(frames, "animation fell back to plain text")
        return _ANSI.sub("", frames[-1])

    def _assert_box_aligned(self, frame: str) -> None:
        lines = [line.rstrip() for line in frame.splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 3)
        self.assertEqual(len({len(line) - len(line.lstrip()) for line in lines}), 1)
        self.assertEqual(len({len(line) for line in lines}), 1)

    def test_setup_banner_animates_with_aligned_borders(self) -> None:
        async def stop_after_banner() -> None:
            with patch.object(setup.time, "sleep"), patch.object(
                setup, "_load_config", side_effect=KeyboardInterrupt,
            ):
                await setup._run_setup()

        def play() -> None:
            # Drive the coroutine by hand: it stops before its first await.
            with self.assertRaises(KeyboardInterrupt):
                stop_after_banner().send(None)

        self._assert_box_aligned(self._play(play))

    def test_finish_banner_animates_with_aligned_borders(self) -> None:
        self._assert_box_aligned(self._play(setup._finish_animation))


def _screen(output: str, height: int, width: int) -> list[str]:
    """Replay terminal output and return the visible lines."""
    rows = [""]
    row = col = 0
    wrap = True
    for params, command, char in re.findall(r"\x1b\[([0-9;?]*)([A-Za-z])|([^\x1b])", output):
        if command == "A":
            top = max(0, len(rows) - height)
            row = max(top, row - int(params or 1))
        elif command == "J":
            rows[row:] = [rows[row][:col]]
        elif params == "?7" and command in "lh":
            wrap = command == "h"
        elif char == "\r":
            col = 0
        elif char:
            if char == "\n" or (col == width and wrap):
                row, col = row + 1, 0
                if row == len(rows):
                    rows.append("")
            if char != "\n":
                col = min(col, width - 1)
                rows[row] = rows[row][:col].ljust(col) + char + rows[row][col + 1 :]
                col += 1
    return rows[-height:]


class SelectorTests(unittest.TestCase):
    def _screens(self, keys: list[str], height: int) -> list[list[str]]:
        """Return the screen as seen before each keypress, then after finishing."""
        out = io.StringIO()
        out.write("\n" * height + "INSTRUCTIONS\n")
        screens = []
        pending = iter([*keys, "enter"])

        def readkey() -> str:
            screens.append(_screen(out.getvalue(), height, 80))
            return next(pending)

        items = [(f"chat {i} " + "long name " * (i % 12), str(i)) for i in range(100)]
        with (
            patch.object(setup, "_readkey", readkey),
            patch("shutil.get_terminal_size", return_value=os.terminal_size((80, height))),
            redirect_stdout(out),
        ):
            setup._interactive_select(items, noun="chats")
        screens.append(_screen(out.getvalue(), height, 80))
        return screens

    def test_list_stays_in_place_while_navigating(self) -> None:
        keys = ["down"] * 30 + ["up"] * 10 + ["right", "left", "space", "/", "4", "enter", "esc", "down"]
        for height in (54, 24):
            with self.subTest(height=height):
                for screen in self._screens(keys, height):
                    self.assertEqual(screen.count("INSTRUCTIONS"), 1)
                    below = screen[screen.index("INSTRUCTIONS") + 1 :]
                    if any(below):
                        self.assertIn("page", below[0])
                        self.assertEqual(sum("page" in line and "│" in line for line in screen), 1)

    def _select_access(self, keys: list[str]) -> tuple[tuple, str]:
        out = io.StringIO()
        with patch.object(setup, "_readkey", side_effect=keys), redirect_stdout(out):
            result = setup._select_chats([(10, "one"), (20, "two")], [], [])
        return result, out.getvalue()

    def test_enter_without_selected_chats_does_not_grant_access(self) -> None:
        result, output = self._select_access(["enter", "enter", "space", "enter"])
        self.assertEqual(result, ([10], []))
        self.assertIn("Select at least one", output)

    def test_write_only_selection_is_accepted(self) -> None:
        self.assertEqual(self._select_access(["w", "enter"])[0], ([], [10]))

    def test_allow_all_needs_confirmation(self) -> None:
        self.assertEqual(self._select_access(["a", "y"])[0], (None, None))
        self.assertEqual(self._select_access(["a", "n", "space", "enter"])[0], ([10], []))
        self.assertEqual(self._select_access(["a", "enter", "space", "enter"])[0], ([10], []))

    def test_agent_selection_may_be_empty(self) -> None:
        with patch.object(setup, "_readkey", side_effect=["enter"]), redirect_stdout(io.StringIO()):
            self.assertEqual(setup._select_agents(), [])


class AgentConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_claude_code_uses_the_files_it_reads(self) -> None:
        agent = setup.ClaudeCode()
        with patch.dict(os.environ), patch.object(Path, "home", return_value=self.dir):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(agent.global_path(), self.dir / ".claude.json")
            os.environ["CLAUDE_CONFIG_DIR"] = "/custom"
            self.assertEqual(agent.global_path(), Path("/custom/.claude.json"))
        self.assertEqual(agent.project_path(self.dir), self.dir / ".mcp.json")

    def test_existing_settings_mode_and_symlink_are_kept(self) -> None:
        real = self.dir / "real.json"
        real.write_text(json.dumps({"projects": {"é": 1}, "mcpServers": {"other": {}}}))
        real.chmod(0o600)
        link = self.dir / ".claude.json"
        link.symlink_to(real)
        setup.ClaudeCode().write_config(link)
        data = json.loads(real.read_text())
        self.assertEqual(data["projects"], {"é": 1})
        self.assertEqual(set(data["mcpServers"]), {"other", "xerxes-tg"})
        self.assertIn("git+https://", data["mcpServers"]["xerxes-tg"]["args"][1])
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)
        self.assertTrue(link.is_symlink())
        self.assertEqual({p.name for p in self.dir.iterdir()}, {"real.json", ".claude.json"})

    def test_unreadable_settings_are_left_unchanged(self) -> None:
        path = self.dir / "settings.json"
        for content in ('{\n  // my comment\n  "theme": "dark"\n}', "[]"):
            path.write_text(content)
            for agent in (setup.ClaudeCode(), setup.VSCode(), setup.Zed()):
                with self.subTest(agent=agent.name), self.assertRaises(ValueError):
                    agent.write_config(path)
                self.assertEqual(path.read_text(), content)

    def test_saving_config_keeps_other_settings(self) -> None:
        path = self.dir / "config.env"
        path.write_text(
            "# my note\nTELEGRAM_READ_CHATS=1,2\nANTHROPIC_API_KEY='a b'\nXERXES_TG_WEBHOOK_SECRET=s=1\n"
        )
        path.chmod(0o644)
        with patch.object(setup, "CONFIG_ENV", path):
            setup._save_config({"TELEGRAM_READ_CHATS": "3"})
            setup._save_config({"TELEGRAM_READ_CHATS": "4"})
        self.assertEqual(
            path.read_text(),
            "# my note\nANTHROPIC_API_KEY='a b'\nXERXES_TG_WEBHOOK_SECRET=s=1\nTELEGRAM_READ_CHATS=4\n",
        )
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    _BASE = "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=h\nTELEGRAM_ALIASES=one:10\n"

    def _run_chats(
        self, config: str, keys: list[str], *, answer: str | None = "y", authorized: bool = True, tty: bool = True,
    ) -> tuple[int, str, str]:
        """Return (exit code, saved config, printed text)."""
        path = self.dir / "config.env"
        path.write_text(config)
        client = AsyncMock()
        client.is_user_authorized.return_value = authorized
        out = io.StringIO()
        with (
            patch.object(setup, "CONFIG_ENV", path),
            patch.object(setup, "create_client", return_value=client),
            patch.object(setup, "_fetch_dialogs", AsyncMock(return_value=[(10, "one"), (20, "[two]")])),
            patch.object(setup, "_readkey", side_effect=keys),
            patch.object(setup, "_input", return_value=answer) if answer else nullcontext(),
            patch.object(setup, "console", setup.Console(file=out, width=200)),
            patch.object(setup.sys, "stdin", SimpleNamespace(isatty=lambda: tty)),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            stdout.isatty = lambda: tty
            return setup.run_chats(), path.read_text(), out.getvalue()

    def test_chats_command_changes_only_chat_access(self) -> None:
        config = self._BASE + "TELEGRAM_READ_CHATS=10,99\nTELEGRAM_WRITE_CHATS=\n"
        keys = ["w", "down", "space", "enter"]
        code, saved, text = self._run_chats(config, keys)
        self.assertEqual(code, 0)
        self.assertEqual(saved, self._BASE + "TELEGRAM_READ_CHATS=10,20\nTELEGRAM_WRITE_CHATS=10\n")
        self.assertIn("Change: one (read → read + write)", text)
        self.assertIn("Add: [two] (read)", text)
        self.assertIn("Remove: 99 (no longer in your chats)", text)
        self.assertEqual(self._run_chats(config, keys, answer="n")[:2], (0, config))

    def test_chats_command_without_changes_saves_nothing(self) -> None:
        config = self._BASE + "TELEGRAM_READ_CHATS=10\nTELEGRAM_WRITE_CHATS=\n"
        code, saved, text = self._run_chats(config, ["enter"])
        self.assertEqual((code, saved), (0, config))
        self.assertIn("No changes", text)

    def test_chats_command_spells_out_unrestricted_access(self) -> None:
        limited = self._BASE + "TELEGRAM_READ_CHATS=10\nTELEGRAM_WRITE_CHATS=\n"
        self.assertIn("ALL chats", self._run_chats(limited, ["a", "y"])[2])
        text = self._run_chats(self._BASE, ["space", "enter"])[2]
        self.assertIn("can currently use ALL your chats", text)
        self.assertIn("every chat except", text)
        self.assertNotIn("can currently use ALL", self._run_chats(limited, ["enter"])[2])

    def test_chats_command_refuses_to_run_unattended(self) -> None:
        config = self._BASE + "TELEGRAM_READ_CHATS=10\n"
        self.assertEqual(self._run_chats(config, [], tty=False)[:2], (1, config))
        self.assertEqual(self._run_chats(config, [], authorized=False)[:2], (1, config))
        self.assertEqual(self._run_chats("", [])[:2], (1, ""))

    def test_interrupted_save_keeps_the_old_config(self) -> None:
        path = self.dir / "config.env"
        path.write_text("TELEGRAM_READ_CHATS=1\n")
        with patch.object(setup, "CONFIG_ENV", path), patch("os.fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                setup._save_config({"TELEGRAM_READ_CHATS": "2"})
        self.assertEqual(path.read_text(), "TELEGRAM_READ_CHATS=1\n")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["config.env"])

    def test_chat_names_cannot_control_the_terminal(self) -> None:
        class Client:
            async def iter_dialogs(self):
                yield SimpleNamespace(id=1, name="Mum\x1b[2K\rBoss\u202e")
                yield SimpleNamespace(id=2, name="\x1b")

        self.assertEqual(
            asyncio.run(setup._fetch_dialogs(Client())), [(1, "Mum[2KBoss"), (2, "(unnamed 2)")],
        )

    def test_chats_command_can_go_back_to_the_list(self) -> None:
        config = self._BASE + "TELEGRAM_READ_CHATS=10\nTELEGRAM_WRITE_CHATS=\n"
        answers = iter(["b", "y"])
        with patch("builtins.input", lambda _="": next(answers)):
            # Add the second chat, go back, and give it write access too.
            code, saved, _ = self._run_chats(config, ["down", "space", "enter", "down", "w", "enter"], answer=None)
        self.assertEqual(code, 0)
        self.assertEqual(saved, self._BASE + "TELEGRAM_READ_CHATS=10,20\nTELEGRAM_WRITE_CHATS=20\n")


class _FakeTelegram:
    """Stands in for TelegramClient. ``accounts`` maps a login code to a name."""

    accounts = {"111": "Old", "222": "New"}

    def __init__(self, session, *_args) -> None:
        self.name = session if isinstance(session, str) else ""
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return bool(self.name)

    async def get_me(self):
        assert self.connected
        return types.User(id=1, first_name=self.name)

    async def send_code_request(self, phone):
        assert self.connected
        if phone == "+0":
            raise PhoneNumberInvalidError(None)
        return SimpleNamespace(phone_code_hash="h")

    async def sign_in(self, *, phone=None, code=None, phone_code_hash=None, password=None) -> None:
        if password:
            self.name = "Protected"
        elif code == "333":
            raise SessionPasswordNeededError(None)
        elif code not in self.accounts:
            raise PhoneCodeInvalidError(None)
        else:
            self.name = self.accounts[code]

    async def iter_dialogs(self):
        assert self.connected
        for cid, name in ((10, "Anna"), (-20, "Work [x]"), (30, "Family")):
            yield SimpleNamespace(id=cid, name=name)


class InterruptTests(unittest.TestCase):
    def test_ctrl_c_stops_at_a_text_question(self) -> None:
        reached = []

        async def ask() -> None:
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(100):  # a blocking prompt: never yields to asyncio
                time.sleep(0.001)
            reached.append("continued after Ctrl+C")

        with self.assertRaises(KeyboardInterrupt):
            setup._run_interactive(ask())
        self.assertEqual(reached, [])


class WizardTests(unittest.TestCase):
    SAVED = (
        "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=abc\n"
        "TELEGRAM_READ_CHATS=10\nTELEGRAM_WRITE_CHATS=\nTELEGRAM_ALIASES=anna:10\n"
    )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "cfg" / "config.env"
        self.yaml = self.home / "cfg" / "agent.yaml"
        self.config.parent.mkdir()
        self.session = ""  # name of the saved login

    def _files(self) -> dict[str, str]:
        return {str(p.relative_to(self.home)): p.read_text() for p in self.home.rglob("*") if p.is_file()}

    def _run(self, inputs: list[str], keys: list[str], secrets: list[str] = ()) -> str:
        """Answer every prompt; fails if setup asks for more or less than given."""
        answers, pressed, hidden = iter(inputs), iter(keys), iter(secrets)
        out = io.StringIO()

        def save_session(client) -> None:
            assert client.connected
            self.session = client.name

        with (
            patch.dict(os.environ),
            patch.object(Path, "home", return_value=self.home),
            patch.object(setup, "CONFIG_ENV", self.config),
            patch.object(agent_config, "AGENT_YAML", self.yaml),
            patch("xerxes_tg.agent.daemon._resolve_anthropic_key", return_value=""),
            patch("xerxes_tg.session.load_session", lambda: self.session),
            patch("xerxes_tg.session.save_session", save_session),
            patch.object(setup, "TelegramClient", _FakeTelegram),
            patch("builtins.input", lambda _="": next(answers)),
            patch.object(setup, "getpass", lambda _="": next(hidden)),
            patch.object(setup, "_readkey", lambda: next(pressed)),
            patch.object(setup, "_play_effect"),
            patch.object(setup.time, "sleep"),
            patch.object(setup, "console", setup.Console(file=out, width=300)),
            redirect_stdout(io.StringIO()),
        ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            asyncio.run(setup._run_setup())
        self.assertEqual([*answers, *pressed, *hidden], [], "prompts were skipped")
        return out.getvalue()

    @staticmethod
    def _steps(text: str) -> list[int]:
        return [int(n) for n in re.findall(r"step (\d)/6", text)]

    def test_first_setup_recovers_from_login_mistakes_and_saves(self) -> None:
        text = self._run(
            [
                "x", "abc", "1", "abc",              # API ID must be a number
                "+0", "+1", "999", "+1", "b", "+1", "111",  # bad phone, bad code, change number, ok
                "", "Anna's",                        # chat names: one skipped, one set
                "",                                  # all projects
                "n", "y",                            # no autonomous agent, save
            ],
            ["enter", "space", "down", "w", "enter", "space", "enter"],  # Enter alone is refused
        )
        self.assertEqual(self._steps(text), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.session, "Old")
        self.assertIn("Add: Work [x] (read + write)", text)
        self.assertNotIn("every chat except", text)
        saved = self.config.read_text()
        self.assertIn("TELEGRAM_READ_CHATS=10\nTELEGRAM_WRITE_CHATS=-20\nTELEGRAM_ALIASES=anna-s:10\n", saved)
        self.assertIn("xerxes-tg", (self.home / ".claude.json").read_text())
        self.assertFalse(self.yaml.exists())

    def test_back_through_every_step_keeps_choices(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        text = self._run(
            [
                "", "",              # 1, 2
                "", "",              # names for both chats
                "", "",              # scope, agent off
                "b", "b", "b",       # review → 5 → scope → apps (key b) →
                "b",                 # (names are skipped) chats (key b) → login → 1
                "", "", "", "", "", "", "y",
            ],
            [
                "down", "space", "enter", "space", "enter",  # add a chat, connect Claude Code
                "b", "b",                                    # apps back, chats back
                "enter", "enter",                            # both still ticked
            ],
        )
        self.assertEqual(self._steps(text), [1, 2, 3, 4, 5, 6, 5, 4, 3, 2, 1, 2, 3, 4, 5, 6])
        self.assertIn("TELEGRAM_READ_CHATS=10,-20\n", self.config.read_text())
        self.assertTrue((self.home / ".claude.json").exists())

    def test_cancel_and_interrupt_change_nothing(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        before = self._files()
        keys = ["down", "space", "enter", "space", "enter"]
        text = self._run(["", "", "", "new-name", "", "", "n"], keys)
        self.assertIn("were not changed", text)
        self.assertEqual(self._files(), before)

        answers = ["", "", "", "new-name", "", ""]
        with self.assertRaises(BaseException):  # answers run out at the review, like Ctrl+C there
            self._run(answers, keys)
        self.assertEqual(self._files(), before)

    def test_no_changes_saves_nothing(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        before = self._files()
        self.assertIn("No changes", self._run(["", "", "", "", ""], ["enter", "enter"]))
        self.assertEqual(self._files(), before)

    def test_apps_keep_repair_and_disconnect(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        claude, codex, gemini = (
            self.home / ".claude.json", self.home / ".codex/config.toml", self.home / ".gemini/settings.json",
        )
        mine = json.dumps({"mcpServers": {"xerxes-tg": {"command": "/my/own", "args": ["run"]}}})
        codex.parent.mkdir()
        gemini.parent.mkdir()
        claude.write_text(mine)
        codex.write_text('model = "m"\n[mcp_servers."xerxes-tg"]\nargs = ["-c", "uvx --from xerxes-tg xerxes-tg"]\n')
        gemini.write_text(json.dumps({"theme": "x", "mcpServers": {"xerxes-tg": {"command": "a"}}}))
        # Untick Gemini (third in the list).
        text = self._run(["", "", "", "", "y"], ["enter", "down", "down", "space", "enter"])
        self.assertIn("Repair: Codex", text)
        self.assertIn("Disconnect: Gemini", text)
        self.assertNotIn("Claude Code", text)
        self.assertEqual(claude.read_text(), mine)
        self.assertIn("git+https://", codex.read_text())
        self.assertIn('model = "m"', codex.read_text())
        self.assertEqual(json.loads(gemini.read_text()), {"theme": "x", "mcpServers": {}})

    def test_connect_only_some_projects(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        project = self.home / "project"
        project.mkdir()
        self._run(["", "", "", "p", "/nope", str(project), "", "y"], ["enter", "space", "enter"])
        self.assertIn("xerxes-tg", (project / ".mcp.json").read_text())
        self.assertFalse((self.home / ".claude.json").exists())

    def test_switching_account_keeps_old_login_until_new_one_works(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        keys = ["enter", "enter"]
        self._run(["", "e", "+1", "999", "b", "", "", "", ""], keys)
        self.assertEqual(self.session, "Old")
        self._run(["", "e", "+1", "222", "", "", ""], keys)
        self.assertEqual(self.session, "New")
        self._run(["", "e", "+1", "333", "", "", ""], keys, ["secret"])
        self.assertEqual(self.session, "Protected")

    def test_autonomous_agent_on_back_and_off(self) -> None:
        self.session = "Old"
        self.config.write_text(self.SAVED)
        text = self._run(
            [
                "", "", "",
                "y", "b", "rude", "friendly", "b",  # tone → back to chats; bad tone; services → back to tone
                "", "api", "api", "y",
            ],
            ["enter", "enter", "enter", "down", "space", "enter", "enter"],
            ["b", "sk-test"],                        # key → back to services
        )
        self.assertIn("replies by itself in Work [x]", text)
        self.assertNotIn("sk-test", text)
        self.assertIn("ANTHROPIC_API_KEY=sk-test", self.config.read_text())
        with patch.object(agent_config, "AGENT_YAML", self.yaml):
            cfg = agent_config.AgentConfig.load()
        self.assertEqual([(c.id, c.type, c.tone) for c in cfg.chats], [(-20, "group", "friendly")])
        self.assertEqual(cfg.owned_services, ["api"])

        # Keep everything but the keywords.
        self._run(["", "", "", "", "", "-", "y"], ["enter", "enter", "enter"], [""])
        with patch.object(agent_config, "AGENT_YAML", self.yaml):
            cfg = agent_config.AgentConfig.load()
        self.assertEqual((len(cfg.chats), cfg.owned_services), (1, []))

        self._run(["", "", "", "n", "y"], ["enter", "enter"])
        with patch.object(agent_config, "AGENT_YAML", self.yaml):
            self.assertEqual(agent_config.AgentConfig.load().chats, [])


if __name__ == "__main__":
    unittest.main()
