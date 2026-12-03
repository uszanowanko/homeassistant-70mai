"""Shared fixtures: a network-free stand-in for client70mai.MaiClient and a
helper that sets the integration up against it."""
from __future__ import annotations

import json
import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from client70mai.exceptions import MaiNotAuthenticatedError

from custom_components.mai70.const import CONF_UUID, DOMAIN

DEVICE_ID = "dev1"
DEVICE_NAME = "Car"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/mai70 in every test."""
    yield


def ok(body: Any) -> Dict[str, Any]:
    """A successful MaiCommonResult envelope."""
    return {"error": False, "errorCode": 0, "errorMessage": None, "resultBodyObject": body}


def battery_bucket(mv: int, ts_ms: int, key_index: str = "1.4") -> Dict[str, Any]:
    """One getDeviceStatusHistoryDaily bucket (confirmed field names)."""
    return {
        "keyIndex": key_index,
        "timeGap": 3600,
        "max": mv,
        "maxTs": ts_ms,
        "min": mv,
        "minTs": ts_ms,
        "latest": mv,
        "latestTs": ts_ms,
    }


def position_body(
    lat: str = "45.676380",
    lng: str = "9.207113",
    age_s: float = 10,
    park_pic_url: Optional[str] = None,
) -> Dict[str, Any]:
    """getPosition's confirmed resultBodyObject, with lastUpdateTime
    `age_s` seconds in the past."""
    return {
        "status": 2,
        "position": {
            "coordinatesLat": lat,
            "coordinatesLng": lng,
            "lastUpdateTime": int((time.time() - age_s) * 1000),
            "parkPicUrl": park_pic_url,
            "parkPicLastUpdateTime": None,
            "parkingPhotoSwitch": 0,
        },
    }


def alarm_item(
    alarm_id: str,
    alarm_type: int = 101,
    age_s: float = 5,
    cover_url: Optional[str] = None,
    event_status: Optional[int] = None,
    video_file_ids: Optional[Tuple[str, str]] = None,
) -> Dict[str, Any]:
    """One getDeviceAlarmList item (confirmed field names), happened
    `age_s` seconds ago. A collision alarm's coverUrl is empty (and
    eventStatus 1) until its picture is uploaded (eventStatus 3);
    eventStatus 2 means someone getting into the car (no picture ever).
    video_file_ids = (front, rear) userspaceFileIds for its "attachment"
    (a JSON string, as observed)."""
    if event_status is None:
        event_status = 3 if cover_url else 1
    return {
        "id": alarm_id,
        "alramType": alarm_type,
        "happenTime": int((time.time() - age_s) * 1000),
        "coordinatesLat": "45.676380",
        "coordinatesLng": "9.207113",
        "eventStatus": event_status,
        "sychronized": 1 if cover_url else 0,
        "coverUrl": cover_url,
        "pictureUrl": None,
        "videoUrl": None,
        "attachment": json.dumps(
            [
                {"key": "front_video", "userspaceFileId": video_file_ids[0]},
                {"key": "backend_video", "userspaceFileId": video_file_ids[1]},
            ]
        )
        if video_file_ids
        else None,
    }


def file_detail(file_id: str, ready: bool = True) -> Dict[str, Any]:
    """One getFileDetails record (confirmed field names); mainUrl is
    empty while the clip isn't uploaded yet."""
    return {
        "fileId": file_id,
        "fileStatus": 3 if ready else 1,
        "mainUrl": f"https://cos/{file_id}.mp4" if ready else None,
        "videoCoverUrl": f"https://cos/{file_id}.jpg" if ready else None,
    }


class FakeMaiClient:
    """Stands in for client70mai.MaiClient. login/getAllDeviceForUser/
    getPosition return what the test sets on `devices`/`positions`; every
    other endpoint returns an empty successful envelope, which the
    coordinator treats as "no data" for that entity.

    A `positions` value can also be an Exception (raised) or a full
    envelope dict with "error": True (returned as-is).
    """

    def __init__(self) -> None:
        self.token: Optional[str] = None
        self.login_delay_s = 0.0
        self.login_calls = 0
        self.login_device_types: List[int] = []
        # Which accountUser field getAllUserInfo reports this session's
        # token in, or None for an error envelope.
        self.token_field: Optional[str] = "userToken"
        self.devices: List[Dict[str, Any]] = [{"deviceId": DEVICE_ID, "nickName": DEVICE_NAME}]
        self.positions: Dict[str, Any] = {DEVICE_ID: position_body()}
        # getDeviceStatusHistoryDaily buckets per (device_id, date); a day
        # that isn't listed returns an empty list.
        self.battery_history: Dict[Tuple[str, date], Any] = {}
        # getDeviceAlarmList items per device, returned whatever the
        # requested time range (the coordinator dedupes by id).
        self.alarms: Dict[str, Any] = {}
        # getFileDetails records per userspace file id; ids not listed
        # are left out of the response.
        self.files: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Tuple[str, tuple]] = []

    def call_count(self, name: str) -> int:
        return sum(1 for call_name, _ in self.calls if call_name == name)

    def login(self, email: str, plain_password: str, device_type: int = 3) -> Dict[str, Any]:
        self.login_calls += 1
        self.login_device_types.append(device_type)
        if self.login_delay_s:
            time.sleep(self.login_delay_s)
        self.token = "token"
        return ok({"token": self.token})

    def _require_token(self) -> None:
        if not self.token:
            raise MaiNotAuthenticatedError("not logged in")

    def get_all_device_for_user(self, *args: Any) -> Dict[str, Any]:
        self.calls.append(("get_all_device_for_user", args))
        self._require_token()
        return ok(self.devices)

    def get_position(self, device_id: str) -> Dict[str, Any]:
        self.calls.append(("get_position", (device_id,)))
        self._require_token()
        result = self.positions.get(device_id)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict) and result.get("error"):
            return result
        return ok(result)

    def get_device_status_history_daily(
        self, device_id: str, year: int, month: int, day: int, *args: Any
    ) -> Dict[str, Any]:
        self.calls.append(("get_device_status_history_daily", (device_id, year, month, day, *args)))
        self._require_token()
        # Keyed (device_id, date, keyIndex); (device_id, date) means "1.4".
        day_key = (device_id, date(year, month, day))
        key_index = args[0] if args else None
        result = self.battery_history.get((*day_key, key_index))
        if result is None:
            result = self.battery_history.get(day_key, []) if key_index == "1.4" else []
        if isinstance(result, Exception):
            raise result
        return ok(result)

    def get_all_user_info(self) -> Dict[str, Any]:
        self.calls.append(("get_all_user_info", ()))
        self._require_token()
        if self.token_field is None:
            return {"error": True, "errorCode": 1, "errorMessage": "x", "resultBodyObject": None}
        user = {"userToken": "other", "userToken2": None, "deviceType": 3, "lastLoginChannel": 3001013}
        user[self.token_field] = self.token
        return ok({"accountUser": user})

    def get_device_alarm_list(self, device_id: str, *args: Any) -> Dict[str, Any]:
        self.calls.append(("get_device_alarm_list", (device_id, *args)))
        self._require_token()
        result = self.alarms.get(device_id, [])
        if isinstance(result, Exception):
            raise result
        return ok(list(result))

    def get_file_details(self, file_ids: List[str]) -> Dict[str, Any]:
        self.calls.append(("get_file_details", (tuple(file_ids),)))
        self._require_token()
        return ok([self.files[f] for f in file_ids if f in self.files])

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _endpoint(*args: Any) -> Dict[str, Any]:
            self.calls.append((name, args))
            self._require_token()
            return ok(None)

        return _endpoint


@pytest.fixture
def fake_client() -> FakeMaiClient:
    return FakeMaiClient()


async def setup_integration(
    hass: HomeAssistant, client: FakeMaiClient, options: Optional[Dict[str, Any]] = None
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options=options or {},
        title="user@example.com",
        unique_id="user@example.com",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "password",
            CONF_UUID: "00000000-0000-0000-0000-000000000000",
        },
    )
    entry.add_to_hass(hass)
    with patch("custom_components.mai70.MaiClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry
