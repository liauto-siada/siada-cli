"""Keep display callbacks associated with the run that registered them."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

from agents import set_trace_processors
from agents.tracing import TracingProcessor

from siada.foundation import eval_observer


_display = ContextVar("siada_run_display_processor", default=None)
_installation = Lock()


class RunProcessorDispatcher(TracingProcessor):
    def __init__(self):
        self.traces = {}
        self.fallback = None

    def on_trace_start(self, trace):
        display = _display.get() or self.fallback
        self.traces[trace.trace_id] = display
        if display is not None:
            display.on_trace_start(trace)

    def on_trace_end(self, trace):
        display = self.traces.pop(trace.trace_id, self.fallback)
        if display is not None:
            display.on_trace_end(trace)

    def on_span_start(self, span):
        display = self.traces.get(span.trace_id, _display.get() or self.fallback)
        if display is not None:
            display.on_span_start(span)

    def on_span_end(self, span):
        display = self.traces.get(span.trace_id, _display.get() or self.fallback)
        # Existing presentation always runs first and retains its file routing.
        if display is not None:
            display.on_span_end(span)
        eval_observer.notify("sdk_span", span=span)

    def force_flush(self):
        for display in self._displays():
            display.force_flush()

    def shutdown(self):
        displays = self._displays()
        self.traces.clear()
        for display in displays:
            display.shutdown()

    def _displays(self):
        return list({id(value): value for value in [*self.traces.values(), self.fallback]
                     if value is not None}.values())


_dispatcher = RunProcessorDispatcher()


@contextmanager
def display_scope(processor):
    # Re-install the same dispatcher so concurrent live traces retain their bindings.
    with _installation:
        set_trace_processors([_dispatcher])
        _dispatcher.fallback = processor
    token = _display.set(processor)
    try:
        yield
    finally:
        _display.reset(token)