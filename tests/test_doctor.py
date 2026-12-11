"""Setup doctor (issue 7): every check state, read only, no secrets, admin only."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import ipaddress
import logging
from pathlib import Path
import re
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.models import User
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync import doctor, matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOCTOR_NOTIFICATION_ID,
    DOMAIN,
    OPT_ALLOW_UNTESTED_VERSION,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.doctor import (
    BUDGET,
    CHECKS,
    Check,
    CheckStatus,
    async_run_doctor,
    clean_reason,
    clean_version,
    overall,
)
from custom_components.unifi_matter_sync.models import FabricEvidence, SyncReport
from custom_components.unifi_matter_sync.unifi.api import (
    ThreadBorderRouter,
    ThreadNetwork,
    UnifiAuthError,
    UnifiCertificateChanged,
    UnifiConnectionError,
    UnifiRateLimited,
    UnifiSessionExpired,
    UnifiWriteUnsupported,
)
from custom_components.unifi_matter_sync.unifi.endpoints import ALLOWED_REQUESTS

from .conftest import CONTROLLER_ID, ENTRY_DATA
from .fakes import (
    FAKE_FABRIC,
    FAKE_FINGERPRINT,
    FAKE_PASSWORD,
    FabricMatterClient,
    FakeMatterClient,
    FakeUnifiClient,
    commissioned_nodes,
    make_matter_node,
)

DOCTOR_SOURCE = (
    Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync" / "doctor.py"
)
MLEID = "fd00:db8:c:3:aaaa:bbbb:cccc:dddd"
READ_CALLS = {"info", "list", "nodes", "networks", "login"}
# Calls or names that would change something; the doctor source never has them.
FORBIDDEN_IN_SOURCE = (
    "async_add_matter_device",
    "open_commissioning_window",
    "revoke_commissioning",
    "get_matter_fabrics",
    "async_probe_write_support",
    "async_create_issue",
    "async_delete_issue",
    "async_update_entry",
    "async_latch",
    "_async_save",
    "async_refresh",
    "async_set_updated_data",
    "async_start_reauth",
    "async_apply",
    "async_plan",
)


async def _run(hass: HomeAssistant, **kwargs: Any) -> dict[str, Any]:
    result = await hass.services.async_call(
        DOMAIN,
        "doctor",
        {},
        blocking=True,
        return_response=True,
        **kwargs,
    )
    assert result is not None
    return dict(result)


def _by_key(response: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["key"]: c for c in response["checks"]}


def _status(response: dict[str, Any], key: str) -> str:
    return str(_by_key(response)[key]["status"])


def _notification(hass: HomeAssistant) -> str:
    notes = persistent_notification._async_get_or_create_notifications(hass)
    return str(notes[DOCTOR_NOTIFICATION_ID]["message"])


def _give_ipv6(fake: FakeMatterClient, node_id: int = 1) -> None:
    node = next(n for n in fake.nodes if n.node_id == node_id)
    node.node_data.attributes["0/51/0"] = [
        {6: [ipaddress.IPv6Address(MLEID).packed], 7: 4}
    ]


def _healthy(fake_unifi: FakeUnifiClient) -> None:
    fake_unifi.thread_networks = [
        ThreadNetwork(
            "Synthetic Thread",
            15,
            3,
            (ThreadBorderRouter("Router A", fresh=True),),
        )
    ]


def _leaks(text: str) -> list[str]:
    secrets = [
        FAKE_PASSWORD,
        FAKE_FINGERPRINT,
        FAKE_FABRIC,
        ENTRY_DATA["host"],
        ENTRY_DATA["username"],
        CONTROLLER_ID,
        "fd00:db8",
        "1000001",
        "Hall lamp",
    ]
    return [s for s in secrets if s.lower() in text.lower()]


def assert_read_only(fake_unifi: FakeUnifiClient, fake_matter: Any) -> None:
    """The doctor's key rule: only reads reached UniFi and Matter."""
    assert set(fake_unifi.calls) <= READ_CALLS, fake_unifi.calls
    assert fake_matter.open_calls == []
    assert fake_matter.revoke_calls == []
    assert getattr(fake_matter, "fabric_calls", []) == []


def forbidden_calls(source: str) -> list[str]:
    return [name for name in FORBIDDEN_IN_SOURCE if name in source]


# ------------------------------------------------------------------ happy path


async def test_healthy_setup(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    _healthy(fake_unifi)
    # A healthy console: one commissioned node per client, and the network
    # counts every client.
    fake_unifi.matter_nodes = commissioned_nodes(fake_unifi.clients)
    fake_unifi.thread_networks = [
        replace(n, name="ExampleThread", device_count=len(fake_unifi.clients))
        for n in fake_unifi.thread_networks
    ]
    _give_ipv6(fake_matter_client)
    fake_unifi.calls.clear()
    response = await _run(hass)
    assert [c["key"] for c in response["checks"]] == list(CHECKS)
    statuses = {c["key"]: c["status"] for c in response["checks"]}
    assert statuses == {
        **dict.fromkeys(CHECKS, "ok"),
        "stale_fabric": "skipped",
        # The fake Matter nodes report no Thread network name.
        "ha_thread_dataset": "skipped",
    }
    assert response["overall"] == "ok"
    # Issue 16 added the thread_scope check (ok for a single entry), the
    # drift checks added unifi_drift and ha_thread_dataset.
    assert response["counts"] == {"ok": 17, "warning": 0, "problem": 0, "skipped": 2}
    detail = _by_key(response)["thread_nodes"]["detail"]
    assert detail == "8 Matter Thread node(s), 1 with IPv6 evidence, 1 unavailable."
    assert "11.0.104" in _by_key(response)["network_version"]["detail"]
    text = _notification(hass)
    assert "Overall: **ok**" in text and "Nothing was changed." in text
    assert set(fake_unifi.calls) == {"info", "list", "nodes", "networks"}
    assert_read_only(fake_unifi, fake_matter_client)


async def test_every_hint_points_at_an_existing_doc(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    from .test_docs_links import _anchors

    fake_unifi.version = "99.0.1"
    fake_unifi.nodes_exc = UnifiWriteUnsupported("http_403")
    response = await _run(hass)
    docs = [c["docs"] for c in response["checks"] if c["docs"]]
    assert docs
    root = Path(__file__).parents[1] / "docs"
    for url in docs:
        assert url.startswith(doctor.DOCS)
        page, _, anchor = url.removeprefix(doctor.DOCS).partition("#")
        assert (root / page).is_file(), page
        if anchor:
            assert anchor in _anchors(root / page), url


@pytest.mark.parametrize(
    "check",
    [
        Check("integration", CheckStatus.PROBLEM, "d", "h", "troubleshooting.md"),
        Check("write_mode", CheckStatus.WARNING, "d", "h", "safety-model.md"),
    ],
)
def test_every_docs_constant_in_source_exists(check: Check) -> None:
    from .test_docs_links import _anchors

    source = DOCTOR_SOURCE.read_text()
    root = Path(__file__).parents[1] / "docs"
    for page, anchor in re.findall(r'"([a-z0-9-]+\.md)(?:#([a-z0-9-]+))?"', source):
        assert (root / page).is_file(), page
        if anchor:
            assert anchor in _anchors(root / page), (page, anchor)
    assert check.as_dict()["docs"] == doctor.DOCS + str(check.docs)


# ---------------------------------------------------------- safety and secrets


async def test_no_side_effects(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    data = setup_integration.runtime_data
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    report = data.coordinator.data
    issues = set(ir.async_get(hass).issues)
    options = dict(setup_integration.options)
    streaks = dict(data.sync_manager._streaks)
    fake_matter_client.fabric_calls.clear()  # type: ignore[attr-defined]
    fake_unifi.calls.clear()
    with patch.object(
        type(data.store), "_async_save", side_effect=AssertionError("saved")
    ):
        await _run(hass)
    assert data.coordinator.data is report
    assert set(ir.async_get(hass).issues) == issues
    assert dict(setup_integration.options) == options
    assert data.sync_manager._streaks == streaks
    assert data.sync_manager.auto_hold is None
    assert_read_only(fake_unifi, fake_matter_client)


async def test_no_repair_issue_when_matter_is_gone(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.get_nodes_exc = RuntimeError("secret detail 192.0.2.1")
    response = await _run(hass)
    assert _status(response, "matter_integration") == "problem"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "matter_unavailable") is None
    assert "secret detail" not in repr(response)


async def test_no_secrets_in_response_notification_or_log(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _give_ipv6(fake_matter_client)
    secret_text = f"{FAKE_PASSWORD} {ENTRY_DATA['host']} fd00:db8::1"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    for attr in ("list_exc", "nodes_exc", "networks_exc"):
        setattr(fake_unifi, attr, UnifiConnectionError(secret_text))
    caplog.clear()
    response = await _run(hass)
    for text in (repr(response), _notification(hass), caplog.text):
        assert _leaks(text) == [], text
    assert "UnifiConnectionError" in repr(response)


@pytest.mark.parametrize(
    "exc",
    [
        UnifiConnectionError(f"{FAKE_PASSWORD} 192.0.2.1"),
        UnifiAuthError(FAKE_PASSWORD),
        UnifiCertificateChanged(FAKE_FINGERPRINT),
    ],
)
async def test_failure_details_hold_class_names_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    exc: Exception,
) -> None:
    fake_unifi.info_exc = exc
    response = await _run(hass)
    assert _leaks(repr(response)) == []
    assert _leaks(_notification(hass)) == []


async def test_admin_only(
    hass: HomeAssistant, setup_integration: MockConfigEntry, hass_admin_user: User
) -> None:
    hass_admin_user.groups = []
    with pytest.raises(Unauthorized):
        await _run(hass, context=Context(user_id=hass_admin_user.id))


async def test_service_needs_return_response(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "doctor", {}, blocking=True)


async def test_refused_while_running(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    lock = hass.data.setdefault(doctor._LOCK, asyncio.Lock())
    async with lock:
        with pytest.raises(ServiceValidationError) as err:
            await _run(hass)
    assert err.value.translation_key == "doctor_running"


async def test_no_entry_is_refused(hass: HomeAssistant) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await async_run_doctor(hass)
    assert err.value.translation_key == "not_loaded"


# ------------------------------------------------------------------- mutations


def test_source_never_calls_a_writer() -> None:
    assert forbidden_calls(DOCTOR_SOURCE.read_text()) == []


def test_mutation_writer_in_source_is_caught() -> None:
    mutated = DOCTOR_SOURCE.read_text() + "\nawait client.async_add_matter_device()\n"
    assert forbidden_calls(mutated) == ["async_add_matter_device"]


def test_mutation_write_call_is_caught_by_read_only_check() -> None:
    fake = FakeUnifiClient()
    fake.calls.extend(["info", "add"])
    with pytest.raises(AssertionError):
        assert_read_only(fake, FabricMatterClient())
    matter = FabricMatterClient()
    matter.open_calls.append((1, None))
    with pytest.raises(AssertionError):
        assert_read_only(FakeUnifiClient(), matter)


def test_mutation_leak_is_caught() -> None:
    assert _leaks(f"login with {FAKE_PASSWORD}") == [FAKE_PASSWORD]
    assert _leaks("node at fd00:db8::1") == ["fd00:db8"]


def test_allowlist_is_unchanged() -> None:
    assert {m for m, _ in ALLOWED_REQUESTS} == {"GET", "POST", "PUT"}
    assert len(ALLOWED_REQUESTS) == 7


async def test_mutation_untested_version_gate(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    # Taking the version out of the tested set must flip the check.
    with patch.object(doctor, "TESTED_NETWORK_VERSIONS", frozenset()):
        response = await _run(hass)
    assert _status(response, "network_version") == "problem"


# --------------------------------------------------------------- matter checks


async def test_matter_not_loaded(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    with patch.object(hass.config_entries, "async_loaded_entries", return_value=[]):
        pre = matter_source.preflight(hass)
    assert (pre.loaded, pre.client, pre.readable) == (False, False, False)
    with patch.object(
        matter_source,
        "preflight",
        return_value=matter_source.MatterPreflight(False, False, False),
    ):
        response = await _run(hass)
    check = _by_key(response)["matter_integration"]
    assert check["status"] == "problem"
    assert check["detail"] == "The Matter integration is not loaded."
    assert _status(response, "matter_fabric") == "skipped"
    assert _status(response, "thread_nodes") == "skipped"


async def test_matter_client_missing(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    with patch.object(
        matter_source,
        "preflight",
        return_value=matter_source.MatterPreflight(True, False, False),
    ):
        response = await _run(hass)
    assert (
        "client is not reachable" in _by_key(response)["matter_integration"]["detail"]
    )


def test_preflight_without_client(hass: HomeAssistant) -> None:
    pre = matter_source.preflight(hass)
    assert (pre.loaded, pre.client, pre.readable) == (False, False, False)
    assert "fabric" not in repr(pre).replace("MatterPreflight", "")


async def test_preflight_counts(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    _give_ipv6(fake_matter_client, 1)
    _give_ipv6(fake_matter_client, 2)
    # A node without a usable id is ignored, not counted.
    fake_matter_client.nodes.append(make_matter_node(True))  # type: ignore[arg-type]
    pre = matter_source.preflight(hass)
    assert (pre.thread_nodes, pre.ipv6_nodes, pre.unavailable) == (8, 2, 1)
    assert pre.fabric == FAKE_FABRIC
    assert FAKE_FABRIC not in repr(pre)


async def test_no_thread_nodes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_matter_client.nodes[:] = [
        n for n in fake_matter_client.nodes if n.node_id in (9, 10)
    ]
    response = await _run(hass)
    assert _status(response, "thread_nodes") == "warning"


async def test_thread_nodes_without_ipv6(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    response = await _run(hass)
    check = _by_key(response)["thread_nodes"]
    assert check["status"] == "warning"
    assert "falls back" in check["detail"]


@pytest.mark.parametrize(
    ("write_mode", "expected"), [(None, "warning"), (WRITE_MODE_API, "problem")]
)
async def test_fabric_unknown(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    write_mode: str | None,
    expected: str,
) -> None:
    if write_mode:
        hass.config_entries.async_update_entry(
            setup_integration, options={CONF_WRITE_MODE: write_mode}
        )
    with patch.object(matter_source, "_fabric_of", return_value=None):
        response = await _run(hass)
    assert _status(response, "matter_fabric") == expected


async def test_fabric_changed_since_records(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    store = setup_integration.runtime_data.store
    store._fabric = "00000000000000BB"
    store._other = {"00000000000000CC": object()}  # type: ignore[dict-item]
    response = await _run(hass)
    check = _by_key(response)["matter_fabric"]
    assert check["status"] == "warning"
    assert "1 earlier fabric" in check["detail"]
    assert "00000000000000BB" not in repr(response)


# ---------------------------------------------------------------- unifi checks


async def test_unifi_unreachable(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.info_exc = UnifiConnectionError("x")
    fake_unifi.calls.clear()
    response = await _run(hass)
    assert _status(response, "unifi_reachable") == "problem"
    for key in (
        "unifi_login",
        "certificate",
        "network_version",
        "client_list",
        "matter_node_list",
        "thread_networks",
        "unifi_role",
    ):
        assert _status(response, key) == "skipped", key
    assert fake_unifi.calls == ["info"]
    assert response["overall"] == "problem"


async def test_unifi_login_refused(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.info_exc = UnifiAuthError("x")
    response = await _run(hass)
    assert _status(response, "unifi_reachable") == "ok"
    assert _status(response, "unifi_login") == "problem"
    assert _status(response, "certificate") == "ok"
    assert _status(response, "client_list") == "skipped"


@pytest.mark.parametrize("exc", [UnifiRateLimited("x"), UnifiSessionExpired("x")])
async def test_unifi_login_throttled(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    exc: Exception,
) -> None:
    fake_unifi.info_exc = exc
    response = await _run(hass)
    assert _status(response, "unifi_login") == "warning"


async def test_certificate_changed_on_first_read(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.info_exc = UnifiCertificateChanged()
    response = await _run(hass)
    assert _status(response, "certificate") == "problem"
    assert _status(response, "unifi_login") == "skipped"
    # The doctor reports; it never starts a reauth or raises an issue.
    assert not list(setup_integration.async_get_active_flows(hass, {"reauth"}))
    assert ir.async_get(hass).async_get_issue(DOMAIN, "certificate_changed") is None


@pytest.mark.parametrize("attr", ["list_exc", "nodes_exc", "networks_exc"])
async def test_certificate_changed_on_a_later_read(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    attr: str,
) -> None:
    setattr(fake_unifi, attr, UnifiCertificateChanged())
    response = await _run(hass)
    assert _status(response, "certificate") == "problem"
    assert {c["key"] for c in response["checks"]} == set(CHECKS)


async def test_invalid_stored_fingerprint(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, data={**setup_integration.data, "fingerprint": "nope"}
    )
    response = await _run(hass)
    assert _status(response, "certificate") == "problem"


@pytest.mark.parametrize(("allow", "expected"), [(False, "problem"), (True, "warning")])
async def test_untested_version(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    allow: bool,
    expected: str,
) -> None:
    hass.config_entries.async_update_entry(
        setup_integration, options={OPT_ALLOW_UNTESTED_VERSION: allow}
    )
    fake_unifi.version = "12.0.1"
    response = await _run(hass)
    check = _by_key(response)["network_version"]
    assert check["status"] == expected
    assert "12.0.1 is untested" in check["detail"]


def test_clean_version_and_reason() -> None:
    assert clean_version("11.0.104") == "11.0.104"
    assert clean_version("11.0.104 [x](y)") == "unrecognised"
    assert clean_version(None) == "unrecognised"
    assert clean_reason("http_403") == "http_403"
    assert clean_reason("unknown_status:WEIRD") == "unknown_status"
    assert clean_reason("bad reason!") == "OTHER"
    assert clean_reason(None) == "OTHER"


async def test_client_list_states(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    clients = list(fake_unifi.clients)
    fake_unifi.clients = []
    assert _status(await _run(hass), "client_list") == "warning"
    fake_unifi.clients = clients
    fake_unifi.list_exc = UnifiAuthError("x")
    response = await _run(hass)
    assert _status(response, "client_list") == "problem"
    assert "UnifiAuthError" in _by_key(response)["client_list"]["detail"]


@pytest.mark.parametrize(
    ("exc", "write_mode", "node_list", "role"),
    [
        (None, None, "ok", "ok"),
        (None, WRITE_MODE_API, "ok", "ok"),
        (UnifiWriteUnsupported("http_403"), None, "warning", "warning"),
        (UnifiWriteUnsupported("http_404"), WRITE_MODE_API, "warning", "problem"),
        (UnifiWriteUnsupported("unexpected_response"), None, "warning", "skipped"),
        (UnifiConnectionError("x"), WRITE_MODE_API, "warning", "warning"),
    ],
)
async def test_node_list_and_role(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    exc: Exception | None,
    write_mode: str | None,
    node_list: str,
    role: str,
) -> None:
    if write_mode:
        hass.config_entries.async_update_entry(
            setup_integration, options={CONF_WRITE_MODE: write_mode}
        )
    fake_unifi.nodes_exc = exc
    response = await _run(hass)
    assert _status(response, "matter_node_list") == node_list
    assert _status(response, "unifi_role") == role


async def test_unknown_status_reason_is_cleaned(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.nodes_exc = UnifiWriteUnsupported("unknown_status:OTHER")
    response = await _run(hass)
    detail = _by_key(response)["matter_node_list"]["detail"]
    assert "UnifiWriteUnsupported, unknown_status" in detail
    assert "unknown_status:" not in detail


async def test_thread_network_states(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    assert _status(await _run(hass), "thread_networks") == "warning"
    _healthy(fake_unifi)
    response = await _run(hass)
    assert _by_key(response)["thread_networks"]["detail"] == (
        "Readable, 1 Thread network(s), 1 border router(s) online."
    )
    fake_unifi.networks_exc = UnifiConnectionError("x")
    assert _status(await _run(hass), "thread_networks") == "warning"


async def test_read_timeout_is_bounded(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    started = asyncio.Event()

    async def hang() -> None:
        started.set()
        await asyncio.Event().wait()

    fake_unifi.async_list_thread_clients = hang  # type: ignore[method-assign,assignment]
    task = hass.async_create_task(_run(hass))
    for _ in range(50):
        await asyncio.sleep(0)
    assert started.is_set()
    freezer.tick(timedelta(seconds=doctor.STEP_TIMEOUT + 1))
    for _ in range(50):
        await asyncio.sleep(0)
    response = await asyncio.wait_for(task, 5)
    check = _by_key(response)["client_list"]
    assert check["status"] == "problem"
    assert "TimeoutError" in check["detail"]
    assert _status(response, "matter_node_list") == "ok"


async def test_budget_is_bounded(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_unifi: FakeUnifiClient
) -> None:
    fake_unifi.calls.clear()
    with patch.object(doctor, "BUDGET", -1.0):
        response = await _run(hass)
    assert _status(response, "unifi_reachable") == "problem"
    assert "TimeoutError" in _by_key(response)["unifi_reachable"]["detail"]
    assert fake_unifi.calls == []
    assert BUDGET > doctor.STEP_TIMEOUT


# ------------------------------------------------------------ settings checks


@pytest.mark.parametrize(
    ("write_mode", "latched", "expected"),
    [
        (None, False, "ok"),
        (WRITE_MODE_API, False, "ok"),
        (WRITE_MODE_API, True, "problem"),
        (None, True, "warning"),
    ],
)
async def test_write_mode_and_latch(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    write_mode: str | None,
    latched: bool,
    expected: str,
) -> None:
    if write_mode:
        hass.config_entries.async_update_entry(
            setup_integration, options={CONF_WRITE_MODE: write_mode}
        )
    if latched:
        setup_integration.runtime_data.store._write_latch = {
            "reason": "unknown_status:ODD",
            "version": "11.0.104",
        }
    response = await _run(hass)
    check = _by_key(response)["write_mode"]
    assert check["status"] == expected
    if latched:
        assert "reason unknown_status)" in check["detail"]


@pytest.mark.parametrize(
    ("options", "paused", "auto", "credential"),
    [
        ({}, False, "ok", "ok"),
        ({OPT_AUTO_SYNC: True}, False, "ok", "ok"),
        (
            {OPT_AUTO_SYNC: True, CONF_WRITE_MODE: WRITE_MODE_API},
            False,
            "ok",
            "warning",
        ),
        (
            {OPT_AUTO_SYNC: True, CONF_WRITE_MODE: WRITE_MODE_API},
            True,
            "warning",
            "warning",
        ),
        ({CONF_WRITE_MODE: WRITE_MODE_API}, False, "ok", "ok"),
    ],
)
async def test_automatic_sync_and_credential(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    options: dict[str, Any],
    paused: bool,
    auto: str,
    credential: str,
) -> None:
    hass.config_entries.async_update_entry(setup_integration, options=options)
    if paused:
        setup_integration.runtime_data.store._auto_pause = {
            "reason": "failed",
            "code": "COMMISSIONING_REJECTED",
        }
    response = await _run(hass)
    assert _status(response, "automatic_sync") == auto
    assert _status(response, "site_admin_credential") == credential
    if options.get(OPT_AUTO_SYNC):
        assert "every 60 minutes" in _by_key(response)["automatic_sync"]["detail"]


async def test_stale_fabric_states(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    coordinator = setup_integration.runtime_data.coordinator
    assert _status(await _run(hass), "stale_fabric") == "skipped"
    report = SyncReport(created_at=dt_util.utcnow(), controller_version="11.0.104")
    coordinator.data = report
    assert _status(await _run(hass), "stale_fabric") == "skipped"
    coordinator.data = SyncReport(
        created_at=dt_util.utcnow(),
        controller_version="11.0.104",
        fabric_evidence=FabricEvidence(readable=5, nodes_total=6, stale=0),
    )
    assert _status(await _run(hass), "stale_fabric") == "ok"
    coordinator.data = SyncReport(
        created_at=dt_util.utcnow(),
        controller_version="11.0.104",
        fabric_evidence=FabricEvidence(readable=5, nodes_total=6, stale=2),
    )
    response = await _run(hass)
    check = _by_key(response)["stale_fabric"]
    assert check["status"] == "warning"
    assert "stale UniFi fabric on 2" in check["detail"]


# --------------------------------------------------------- not loaded, button


async def test_entry_not_loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    ha_nodes: dict[int, str],
) -> None:
    fake_unifi.login_exc = UnifiConnectionError("x")
    config_entry.add_to_hass(hass)
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=fake_unifi,
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    fake_unifi.calls.clear()
    checks = await async_run_doctor(hass)
    statuses = {c.key: c.status for c in checks}
    assert statuses["integration"] is CheckStatus.PROBLEM
    assert "setup_retry" in checks[0].detail
    assert statuses["matter_integration"] is CheckStatus.OK
    assert statuses["unifi_reachable"] is CheckStatus.SKIPPED
    assert statuses["stale_fabric"] is CheckStatus.SKIPPED
    assert statuses["write_mode"] is CheckStatus.OK
    assert fake_unifi.calls == []
    assert overall(checks) is CheckStatus.PROBLEM


async def test_entry_not_loaded_api_mode(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    checks = {c.key: c for c in await async_run_doctor(hass, config_entry)}
    assert "not known" in checks["write_mode"].detail


async def test_button_runs_the_doctor(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{setup_integration.entry_id}_doctor"
    )
    assert entity_id is not None
    entry = er.async_get(hass).async_get(entity_id)
    assert entry is not None and entry.entity_category == "diagnostic"
    fake_unifi.calls.clear()
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    assert "Overall:" in _notification(hass)
    assert_read_only(fake_unifi, fake_matter_client)


async def test_remove_entry_dismisses_doctor_notification(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    await _run(hass)
    assert DOCTOR_NOTIFICATION_ID in (
        persistent_notification._async_get_or_create_notifications(hass)
    )
    await hass.config_entries.async_remove(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert DOCTOR_NOTIFICATION_ID not in (
        persistent_notification._async_get_or_create_notifications(hass)
    )


def test_render_shows_hints_only_for_findings() -> None:
    checks = [
        Check("integration", CheckStatus.OK, "Fine.", "never shown", "x.md"),
        Check("write_mode", CheckStatus.WARNING, "Hm.", "Do this.", "safety-model.md"),
        Check("stale_fabric", CheckStatus.SKIPPED, "Later."),
    ]
    text = doctor.render(checks)
    assert "never shown" not in text and "x.md" not in text
    assert "Fix: Do this. [Docs](" in text
    assert "Overall: **warning**" in text
    assert overall([checks[2]]) is CheckStatus.OK
    assert timedelta(seconds=BUDGET) <= timedelta(minutes=2)


async def test_checked_version_is_ok_and_says_so(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    with (
        patch.object(doctor, "TESTED_NETWORK_VERSIONS", frozenset()),
        patch.object(
            doctor, "CONTRACT_CHECKED_NETWORK_VERSIONS", frozenset({"11.0.104"})
        ),
    ):
        response = await _run(hass)
    check = _by_key(response)["network_version"]
    assert check["status"] == "ok"
    assert "was checked automatically" in check["detail"]
    assert "not tested on it" in check["detail"]
    assert check["docs"].endswith("compatibility.md#checked-automatically")


# ------------------------------------------------------------------- drift


def _live_shape(fake_unifi: FakeUnifiClient) -> None:
    """One commissioned node more than there are clients, device count + 1."""
    clients = fake_unifi.clients
    fake_unifi.matter_nodes = [
        *commissioned_nodes(clients),
        replace(commissioned_nodes(clients[:1])[0], node_id=3000001, client_id=None),
    ]
    fake_unifi.thread_networks = [
        ThreadNetwork("ExampleThread", 15, len(clients) + 1, ext_pan_id=XPAN)
    ]


XPAN = "fd00db8000000001"


async def test_unifi_drift_counts_and_stays_read_only(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    _live_shape(fake_unifi)
    data = setup_integration.runtime_data
    issues = set(ir.async_get(hass).issues)
    options = dict(setup_integration.options)
    fake_matter_client.fabric_calls.clear()  # type: ignore[attr-defined]
    fake_unifi.calls.clear()
    with patch.object(
        type(data.store), "_async_save", side_effect=AssertionError("saved")
    ):
        response = await _run(hass)
    check = _by_key(response)["unifi_drift"]
    assert check["status"] == "warning"
    assert check["detail"] == (
        "6 of 6 UniFi Matter node(s) commissioned, 5 Thread client(s). "
        "1 commissioned without a Thread client, 1 network(s) whose device "
        "count differs from the client list, 0 on another channel. 0 not "
        "commissioned, 0 commissioned by another controller, 6 with an "
        "unknown controller."
    )
    assert check["docs"].endswith("thread-health.md#drift")
    # No new request: the drift check reuses the lists the doctor reads.
    assert set(fake_unifi.calls) == {"info", "list", "nodes", "networks"}
    assert_read_only(fake_unifi, fake_matter_client)
    assert set(ir.async_get(hass).issues) == issues
    assert dict(setup_integration.options) == options
    assert data.store.write_latch is None
    assert _leaks(str(response)) == []


@pytest.mark.parametrize(
    "missing", ["nodes_exc", "list_exc"], ids=["node_list", "client_list"]
)
async def test_unifi_drift_skipped_without_both_lists(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    missing: str,
) -> None:
    _live_shape(fake_unifi)
    setattr(fake_unifi, missing, UnifiWriteUnsupported("http_403"))
    assert _status(await _run(hass), "unifi_drift") == "skipped"


def _report_network(fake: FakeMatterClient, name: str, channel: int) -> None:
    for node in fake.nodes:
        node.node_data.attributes["0/53/2"] = name
        node.node_data.attributes["0/53/0"] = channel


async def test_ha_thread_dataset_states(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    _live_shape(fake_unifi)
    # The fake Matter nodes report no Thread network: nothing to compare.
    assert _status(await _run(hass), "ha_thread_dataset") == "skipped"
    _report_network(fake_matter_client, "ExampleThread", 15)
    response = await _run(hass)
    check = _by_key(response)["ha_thread_dataset"]
    assert check["status"] == "ok"
    assert check["detail"] == (
        "8 Matter Thread node(s) report a Thread network: 0 on a network UniFi "
        "does not list, 0 on another channel than UniFi lists. 0 report none."
    )
    _report_network(fake_matter_client, "ExampleThread", 20)
    check = _by_key(await _run(hass))["ha_thread_dataset"]
    assert check["status"] == "warning"
    assert "8 on another channel" in check["detail"]
    _report_network(fake_matter_client, "ElsewhereNet", 15)
    check = _by_key(await _run(hass))["ha_thread_dataset"]
    assert check["status"] == "warning"
    assert "8 on a network UniFi does not list" in check["detail"]
    # Counts only: never the network name.
    assert "ElsewhereNet" not in str(check) and "ExampleThread" not in str(check)
    fake_unifi.networks_exc = UnifiConnectionError("x")
    assert _status(await _run(hass), "ha_thread_dataset") == "skipped"
    assert_read_only(fake_unifi, fake_matter_client)


def test_doctor_does_not_import_the_thread_integration() -> None:
    for name in ("doctor.py", "drift.py", "health.py", "matter_source.py"):
        text = (DOCTOR_SOURCE.parent / name).read_text()
        assert "components.thread" not in text, name
        assert "otbr" not in text.lower(), name
