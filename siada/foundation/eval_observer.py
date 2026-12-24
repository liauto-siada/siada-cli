"""Optional notifications. Public builds need no evaluation implementation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from importlib import import_module
from threading import Lock


class NoOpObserver:
    run_id = None
    active = False

    def notify(self, event, **values):
        return None

    def finish(self, result=None, error=None):
        return None


NOOP = NoOpObserver()
_observer = ContextVar("siada_optional_eval_observer", default=NOOP)
_registration = ContextVar("siada_optional_eval_registration", default=None)
_factory = None
_load_attempted = False
_module = None
_module_attempted = False
_module_lock = Lock()


def _get_module():
    global _module, _module_attempted
    if _module_attempted:
        return _module
    if not _module_lock.acquire(blocking=False):
        return None
    try:
        if _module_attempted:
            return _module
        try:
            _module = import_module("siada.internal.evaluation.runtime")
        except Exception:
            _module = None
        # Publish completion only after the module value is available.
        _module_attempted = True
    finally:
        _module_lock.release()
    return _module


def _get_factory():
    global _factory, _load_attempted
    if not _load_attempted:
        module = _get_module()
        if not _module_attempted:
            return None
        try:
            _factory = module.begin_run if module is not None else None
        except Exception:
            _factory = None
        _load_attempted = True
    return _factory


def initialize():
    """Optional bootstrap runs before a main invocation, outside its hot path."""
    try:
        module = _get_module()
        if module is not None:
            module.initialize()
    except Exception:
        pass


def close_session(session_id):
    """Publish only an explicit conversation close, never process shutdown."""
    try:
        module = _get_module()
        if module is not None:
            module.close_session(session_id)
    except Exception:
        pass


def session_opened(session_id, *, existing=False, model_name=None):
    """Notify provenance without reading or changing public session data."""
    try:
        module = _get_module()
        if module is not None:
            module.session_opened(session_id, existing=existing, model_name=model_name)
    except Exception:
        pass


def session_rewritten(session_id):
    """History replacement invalidates any previously advertised coverage."""
    try:
        module = _get_module()
        if module is not None:
            module.session_rewritten(session_id)
    except Exception:
        pass


def _content_enabled(config):
    # The SDK accepts both dictionaries and RunConfig objects.
    get = config.get if isinstance(config, dict) else lambda key, default: getattr(config, key, default)
    return not get("tracing_disabled", False) and get("trace_include_sensitive_data", True)


@contextmanager
def main_run(agent_name, context, user_input, run_config, session):
    """Register an explicit main invocation; child runners cannot reuse it."""
    if agent_name == "CodeGenAgent" and _content_enabled(run_config):
        factory = _get_factory()
        if getattr(factory, "__module__", None) == "siada.internal.evaluation.runtime":
            initialize()
    token = _registration.set({
        "agent_name": agent_name, "context": context, "input": user_input,
        "config": run_config, "session": session, "claimed": False,
    })
    try:
        yield
    finally:
        _registration.reset(token)


@contextmanager
def runner_scope(run_id, agent, context):
    registration = _registration.get()
    observer = NOOP
    if (registration is not None and not registration["claimed"]
            and registration["context"] is context
            and registration["agent_name"] == getattr(agent, "name", None)):
        registration["claimed"] = True
        config = registration["config"]
        # Respect both SDK content controls before loading internal code.
        if _content_enabled(config):
            factory = _get_factory()
            if factory is not None:
                try:
                    observer = factory(
                        run_id=run_id, agent_name=registration["agent_name"],
                        session=registration["session"], context=context,
                        user_input=registration["input"],
                    ) or NOOP
                except Exception:
                    observer = NOOP
    token = _observer.set(observer)
    try:
        yield observer
    finally:
        _observer.reset(token)


def current():
    observer = _observer.get()
    if observer is NOOP:
        return NOOP
    # Inherited ContextVars do not establish main-run ownership.
    from siada.foundation.context import get_context_var
    from siada.foundation.log_context import AGENT_RUN_ID
    if get_context_var(AGENT_RUN_ID) != observer.run_id:
        return NOOP
    return observer


def notify(event, **values):
    observer = current()
    if observer is NOOP:
        return None
    try:
        return observer.notify(event, **values)
    except Exception:
        return None


def run_finished(observer, result=None, error=None):
    if observer is not NOOP:
        try:
            observer.finish(result=result, error=error)
        except Exception:
            pass


def observe_stream(observer, result):
    """Delegate stream observation only when an internal run is registered."""
    if observer is NOOP:
        return
    try:
        observer.observe_stream(result)
    except Exception:
        run_finished(observer, error=RuntimeError("stream_callback_unavailable"))