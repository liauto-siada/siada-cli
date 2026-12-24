"""Login selectors explicitly advertise internal authentication availability."""

import sys
from types import SimpleNamespace

import pytest

from siada.entrypoint.login import login_prompt


@pytest.mark.parametrize("has_internal", [True, False])
@pytest.mark.parametrize("reconfigure", [True, False])
def test_selector_sends_explicit_login_capability(
    monkeypatch, has_internal, reconfigure
):
    monkeypatch.setattr(login_prompt, "_HAS_INTERNAL", has_internal)
    monkeypatch.setattr(
        "siada.provider.models_dev.get_providers_for_ui", lambda: []
    )
    monkeypatch.setitem(
        sys.modules,
        "siada.internal.services.idaas.auth_store",
        SimpleNamespace(
            get_stored_user_id=lambda: None,
            get_stored_access_token=lambda: None,
            get_stored_refresh_token=lambda: None,
            is_token_valid=lambda _: False,
            save_login_state=lambda *_: pytest.fail("Must not save credentials"),
        ),
    )
    notifications = []
    monkeypatch.setattr(
        login_prompt, "_send_acp_notification",
        lambda _io, method, params: notifications.append((method, params)),
    )

    def eof():
        raise EOFError

    monkeypatch.setattr(login_prompt, "_read_acp_stdin_message", eof)
    frontend = SimpleNamespace(
        acp_adapter=SimpleNamespace(
            transport=SimpleNamespace(is_connected=True)
        )
    )
    wizard = (
        login_prompt.reconfigure_acp
        if reconfigure else login_prompt._ensure_logged_in_acp
    )
    assert wizard(frontend) is None
    selector = next(
        params for method, params in notifications
        if method == "ui/showLoginSelector"
    )
    assert selector["liidDisabled"] is (not has_internal)