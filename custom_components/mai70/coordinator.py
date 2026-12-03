"""Data update coordinators for the 70mai integration."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ALARM_EVENT_STATUS_BOARDING,
    ALARM_FAST_MAX_PARKED,
    ALARM_LOOKBACK,
    ALARM_MEDIA_WAIT,
    ALARM_PARKING_ENDED_GRACE,
    ALARM_SCAN_INTERVAL_FAST,
    ALARM_SCAN_INTERVAL_SLOW,
    ALARM_TYPES_PARKING_ENDED,
    ALARM_TYPES_WITHOUT_MEDIA,
    BATTERY_KEY_INDEXES,
    BATTERY_SMART_TYPE,
    DEFAULT_LOGIN_DEVICE_TYPE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FIRMWARE_CHECK_BASE_SUBVERSION,
    FIRMWARE_CHECK_BASE_VERSION,
    POSITION_ACTIVE_MAX_AGE,
    POSITION_SCAN_INTERVAL_ACTIVE,
    POSITION_SCAN_INTERVAL_IDLE,
    TOKEN_INVALID_RELOGIN_DELAY,
)
import client70mai.client as client70mai_client
from client70mai import MaiClient
from client70mai.exceptions import MaiError, MaiNotAuthenticatedError

_LOGGER = logging.getLogger(__name__)

# Candidate keys for a device's id/name, in order. "deviceId"/"nickName"
# are the confirmed getAllDeviceForUser fields; the rest are defensive
# fallbacks for an older/different device dict shape.
_DEVICE_ID_KEYS = ("deviceId", "id")
_DEVICE_NAME_KEYS = ("nickName", "ssid", "deviceId")
# get_device_alarm_list()'s confirmed item schema uses "id"; "alarmId" is
# kept as a defensive fallback only.
_ALARM_ID_KEYS = ("id", "alarmId")

# get_all_device_for_user() pagination: page size to request, and a hard
# cap on the number of pages fetched per poll so a cursor/API bug can't
# turn this into an infinite loop.
_DEVICE_PAGE_COUNT = 50
_MAX_DEVICE_PAGES = 50

# 70mai's API only allows one active session per account: it doesn't
# reject a stale token client-side, it hands back this HTTP-200 error
# envelope instead. errorCode 500001 is the one confirmed capture (see
# client70mai.client.MaiClient.report_app_active's docstring, observed
# errorMessage "token无效" i.e. "invalid token"); matching "token" in the
# message too is an unconfirmed but reasonable fallback for the same
# condition under a different errorCode.
_TOKEN_INVALID_ERROR_CODE = 500001


def _first_present(item: Dict[str, Any], keys: tuple) -> Optional[str]:
    for key in keys:
        value = item.get(key)
        if value is not None:
            return str(value)
    return None


def _battery_sample_ts(sample: Dict[str, Any]) -> Optional[int]:
    """A history bucket's "latest" reading timestamp (ms), maxTs for
    buckets without one."""
    return sample.get("latestTs") or sample.get("maxTs")


def _local_utc_offset_hours() -> int:
    offset = datetime.now().astimezone().utcoffset()
    return int(offset.total_seconds() // 3600) if offset else 0


def _is_session_invalidated(resp: Any) -> bool:
    if not isinstance(resp, dict) or not resp.get("error"):
        return False
    if resp.get("errorCode") == _TOKEN_INVALID_ERROR_CODE:
        return True
    return "token" in str(resp.get("errorMessage", "")).lower()


class Mai70Coordinator(DataUpdateCoordinator):
    """Polls the 70mai cloud API for every device bound to one account."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: MaiClient,
        email: str,
        plain_password: str,
        login_device_type: int = DEFAULT_LOGIN_DEVICE_TYPE,
    ) -> None:
        super().__init__(
            hass, _LOGGER, name=DOMAIN, update_interval=DEFAULT_SCAN_INTERVAL
        )
        self.client = client
        self._email = email
        self._plain_password = plain_password
        self._login_device_type = login_device_type
        # monotonic timestamp of the last detected session invalidation
        # (see _on_session_invalidated), or None if the session is fine.
        self._token_invalid_since: Optional[float] = None
        # The position coordinator shares this client, so both can be
        # mid-update at once. Every API call and login goes through this
        # lock: MaiClient isn't documented as thread-safe (one shared
        # requests.Session, and a millisecond "ts" two simultaneous calls
        # could duplicate), and two concurrent logins would each mint a new
        # token while 70mai keeps only one session per account alive - the
        # second login would invalidate the first.
        self._api_lock = asyncio.Lock()
        self.position_coordinator = Mai70PositionCoordinator(hass, self)
        self.alarm_coordinator = Mai70AlarmCoordinator(hass, self)

    async def _async_ensure_logged_in(self) -> None:
        async with self._api_lock:
            if self.client.token:
                return
            if self._token_invalid_since is not None:
                remaining = TOKEN_INVALID_RELOGIN_DELAY.total_seconds() - (
                    time.monotonic() - self._token_invalid_since
                )
                if remaining > 0:
                    raise MaiNotAuthenticatedError(
                        "Waiting "
                        f"{remaining:.0f}s more before logging back in after 70mai "
                        "invalidated this session (see the earlier warning) - "
                        "logging in again too soon would just kick out whatever "
                        "else is currently using the account."
                    )
            await self.hass.async_add_executor_job(
                self.client.login,
                self._email,
                self._plain_password,
                self._login_device_type,
            )
            await self._async_log_session_slot()
            if self._token_invalid_since is not None:
                _LOGGER.warning(
                    "70mai login succeeded again after the earlier session "
                    "invalidation; back to polling normally."
                )
                self._token_invalid_since = None

    async def _async_log_session_slot(self) -> None:
        """Log which of the account's token fields (userToken/userToken2)
        holds the session this login just created. Diagnostic for
        CONF_LOGIN_DEVICE_TYPE: if another deviceType lands in its own
        field, the app's session may survive it. Only compares tokens,
        never logs them. Caller holds _api_lock."""
        try:
            resp = await self.hass.async_add_executor_job(self.client.get_all_user_info)
        except MaiError as exc:
            _LOGGER.debug("getAllUserInfo after login failed: %s", exc)
            return
        body = resp.get("resultBodyObject") if isinstance(resp, dict) else None
        user = body.get("accountUser") if isinstance(body, dict) else None
        if not isinstance(user, dict):
            _LOGGER.debug("Unexpected getAllUserInfo response shape: %r", type(body))
            return
        token = self.client.token
        if token and user.get("userToken") == token:
            slot = "userToken"
        elif token and user.get("userToken2") == token:
            slot = "userToken2"
        else:
            slot = "neither token field"
        _LOGGER.info(
            "70mai login with deviceType=%s, channel=%s: this session is in %s "
            "(userToken %s, userToken2 %s; account deviceType=%s, "
            "lastLoginChannel=%s)",
            self._login_device_type,
            client70mai_client.CHANNEL_ID,
            slot,
            "set" if user.get("userToken") else "empty",
            "set" if user.get("userToken2") else "empty",
            user.get("deviceType"),
            user.get("lastLoginChannel"),
        )

    def _on_session_invalidated(self, resp: Dict[str, Any]) -> None:
        self.client.token = None
        if self._token_invalid_since is not None:
            return
        self._token_invalid_since = time.monotonic()
        _LOGGER.warning(
            "70mai reported this integration's session as invalid "
            "(errorCode=%s, errorMessage=%r). 70mai's cloud API only allows "
            "one active session per account, so this almost always means "
            "the 70mai mobile app was just opened/logged in and kicked this "
            "integration out, not an integration bug. Waiting %s before "
            "logging back in, so the integration doesn't immediately kick "
            "the app back out in turn.",
            resp.get("errorCode"),
            resp.get("errorMessage"),
            TOKEN_INVALID_RELOGIN_DELAY,
        )

    async def _async_call(self, func: Callable[..., Dict[str, Any]], *args: Any) -> Dict[str, Any]:
        """Run one client70mai call, raising MaiNotAuthenticatedError if
        70mai's response says this session's token is no longer valid
        (see _on_session_invalidated) on top of whatever MaiError the
        call itself can already raise.
        """
        async with self._api_lock:
            resp = await self.hass.async_add_executor_job(func, *args)
        if _is_session_invalidated(resp):
            self._on_session_invalidated(resp)
            raise MaiNotAuthenticatedError(
                f"70mai invalidated this session (errorCode={resp.get('errorCode')!r})"
            )
        return resp

    async def _async_update_data(self) -> Dict[str, Dict[str, Any]]:
        device_list = await self._async_get_all_devices()

        country_code = await self._async_get_country_code()

        result: Dict[str, Dict[str, Any]] = {}
        for device in device_list:
            if not isinstance(device, dict):
                continue
            device_id = _first_present(device, _DEVICE_ID_KEYS)
            if not device_id:
                _LOGGER.debug("Skipping device with no recognizable id: %r", device)
                continue
            result[device_id] = {
                "meta": device,
                "name": _first_present(device, _DEVICE_NAME_KEYS) or device_id,
                # No "position" or alarms here: Mai70PositionCoordinator
                # and Mai70AlarmCoordinator poll those.
                **await self._async_get_battery(device_id),
                "dashcam_detail": await self._async_get_dashcam_detail(device_id),
                "cellular": await self._async_get_cellular_info(device_id),
                "country_code": country_code,
                "firmware": await self._async_get_firmware_info(device_id, device),
                "network_status": await self._async_get_network_status(device_id),
                "device_switch": await self._async_get_device_switch(device_id),
                "sim_out_power": await self._async_get_sim_out_power(device_id),
            }

        return result

    async def _async_get_device_page(
        self, last_bind_time: Optional[int]
    ) -> Dict[str, Any]:
        try:
            return await self._async_call(
                self.client.get_all_device_for_user, last_bind_time, _DEVICE_PAGE_COUNT
            )
        except MaiNotAuthenticatedError:
            # Token went stale (naturally, or just invalidated - either way
            # self.client.token is None now): force a fresh login and retry
            # once. If a session invalidation was just detected, this login
            # itself will raise (see _async_ensure_logged_in's cooldown
            # check) instead of hammering 70mai with an immediate re-login.
            try:
                await self._async_ensure_logged_in()
                return await self._async_call(
                    self.client.get_all_device_for_user,
                    last_bind_time,
                    _DEVICE_PAGE_COUNT,
                )
            except MaiError as exc:
                raise UpdateFailed(f"Re-login failed: {exc}") from exc

    async def _async_get_all_devices(self) -> List[Dict[str, Any]]:
        try:
            await self._async_ensure_logged_in()
        except MaiError as exc:
            raise UpdateFailed(str(exc)) from exc
        devices: List[Dict[str, Any]] = []
        last_bind_time: Optional[int] = None
        for _ in range(_MAX_DEVICE_PAGES):
            try:
                resp = await self._async_get_device_page(last_bind_time)
            except MaiError as exc:
                raise UpdateFailed(f"getAllDeviceForUser failed: {exc}") from exc

            page = resp.get("resultBodyObject") or []
            if not isinstance(page, list):
                raise UpdateFailed(
                    f"Unexpected getAllDeviceForUser response shape: {page!r}"
                )
            devices.extend(device for device in page if isinstance(device, dict))

            if len(page) < _DEVICE_PAGE_COUNT:
                break
            last_bind_time = page[-1].get("bindTime")
            if last_bind_time is None:
                # No cursor to advance with; stop rather than re-fetch the
                # same page forever.
                break
        return devices

    async def _async_get_country_code(self) -> Optional[str]:
        try:
            resp = await self._async_call(self.client.get_user_country_code)
        except MaiError as exc:
            _LOGGER.debug("getUserCountryCode failed: %s", exc)
            return None
        body = resp.get("resultBodyObject")
        return body.get("countryCode") if isinstance(body, dict) else None

    async def _async_get_position(self, device_id: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._async_call(self.client.get_position, device_id)
        except MaiError as exc:
            _LOGGER.debug("getPosition failed for %s (likely no GPS): %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict):
            return None
        position = body.get("position")
        if not isinstance(position, dict):
            return None
        try:
            lat = float(position["coordinatesLat"])
            lng = float(position["coordinatesLng"])
        except (KeyError, TypeError, ValueError):
            return None
        return {
            "latitude": lat,
            "longitude": lng,
            "last_update_time": position.get("lastUpdateTime"),
            # "status"'s meaning isn't documented; passed through raw.
            "status": body.get("status"),
            "park_pic_url": position.get("parkPicUrl"),
            "park_pic_last_update_time": position.get("parkPicLastUpdateTime"),
            "parking_photo_switch": position.get("parkingPhotoSwitch"),
        }

    async def _async_get_battery(self, device_id: str) -> Dict[str, Any]:
        """{"battery_mv", "battery_ts", "battery_key"} of the newest
        battery-voltage sample (key: the keyIndex it came from), all None
        when there is none.

        The history is per calendar day and per keyIndex (see
        BATTERY_KEY_INDEXES), and a dashcam only reports while it's
        powered: a parked car can go a whole day (or every early morning,
        until the first drive) without a sample. So every key is read for
        today, and only when none has a sample, for yesterday; the
        timestamp is exposed so a stale value is recognisable as such.
        """
        today = date.today()
        for day in (today, today - timedelta(days=1)):
            samples = []
            for key_index in BATTERY_KEY_INDEXES:
                sample = await self._async_get_latest_battery_sample(
                    device_id, day, key_index
                )
                if sample is not None:
                    samples.append((key_index, sample))
            if samples:
                key_index, newest = max(samples, key=lambda ks: _battery_sample_ts(ks[1]))
                return {
                    "battery_mv": newest.get("latest"),
                    "battery_ts": _battery_sample_ts(newest),
                    "battery_key": key_index,
                }
        return {"battery_mv": None, "battery_ts": None, "battery_key": None}

    async def _async_get_latest_battery_sample(
        self, device_id: str, day: date, key_index: str
    ) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._async_call(
                self.client.get_device_status_history_daily,
                device_id,
                day.year,
                day.month,
                day.day,
                key_index,
                BATTERY_SMART_TYPE,
                _local_utc_offset_hours(),
            )
        except MaiError as exc:
            _LOGGER.debug(
                "getDeviceStatusHistoryDaily %s failed for %s: %s", key_index, device_id, exc
            )
            return None
        samples = resp.get("resultBodyObject")
        # Field names and units here are inferred, not documented: keep
        # the raw answer visible in debug logs.
        _LOGGER.debug(
            "getDeviceStatusHistoryDaily %s %s for %s: %.1000r",
            key_index,
            day,
            device_id,
            samples,
        )
        if not isinstance(samples, list):
            return None
        # Newest bucket by its "latest" reading's own timestamp (maxTs for
        # buckets without one), skipping buckets with no reading at all.
        return max(
            (
                s
                for s in samples
                if isinstance(s, dict)
                and s.get("latest") is not None
                and _battery_sample_ts(s) is not None
            ),
            key=_battery_sample_ts,
            default=None,
        )

    async def _async_get_dashcam_detail(self, device_id: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._async_call(self.client.get_dashcam_detail, device_id)
        except MaiError as exc:
            _LOGGER.debug("getDashcamDetail failed for %s: %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict):
            return None
        device = body.get("device")
        return {
            "device_status": body.get("deviceStatus"),
            "sim_plugin_active_status": body.get("simPluginActiveStatus"),
            "geofence_active_status": body.get("geofenceActiveStatus"),
            "report_time": device.get("reportTime") if isinstance(device, dict) else None,
        }

    async def _async_get_cellular_info(self, device_id: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._async_call(self.client.get_sim_plugin_detail, device_id)
        except MaiError as exc:
            _LOGGER.debug(
                "getSimPluginDetail failed for %s (likely no cellular add-on): %s", device_id, exc
            )
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict):
            return None
        software_version = body.get("pluginSoftwareVersion")
        if not software_version:
            return None
        return {
            "software_version": software_version,
            "sub_software_version": body.get("pluginSubSoftwareVersion"),
            "imei": body.get("imei"),
            "plugin_device_id": body.get("pluginDeviceId"),
            "is_beta_device": body.get("isBetaDevice"),
        }

    async def _async_get_network_status(self, device_id: str) -> Optional[Dict[str, Any]]:
        """getDashcamStatus is a separate, smaller endpoint from
        getDashcamDetail - CONFIRMED response: {"status", "allowPullAlive",
        "deviceNetworkLevel"}. "status"/"allowPullAlive" meanings aren't
        documented (and may or may not overlap with getDashcamDetail's own
        "deviceStatus"), so they're passed through raw; deviceNetworkLevel
        is the one field with an obvious, useful meaning (signal level).
        """
        try:
            resp = await self._async_call(self.client.get_dashcam_status, device_id)
        except MaiError as exc:
            _LOGGER.debug("getDashcamStatus failed for %s: %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict) or body.get("deviceNetworkLevel") is None:
            return None
        return {
            "network_level": body.get("deviceNetworkLevel"),
            "status": body.get("status"),
            "allow_pull_alive": body.get("allowPullAlive"),
        }

    async def _async_get_device_switch(self, device_id: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._async_call(self.client.get_device_switch, device_id)
        except MaiError as exc:
            _LOGGER.debug("getDeviceSwitch failed for %s: %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict) or body.get("monitorVedioUpload") is None:
            return None
        return {
            "monitor_video_upload": bool(body.get("monitorVedioUpload")),
            "details": body.get("details"),
        }

    async def _async_get_sim_out_power(self, device_id: str) -> Optional[bool]:
        """Whether the SIM/cellular add-on can supply power to keep the
        dashcam running (e.g. for parking-mode surveillance) independent
        of the car battery. Only meaningful for devices with that add-on,
        so absence of a boolean result is treated like "no cellular
        add-on" (same empirical gating as the other SIM-derived entities).
        """
        try:
            resp = await self._async_call(self.client.sim_plugin_support_out_power, device_id)
        except MaiError as exc:
            _LOGGER.debug("simPluginSupportOutPower failed for %s: %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        return bool(body) if isinstance(body, bool) else None

    async def _async_get_firmware_info(
        self, device_id: str, device_meta: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """resultBodyObject.version is the dashcam's current firmware
        version (confirmed against a real device), not the latest one
        published by 70mai - checkNewRomFromApp reports the device's own
        current firmware regardless of the base_version/base_subversion
        passed in the request.
        """
        # getAllDeviceForUser has no "category" field distinct from "type";
        # "type" is reused as the checkNewRomFromApp deviceCategory here as
        # a best-effort guess, not a confirmed mapping. A wrong guess just
        # makes the call fail below rather than surface bad data.
        device_module = device_meta.get("module")
        device_type = device_meta.get("type")
        device_channel = device_meta.get("channel")
        if device_module is None or device_type is None or device_channel is None:
            return None
        try:
            resp = await self._async_call(
                self.client.check_new_rom_from_app,
                device_id,
                device_module,
                device_type,
                FIRMWARE_CHECK_BASE_VERSION,
                device_type,
                device_channel,
                FIRMWARE_CHECK_BASE_SUBVERSION,
            )
        except MaiError as exc:
            _LOGGER.debug("checkNewRomFromApp failed for %s: %s", device_id, exc)
            return None
        body = resp.get("resultBodyObject")
        if not isinstance(body, dict):
            return None
        version = body.get("version")
        if not version:
            return None
        return {
            "version": version,
            "sub_version": body.get("subVersion"),
            "desc": body.get("desc"),
            "release_time": body.get("releaseTime"),
            "forced": body.get("forced"),
            "file_size": body.get("fileSize"),
        }

    async def _async_get_file_details(
        self, file_ids: List[str]
    ) -> Optional[List[Dict[str, Any]]]:
        """getFileDetails records for these userspace file ids, or None if
        the call failed."""
        try:
            resp = await self._async_call(self.client.get_file_details, list(file_ids))
        except MaiError as exc:
            _LOGGER.debug("getFileDetails failed for %s: %s", file_ids, exc)
            return None
        files = resp.get("resultBodyObject")
        if not isinstance(files, list):
            return None
        return [item for item in files if isinstance(item, dict)]

    async def _async_get_alarm_list(
        self, device_id: str, begin_ms: int, end_ms: int
    ) -> Optional[List[Dict[str, Any]]]:
        """Every alarm (raw getDeviceAlarmList item) between begin_ms and
        end_ms, or None if the call failed."""
        try:
            # No alarm_types filter: 70mai's own app doesn't filter its
            # alarm-list screen by type either, and the confirmed observed
            # types (101 collision, 104/105/107) don't match the guessed
            # [105, 108] this used to send - that guess risked silently
            # dropping real alarms like collisions (101).
            resp = await self._async_call(
                self.client.get_device_alarm_list,
                device_id,
                begin_ms,
                end_ms,
            )
        except MaiError as exc:
            _LOGGER.debug("getDeviceAlarmList failed for %s: %s", device_id, exc)
            return None
        alarms = resp.get("resultBodyObject")
        if alarms is None:
            return []
        if not isinstance(alarms, list):
            return None
        return [alarm for alarm in alarms if isinstance(alarm, dict)]


def _position_scan_interval(
    data: Dict[str, Dict[str, Any]], now_ms: float
) -> timedelta:
    """POSITION_SCAN_INTERVAL_ACTIVE while any device's position is fresh
    (it's driving and pushing updates to 70mai's cloud), else
    POSITION_SCAN_INTERVAL_IDLE. See const.py for why lastUpdateTime's age
    is the signal rather than getPosition's undocumented "status".
    """
    max_age_ms = POSITION_ACTIVE_MAX_AGE.total_seconds() * 1000
    for device in data.values():
        last_update = (device.get("position") or {}).get("last_update_time")
        if isinstance(last_update, (int, float)) and now_ms - last_update <= max_age_ms:
            return POSITION_SCAN_INTERVAL_ACTIVE
    return POSITION_SCAN_INTERVAL_IDLE


class Mai70PositionCoordinator(DataUpdateCoordinator):
    """Polls only getPosition, more often than Mai70Coordinator and
    adaptively (see _position_scan_interval).

    A separate coordinator rather than refreshing position inside
    Mai70Coordinator more often: every listener of a coordinator is
    notified on each of its updates (the alarm event entity, for one,
    would re-fire its new_alarms), and re-fetching the whole ~10-endpoint
    payload every minute just for the position would be wasteful. Device
    discovery, login and the session-invalidation cooldown all stay with
    Mai70Coordinator; this one only reuses them.

    data: {device_id: {"name": str, "position": Optional[dict]}} - the
    same "name"/"position" keys Mai70Coordinator's own data used to
    carry, so the entities reading it (device_tracker, image) work with
    either.
    """

    def __init__(self, hass: HomeAssistant, main: Mai70Coordinator) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_position",
            update_interval=POSITION_SCAN_INTERVAL_IDLE,
            # Don't wake the tracker/image entities when nothing moved.
            always_update=False,
        )
        self._main = main

    async def _async_update_data(self) -> Dict[str, Dict[str, Any]]:
        try:
            await self._main._async_ensure_logged_in()
        except MaiError as exc:
            raise UpdateFailed(str(exc)) from exc

        previous = self.data or {}
        result: Dict[str, Dict[str, Any]] = {}
        for device_id, device in (self._main.data or {}).items():
            position = await self._main._async_get_position(device_id)
            if position is None:
                # A failed/empty getPosition (a transient error is more
                # likely now that this polls every minute) keeps the last
                # known fix instead of blanking the tracker; its
                # last_update_time still says how old it is.
                position = (previous.get(device_id) or {}).get("position")
            result[device_id] = {
                "name": device.get("name", device_id),
                "position": position,
            }

        if not self._main.client.token:
            # 70mai invalidated the session mid-poll (_async_get_position
            # swallows that like any other MaiError): don't report the
            # possibly-stale positions as a successful update.
            raise UpdateFailed("70mai invalidated this session during the position poll")

        interval = _position_scan_interval(result, time.time() * 1000)
        if interval != self.update_interval:
            _LOGGER.debug("Position poll interval changed to %s", interval)
            self.update_interval = interval
        return result


def _alarm_type_code(alarm: Dict[str, Any]) -> Optional[int]:
    try:
        return int(alarm.get("alarm_type"))
    except (TypeError, ValueError):
        return None


def _parse_alarm(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    alarm_id = _first_present(raw, _ALARM_ID_KEYS)
    if alarm_id is None:
        return None
    return {
        "alarm_id": alarm_id,
        # alramType's exact meaning per code isn't confirmed (101 is a
        # collision alarm, seen with GPS + picture; 105/108 end parking
        # mode, seen without media; the rest are unconfirmed guesses), so
        # the code is passed through as-is rather than mapped to a label.
        "alarm_type": raw.get("alramType"),
        "happen_time": raw.get("happenTime"),
        "latitude": raw.get("coordinatesLat"),
        "longitude": raw.get("coordinatesLng"),
        "picture_url": raw.get("pictureUrl"),
        "video_url": raw.get("videoUrl"),
        "cover_url": raw.get("coverUrl"),
        "raw": raw,
    }


def _alarm_has_media(alarm: Dict[str, Any]) -> bool:
    """Whether the alarm's picture is uploaded. Observed: coverUrl shows
    up (with eventStatus 3 and sychronized 1) a few minutes after the
    alarm itself; until then every media URL is empty."""
    return bool(alarm.get("picture_url") or alarm.get("cover_url"))


# An alarm's "attachment" (a JSON string in getDeviceAlarmList) names the
# userspace files of its clips, e.g.
# [{"key": "front_video", "userspaceFileId": "..."},
#  {"key": "backend_video", "userspaceFileId": "..."}]
# (observed on an A810 Lite collision alarm). Keys map to the prefix of
# the event-data fields their URLs go in.
_ALARM_VIDEO_KEYS = {"front_video": "front", "backend_video": "rear"}
ALARM_VIDEO_FIELDS = tuple(
    f"{prefix}_{kind}_url"
    for prefix in _ALARM_VIDEO_KEYS.values()
    for kind in ("video", "cover")
)


def _alarm_video_file_ids(alarm: Dict[str, Any]) -> Dict[str, str]:
    """{"front"/"rear": userspaceFileId} of the alarm's video clips."""
    attachment = (alarm.get("raw") or {}).get("attachment")
    if isinstance(attachment, str):
        try:
            attachment = json.loads(attachment)
        except ValueError:
            return {}
    if not isinstance(attachment, list):
        return {}
    file_ids: Dict[str, str] = {}
    for item in attachment:
        if not isinstance(item, dict):
            continue
        prefix = _ALARM_VIDEO_KEYS.get(item.get("key"))
        file_id = item.get("userspaceFileId")
        if prefix and isinstance(file_id, str) and file_id:
            file_ids[prefix] = file_id
    return file_ids


def _video_fields(
    file_ids: Dict[str, str], files: List[Dict[str, Any]]
) -> tuple[Dict[str, Optional[str]], bool]:
    """The ALARM_VIDEO_FIELDS getFileDetails gave for file_ids, and whether
    every clip has its URL yet. mainUrl/videoCoverUrl are Tencent COS
    pre-signed URLs (observed valid for ~180 days)."""
    by_id = {item.get("fileId"): item for item in files}
    fields: Dict[str, Optional[str]] = {}
    for prefix, file_id in file_ids.items():
        item = by_id.get(file_id) or {}
        fields[f"{prefix}_video_url"] = item.get("mainUrl") or None
        fields[f"{prefix}_cover_url"] = item.get("videoCoverUrl") or None
    complete = all(fields[f"{prefix}_video_url"] for prefix in file_ids)
    return fields, complete


def alarm_is_boarding(alarm: Dict[str, Any]) -> bool:
    """Whether the cloud filed the alarm as someone getting into the car
    (see const.ALARM_EVENT_STATUS_BOARDING)."""
    try:
        return int(alarm["raw"].get("eventStatus")) == ALARM_EVENT_STATUS_BOARDING
    except (KeyError, TypeError, ValueError):
        return False


def _alarm_scan_interval(
    parked_since_ms: Optional[float],
    parking_ended_ms: Optional[float],
    media_pending: bool,
    now_ms: float,
) -> timedelta:
    """One device's alarm poll interval: fast while an alarm waits for its
    picture, or while the device is parked (parked_since_ms: its last
    position fix, None while driving or unknown) and that parking spell
    hasn't reported its parking mode ending (parking_ended_ms: happenTime
    of its newest 105/108 alarm). See const.py."""
    if media_pending:
        return ALARM_SCAN_INTERVAL_FAST
    if parked_since_ms is None:
        return ALARM_SCAN_INTERVAL_SLOW
    if now_ms - parked_since_ms > ALARM_FAST_MAX_PARKED.total_seconds() * 1000:
        return ALARM_SCAN_INTERVAL_SLOW
    grace_ms = ALARM_PARKING_ENDED_GRACE.total_seconds() * 1000
    if parking_ended_ms is not None and parked_since_ms <= parking_ended_ms + grace_ms:
        return ALARM_SCAN_INTERVAL_SLOW
    return ALARM_SCAN_INTERVAL_FAST


class Mai70AlarmCoordinator(DataUpdateCoordinator):
    """Polls only getDeviceAlarmList, adaptively (see _alarm_scan_interval).

    A separate coordinator for the same reasons as
    Mai70PositionCoordinator: a parked car's alarm is worth knowing about
    within seconds, but re-fetching the main coordinator's ~10 endpoints
    that often would be wasteful.

    data: {device_id: {"name": str, "new_alarms": [alarm, ...],
    "media_alarms": [alarm, ...], "boarding_alarms": [alarm, ...],
    "video_alarms": [alarm, ...]}} - "new_alarms" are alarms seen for the
    first time in this poll, "media_alarms" are earlier ones (reported
    without media) whose picture has just shown up, "boarding_alarms"
    earlier ones (reported while still uploading) the cloud has since
    filed as someone getting into the car, and "video_alarms" earlier ones
    (reported with their picture) whose video clips' URLs have only just
    become available. Alarms already in the cloud when the integration
    starts are only recorded, never reported.

    A reported alarm that has its picture also carries the URLs of its
    front/rear video clips (ALARM_VIDEO_FIELDS, from getFileDetails) when
    the cloud already has them; otherwise it is re-checked each poll until
    it does (then it goes in "video_alarms") or ALARM_MEDIA_WAIT passes.
    """

    def __init__(self, hass: HomeAssistant, main: Mai70Coordinator) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_alarm",
            update_interval=ALARM_SCAN_INTERVAL_SLOW,
            # Most polls find nothing new: don't wake the event entity.
            always_update=False,
        )
        self._main = main
        self._primed = False
        self._last_success_ms: Optional[int] = None
        self._seen_alarm_ids: Dict[str, set] = {}
        # device_id -> {alarm_id: monotonic time first seen without media}
        self._media_pending: Dict[str, Dict[str, float]] = {}
        # device_id -> {alarm_id: (monotonic time first reported without
        # all its video URLs, the alarm as reported)}
        self._video_pending: Dict[str, Dict[str, tuple[float, Dict[str, Any]]]] = {}
        # device_id -> happenTime of its newest parking-ended alarm
        self._parking_ended_ms: Dict[str, int] = {}
        self._unsub_recheck: Optional[CALLBACK_TYPE] = None

    def _parked_since_ms(self, device_id: str, now_ms: float) -> Optional[float]:
        position = (
            (self._main.position_coordinator.data or {}).get(device_id) or {}
        ).get("position") or {}
        last_update = position.get("last_update_time")
        if not isinstance(last_update, (int, float)):
            return None
        if now_ms - last_update <= POSITION_ACTIVE_MAX_AGE.total_seconds() * 1000:
            return None
        return last_update

    def _desired_interval(self, now_ms: float) -> timedelta:
        intervals = [
            _alarm_scan_interval(
                self._parked_since_ms(device_id, now_ms),
                self._parking_ended_ms.get(device_id),
                bool(self._media_pending.get(device_id))
                or bool(self._video_pending.get(device_id)),
                now_ms,
            )
            for device_id in (self._main.data or {})
        ]
        return min(intervals, default=ALARM_SCAN_INTERVAL_SLOW)

    @callback
    def async_update_interval(self, *_: Any) -> None:
        """Re-evaluate the poll interval outside this coordinator's own
        polls: on every position update, and when a driving device's
        position is about to go stale (the position coordinator doesn't
        notify for that, its data doesn't change). Switching to the fast
        interval polls right away rather than after the slow one."""
        self._set_interval(refresh_if_faster=True)

    @callback
    def _set_interval(self, refresh_if_faster: bool) -> None:
        if self._unsub_recheck is not None:
            self._unsub_recheck()
            self._unsub_recheck = None

        now_ms = time.time() * 1000
        interval = self._desired_interval(now_ms)
        previous = self.update_interval
        if interval != previous:
            _LOGGER.debug("Alarm poll interval changed to %s", interval)
            self.update_interval = interval
            if refresh_if_faster and (previous is None or interval < previous):
                self.hass.async_create_task(
                    self.async_request_refresh(),
                    f"{DOMAIN} alarm poll interval change",
                    eager_start=True,
                )

        # Check again just after the freshest driving position goes stale.
        max_age_ms = POSITION_ACTIVE_MAX_AGE.total_seconds() * 1000
        stale_in = [
            (position.get("last_update_time") + max_age_ms - now_ms) / 1000 + 5
            for device in (self._main.position_coordinator.data or {}).values()
            if isinstance(
                (position := device.get("position") or {}).get("last_update_time"),
                (int, float),
            )
            and now_ms - position["last_update_time"] <= max_age_ms
        ]
        if stale_in:
            self._unsub_recheck = async_call_later(
                self.hass, max(stale_in), self.async_update_interval
            )

    async def async_shutdown(self) -> None:
        if self._unsub_recheck is not None:
            self._unsub_recheck()
            self._unsub_recheck = None
        await super().async_shutdown()

    async def _async_update_data(self) -> Dict[str, Dict[str, Any]]:
        try:
            await self._main._async_ensure_logged_in()
        except MaiError as exc:
            raise UpdateFailed(str(exc)) from exc

        now_ms = int(time.time() * 1000)
        since_ms = self._last_success_ms or (
            now_ms - int(timedelta(days=1).total_seconds() * 1000)
        )
        begin_ms = since_ms - int(ALARM_LOOKBACK.total_seconds() * 1000)

        result: Dict[str, Dict[str, Any]] = {}
        all_fetched = True
        for device_id, device in (self._main.data or {}).items():
            raw_alarms = await self._main._async_get_alarm_list(
                device_id, begin_ms, now_ms
            )
            if raw_alarms is None:
                all_fetched = False
                raw_alarms = []
            new_alarms, media_alarms, boarding_alarms = self._process_alarms(
                device_id, raw_alarms
            )
            video_alarms = await self._async_add_video_urls(
                device_id, new_alarms + media_alarms
            )
            result[device_id] = {
                "name": device.get("name", device_id),
                "new_alarms": new_alarms,
                "media_alarms": media_alarms,
                "boarding_alarms": boarding_alarms,
                "video_alarms": video_alarms,
            }

        if not self._main.client.token:
            # 70mai invalidated the session mid-poll (_async_get_alarm_list
            # swallows that like any other MaiError).
            raise UpdateFailed("70mai invalidated this session during the alarm poll")

        self._primed = True
        if all_fetched:
            self._last_success_ms = now_ms
        # The refresh in progress reschedules itself with this interval.
        self._set_interval(refresh_if_faster=False)
        return result

    def _process_alarms(
        self, device_id: str, raw_alarms: List[Dict[str, Any]]
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        seen = self._seen_alarm_ids.setdefault(device_id, set())
        pending = self._media_pending.setdefault(device_id, {})
        new_alarms: List[Dict[str, Any]] = []
        media_alarms: List[Dict[str, Any]] = []
        boarding_alarms: List[Dict[str, Any]] = []
        now = time.monotonic()

        for raw in sorted(raw_alarms, key=lambda a: a.get("happenTime") or 0):
            alarm = _parse_alarm(raw)
            if alarm is None:
                continue
            alarm_id = alarm["alarm_id"]
            alarm_type = _alarm_type_code(alarm)
            happen_time = alarm.get("happen_time")
            if alarm_type in ALARM_TYPES_PARKING_ENDED and isinstance(
                happen_time, (int, float)
            ):
                self._parking_ended_ms[device_id] = max(
                    happen_time, self._parking_ended_ms.get(device_id, 0)
                )

            if alarm_id not in seen:
                seen.add(alarm_id)
                if not self._primed:
                    continue
                new_alarms.append(alarm)
                if (
                    not _alarm_has_media(alarm)
                    and alarm_type not in ALARM_TYPES_WITHOUT_MEDIA
                    and not alarm_is_boarding(alarm)
                ):
                    pending[alarm_id] = now
            elif alarm_id in pending and _alarm_has_media(alarm):
                del pending[alarm_id]
                media_alarms.append(alarm)
            elif alarm_id in pending and alarm_is_boarding(alarm):
                del pending[alarm_id]
                boarding_alarms.append(alarm)

        wait_s = ALARM_MEDIA_WAIT.total_seconds()
        for alarm_id, first_seen in list(pending.items()):
            if now - first_seen > wait_s:
                _LOGGER.debug("Alarm %s got no picture within %s", alarm_id, ALARM_MEDIA_WAIT)
                del pending[alarm_id]
        return new_alarms, media_alarms, boarding_alarms

    async def _async_add_video_urls(
        self, device_id: str, reported: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Add the video URLs to the alarms about to be reported, and
        return the earlier-reported alarms whose URLs have only now all
        shown up (or that waited ALARM_MEDIA_WAIT and got some of them)."""
        pending = self._video_pending.setdefault(device_id, {})
        now = time.monotonic()
        for alarm in reported:
            for field in ALARM_VIDEO_FIELDS:
                alarm.setdefault(field, None)
            if not _alarm_has_media(alarm) or alarm_is_boarding(alarm):
                continue
            file_ids = _alarm_video_file_ids(alarm)
            if not file_ids:
                continue
            files = await self._main._async_get_file_details(list(file_ids.values()))
            fields, complete = _video_fields(file_ids, files or [])
            alarm.update(fields)
            if not complete:
                pending[alarm["alarm_id"]] = (now, alarm)

        reported_ids = {alarm["alarm_id"] for alarm in reported}
        video_alarms: List[Dict[str, Any]] = []
        wait_s = ALARM_MEDIA_WAIT.total_seconds()
        for alarm_id, (first_seen, alarm) in list(pending.items()):
            if alarm_id in reported_ids:
                continue
            file_ids = _alarm_video_file_ids(alarm)
            files = await self._main._async_get_file_details(list(file_ids.values()))
            fields, complete = _video_fields(file_ids, files or [])
            new_urls = any(fields.get(f) and not alarm.get(f) for f in fields)
            for field, value in fields.items():
                alarm[field] = value or alarm.get(field)
            if complete:
                del pending[alarm_id]
                video_alarms.append(alarm)
            elif now - first_seen > wait_s:
                _LOGGER.debug("Alarm %s got no full video within %s", alarm_id, ALARM_MEDIA_WAIT)
                del pending[alarm_id]
                if new_urls:
                    video_alarms.append(alarm)
        return video_alarms
