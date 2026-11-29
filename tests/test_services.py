"""Service tests: sync (report only) and generate_share_code."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr, issue_registry as ir
import probatio
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import (
    DOMAIN,
    ISSUE_WRITE_UNSUPPORTED,
    NOTIFICATION_ID,
)
from custom_components.unifi_matter_sync.unifi.api import UnifiConnectionError

from .fakes import (
    FAKE_MANUAL_CODE,
    FAKE_PIN,
    FAKE_QR_CODE,
    FakeMatterClient,
    FakeUnifiClient,
)


async def _share(
    hass: HomeAssistant, data: dict[str, object], **kwargs: object
) -> dict[str, object]:
    result = await hass.services.async_call(
        DOMAIN,
        "generate_share_code",
        data,
        blocking=True,
        return_response=True,
        **kwargs,  # type: ignore[arg-type]
    )
    assert result is not None
    return dict(result)


async def test_sync_dry_run_returns_summary(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    response = await hass.services.async_call(
        DOMAIN, "sync", {}, blocking=True, return_response=True
    )
    assert response is not None
    assert response["missing"] == 1
    assert response["ambiguous"] == 4
    assert response["only_in_unifi"] == 1
    assert fake_matter_client.open_calls == []
    text = repr(response)
    assert "fd00:db8" not in text and "1000001" not in text


async def test_sync_without_response(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await hass.services.async_call(DOMAIN, "sync", {"dry_run": True}, blocking=True)
    assert setup_integration.runtime_data.coordinator.data is not None


async def test_sync_write_refused_in_report_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "sync", {"dry_run": False, "confirm": True}, blocking=True
        )
    assert err.value.translation_key == "write_mode_not_enabled"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_WRITE_UNSUPPORTED) is None
    assert fake_unifi.calls == ["login"]
    assert fake_matter_client.open_calls == []


async def test_sync_targeted_sleepy_device(
    hass: HomeAssistant, setup_integration: MockConfigEntry, ha_nodes: dict[int, str]
) -> None:
    response = await hass.services.async_call(
        DOMAIN, "sync", {"device_id": ha_nodes[7]}, blocking=True, return_response=True
    )
    assert response is not None
    devices = response["devices"]
    assert len(devices) == 1
    assert devices[0]["state"] == "missing"


async def test_sync_targeted_unifi_error(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    fake_unifi.list_exc = UnifiConnectionError()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "sync", {"device_id": ha_nodes[1]}, blocking=True
        )


async def test_sync_report_failure_raises(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.list_exc = UnifiConnectionError()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)


async def test_sync_requires_loaded_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await hass.config_entries.async_unload(setup_integration.entry_id)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)


async def test_services_refuse_non_admin(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    hass_read_only_user: User,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    context = Context(user_id=hass_read_only_user.id)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "sync", {}, blocking=True, context=context
        )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "generate_share_code",
            {"device_id": ha_nodes[1], "confirm": True},
            blocking=True,
            return_response=True,
            context=context,
        )
    assert fake_matter_client.open_calls == []


async def test_share_code_requires_confirm(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _share(hass, {"device_id": ha_nodes[1], "confirm": False})
    assert err.value.translation_key == "confirm_required"
    with pytest.raises(Exception):  # noqa: B017 - schema rejects missing confirm
        await _share(hass, {"device_id": ha_nodes[1]})
    assert fake_matter_client.open_calls == []


async def test_share_code_only_in_response_and_never_logged(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with patch(
        "custom_components.unifi_matter_sync.notify.persistent_notification.async_create"
    ) as notify_create:
        response = await _share(hass, {"device_id": ha_nodes[1], "confirm": True})
    assert response["manual_code"] == FAKE_MANUAL_CODE
    assert response["qr_code"] == FAKE_QR_CODE
    assert response["timeout"] == 300
    assert response["warnings"] == []
    assert "setup_pin_code" not in response
    assert fake_matter_client.open_call_args == [((1,), {})]
    assert fake_matter_client.revoke_calls == []
    notify_create.assert_not_called()
    from homeassistant.components import persistent_notification as pn

    for notification in pn._async_get_or_create_notifications(hass).values():
        assert FAKE_MANUAL_CODE not in notification["message"]
    for secret in (FAKE_MANUAL_CODE, FAKE_QR_CODE, str(FAKE_PIN)):
        assert secret not in caplog.text
    assert NOTIFICATION_ID not in pn._async_get_or_create_notifications(hass)


@pytest.mark.parametrize("service", ["generate_share_code", "sync"])
async def test_timeout_field_is_gone(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
    service: str,
) -> None:
    # The window is fixed at the Matter server default until a shorter one
    # is verified live, so the field is not accepted at all.
    with pytest.raises(probatio.Invalid) as err:
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": ha_nodes[1], "confirm": True, "timeout": 300},
            blocking=True,
            return_response=True,
        )
    assert "timeout" in str(err.value)
    assert fake_matter_client.open_calls == []


async def test_share_code_sleepy_device_warns(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    response = await _share(hass, {"device_id": ha_nodes[7], "confirm": True})
    assert response["warnings"]
    assert "sleepy" in response["warnings"][0]


async def test_share_code_open_failure_does_not_revoke(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_matter_client.open_exc = RuntimeError("synthetic failure")
    with pytest.raises(HomeAssistantError) as err:
        await _share(hass, {"device_id": ha_nodes[1], "confirm": True})
    assert err.value.translation_key == "commissioning_window_open_failed"
    assert err.value.translation_placeholders == {"error_class": "RuntimeError"}
    assert "synthetic failure" not in caplog.text
    # F5: this call never got a window, so it must not revoke one.
    assert fake_matter_client.revoke_calls == []


async def test_share_code_incomplete_payload_revokes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_matter_client.open_result = SimpleNamespace(
        setup_manual_code=FAKE_MANUAL_CODE, setup_qr_code=None
    )
    with pytest.raises(HomeAssistantError):
        await _share(hass, {"device_id": ha_nodes[1], "confirm": True})
    assert fake_matter_client.revoke_calls == [1]
    assert FAKE_MANUAL_CODE not in caplog.text


async def test_share_code_cancelled_during_open_does_not_revoke(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.open_exc = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _share(hass, {"device_id": ha_nodes[1], "confirm": True})
    assert fake_matter_client.revoke_calls == []


async def test_share_code_non_matter_device(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=setup_integration.entry_id,
        identifiers={(DOMAIN, "not-matter")},
    )
    with pytest.raises(ServiceValidationError) as err:
        await _share(hass, {"device_id": device.id, "confirm": True})
    assert err.value.translation_key == "device_not_matter"


async def test_share_code_node_not_in_client(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.nodes = [n for n in fake_matter_client.nodes if n.node_id != 1]
    with pytest.raises(ServiceValidationError):
        await _share(hass, {"device_id": ha_nodes[1], "confirm": True})
    assert fake_matter_client.open_calls == []
