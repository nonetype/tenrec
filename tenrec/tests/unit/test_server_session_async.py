"""
Unit tests for the asynchronous Server.new_session path.

The IDA Pro database load for a large stripped binary can take tens of
minutes. The MCP transport between server and client usually has a
per-call response timeout that is far shorter than that. Server.new_session
defaults to ``wait=False``, scheduling the database open on the main
thread executor and returning immediately so the MCP client receives a
fast response. ``wait=True`` restores the legacy synchronous path.

These tests pin both branches plus the ``thread_safe`` marker on the
session-registry operations that must stay responsive while a load is
in flight.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from tenrec.plugins.models.operation import OperationProperties
from tenrec.server import Server


@pytest.fixture
def server():
    """Build a Server with no real plugins and no real MCP server attached."""
    with patch("tenrec.server.PluginManager"), patch("tenrec.server.FastMCP"), patch(
        "tenrec.server.Server.apply_monkey_patches"
    ):
        srv = Server(plugins=[])
    return srv


class TestSessionRegistryThreadSafe:
    """The pure-Python session-registry operations are marked thread_safe."""

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["list_sessions", "new_session"])
    def test_thread_safe_marker_set(self, name):
        """``list_sessions`` / ``new_session`` skip the main-thread queue."""
        fn = getattr(Server, name)
        props = OperationProperties.get_from_function(fn)
        assert props is not None
        assert props.thread_safe is True, (
            f"{name} must run on the worker thread so it stays responsive "
            "while the main thread is busy with a long IDA load."
        )

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["set_session", "remove_session", "remove_all_sessions"])
    def test_ida_touching_ops_are_not_thread_safe(self, name):
        """IDA-API-touching ops stay on the main thread."""
        fn = getattr(Server, name)
        props = OperationProperties.get_from_function(fn)
        assert props is not None
        assert props.thread_safe is False, (
            f"{name} calls into the IDA API and MUST go through "
            "MainThreadExecutor."
        )


class TestNewSessionWaitFalse:
    """``new_session(wait=False)`` returns before the IDA open completes."""

    @pytest.mark.unit
    def test_wait_default_is_false(self):
        """The signature default — fast-response is the new default."""
        import inspect

        sig = inspect.signature(Server.new_session)
        assert sig.parameters["wait"].default is False

    @pytest.mark.unit
    def test_async_path_submits_to_executor(self, server):
        """``wait=False`` calls ``MainThreadExecutor.submit``, not ``execute``."""
        with patch("tenrec.server.MainThreadExecutor") as mock_executor:
            mock_instance = mock_executor.instance.return_value
            with patch("tenrec.server.Session") as mock_session_cls:
                mock_session = MagicMock()
                mock_session.id = "abc"
                mock_session.file = "/tmp/x"
                mock_session.database.is_open.return_value = False
                mock_session_cls.return_value = mock_session

                result = server.new_session(file="/tmp/x")

        # The IDA open was submitted (fire-and-forget), not executed
        # (blocking). Worker thread is free to return immediately.
        mock_instance.submit.assert_called_once()
        mock_instance.execute.assert_not_called()
        assert result is mock_session.__dict__

    @pytest.mark.unit
    def test_sync_path_blocks_on_executor(self, server):
        """``wait=True`` calls ``MainThreadExecutor.execute`` (legacy path)."""
        with patch("tenrec.server.MainThreadExecutor") as mock_executor:
            mock_instance = mock_executor.instance.return_value
            with patch("tenrec.server.Session") as mock_session_cls:
                mock_session = MagicMock()
                mock_session.id = "abc"
                mock_session.file = "/tmp/y"
                mock_session.database.is_open.return_value = False
                mock_session_cls.return_value = mock_session

                server.new_session(file="/tmp/y", wait=True)

        mock_instance.execute.assert_called_once()
        mock_instance.submit.assert_not_called()

    @pytest.mark.unit
    def test_duplicate_file_still_raises(self, server):
        """The pre-existing duplicate-session guard is unchanged."""
        existing = MagicMock()
        existing.file = "/tmp/dup"
        server._sessions["dup-id"] = existing
        with pytest.raises(ValueError, match="already exists"):
            server.new_session(file="/tmp/dup")

    @pytest.mark.unit
    def test_close_of_previous_session_routes_through_main_thread(self, server):
        """Closing the prior session calls the IDA API — must go via main thread."""
        prior = MagicMock()
        prior.file = "/tmp/prior"
        prior.database.is_open.return_value = True
        server._sessions["prior-id"] = prior
        server._current_session = "prior-id"

        with patch("tenrec.server.MainThreadExecutor") as mock_executor:
            mock_instance = mock_executor.instance.return_value
            with patch("tenrec.server.Session") as mock_session_cls:
                mock_session = MagicMock()
                mock_session.id = "next-id"
                mock_session.file = "/tmp/next"
                mock_session.database.is_open.return_value = False
                mock_session_cls.return_value = mock_session

                server.new_session(file="/tmp/next")

        # close() of the prior session was forwarded via execute().
        # The two ``execute`` candidates (close + open with wait=True)
        # are mutually exclusive here because wait defaults to False:
        # so the only execute call must be the close.
        assert mock_instance.execute.call_count == 1
        # ...and the subsequent open was submitted (fire-and-forget).
        assert mock_instance.submit.call_count == 1
