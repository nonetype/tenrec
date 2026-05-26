"""
Unit tests for the plugin-manager dispatcher's responsiveness behavior.

Verifies the two new escape hatches:

1. ``thread_safe`` operations bypass ``MainThreadExecutor`` entirely and
   run directly on the worker thread.
2. ``MainThreadExecutor.execute(timeout=...)``'s ``TimeoutError`` is
   translated into a ``{"status": "busy", ...}`` envelope so the MCP
   client receives a useful, structured response instead of dangling.
"""

import os
import threading
import time
from unittest.mock import MagicMock

import pytest

from tenrec.main_thread import MainThreadExecutor
from tenrec.plugins.models.operation import OperationProperties, operation
from tenrec.plugins.plugin_manager import PluginManager


class _FakePlugin:
    name = "fake"
    instructions = "test"
    database = None

    @operation(thread_safe=True)
    def thread_safe_op(self):
        """Pure-Python op."""
        return {"result": "instant"}

    @operation()
    def ida_op(self):
        """Pretends to need the IDA main thread."""
        return {"result": "from-main"}


@pytest.fixture
def plugin_manager():
    plugin = _FakePlugin()
    return PluginManager([plugin], db=MagicMock())  # non-None db bypasses the "Session not found" gate


@pytest.fixture
def main_thread_executor():
    """A fresh MainThreadExecutor with a worker loop running."""
    executor = MainThreadExecutor.instance()
    # Drain any stale items from previous tests.
    while not executor._queue.empty():
        try:
            executor._queue.get_nowait()
        except Exception:
            break
    executor._running = True

    def loop():
        while executor._running:
            try:
                fn, args, kwargs, future = executor._queue.get(timeout=0.05)
            except Exception:
                continue
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as ex:  # noqa: BLE001
                future.set_exception(ex)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    yield executor
    executor._running = False
    t.join(timeout=1.0)


def _build_dispatcher(plugin_manager, plugin, op_name):
    """Build the dispatcher exactly as ``register_plugins`` would."""
    fn = type(plugin).__dict__[op_name]
    props = OperationProperties.get_from_function(fn)
    return plugin_manager._make_plugin_dispatcher(op_name, fn, props, plugin)


class TestThreadSafeDispatch:
    """``thread_safe`` ops bypass MainThreadExecutor."""

    @pytest.mark.unit
    def test_thread_safe_op_runs_on_current_thread(self, plugin_manager):
        """The op runs synchronously on the caller (worker) thread."""
        plugin = plugin_manager.plugins[0]
        dispatch = _build_dispatcher(plugin_manager, plugin, "thread_safe_op")

        captured: dict = {}

        def caller():
            captured["tid"] = threading.get_ident()
            captured["result"] = dispatch(plugin)

        t = threading.Thread(target=caller)
        t.start()
        t.join(timeout=1.0)

        assert captured["result"] == {"result": "instant"}
        # The dispatcher did NOT marshal to a different thread.
        assert captured["tid"] == t.ident

    @pytest.mark.unit
    def test_thread_safe_responsive_while_main_busy(self, plugin_manager, main_thread_executor):
        """``thread_safe`` ops respond instantly even when main thread blocks."""
        plugin = plugin_manager.plugins[0]
        dispatch = _build_dispatcher(plugin_manager, plugin, "thread_safe_op")

        long_started = threading.Event()

        def long_main_op():
            long_started.set()
            time.sleep(0.5)

        # Occupy the main thread.
        def submit_long():
            main_thread_executor.execute(long_main_op)

        worker_long = threading.Thread(target=submit_long, daemon=True)
        worker_long.start()
        long_started.wait(timeout=1.0)

        # Now dispatch a thread_safe op — should NOT wait.
        result_holder: dict = {}

        def call():
            t0 = time.monotonic()
            result_holder["result"] = dispatch(plugin)
            result_holder["dt"] = time.monotonic() - t0

        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(timeout=1.0)

        assert result_holder["result"] == {"result": "instant"}
        assert result_holder["dt"] < 0.1
        worker_long.join(timeout=2.0)


class TestBusyEnvelope:
    """The dispatcher translates main-thread timeouts to a structured envelope."""

    @pytest.fixture(autouse=True)
    def _set_timeout(self):
        before = os.environ.pop("TENREC_OP_TIMEOUT_S", None)
        os.environ["TENREC_OP_TIMEOUT_S"] = "0.15"
        try:
            yield
        finally:
            if before is None:
                os.environ.pop("TENREC_OP_TIMEOUT_S", None)
            else:
                os.environ["TENREC_OP_TIMEOUT_S"] = before

    @pytest.mark.unit
    def test_busy_status_returned_when_main_thread_blocks(
        self, plugin_manager, main_thread_executor
    ):
        """Default (non-thread_safe) op returns ``{"status": "busy"}`` on timeout."""
        plugin = plugin_manager.plugins[0]
        dispatch = _build_dispatcher(plugin_manager, plugin, "ida_op")

        long_started = threading.Event()

        def long_main_op():
            long_started.set()
            time.sleep(0.4)

        def submit_long():
            main_thread_executor.execute(long_main_op)

        worker_long = threading.Thread(target=submit_long, daemon=True)
        worker_long.start()
        long_started.wait(timeout=1.0)

        result_holder: dict = {}

        def call():
            t0 = time.monotonic()
            result_holder["result"] = dispatch(plugin)
            result_holder["dt"] = time.monotonic() - t0

        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(timeout=1.0)

        assert result_holder["result"]["status"] == "busy"
        assert "Main thread is busy" in result_holder["result"]["error"]
        assert 0.1 < result_holder["dt"] < 0.35
        worker_long.join(timeout=2.0)
