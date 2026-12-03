"""Alarm event platform for the 70mai integration.

get_device_alarm_list()'s item schema is now confirmed (see
client70mai.client.MaiClient), but the exact meaning of each numeric
`alramType` code isn't (101 is confirmed as a collision alarm, 105/108 as
parking mode ending; others are unconfirmed guesses), so this fires a
generic "alarm" event type per new alarm rather than mapping codes to
specific, possibly-wrong event names. The confirmed fields (type code,
time, GPS, media URLs) are exposed directly on the event data, plus the
raw alarm dict for anyone who wants the rest.

An alarm usually reaches the cloud a few minutes before its picture. Such
an alarm fires "alarm" right away with empty media URLs, then
"alarm_media" with the same alarm_id once the picture is there (if it
shows up within const.ALARM_MEDIA_WAIT). An event with the picture also
carries the signed URLs of the alarm's front/rear video clips and their
covers (front_video_url, rear_video_url, front_cover_url,
rear_cover_url) when the cloud has them by then; if it doesn't,
"alarm_video" follows with the same alarm_id once it does. An alarm the cloud files as
someone getting into the car (const.ALARM_EVENT_STATUS_BOARDING) never
gets one: its "alarm" event says so with boarding: true, or, if it was
still uploading when first reported, "alarm_boarding" follows instead of
"alarm_media".
"""
from __future__ import annotations

from typing import Any, Dict

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import (
    ALARM_VIDEO_FIELDS,
    Mai70AlarmCoordinator,
    Mai70Coordinator,
    alarm_is_boarding,
)
from .entity import Mai70Entity, async_setup_dynamic_entities

EVENT_ALARM = "alarm"
EVENT_ALARM_MEDIA = "alarm_media"
EVENT_ALARM_BOARDING = "alarm_boarding"
EVENT_ALARM_VIDEO = "alarm_video"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: Mai70Coordinator = hass.data[DOMAIN][entry.entry_id]
    alarm_coordinator = coordinator.alarm_coordinator
    async_setup_dynamic_entities(
        alarm_coordinator,
        async_add_entities,
        entity_factory=lambda device_id: Mai70AlarmEvent(alarm_coordinator, device_id),
    )


def _event_data(alarm: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "alarm_id": alarm["alarm_id"],
        "alarm_type": alarm.get("alarm_type"),
        "happen_time": alarm.get("happen_time"),
        "latitude": alarm.get("latitude"),
        "longitude": alarm.get("longitude"),
        "picture_url": alarm.get("picture_url"),
        "video_url": alarm.get("video_url"),
        "cover_url": alarm.get("cover_url"),
        **{field: alarm.get(field) for field in ALARM_VIDEO_FIELDS},
        "boarding": alarm_is_boarding(alarm),
        "raw": alarm["raw"],
    }


class Mai70AlarmEvent(Mai70Entity, EventEntity):
    """Fires once for each new dashcam alarm observed, and once more when
    the picture of an alarm first reported without one shows up, or when
    such an alarm turns out to be someone getting into the car, or when
    the video clips of an alarm reported with its picture show up."""

    _attr_translation_key = "alarm"
    _attr_name = None
    _attr_event_types = [
        EVENT_ALARM,
        EVENT_ALARM_MEDIA,
        EVENT_ALARM_BOARDING,
        EVENT_ALARM_VIDEO,
    ]
    _attr_icon = "mdi:bell-alert-outline"

    def __init__(self, coordinator: Mai70AlarmCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_alarm"

    @callback
    def _handle_coordinator_update(self) -> None:
        # Each _trigger_event only sets the entity's state; the state
        # write in super() is what HA sees, so several alarms in one poll
        # each need their own write.
        events = [
            (EVENT_ALARM, alarm) for alarm in self._device_data.get("new_alarms", [])
        ] + [
            (EVENT_ALARM_MEDIA, alarm)
            for alarm in self._device_data.get("media_alarms", [])
        ] + [
            (EVENT_ALARM_BOARDING, alarm)
            for alarm in self._device_data.get("boarding_alarms", [])
        ] + [
            (EVENT_ALARM_VIDEO, alarm)
            for alarm in self._device_data.get("video_alarms", [])
        ]
        for event_type, alarm in events[:-1]:
            self._trigger_event(event_type, _event_data(alarm))
            self.async_write_ha_state()
        if events:
            event_type, alarm = events[-1]
            self._trigger_event(event_type, _event_data(alarm))
        super()._handle_coordinator_update()
