from __future__ import annotations

import io
import unittest
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from rich.console import Console

# The package attribute `update` is the CLI command, so import the module by name.
update = import_module("xerxes_tg.update")


def _commit(sha: str, message: str) -> dict:
    return {"sha": sha, "commit": {"message": message}}


class UpdateTests(unittest.TestCase):
    def _run(self, installed, *, answer="y", returncode=0, watching=False, error=None, tty=True):
        """Return (exit code, printed text, commands that were run)."""
        out = io.StringIO()
        commands = []

        def github(path: str) -> dict:
            if error:
                raise error
            if path == "commits/main":
                return _commit("new", "Fix \x1b[2Jvoice [x]\n\ndetails")
            if path == "compare/unknown...new":
                raise HTTPError("", 404, "Not Found", {}, None)
            self.assertEqual(path, "compare/old...new")
            return {"commits": [_commit(str(i), f"Change {i}") for i in range(20)]}

        def run(command, **_kwargs):
            commands.append(command[1:])
            return SimpleNamespace(returncode=returncode)

        with (
            patch.object(update, "_installed", return_value=installed),
            patch.object(update, "_github", github),
            patch.object(update, "_in_terminal", return_value=tty),
            patch.object(update, "_choose", return_value=answer),
            patch.object(update.shutil, "which", side_effect=lambda name: f"/bin/{name}"),
            patch.object(update.subprocess, "run", run),
            patch.object(update.watcher, "is_running", return_value=watching),
            patch.object(update.watcher, "stop_process") as stop,
            patch.object(update, "console", Console(file=out, width=200)),
        ):
            code = update.run_update()
            self.assertEqual(stop.called, watching and code == 0 and answer == "y")
        return code, out.getvalue(), commands

    INSTALL = ["tool", "install", "--force", "--reinstall", "git+https://github.com/xerxes-on/tgmcp.git@new"]

    def test_lists_changes_and_installs_exactly_what_was_shown(self) -> None:
        code, text, commands = self._run(("old", None))
        self.assertEqual((code, commands), (0, [self.INSTALL]))
        self.assertIn("20 new change(s)", text)
        self.assertIn("Change 19", text)
        self.assertIn("and 5 more", text)

    def test_up_to_date_declined_offline_and_unattended_install_nothing(self) -> None:
        self.assertEqual(self._run(("new", None))[::2], (0, []))
        self.assertEqual(self._run(("old", None), answer="n")[::2], (0, []))
        self.assertEqual(self._run(("old", None), error=URLError("offline"))[::2], (1, []))
        self.assertEqual(self._run(("old", None), tty=False)[::2], (1, []))

    def test_local_copy_says_what_gets_replaced(self) -> None:
        code, text, commands = self._run((None, "/my/folder"))
        self.assertEqual((code, commands), (0, [self.INSTALL]))
        self.assertIn("replaces the copy installed from /my/folder", text)
        self.assertIn("Fix [2Jvoice [x]", text)
        self.assertEqual(self._run(("unknown", None))[::2], (0, [self.INSTALL]))

    def test_watcher_restarts_only_after_a_successful_update(self) -> None:
        self.assertEqual(self._run(("old", None), watching=True)[2], [self.INSTALL, ["watcher", "start"]])
        code, text, commands = self._run(("old", None), watching=True, returncode=1)
        self.assertEqual((code, commands), (1, [self.INSTALL]))
        self.assertIn("still have the version you had", text)


if __name__ == "__main__":
    unittest.main()
