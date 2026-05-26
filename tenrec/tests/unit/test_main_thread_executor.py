"""
Unit tests for MainThreadExecutor timeout semantics and the
dispatcher's thread-safety / busy-status escape hatches.

These tests cover the three responsiveness fixes:

1. :func:`MainThreadExecutor.execute` accepts a ``timeout`` kwarg and
   surfaces ``concurrent.futures.TimeoutError`` to the caller, so worker
   threads cannot block past the MCP transport's per-call window when
   the main thread is busy with a long-running IDA load.

2. :func:`tenrec.plugins.models.operation.operation` accepts a
   ``thread_safe`` kwarg. The dispatcher reads it via
   :class:`~tenrec.plugins.models.operation.OperationProperties` and
   skips the main-thread executor for ops that do not touch the IDA
   API — keeping pure-Python operations (status reads, registry
   mutations) responsive while a long IDA load is in flight.

3. :func:`tenrec.plugins.plugin_manager._read_op_timeout_s` parses the
   ``TENREC_OP_TIMEOUT_S`` env var with the documented semantics
   (unset / non-positive / malformed → ``None``).
"""

import os
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError

import pytest

from tenrec.main_thread import MainThreadExecutor
from tenrec.plugins.models.operation import OperationProperties, operation
from tenrec.plugins.plugin_manager import _read_op_timeout_s


# ============================================================================
# MainThreadExecutor.execute(timeout=...)
# ============================================================================


class TestMainThreadExecutorTimeout:
    """:func:`MainThreadExecutor.execute` must honor the ``timeout`` kwarg."""

    @pytest.mark.unit
    def test_execute_accepts_timeout_kwarg(self):
        """The ``timeout`` parameter exists on the public signature."""
        import inspect

        sig = inspect.signature(MainThreadExecutor.execute)
        assert "timeout" in sig.parameters
        assert sig.parameters["timeout"].default is None

    @pytest.mark.unit
    def test_execute_raises_timeout_when_main_thread_idle(self):
        """When no main-thread loop is pumping, a finite timeout fires."""
        executor = MainThreadExecutor()
        # The executor is NOT running run_forever — there is no thread
        # draining ``executor._queue``. ``execute`` from a non-main
        # thread must time out instead of blocking forever.
        outcome: dict = {}

        def worker():
            try:
                executor.execute(lambda: "never", timeout=0.2)
                outcome["fail"] = "no exception"
            except FuturesTimeoutError:
                outcome["ok"] = True
            except Exception as ex:  # noqa: BLE001
                outcome["fail"] = f"{type(ex).__name__}: {ex}"

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)
        assert outcome.get("ok"), outcome

    @pytest.mark.unit
    def test_execute_returns_immediately_when_already_on_main_thread(self):
        """``execute`` bypasses the queue when called from the main thread."""
        executor = MainThreadExecutor()
        result = executor.execute(lambda: 42)
        assert result == 42

    @pytest.mark.unit
    def test_execute_timeout_does_not_cancel_the_underlying_work(self):
        """A timed-out caller leaves the future running; the work still completes."""
        executor = MainThreadExecutor()
        executor._running = True

        def main_loop():
            while executor._running:
                try:
                    fn, args, kwargs, future = executor._queue.get(timeout=0.05)
                except Exception:
                    continue
                try:
                    future.set_result(fn(*args, **kwargs))
                except BaseException as ex:  # noqa: BLE001
                    future.set_exception(ex)

        main = threading.Thread(target=main_loop, daemon=True)
        main.start()

        long_started = threading.Event()
        result_holder: dict = {}

        def long_op():
            long_started.set()
            time.sleep(0.4)
            return "done"

        # Worker A submits a long-running op and waits for its full result.
        def worker_a():
            result_holder["a"] = executor.execute(long_op)

        ta = threading.Thread(target=worker_a, daemon=True)
        ta.start()
        long_started.wait(timeout=1.0)

        # Worker B tries to call while main thread is busy; the short
        # timeout fires while the long op is still running.
        b_holder: dict = {}

        def worker_b():
            t0 = time.monotonic()
            try:
                executor.execute(lambda: "cant run", timeout=0.1)
                b_holder["fail"] = "no exception"
            except FuturesTimeoutError:
                b_holder["ok"] = True
            b_holder["dt"] = time.monotonic() - t0

        tb = threading.Thread(target=worker_b, daemon=True)
        tb.start()
        tb.join(timeout=1.0)
        assert b_holder.get("ok"), b_holder
        assert b_holder["dt"] < 0.3

        # Worker A's long op still completes successfully — the timed-out
        # caller did not poison the queue.
        ta.join(timeout=2.0)
        assert result_holder.get("a") == "done"

        executor._running = False
        main.join(timeout=1.0)


# ============================================================================
# @operation(thread_safe=...)
# ============================================================================


class TestOperationThreadSafe:
    """``@operation(thread_safe=...)`` propagates to OperationProperties."""

    @pytest.mark.unit
    def test_default_thread_safe_is_false(self):
        """Backwards-compat: ops default to main-thread routing."""

        @operation()
        def f(self):
            return 1

        props = OperationProperties.get_from_function(f)
        assert props is not None
        assert props.thread_safe is False

    @pytest.mark.unit
    def test_thread_safe_true_propagates(self):
        """``thread_safe=True`` marks the op as bypassing the main thread."""

        @operation(thread_safe=True)
        def f(self):
            return 1

        props = OperationProperties.get_from_function(f)
        assert props is not None
        assert props.thread_safe is True

    @pytest.mark.unit
    def test_operation_properties_ctor_thread_safe_kwarg(self):
        """``OperationProperties`` accepts ``thread_safe`` directly."""
        p = OperationProperties(thread_safe=True)
        assert p.thread_safe is True
        p2 = OperationProperties()
        assert p2.thread_safe is False


# ============================================================================
# TENREC_OP_TIMEOUT_S env parser
# ============================================================================


class TestReadOpTimeoutEnv:
    """``_read_op_timeout_s`` reads the dispatcher's wait budget env var."""

    @pytest.fixture(autouse=True)
    def _restore_env(self):
        before = os.environ.pop("TENREC_OP_TIMEOUT_S", None)
        try:
            yield
        finally:
            if before is None:
                os.environ.pop("TENREC_OP_TIMEOUT_S", None)
            else:
                os.environ["TENREC_OP_TIMEOUT_S"] = before

    @pytest.mark.unit
    def test_unset_returns_none(self):
        assert _read_op_timeout_s() is None

    @pytest.mark.unit
    def test_positive_float_returns_value(self):
        os.environ["TENREC_OP_TIMEOUT_S"] = "5.5"
        assert _read_op_timeout_s() == 5.5

    @pytest.mark.unit
    def test_zero_returns_none(self):
        """0 means "no timeout" — preserve legacy unbounded-wait."""
        os.environ["TENREC_OP_TIMEOUT_S"] = "0"
        assert _read_op_timeout_s() is None

    @pytest.mark.unit
    def test_negative_returns_none(self):
        os.environ["TENREC_OP_TIMEOUT_S"] = "-1"
        assert _read_op_timeout_s() is None

    @pytest.mark.unit
    def test_malformed_returns_none(self):
        os.environ["TENREC_OP_TIMEOUT_S"] = "not-a-number"
        assert _read_op_timeout_s() is None

    @pytest.mark.unit
    def test_whitespace_returns_none(self):
        os.environ["TENREC_OP_TIMEOUT_S"] = "   "
        assert _read_op_timeout_s() is None
