"""Issue 57: a lost add response adopts only the node that shows our code's suffix.

UniFi returns the setup code masked (seven asterisks and the last four
digits). It is compared only through an in memory keyed tag. Fakes and the
synthetic code only.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.unifi_matter_sync.const import CONF_WRITE_MODE, WRITE_MODE_API
from custom_components.unifi_matter_sync.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_matter_sync.unifi.api import (
    AddAttempt,
    AddResult,
    AddStatus,
    MatterNode,
    UnifiAddOutcomeUnknown,
    manual_code_tag,
    masked_code_tag,
)
from custom_components.unifi_matter_sync.unifi.client import parse_matter_node

from .fakes import (
    FAKE_MANUAL_CODE,
    FOREIGN_MASKED_CODE,
    OUR_CODE_TAG,
    OUR_MASKED_CODE,
    FakeSession,
    FakeUnifiClient,
    code_leaks,
    load_fixture,
)
from .test_unifi_add import Clock, history, login_ok, make, node, posts, share

# ------------------------------------------------------------------ the tag


def test_tag_matches_only_the_masked_suffix_of_the_same_code() -> None:
    assert OUR_CODE_TAG is not None
    assert masked_code_tag(OUR_MASKED_CODE) == OUR_CODE_TAG
    assert manual_code_tag("7391-582 6041") == OUR_CODE_TAG
    assert masked_code_tag(FOREIGN_MASKED_CODE) != OUR_CODE_TAG
    # The tag is a keyed hash: it holds no digit run of the code.
    assert code_leaks(OUR_CODE_TAG.replace("6041", "XXXX")) == []
    assert FAKE_MANUAL_CODE[-4:] not in OUR_CODE_TAG


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        6041,
        FAKE_MANUAL_CODE,  # unmasked: not the shape UniFi uses, never trusted
        "******6041",  # six asterisks
        "********6041",  # eight
        "*******604",
        "*******60411",
        "*******６０４１",  # non ASCII digits
        "xxxxxxx6041",
        " *******6041",
    ],
)
def test_other_shapes_have_no_tag(value: Any) -> None:
    assert masked_code_tag(value) is None


@pytest.mark.parametrize("code", [None, "", "123", "1111111111a", 73915826041])
def test_bad_manual_code_has_no_tag(code: Any) -> None:
    assert manual_code_tag(code) is None


def test_parsed_node_keeps_only_the_tag() -> None:
    record = {**load_fixture("unifi_matter_node_queued.json")}
    record["setup_code"] = OUR_MASKED_CODE
    parsed = parse_matter_node(record)
    assert parsed.setup_code_tag == OUR_CODE_TAG
    assert "6041" not in repr(parsed)
    assert "setup_code" not in repr(parsed)
    # The tag does not take part in comparisons.
    assert parsed == parse_matter_node({**record, "setup_code": FOREIGN_MASKED_CODE})


# ------------------------------------------------------ client: in-run adopt


@pytest.mark.parametrize(
    "lost", [aiohttp.ServerDisconnectedError(), TimeoutError()], ids=["reset", "tmo"]
)
async def test_lost_response_foreign_node_is_never_adopted(lost: Exception) -> None:
    # Our POST never arrived; someone adds another device by hand meanwhile.
    clock = Clock()
    foreign = node("COMMISSIONED", node_id=1000500, setup_code=FOREIGN_MASKED_CODE)
    session = FakeSession(
        [login_ok(), history(), lost, *[history(foreign) for _ in range(80)]]
    )
    attempt = AddAttempt()
    result = await make(session, clock).async_add_matter_device(
        share(seconds=60), "n", attempt
    )
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id is None
    assert attempt.node_id is None
    assert attempt.post_sent is True
    assert len(posts(session)) == 1


async def test_lost_response_our_node_is_adopted_beside_a_foreign_one() -> None:
    clock = Clock()
    foreign = node("COMMISSIONING", node_id=1000500, setup_code=FOREIGN_MASKED_CODE)
    ours = node("COMMISSIONED", node_id=1000501)
    session = FakeSession(
        [
            login_ok(),
            history(),
            aiohttp.ServerDisconnectedError(),
            history(foreign),
            history(foreign, ours),
        ]
    )
    result = await make(session, clock).async_add_matter_device(share(), "n")
    assert result.status is AddStatus.COMMISSIONED
    assert result.node_id == 1000501
    assert len(posts(session)) == 1


async def test_lost_response_node_without_a_mask_is_never_adopted() -> None:
    clock = Clock()
    unmasked = node("COMMISSIONED", node_id=1000502, setup_code=None)
    session = FakeSession(
        [
            login_ok(),
            history(),
            aiohttp.ServerDisconnectedError(),
            *[history(unmasked) for _ in range(80)],
        ]
    )
    result = await make(session, clock).async_add_matter_device(share(seconds=30), "n")
    assert result.status is AddStatus.TIMEOUT
    assert result.node_id is None


async def test_two_nodes_with_our_suffix_are_ambiguous() -> None:
    clock = Clock()
    session = FakeSession(
        [
            login_ok(),
            history(),
            aiohttp.ServerDisconnectedError(),
            history(node(node_id=1000503), node(node_id=1000504)),
        ]
    )
    with pytest.raises(UnifiAddOutcomeUnknown) as err:
        await make(session, clock).async_add_matter_device(share(), "n")
    assert err.value.reason == "reconcile_ambiguous"


# ----------------------------------------------------- sync: later reconcile


@pytest.fixture
async def api_entry(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> MockConfigEntry:
    hass.config_entries.async_update_entry(
        setup_integration, options={CONF_WRITE_MODE: WRITE_MODE_API}
    )
    await hass.async_block_till_done()
    return setup_integration


def _unifi_node(node_id: int, created_ms: int, tag: str | None) -> MatterNode:
    return MatterNode(
        node_id,
        str(node_id),
        "COMMISSIONED",
        None,
        created_ms,
        None,
        setup_code_tag=tag,
    )


async def _lost_add(entry: MockConfigEntry, fake: FakeUnifiClient) -> Any:
    fake.add_outcomes = [
        AddResult(success=False, node_id=None, status=AddStatus.TIMEOUT)
    ]
    await entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    return entry.runtime_data.store.pending["6"]


async def test_reconcile_foreign_node_in_range_stays_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    pending = await _lost_add(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    # The probe scenario: a device added by hand 4 minutes later.
    fake_unifi.matter_nodes = [
        _unifi_node(1000600, since_ms + 240_000, masked_code_tag(FOREIGN_MASKED_CODE))
    ]
    result = await api_entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert [d.outcome.value for d in result.devices] == ["pending_retry"]
    assert store.added == {}
    assert "6" not in store.mappings
    assert store.pending["6"].unresolved is True
    assert store.pending["6"].unifi_node_id is None


async def test_reconcile_adopts_our_node_beside_a_foreign_one(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    pending = await _lost_add(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [
        _unifi_node(1000600, since_ms + 2_000, masked_code_tag(FOREIGN_MASKED_CODE)),
        _unifi_node(1000601, since_ms + 3_000, OUR_CODE_TAG),
    ]
    await api_entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert store.added["6"].unifi_node_id == 1000601
    assert store.mappings.get("6") == "1000601"


async def test_reconcile_after_restart_cannot_verify_and_stays_blocked(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
) -> None:
    pending = await _lost_add(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    manager = api_entry.runtime_data.sync_manager
    manager._code_tags.clear()  # what a restart leaves: nothing in memory
    fake_unifi.matter_nodes = [_unifi_node(1000601, since_ms + 3_000, OUR_CODE_TAG)]
    await manager.async_apply(None, confirm=True)
    store = api_entry.runtime_data.store
    assert store.added == {}
    assert store.pending["6"].unresolved is True


async def test_no_digit_of_the_code_is_stored_logged_or_in_diagnostics(
    hass: HomeAssistant,
    api_entry: MockConfigEntry,
    fake_unifi: FakeUnifiClient,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    pending = await _lost_add(api_entry, fake_unifi)
    since_ms = int(pending.since.timestamp() * 1000)
    fake_unifi.matter_nodes = [
        _unifi_node(1000600, since_ms + 2_000, masked_code_tag(FOREIGN_MASKED_CODE)),
        _unifi_node(1000601, since_ms + 3_000, OUR_CODE_TAG),
    ]
    response = await api_entry.runtime_data.sync_manager.async_apply(None, confirm=True)
    await hass.async_block_till_done()
    stored = json.dumps(
        {k: v for k, v in hass_storage.items() if k.startswith("unifi_matter_sync")}
    )
    diag = json.dumps(
        await async_get_config_entry_diagnostics(hass, api_entry), default=str
    )
    for text in (stored, diag, caplog.text, repr(response)):
        assert code_leaks(text) == []
        assert str(OUR_CODE_TAG) not in text
    assert "setup_code" not in stored
