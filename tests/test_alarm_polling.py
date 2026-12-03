"""Tests for the dedicated alarm poll (coordinator.Mai70AlarmCoordinator):
its parked/parking-ended interval, and the "alarm" / "alarm_media"
events it feeds."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from client70mai.exceptions import MaiConnectionError

from custom_components.mai70.const import (
    ALARM_FAST_MAX_PARKED,
    ALARM_MEDIA_WAIT,
    ALARM_PARKING_ENDED_GRACE,
    ALARM_SCAN_INTERVAL_FAST,
    ALARM_SCAN_INTERVAL_SLOW,
    DOMAIN,
    POSITION_ACTIVE_MAX_AGE,
    POSITION_SCAN_INTERVAL_ACTIVE,
)
from custom_components.mai70.coordinator import (
    Mai70AlarmCoordinator,
    _alarm_scan_interval,
)

from .conftest import (
    DEVICE_ID,
    FakeMaiClient,
    alarm_item,
    file_detail,
    position_body,
    setup_integration,
)

NOW_MS = 1_789_318_035_096
MIN_MS = 60_000
PARKED_AGE_S = POSITION_ACTIVE_MAX_AGE.total_seconds() + 60
GRACE_MS = int(ALARM_PARKING_ENDED_GRACE.total_seconds() * 1000)


@pytest.mark.parametrize(
    ("parked_since", "ended", "pending", "expected"),
    [
        pytest.param(None, None, False, ALARM_SCAN_INTERVAL_SLOW, id="driving"),
        pytest.param(None, None, True, ALARM_SCAN_INTERVAL_FAST, id="driving-media-pending"),
        pytest.param(NOW_MS - 10 * MIN_MS, None, False, ALARM_SCAN_INTERVAL_FAST, id="parked"),
        pytest.param(
            NOW_MS - 60 * MIN_MS, NOW_MS - 5 * MIN_MS, False, ALARM_SCAN_INTERVAL_SLOW,
            id="parking-mode-ended",
        ),
        pytest.param(
            NOW_MS - 60 * MIN_MS, NOW_MS - 5 * MIN_MS, True, ALARM_SCAN_INTERVAL_FAST,
            id="parking-mode-ended-media-pending",
        ),
        pytest.param(
            NOW_MS - 50 * MIN_MS, NOW_MS - 50 * MIN_MS - GRACE_MS, False,
            ALARM_SCAN_INTERVAL_SLOW, id="shutdown-position-after-ended",
        ),
        pytest.param(
            NOW_MS - 10 * MIN_MS, NOW_MS - 120 * MIN_MS, False, ALARM_SCAN_INTERVAL_FAST,
            id="ended-in-earlier-parking-spell",
        ),
        pytest.param(
            NOW_MS - ALARM_FAST_MAX_PARKED.total_seconds() * 1000 - 1, None, False,
            ALARM_SCAN_INTERVAL_SLOW, id="parked-too-long",
        ),
    ],
)
def test_alarm_scan_interval(
    parked_since: Optional[float], ended: Optional[float], pending: bool, expected: timedelta
) -> None:
    assert _alarm_scan_interval(parked_since, ended, pending, NOW_MS) == expected


def _alarms(hass: HomeAssistant, entry) -> Mai70AlarmCoordinator:
    return hass.data[DOMAIN][entry.entry_id].alarm_coordinator


def _event_entity_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("event", DOMAIN, f"{DEVICE_ID}_alarm")
    assert entity_id
    return entity_id


def _capture_events(hass: HomeAssistant) -> List[Dict[str, Any]]:
    fired: List[Dict[str, Any]] = []

    @callback
    def _on_change(event: Event) -> None:
        new_state = event.data["new_state"]
        if new_state is not None and "event_type" in new_state.attributes:
            fired.append(dict(new_state.attributes))

    async_track_state_change_event(hass, [_event_entity_id(hass)], _on_change)
    return fired


async def _advance(hass: HomeAssistant, delta: timedelta) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + delta + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_existing_alarms_are_not_reported_on_startup(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.alarms[DEVICE_ID] = [alarm_item("old", age_s=3600)]
    entry = await setup_integration(hass, fake_client)
    fired = _capture_events(hass)

    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert fired == []
    assert _alarms(hass, entry).data[DEVICE_ID]["new_alarms"] == []


async def test_main_poll_no_longer_fetches_alarms(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    await setup_integration(hass, fake_client)
    # Only the alarm coordinator's first refresh.
    assert fake_client.call_count("get_device_alarm_list") == 1


async def test_alarm_then_picture_events(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=PARKED_AGE_S)
    entry = await setup_integration(hass, fake_client)
    alarms = _alarms(hass, entry)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1")]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_id"], e["cover_url"]) for e in fired] == [
        ("alarm", "a1", None)
    ]

    # Picture not there yet: nothing more.
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert len(fired) == 1

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", cover_url="https://x/c.jpg")]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_id"], e["cover_url"]) for e in fired[1:]] == [
        ("alarm_media", "a1", "https://x/c.jpg")
    ]

    # Reported once only.
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert len(fired) == 2


async def test_several_alarms_in_one_poll_each_fire(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=PARKED_AGE_S)
    await setup_integration(hass, fake_client)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [
        alarm_item("b", age_s=10, cover_url="https://x/b.jpg"),
        alarm_item("a", age_s=20, cover_url="https://x/a.jpg"),
    ]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_id"]) for e in fired] == [
        ("alarm", "a"),
        ("alarm", "b"),
    ]


async def test_parking_ended_alarm_slows_polling(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=3600)
    entry = await setup_integration(hass, fake_client)
    alarms = _alarms(hass, entry)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("end", alarm_type=108)]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_type"]) for e in fired] == [("alarm", 108)]
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW

    calls = fake_client.call_count("get_device_alarm_list")
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert fake_client.call_count("get_device_alarm_list") == calls


async def test_parking_ended_before_restart_keeps_slow_polling(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=3 * 3600)
    fake_client.alarms[DEVICE_ID] = [alarm_item("end", alarm_type=105, age_s=3600)]
    entry = await setup_integration(hass, fake_client)
    assert _alarms(hass, entry).update_interval == ALARM_SCAN_INTERVAL_SLOW


async def test_driving_polls_slowly_then_fast_once_parked(
    hass: HomeAssistant, fake_client: FakeMaiClient, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_integration(hass, fake_client)  # position 10 s old
    alarms = _alarms(hass, entry)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW

    # The car stops: its last position just ages, the position
    # coordinator's data doesn't change, yet the alarm poll speeds up
    # without waiting for its slow interval.
    calls = fake_client.call_count("get_device_alarm_list")
    freezer.tick(POSITION_ACTIVE_MAX_AGE)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST
    assert fake_client.call_count("get_device_alarm_list") == calls + 1


async def test_media_wait_expires(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)  # driving: slow
    alarms = _alarms(hass, entry)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1")]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert len(fired) == 1
    # Waiting for the picture polls fast even while driving.
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST

    later = __import__("time").monotonic() + ALARM_MEDIA_WAIT.total_seconds() + 1
    with patch("custom_components.mai70.coordinator.time.monotonic", return_value=later):
        await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", cover_url="https://x/c.jpg")]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert len(fired) == 1


async def test_failed_fetch_rereads_window(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=PARKED_AGE_S)
    await setup_integration(hass, fake_client)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = MaiConnectionError("down")
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", age_s=40, cover_url="https://x/c.jpg")]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [e["alarm_id"] for e in fired] == ["a1"]


async def test_boarding_alarm_is_flagged_and_not_awaited(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)  # driving: slow
    alarms = _alarms(hass, entry)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("in", event_status=2)]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert [(e["event_type"], e["alarm_id"], e["boarding"]) for e in fired] == [
        ("alarm", "in", True)
    ]
    # No picture will come: no fast polling for it.
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW


async def test_alarm_filed_as_boarding_later(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)  # driving: slow
    alarms = _alarms(hass, entry)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1")]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert [(e["event_type"], e["boarding"]) for e in fired] == [("alarm", False)]
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", event_status=2)]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_id"], e["boarding"]) for e in fired[1:]] == [
        ("alarm_boarding", "a1", True)
    ]
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW

    # Reported once only.
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert len(fired) == 2


def _videos(event: Dict[str, Any]) -> tuple:
    return tuple(
        event[f]
        for f in ("front_video_url", "rear_video_url", "front_cover_url", "rear_cover_url")
    )


async def test_picture_event_carries_video_urls(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=PARKED_AGE_S)
    entry = await setup_integration(hass, fake_client)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", video_file_ids=("f", "r"))]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    # No picture yet: no file lookup, empty video fields.
    assert _videos(fired[0]) == (None, None, None, None)
    assert fake_client.call_count("get_file_details") == 0

    fake_client.files = {"f": file_detail("f"), "r": file_detail("r")}
    fake_client.alarms[DEVICE_ID] = [
        alarm_item("a1", cover_url="https://x/c.jpg", video_file_ids=("f", "r"))
    ]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [e["event_type"] for e in fired] == ["alarm", "alarm_media"]
    assert _videos(fired[1]) == (
        "https://cos/f.mp4", "https://cos/r.mp4", "https://cos/f.jpg", "https://cos/r.jpg"
    )
    assert fake_client.call_count("get_file_details") == 1

    # Nothing pending: no more lookups or events.
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert len(fired) == 2
    assert fake_client.call_count("get_file_details") == 1
    assert not _alarms(hass, entry)._video_pending[DEVICE_ID]


async def test_late_video_fires_alarm_video(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)  # driving: slow
    alarms = _alarms(hass, entry)
    fired = _capture_events(hass)

    fake_client.files = {"f": file_detail("f"), "r": file_detail("r", ready=False)}
    fake_client.alarms[DEVICE_ID] = [
        alarm_item("a1", cover_url="https://x/c.jpg", video_file_ids=("f", "r"))
    ]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert [e["event_type"] for e in fired] == ["alarm"]
    assert _videos(fired[0]) == ("https://cos/f.mp4", None, "https://cos/f.jpg", None)
    # Waiting for the rear clip polls fast.
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST

    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert len(fired) == 1

    fake_client.files["r"] = file_detail("r")
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert [(e["event_type"], e["alarm_id"]) for e in fired[1:]] == [("alarm_video", "a1")]
    assert _videos(fired[1]) == (
        "https://cos/f.mp4", "https://cos/r.mp4", "https://cos/f.jpg", "https://cos/r.jpg"
    )
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW


async def test_video_wait_expires_without_new_urls(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)  # driving: slow
    alarms = _alarms(hass, entry)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [
        alarm_item("a1", cover_url="https://x/c.jpg", video_file_ids=("f", "r"))
    ]
    await _advance(hass, ALARM_SCAN_INTERVAL_SLOW)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_FAST

    later = __import__("time").monotonic() + ALARM_MEDIA_WAIT.total_seconds() + 1
    with patch("custom_components.mai70.coordinator.time.monotonic", return_value=later):
        await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert alarms.update_interval == ALARM_SCAN_INTERVAL_SLOW
    assert [e["event_type"] for e in fired] == ["alarm"]


async def test_alarm_without_attachment_skips_file_lookup(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.positions[DEVICE_ID] = position_body(age_s=PARKED_AGE_S)
    await setup_integration(hass, fake_client)
    fired = _capture_events(hass)

    fake_client.alarms[DEVICE_ID] = [alarm_item("a1", cover_url="https://x/c.jpg")]
    await _advance(hass, ALARM_SCAN_INTERVAL_FAST)
    assert _videos(fired[0]) == (None, None, None, None)
    assert fake_client.call_count("get_file_details") == 0
