"""MappingStore persistence: mappings, write latch and pending attempts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.unifi_matter_sync.const import ADD_PENDING_TTL, DOMAIN
from custom_components.unifi_matter_sync.store import MappingStore

KEY = f"{DOMAIN}.entry-1"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


async def test_round_trip(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.write_latch is None and store.pending_count == 0
    await store.async_update({"6": "1000100"})
    await store.async_latch_write("http_403", "11.0.104")
    await store.async_mark_pending("7", NOW, 1000101)
    await store.async_mark_pending("8", NOW)
    await hass.async_block_till_done()

    loaded = MappingStore(hass, "entry-1")
    await loaded.async_load()
    assert loaded.mappings == {"6": "1000100"}
    assert loaded.write_latch == {"reason": "http_403", "version": "11.0.104"}
    assert loaded.pending_unifi_nodes == {"7": 1000101}
    assert loaded.pending_count == 2
    assert loaded.pending_since("7", NOW + timedelta(minutes=5), ADD_PENDING_TTL)
    assert loaded.pending_since("7", NOW + ADD_PENDING_TTL, ADD_PENDING_TTL) is None
    stored = repr(hass_storage[KEY])
    for word in ("setup", "code", "password"):
        assert word not in stored

    assert await loaded.async_clear_write_latch() is True
    assert await loaded.async_clear_write_latch() is False
    await loaded.async_clear_pending("7")
    await loaded.async_clear_pending("missing")
    assert loaded.pending_unifi_nodes == {}
    await loaded.async_clear_pending()
    await loaded.async_clear_pending()
    assert loaded.pending_count == 0


async def test_load_tolerates_malformed_data(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": KEY,
        "data": {
            "mappings": {"1": "1000001", "2": 5},
            "write_latch": {"reason": "http_404"},
            "pending": {
                "3": {"since": "not a date"},
                "4": "2026-01-01T00:00:00+00:00",
                "5": {"since": "2026-01-01T00:00:00+00:00", "unifi_node_id": True},
            },
        },
    }
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.mappings == {"1": "1000001"}
    assert store.write_latch == {"reason": "http_404", "version": "unknown"}
    assert store.pending_count == 1
    assert store.pending_unifi_nodes == {}


async def test_load_v0_1_data(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": KEY,
        "data": {"mappings": {"4": "1000003"}},
    }
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.mappings == {"4": "1000003"}
    assert store.write_latch is None
