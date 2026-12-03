from __future__ import annotations

import asyncio
import os
import signal
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from xerxes_tg.agent import daemon, notifier
from xerxes_tg.agent.config import AgentConfig


class _Client:
    def __init__(self) -> None:
        self.connected = True
        self._disconnected = asyncio.Event()
        self.connect = AsyncMock()
        self.is_user_authorized = AsyncMock(return_value=True)
        self.get_me = AsyncMock(return_value=SimpleNamespace(id=1, first_name="Me"))

    async def run_until_disconnected(self) -> None:
        try:
            await self._disconnected.wait()
        finally:
            await self.disconnect()

    async def disconnect(self) -> None:
        self.connected = False
        self._disconnected.set()


class DaemonShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, trigger) -> list[bool]:
        client = _Client()
        flushed_while_connected: list[bool] = []
        captured = []

        async def flush(_chat_id, _events) -> None:
            flushed_while_connected.append(client.connected)

        loop = asyncio.get_running_loop()
        self.addCleanup(loop.remove_signal_handler, signal.SIGTERM)
        self.addCleanup(loop.remove_signal_handler, signal.SIGINT)
        with (
            patch.object(daemon.AgentConfig, "load", return_value=AgentConfig()),
            patch.object(daemon, "_resolve_anthropic_key", return_value="test"),
            patch.object(daemon, "pidfile") as pidfile,
            patch.object(daemon.memory, "init", AsyncMock(return_value=AsyncMock())),
            patch.object(daemon.tg_module, "create_client", return_value=client),
            patch.object(daemon, "make_flush_callback", return_value=flush),
            patch.object(daemon, "register", side_effect=lambda _c, deps: captured.append(deps)),
            patch.object(daemon, "console"),
        ):
            pidfile.is_running.return_value = False
            task = asyncio.create_task(daemon.run_daemon())
            while not captured:
                await asyncio.sleep(0.01)
            await captured[0].buffer.append(1, "hello")
            await asyncio.sleep(0.05)
            await trigger(client)
            await asyncio.wait_for(task, timeout=3)
            pidfile.remove_pidfile.assert_called_once()
        return flushed_while_connected

    async def test_sigterm_stops_daemon_and_flushes_before_disconnect(self) -> None:
        async def trigger(_client) -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        self.assertEqual(await self._run(trigger), [True])

    async def test_telegram_disconnect_stops_daemon(self) -> None:
        async def trigger(client) -> None:
            await client.disconnect()

        self.assertEqual(await self._run(trigger), [False])


class ApprovalPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_reads_answer_and_releases_thread_on_cancel(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)
        approval = {"chat_id": 1, "draft_text": "draft"}
        with (
            os.fdopen(read_fd) as stdin,
            patch.object(notifier.sys, "stdin", stdin),
            patch.object(notifier, "console"),
        ):
            os.write(write_fd, b"a\n")
            self.assertEqual(await notifier.prompt_approval(approval), ("approved", "draft"))

            task = asyncio.create_task(notifier.prompt_approval(approval))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            # Joins the worker thread; hangs if the prompt is still blocking.
            joiner = threading.Thread(
                target=asyncio.get_running_loop()._default_executor.shutdown, daemon=True,
            )
            joiner.start()
            joiner.join(timeout=2)
            self.assertFalse(joiner.is_alive())


if __name__ == "__main__":
    unittest.main()
