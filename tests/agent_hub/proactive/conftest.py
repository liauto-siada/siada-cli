"""Isolate the added interactive-page model boundary in existing offline journeys."""

from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def interactive_model_boundary(monkeypatch):
    from siada.services.proactive import interactive_pages
    monkeypatch.setattr(interactive_pages, "decide_interactive_page",
                        AsyncMock(return_value={"should_update": False, "reason": "Offline fixture."}))