"""Public optional facade never imports internal code on disabled or unrelated runs."""

from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_evaluation_facade_is_available():
    assert find_spec("siada.foundation.eval_observer") is not None


@pytest.fixture
def observer():
    from siada.foundation import eval_observer
    return eval_observer


def test_disabled_and_unregistered_scope_has_no_internal_import(monkeypatch, observer):
    load = Mock(side_effect=AssertionError("must not load"))
    monkeypatch.setattr(observer, "_get_factory", load)
    agent, context = SimpleNamespace(name="main"), object()
    with observer.runner_scope("r", agent, context) as current:
        assert current is observer.NOOP
    with observer.main_run("main", context, "text", SimpleNamespace(tracing_disabled=True), None):
        with observer.runner_scope("r", agent, context) as current:
            assert current is observer.NOOP
    load.assert_not_called()


@pytest.mark.parametrize("config", [
    SimpleNamespace(tracing_disabled=True, trace_include_sensitive_data=True),
    SimpleNamespace(tracing_disabled=False, trace_include_sensitive_data=False),
    {"tracing_disabled": True, "trace_include_sensitive_data": True},
    {"tracing_disabled": False, "trace_include_sensitive_data": False},
])
def test_main_content_controls_never_load_or_invoke_the_factory(monkeypatch, observer, config):
    factory = Mock(side_effect=AssertionError("content capture must stay disabled"))
    monkeypatch.setattr(observer, "_get_factory", factory)
    agent, context = SimpleNamespace(name="CodeGenAgent"), object()
    with observer.main_run(agent.name, context, "synthetic", config, None):
        with observer.runner_scope("synthetic-run", agent, context) as current:
            assert current is observer.NOOP
    factory.assert_not_called()


def test_internal_import_and_callback_failure_are_isolated(monkeypatch, observer):
    monkeypatch.setattr(observer, "_get_factory", lambda: Mock(side_effect=RuntimeError("failure")))
    agent, context = SimpleNamespace(name="main"), object()
    with observer.main_run("main", context, "text", SimpleNamespace(tracing_disabled=False), None):
        with observer.runner_scope("r", agent, context) as current:
            assert current is observer.NOOP


def test_explicit_registration_cannot_be_inherited_by_child_run(monkeypatch, observer):
    from siada.foundation.log_context import log_scope
    handle = SimpleNamespace(run_id="main", notify=Mock(), finish=Mock())
    factory = Mock(return_value=handle)
    monkeypatch.setattr(observer, "_get_factory", lambda: factory)
    agent, context = SimpleNamespace(name="agent"), object()
    with observer.main_run("agent", context, "text", SimpleNamespace(tracing_disabled=False), None):
        with log_scope(agent_run_id="main"), observer.runner_scope("main", agent, context):
            observer.notify("event")
            with log_scope(agent_run_id="child"):
                observer.notify("event")
                with observer.runner_scope("child", agent, context) as current:
                    assert current is observer.NOOP
    handle.notify.assert_called_once()
    factory.assert_called_once()


def test_loading_module_does_not_permanently_disable_factory(monkeypatch, observer):
    import threading
    entered, release = threading.Event(), threading.Event()
    factory = Mock()
    module = SimpleNamespace(begin_run=factory, initialize=lambda: None)

    def delayed_import(name):
        entered.set()
        assert release.wait(3)
        return module

    for name, value in (("_module", None), ("_module_attempted", False),
                        ("_factory", None), ("_load_attempted", False)):
        monkeypatch.setattr(observer, name, value)
    monkeypatch.setattr(observer, "import_module", delayed_import)
    thread = threading.Thread(target=observer.initialize)
    thread.start()
    try:
        assert entered.wait(3)
        assert observer._get_factory() is None
    finally:
        release.set()
        thread.join(3)
    assert observer._get_factory() is factory