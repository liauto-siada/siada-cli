"""Reusable synchronous-controller bridge to the shared async agent runtime."""

import asyncio
import threading

from siada.foundation.logging import logger


class AgentRuntime:
    """Own the loop used by root turns and their independently running children.

    The compatibility methods allow existing controllers to migrate without
    changing their input, interrupt or presentation contracts.
    """

    _dedicated_loop = None
    _dedicated_thread = None
    _loop_ready = None
    _runtime_lock = threading.RLock()

    @classmethod
    def _ensure_dedicated_loop(cls):
        with cls._runtime_lock:
            if cls._dedicated_loop is not None and not cls._dedicated_loop.is_closed():
                return
            ready = threading.Event()
            cls._loop_ready = ready

            def run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                cls._dedicated_loop = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    from siada.tools.agent.subagent_async import shutdown_loop_background_subtasks
                    from siada.provider.provider_factory import shutdown_provider_runtime

                    try:
                        loop.run_until_complete(shutdown_loop_background_subtasks())
                    except Exception:
                        logger.exception("Agent runtime tree cleanup failed")
                    try:
                        loop.run_until_complete(shutdown_provider_runtime())
                    except Exception:
                        logger.exception("Agent runtime model provider cleanup failed")
                    finally:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                        loop.run_until_complete(loop.shutdown_default_executor())
                        loop.close()
                        # A timed-out old loop must not erase the replacement.
                        if cls._dedicated_loop is loop:
                            cls._dedicated_loop = None

            cls._dedicated_thread = threading.Thread(
                target=run, daemon=True, name="ConversationTurn-AsyncLoop",
            )
            cls._dedicated_thread.start()
            ready.wait()

    @classmethod
    def _cleanup_dedicated_loop(cls):
        loop = cls._dedicated_loop
        thread = cls._dedicated_thread
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)

    @classmethod
    def _force_abandon_dedicated_loop(cls):
        """Replace a blocked runtime; the old loop retains its cleanup ownership."""
        with cls._runtime_lock:
            old_loop = cls._dedicated_loop
            cls._dedicated_loop = None
            cls._dedicated_thread = None
            cls._loop_ready = None
        logger.warning("Agent runtime loop abandoned after interrupt cleanup timeout")
        if old_loop is not None and not old_loop.is_closed():
            try:
                old_loop.call_soon_threadsafe(old_loop.stop)
            except RuntimeError:
                logger.debug("Abandoned agent runtime loop already closed")