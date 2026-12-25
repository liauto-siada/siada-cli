"""Keep proactive work transcripts isolated from real user logs."""

import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def interactive_model_boundaries(monkeypatch, request):
    """Existing browser fixtures never call the new page model during offline regression."""
    if request.node.get_closest_marker("e2e"):
        return
    from siada.services.proactive import interactive_pages
    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Offline fixture."}))


@pytest.fixture(autouse=True)
def production_memory_boundaries(monkeypatch):
    """Replace the new model boundary and isolate loaded user references in offline tests."""
    from siada.services.proactive import production, production_references
    agent = AsyncMock(return_value="No relevant synthetic history.")
    monkeypatch.setattr(production, "run_production_memory_agent", agent)
    monkeypatch.setattr(production_references, "memory_references", lambda: {})
    return agent


@pytest.fixture(autouse=True)
def work_log_directory(tmp_path, monkeypatch):
    from siada.services.proactive import work_logging
    directory = tmp_path / "work-logs"
    monkeypatch.setattr(work_logging, "_log_directory", lambda: directory)
    yield directory
    for logger in list(logging.root.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger) and logger.name.startswith("siada.proactive.work."):
            for handler in list(logger.handlers):
                if Path(getattr(handler, "baseFilename", "")).parent == directory:
                    logger.removeHandler(handler)
                    handler.close()