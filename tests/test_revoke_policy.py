"""Issues 36 and 59: revoke only when provably safe; unload ordering. Fakes only."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_matter_sync import matter_source
from custom_components.unifi_matter_sync.const import (
    CONF_WRITE_MODE,
    DOMAIN,
    OPT_AUTO_SYNC,
    WRITE_MODE_API,
)
from custom_components.unifi_matter_sync.unifi.api import (
    AddAttempt,
    UnifiAddOutcomeUnknown,
    UnifiSessionExpired,
)
from custom_components.unifi_matter_sync.unifi.client import UnifiClient

from .fakes import (
    FAKE_FINGERPRINT,
    FAKE_MANUAL_CODE,
    FAKE_PASSWORD,
    FakeAdd,
    FakeMatterClient,
    FakeResponse,
    FakeSession,
    FakeUnifiClient,
    code_leaks,
    load_fixture,
)

NODES = "/proxy/network/v2/api/site/default/matter/nodes"


async def _write(hass: HomeAssistant) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "sync",
        {"dry_run": False, "confirm": True},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    return dict(response)


def _outcomes(response: dict[str, Any]) -> list[str]:
    return [r["outcome"] for r in response["results"]]


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


# ------------------------------------------------- unknown outcome: no revoke


@pytest.mark.parametrize(
    "scripted",
    [
        # Session expired on the first poll, nothing seen yet.
        FakeAdd(
            UnifiAddOutcomeUnknown(
                "UnifiSessionExpired", None, cause=UnifiSessionExpired()
            ),
            post_sent=True,
        ),
        # Lost response, polls failed: unknown, no node, no status.
        FakeAdd(UnifiAddOutcomeUnknown("UnifiConnectionError"), post_sent=True),
        # Several new nodes: ambiguous.
        FakeAdd(UnifiAddOutcomeUnknown("reconcile_ambiguous"), post_sent=True),
        # A closed session while polling, mapped by the client.
        FakeAdd(UnifiAddOutcomeUnknown("RuntimeError", 1000101), post_sent=True),
    ],
)
async def test_unknown_outcome_with_window_open_is_never_revoked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    caplog: pytest.LogCaptureFixture,
    scripted: FakeAdd,
) -> None:
    caplog.set_level(logging.INFO)
    fake_unifi.add_outcomes = [scripted]
    response = await _write(hass)
    assert _outcomes(response) == ["outcome_unknown"]
    assert fake_matter_client.revoke_calls == []
    assert "window left to expire by itself" in caplog.text
    assert api_entry.runtime_data.store.pending["6"].unresolved is True


async def test_refused_before_processing_is_revoked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    # A 401 on the POST and the re-login throttled: not processed.
    fake_unifi.add_outcomes = [FakeAdd(UnifiSessionExpired(), post_sent=False)]
    response = await _write(hass)
    assert _outcomes(response) == ["error"]
    assert fake_matter_client.revoke_calls == [6]
    assert api_entry.runtime_data.store.pending == {}


async def test_cancel_before_post_is_revoked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
) -> None:
    fake_unifi.add_outcomes = [FakeAdd(asyncio.CancelledError(), post_sent=False)]
    manager = api_entry.runtime_data.sync_manager
    with pytest.raises(asyncio.CancelledError):
        await manager.async_apply(None, confirm=True)
    assert fake_matter_client.revoke_calls == [6]
    assert api_entry.runtime_data.store.pending == {}


async def test_no_revoke_once_the_window_expired(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Nothing was sent, but the window is already over: a revoke is pointless.
    async def late() -> None:
        freezer.tick(timedelta(seconds=301))

    fake_unifi.on_add = late
    fake_unifi.add_outcomes = [FakeAdd(UnifiSessionExpired(), post_sent=False)]
    await _write(hass)
    assert fake_matter_client.revoke_calls == []


async def test_cancel_after_accepted_post_before_first_poll(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    ha_nodes: dict[int, str],
    fake_matter_client: FakeMatterClient,
) -> None:
    # Real client: the POST is answered 202 with a node id, then the run is
    # cancelled while waiting for the first poll. UniFi may be commissioning:
    # no revoke, and the attempt stays unresolved with its node id.
    clients = load_fixture("unifi_active_clients.json")
    history = load_fixture("unifi_matter_nodes.json")
    queued = load_fixture("unifi_matter_node_queued.json")
    session = FakeSession(
        [
            FakeResponse(200, headers={"x-csrf-token": "csrf-1"}),  # setup login
            FakeResponse(200, load_fixture("unifi_sysinfo.json")),
            FakeResponse(200, clients),
            FakeResponse(200, history),  # plan: node list
            FakeResponse(200, clients),  # fresh re-match
            FakeResponse(200, history),  # fresh re-match: strict node list
            FakeResponse(200, history),  # client snapshot before the POST
            FakeResponse(202, queued),  # the add POST, accepted
        ]
    )
    client = UnifiClient(
        session,  # type: ignore[arg-type]
        host="192.0.2.1",
        port=443,
        username="ha-matter-sync",
        password=FAKE_PASSWORD,
        site="default",
        fingerprint=FAKE_FINGERPRINT,
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    with patch(
        "custom_components.unifi_matter_sync.async_create_unifi_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    manager = config_entry.runtime_data.sync_manager
    task = hass.async_create_task(manager.async_apply(None, confirm=True))
    for _ in range(500):
        await asyncio.sleep(0)
        if session.responses == []:
            break
    assert session.responses == []  # the POST was answered
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    posts = [
        r
        for r in session.requests
        if r["method"] == "POST" and urlsplit(r["url"]).path == NODES
    ]
    assert len(posts) == 1
    assert fake_matter_client.revoke_calls == []
    pending = config_entry.runtime_data.store.pending["6"]
    assert pending.unresolved is True
    assert pending.unifi_node_id == queued["node_id"]


# --------------------------------------------------- honest revoke log lines


async def test_window_not_open_is_logged_as_already_closed(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    class WindowNotOpen(Exception):
        cluster_status = 4

    class Closed:
        def get_nodes(self) -> list[object]:
            return []

        async def revoke_commissioning(self, node_id: int) -> None:
            raise WindowNotOpen

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=Closed())
    )
    assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert "revoke not needed: window already closed" in caplog.text
    assert "revoke unsupported" not in caplog.text
    assert "revoke failed" not in caplog.text


@pytest.mark.parametrize(
    "message",
    [
        f"synthetic status WindowNotOpen {FAKE_MANUAL_CODE}",
        "Command failed: window_not_open",
    ],
)
async def test_window_not_open_text_is_matched_but_never_logged(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    message: str,
) -> None:
    caplog.set_level(logging.DEBUG)

    class SendOnly:
        def get_nodes(self) -> list[object]:
            return []

        async def send_device_command(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError(message)

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=SendOnly())
    )
    with patch.object(matter_source, "_build_revoke_command", return_value="cmd"):
        assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert "window already closed" in caplog.text
    assert message not in caplog.text
    assert code_leaks(caplog.text) == []


async def test_unsupported_and_failed_are_distinct(
    hass: HomeAssistant,
    matter_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    class Bare:
        def get_nodes(self) -> list[object]:
            return []

    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    class Broken(Bare):
        async def revoke_commissioning(self, node_id: int) -> None:
            raise Hostile

    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=Bare())
    )
    assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert "revoke unsupported: no revoke command available" in caplog.text
    caplog.clear()
    matter_entry.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=Broken())
    )
    assert await matter_source.async_revoke_commissioning(hass, 1) is False
    assert "revoke failed: Hostile" in caplog.text
    assert "revoke unsupported" not in caplog.text


# ------------------------------------------------------------ unload ordering


@pytest.mark.usefixtures("single_auto_observation")
async def test_unload_stops_an_automatic_add_before_the_session_closes(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    fake_matter_client: FakeMatterClient,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    hass.config_entries.async_update_entry(
        setup_integration,
        options={CONF_WRITE_MODE: WRITE_MODE_API, OPT_AUTO_SYNC: True},
    )
    await hass.async_block_till_done()
    hold = asyncio.Event()  # the add never finishes on its own
    fake_unifi.on_add = hold.wait
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    for _ in range(100):
        await hass.async_block_till_done()
        if "add" in fake_unifi.calls:
            break
        await asyncio.sleep(0)
    assert "add" in fake_unifi.calls
    task = setup_integration.runtime_data.auto_sync._task
    assert task is not None and not task.done()
    seen: list[bool] = []
    close = fake_unifi.async_close

    async def recording_close() -> None:
        seen.append(task.done())
        await close()

    fake_unifi.async_close = recording_close  # type: ignore[method-assign]
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()
    # The run was over before the session was closed.
    assert seen == [True]
    assert task.cancelled()
    assert "RuntimeError" not in caplog.text
    assert "Automatic sync run failed" not in caplog.text


async def test_shutdown_without_a_run_is_quiet(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    auto = setup_integration.runtime_data.auto_sync
    await auto.async_shutdown()
    await auto.async_shutdown()
    assert auto.scheduled is False


async def test_shutdown_warns_when_a_run_does_not_stop(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    freezer: FrozenDateTimeFactory,
) -> None:
    from custom_components.unifi_matter_sync import autosync

    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            with suppress(asyncio.CancelledError):
                await release.wait()

    auto = setup_integration.runtime_data.auto_sync
    auto._task = hass.async_create_background_task(stubborn(), "stubborn")
    await asyncio.sleep(0)
    shutdown = hass.async_create_task(auto.async_shutdown())
    for _ in range(10):
        await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=autosync.SHUTDOWN_TIMEOUT + 1))
    await asyncio.wait_for(shutdown, 5)
    assert "Automatic sync run did not stop in time" in caplog.text
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)


# ------------------------------------- client: non UniFi errors after the POST


async def test_closed_session_on_the_post_is_outcome_unknown() -> None:
    from .test_unifi_add import Clock, history, login_ok, make, share

    session = FakeSession([login_ok(), history(), RuntimeError("Session is closed")])
    attempt = AddAttempt()
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n", attempt)
    assert err.value.reason == "RuntimeError"
    # It cannot be proven that the POST was not processed.
    assert attempt.post_sent is True
    assert code_leaks(str(err.value)) == []


async def test_closed_session_while_polling_is_outcome_unknown() -> None:
    from .test_unifi_add import Clock, history, login_ok, make, node, share

    session = FakeSession(
        [
            login_ok(),
            history(),
            FakeResponse(202, node("QUEUED")),
            RuntimeError("Session is closed"),
        ]
    )
    attempt = AddAttempt()
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, Clock()).async_add_matter_device(share(), "n", attempt)
    assert err.value.reason == "RuntimeError"
    assert err.value.node_id == attempt.node_id is not None
    assert attempt.post_sent is True
