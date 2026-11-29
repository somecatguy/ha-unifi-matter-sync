"""MappingStore persistence: mappings, add records, latch, pending, history."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.unifi_matter_sync.const import ADD_PENDING_TTL, DOMAIN
from custom_components.unifi_matter_sync.store import MappingStore, PendingAttempt

KEY = f"{DOMAIN}.entry-1"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


async def test_round_trip(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.write_latch is None and store.pending_count == 0
    assert store.has_write_history is False
    await store.async_update({"4": "1000003"})
    await store.async_latch_write("http_403", "11.0.104")
    await store.async_set_pending("7", PendingAttempt(NOW, 1000101, unresolved=True))
    await store.async_set_pending("8", PendingAttempt(NOW, None, unresolved=False))
    await store.async_record_added("6", NOW, 1000100, "11.0.104", "1000100")
    await store.async_record_added("9", NOW, 1000102, "11.0.104", None)
    await store.async_mark_write_history()
    await store.async_mark_write_history()
    await hass.async_block_till_done()

    loaded = MappingStore(hass, "entry-1")
    await loaded.async_load()
    assert loaded.mappings == {"4": "1000003", "6": "1000100"}
    assert loaded.write_latch == {"reason": "http_403", "version": "11.0.104"}
    assert loaded.pending == {
        "7": PendingAttempt(NOW, 1000101, unresolved=True),
        "8": PendingAttempt(NOW, None, unresolved=False),
    }
    assert set(loaded.added) == {"6", "9"}
    assert loaded.added["9"].unifi_node_id == 1000102
    assert loaded.added["6"].version == "11.0.104"
    assert loaded.has_write_history is True
    later = NOW + ADD_PENDING_TTL + timedelta(minutes=1)
    # Unresolved never expires; resolved expires after the TTL.
    assert loaded.is_blocked("7", later, ADD_PENDING_TTL) is True
    assert loaded.is_blocked("8", NOW + timedelta(minutes=5), ADD_PENDING_TTL)
    assert loaded.is_blocked("8", later, ADD_PENDING_TTL) is False
    assert loaded.is_blocked("missing", later, ADD_PENDING_TTL) is False
    stored = repr(hass_storage[KEY])
    for word in ("setup", "code", "password"):
        assert word not in stored

    assert await loaded.async_clear_write_latch() is True
    assert await loaded.async_clear_write_latch() is False
    # N2: clears are per device only.
    await loaded.async_clear_pending("7")
    await loaded.async_clear_pending("missing")
    await loaded.async_clear_pending()
    assert set(loaded.pending) == {"8"}
    # A mapping whose client is still active is kept; a stale one goes.
    await loaded.async_clear_add_records(["6", "9"], ["1000100"])
    assert set(loaded.added) == set() and loaded.mappings == {
        "4": "1000003",
        "6": "1000100",
    }
    await loaded.async_clear_add_records(["4"], None)  # unknown list: keep
    assert loaded.mappings["4"] == "1000003"
    await loaded.async_clear_add_records(["4", "6"], [])
    assert loaded.mappings == {}
    await loaded.async_clear_add_records(["4"], [])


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
            "added": {
                "6": "nope",
                "7": {"added_at": None},
                "8": {"added_at": "2026-01-01T00:00:00+00:00", "version": 3},
            },
            "write_history": "yes",
        },
    }
    store = MappingStore(hass, "entry-1")
    await store.async_load()
    assert store.mappings == {"1": "1000001"}
    assert store.write_latch == {"reason": "http_404", "version": "unknown"}
    # Missing "unresolved" means unresolved: the safe default.
    assert store.pending == {"5": PendingAttempt(NOW, None, unresolved=True)}
    assert set(store.added) == {"8"} and store.added["8"].version is None
    assert store.has_write_history is False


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
    assert store.has_write_history is False
