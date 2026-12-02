"""Constants for the 70mai dashcam integration."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "mai70"

CONF_UUID = "uuid"
# Config-entry key holding the resolved 70mai API base URL. Entries created
# before region support don't have it and keep using SERVER_EU.
CONF_BASE_URL = "base_url"
# Config-flow-only field: one of SERVER_CHOICES' keys, SERVER_AUTO, or a
# server address typed by hand (the selector accepts custom values).
CONF_SERVER = "server"

# 70mai account data lives on one regional server, and a login against the
# wrong one fails like a bad password. Known hosts (2026-11):
# - eu: the one every request in client70mai's captures went to.
# - int: the 70mai app's built-in default (assets/config/app_config.json
#   in the 4.0.0 APK); confirmed working by an Australian user (issue #2).
# - us: answers like a 70mai API to an anonymous probe, but no user has
#   confirmed logging in there yet.
# The app itself learns its real server at runtime from a downloaded
# config, so this list may be incomplete; that's why the config flow also
# accepts a server address typed by hand.
SERVER_EU = "https://eu-api.70mai.com"
SERVER_INT = "https://int-api.70mai.com"
SERVER_US = "https://us-api.70mai.com"
SERVER_AUTO = "auto"
# Also the order SERVER_AUTO tries them in.
SERVER_CHOICES = {
    "eu": SERVER_EU,
    "int": SERVER_INT,
    "us": SERVER_US,
}

DEFAULT_SCAN_INTERVAL = timedelta(minutes=5)

# getPosition has its own faster, adaptive poll
# (coordinator.Mai70PositionCoordinator) instead of riding along with the
# DEFAULT_SCAN_INTERVAL poll of every other endpoint. A dashcam that is
# driving keeps pushing its position to 70mai's cloud every few seconds
# (lastUpdateTime was ~11s old in a capture taken while driving), a parked
# one stops (~10 min old in a parked capture), so the age of the newest
# lastUpdateTime picks the interval: ACTIVE while any device's position is
# at most POSITION_ACTIVE_MAX_AGE old, IDLE otherwise.
# getPosition's own "status" field (2 while driving, 3 while parked in
# those same two captures) looks like it says the same thing, but its
# meaning isn't documented, so the confirmed timestamp is used instead.
POSITION_SCAN_INTERVAL_ACTIVE = timedelta(seconds=60)
POSITION_SCAN_INTERVAL_IDLE = timedelta(minutes=2)
POSITION_ACTIVE_MAX_AGE = timedelta(minutes=3)

# Alarms have their own coordinator (coordinator.Mai70AlarmCoordinator)
# that calls only getDeviceAlarmList, so a parked car's alarm reaches HA
# within ~ALARM_SCAN_INTERVAL_FAST instead of up to DEFAULT_SCAN_INTERVAL
# later. It polls fast only while that's worth it: a device is parked
# (its position is older than POSITION_ACTIVE_MAX_AGE) and its parking
# mode hasn't reported ending yet (alarm types 105 "turned off to protect
# the car battery" / 108 "parking-mode time limit reached", both observed
# with no media), or an alarm is still waiting for its picture. Otherwise
# it falls back to ALARM_SCAN_INTERVAL_SLOW.
ALARM_SCAN_INTERVAL_FAST = timedelta(seconds=30)
ALARM_SCAN_INTERVAL_SLOW = DEFAULT_SCAN_INTERVAL
ALARM_TYPES_PARKING_ENDED = frozenset({105, 108})
ALARM_TYPES_WITHOUT_MEDIA = ALARM_TYPES_PARKING_ENDED
# getDeviceAlarmList eventStatus, observed on collision alarms: 1 while
# the alarm's video is being uploaded, 3 once it is (coverUrl filled in),
# and 2 for alarms the 70mai app files as "normal behaviour when getting
# in". The cloud sets 2 within ~5-8 s of the alarm, and such alarms never
# get a picture.
ALARM_EVENT_STATUS_BOARDING = 2
# A position update this soon after a parking-ended alarm is the dashcam
# shutting down, not a new drive.
ALARM_PARKING_ENDED_GRACE = timedelta(minutes=5)
# Upper bound on one parked spell's fast polling, in case its
# parking-ended alarm never shows up.
ALARM_FAST_MAX_PARKED = timedelta(days=3)
# Every alarm poll re-reads at least this far back: an alarm can reach the
# cloud a little after its happenTime, and re-reading lets an alarm first
# seen without media be picked up again once its picture is uploaded.
ALARM_LOOKBACK = timedelta(minutes=30)
# A collision alarm usually reaches the cloud before its picture does
# (observed: picture 1-4 min later). It's re-checked until its picture
# shows up (firing an "alarm_media" event) or this much time has passed.
ALARM_MEDIA_WAIT = timedelta(minutes=15)

# get_device_status_history_daily() keyIndexes/smartType for battery
# voltage telemetry (see client70mai.client.MaiClient docstring). The app
# draws all three as segments of one millivolt curve. On an A810 Lite,
# "1.2" held ~14.8 V samples ending 3 s before it switched to parking mode
# (i.e. engine running), "1.3" ~12.2 V samples while parked, and "1.4"
# nothing (its meaning is unknown). All are read; the newest sample wins.
BATTERY_KEY_INDEXES = ("1.4", "1.3", "1.2")
BATTERY_SMART_TYPE = 51

# check_new_rom_from_app() requires a client-reported base_version/
# base_subversion to run the update check at all, but the version it
# actually needs to report back the dashcam's current firmware
# (resultBodyObject.version) doesn't depend on what's passed here, so a
# fixed placeholder is used instead of tracking a real "last known"
# version across polls.
FIRMWARE_CHECK_BASE_VERSION = "0.0.0"
FIRMWARE_CHECK_BASE_SUBVERSION = "0"

# 70mai's API only allows one active session per account: logging into
# the mobile app invalidates this integration's token. After detecting
# that, wait this long before logging back in, so the integration
# doesn't immediately kick the app's own session back out again.
TOKEN_INVALID_RELOGIN_DELAY = timedelta(minutes=5)

# Options-flow key: the deviceType userLoginPwd sends. The app derives it
# from its channel id (channel // 1_000_000: 2 = Android, 3 = iOS), and 3
# matches the channel client70mai sends (3001013). The account record
# (getAllUserInfo) has two token fields, userToken and userToken2, so
# 70mai may keep a separate session per client type; logging the
# integration in as another type might then stop it and the app from
# kicking each other out. Unconfirmed: this option exists to test that.
CONF_LOGIN_DEVICE_TYPE = "login_device_type"
DEFAULT_LOGIN_DEVICE_TYPE = 3

# Options-flow key: the channel id sent with every request, login
# included (client70mai's CHANNEL_ID). Experimental like the deviceType
# above: a channel from another app build (e.g. 2001003, the North
# American Android app) might land in the other token field. Channels
# 2001001-2001015 and 3001013 share the signing secret client70mai uses.
CONF_LOGIN_CHANNEL = "login_channel"
DEFAULT_LOGIN_CHANNEL = 3001013

MANUFACTURER = "70mai"
