# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

# Push Notifications — print, progress and fault notifications with images,
# sent through Apprise (ntfy, Pushover, Telegram, Discord, a webhook, email).
#
# Sources:
#  * Moonraker job events: started, paused, resumed, error (and complete /
#    cancelled as a fallback when the print hooks did not report them).
#  * The Klipper print hooks (`_PRINT_END_NTFY`, `_CANCEL_PRINT_NTFY`), via
#    the `pushraker` remote method (`push_notification` in 0.1), so complete/cancelled snapshots
#    are taken before the printer parks.
#  * Snapmaker's exception manager: coded faults and warnings, including
#    those that never reach print_stats (Klipper shutdowns, idle faults).
#  * print_stats layer info and file progress: first layer and milestones.
#  * Power-loss recovery data after boot.
#
# Images are fetched before sending; when the camera or the thumbnail is not
# available, the notification is sent without the image. A send that the
# server answers with an error (or that can't connect) is retried after 6, 10
# and 30 s; the last retry is without the image. Fault codes use Snapmaker's
# format LLLL-IIII-XXXX-CCCC (level-id-index-code).
#
# Settings normally come from pushraker.conf (the settings page writes it).
# The older form, still read: the section itself carries the notifications.
# Each notification can go to a push service (`<notification>: ...`) and/or email
# (`<notification>_email: ...`) and/or a webhook (`<notification>_webhook:
# ...`), each `<render|snapshot|spool|none>, <apprise url>`;
# notifications that are not listed are disabled. Each destination is sent
# and retried on its own. Emails, Telegram and Discord get the links (Web UI, Live
# Camera, Error Index) in the text, since they have no buttons:
#
#   [pushraker]
#   settings: options
#   name: U1
#   snapshot_url: http://127.0.0.1/webcam/snapshot.jpg
#   layers_complete: 2               # first-layer row: after layer 1, 2 or 3
#   timezone: Asia/Jerusalem         # for ETA clock times (printer runs UTC)
#   web_ui_url: http://u1/           # links in the text (optional)
#   camera_url: http://u1/webcam/webrtc
#   started: render, ntfys://ntfy.example.com/u1?priority=default
#   error: snapshot, ntfys://ntfy.example.com/u1?priority=max
#   error_email: snapshot, mailtos://user:pass@smtp.example.com:587?...
#
# This file may be distributed under the terms of the GNU GPLv3 license.

from __future__ import annotations
import asyncio
import base64
import hmac
import secrets
import collections
import datetime
import html
import http
import inspect
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import concurrent.futures
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from typing import (
    TYPE_CHECKING, Any, Awaitable, Callable, Deque, Dict, Iterator, List,
    NamedTuple, Optional, Sequence, Set, Tuple
)

import apprise

try:
    from . import images
except Exception as e:      # no Pillow: Spoolman notifications without images
    logging.warning("[pushraker] spool images unavailable: %s", e)
    images = None  # type: ignore

try:
    from . import email_html
except Exception as e:
    logging.warning("[pushraker] HTML email unavailable: %s", e)
    email_html = None  # type: ignore

try:
    # Registers pntfy://: ntfy with access tokens for an Apprise without
    # (1.2.0, the Creality Hi's)
    from . import ntfy
except Exception as e:
    logging.warning("[pushraker] own ntfy sender unavailable: %s", e)
    ntfy = None  # type: ignore

try:
    # Registers the discordwh:// and discorddm:// Apprise plugins
    from . import discord
except Exception as e:
    logging.warning("[pushraker] Discord unavailable: %s", e)
    discord = None  # type: ignore

from . import compat
from . import door
from . import discover
from . import thumbs
from . import gmeta
from . import preprint
from . import sidebar
from .compat import JobEvent
from . import settings as cfgmod
from . import values as pvalues
from . import printers
from .printers import afc, recovery
from . import templating as tp
from . import engine as jj
from . import defaults as dflt
from . import __version__

if TYPE_CHECKING:
    from moonraker.confighelper import ConfigHelper
    from moonraker.components.klippy_apis import KlippyAPI as APIComp

# The printer's own fault event (see printers.py); listened for from the
# start, it simply never fires on a printer without one
EXCEPTION_EVENTS = printers.EXCEPTION_EVENTS
REMOTE_METHOD = "pushraker"
# Camera servers Moonraker doesn't know (the tests swap it)
FIND_CAMERAS = discover.discover
FIND_WEB_PAGES = discover.web_pages
# The printer profiles' keys in values_map (values by printer)
PROFILE_KEYS = {"Snapmaker U1": "snapmaker_u1", "creality": "creality"}
PROBE_IMAGE = discover.probe
# Moonraker webcam services that show a web page, not a picture
NO_PICTURE_SERVICES = ("iframe",)
# A picture with more pixels than this isn't opened: a small file can hold
# enough of them to take hundreds of MB of the printer's memory
PICTURE_PIXELS = 20 * 1000 * 1000


# ...nor another kind: an icon file (.ico, .icns) holds pictures that are
# unpacked as it is opened, before anything says how large they are
PICTURE_KINDS = ("JPEG", "PNG", "WEBP", "GIF", "BMP")


class TooLarge(ValueError):
    """A picture with more pixels than are opened."""


def _opened(image: Any, file: Any) -> Any:
    """A picture, its size read before any of it is unpacked."""
    img = image.open(file, formats=PICTURE_KINDS)
    if img.width * img.height > PICTURE_PIXELS:
        raise TooLarge("over 20 megapixels")
    return img


# The settings page, served by Moonraker (compat.register_page)
PAGE_ENDPOINT = "/server/pushraker/page"
# The 0.1 name, still answered (a Klipper macro file from 0.1 calls it)
OLD_REMOTE_METHOD = "push_notification"
MILESTONES = (25, 50, 75)
ROW_IDS = (
    "started", "preprint_done", "layer_started", "first_layer", "progress_25", "progress_50", "progress_75",
    "status_report",
    "paused", "file_pause", "upcoming_pause", "resumed", "object_complete",
    "complete", "cancelled", "bed_cooled",
    "calibration",
    "chamber_waiting", "chamber_reached", "chamber_fault",
    "filament_change",
    "macro_min", "macro_low", "macro_default", "macro_high", "macro_max",
    "error", "warning", "shutdown", "power_loss", "driver_hot",
    "filament_short", "filament_low", "spool_switch", "slot_empty",
    "printer_on", "klipper_restart",
)
SPOOLMAN_ROWS = ("filament_short", "filament_low", "spool_switch")
DATA_QUERY_TIMEOUT = 5.
# Time-left methods, id -> (label, help); see _left_seconds
TIME_METHODS = {
    "blend": ("Blend", "Slicer estimate until 30 % of the file, then mixed "
              "with the pace so far, more so as the print goes on "
              "(KlipperScreen's auto). The most accurate on tested prints."),
    "slicer": ("Slicer", "Slicer estimate minus time printed. Early by the "
               "start routine's length."),
    "slicer_first_layer": ("Slicer from first layer", "Slicer estimate "
                           "minus time printed since layer 1, so the "
                           "start routine doesn't count."),
    "file": ("File", "Pace so far: time printed ÷ file progress. Wild "
             "early, good late."),
    "filament": ("Filament", "Pace so far by filament used."),
    "m73": ("M73", "The slicer's own M73 R markers at the current point "
            "of the file; Blend if it has none."),
}
# (see _left_seconds); the printer harness may add its
# own and picks the default. KlipperScreen's blend hands over from the
# slicer's estimate to the measured pace from this far into the file
BLEND_ABOVE = 0.3
RX_M73 = re.compile(rb"^M73(?=[ \t])[^;\r\n]*?[ \t]R(\d+(?:\.\d+)?)",
                    re.M | re.I)
# The preview's sample print job (when none is running): a Benchy, with as
# many filaments and loaded toolheads as a token asks for
SAMPLE_FILAMENTS = [
    # name, material, vendor, colour, nozzle °C, bed °C
    ("PLA Basic White", "PLA", "Generic", "#FFFFFF", 220, 60),
    ("PETG HF Black", "PETG", "Generic", "#000000", 250, 80),
    ("TPU 95A Orange", "TPU", "Generic", "#F98C36", 230, 40),
    ("PLA Matte Grey", "PLA", "Generic", "#808080", 215, 55),
]
SAMPLE_LEFT = (24 * 60 + 3 * 60 + 12) * 60    # 1d 3h 12m remaining
SAMPLE_FILE = "3DBenchy_x40_4colour"
# The sample's job queue: name, hours, grams, meters, materials
SAMPLE_QUEUE = [("Cable_clips_x12_PETG", 0.75, 22.4, 7.32, ["PETG"]),
                ("Spool_holder_PLA", 2.2, 96.0, 32.21, ["PLA"]),
                ("Phone_stand_PLA_TPU", 1.1, 41.5, 13.87, ["PLA", "TPU"])]
# Klipper's toolheads (extruder, extruder1, ...) and the fields pushraker
# adds to them: the filament loaded, the MMU slot feeding it
RX_EXTRUDER = re.compile(r"extruder(\d*)")
EXTRUDER_ADDED = ("filament", "slot")
# extruders.<list>: every toolhead's value, as a list. Klipper's fields...
EXTRUDERS_KLIPPER = {"temperatures": "temperature", "targets": "target",
                     "powers": "power",
                     "nozzle_diameters": "nozzle_diameter"}
# ...and pushraker's (the filament loaded, the slot)
EXTRUDERS_ADDED = {"filaments": ("filament", "name"),
                   "materials": ("filament", "material"),
                   "vendors": ("filament", "vendor"),
                   "colors": ("filament", "color"),
                   "grams_left": ("filament", "grams_left"),
                   "grams_full": ("filament", "grams_full"),
                   "percent_left": ("filament", "percent_left"),
                   "slots": ("slot",)}
TITLES = {
    "started": "▶️ {name} started",
    "preprint_done": "📐 {name} pre-print calibrations complete",
    "layer_started": "🎬 {name} first layer started",
    "first_layer": "🔍 {name} {ordinal} layer complete",
    "progress": "⏳ {name} {pct}%",
    "status_report": "⏱️ {name} status report",
    "paused": "⏸️ {name} paused",
    "resumed": "▶️ {name} resumed",
    "recovered": "▶️ {name} resumed after power loss",
    "object_complete": "📦 {name} object complete",
    "complete": "✅ {name} complete",
    "cancelled": "🚫 {name} cancelled",
    "calibration": "📐 {name} {what} complete",
    "macro": "📣 {name} {title}",
    "calibration_failed": "📐 {name} {what} failed",
    "intervention": "👋 {name} user intervention needed",
    "file_pause": "👋 {name} paused by the print job",
    "upcoming_pause": "🔜 {name} pause in {left}",
    "chamber_waiting": "🌡️ {name} waiting for chamber temperature",
    "chamber_reached": "🌡️ {name} chamber temperature reached",
    "chamber_timeout": "⚠️ {name} timed out waiting for chamber "
                       "temperature, printing anyway",
    "chamber_stalled": "⚠️ {name} chamber not heating",
    "chamber_fault": "⚠️ {name} chamber heater fault",
    "chamber_disconnected": "⚠️ {name} chamber heater disconnected",
    "error": "⚠️ {name} Error: {kind}",
    "warning": "⚠️ {name} Warning",
    "shutdown": "🛑 {name} Error: shutdown",
    "power_loss": "🔌 {name} power loss",
    "driver_hot": "🌡️ {name} driver running hot",
    "printer_on": "🟢 {name} is on",
    "klipper_restart": "🔄 {name} Klipper restarted",
    "bed_cooled": "🛏️ {name} bed cooled to {limit} °C",
    "filament_loaded": "🧵 {name} filament loaded",
    "filament_loaded_unknown": "🧵 {name} unknown spool loaded",
    "filament_unloaded": "🧵 {name} filament unloaded",
    "filament_short": "🧵 {name} not enough filament",
    "filament_close": "🧵 {name} filament may be insufficient",
    "filament_unknown": "🧵 {name} filament amount unknown",
    "filament_problems": "🧵 {name} filament problems on {n} toolheads",
    "filament_low": "🧵 {name} spool running low",
    "filament_lows": "🧵 {name} spools running low on {n} toolheads",
    "spool_switch": "🔄 {name} switched to backup spool",
    "slot_empty": "🧵 {name} spool in ACE slot ran out",
}
IMAGE_KINDS = ("render", "snapshot", "spool", "none")
# machine_state_manager.main_state values of the manual calibrations run
# from the touchscreen (klippy/extras/machine_state_manager.py); the
# calibration is complete when the state goes back to IDLE (0; PRINTING
# is 1, seen in the Moonraker log as "machine state: {...}")
# (the calibrations and their states are the printer's: printers.py)
# action_code values (same file) of the steps that wait for a person:
# MANUAL_CLEAN_EXTRUDER..3 (brush the nozzle, then tap the screen)
# (manual_clean: printers.py)
# ...and a calibration sitting at action IDLE (0) this long, with Klipper
# idle too (idle_timeout "Ready": no moves, no heat-up running), is the
# screen waiting for a tap (plate out / plate back in). Picking up and
# heating a toolhead also runs at action IDLE, for longer than this, but
# Klipper is "Printing" then, which restarts the count.
INTERVENTION_HOLD = 15.
# Filament loaded / unloaded: print_task_config.filament_exist per toolhead
# (the toolhead's sensor, or the feeder's). It can flicker while filament
# is fed, so a change is reported once it has held this long. Not during
# a print job: runouts and refills have their own notifications.
FILAMENT_CHANGE_SETTLE = 3.
FEED_PREFIX = "filament_feed "      # Snapmaker U1: left, right
# The same change from the feeder and from filament_exist: reported once
FILAMENT_CHANGE_SAME = 120.
FAULT_ROWS = ("error", "warning", "shutdown")
# Chamber temperature, whatever heats the chamber: a print job "waits" when,
# before its first layer, there is a chamber target and the chamber is below
# it. Targets come from any heater_generic (DragonBreath, Panda Breath,
# others; M141/M191) or Snapmaker's own chamber wait (WAIT_CHAMBER_TEMP,
# which only runs with Snapmaker's purifier connected and shows as action
# PREHEAT_CHAMBER). M191 releases a few degrees short of the target
# (DragonBreath: 5 °C), so within this of it counts as reached.
CHAMBER_ROWS = ("chamber_waiting", "chamber_reached", "chamber_fault")
CHAMBER_TOLERANCE = 5.
# Waiting with no rise of this much for this long: "not heating"
CHAMBER_STALL_RISE = 1.
CHAMBER_STALL_TIME = 600.
# A chamber wait counts once it has lasted this long: the printer's own
# wait can end within seconds (it asks for 45 °C in keep-warm mode and
# gives up at once with the lid off), and that is not worth two
# notifications. Nothing is sent about a wait that ended sooner.
CHAMBER_WAIT_MIN = 30.
# (the chamber sensor's name and the preheat action: printers.py)
DRAGONBREATH = "dragonbreath"
# The settings file is re-read this often for edits made by hand
SETTINGS_POLL = 20.
# The Klipper macro holding what the print hooks do (klipper/pushraker.cfg)
HOOKS_MACRO = "_NTFY_HOOKS"
ORDINALS = {1: "1st", 2: "2nd", 3: "3rd"}
SNAPSHOT_TIMEOUT = 5.
SNAPSHOT_TOTAL = 10.        # seconds for a whole picture, however it trickles
SNAPSHOT_MAX = 5 * 1024 * 1024
# A pause is reported when it starts; the head moves away from the part
# afterwards, so the snapshot waits (the bed doesn't lower on a pause).
PAUSE_SNAPSHOT_DELAY = 3.
# A runout pause on a toolhead the printer can refill from a backup spool:
# the printer swaps toolheads within ~10 s and resumes by itself, so the
# error is held this long and dropped if the refill happens (the "Switched
# to backup spool" notification says it instead)
REFILL_WAIT = 25.
# multiACE (klipper/extras/ace.py): with Quad Replenish on, a runout on a
# head fed by an ACE is reloaded from another slot of the ACE (a full load
# takes ~90 s) and the print job resumes by itself: the error is held
# this long instead. Status fields read from the `ace` object; indices in
# it are 0-based, shown 1-based like multiACE's own messages.
ACE_OBJECT = "ace"
ACE_FIELDS = ["head_source", "aces", "mode", "head_ace",
              "quad_replenish", "quad_first", "swap_in_progress"]
ACE_REFILL_WAIT = 180.
MACRO_PREFIX = "notify "
# RESPOND PREFIX=notify_custom MSG=pushraker.<name>: send a custom
# notification; MSG="pushraker.<name> <Jinja added at the end>"
CUSTOM_PREFIX = "notify_custom "
# RESPOND PREFIX=notify_pause MSG="<why>" (or _NTFY_PAUSE_REASON MSG=...,
# pushraker.cfg), just before a macro pauses the print job: why, for the
# Print paused notification. Used once, by a pause within this long
PAUSE_PREFIX = "notify_pause "
# The print hooks' console line (klipper/pushraker.cfg, _NTFY_SEND):
# RESPOND PREFIX=pushraker_hook MSG="<event>", read by every pushraker
# connected to the printer (this one, and one on another computer)
HOOK_PREFIX = "pushraker_hook "
PAUSE_REASON_WAIT = 60.
# A Klipper error ("!! ...") this recent explains a pause
PAUSE_CONSOLE_WAIT = 10.
# A runout sensor that lost its filament this recently explains a pause.
# Its state at the pause says nothing: on a printer with an MMU, sensors are
# empty in normal use (the toolhead's during a filament change, a gate's
# after its spool ran out and a backup took over, a buffer's)
RUNOUT_PAUSE_WINDOW = 30.
PAUSE_REASON_MAX = 200
RUNOUT_SENSORS = ("filament_switch_sensor ", "filament_motion_sensor ")
# (the pushraker. keeps a plain word from setting one off by chance)
CUSTOM_CALL = "pushraker."
RX_CUSTOM_CALL = re.compile(r"pushraker\.([A-Za-z0-9_]+)(?:\s+(.*))?",
                            re.I | re.S)
# Custom notifications' conditions are checked this often (seconds); one
# isn't sent again within CUSTOM_GAP of the last
CUSTOM_INTERVAL = 5.
CUSTOM_GAP = 60.
# Evaluated at an event (layer change, tool change...): sent each time it's
# true then, but not again within CUSTOM_EVENT_GAP seconds
CUSTOM_EVENT_GAP = 10.
# Events being evaluated at once, at most (a macro printing hundreds of
# console lines): the rest are skipped
CUSTOM_EVENT_PENDING = 20
MACRO_SEP = " || "
MACRO_LEVELS = ("min", "low", "default", "high", "max")
# Incoming webhooks: POST here with ?key=<the webhook's key>
HOOK_ENDPOINT = "/server/pushraker/hook"
# A picture another program sends with a notification (base64): at most this
# big, decoded
API_PICTURE_MAX = 10 * 1024 * 1024
# (runout_exception_id: printers.py)
# Before each attempt, wait this long at most for the printer to have a
# network (Wi-Fi is often not up yet right after boot). Waiting doesn't
# count as an attempt; nothing has been sent, so it can't cause doubles.
NETWORK_WAIT = 600.
NETWORK_POLL = 5.
# Spoolman notifications: how often to read the spools' remaining weight
# during a print. A toolhead is "may be insufficient" (orange) when it has
# enough by less than max(20 g, 5% of what it needs).
FILAMENT_POLL = 60.
FILAMENT_CLOSE = 0.05
FILAMENT_CLOSE_G = 20.
RANK = {"green": 0, "orange": 1, "red": 2}
# Message length limits: (counted in characters?, limit). ntfy's is 4096
# bytes; Pushover's 1024 characters. Longer messages are split between
# toolheads, and names shortened with "…" only if one toolhead won't fit.
# Telegram's is 4096 characters after HTML escaping and the links.
# Discord's embed text is 4096 characters, after Markdown escaping and links.
BODY_LIMITS = {"pushover": (True, 1024), "ntfy": (False, 4000),
               "telegram": (True, 3500), "discord": (True, 3500)}
# Discord's embed colour (Apprise notification type) for each notification
NOTIFY_TYPES = {"complete": "success", "object_complete": "success",
                "calibration": "success", "chamber_reached": "success",
                "chamber_fault": "warning",
                "driver_hot": "warning", "error": "failure",
                "warning": "failure", "shutdown": "failure",
                "power_loss": "failure", "filament_short": "failure",
                "cancelled": "warning", "paused": "warning",
                "file_pause": "warning",
                "filament_low": "warning", "spool_switch": "warning",
                "slot_empty": "warning"}
# The status card's state (Discord and email) for the notifications that report one
# before Klipper shows it (the print-end hooks run while it says printing)
CARD_ROW_STATE = {"complete": "complete", "cancelled": "cancelled",
                  "error": "error", "shutdown": "error",
                  "paused": "paused", "file_pause": "paused"}
# Notifications that aren't about the printer's state get no status card
# (software updates: the last print's state and temperatures don't belong)
NO_CARD_ROWS = frozenset({"updates"})
FILE_CAP = 30
# Emails about one print go in one thread (see _email_prepare). Faults
# join it while printing and this long after the print ended.
THREAD_ROWS = ("started", "preprint_done", "layer_started", "first_layer",
               "progress_25", "progress_50",
               "progress_75", "status_report", "paused", "file_pause",
               "upcoming_pause", "resumed", "object_complete",
               "complete", "cancelled", "bed_cooled",
               "chamber_waiting", "chamber_reached", "chamber_fault",
               "filament_change", "filament_short", "filament_low",
               "spool_switch", "slot_empty")
THREAD_FAULT_WINDOW = 120.
NAME_CAP_MIN = 8
PTC_FIELDS = ["extruder_map_table", "filament_spool_id", "extruders_used",
              "auto_replenish_filament", "replenish_ignore_color",
              "filament_exist", "filament_vendor", "filament_type",
              "filament_sub_type", "filament_color_rgba",
              "filament_color_multi"]
# The pre-print calibrations chosen for a job (printers that have them)
PREPRINT_FIELDS = ["auto_bed_leveling", "flow_calibrate",
                   "flow_calib_extruders", "shaper_calibrate",
                   "extruders_used"]
# The printer refills only from a toolhead with the same nozzle
# (extruders: printers.py)
NOZZLE_FIELDS = ["nozzle_diameter", "nozzle_volume_type"]
# A job that starts this far into its file is a power-loss recovery
RECOVERY_MIN_PROGRESS = 0.01
# ...and either kept its print time, or is this far in (a small file's
# start G-code alone is past 1 %)
RECOVERY_MIN_TIME = 30.
RECOVERY_SURE_PROGRESS = 0.10
# Below this file progress, time left comes from the slicer estimate rather
# than print time / progress (the first layer alone makes that ratio useless)
EARLY_PROGRESS = 0.10
SEND_RETRY_DELAYS = (6, 10, 30)
# ntfy timestamps messages to the second and its app orders by that time:
# two sends this far apart can't share a second and swap places
SEND_GAP = {"ntfy": 2.}   # seconds before each retry of a failed send
# Within one service (services never wait on each other), faults go ahead of
# everything else, and these status notifications are dropped if they could
# not be sent this long after they happened (e.g. a long outage): a 25%
# notification an hour late is noise. Faults and complete never expire.
URGENT_ROWS = ("error", "warning", "shutdown", "power_loss",
               "chamber_fault")
EXPIRING_ROWS = ("started", "preprint_done", "layer_started", "first_layer",
                 "progress_25",
                 "progress_50", "progress_75", "object_complete",
                 "chamber_waiting", "chamber_reached", "filament_change")
STATUS_EXPIRY = 300.
# Spoolman usage counts as tracked once spools lost this much; if nothing
# was used by this far into the file, it isn't tracked and the filament
# checks during the print job are skipped (the one at the start still runs)
USAGE_MIN_G = 0.5
USAGE_GRACE = 0.05
# Wait this long for the server's answer (Apprise default: 4 s), so a slow
# upload that the server accepted is not counted as failed and sent twice.
SEND_READ_TIMEOUT = 60.
# Apprise's default (4 s) is short for a slow or relayed connection
SEND_CONNECT_TIMEOUT = 10.
# (power_loss_env_paths: printers.py)
PL_WAIT_TIME = 60.
BOOT_WINDOW = 600.
# Printer on: Klipper's first ready this long after boot at most counts as
# the printer being switched on (BOOT_WINDOW); the boot's ID makes it once
# per boot, also when Moonraker restarts soon after (the tests swap both)
UPTIME_PATH = "/proc/uptime"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
# After boot the camera service may still be starting: the power-loss
# snapshot is retried this long before sending without it.
PL_CAMERA_WAIT = 45.
PL_CAMERA_POLL = 5.

FaultKey = Tuple[Any, Any, Any]
GCODE_EXTS = (".gcode", ".gco", ".g")
# The X and Y stepper drivers report their own temperature (TMC2240 ADC);
# the alert goes once per print job, and again after a pause (so a print
# job paused for the heat and resumed can warn a second time)
# (drivers: printers.py, found from the object list)
DRIVER_HOT_DEFAULT = 105
# Bed cooled: the bed is looked at this often after a print ends, for at
# most this long (a bed held hot by hand never sends)
BED_COOL_DEFAULT = 40
BED_COOL_POLL = 15.
BED_COOL_MAX = 3 * 3600.
# Print-by-object (Orca "print_sequence = by object"): the slicer's config
# block at the end of the file says so, and its EXCLUDE_OBJECT markers tell
# Klipper which object is being printed. Layer numbers run on across the
# objects, so an object's own layer is counted from the layer it began on.
CONFIG_TAIL = 256 * 1024
# Pauses the print job itself asks for, put there by the slicer ("add
# pause", "change filament") or by hand: PAUSE, M601, M226, M0, M1, M600,
# and Orca's ;PAUSE_PRINT marker (followed by the printer's pause G-code).
# A marker and a command within PAUSE_MERGE bytes are one pause. The
# pause is told from a person's by virtual_sdcard.file_position, which
# sits just past the pause line when the file did it.
RX_PAUSE_CMD = re.compile(rb"^(PAUSE|M601|M226|M0|M1|M600)\b[ \t]*([^;\r\n]*)"
                          rb"(?:;[ \t]*([^\r\n]*))?", re.I)
RX_PAUSE_MARK = re.compile(rb"^;[ \t]*PAUSE_PRINT\b", re.I)
RX_LAYER = re.compile(rb"^;[ \t]*(LAYER_CHANGE|LAYER:[ \t]*(\d+))", re.I)
RX_M117 = re.compile(rb"^M117[ \t]+([^\r\n]*)", re.I)
PAUSE_MERGE = 400
PAUSE_WINDOW = 2048
# The whole file is searched for the two above, this much at a time: it can
# be hundreds of MB, more than a printer has memory for. The few lines that
# can matter are found by a compiled search, not by Python going over each
FILE_PIECE = 256 * 1024
FILE_LINE_MAX = 256 * 1024     # a file with no line ends is cut here
# (from the line end before it: a search that begins with one fixed byte
# skips the moves in between six times as fast)
RX_MAYBE_M73 = re.compile(rb"\n([Mm]73[ \t][^\n]*)")
RX_MAYBE = re.compile(rb"\n([;PpMm][^\n]*)")
RX_BY_OBJECT = re.compile(rb"^; *print_sequence *= *by object *$", re.M)
# When the file was sliced, from its header: "; generated by OrcaSlicer
# 2.3.0 on 2025-03-20 at 15:39:31" (PrusaSlicer adds UTC)
RX_SLICED = re.compile(rb"^; *generated by .*? on (\d{4}-\d{2}-\d{2}) at "
                       rb"(\d{1,2}:\d{2}(?::\d{2})?)( UTC)?", re.M | re.I)
HEADER_HEAD = 16384
RX_OBJECT_NAME = re.compile(r"^(.*?)_id_(\d+)_copy_(\d+)$")


def uptime_text(seconds: float) -> str:
    """How long ago the printer booted: "45 s", "2 min 5 s"."""
    t = max(0, int(seconds))
    return f"{t // 60} min {t % 60} s" if t >= 60 else f"{t} s"


def shown(filename: str) -> str:
    """File name as shown to people: without the G-code extension (Klipper
    only prints .gcode, .gco and .g files)."""
    low = filename.lower()
    for ext in GCODE_EXTS:
        if low.endswith(ext) and len(filename) > len(ext):
            return filename[:-len(ext)]
    return filename


def format_code(ex: Dict[str, Any]) -> str:
    try:
        return "%04d-%04d-%04d-%04d" % (
            int(ex["level"]), int(ex["id"]), int(ex["index"]),
            int(ex["code"]))
    except (KeyError, TypeError, ValueError):
        return "-".join(str(ex.get(k)) for k in ("level", "id", "index",
                                                  "code"))


# Klipper's fault messages are internal ("detected noodle"). The printer's
# screen shows its own text per code, from the firmware's exception text
# file ("<id>-<index>-<code>": "<title>_<details>"); notifications use the
# same. Faults it doesn't list keep Klipper's message.
# (exception_text_paths: printers.py; set by the component once the
# printer is known)
EXCEPTION_TEXT_PATHS: Tuple[str, ...] = tuple(
    p for cls in printers.PRINTERS for p in cls.exception_text_paths)
_exception_text: Optional[Dict[str, str]] = None


def exception_text() -> Dict[str, str]:
    global _exception_text
    if _exception_text is None:
        _exception_text = {}
        for path in EXCEPTION_TEXT_PATHS:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _exception_text = {str(k): str(v) for k, v in data.items()}
                    break
            except Exception as e:
                logging.info("[pushraker] no exception texts in "
                             "%s: %s", path, e)
    return _exception_text


# An emoji before the error code for some kinds of fault, by module id and
# code (any toolhead), going by each code's text in exception_en-GB.json.
# Codes not listed get none.
def _codes(module: int, *codes: Any) -> Set[Tuple[int, int]]:
    out: Set[Tuple[int, int]] = set()
    for c in codes:
        for n in (c if isinstance(c, range) else (c,)):
            out.add((module, n))
    return out


FAULT_EMOJI: Dict[Tuple[int, int], str] = {}
for _emoji, _set in (
    # Temperature: heating module, nozzle, heated bed, chamber
    ("🌡️", _codes(522, 15) | _codes(523, 1, 2, 3, 36) | _codes(526, 0, 1)
     | _codes(527, 0) | _codes(533, 1)),
    ("💾", _codes(531, 9)),                                # storage space
    ("☁️", _codes(531, 7, 11, 12)),                        # cloud print file
    # Calibration (vibration compensation, flow, XYZ offset, homing)
    ("📐", _codes(522, 21) | _codes(523, 9000, 9001)
     | _codes(530, range(0, 10), 18, 19, 20, 23, range(24, 29))),
    ("🍝", _codes(532, 2)),                                # spaghetti
    # Spool and filament: runout, filament info, feeder loading/unloading
    ("🧵", _codes(523, 0, 39) | _codes(525, 0, 1, 2, 3, 5, 6, 8,
                                         range(10, 16), range(30, 36), 70,
                                         90)),
    # Toolhead: swapping, picking, parking, detached, placement, Pogopin,
    # maintenance
    ("🔧", _codes(523, range(7, 36), range(37, 38), range(40, 48))
     | _codes(528, 13, 14) | _codes(530, range(13, 17))),
):
    for _k in _set:
        FAULT_EMOJI[_k] = _emoji


def fault_emoji(ex: Dict[str, Any]) -> str:
    try:
        return FAULT_EMOJI.get((int(ex.get("id")), int(ex.get("code"))), "")
    except (TypeError, ValueError):
        return ""


def describe(ex: Dict[str, Any]) -> str:
    """Error code and the text the printer shows for it, e.g.
    "0002-0532-0000-0002: Possible Spaghetti Defect Detected" and the
    screen's advice on the next line."""
    msg = str(ex.get("message") or "").strip()
    try:
        key = "%04d-%04d-%04d" % (int(ex.get("id")), int(ex.get("index")),
                                  int(ex.get("code")))
    except (TypeError, ValueError):
        key = ""
    text = exception_text().get(key, "")
    title, _, details = text.partition("_")
    emoji = fault_emoji(ex)
    code = f"{emoji} {format_code(ex)}" if emoji else format_code(ex)
    if not title.strip():
        return f"{code}: {msg}"
    return "\n".join(x for x in (f"{code}: {title.strip()}",
                                 details.strip()) if x)


def fault_event(ex: Dict[str, Any]) -> Dict[str, Any]:
    """event.fault: a fault's parts for a template. text is what the
    notifications write (code, the screen's title and advice)."""
    try:
        key = "%04d-%04d-%04d" % (int(ex.get("id")), int(ex.get("index")),
                                  int(ex.get("code")))
    except (TypeError, ValueError):
        key = ""
    title, _, details = exception_text().get(key, "").partition("_")
    return {"code": format_code(ex), "emoji": fault_emoji(ex) or None,
            "title": title.strip() or None,
            "details": details.strip() or None,
            "message": str(ex.get("message") or "").strip() or None,
            "level": ex.get("level"), "text": describe(ex)}


def coded(ps: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Snapmaker fault recorded in print_stats, if any."""
    ex = ps.get("exception") or {}
    if isinstance(ex, dict) and ex.get("code") is not None:
        return ex
    return None


def fault_key(ex: Dict[str, Any]) -> FaultKey:
    return (ex.get("id"), ex.get("index"), ex.get("code"))


TEMPLATE_TIMEOUT = 2.       # seconds a template may take to render

# CodeMirror for the template editor, installed on request: the build in
# this version's codemirror/ folder on GitHub (codemirror/build.sh),
# checked against this checksum. Upgrading pushraker updates it.
CODEMIRROR = {
    "version": "6.36.8",
    "file": "pushraker-codemirror.js",
    "sha256": "dc239946479e8a3d28ee9cb914e4c0d2f7ae77f501414a232cdaa373795aad45",
    "size": 327508,
    "url": "https://raw.githubusercontent.com/noon92/pushraker/{ref}/"
           "codemirror/{file}",
    "licence_url": "https://raw.githubusercontent.com/noon92/pushraker/"
                   "{ref}/codemirror/LICENSE.txt",
    "project": "https://codemirror.net/",
}
CODEMIRROR_TIMEOUT = 60.


def cm_refs(version: str) -> List[str]:
    """Where on GitHub this version's CodeMirror build is: its release tag
    (a test build, 0.4.3+test2, uses its release's: it has no tag of its
    own), then main. The checksum decides whether what's there is right."""
    return ["v" + version.split("+")[0], "main"]

# The preview's render: the sample print job (four 3DBenchy, public
# domain since 2025, drawn from the official model)
SAMPLE_RENDER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "web", "sample-render.jpg")

# event.* a notification has only sometimes: shown in the tree
# What a custom notification evaluated at an event has in event.*
CUSTOM_SAMPLES: Dict[str, Dict[str, Any]] = {
    "layer": {"layer": 120, "previous_layer": 119},
    "tool": {"toolhead": "extruder1", "previous_toolhead": "extruder"},
    "object": {"object": {"name": "Benchy", "number": 2, "count": 4},
               "previous_object": {"name": "Calibration cube", "number": 1,
                                   "count": 4}},
    "excluded": {"object": {"name": "Benchy", "number": 2, "count": 4}},
    "progress": {"progress": 50},
    "console": {"message": "Probe triggered at z=0.012"},
}
# job.pause in the preview: a pause planned in the file
SAMPLE_PAUSE = {"planned": True, "number": 1, "layer": 42,
                "kind": "filament change", "message": "Change to red"}
SAMPLE_EXTRA: Dict[str, Dict[str, Any]] = {
    "paused": {"planned": True, "pause": {
        "number": 1, "layer": 42, "kind": "filament change",
        "message": "Insert the magnets"}},
    "complete": {"object": {"name": "3DBenchy #3", "number": 3,
                            "count": 40}},
}

# The preview's sample spools: (name, spool id, grams left, colour)
SAMPLE_SPOOLS = [("Bambu PLA Basic White", 7, 780., (245, 245, 245)),
                 ("Elegoo PETG HF Black", 12, 95., (28, 28, 28)),
                 ("eSun TPU 95A Orange", 18, 410., (249, 140, 54)),
                 ("Elegoo PETG HF Black", 14, 640., (28, 28, 28))]

# Moving to templates: what each notification's default template gave
# against what was sent (see _parity)
PARITY_LOG: List[Tuple[str, str, str, str]] = []

# job.* paths that have values under them (a View in a template); some
# are values themselves too ({{ job.time.remaining }})
JOB_BRANCHES = [re.compile(p) for p in (
    r"time", r"time\.remaining", r"filaments", r"filament\d+",
    r"queue", r"queue\.next", r"queue\.(?:job)?\d+", r"extruders",
    r"pauses", r"pause\d+", r"pause", r"objects")]

# job.* values: while a print job runs or is paused, and this long after it
# ends, for the notifications sent just after it
JOB_KEEP = 300.

format_duration = tp.format_duration      # 57h 22m: one style everywhere


class ChannelGate:
    """One service's send order. Each notification takes a ticket when it
    happens: (urgency, sequence). A send attempt waits until its ticket is
    the first one still pending and nothing else is sending, so
    notifications arrive in the order they happened (resumed never before
    paused), except that faults go ahead of status notifications. A ticket
    is held until its notification is sent or given up, so one that is
    waiting to retry holds the channel's later notifications back (they
    would arrive out of order otherwise); faults, with a lower ticket, go
    ahead of it. Services never wait on each other."""

    def __init__(self) -> None:
        self._seq = 0
        self._tickets: Set[Tuple[int, int]] = set()
        self._busy: Optional[Tuple[int, int]] = None
        self._cond: Optional[asyncio.Condition] = None
        self.last_sent = -1e9   # monotonic time the last attempt ended

    def _condition(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def ticket(self, urgent: bool) -> Tuple[int, int]:
        self._seq += 1
        t = (0 if urgent else 1, self._seq)
        self._tickets.add(t)
        return t

    async def acquire(self, t: Tuple[int, int]) -> None:
        cond = self._condition()
        async with cond:
            await cond.wait_for(
                lambda: self._busy is None and min(self._tickets) == t)
            self._busy = t

    async def release(self, t: Tuple[int, int]) -> None:
        cond = self._condition()
        async with cond:
            if self._busy == t:
                self._busy = None
            cond.notify_all()

    async def done(self, t: Tuple[int, int]) -> None:
        cond = self._condition()
        async with cond:
            self._tickets.discard(t)
            if self._busy == t:
                self._busy = None
            cond.notify_all()


class Ticket(NamedTuple):
    gate: ChannelGate
    ticket: Tuple[int, int]
    created: float              # monotonic time the notification happened


# Console lines (Fluidd/Mainsail): what was sent, to which services, and
# each failed attempt with a few words on why. Failed attempts of one
# notification with the same cause, at the same attempt, within this many
# seconds are one line.
CONSOLE_GROUP = 1.
CHANNEL_NAMES = {"ntfy": "ntfy", "gotify": "Gotify", "pushover": "Pushover",
                 "telegram": "Telegram", "discord": "Discord",
                 "email": "email", "webhook": "webhook"}
CHANNEL_ORDER = list(CHANNEL_NAMES)
# Which service an Apprise log line is about: the file that logged it
APPRISE_SOURCES = (("discord.py", "discord"),
                   ("email", "email"), ("ntfy", "ntfy"),
                   ("gotify", "gotify"), ("pushover", "pushover"),
                   ("telegram", "telegram"), ("discord", "discord"),
                   ("json", "webhook"))
SMTP_PHRASES = {421: "server busy", 450: "mailbox busy", 451: "server busy",
                530: "login required", 534: "login rejected",
                535: "login rejected", 550: "rejected", 553: "rejected",
                554: "rejected"}


def short_cause(messages: List[str]) -> str:
    """Why a send failed, in a few words, from what Apprise logged:
    "401 Unauthorized", "timed out", "SSL error", "535 login rejected"."""
    text = " | ".join(messages)
    low = text.lower()
    # ntfy's own codes have five digits, the HTTP status first (40301)
    m = re.search(r"error=(\d{3})(?:\d{2})?\b", text)
    if m:
        code = int(m.group(1))
        try:
            return f"{code} {http.HTTPStatus(code).phrase}"
        except ValueError:
            return f"HTTP {code}"
    m = re.search(r"\((\d{3}), b['\"]", text)
    if m:
        code = int(m.group(1))
        return f"{code} {SMTP_PHRASES.get(code, 'rejected by server')}"
    if "timed out" in low or "timeout" in low:
        return "timed out"
    if "ssl" in low or "certificate" in low:
        return "SSL error"
    if any(k in low for k in ("name or service not known", "name resolution",
                              "nodename nor servname", "getaddrinfo",
                              "no address associated", "failed to resolve")):
        return "server not found"
    if "connection refused" in low:
        return "connection refused"
    if "connect" in low:
        return "could not connect"
    return "failed"


def jpeg_end(data: bytes, start: int) -> Optional[int]:
    """Where the JPEG at `start` really ends, walking its segments: an
    EXIF thumbnail inside APP1 has an end marker of its own. None while
    it's incomplete; a stream that isn't well formed: its first end
    marker, if any."""
    i, n = start + 2, len(data)
    while i + 1 < n:
        if data[i] != 0xFF:
            end = data.find(b"\xff\xd9", i)
            return end + 2 if end >= 0 else None
        m = data[i + 1]
        if m == 0xFF:
            i += 1
        elif m == 0xD9:
            return i + 2
        elif m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
        else:
            if i + 3 >= n:
                return None
            i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
            if m == 0xDA:       # the image data, up to the next marker
                while True:
                    i = data.find(b"\xff", i)
                    if i < 0 or i + 1 >= n:
                        return None
                    b = data[i + 1]
                    if b == 0 or 0xD0 <= b <= 0xD7:
                        i += 2
                    else:
                        break
    return None


class SnapshotProblem(str):
    """A camera picture that couldn't be taken: no picture (""), with the
    reason. The notification still goes out (with the print's render when
    it has one), and its text says why."""
    why = ""

    def __new__(cls, path: str, why: str) -> "SnapshotProblem":
        obj = super().__new__(cls, path)
        obj.why = why
        return obj


CAMERA_ERROR = "Error sending camera image: {why}"
# A picture older than this says how old (a printer's camera that only
# takes its own pictures now and then: the Creality Hi, one per layer)
CAMERA_OLD = 60.
CAMERA_AGE = "Camera image from {age} ago"


class SnapshotPath(str):
    """A camera picture's file, with a line for the text (`note`: how old
    the picture is, when it's old)."""
    note = ""

    def __new__(cls, path: str, note: str) -> "SnapshotPath":
        obj = super().__new__(cls, path)
        obj.note = note
        return obj


def age_text(seconds: float) -> str:
    """74 s under 2 minutes, 4 min above."""
    t = max(0, int(seconds))
    return f"{t} s" if t < 120 else f"{t // 60} min"


def camera_age_line(age: Optional[float], why: str = "") -> str:
    """"Camera image from 74 s ago: <why>." for a picture older than
    CAMERA_OLD seconds (`why`: the printer's reason, its frame_note), else
    ""."""
    if age is None or age <= CAMERA_OLD:
        return ""
    line = CAMERA_AGE.format(age=age_text(age))
    return f"{line}: {why}." if why else f"{line}."


def camera_line(path: Any) -> str:
    """The camera's line for the text: its error (a SnapshotProblem), or
    the picture's age (a SnapshotPath of an old picture); else ""."""
    why = getattr(path, "why", "")
    if why:
        return CAMERA_ERROR.format(why=why)
    return getattr(path, "note", "") or ""


def with_camera_error(body: str, path: Any) -> str:
    """The text with the camera's line appended (a blank line, then the
    line): its error, or how old an old picture is; else as it was."""
    line = camera_line(path)
    if not line:
        return body
    return f"{body}\n\n{line}"


class AppriseLog(logging.Handler):
    """Apprise's messages per service (debug ones too), to say why a send
    failed. Moonraker's log gets what it got before: Apprise's own logger
    no longer passes records up, and this passes on those at the level it
    logged at (debug lines can hold URLs with tokens)."""
    installed: Optional["AppriseLog"] = None

    def __init__(self, level: int) -> None:
        super().__init__(logging.DEBUG)
        self.forward_level = level
        self.messages: Dict[str, List[str]] = {}

    @classmethod
    def install(cls) -> "AppriseLog":
        if cls.installed is None:
            log = logging.getLogger("apprise")
            cls.installed = cls(log.getEffectiveLevel())
            log.addHandler(cls.installed)
            log.setLevel(logging.DEBUG)
            log.propagate = False
        return cls.installed

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= self.forward_level:
            logging.getLogger().handle(record)
        path = (record.pathname or "").replace("\\", "/")
        # Lowercase: Apprise before 1.7 names its plugins NotifyNtfy.py,
        # NotifyEmail.py...; newer ones ntfy.py, email/...
        where = (path.rsplit("/apprise/", 1)[-1] if "/apprise/" in path
                 else os.path.basename(path)).lower()
        for key, channel in APPRISE_SOURCES:
            if key in where:
                try:
                    msgs = self.messages.setdefault(channel, [])
                    msgs.append(record.getMessage()[:500])
                    del msgs[:-20]
                except Exception:
                    pass
                return

    def take(self, channel: str) -> List[str]:
        return self.messages.pop(channel, [])


PRIORITY_NAMES = ("min", "low", "default", "high", "max")
# {% set image = ... %} in a template: the page's names to the component's
IMAGE_SET = {"none": "none", "render": "render", "camera": "snapshot",
             "graphic": "spool"}


class Destination(NamedTuple):
    channel: str             # "ntfy", "pushover", "email", ... (for logs)
    ap: apprise.Apprise
    email: bool


def has_network() -> bool:
    """True if any interface other than loopback has an active route.

    Read from /proc, so it costs nothing and sends nothing. Unknown (no
    /proc) counts as a network."""
    try:
        with open("/proc/net/route") as f:
            next(f, None)
            for line in f:
                fields = line.split()
                if len(fields) > 3 and fields[0] != "lo" and \
                        int(fields[3], 16) & 0x1:
                    return True
        return False
    except (OSError, ValueError):
        return True


class PushNotifications:
    def __init__(self, config: ConfigHelper) -> None:
        self.apprise_log = AppriseLog.install()
        # Failed attempts waiting CONSOLE_GROUP to be joined into one line
        self._console_pending: Dict[Tuple[Any, ...], List[str]] = {}
        self.server = config.get_server()
        self.eventloop = self.server.get_event_loop()
        self.config_name = config.get_name()
        try:
            app_args = self.server.get_app_args()
        except Exception:
            app_args = {}
        data_path = app_args.get("data_path") or os.path.expanduser(
            "~/printer_data")
        # printer_data/config, also when moonraker.conf lives elsewhere
        config_dir = compat.config_dir(app_args, data_path)
        # pushraker.conf goes in Moonraker's "config" root (what Mainsail
        # and Fluidd show), which isn't always where moonraker.conf is:
        # Kiln OS starts Moonraker with -c /run/moonraker/moonraker.conf,
        # and /run is emptied at every boot
        try:
            root = self.server.lookup_component("file_manager") \
                .get_directory("config")
        except Exception:
            root = ""
        if root and os.path.realpath(root) != os.path.realpath(config_dir):
            old = os.path.join(config_dir, cfgmod.CONF_NAME)
            new = os.path.join(root, cfgmod.CONF_NAME)
            if os.path.isfile(old) and not os.path.exists(new):
                try:
                    shutil.copy2(old, new)
                except OSError:
                    pass
            config_dir = root
        self._low_path = os.path.join(data_path, ".pushraker.json")
        # CodeMirror, when installed: <data>/pushraker/codemirror/
        self._cm_dir = os.path.join(data_path, "pushraker", "codemirror")
        # Thumbnails read from G-code headers Moonraker didn't parse
        self._thumb_dir = os.path.join(data_path, "pushraker", "thumbs")
        # 0.1 kept it under this name; moved on first read
        self._old_low_path = os.path.join(data_path, ".push_notifications.json")
        # Where the settings come from: pushraker.conf (the page edits it,
        # the component re-reads it), or, when the [pushraker]
        # section itself carries notification options, those (the old
        # generated config, and the tests)
        self.store: Optional[cfgmod.Store] = None
        self.settings: Dict[str, Any] = {}
        self.env = cfgmod.Env()
        # The harness's, when it names one; else the printer profile's
        self._error_index_url: str = config.get("error_index_url", "")
        # A harness moving users over from an older setup: settings to read
        # when there is no pushraker.conf yet ("<file> <section>", INI; the
        # secrets likewise), and files that setup generated, renamed to
        # <file>.old at start so they don't load next to pushraker
        self.import_settings = config.get("import_settings", "").split()
        self.import_secrets = config.get("import_secrets", "").split()
        self.retire_files = [p.strip() for p in
                             config.get("retire_files", "").split(",")
                             if p.strip()]
        self.hook_values: Dict[str, int] = {}
        self._hooks_warned = False
        # Mainsail's sidebar link as last applied (None: not yet)
        self._sidebar_want: Optional[bool] = None
        legacy = config.get("settings", "file") == "options" or any(
            config.get(k, None) is not None for rid in ROW_IDS
            for k in (rid, f"{rid}_email", f"{rid}_webhook"))
        if not legacy:
            self.store = cfgmod.Store(
                config.get("config_dir", config_dir),
                config.get("data_dir", data_path),
                name=config.get("name", "Printer"))
        self._apply_options(self._legacy_options(config) if legacy else {})
        self._init_state()
        compat.register_job_events(self.server, self._on_job_event)
        # Older Moonraker sends status updates as an event rather than to a
        # subscription callback
        try:
            self._status_cb = compat.takes_status_callback(
                self.server.lookup_component("klippy_apis"))
        except Exception:
            self._status_cb = True
        if not self._status_cb:
            self.server.register_event_handler(
                "server:status_update", self._on_status_event)
        for event in EXCEPTION_EVENTS:
            self.server.register_event_handler(event, self._on_exception)
        self.server.register_event_handler(
            "server:klippy_shutdown", self._on_klippy_shutdown)
        self.server.register_event_handler(
            "server:klippy_ready", self._on_klippy_ready)
        self.server.register_remote_method(REMOTE_METHOD, self._on_remote)
        self.server.register_remote_method(OLD_REMOTE_METHOD, self._on_remote)
        self.server.register_event_handler(
            "server:gcode_response", self._on_gcode_response)
        if self.store is not None:
            # /server/pushraker/...; /server/push_notifications/... is what
            # 0.1.x answered on, kept so nothing that used it breaks
            for base in ("/server/pushraker", "/server/push_notifications"):
                for path, methods, handler in (
                        ("config", ["GET", "POST"], self._ep_config),
                        ("test", ["POST"], self._ep_test),
                        ("objects", ["GET"], self._ep_objects),
                        ("preview", ["POST"], self._ep_preview),
                        ("preview_image", ["POST"],
                         self._ep_preview_image),
                        ("codemirror", ["GET", "POST"], self._ep_codemirror),
                        ("codemirror_js", ["GET"], self._ep_codemirror_js),
                        ("status", ["GET"], self._ep_status),
                        ("hooks", ["GET", "POST"], self._ep_hooks),
                        ("backup", ["POST"], self._ep_backup)):
                    try:
                        self.server.register_endpoint(
                            f"{base}/{path}", methods,
                            self._guarded(handler))
                    except Exception as e:
                        logging.error("[pushraker] endpoint "
                                      "%s/%s: %s", base, path, e)
            # The settings page itself, for printers without an nginx of
            # their own to serve it from (open http://<printer>:7125/server/
            # pushraker/page)
            try:
                compat.register_page(self.server, PAGE_ENDPOINT,
                                     self._ep_page)
            except Exception as e:
                logging.error("[pushraker] page endpoint: %s", e)
            # Incoming webhooks: other programs send notifications with a
            # URL of their own; its key is the only lock (no Moonraker
            # login, so a program outside the network can use it)
            try:
                compat.register_open(self.server, HOOK_ENDPOINT,
                                     self._ep_hook)
            except Exception as e:
                logging.error("[pushraker] incoming webhook endpoint: %s",
                              e)
            self._spawn(self._watch_settings())
            self._spawn(self._custom_watch())
            self._spawn(self._cm_follow())
            self._retire()

    def _guarded(self, handler: Any) -> Any:
        """An endpoint that another site's page, in a browser that reaches
        this printer, can't change anything with (door.py)."""
        async def run(web_request: Any) -> Any:
            if not door.allowed(web_request):       # (takes the key out)
                raise self.server.error(
                    "Refused: this request came from another website. (On "
                    "pushraker's own page: reload the page)",
                    door.REFUSED)
            return await handler(web_request)
        return run

    async def _ep_page(self, web_request: Any) -> str:
        """The settings page (web/index.html), read again when it changed
        (a package upgrade without a Moonraker restart)."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "web", "index.html")
        try:
            stamp = os.stat(path).st_mtime_ns
            if self._page is None or self._page[0] != stamp:
                with open(path, encoding="utf-8") as f:
                    self._page = (stamp, f.read())
        except OSError as e:
            raise self.server.error(f"settings page unavailable: {e}", 500)
        return self._page[1]

    async def close(self) -> None:
        """Moonraker shutting down or restarting (it reuses the process):
        stop the settings watcher and whatever else is in flight."""
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    def _legacy_options(self, config: ConfigHelper) -> Dict[str, str]:
        """The options of a [pushraker] section that carries the
        notifications itself (URLs may refer to Moonraker's secrets)."""
        out: Dict[str, str] = {}
        for key in ("name", "snapshot_url", "layers_complete",
                    "first_layer_objects", "filament_change_events",
                    "timezone", "min_level", "settle_time", "repeat_interval",
                    "spoolman_url", "filament_low_percent",
                    "filament_low_grams", "filament_unknown", "driver_temp",
                    "web_ui_url", "camera_url", "macro_priority",
                    "error_index_url", "console", "external_gcode"):
            v = config.get(key, None)
            if v is not None:
                out[key] = str(v)
        for rid in ROW_IDS:
            for key in (rid, f"{rid}_email", f"{rid}_webhook"):
                v = self._option(config, key)
                if v:
                    out[key] = v
        return out

    def _apply_options(self, opts: Dict[str, str]) -> None:
        """Set everything that depends on the settings (the options the
        generated Moonraker config used to hold). Safe to call again: a
        changed settings file replaces the destinations in place."""
        def get(key: str, default: str) -> str:
            return str(opts.get(key, default))

        def num(key: str, default: float, lo: float, hi: float) -> float:
            try:
                return min(hi, max(lo, float(get(key, str(default)))))
            except ValueError:
                return default
        # The destinations first: a bad address leaves everything as it was
        rows: Dict[str, Tuple[str, List[Destination]]] = {}
        customs = [cfgmod.custom_rid(c["name"])
                   for c in (self.settings or {}).get("custom") or []]
        push_base: Dict[str, str] = {}
        for rid in list(ROW_IDS) + customs:
            image = ""
            dests: List[Destination] = []
            for key, email in ((rid, False), (f"{rid}_email", True),
                               (f"{rid}_webhook", False)):
                value = opts.get(key)
                if not value:
                    continue
                kind, _, url = value.partition(",")
                kind, url = kind.strip(), url.strip()
                if kind not in IMAGE_KINDS or not url:
                    raise ValueError(
                        f"{key}: expected '<render|snapshot|spool|none>, "
                        "<url>'")
                ap = apprise.Apprise()
                if not ap.add(url):
                    if getattr(self, "store", None) is None:
                        raise ValueError(f"{key}: invalid notification URL")
                    # (saved before this was checked: only this one isn't
                    # sent, email goes on. A save says what is wrong)
                    if key == "started" or key.startswith("started_"):
                        logging.warning(
                            "[pushraker] the %s isn't a valid address: "
                            "nothing is sent there. Check it on the settings "
                            "page", "email address" if email else
                            "webhook" if key.endswith("_webhook")
                            else "push service's server")
                    continue
                for srv in ap:
                    srv.socket_read_timeout = max(
                        srv.socket_read_timeout, SEND_READ_TIMEOUT)
                    srv.socket_connect_timeout = max(
                        srv.socket_connect_timeout, SEND_CONNECT_TIMEOUT)
                channel = "email" if email else url.split(":", 1)[0]
                channel = {"ntfys": "ntfy", "pntfy": "ntfy",
                           "pover": "pushover",
                           "gotifys": "gotify",
                           "tgram": "telegram", "discordwh": "discord",
                           "discorddm": "discord", "json": "webhook",
                           "jsons": "webhook"}.get(
                    channel, channel)
                image = image or kind
                dests.append(Destination(channel, ap, email))
                if key == rid:
                    push_base[rid] = url
            if dests:
                rows[rid] = (image, dests)
        self.rows = rows
        self.name: str = get("name", "Printer")
        self.snapshot_url: Optional[str] = opts.get("snapshot_url") or None
        # A notification's own camera, where it has one (by template key)
        self.snapshot_urls: Dict[str, str] = {
            k[len("snapshot_url_"):]: v for k, v in opts.items()
            if k.startswith("snapshot_url_") and v}
        # "Layer N complete" is reported when layer N + 1 starts
        self.layers_complete: int = int(num("layers_complete", 2, 1, 3))
        # Print-by-object: "layer N complete" for each object, or once
        self.first_layer_objects: str = get("first_layer_objects", "each")
        # The Klipper console lines about sends: all, failures or none
        self.console_mode: str = get("console", "all")
        # Print-by-object: Print complete for each object, or once
        self.complete_objects: str = get("complete_objects", "each")
        # A row's push address at another priority, for a template that
        # sets its own ({% set priority = "max" %}): "<row>@<priority>"
        self.priority_urls: Dict[str, str] = {
            k: v for k, v in opts.items() if "@" in k and v}
        # ...and each row's own (for a topic a template or the editor sets)
        self.priority_urls.update(push_base)
        # Which of loaded / unloaded the Filament loaded / unloaded row sends
        self.filament_change_events = {
            e.strip() for e in get(
                "filament_change_events", "loaded,unloaded").split(",")}
        self.tz: Optional[datetime.tzinfo] = None
        # A time zone a template set ({% set timezone = ... %}), for the
        # render running in this thread
        self._tz_here = threading.local()
        tz_name = get("timezone", "")
        if tz_name:
            try:
                from zoneinfo import ZoneInfo
                self.tz = ZoneInfo(tz_name)
            except Exception as e:
                logging.warning("[pushraker] time zone %s "
                                "unavailable, ETA shown as time left only: %s",
                                tz_name, e)
        self.min_level: int = int(num("min_level", 1, 1, 9))
        self.settle_time: float = num("settle_time", 3., 0., 3600.)
        self.repeat_interval: float = num("repeat_interval", 60., 0., 1e9)
        self.spoolman_url: str = get("spoolman_url", "").rstrip("/")
        self.filament_low_percent: float = num(
            "filament_low_percent", 10., 0., 100.)
        self.filament_low_grams: float = num("filament_low_grams", 50., 0., 1e9)
        # Warn at print start about a loaded spool Spoolman shows at 0 g
        # ("amount unknown"); off for people who don't track weights
        self.filament_unknown: bool = get(
            "filament_unknown", "true").strip().lower() in ("true", "1", "yes")
        # The option is driver_temp: driver_hot is the row
        self.driver_hot: float = num(
            "driver_temp", DRIVER_HOT_DEFAULT, 40., 150.)
        # Bed cooled: below this after a print ends (the row: bed_cooled)
        self.bed_cool: float = num(
            "bed_cool_temp", BED_COOL_DEFAULT, 20., 100.)
        # Upcoming pause: this many layers before a pause in the file
        self.upcoming_layers: int = int(num("upcoming_pause_layers", 3,
                                            1, 10))
        # Status report: every this many minutes of print time
        self.report_interval: float = num("report_interval", 30., 1., 720.)
        self.web_ui_url: str = get("web_ui_url", "")
        self.camera_url: str = get("camera_url", "")
        if opts.get("error_index_url"):
            self.error_index_url = opts["error_index_url"]
        # Turned on during a print: its file wasn't read when it started
        if self.rows and getattr(self, "_job_active", False) and \
                not self._job_searched:
            self._job_searched = True
            self._spawn(self._search_job_file(self._job_filename))
        # RESPOND PREFIX=notify MSG="title || message || priority"
        self.macro_priority: str = get("macro_priority", "default")
        # External notifications from G-code and macros (RESPOND
        # PREFIX=notify, notify_custom): allowed unless turned off; the
        # incoming webhooks are separate
        self.external_gcode: bool = get(
            "external_gcode", "true").strip().lower() in ("true", "1", "yes")
        # Time-left method: "" means the printer's default
        self.time_left_method: str = get("time_left", "")
        logging.info("[pushraker] enabled: %s", ", ".join(
            f"{rid} ({'+'.join(d.channel for d in dests)})"
            for rid, (_, dests) in self.rows.items()) or "none")

    def _init_state(self) -> None:
        self._driver_hot_sent = False
        # Custom notifications: each condition's last state, when each was
        # last sent (and in which print job), the last error logged
        self._custom_was: Dict[str, bool] = {}
        self._custom_sent: Dict[str, float] = {}
        self._custom_job: Dict[str, Tuple[int, int]] = {}
        # Resumes so far: "once per print job, again after a pause"
        self._resumes = 0
        self._custom_err: Dict[str, str] = {}
        # A When that ran past its time, as it was: skipped until changed
        self._custom_stuck: Dict[str, str] = {}
        # Events custom notifications can be evaluated at: the layer, 1% of
        # progress, toolhead and excluded objects last seen in the job
        self._ev_layer = 0
        self._ev_pct = 0
        self._ev_tool = ""
        self._ev_excluded: Set[str] = set()
        # pushraker's own console lines, and how many events are being
        # evaluated (a flood of console lines isn't rendered one each)
        self._own_lines: Deque[str] = collections.deque(maxlen=50)
        self._ev_busy = 0
        self._ev_dropped = False
        # pushraker.*: what each notification sent since pushraker started
        # (by its row: at, count, job, job_count, failed, failed_count),
        # the last one sent, and when pushraker started
        self._sent: Dict[str, Dict[str, Any]] = {}
        self._sent_last: Optional[str] = None
        self._boot_at = time.time()
        # A custom notification's When as last evaluated
        self._custom_state: Dict[str, bool] = {}
        # job.pause: the pause now (planned in the file or not)
        self._pause_now: Optional[Dict[str, Any]] = None
        # Why the print job paused: what a macro said (notify_pause), an
        # MMU (Happy Hare, AFC), a runout sensor that just ran out, the
        # recent console errors
        self._pause_said: Optional[Tuple[float, str]] = None
        self._console_errors: Deque[Tuple[float, str]] = \
            collections.deque(maxlen=5)
        self._runout_sensors: List[str] = []
        # Each runout sensor's last filament_detected, and when it last went
        # from filament to none (monotonic)
        self._runout_state: Dict[str, Optional[bool]] = {}
        self._runout_at: Dict[str, float] = {}
        self._afc_on = False
        self._hh_on = False         # Happy Hare (its object: mmu)
        self._filament_job = 0      # bumped per job; stops an old watcher
        # Print jobs started: "once per print job" (the time after a print
        # job ends still counts as that job)
        self._job_number = 0
        self._job_map: List[Any] = []       # extruder_map_table at start
        self._job_tools: Set[int] = set()   # slicer filaments the job uses
        self._job_weights: Dict[int, float] = {}  # grams per slicer filament
        self._switched_to: Set[int] = set() # channels refilled from
        self._job_ptc: Dict[str, Any] = {}  # print_task_config at start
        # Filament still needed is measured, not estimated: the slicer's
        # total for each slicer filament minus what Spoolman says its spools
        # used since the print job started (see _need_now)
        self._job_progress0 = 0.            # file progress the watch began at
        self._spool_start: Dict[int, float] = {}   # spool id -> g at start
        self._spool_now: Dict[int, float] = {}     # spool id -> g, latest
        self._tool_spools: Dict[int, Set[int]] = {}  # slicer filament -> spools
        # Email thread of the current print: {"id", "file"}; kept across
        # restarts so a power-loss recovery continues the same thread
        self._thread: Optional[Dict[str, str]] = None
        self._job_ended = -1e9   # monotonic time the last job finished
        self._pack_used: List[Tuple[str, Dict[int, Optional[int]]]] = []
        self._klipper_version: Optional[str] = None
        # Bumped when a job starts or ends: an await that outlives its job
        # (seeding, the filament watch) checks it and gives up
        self._job_gen = 0
        # Klipper keeps print_stats.exception after a fault-pause is
        # resumed; the fault is over, and must not colour a later pause or
        # cancel. A new fault arrives as an exception event and clears this.
        self._stale_fault: Optional[FaultKey] = None
        self._pl_file = ""       # file of the print a power loss stopped
        # Spools already reported as running low (spool id -> time)
        self._low_sent: Optional[Dict[str, float]] = None
        # The boot that had its Printer on notification (its boot ID)
        self._boot_seen = ""
        self._tasks: Set[asyncio.Task] = set()
        # Faults already reported: key -> monotonic time
        self._faults_sent: Dict[FaultKey, float] = {}
        # Send order per channel (see ChannelGate); channels are independent
        self._gates: Dict[str, ChannelGate] = {}
        self._faults_pending: Set[FaultKey] = set()
        self._last_fault_send = 0.
        self._ready_once = False
        self._page: Optional[Tuple[int, str]] = None
        self._hostname = ""          # Klipper's (printer.info)
        # The files' own metadata (pushraker.gmeta), per file version
        self._gmeta_cache: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
        # Camera servers Moonraker doesn't know, found at Klippy ready
        self._found_cams: Dict[str, Dict[str, str]] = {}
        # Moonraker webcams whose snapshot gave no picture at Klippy ready
        self._bad_webcams: Set[str] = set()
        self._bed_watching = False
        # The printer's web pages (pushraker.discover.web_pages), for the
        # page's Printer URL "Fill in"; found at Klippy ready
        self._web_pages: List[Dict[str, Any]] = []
        self._status_seen = True     # logged after each Klippy ready
        # Per-job state
        self._job_active = False
        self._job_done_sent = False
        self._first_layer_sent = False
        self._layer_started_sent = False
        # Pre-print calibrations of this job: their names (for the started
        # notification), the ones still to run, the one running now
        self._pp_names: List[str] = []
        self._pp_pending: set = set()
        self._pp_running: Optional[Tuple[str, Optional[int]]] = None
        self._pp_sent = True
        # The generic pre-print watch (pushraker.preprint), during a job's
        # start routine on printers without detection of their own
        self._ppw: Optional[preprint.PreprintWatch] = None
        self._milestones_sent: Set[int] = set()
        # Print time (which stops while paused) the next status report is
        # due at; None until the job's first status update sets it
        self._report_next: Optional[float] = None
        self._gcode_bytes: Tuple[Any, Any] = (None, None)
        self._job_filename = ""
        # Print-by-object: the object being printed, the layer each began
        # on, and the objects already reported
        self._by_object = False
        # When the print job's file was sliced (its header)
        self._job_sliced: Optional[datetime.datetime] = None
        # Pauses in the print job's file (see _scan_pauses) and the ones
        # already reported, by index
        self._job_pauses: List[Dict[str, Any]] = []
        self._pauses_seen: Set[int] = set()
        self._obj_cur: Optional[str] = None
        self._obj_start: Dict[str, int] = {}
        self._obj_first_sent: Set[str] = set()
        # The printer behind the object list, known at Klipper's ready
        self.printer: printers.Printer = printers.Printer([])
        # The slicer's settings from the job's file (per-filament
        # temperatures, materials, names; templating.slicer_settings)
        self._job_slicer: Dict[str, str] = {}
        # The file's M73 R lines (byte offset -> minutes remaining), for the
        # m73 method; the print time when layer 1 began (first_layer)
        self._job_m73: List[Tuple[int, float]] = []
        self._job_searched = False      # the file was read for the two
        self._layer1_pd: Optional[float] = None
        self._status: Dict[str, Dict[str, Any]] = {
            "print_stats": {}, "virtual_sdcard": {}, "print_task_config": {},
            "exclude_object": {}, "machine_state_manager": {},
            "idle_timeout": {}, "toolhead": {}, ACE_OBJECT: {}}
        self._cal_busy_at = 0.      # when Klipper was last seen busy
        self._idle_was = ""         # idle_timeout.state last seen
        # Filament loaded / unloaded: last reported filament_exist per
        # toolhead (None until seeded at klippy_ready), the filament each
        # toolhead last had (to name what was unloaded), pending changes
        self._exist_seen: Optional[List[bool]] = None
        self._exist_names: Dict[int, str] = {}
        self._exist_gen = 0
        # The Snapmaker U1's feeders (filament_feed left/right): each
        # toolhead's channel_state; loading and unloading from the screen
        # end in load_finish / unload_finish while filament_exist stays
        # true (the filament is still in the inlet)
        self._feeds: List[str] = []
        self._feed_state: Dict[Tuple[str, str], str] = {}
        # Last filament change reported per toolhead: (loaded, when)
        self._fil_said: Dict[int, Tuple[bool, float]] = {}
        # Chamber: the printer's heater_generic objects, whether it has
        # Snapmaker's chamber sensor / purifier / a DragonBreath (found at
        # klippy_ready), and this job's chamber state (see _track_chamber)
        self._ch_heaters: List[str] = []
        self._ch_sensor = False
        self._ch_purifier = False
        self._ch_device = False
        self._ch: Dict[str, Any] = {}
        self._calibrating: Optional[int] = None  # main_state of a running one
        self._refills = 0      # refills from a backup spool seen so far
        # multiACE (see _track_ace): found at klippy_ready; the last
        # head_source seen; heads with a runout being held; slots already
        # reported empty this job
        self._ace_on = False
        self._ace_src: Dict[str, Any] = {}
        self._ace_runouts: Set[int] = set()
        self._slot_empty_sent: Set[Tuple[int, int]] = set()
        # AFC's lane objects, found at klippy_ready (printers/afc.py
        # tracks what changes on them)
        self._afc_lanes: List[str] = []
        self._cal_action: Optional[int] = None   # its last action_code
        self._cal_hold = 0                       # bumps on every action change

    # ---- settings: pushraker.conf, the page's endpoints ---------------------

    def _first_settings(self) -> Dict[str, Any]:
        assert self.store is not None
        if len(self.import_settings) == 2:
            sec = self.import_secrets if len(self.import_secrets) == 2 \
                else ["", ""]
            try:
                s = cfgmod.import_ini(self.import_settings[0],
                                      self.import_settings[1], sec[0], sec[1],
                                      name=self.store.default_name)
                if s["enabled"] or s["server"] or s["secret"]:
                    logging.info("[pushraker] settings moved over "
                                 "from %s [%s]", *self.import_settings)
                    return s
            except Exception as e:
                logging.warning("[pushraker] older settings not "
                                "read: %s", e)
        return self.store.load()

    def _retire(self) -> None:
        for path in self.retire_files:
            if os.path.isfile(path):
                try:
                    os.replace(path, path + ".old")
                    logging.info("[pushraker] %s renamed to %s.old "
                                 "(an older setup's; pushraker replaces it)",
                                 path, path)
                except OSError as e:
                    logging.warning("[pushraker] %s: %s", path, e)

    async def _env(self) -> cfgmod.Env:
        """What the printer offers right now."""
        cams: Dict[str, Dict[str, str]] = {}
        try:
            wc = self.server.lookup_component("webcam", None)
            if wc is not None:
                found = wc.get_webcams()
                if inspect.isawaitable(found):    # sync in Moonraker 0.9+
                    found = await found
                chosen = self._chosen_cameras()
                for name, cam in dict(found).items():
                    if not getattr(cam, "enabled", True):
                        continue
                    # A webcam that can't give a picture (an embedded web
                    # page, or a snapshot address that gave none at Klippy
                    # ready): not offered, unless already chosen (its
                    # notifications then say why there's no picture)
                    if str(name) not in chosen and (
                            str(getattr(cam, "service", "") or "").lower()
                            in NO_PICTURE_SERVICES
                            or str(name) in getattr(self, "_bad_webcams",
                                                    ())):
                        continue
                    snap = str(getattr(cam, "snapshot_url", "") or "")
                    stream = str(getattr(cam, "stream_url", "") or "")
                    if snap:
                        # Moonraker roots a partial URL on its own default
                        # host; a local address becomes 127.0.0.1 here
                        # (Moonraker's convert_local runs `ss`, which some
                        # printers lack: the Creality Hi)
                        try:
                            snap = await cam.get_snapshot_url(
                                convert_local=False)
                        except Exception:
                            if "://" not in snap:
                                snap = "http://127.0.0.1/" + snap.lstrip("/")
                        snap = await self.eventloop.run_in_thread(
                            discover.local_url, snap)
                    if not snap and stream:
                        # No snapshot address: a frame from the stream (an
                        # MJPEG stream; RTSP, HLS and WebRTC say they can't)
                        snap = stream if "://" in stream else \
                            "http://127.0.0.1/" + stream.lstrip("/")
                    cams[str(name)] = {"snapshot": snap, "stream": stream}
        except Exception as e:
            logging.warning("[pushraker] webcams: %s", e)
        # The printer's own, then camera servers Moonraker doesn't know
        # (found at Klippy ready): never one Moonraker already has
        try:
            extra = dict(self.printer.cameras())
        except Exception as e:
            logging.warning("[pushraker] printer cameras: %s", e)
            extra = {}
        extra.update(self._found_cams)
        for name, cam in extra.items():
            if name in cams or any(
                    discover.same_url(cam.get("snapshot", ""),
                                      c.get("snapshot", ""))
                    for c in cams.values()):
                continue
            cams[name] = dict(cam)
        spoolman = ""
        try:
            sm = self.server.lookup_component("spoolman", None)
            url = str(getattr(sm, "spoolman_url", "") or "") if sm else ""
            spoolman = re.sub(r"/api(/v\d+)?/?$", "", url.rstrip("/"))
        except Exception:
            spoolman = ""
        return cfgmod.Env(cameras=cams, spoolman_url=spoolman,
                          error_index_url=self.error_index_url,
                          name=self.store.default_name if self.store
                          else self.name,
                          rows_unavailable=self.printer.rows_unavailable,
                          rows_missing=self.printer.missing_rows(),
                          ntfy_token=ntfy is None or ntfy.apprise_has_token(),
                          # The profile's own (the U1) or stock Klipper's
                          # (printers.Printer.generic_preprint: the Hi)
                          preprint=bool(self.printer.preprint_calibrations
                                        or getattr(self.printer,
                                                   "generic_preprint",
                                                   False)),
                          time_methods=[
                              {"id": m, "label": l, "help": h}
                              for m, (l, h) in self._time_methods().items()],
                          time_default=self.printer.time_default)

    async def _reload(self, why: str) -> None:
        """Read pushraker.conf and apply it. Settings that don't pass
        validation keep the last applied ones (the page shows why)."""
        if self.store is None:
            return
        self.env = await self._env()
        self.settings = self._own_camera(self.store.load())
        await self._mainsail_link()
        try:
            err = cfgmod.stored_error(self.settings, self.env)
        except Exception as e:
            err = f"unreadable ({e})"
        if err:
            logging.warning("[pushraker] settings need attention "
                            "(%s); keeping the last applied ones", err)
            return
        try:
            opts = cfgmod.render_options(self.settings, self.env)
            self._apply_options(opts)
        except Exception as e:
            logging.error("[pushraker] settings not applied: %s", e)
            return
        logging.info("[pushraker] settings applied (%s)", why)
        await self._push_hooks()

    async def _mainsail_link(self) -> None:
        """Mainsail's "Push notifications" sidebar link (sidebar.py): added
        when the settings say shown (off by default), and taken out again
        when they don't.
        Written only when that changes, in Moonraker's "config" root (where
        Mainsail reads .theme from)."""
        if self.store is None:
            return
        want = (self.settings or {}).get("mainsail_link") == sidebar.SHOWN
        if want == self._sidebar_want:
            return
        root = ""
        try:
            root = self.server.lookup_component("file_manager") \
                .get_directory("config")
        except Exception:
            pass
        root = root or os.path.dirname(self.store.settings_path)
        try:
            msg = await self.eventloop.run_in_thread(sidebar.apply, root,
                                                     want)
        except Exception as e:
            msg = f"Mainsail sidebar link not changed: {e}"
        self._sidebar_want = want
        if msg:
            logging.info("[pushraker] %s", msg)

    async def _watch_settings(self) -> None:
        """Re-read the settings file when it is edited by hand."""
        while True:
            try:
                await asyncio.sleep(SETTINGS_POLL)
                if self.store is not None and self.store.changed() \
                        and self._ready_once:
                    await self._reload("file changed")
            except asyncio.CancelledError:
                return
            except Exception as e:
                logging.error("[pushraker] settings watch: %s", e)

    async def _push_hooks(self) -> None:
        """Tell the Klipper print hooks what to do (SET_GCODE_VARIABLE on
        _NTFY_HOOKS, see klipper/pushraker.cfg): 0 nothing, 1 report, 2
        lift for the snapshot and report. Nothing to do when the macro
        file isn't included."""
        if self.store is None or not self._ready_once:
            return
        values = cfgmod.hook_values(self.settings, self.env)
        values["lift_ceiling"] = self.printer.lift_ceiling
        # pushraker on another computer watching this printer too: what
        # the hooks do is never lowered here, only raised (it may want a
        # report or a lift this one doesn't)
        others = self._other_pushrakers()
        if not others and values == self.hook_values:
            return
        kapis: APIComp = self.server.lookup_component("klippy_apis")
        try:
            objs = await kapis.get_object_list(default=[])
            if f"gcode_macro {HOOKS_MACRO}" not in objs:
                if not self._hooks_warned:
                    self._hooks_warned = True
                    logging.warning(
                        "[pushraker] Klipper has no %s macro: "
                        "include pushraker.cfg in printer.cfg for the "
                        "print-end and cancel snapshots", HOOKS_MACRO)
                return
            # Only what Klipper doesn't have already, in one line when the
            # macro file has _NTFY_HOOKS_SET (each command shows in the
            # console, after every Klipper restart)
            res = await kapis.query_objects(
                {f"gcode_macro {HOOKS_MACRO}": None}, default={})
            have = res.get(f"gcode_macro {HOOKS_MACRO}") or {}

            def same(a: Any, b: Any) -> bool:
                try:
                    return float(a) == float(b)
                except (TypeError, ValueError):
                    return False
            if others:
                for k in ("complete", "cancelled", "fault", "lift_mm"):
                    try:
                        values[k] = max(int(values.get(k) or 0),
                                        int(float(have.get(k) or 0)))
                    except (TypeError, ValueError):
                        pass
            todo = {k: v for k, v in values.items()
                    if not same(have.get(k), v)}
            if todo and f"gcode_macro {HOOKS_MACRO}_SET" in objs:
                args = " ".join(f"{k.upper()}={v}" for k, v in todo.items())
                await kapis.run_gcode(f"{HOOKS_MACRO}_SET {args}")
            else:
                for key, value in todo.items():
                    await kapis.run_gcode(
                        f"SET_GCODE_VARIABLE MACRO={HOOKS_MACRO} "
                        f"VARIABLE={key} VALUE={value}")
            self.hook_values = values
        except Exception as e:
            logging.warning("[pushraker] print hooks not set: %s", e)

    def _other_pushrakers(self) -> List[str]:
        """pushraker on other computers connected to this Moonraker (as
        agents named pushraker-...): their names."""
        ext = self.server.lookup_component("extensions", None)
        agents = getattr(ext, "agents", None) or {}
        return [str(n) for n in agents if str(n).startswith("pushraker")]

    def _busy(self) -> bool:
        return self._status["print_stats"].get("state") in (
            "printing", "paused")

    async def _view(self) -> Dict[str, Any]:
        assert self.store is not None
        out = cfgmod.public_view(self.settings, self.env, self._busy(),
                                 __version__)
        # What is being sent right now: the file's settings, the ones from
        # before a change that can't be applied, or nothing (it couldn't
        # be applied since the start)
        self._page_meta(out)
        out["meta"]["sending"] = "nothing" if not self.rows else \
            "previous" if out["meta"].get("stored_error") else "current"
        return out

    def _page_meta(self, out: Dict[str, Any]) -> None:
        """For the page's Printer URL: the printer profile's web page
        (Printer.web_page) and the web pages found on the machine."""
        tpl = str(getattr(self.printer, "web_page", "") or "")
        out["meta"]["web_page"] = {
            "url": tpl, "name": str(getattr(self.printer, "web_page_name",
                                            "") or "Web UI")} \
            if "{host}" in tpl else None
        out["meta"]["web_pages"] = list(self._web_pages)

    async def _refresh(self) -> None:
        """Before answering the page: pick up a hand edit (and apply it,
        like the watcher would) and the printer's current webcams."""
        assert self.store is not None
        if self.store.changed() or not self.settings:
            if self._ready_once:
                await self._reload("file changed")
            else:
                self.env = await self._env()
                self.settings = self._own_camera(self.store.load())
        else:
            self.env = await self._env()

    def _own_camera(self, s: Dict[str, Any]) -> Dict[str, Any]:
        """No camera ever set: the printer's own (its profile's cameras(),
        e.g. the Creality Hi's "Printer camera"). "None" chosen on the page
        stays none. A camera found on a port is never chosen for the
        user."""
        if s and not s.get("camera") and not s.get("camera_none"):
            try:
                own = list(self.printer.cameras())
            except Exception:
                own = []
            if own:
                s["camera"] = own[0]
        return s

    async def _ep_config(self, web_request: Any) -> Dict[str, Any]:
        assert self.store is not None
        await self._refresh()
        if web_request.get_action() == "GET":
            return await self._view()
        data = web_request.get_args()
        try:
            notes = await self._save(dict(data))
        except cfgmod.ConfigError as e:
            raise self.server.error(str(e), 400)
        view = await self._view()
        view["notes"] = notes
        return view

    async def _save(self, data: Dict[str, Any]) -> List[str]:
        """Validate, look up what the page can't (Telegram chat, Discord
        owner), check the addresses with Apprise, store, apply live."""
        assert self.store is not None
        s = cfgmod.validate(data, self.settings, self.env)
        notes: List[str] = []
        if s["enabled"]:
            for lookup in (cfgmod.telegram_find_chat,
                           cfgmod.discord_find_user):
                line = await self.eventloop.run_in_thread(lookup, s)
                if line:
                    notes.append(line)
        try:
            opts = cfgmod.render_options(s, self.env)
        except ValueError as e:
            raise cfgmod.ConfigError(f"Invalid settings: {e}")
        for key, value in opts.items():
            if "," not in value or not value.split(",", 1)[1].strip():
                continue
            if key in ROW_IDS or key.endswith(("_email", "_webhook")) \
                    or key.startswith(("macro_", "custom_")):
                url = value.split(",", 1)[1].strip()
                if not apprise.Apprise().add(url):
                    what = ("email" if key.endswith("_email") else
                            "webhook" if key.endswith("_webhook") else
                            "push service")
                    raise cfgmod.ConfigError(
                        f"The {what} settings don't make a valid address; "
                        "check them (server, user name, addresses)")
        try:
            self.store.save(s)
        except cfgmod.SecretsNotRestored as e:
            raise cfgmod.ConfigError(f"Could not write the settings: {e}.")
        except OSError as e:
            # Either file failing leaves both as they were
            raise cfgmod.ConfigError(f"Could not write the settings: {e}. "
                                     "Nothing was saved.")
        self.settings = self._own_camera(s)
        self._apply_options(opts)
        await self._push_hooks()
        await self._mainsail_link()
        if cfgmod.push_configured(s) and s["provider"] == "gotify":
            notes.append("Text only: picture attachments not supported by "
                         "Gotify.")
        if cfgmod.configured(s) and s["camera"] and \
                not cfgmod.camera(s, self.env):
            notes.append(f'No webcam named "{s["camera"]}" in Moonraker; '
                         "notifications are sent without camera images.")
        return notes

    async def _ep_status(self, web_request: Any) -> Dict[str, Any]:
        assert self.store is not None
        await self._refresh()
        return {"version": __version__,
                "enabled": bool(self.settings.get("enabled")),
                "summary": cfgmod.summary(self.settings, self.env),
                "busy": self._busy(),
                "rows": sorted(self.rows),
                "cameras": sorted(self.env.cameras),
                "spoolman": bool(self.env.spoolman_url),
                # What the page sends with each request that changes
                # something (door.py); new at each start
                "page_key": door.KEY}

    async def _ep_backup(self, web_request: Any) -> Dict[str, Any]:
        """The saved settings as a backup file (no tokens, passwords or
        webhook URL, unless a download asks for them): for the page to
        download, or sent as a file by the push service or by email (to
        the address the page gives), even with notifications off."""
        assert self.store is not None
        await self._refresh()
        args = web_request.get_args()
        how = str(args.get("how") or "download")
        s = self.settings
        now = datetime.datetime.now(self.tz)
        # Never tokens or passwords: no endpoint hands them out
        data = cfgmod.backup(s, __version__,
                             now.isoformat(timespec="seconds"),
                             model=self.printer.model(self._hostname))
        name = cfgmod.backup_name(s, now.strftime("%Y-%m-%d"))
        if how == "download":
            return {"name": name, "backup": data}
        if how == "restore":
            return await self._restore_view(args.get("backup"))
        if how == "inspect":
            # The Restore dialog, before Restore: what doesn't fit here
            return {"notes": cfgmod.restore_notes(
                args.get("backup"), __version__,
                self.printer.model(self._hostname),
                sorted(self.printer.missing_rows()))}
        if how == "reset":
            # Reset…: the chosen sections as a new install has them, for
            # the page to load; Save & Apply saves it and drops the secrets
            try:
                fresh = cfgmod.defaults(self.store.default_name,
                                        self.store.unavailable)
                out, forget, keys = cfgmod.reset(s, fresh,
                                                 args.get("sections"))
            except cfgmod.ConfigError as e:
                raise self.server.error(str(e), 400)
            view = cfgmod.public_view(self._own_camera(out), self.env,
                                      self._busy(), __version__)
            view["meta"]["sending"] = (await self._view())["meta"]["sending"]
            # keys: the page keeps what else was changed on it and unsaved
            return {"view": view, "forget": forget, "keys": keys}
        if how in ("notification", "notification_inspect",
                   "notification_import"):
            return await self._ep_notification(how, args)
        if how not in ("push", "email"):
            raise self.server.error("Invalid request", 400)
        return await self._send_file(
            how, name, data, f"💾 {s['name']} settings backup",
            "pushraker settings backup. Not included: tokens, passwords, "
            "webhook URLs.", str(args.get("to") or "").strip(), "backup")

    async def _ep_notification(self, how: str, args: Dict[str, Any]
                               ) -> Dict[str, Any]:
        """One notification in a file. notification: the editor's
        notification as a file ({kind, id or name, notification}), checked
        like a save and turned into the file, downloaded or sent (via:
        download, push, email). notification_inspect: what the Import
        dialog says about a file. notification_import: a file's
        notification, checked, for the page to put in place (Save & Apply
        saves it)."""
        s = self.settings
        model = self.printer.model(self._hostname)
        file = args.get("file") if how != "notification" else \
            args.get("notification")
        try:
            kind, ident, n, unused = cfgmod.notification_read(file)
            values = cfgmod.notification_values(
                s, kind, ident, n, self.env, set(self.env.cameras))
            if how != "notification":
                cfgmod.no_topic_in_text(values)
        except cfgmod.ConfigError as e:
            raise self.server.error(str(e), 400)
        if how == "notification_import":
            return dict(values, kind=kind, id=ident)
        label = cfgmod.TEMPLATE[ident][2] if kind == "stock" else ident
        if how == "notification_inspect":
            notes = cfgmod.import_notes(file, __version__, model)
            if kind == "stock" and ident in (
                    set(self.printer.rows_unavailable)
                    | self.printer.missing_rows()):
                notes.append(cfgmod.IMPORT_NOTES["hidden"].format(
                    name=label))
            texts = [n.get("title", ""), n.get("contents", "")]
            if kind == "custom" and n.get("when"):
                texts.append("{{ " + str(n["when"]) + " }}")
            missing, unknown = pvalues.check(
                pvalues.referenced(str(t) for t in texts),
                PROFILE_KEYS.get(self.printer.name, "generic"),
                self.printer.objects)
            if missing:
                notes.append(cfgmod.IMPORT_NOTES["missing"].format(
                    values=", ".join(missing)))
            if unknown:
                notes.append(cfgmod.IMPORT_NOTES["unknown"].format(
                    values=", ".join(unknown)))
            if unused:
                notes.append(cfgmod.IMPORT_NOTES["unused"].format(
                    keys=", ".join(unused)))
            return {"kind": kind, "id": ident, "label": label,
                    "notes": notes}
        data = cfgmod.notification_export(values, kind, ident, __version__,
                                          model)
        name = cfgmod.notification_file_name(kind, ident)
        via = str(args.get("via") or "download")
        if via == "download":
            return {"name": name, "file": data}
        if via not in ("push", "email"):
            raise self.server.error("Invalid request", 400)
        return await self._send_file(
            via, name, data, f"🔔 {s['name']} notification: {label}",
            f"pushraker notification \"{label}\". Import it on the "
            "settings page (Backup: Restore / Import…).",
            str(args.get("to") or "").strip(), "notification")

    async def _send_file(self, how: str, name: str, data: Any, title: str,
                         body: str, to: str, what_kind: str
                         ) -> Dict[str, Any]:
        """A JSON file sent by the push service or by email (to `to`), with
        the saved settings, even with notifications off."""
        s = self.settings
        now = datetime.datetime.now(self.tz)
        targets = cfgmod.backup_targets(s)
        on = dict(s, enabled=True, push_enabled=True, email_enabled=True)
        if how == "push":
            if targets["push"]:
                raise self.server.error(targets["push"], 400)
            url = cfgmod.row_url(on, "test", "default", self.env)
            what = targets["push_label"]
        else:
            if targets["email"]:
                raise self.server.error(targets["email"], 400)
            if not cfgmod.RX_EMAIL.fullmatch(to):
                raise self.server.error("Enter an email address to send "
                                        f"the {what_kind} to", 400)
            url = cfgmod.email_url(dict(on, email_to=to), inline=False)
            what = to
            if email_html is not None:
                body = email_html.render(title, body, [], "info", None,
                                         now, s["name"])
        ap = apprise.Apprise()
        if not ap.add(url):
            raise self.server.error("Could not build an address from the "
                                    "saved settings", 400)
        for srv in ap:
            srv.socket_connect_timeout = max(
                srv.socket_connect_timeout, SEND_CONNECT_TIMEOUT)
            srv.socket_read_timeout = max(
                srv.socket_read_timeout, SEND_READ_TIMEOUT)
        channel = "email" if how == "email" else url.split(":", 1)[0]
        tmp = tempfile.mkdtemp(prefix=f"pushraker-{what_kind}-")
        try:
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self.apprise_log.take(channel)
            ok = await ap.async_notify(title=title, body=body, attach=path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not ok:
            why = short_cause(self.apprise_log.take(channel))
            raise self.server.error(f"Not sent to {what}"
                                    + (f" ({why})" if why else ""), 502)
        return {"name": name, "sent": what}

    async def _restore_view(self, backup: Any) -> Dict[str, Any]:
        """A backup file's settings for the page to load (and save with
        Save & Apply): validated like a save, so nothing in a file gets
        onto the page unchecked; the tokens and passwords stay the ones
        stored here (a "secrets" block in a file from an earlier build is
        ignored). A backup that needs a token this printer doesn't
        have (none, or one for another service) loads all the same,
        switched off for the check: saving asks for the token."""
        try:
            settings = cfgmod.backup_settings(backup)
            data = {k: v for k, v in settings.items()
                    if k not in cfgmod.SECRET_FIELDS
                    + ("secret_for", "email_password_for", "meta")
                    and not k.startswith("has_")}
            # Cameras this printer doesn't have (the backup is from another
            # one): the camera chosen here stays, default and per row
            cams = set(self.env.cameras)
            try:
                own = bool(self.printer.cameras())
            except Exception:
                own = False
            if (data.get("camera") and data["camera"] not in cams) or (
                    own and not data.get("camera")
                    and not data.get("camera_none")):
                # (Empty and not chosen as none: nothing to restore)
                data["camera"] = self.settings.get("camera", "")
                data["camera_none"] = bool(self.settings.get("camera_none"))
            here_tpl = self.settings.get("templates") or {}
            for key, tpl in (data.get("templates") or {}).items():
                if isinstance(tpl, dict) and tpl.get("camera") \
                        and tpl["camera"] not in cams:
                    mine = here_tpl.get(key) if isinstance(
                        here_tpl.get(key), dict) else {}
                    tpl["camera"] = mine.get("camera", "")
            # Another printer model's backup: its Printer URL is that
            # printer's address; the one here stays (same model: restored)
            other = cfgmod.other_model(backup,
                                       self.printer.model(self._hostname))
            if other:
                data["printer_url"] = self.settings.get("printer_url", "")
            off = dict(data, enabled=False)
            bare = dict(self.settings, secret_for="", email_password_for="",
                        **{k: "" for k in cfgmod.SECRET_FIELDS})
            s = None
            # Last: its push service without a token here (none, or the
            # one here is for another host): the page asks for it on saving
            for d, cur in ((data, self.settings), (off, self.settings),
                           (off, bare),
                           (dict(off, push_enabled=False), bare)):
                try:
                    s = cfgmod.validate(d, cur, self.env)
                    break
                except cfgmod.ConfigError:
                    if d.get("push_enabled", True) is False and cur is bare:
                        raise
            assert s is not None
            s["enabled"] = bool(data.get("enabled", s["enabled"]))
            s["push_enabled"] = bool(data.get("push_enabled",
                                              s["push_enabled"]))
        except cfgmod.ConfigError as e:
            raise self.server.error(f"Can't restore this backup: {e}", 400)
        out = cfgmod.public_view(s, self.env, self._busy(), __version__)
        out["meta"]["sending"] = (await self._view())["meta"]["sending"]
        self._page_meta(out)
        # Another model's backup and no Printer URL here: the page fills in
        # this printer's own web page (Printer.web_page)
        out["meta"]["other_model"] = bool(other)
        return {"view": out}

    async def _ep_test(self, web_request: Any) -> Dict[str, Any]:
        """Send a test notification with the settings the page holds (not
        necessarily saved) to every destination they set up."""
        assert self.store is not None
        data = dict(web_request.get_args())
        data["enabled"] = True
        await self._refresh()
        try:
            s = cfgmod.validate(data, self.settings, self.env)
            for lookup in (cfgmod.telegram_find_chat,
                           cfgmod.discord_find_user):
                await self.eventloop.run_in_thread(lookup, s)
            return await self._run_test(s)
        except cfgmod.ConfigError as e:
            raise self.server.error(str(e), 400)

    async def _run_test(self, s: Dict[str, Any]) -> Dict[str, Any]:
        env = self.env
        lines: List[str] = []
        title = f"🔔 {s['name']} test"
        body = "Test notification from pushraker."
        dests: List[Tuple[str, str, Optional[str]]] = []
        btns = cfgmod.links(s, "test", env)
        if cfgmod.push_configured(s):
            target = {"ntfy": f"{s['server']}/{s['topic']}",
                      "gotify": s["gotify_server"],
                      "pushover": "Pushover",
                      "telegram": f"Telegram chat {s['telegram_chat']}",
                      "discord": "the Discord channel",
                      "discord_dm": f"Discord user {s['discord_user']}"}[
                          s["provider"]]
            text = body
            if s["provider"] == "telegram":
                text = body + "\n \n" + " · ".join(
                    f'<a href="{html.escape(u)}">{html.escape(t)}</a>'
                    for t, u in btns)
            elif s["provider"] in ("discord", "discord_dm") and discord:
                text = body + "\n\n" + " · ".join(
                    discord.link(t, u) for t, u in btns)
            elif s["provider"] == "gotify":
                text = body + "\n\n" + " · ".join(
                    f"[{t}]({u})" for t, u in btns)
            # Max priority: the test must come through however the phone's
            # notification settings treat lower priorities
            dests.append((target, cfgmod.row_url(s, "test", "max", env),
                          text.strip()))
        if cfgmod.email_configured(s):
            dests.append((f"email ({s['email_to']}) via {s['email_host']}",
                          cfgmod.email_url(s), None))
        if cfgmod.webhook_configured(s):
            dests.append(("the webhook", cfgmod.webhook_url(s, "test", env),
                          body))
        if not dests:
            raise cfgmod.ConfigError(
                "Set up a push service, email or a webhook first")
        if cfgmod.push_configured(s) and s["provider"] == "gotify":
            lines.append("Text only: picture attachments not supported by "
                         "Gotify.")
        cam = cfgmod.camera(s, env)
        path = None
        problem: Optional[str] = None     # the camera's line (error, age)
        if cam and cam.get("snapshot"):
            path = await self.eventloop.run_in_thread(
                self._fetch_snapshot_sync, True, cam["snapshot"])
            if getattr(path, "why", ""):
                lines.append(CAMERA_ERROR.format(why=path.why))
                body = with_camera_error(body, path)
                problem = path
                path = path or None
            else:
                lines.append("Attaching a camera snapshot" if path else
                             "Camera snapshot unavailable; sending "
                             "without an image")
                if getattr(path, "note", ""):
                    # An old picture: how old, in the text and the console
                    lines.append(path.note)
                    body = with_camera_error(body, path)
                    problem = path
        elif s["camera"]:
            lines.append(f'No webcam named "{s["camera"]}" in Moonraker; '
                         "sending without an image")
        failed = 0
        t0 = time.monotonic()
        try:
            for target, url, text in dests:
                if text is not None:
                    # Push and webhook texts were made before the camera:
                    # its line goes at their end too (email is made below,
                    # from `body`, which has it)
                    text = with_camera_error(text, problem)
                if text is None and email_html is not None:
                    text = email_html.render(
                        title, body, btns, "info",
                        os.path.basename(path) if path else None,
                        datetime.datetime.now(self.tz), s["name"])
                ap = apprise.Apprise()
                if not ap.add(url):
                    lines.append(f"!! Could not build a notification "
                                 f"address for {target}")
                    failed += 1
                    continue
                for srv in ap:
                    srv.socket_connect_timeout = max(
                        srv.socket_connect_timeout, SEND_CONNECT_TIMEOUT)
                    srv.socket_read_timeout = max(
                        srv.socket_read_timeout, SEND_READ_TIMEOUT)
                channel = "email" if url.startswith("mailto") else (
                    "webhook" if url.startswith("json") else
                    {"pntfy": "ntfy", "ntfys": "ntfy"}.get(
                        url.split(":", 1)[0], url.split(":", 1)[0]))
                self.apprise_log.take(channel)
                lines.append(f"Sending to {target}...")
                ok = await ap.async_notify(
                    title=title, body=text or body,
                    attach=None if url.startswith("gotify") else path)
                if not ok and path:
                    lines.append("Sending failed; retrying without the image")
                    retry = (email_html.without_image(text)
                             if text and text.startswith("<!doctype html>")
                             and email_html else
                             (text or body) + "\n(image could not be attached)")
                    ok = await ap.async_notify(title=title, body=retry)
                if ok:
                    lines.append(f"Sent to {target} "
                                 f"({time.monotonic() - t0:.0f} s).")
                else:
                    failed += 1
                    why = short_cause(self.apprise_log.take(channel))
                    lines.append(f"!! Not delivered to {target}"
                                 + (f" ({why})" if why else "") + ".")
                    if url.startswith("mailto"):
                        lines.extend(self._email_hint(why))
        finally:
            if path:
                shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        if failed:
            lines.append(f"!! {failed} of {len(dests)} test notifications "
                         "were not delivered.")
        else:
            lines.append("Test notification sent.")
        return {"ok": failed == 0, "lines": lines}


    # ---- notification data (templating.py) ----------------------------------

    @staticmethod
    def _ext_index(obj: str) -> Optional[int]:
        """extruder -> 0, extruder3 -> 3; None for anything else."""
        m = RX_EXTRUDER.fullmatch(obj)
        return int(m.group(1) or 0) if m else None

    @staticmethod
    def _ext_name(ch: int) -> tp.ToolName:
        return tp.ToolName("extruder" if ch == 0 else f"extruder{ch}",
                           ch + 1)

    # ---- templates (Jinja) ----------------------------------------------

    async def _template_context(
            self, texts: Sequence[str], sample: bool = False,
            event: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """What a template reads: printer.* (one Moonraker query for the
        Klipper objects the templates name), job, extruders, event and
        machine. pushraker's values are looked up when read."""
        tokens: List[tp.Token] = []
        need: Dict[str, Any] = {}
        all_exts = False
        current: Optional[str] = None
        for text in texts:
            for obj, fields in jj.printer_needs(text).items():
                if obj == "*":
                    continue        # printer itself: what was asked for
                if fields is None or need.get(obj, []) is None:
                    need[obj] = None
                else:
                    cur = need.setdefault(obj, [])
                    cur.extend(f for f in fields if f not in cur)
            for root, path in jj.chains(text):
                if root == "job" and path:
                    tokens.append(tp.Token("", tp.JOB, list(path), ""))
                elif root == "extruders":
                    path = list(path)
                    # extruders.current: the toolhead in use, as itself
                    if path and path[0] == "current":
                        if current is None:
                            current = await self._current_extruder()
                        path[0] = current
                    if not path:
                        all_exts = True
                    elif RX_EXTRUDER.fullmatch(path[0]):
                        if len(path) > 1:
                            tokens.append(tp.Token("", path[0], path[1:], ""))
                            # Klipper's own fields of it (temperature…)
                            if path[1] not in EXTRUDER_ADDED:
                                cur = need.setdefault(path[0], [])
                                if cur is not None and path[1] not in cur:
                                    cur.append(path[1])
                        else:
                            need[path[0]] = None
                            tokens.append(tp.Token("", path[0],
                                                   ["filament", "name"], ""))
                    else:
                        tokens.append(tp.Token("", tp.EXTRUDERS, path, ""))
        exts = list(self.printer.extruders)
        for t in tokens:
            f = EXTRUDERS_KLIPPER.get(t.path[0]) \
                if t.obj == tp.EXTRUDERS else None
            for ext in exts if f else ():
                cur = need.setdefault(ext, [])
                if cur is not None and f not in cur:
                    cur.append(f)
        if all_exts:
            for ext in exts:
                need[ext] = None
            tokens += [tp.Token("", ext, ["filament", "name"], "")
                       for ext in exts]
        state: Dict[str, Any] = {}
        if need:
            try:
                state = await asyncio.wait_for(self._query(need),
                                               DATA_QUERY_TIMEOUT)
            except Exception as e:
                logging.warning("[pushraker] template query: %s", e)
        resolve = await self._resolver(tokens, state, sample)
        # event.time: when the notification was set off (_send marks it)
        ev = dict(event or {})
        at = ev.pop("_at", None) or time.time()
        ev = jj.prune(ev)
        ev["time"] = self._time_view(at)
        return {"printer": state,
                "job": self._job_view(resolve, sample),
                "extruders": self._extruders_view(resolve, state, sample,
                                                  current),
                "event": ev,
                "machine": self._machine(),
                "pushraker": self._pushraker_view()}

    # event.time: when the notification was set off, in its time zone;
    # {{ event.time }} is the clock time, its parts are fields
    TIME_FIELDS = ("hour", "minute", "date", "day", "month", "month_name",
                   "year", "weekday", "weekday_number", "timezone",
                   "timestamp")

    def _time_values(self, when: Optional[float] = None) -> Dict[str, Any]:
        tz = self._zone()
        when = time.time() if when is None else when
        at = datetime.datetime.fromtimestamp(when, tz) if tz else \
            datetime.datetime.fromtimestamp(when)
        return {"clock": tp.Clock(at, 0), "hour": at.hour,
                "minute": at.minute, "date": at.strftime("%Y-%m-%d"),
                "day": at.day, "month": at.month,
                "month_name": at.strftime("%B"), "year": at.year,
                "weekday": at.strftime("%A"),
                "weekday_number": at.isoweekday(),
                "timezone": str(tz) if tz else None,
                "timestamp": int(when)}

    def _time_view(self, when: float, name: str = "event.time") -> jj.View:
        """event.time (or another time) at `when`, read when the template
        reads it, so {% set timezone %} applies."""
        def look(path: List[str]) -> Any:
            if path == ["time"]:
                return self._time_values(when)["clock"]
            if len(path) == 2 and path[1] in self.TIME_FIELDS:
                return self._time_values(when)[path[1]]
            return None
        return jj.View(look, lambda p: p == ["time"], lambda p: None,
                       ["time"], name)

    def _job_view(self, resolve: Any, sample: bool) -> jj.View:
        def look(path: List[str]) -> Any:
            if not path:
                return None
            # job.state: Klipper's (printing, paused, complete...); job.pause:
            # the pause now, planned in the file or not
            if path == ["state"]:
                return "printing" if sample else \
                    self._ps_state() or None
            if path[0] == "pause" and len(path) == 2:
                p = SAMPLE_PAUSE if sample else self._pause_now
                return (p or {}).get(path[1])
            return resolve(tp.Token("", tp.JOB, self._job_path(path), ""))

        def branch(path: List[str]) -> bool:
            key = ".".join(path)
            return any(r.fullmatch(key) for r in JOB_BRANCHES)

        base = None

        def items(path: List[str]) -> Optional[list]:
            nonlocal base
            if path not in (["filaments"], ["queue"], ["extruders"],
                            ["pauses"]):
                return None
            if base is None:
                base = self._job_base(sample)
            if path == ["filaments"]:
                return [dict(f) for f in base.get("filaments") or []
                        if f.get("used", True)]
            if path == ["queue"]:
                return list((base.get("queue") or {}).get("items") or [])
            if path == ["pauses"]:
                return list((base.get("pauses") or {}).get("items") or [])
            return list(base.get("extruders") or [])
        return self._live_view(look, branch, items, "job")

    @staticmethod
    def _job_path(path: List[str]) -> List[str]:
        """Template names to the resolver's: job.queue.job2 -> queue.2."""
        if len(path) > 1 and path[0] == "queue":
            m = re.fullmatch(r"job(\d+)", path[1])
            if m:
                return ["queue", m.group(1)] + path[2:]
        return list(path)

    async def _current_extruder(self) -> str:
        """The toolhead in use (Klipper's toolhead.extruder)."""
        try:
            got = await asyncio.wait_for(
                self._query({"toolhead": ["extruder"]}), DATA_QUERY_TIMEOUT)
            name = (got.get("toolhead") or {}).get("extruder")
        except Exception:
            name = None
        return name if name and RX_EXTRUDER.fullmatch(str(name)) \
            else "extruder"

    def _extruders_view(self, resolve: Any, state: Dict[str, Any],
                        sample: bool, current: Optional[str] = None
                        ) -> jj.View:
        exts = list(self.printer.extruders)

        def here(path: List[str]) -> List[str]:
            """extruders.current.* as the toolhead it is."""
            if path and path[0] == "current":
                return [current or "extruder"] + list(path[1:])
            return path

        def look(path: List[str]) -> Any:
            path = here(path)
            if not path:
                return None
            if len(path) > 1 and RX_EXTRUDER.fullmatch(path[0]) and \
                    path[1] not in EXTRUDER_ADDED:
                return (state.get(path[0]) or {}).get(path[1]) \
                    if len(path) == 2 else None
            if RX_EXTRUDER.fullmatch(path[0]):
                return resolve(tp.Token("", path[0], path[1:], "")) \
                    if len(path) > 1 else self._ext_name(
                        self._ext_index(path[0]) or 0)
            return resolve(tp.Token("", tp.EXTRUDERS, path, ""))

        def branch(path: List[str]) -> bool:
            path = here(path)
            return bool(path) and RX_EXTRUDER.fullmatch(path[0]) is not None \
                and (len(path) == 1 or path[1:] == ["filament"])

        def items(path: List[str]) -> Optional[list]:
            if path:
                return None
            out = []
            for e in exts:
                ch = self._ext_index(e) or 0
                d = dict(state.get(e) or {})
                d.update(resolve(tp.Token("", e, ["filament"], "")) and
                         {"filament": resolve(tp.Token("", e, ["filament"], ""))}
                         or {})
                d["slot"] = resolve(tp.Token("", e, ["slot"], ""))
                d["name"] = self._ext_name(ch)
                out.append(d)
            return out
        return self._live_view(look, branch, items, "extruders")

    def _machine(self) -> Dict[str, Any]:
        import socket
        from urllib.parse import urlparse
        host = ""
        try:
            host = urlparse(self.web_ui_url).hostname or ""
        except Exception:
            pass
        try:
            hostname = socket.gethostname()
        except Exception:
            hostname = ""
        try:
            moonraker = self.server.get_app_args().get("software_version")
        except Exception:
            moonraker = None
        out = {"name": self.name,
               # The printer's model as backups record it ("Creality Hi")
               "model": self.printer.model(self._hostname),
               "hostname": hostname or None, "ip": host or None,
               "pushraker_version": __version__,
               "moonraker_version": moonraker,
               "klipper_version": self._klipper_version,
               "links": {"web_ui": self.web_ui_url or None,
                         "camera": self.camera_url or None,
                         "errors": self.error_index_url or None}}
        return out

    async def _render_template(self, text: str, sample: bool = False,
                               event: Optional[Dict[str, Any]] = None
                               ) -> str:
        """A template's text. Raises jj.TemplateError on a mistake."""
        ctx = await self._template_context([text], sample, event)
        return await self._render(text, ctx)

    async def _render(self, text: str, ctx: Dict[str, Any]) -> str:
        return (await self._render_vars(text, ctx))[0]

    def _zone(self) -> Optional[datetime.tzinfo]:
        """The time zone for ETAs: a template's own, or the setting."""
        return getattr(self._tz_here, "tz", None) or self.tz

    def _render_in_zone(self, text: str, ctx: Dict[str, Any],
                        tz: Optional[datetime.tzinfo],
                        loop: Optional[asyncio.AbstractEventLoop] = None,
                        loop_thread: Optional[int] = None
                        ) -> Tuple[str, Dict[str, Any]]:
        self._tz_here.tz = tz
        # Off the loop: live values are read on it (_live)
        self._tz_here.loop = loop if loop_thread is not None and \
            threading.get_ident() != loop_thread else None
        try:
            return jj.render_vars(text, ctx)
        finally:
            self._tz_here.tz = None
            self._tz_here.loop = None

    def _live(self, fn: Callable[..., Any], *args: Any) -> Any:
        """A live value (the print job's, the toolheads'), read on
        Moonraker's event loop while a template renders in a thread, so it
        never sees the printer's state half updated. In the template's
        time zone."""
        loop = getattr(self._tz_here, "loop", None)
        if loop is None:
            return fn(*args)
        tz = getattr(self._tz_here, "tz", None)
        fut: "concurrent.futures.Future[Any]" = concurrent.futures.Future()

        def run() -> None:
            before = getattr(self._tz_here, "tz", None)
            self._tz_here.tz = tz
            try:
                fut.set_result(fn(*args))
            except BaseException as e:
                fut.set_exception(e)
            finally:
                self._tz_here.tz = before
        loop.call_soon_threadsafe(run)
        return fut.result(timeout=TEMPLATE_TIMEOUT)

    def _live_view(self, look: Callable[..., Any], branch: Callable[..., Any],
                   items: Callable[..., Any], name: str) -> jj.View:
        return jj.View(lambda p: self._live(look, p),
                       lambda p: self._live(branch, p),
                       lambda p: self._live(items, p), [], name)

    async def _render_vars(self, text: str, ctx: Dict[str, Any],
                           tz: Optional[datetime.tzinfo] = None
                           ) -> Tuple[str, Dict[str, Any]]:
        """Rendered off Moonraker's event loop, with a time limit: a
        template that loops for long doesn't hold up the printer. Also
        what the template set ({% set priority = ... %})."""
        try:
            return await asyncio.wait_for(self.eventloop.run_in_thread(
                self._render_in_zone, text, ctx, tz,
                asyncio.get_running_loop(), threading.get_ident()),
                TEMPLATE_TIMEOUT)
        except asyncio.TimeoutError:
            raise jj.TemplateTimeout(
                f"took longer than {TEMPLATE_TIMEOUT:.0f} seconds") from None

    @staticmethod
    def _one_line(title: str) -> str:
        """A title is one line: a template's line breaks become spaces."""
        return " ".join(t.strip() for t in title.splitlines() if t.strip())

    async def _render_pair(self, title: str, contents: str,
                           ctx: Dict[str, Any]
                           ) -> Tuple[str, str, Dict[str, str]]:
        """Title and contents, and what either set for this notification:
        {% set priority = "max" %}, {% set image = "render" %} (left out:
        the row's)."""
        t, tv = await self._render_vars(title, ctx)
        c, cv = await self._render_vars(contents, ctx)
        # {% set timezone = "Europe/Warsaw" %}: rendered again, with the
        # ETAs in that time zone
        zone = str(cv.get("timezone", tv.get("timezone", "")) or "").strip()
        if zone:
            tz = None
            if cfgmod.RX_TIMEZONE.fullmatch(zone):
                try:
                    from zoneinfo import ZoneInfo
                    tz = ZoneInfo(zone)
                except Exception:
                    tz = None
            if tz is None:
                logging.info("[pushraker] no such time zone: %r", zone)
            else:
                t, tv = await self._render_vars(title, ctx, tz)
                c, cv = await self._render_vars(contents, ctx, tz)
        sets: Dict[str, str] = {}
        for name, allowed in (("priority", PRIORITY_NAMES),
                              ("image", tuple(IMAGE_SET))):
            v = str(cv.get(name, tv.get(name, "")) or "").strip().lower()
            if v in allowed:
                sets[name] = v
        topic = str(cv.get("topic", tv.get("topic", "")) or "").strip()
        if cfgmod.RX_TOPIC.fullmatch(topic):
            sets["topic"] = topic
        # {% set card = false %}: no status card on this one
        card = cv.get("card", tv.get("card"))
        if card is not None:
            on = str(card).strip().lower()
            if on in ("true", "yes", "on", "1"):
                sets["card"] = "true"
            elif on in ("false", "no", "off", "0", "none", ""):
                sets["card"] = "false"
        return self._one_line(t), c, sets

    async def _resolver(self, tokens: Sequence[tp.Token],
                        state: Dict[str, Any], sample: bool) -> Any:
        """Klipper's values from `state`; job.* and the values pushraker
        adds to an extruder (filament, slot) computed here."""
        job = self._job_values(sample)
        spools: Dict[int, Optional[Dict[str, Any]]] = {}
        exts = list(self.printer.extruders)
        for t in tokens:
            if t.obj == tp.EXTRUDERS and t.path[0] in EXTRUDERS_ADDED:
                chans = range(len(exts))
            else:
                ch = self._ext_index(t.obj)
                chans = [ch] if ch is not None and \
                    t.path[0] in EXTRUDER_ADDED else []
            for ch in chans:
                if ch in spools:
                    continue
                sid = self._extruder_added(ch).get("spool_id")
                spools[ch] = await self._spool(int(sid)) \
                    if sid and self.spoolman_url else None

        def every(t: tp.Token) -> Any:
            """extruders.*: one value per toolhead, in toolhead order."""
            key = t.path[0]
            if key == "names":
                return [self._ext_name(ch) for ch in range(len(exts))] \
                    or None
            if key == "count":
                return len(exts)
            if key in EXTRUDERS_KLIPPER:
                return [(state.get(e) or {}).get(EXTRUDERS_KLIPPER[key])
                        for e in exts] or None
            if key in EXTRUDERS_ADDED:
                return [tp.dig(self._extruder_values(
                    ch, spools.get(ch), sample), EXTRUDERS_ADDED[key])
                    for ch in range(len(exts))] or None
            return None

        def resolve(t: tp.Token) -> Any:
            if t.obj == tp.JOB:
                return job(t.path)
            if t.obj == tp.EXTRUDERS:
                return every(t)
            ch = self._ext_index(t.obj)
            if ch is not None and t.path[0] in EXTRUDER_ADDED:
                return tp.dig(self._extruder_values(ch, spools.get(ch),
                                                    sample), t.path)
            return tp.dig(state.get(t.obj) or {}, t.path)
        return resolve

    def _extruder_added(self, ch: int) -> Dict[str, Any]:
        try:
            return self.printer.extruder_values(ch, self._printer_context())
        except Exception as e:
            logging.warning("[pushraker] extruder values: %s", e)
            return {}

    def _extruder_values(self, ch: int, spool: Optional[Dict[str, Any]],
                         sample: bool) -> Dict[str, Any]:
        """What pushraker adds to extruder<ch>: the filament loaded in it
        (from the printer, Spoolman's spool name and weight left) and, with
        an MMU, the slot feeding it. The preview fills what the printer
        doesn't know with sample values."""
        vals = self._extruder_added(ch)
        fil = dict(vals.get("filament") or {})
        if spool:
            fil["name"] = self._spool_name(spool) or fil.get("name")
            fil["grams_left"] = self._remaining(spool)
            fil["grams_full"] = self._full_weight(spool)
            fil["percent_left"] = self._percent(fil["grams_left"],
                                                fil["grams_full"])
        out = {"filament": fil or None, "slot": vals.get("slot")}
        if sample and not fil:
            name, mat, vendor, colour, _, _ = \
                SAMPLE_FILAMENTS[ch % len(SAMPLE_FILAMENTS)]
            out["filament"] = {"name": name, "material": mat,
                               "vendor": vendor, "color": colour,
                               "grams_left": 640., "grams_full": 1000.,
                               "percent_left": 64.}
        if sample and out["slot"] is None and self._ace_on:
            out["slot"] = f"ACE 1 slot {ch + 1}"
        return out

    @staticmethod
    def _percent(left: Optional[float], full: Optional[float]
                 ) -> Optional[float]:
        """What's left of the spool, 0 to 100 (one decimal); None when its
        full weight isn't known."""
        if left is None or not full:
            return None
        return round(max(0., min(100., 100. * left / full)), 1)

    def _printer_context(self) -> Dict[str, Any]:
        """What the harness sees when it adds its values."""
        return {"status": self._status,
                "ptc": self._status.get("print_task_config") or {},
                "map": self._job_map, "ace": self._ace() if self._ace_on
                else {}}

    def _job_on(self, sample: bool) -> bool:
        """job.* has the live print job: running or paused, or ended in the
        last JOB_KEEP seconds. The preview shows the sample unless a print
        job is running."""
        return self._job_active or self._busy() or (
            not sample and bool(self._job_filename) and
            time.monotonic() - self._job_ended < JOB_KEEP)

    def _job_base(self, sample: bool) -> Dict[str, Any]:
        if self._job_on(sample):
            return self._job_live()
        return self._job_sample() if sample else {}

    def _job_values(self, sample: bool = False) -> Any:
        """A resolver for job.* paths: pushraker's values about the print
        job (not Klipper's). `sample`: the preview, with a sample Benchy
        when no print job is running."""
        active = self._job_on(sample)
        base = self._job_base(sample)

        def filament(n: int) -> Optional[Dict[str, Any]]:
            for f in base.get("filaments") or []:
                if f.get("index") == n - 1:
                    return f
            if sample and not active:
                return self._sample_filament(n)
            return None

        def value(path: Sequence[str]) -> Any:
            head, rest = path[0], list(path[1:])
            if head == "time" and rest == ["remaining"]:
                rest = ["remaining", "default"]
            if head == "filaments":
                fl = [f for f in base.get("filaments") or []
                      if f.get("used", True)]
                key = rest[0] if rest else "names"
                if key == "count":
                    return len(fl) if base else None
                if key == "total_grams":
                    g = [f["grams"] for f in fl if f.get("grams")]
                    return sum(g) if g else None
                field = {"names": "name", "materials": "material",
                         "colors": "color", "vendors": "vendor",
                         "grams": "grams"}.get(key)
                return [f.get(field) for f in fl] if field and fl else None
            if head == "queue":
                q = base.get("queue") or {}
                items = q.get("items") or []
                if not rest:
                    return q.get("remaining")
                key = rest[0]
                if key == "next" or key.isdigit():
                    n = 1 if key == "next" else int(key)
                    it = items[n - 1] if 0 < n <= len(items) else (
                        self._sample_queue_item(n) if sample and not active
                        and n > 0 else None)
                    if it is None:
                        return None
                    return tp.dig(it, rest[1:]) if rest[1:] else it["name"]
                return tp.dig(q, rest)
            if head == "extruders":
                names = base.get("extruders")
                if rest == ["count"]:
                    return len(names or []) if base else None
                return names if rest in ([], ["names"]) else None
            if head == "pauses":
                pz = base.get("pauses") or {}
                if not rest:
                    return pz.get("count")
                return tp.dig(pz, rest) if rest[0] != "items" else None
            m = re.fullmatch(r"pause(\d+)", head)
            if m:
                items = (base.get("pauses") or {}).get("items") or []
                n = int(m.group(1))
                # The sample job has any pause asked for, like its filaments
                it = items[n - 1] if 0 < n <= len(items) else (
                    self._sample_pause(n) if sample and not active and n > 0
                    else None)
                if it is None:
                    return None
                return tp.dig(it, rest) if rest else it.get("layer")
            m = re.fullmatch(r"filament(\d+)", head)
            if m:
                f = filament(int(m.group(1)))
                if f is None:
                    return None
                return tp.dig(f, rest) if rest else f.get("name")
            return tp.dig(base, [head] + rest)
        return value

    def _times(self, remaining: Dict[str, Optional[float]],
               default: Optional[float], elapsed: float,
               sample: bool = False, prep: float = 0.) -> Dict[str, Any]:
        rem = {m: self._dur(v) for m, v in remaining.items()}
        rem["default"] = self._dur(default)
        return {"remaining": rem,
                "elapsed": self._dur(elapsed) if elapsed else None,
                # Until printing begins, the ETA allows for the printer's
                # preparation (job.time.prep)
                "prep": self._dur(prep) if prep else None,
                "eta": self._eta(default + prep if default is not None
                                 else None, sample)}

    @property
    def error_index_url(self) -> str:
        """The printer maker's error-code index: the one the harness or
        pushraker.conf names, else the printer profile's own."""
        profile = getattr(self, "printer", None)
        return self._error_index_url or getattr(profile,
                                                "error_index_url", "")

    @error_index_url.setter
    def error_index_url(self, url: str) -> None:
        self._error_index_url = url

    def _prep_left(self, printed: float) -> float:
        """Seconds of the printer's usual preparation still to come (the
        profile's prep_minutes): only before printing begins, less the
        time the print job has already been preparing."""
        allowance = self.printer.prep_minutes * 60.
        if not allowance or printed > 0. or not self._job_active:
            return 0.
        total = float(self._status["print_stats"].get("total_duration")
                      or 0.)
        return max(0., allowance - total)

    def _eta(self, left: Optional[float],
             sample: bool = False) -> Optional[tp.Clock]:
        # The printer's clock runs on UTC: an ETA needs the time zone
        # setting (the page fills it from the browser). The preview's
        # sample shows one anyway.
        tz = self._zone()
        if left is None or (tz is None and not sample):
            return None
        now = datetime.datetime.now(tz) if tz else \
            datetime.datetime.now()
        at = now + datetime.timedelta(seconds=max(0., left))
        return tp.Clock(at, (at.date() - now.date()).days)

    def _clock_at(self, at: Optional[Any],
                  sample: bool = False) -> Optional[tp.Clock]:
        """A moment as a clock time in the time zone: a timestamp, or a
        datetime (one without a zone is shown as written). The preview's
        sample shows one without the setting too."""
        if at is None:
            return None
        tz = self._zone()
        if isinstance(at, datetime.datetime) and at.tzinfo is None:
            today = (datetime.datetime.now(tz) if tz
                     else datetime.datetime.now()).date()
            return tp.Clock(at, (at.date() - today).days)
        if tz is None and not sample:
            return None     # the printer's clock is UTC: needs the setting
        moment = at.astimezone(tz) if isinstance(at, datetime.datetime) \
            else datetime.datetime.fromtimestamp(float(at), tz)
        now = datetime.datetime.now(tz) if tz else datetime.datetime.now()
        return tp.Clock(moment, (moment.date() - now.date()).days)

    def _started_at(self) -> Optional[float]:
        """When the print job was started: Moonraker's job history, else
        the print job's total time (pauses included) back from now."""
        try:
            hist = self.server.lookup_component("history", None)
            start = getattr(getattr(hist, "current_job", None),
                            "start_time", None)
            if start:
                return float(start)
        except Exception:
            pass
        total = self._status["print_stats"].get("total_duration")
        return time.time() - float(total) if total else None

    def _job_live(self) -> Dict[str, Any]:
        info = self._status["print_stats"].get("info") or {}
        pd = float(self._status["print_stats"].get("print_duration") or 0.)
        filename = self._job_filename
        fils = self._filaments()
        used = [f for f in fils if f.get("used")]
        return {
            "file": shown(filename), "progress": self._progress() * 100.,
            "layer": info.get("current_layer"),
            "layers": info.get("total_layer"),
            "plate": self._job_slicer.get("curr_bed_type") or None,
            "queue": self._queue_values(
                filename, self._left_seconds(self._time_method())),
            "time": dict(self._times(
                {m: self._left_seconds(m) for m in self._time_methods()},
                self._left_seconds(self._time_method()), pd,
                prep=self._prep_left(pd)),
                estimated=self._dur(self._estimated_time(filename) or None),
                started=self._clock_at(self._started_at()),
                sliced=self._clock_at(self._job_sliced)),
            "filaments": fils,
            "pauses": self._pauses_values(self._job_pauses),
            "objects": self._objects_values(),
            "preprint": list(self._pp_names) or None,
            "extruders": sorted({f["extruder"] for f in used
                                 if f.get("extruder")},
                                key=lambda e: self._ext_index(e) or 0)
            or None,
        }

    def _objects_values(self) -> Dict[str, Any]:
        """The file's objects (exclude_object), as shown; the one printing
        now; whether the print job prints object by object."""
        objs = self._objects()
        cur = self._status["exclude_object"].get("current_object") or None
        return {"count": len(objs) or None,
                "names": [self._object_info(o)["name"] for o in objs]
                or None,
                "current": self._object_info(cur)["name"] if cur else None,
                "by_object": bool(self._by_object)}

    @staticmethod
    def _pauses_values(pauses: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The file's pauses: count, layers (when every pause's layer is
        known) and each pause (layer, message, kind)."""
        items = [{"layer": p.get("layer") or None,
                  "message": p.get("message") or None,
                  "kind": p.get("kind") or "pause"} for p in pauses]
        layers = [i["layer"] for i in items if i["layer"]]
        return {"count": len(items), "items": items,
                "layers": layers if items and len(layers) == len(items)
                else None}

    def _sample_filament(self, n: int) -> Dict[str, Any]:
        """The sample job's filament n: four in use, any number on demand."""
        name, mat, vendor, colour, nozzle, bed = \
            SAMPLE_FILAMENTS[(n - 1) % len(SAMPLE_FILAMENTS)]
        ch = (n - 1) % max(1, len(self.printer.extruders))
        return {"index": n - 1, "used": n <= len(SAMPLE_FILAMENTS),
                "name": name, "material": mat, "vendor": vendor,
                "color": colour, "grams": round(38.5 - n * 6.3, 1)
                if n <= len(SAMPLE_FILAMENTS) else round(2. + n * 0.7, 1),
                "extruder": self._ext_name(ch),
                "slot": f"ACE 1 slot {ch + 1}" if self._ace_on else None,
                "nozzle_temperature": float(nozzle),
                "nozzle_diameter": 0.4, "bed_temperature": float(bed)}

    def _queue_item(self, name: str, seconds: float, grams: Optional[float],
                    meters: Optional[float], materials: List[str],
                    start: float, sample: bool = False) -> Dict[str, Any]:
        return {"name": name, "time": self._dur(seconds) if seconds
                else None, "grams": grams, "meters": meters,
                "materials": materials or None,
                "eta": self._eta(start + seconds, sample) if seconds
                else None}

    def _sample_queue_item(self, n: int, start: float = 0.
                           ) -> Dict[str, Any]:
        name, hours, grams, meters, mats = SAMPLE_QUEUE[(n - 1) % len(SAMPLE_QUEUE)]
        if not start:
            start = SAMPLE_LEFT + sum(
                SAMPLE_QUEUE[(i - 1) % len(SAMPLE_QUEUE)][1] * 3600.
                for i in range(1, n))
        return self._queue_item(name, hours * 3600., grams, meters, mats,
                                start, sample=True)

    def _queue_summary(self, items: List[Dict[str, Any]],
                       left: Optional[float],
                       sample: bool = False) -> Dict[str, Any]:
        secs = sum(float(i["time"]) for i in items if i.get("time"))
        grams = [i["grams"] for i in items if i.get("grams")]
        meters = [i["meters"] for i in items if i.get("meters")]
        mats: List[str] = []
        for i in items:
            for m in i.get("materials") or []:
                if m not in mats:
                    mats.append(m)
        return {"remaining": len(items), "items": items,
                "materials": mats or None,
                "list": [i["name"] for i in items] or None,
                "time": self._dur(secs) if items else None,
                "eta": self._eta((left or 0.) + secs, sample) if items
                else None,
                "grams": round(sum(grams), 1) if grams else None,
                "meters": round(sum(meters), 2) if meters else None}

    def _queue_values(self, filename: str, left: Optional[float]
                      ) -> Dict[str, Any]:
        """Moonraker's job queue after the current print job: each file's
        slicer estimate, filament and ETA (one after the other)."""
        start = left or 0.
        items = []
        for f in self._queue_files(filename):
            try:
                fm = self.server.lookup_component("file_manager")
                meta = self._meta(f, fm)
            except Exception:
                meta = {}
            secs = float(meta.get("estimated_time") or 0.)
            grams = meta.get("filament_weight_total")
            mm = meta.get("filament_total")
            mats = [m for m in tp.split_values(str(meta.get("filament_type")
                                                   or "")) if m]
            items.append(self._queue_item(
                shown(f), secs, float(grams) if grams else None,
                round(float(mm) / 1000., 2) if mm else None, mats, start))
            start += secs
        return self._queue_summary(items, left)

    def _queue_files(self, filename: str) -> List[str]:
        try:
            jq = self.server.lookup_component("job_queue", None)
            files = [str(j) for j in list(getattr(jq, "queued_jobs", {})
                                          .values())] if jq else []
        except Exception:
            return []
        # The queue starts its next job before taking it off the list
        if files and files[0] == filename:
            files = files[1:]
        return files

    @staticmethod
    def _sample_pause(n: int) -> Dict[str, Any]:
        return {"layer": 42 + 30 * (n - 1), "message": "Insert the magnets",
                "kind": "filament change"}

    def _job_sample(self) -> Dict[str, Any]:
        methods = self._time_methods()
        # Each method a little off the others, as on a real print
        default_m = self._time_method()
        others = sorted(m for m in methods if m != default_m)
        spread = {m: SAMPLE_LEFT + (i - 2 if i >= 2 else i - 3) * 60
                  for i, m in enumerate(others)}
        spread[default_m] = SAMPLE_LEFT
        fils = [self._sample_filament(n)
                for n in range(1, len(SAMPLE_FILAMENTS) + 1)]
        queue = [self._sample_queue_item(n)
                 for n in range(1, len(SAMPLE_QUEUE) + 1)]
        return {"file": SAMPLE_FILE, "progress": 42.3,
                "layer": 120, "layers": 285, "plate": "Textured PEI Plate",
                "queue": self._queue_summary(queue, SAMPLE_LEFT, sample=True),
                "preprint": ["Bed levelling", "Flow calibration"],
                "pauses": self._pauses_values([self._sample_pause(1)]),
                "objects": {"count": 3, "names": ["Base", "Lid", "Hinge"],
                            "current": "Lid", "by_object": True},
                "time": dict(self._times(
                    spread, SAMPLE_LEFT, 18 * 3600 + 51 * 60, sample=True,
                    prep=self.printer.prep_minutes * 60.),
                             estimated=self._dur(46 * 3600 + 3 * 60),
                             started=self._clock_at(
                                 time.time() - (18 * 3600 + 51 * 60), True),
                             sliced=self._clock_at(datetime.datetime.now(
                                 self._zone()).replace(
                                     hour=22, minute=40, second=0,
                                     microsecond=0, tzinfo=None)
                                 - datetime.timedelta(days=1))),
                "filaments": fils,
                "extruders": sorted({f["extruder"] for f in fils},
                                    key=lambda e: self._ext_index(e) or 0)}

    @staticmethod
    def _dur(seconds: Optional[float]) -> Optional[tp.Duration]:
        return tp.Duration(max(0., seconds)) if seconds is not None else None

    def _used_filaments(self, st: Dict[str, str]) -> Set[int]:
        """The slicer filaments the job prints with: the slicer's own
        per-filament usage (0 for one in the project but not printed),
        else what the printer was told to load."""
        for key in ("filament used [g]", "filament used [mm]"):
            vals = [tp.number(v) for v in tp.split_values(st.get(key, ""))]
            if vals:
                return {i for i, v in enumerate(vals) if v and v > 0}
        return set(self._job_tools)

    def _filaments(self) -> List[Dict[str, Any]]:
        """The job's filaments, in slicer order (index 0 = the slicer's
        filament 1), each as the slicer reported it, with the extruder
        that prints it. A slicer value is what was sliced with, not
        necessarily what runs: in a multi-material job one filament's bed
        temperature wins."""
        st = self._job_slicer
        ptc = self._job_ptc or {}
        used = self._used_filaments(st)
        count = max([len(tp.split_values(st.get("filament_type", ""))),
                     len(self._job_weights)] + [t + 1 for t in used])
        ctx = dict(self._printer_context(), ptc=ptc)
        out = []
        for t in range(count):
            try:
                ch = self.printer.filament_extruder(t, ctx)
            except Exception:
                ch = t
            material = tp.per_filament(st, ("filament_type",), t) or (
                self._ptc_value(ptc, "filament_type", ch)
                if ch is not None else None)
            vendor = tp.per_filament(st, ("filament_vendor",), t) or (
                self._ptc_value(ptc, "filament_vendor", ch)
                if ch is not None else None)
            name = tp.per_filament(st, ("filament_settings_id",), t) or \
                " ".join(x for x in (vendor, material) if x) or None
            slot = None
            if ch is not None:
                slot = self._extruder_added(ch).get("slot")
            out.append({
                "index": t, "used": t in used or not used,
                "name": name, "material": material, "vendor": vendor,
                "color": tp.per_filament(st, ("filament_colour",
                                              "filament_color"), t),
                "grams": self._job_weights.get(t) or tp.number(
                    tp.per_filament(st, ("filament used [g]",), t)) or None,
                "extruder": self._ext_name(ch) if ch is not None else None,
                "slot": slot,
                "nozzle_temperature": tp.number(tp.per_filament(
                    st, ("nozzle_temperature", "temperature"), t)),
                "nozzle_diameter": tp.number(tp.per_filament(
                    st, ("nozzle_diameter",), t)),
                "bed_temperature": tp.number(tp.per_filament(
                    st, tp.bed_temp_keys(st), t)),
            })
        return out

    @staticmethod
    def _ptc_value(ptc: Dict[str, Any], key: str, ch: int) -> Optional[str]:
        v = list(ptc.get(key) or [])
        val = str(v[ch]).strip() if 0 <= ch < len(v) else ""
        return val if val and val.upper() != "NONE" else None

    # -- the picker's tree --

    def _method_order(self) -> List[str]:
        """The time-left methods as the page lists them: the printer's
        default first, then alphabetically."""
        methods = self._time_methods()
        default = self.printer.time_default
        return [default] + sorted((m for m in methods if m != default),
                                  key=lambda m: methods[m][0].lower())

    async def _ep_objects(self, web_request: Any) -> Dict[str, Any]:
        """The picker's tree: the printer's objects by category, each
        entry named as Klipper (or pushraker) names it, with format
        examples from the printer's current values (and the preview's
        sample print job)."""
        kapis: APIComp = self.server.lookup_component("klippy_apis")
        try:
            objs = list(await kapis.get_object_list(default=[]))
        except Exception:
            objs = []
        extra_hidden = tuple(self.printer.hidden_objects)
        wanted = [o for o in objs if not tp.hidden(o, extra_hidden)
                  or o in self.printer.drivers or self._ext_index(o)
                  is not None]
        state: Dict[str, Any] = {}
        if wanted:
            try:
                state = await asyncio.wait_for(
                    self._query({o: None for o in wanted}),
                    DATA_QUERY_TIMEOUT)
            except Exception:
                state = {}
        hint = self.printer.hint
        placed: Set[str] = set()

        def fields(obj: str, spec: Sequence[Tuple[str, str, str, bool]]
                   ) -> List[Dict[str, Any]]:
            st = state.get(obj) or {}
            out = []
            for f, h, i, frac in spec:
                if st.get(f) is None and st:
                    continue
                node = tp.node(f, hint=h, info=i, token=f"{obj}.{f}",
                               formats=None if f in tp.NO_FORMATS
                               else tp.format_options(st.get(f), frac))
                if f in tp.DEGREE_FIELDS:
                    node["degree"] = True
                out.append(node)
            return out

        # Thermals
        thermals = []
        for obj in objs:
            kind = obj.partition(" ")[0]
            if kind in tp.THERMAL_TYPES and not tp.hidden(obj, extra_hidden):
                thermals.append(tp.node(
                    obj, hint=hint(obj) or tp.GENERIC_HINTS.get(obj, ""),
                    children=fields(obj, tp.THERMAL_TYPES[kind])))
                placed.add(obj)
        for obj, axis in self.printer.drivers.items():
            thermals.append(tp.node(obj, hint=f"{axis} driver", children=fields(
                obj, [("temperature", "now", "", False)])))
            placed.add(obj)
        # Toolheads: Klipper's extruders, and what pushraker adds to them
        heads = []
        exts = sorted((o for o in objs if self._ext_index(o) is not None),
                      key=lambda o: self._ext_index(o) or 0)
        for obj in exts:
            ch = self._ext_index(obj) or 0
            kids = fields(obj, tp.EXTRUDER_FIELDS)
            try:
                kids += self.printer.extruder_catalogue(
                    obj, bool(self.spoolman_url))
            except Exception as e:
                logging.warning("[pushraker] harness catalogue: %s", e)
            heads.append(tp.node(obj, hint=f"toolhead {ch + 1}",
                                 children=kids))
            placed.add(obj)
        if heads:
            heads.insert(0, self._extruders_node(exts, state, heads))
            heads.insert(1, self._current_node(exts, state, heads[1:]))
        # Fans
        fans = []
        for obj in objs:
            kind = obj.partition(" ")[0]
            if kind in tp.FAN_TYPES and not tp.hidden(obj, extra_hidden):
                fans.append(tp.node(
                    obj, hint=hint(obj) or tp.GENERIC_HINTS.get(obj, ""),
                    children=fields(obj, tp.FAN_TYPES[kind])))
                placed.add(obj)
        try:
            for n in self.printer.fan_catalogue(state):
                fans.append(n)
                placed.add(n["name"])
        except Exception as e:
            logging.warning("[pushraker] harness catalogue: %s", e)
        # Other: everything else, as Klipper names it
        other = []
        for obj in objs:
            if obj in placed or tp.hidden(obj, extra_hidden):
                continue
            kids = tp.fields_tree(obj, state.get(obj) or {})
            if kids:
                other.append(tp.node(obj, hint=hint(obj) or "",
                                     children=kids))
        cats = [
            {"id": "thermals", "label": "🌡️ Thermals", "children": thermals},
            {"id": "toolheads", "label": "🔧 Toolheads",
             "info": "Klipper calls toolheads extruder, extruder1, "
             "extruder2…", "children": heads},
            {"id": "fans", "label": "🌀 Fans", "children": fans},
            {"id": "job", "label": "🖨️ Print job",
             "info": "Generated by pushraker, not Klipper values.",
             "guide": "print-job-values", "children": self._job_tree()},
            {"id": "other", "label": "❔ Other", "children": other},
        ]
        key = str(dict(web_request.get_args()).get("key") or "")
        if key in cfgmod.TEMPLATE or key.startswith("custom"):
            event = jj.prune(self._sample_event(key))
            # What the notification can also have, for the tree (the
            # preview shows the plain case)
            event.update(SAMPLE_EXTRA.get(key, {}))
            tv = self._time_values()
            parts = self._value_tree("event.time", {
                k: v for k, v in tv.items() if k != "clock"})
            cats.insert(0, {"id": "event", "label": "⚡ This notification",
                            "hint": "event", "info": "What this notification is about. The "
                            "preview shows a sample.", "guide": "event",
                            "children": self._value_tree("event", event) + [{
                                "name": "time", "expr": "event.time",
                                "hint": "🕐 when it was set off",
                                "info": "{{ event.time }}: the clock time, in "
                                "its time zone. weekday_number: 1 Monday to "
                                "7 Sunday; timestamp: Unix seconds.",
                                "formats": tp.format_options(tv["clock"]),
                                "children": parts}, {
                                "name": "card", "expr": "event.card",
                                "hint": "yes / no",
                                "info": "Yes in the version sent with the "
                                "status card (Discord, email), so the text "
                                "can leave out what the card shows: {% if "
                                "not event.card %}, ETA {{ job.time.eta }}"
                                "{% endif %}."}]})
        cats.insert(len(cats) - 1, {
            "id": "pushraker", "label": "📣 pushraker",
            "info": "pushraker's settings, and what each notification sent "
            "since pushraker started (Moonraker restarting resets them).",
            "guide": "pushraker-values", "children": self._pushraker_tree()})
        cats.insert(len(cats) - 1, {"id": "machine", "label": "🖥️ Machine",
                     "children": self._value_tree(
                         "machine", jj.prune(self._machine()))})
        return {"categories": [c for c in cats if c["children"]]}

    def _pushraker_tree(self) -> List[Dict[str, Any]]:
        """pushraker.* for the Objects pane."""
        def leaf(expr: str, hint: str = "", info: str = "",
                 kids: Optional[List[Dict[str, Any]]] = None
                 ) -> Dict[str, Any]:
            out: Dict[str, Any] = {"name": expr.rsplit(".", 1)[-1],
                                   "expr": expr}
            if hint:
                out["hint"] = hint
            if info:
                out["info"] = info
            if kids:
                out["children"] = kids
            return out

        def fired(p: str) -> List[Dict[str, Any]]:
            return [
                leaf(f"{p}.fired", "yes / no", "Sent since pushraker "
                     "started.", [
                         leaf(f"{p}.fired.time", "🕐 when",
                              "The last time it was sent; .hour, .date… "
                              "as in event.time."),
                         leaf(f"{p}.fired.ago", "seconds since")]),
                leaf(f"{p}.count", "times sent"),
                leaf(f"{p}.failed", "yes / no",
                     "The last one didn't get through.", [
                         leaf(f"{p}.failed.count", "times it didn't")])]

        def one(p: str, hint: str, custom: bool = False
                ) -> Dict[str, Any]:
            kids = [leaf(f"{p}.enabled", "push or email on"),
                    leaf(f"{p}.push", "yes / no"),
                    leaf(f"{p}.email", "yes / no"),
                    leaf(f"{p}.priority"),
                    leaf(f"{p}.image", "render, camera, graphic, none"),
                    leaf(f"{p}.camera")] + fired(p) + [
                leaf(f"{p}.job_count", "times sent this print job")]
            if custom:
                kids += [leaf(f"{p}.when", "the condition", "", [
                    leaf(f"{p}.when.state", "yes / no",
                         "True or False when last evaluated.")]),
                    leaf(f"{p}.evaluate", "poll, layer, tool…")]
            return leaf(p, hint, "", kids)

        s = self.settings or {}
        labels = {r[0]: r[1] for r in cfgmod.ROWS}
        rows = [one(f"pushraker.{r}", labels.get(r, ""))
                for r in s.get("rows") or {}]
        custom = [one(f"pushraker.{c['name']}", "custom", True)
                  for c in s.get("custom") or []]
        return [
            leaf("pushraker.enabled", "yes / no", "The main switch."),
            leaf("pushraker.version"),
            leaf("pushraker.started", "🕐 when it started", "", [
                leaf("pushraker.started.ago", "seconds since")]),
            leaf("pushraker.push", "", "", [
                leaf("pushraker.push.enabled", "yes / no"),
                leaf("pushraker.push.service", "ntfy, Telegram…"),
                leaf("pushraker.push.server"),
                leaf("pushraker.push.topic")]),
            leaf("pushraker.email", "", "", [
                leaf("pushraker.email.enabled", "yes / no"),
                leaf("pushraker.email.to", "addresses")]),
            leaf("pushraker.last", "the last notification sent",
                 "Its name, and the same as any notification's: "
                 ".fired.time, .fired.ago, .failed…",
                 [leaf("pushraker.last.name"),
                  leaf("pushraker.last.fired", "yes / no", "", [
                      leaf("pushraker.last.fired.time", "🕐 when"),
                      leaf("pushraker.last.fired.ago", "seconds since")]),
                  leaf("pushraker.last.failed", "yes / no")]),
            leaf("pushraker.failed", "yes / no",
                 "The last notification sent didn't get through.", [
                     leaf("pushraker.failed.count",
                          "all that didn't")]),
            {"name": "notifications", "hint": "by name",
             "children": rows},
        ] + ([{"name": "custom notifications", "hint": "by name",
               "children": custom}] if custom else [])

    def _value_tree(self, prefix: str, value: Dict[str, Any]
                    ) -> List[Dict[str, Any]]:
        """The picker's entries for a dict of values (event.*, machine.*):
        a dict opens, a value inserts; a list of dicts inserts the list
        (to loop over), with what each item has in "item"."""
        out: List[Dict[str, Any]] = []
        for k, v in value.items():
            expr = f"{prefix}.{k}" if re.fullmatch(r"[A-Za-z_]\w*", k) \
                else f"{prefix}[{k!r}]"
            if isinstance(v, dict):
                kids = self._value_tree(expr, v)
                if kids:
                    out.append({"name": k, "children": kids})
                continue
            node: Dict[str, Any] = {"name": k, "expr": expr}
            if isinstance(v, list) and v and isinstance(v[0], dict):
                node["hint"] = "list: use for each"
                node["item"] = self._item_fields(v[0])
            else:
                fmts = tp.format_options(v)
                if fmts:
                    node["formats"] = fmts
            out.append(node)
        return out

    def _item_fields(self, item: Dict[str, Any], base: str = ""
                     ) -> List[str]:
        """A list item's values, as paths (together.grams)."""
        out: List[str] = []
        for k, v in item.items():
            if isinstance(v, dict):
                out += self._item_fields(v, f"{base}{k}.")
            else:
                out.append(base + k)
        return out

    def _current_node(self, exts: Sequence[str], state: Dict[str, Any],
                      heads: List[Dict[str, Any]]) -> Dict[str, Any]:
        """extruders.current: the toolhead in use, with all its values (a
        copy of its entries, named through current)."""
        active = str((state.get("toolhead") or {}).get("extruder") or "")
        i = exts.index(active) if active in exts else 0
        src = heads[i]

        def rename(n: Dict[str, Any]) -> Dict[str, Any]:
            out = dict(n)
            if out.get("expr"):
                out["expr"] = re.sub(
                    rf"^(?:extruders\.{exts[i]}|printer\.{exts[i]})"
                    r"(?=\.|$)", "extruders.current", out["expr"])
            if out.get("children"):
                out["children"] = [rename(c) for c in out["children"]]
            return out
        return tp.node("current",
                       info="The toolhead in use, with all its values: "
                       "extruders.current.filament.material is the "
                       "material in whichever toolhead is printing.",
                       children=[rename(c) for c in
                                 src.get("children") or []])

    def _extruders_node(self, exts: Sequence[str], state: Dict[str, Any],
                        heads: List[Dict[str, Any]]) -> Dict[str, Any]:
        """extruders.*: every toolhead's value as a list, for whatever the
        toolheads offer (Klipper's fields, the filament, the slot)."""
        n = tp.node
        names = [self._ext_name(self._ext_index(e) or 0) for e in exts]
        kids = [n("names", token="extruders.names",
                  formats=tp.format_options(names)),
                n("count", token="extruders.count")]
        for key, f in EXTRUDERS_KLIPPER.items():
            vals = [(state.get(e) or {}).get(f) for e in exts]
            if all(v is None for v in vals):
                continue
            kids.append(n(key, token=f"extruders.{key}",
                          formats=None if f in tp.NO_FORMATS
                          else tp.format_options(vals, key == "powers")))
        offered = {k["name"]: k for k in heads[0].get("children") or []}
        fil = {k["name"] for k in offered.get("filament", {}).get(
            "children") or []}
        for key, path in EXTRUDERS_ADDED.items():
            if path[0] == "filament" and path[1] not in fil or \
                    path[0] == "slot" and "slot" not in offered:
                continue
            kids.append(n(key, hint="loaded" if key == "filaments" else "",
                          token=f"extruders.{key}"))
        return n("extruders", hint="all toolheads", children=kids)

    def _job_tree(self) -> List[Dict[str, Any]]:
        """job.*, with format examples from the current print job, or the
        preview's sample one."""
        job = self._job_values(sample=True)
        methods = self._time_methods()
        n = tp.node

        def leaf(path: str, hint: str = "", info: str = "",
                 frac: bool = False, degree: bool = False) -> Dict[str, Any]:
            v = job(path.replace("#", "1").split("."))
            last = path.rsplit(".", 1)[-1]
            out = n(last, hint=hint, info=info, token=f"job.{path}",
                    formats=None if last in tp.NO_FORMATS
                    else tp.format_options(v, frac))
            if "#" in path:
                out["placeholder"] = True
            if degree:
                out["degree"] = True
            return out

        default_label = methods[self._time_method()][0]
        remaining = [leaf("time.remaining.default", hint=default_label,
                          info="The method selected in Print time remaining "
                          f"estimation method (now: {default_label}).")]
        remaining += [leaf(f"time.remaining.{m}", info=methods[m][1])
                      for m in sorted(methods)]
        fil = [
            leaf("filament#.name"), leaf("filament#.material"),
            leaf("filament#.color"), leaf("filament#.vendor"),
            leaf("filament#.grams", info="As sliced."),
            leaf("filament#.extruder", info="The toolhead it prints with."),
        ] + ([leaf("filament#.slot", info="multiACE slot feeding it.")]
             if self._ace_on else []) + [
            leaf("filament#.nozzle_temperature", info="As sliced; the "
                 "G-code sets what's in effect.", degree=True),
            leaf("filament#.nozzle_diameter", info="As sliced."),
            leaf("filament#.bed_temperature", info="As sliced for the "
                 "plate type. In a multi-material print one filament's bed "
                 "temperature wins, so the heated bed may run at another.",
                 degree=True),
        ]
        queued = [leaf("queue.#.name"),
                  leaf("queue.#.time", info="Slicer estimate."),
                  leaf("queue.#.eta", info="If printed one after another."),
                  leaf("queue.#.grams"), leaf("queue.#.meters"),
                  leaf("queue.#.materials")]
        nxt = [leaf("queue.next.name"),
               leaf("queue.next.time", info="Slicer estimate."),
               leaf("queue.next.eta", info="When it should finish, after "
                    "this print job."),
               leaf("queue.next.grams"), leaf("queue.next.meters"),
               leaf("queue.next.materials")]
        return [
            leaf("file"),
            leaf("progress", info="Through the file, 0-100."),
            leaf("layer"), leaf("layers"),
            leaf("plate", hint="plate type", info="Bambu Studio and "
                 "OrcaSlicer (and its forks) only; other slicers have no "
                 "plate types."),
            n("time", children=[
                n("remaining", children=remaining),
                leaf("time.elapsed", info="Print time; stops while "
                     "paused."),
                leaf("time.eta", info="Your time zone; +1d tomorrow. "
                     "Before printing begins it allows for time.prep."),
                *([leaf("time.prep", info="The printer's usual "
                        "preparation still to come (heating, homing, "
                        "calibrations), before printing begins: a rough "
                        "figure, added to the ETA. Empty once printing.")]
                  if self.printer.prep_minutes else []),
                leaf("time.started", info="When it was sent to print; "
                     "the date when that was another day."),
                leaf("time.sliced", info="When the slicer made the file "
                     "(from its header; PrusaSlicer's in your time zone, "
                     "Orca's as the slicer wrote it)."),
            ]),
            n("filaments", hint="all filaments", children=[
                leaf("filaments.names"), leaf("filaments.materials"),
                leaf("filaments.colors"), leaf("filaments.count"),
                leaf("filaments.grams"),
                leaf("filaments.total_grams")]),
            n("filament#", hint="specific filament",
              info="Replace # with the slicer's number.", children=fil),
            n("extruders", hint="toolheads used", children=[
                leaf("extruders.names"), leaf("extruders.count")]),
            n("queue", hint="Moonraker's job queue", children=[
                leaf("queue.remaining", info="Print jobs waiting after "
                     "this one."),
                leaf("queue.list"),
                n("next", children=nxt),
                n("#", hint="by position", info="Replace # with the "
                  "position in the queue (1 = next).", children=queued),
                leaf("queue.time", info="All waiting print jobs, slicer "
                     "estimates."),
                leaf("queue.eta", info="When the last one should finish."),
                leaf("queue.materials", info="All waiting print jobs, "
                     "each material once."),
                leaf("queue.grams", info="All waiting print jobs."),
                leaf("queue.meters", info="All waiting print jobs."),
            ]),
            n("objects", hint="exclude-object objects", children=[
                leaf("objects.count"), leaf("objects.names"),
                leaf("objects.current", info="The one printing now."),
                leaf("objects.by_object", info="True when printing by "
                     "object (Orca's Print sequence: By object).")]),
            n("pauses", hint="pauses in the file", info="M600, PAUSE, "
              "M601… written into the print job. Loop over job.pauses for "
              "each.", children=[
                  leaf("pauses.count"),
                  leaf("pauses.layers", info="When every pause's layer is "
                       "known.")]),
            n("pause#", hint="a pause by number", info="Replace # with "
              "the pause's number (1 = first).", children=[
                  leaf("pause#.layer"), leaf("pause#.message",
                                             info="Any message the slicer "
                                             "put with it."),
                  leaf("pause#.kind")]),
            leaf("preprint", info="Pre-print calibrations chosen "
                 "(Snapmaker U1)."),
            n("state", hint="printing, paused…", token="job.state",
              info="Klipper's: standby, printing, paused, complete, "
              "cancelled, error."),
            n("pause", hint="the pause now", info="While paused.",
              children=[
                  n("planned", token="job.pause.planned", hint="yes / no",
                    info="Written into the file (M600, PAUSE, M601…)."),
                  n("number", token="job.pause.number",
                    info="Planned: which of the file's pauses."),
                  n("layer", token="job.pause.layer"),
                  n("kind", token="job.pause.kind"),
                  n("message", token="job.pause.message")]),
        ]

    async def _ep_preview(self, web_request: Any) -> Dict[str, Any]:
        """The editor's Preview: a notification's title and contents
        rendered with the printer's live values, a sample print job when
        none is running, and a sample of what the notification is about.
        A mistake comes back as error (where and what), not raised."""
        args = dict(web_request.get_args())
        key = str(args.get("key") or "started")
        title = cfgmod.clean_text(args.get("title", ""), cfgmod.TITLE_MAX)
        contents = cfgmod.clean_text(args.get("contents", ""),
                                     cfgmod.CONTENTS_MAX)
        out: Dict[str, Any] = {"title": "", "text": "", "error": None,
                               "live_job": self._job_active or self._busy(),
                               "placeholders": [m.group(0) for m in
                                                jj.RX_PLACEHOLDER.finditer(
                                                    title + contents)]}
        when = cfgmod.clean_text(args.get("when", ""), cfgmod.WHEN_MAX)
        texts = [title, contents] + ([cfgmod.when_template(when)]
                                     if when.strip() else [])
        ctx = await self._template_context(texts, True,
                                           self._sample_event(key))
        if when.strip():
            # The condition with the printer's values now (the print job's
            # values: the sample's when none is running)
            try:
                out["when_now"] = (await self._render(
                    cfgmod.when_template(when), ctx)) == "1"
            except jj.TemplateError as e:
                out["error"] = {"field": "when", "message": str(e)}
            left = jj.RX_PLACEHOLDER.search(when)
            if left:
                out["placeholders"].append(left.group(0))
        for field, text in (("title", title), ("text", contents)):
            try:
                out[field] = await self._render(text, ctx)
                if field == "title":
                    out[field] = self._one_line(out[field])
            except jj.TemplateError as e:
                out["error"] = {"field": "title" if field == "title"
                                else "contents", "message": str(e)}
        return out

    def _sample_issue(self, low: bool = False) -> Dict[str, Any]:
        """A sample toolhead at risk (Toolhead 2, its refill on Toolhead
        4), as the filament checks build them."""
        name, sid, rem, col = SAMPLE_SPOOLS[1]
        bname, bsid, brem, bcol = SAMPLE_SPOOLS[3]
        need = 30. if low else 120.
        return dict(ch=1, name=name, sid=sid, rem=rem, full=1000.,
                    need=need, colour=col,
                    status="orange", refill_on=True, exact=True,
                    blockers=[], together="green", unknown_backup=False,
                    total=rem + brem,
                    backups=[dict(ch=3, sid=bsid, name=bname, rem=brem,
                                  full=1000., colour=bcol, own=0.,
                                  exact=True)])

    def _sample_event(self, key: str) -> Dict[str, Any]:
        """What the preview shows for event.*: a sample of what the
        notification is about."""
        file = SAMPLE_FILE
        fault = {"code": "0003-0521", "emoji": "🟠",
                 "title": "Nozzle clog detected",
                 "details": "Check the nozzle of Toolhead 2 and clear it.",
                 "message": "nozzle clog", "level": 2,
                 "text": "🟠 0003-0521: Nozzle clog detected\nCheck the "
                         "nozzle of Toolhead 2 and clear it."}
        if key in ("error", "warning", "shutdown"):
            return {"kind": {"error": "paused", "warning": "fault",
                             "shutdown": "shutdown"}[key],
                    "file": file, "fault": fault}
        if key == "cancelled":
            return {"kind": "cancelled", "file": file}
        if key == "power_loss":
            if self.printer.recovery:
                # Zmod, Kiln OS, the FLSUN T1: their own recovery
                return {"file": file, "z": "12.40", "duration": "1h 05m",
                        "resume": recovery.RESUME[self.printer.recovery]}
            return {"file": file}
        if key == "printer_on":
            return {"uptime": "1 min 12 s"}
        if key == "resumed":
            return {"recovered": False}
        if key == "first_layer":
            return {"layer": 2}
        if key == "progress":
            return {"progress": 50}
        if key == "paused":
            return {"planned": False, "reason": "Filament ran out",
                    "reason_source": "runout_sensor",
                    "reason_detail": "filament_sensor"}
        if key == "upcoming_pause":
            return {"layer": 39, "layers_left": 3, "layers_before": 3,
                    "pause": {"number": 1, "layer": 42}}
        if key.startswith("custom"):
            base, _, mode = key.partition("@")
            return {"name": str(base[len("custom_"):] or "my_notification"),
                    "trigger": mode if mode in CUSTOM_SAMPLES
                    else "condition", **CUSTOM_SAMPLES.get(mode, {})}
        if key == "macro":
            return {"title": "Bed ready", "message": "60 °C, levelled",
                    "priority": "default", "source": cfgmod.GCODE_SOURCE,
                    "webhook": False}
        if key == "calibration":
            return {"calibration": {"name": "Bed levelling",
                                    "result": "complete",
                                    "next": "Flow calibration"}}
        if key == "bed_cooled":
            return {"kind": "complete", "file": file, "limit": 40,
                    "temperature": 39., "cooled_in": "14m"}
        if key == "driver_hot":
            return {"limit": 105, "drivers": [
                {"name": "X", "temperature": 108., "hot": True},
                {"name": "Y", "temperature": 96., "hot": False}]}
        if key in ("chamber_waiting", "chamber_reached"):
            return {"file": file, "chamber": {"temperature": 38.,
                                              "target": 45.}}
        if key == "chamber_fault":
            return {"file": file, "chamber": {
                "kind": "stalled", "temperature": 38., "target": 45.,
                "stalled_minutes": 10, "waiting": True}}
        if key == "filament_change":
            name, sid, rem, _col = SAMPLE_SPOOLS[0]
            return {"loaded": True, "extruder": self._ext_name(0),
                    "filament": {"name": name, "grams_left": rem,
                                 "grams_full": 1000., "spool_id": sid}}
        if key in ("filament_short", "filament_low"):
            it = self._sample_issue(low=key == "filament_low")
            return {"file": file if key == "filament_short" else None,
                    "count": 1, "issues": [self._issue_event(it, None)]}
        if key == "spool_switch":
            f_name, f_sid, _r, _c = SAMPLE_SPOOLS[1]
            t_name, t_sid, t_rem, _c = SAMPLE_SPOOLS[3]
            return {"ace": False, "afc": False, "file": file,
                    "from": {"label": self._desc(1, f_name, f_sid),
                             "extruder": self._ext_name(1), "name": f_name,
                             "spool_id": f_sid},
                    "to": {"label": self._desc(3, t_name, t_sid),
                           "extruder": self._ext_name(3), "name": t_name,
                           "spool_id": t_sid, "grams_left": t_rem}}
        if key == "slot_empty":
            return {"file": file, "extruder": self._ext_name(1),
                    "slot": {"label": "ACE 1 slot 2",
                             "name": "Elegoo PETG HF Black"},
                    "next": [{"label": "ACE 1 slot 4 (Elegoo PETG HF "
                                       "Black)", "slot": "ACE 1 slot 4",
                              "name": "Elegoo PETG HF Black"}],
                    "quad_replenish": {"on": True, "where": "ACE 1"}}
        return {}

    def _sample_rows(self, key: str) -> List[Dict[str, Any]]:
        """The preview's spool picture for a notification."""
        if key == "filament_short":
            return [self._issue_row(self._sample_issue())]
        if key == "filament_low":
            return [self._low_row(self._sample_issue(low=True))]
        if key == "filament_change":
            name, _sid, rem, col = SAMPLE_SPOOLS[0]
            return [dict(toolhead=self._toolhead(0), word="",
                         status=self._loaded_status(rem, 1000.), needs="",
                         remaining=rem, full=1000., colour=col, name=name)]
        if key == "spool_switch":
            f_name, _s, f_rem, f_col = SAMPLE_SPOOLS[1]
            t_name, _s, t_rem, t_col = SAMPLE_SPOOLS[3]
            return [dict(toolhead=self._toolhead(1), word="", status="red",
                         needs="", remaining=0., full=1000., colour=f_col,
                         name=f_name, refills=[dict(
                             toolhead=self._toolhead(3), remaining=t_rem,
                             full=1000., colour=t_col, name=t_name,
                             status="green")])]
        if key == "slot_empty":
            _n, _s, _r, col = SAMPLE_SPOOLS[1]
            return [dict(toolhead="ACE 1 slot 2", word="", status="red",
                         needs="", remaining=None, full=None, colour=col,
                         name="Elegoo PETG HF Black", refills=[dict(
                             toolhead="ACE 1 slot 4", remaining=None,
                             full=None, colour=col,
                             name="Elegoo PETG HF Black", status="ink",
                             match="Exact match")])]
        return []

    def _loaded_status(self, remaining: Optional[float],
                       full: Optional[float]) -> str:
        """A loaded spool's colour: orange at or under the running-low
        threshold, green above it; no colour when the amount isn't
        known."""
        if remaining is None or remaining <= 0:
            return "ink"
        return "orange" if remaining <= self._low_threshold(full) \
            else "green"

    # ---- CodeMirror ----------------------------------------------------

    def _cm_paths(self) -> Tuple[str, str]:
        return (os.path.join(self._cm_dir, CODEMIRROR["file"]),
                os.path.join(self._cm_dir, "installed.json"))

    def _cm_installed(self) -> Optional[Dict[str, Any]]:
        js, info = self._cm_paths()
        try:
            with open(info) as f:
                meta = json.load(f)
            if os.path.isfile(js):
                return meta
        except Exception:
            pass
        return None

    def _cm_status(self) -> Dict[str, Any]:
        meta = self._cm_installed()
        try:
            du = shutil.disk_usage(os.path.dirname(self._cm_dir)
                                   if os.path.isdir(os.path.dirname(
                                       self._cm_dir))
                                   else os.path.dirname(os.path.dirname(
                                       self._cm_dir)))
            free, total = du.free, du.total
        except Exception:
            free = total = None
        fmt = {"ref": cm_refs(__version__)[0], "file": CODEMIRROR["file"]}
        return {"installed": meta is not None,
                "installed_version": (meta or {}).get("version"),
                "up_to_date": bool(meta) and meta.get("sha256")
                == CODEMIRROR["sha256"],
                "version": CODEMIRROR["version"], "size": CODEMIRROR["size"],
                "free": free, "total": total,
                "licence": "MIT",
                "licence_url": CODEMIRROR["licence_url"].format(**fmt),
                "project": CODEMIRROR["project"],
                "pushraker": __version__}

    def _cm_download_sync(self, log: Optional[List[str]] = None) -> None:
        """Download this pushraker version's build, check it, put it in
        place (a failed download leaves what was there). What it did goes
        to `log`, for the page."""
        log = log if log is not None else []
        data = b""
        for ref in cm_refs(__version__):
            url = CODEMIRROR["url"].format(ref=ref, file=CODEMIRROR["file"])
            log.append(f"Downloading {url}")
            try:
                with urllib.request.urlopen(
                        url, timeout=CODEMIRROR_TIMEOUT) as resp:
                    data = resp.read(CODEMIRROR["size"] * 2 + 1)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    log.append("Not there (404)")
                    continue
                raise RuntimeError(f"Download failed: {e}") from None
            except Exception as e:
                raise RuntimeError(f"Download failed: {e}") from None
            if hashlib.sha256(data).hexdigest() == CODEMIRROR["sha256"]:
                break
        if not data:
            raise RuntimeError("Download failed: not found on GitHub")
        log.append(f"Downloaded {len(data)} bytes")
        digest = hashlib.sha256(data).hexdigest()
        if digest != CODEMIRROR["sha256"]:
            raise RuntimeError(f"Checksum {digest} doesn't match the "
                               f"expected {CODEMIRROR['sha256']}; not "
                               "installed")
        log.append(f"Checksum OK (sha256 {digest[:16]}…)")
        js, info = self._cm_paths()
        os.makedirs(self._cm_dir, exist_ok=True)
        tmp = js + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, js)
        with open(info, "w") as f:
            json.dump({"version": CODEMIRROR["version"],
                       "sha256": CODEMIRROR["sha256"],
                       "pushraker": __version__}, f)
        log.append(f"Written to {js}")

    async def _cm_follow(self) -> None:
        """After an upgrade: an installed CodeMirror that isn't the build
        this version expects is updated."""
        meta = self._cm_installed()
        if meta and meta.get("sha256") != CODEMIRROR["sha256"]:
            try:
                await self.eventloop.run_in_thread(self._cm_download_sync)
                logging.info("[pushraker] CodeMirror updated to %s",
                             CODEMIRROR["version"])
            except Exception as e:
                logging.warning("[pushraker] CodeMirror update: %s", e)

    async def _ep_codemirror(self, web_request: Any) -> Dict[str, Any]:
        """GET: whether CodeMirror is installed, its size, the printer's
        free space. POST action=install|update|remove."""
        args = dict(web_request.get_args())
        action = str(args.get("action") or "")
        log: List[str] = []
        if web_request.get_action() == "POST" or action:
            try:
                if action in ("install", "update"):
                    if action == "install" or not self._cm_status()[
                            "up_to_date"]:
                        await self.eventloop.run_in_thread(
                            self._cm_download_sync, log)
                    else:
                        log.append(f"CodeMirror {CODEMIRROR['version']} is "
                                   f"the build pushraker {__version__} "
                                   "expects: up to date")
                elif action == "remove":
                    shutil.rmtree(self._cm_dir, ignore_errors=True)
                    log.append(f"Removed {self._cm_dir}")
                else:
                    raise RuntimeError("Unknown action")
            except Exception as e:
                out = self._cm_status()
                out["error"] = str(e)
                out["log"] = log
                return out
        out = self._cm_status()
        out["log"] = log
        return out

    async def _ep_codemirror_js(self, web_request: Any) -> Dict[str, Any]:
        """The installed CodeMirror, for the page to load (None when it
        isn't installed)."""
        js, _info = self._cm_paths()
        if not self._cm_installed():
            return {"js": None}
        def read() -> str:
            with open(js, encoding="utf-8") as f:
                return f.read()
        return {"js": await self.eventloop.run_in_thread(read)}

    async def _ep_preview_image(self, web_request: Any) -> Dict[str, Any]:
        """The editor's image: what a notification would send (the
        sample print job's render, a snapshot from the camera, the spool
        picture of the sample), as a data: URL. None when there's
        nothing to show."""
        args = dict(web_request.get_args())
        key = str(args.get("key") or "")
        kind = str(args.get("image") or "none")
        path: Optional[str] = None
        tmp: Optional[str] = None
        if kind == "render":
            path = SAMPLE_RENDER
        elif kind == "camera":
            name = str(args.get("camera") or "")
            cams = self.env.cameras if self.env else {}
            url = (cams.get(name) or {}).get("snapshot") or \
                self.snapshot_url
            if not url:
                return {"image": None, "error": (
                    f"no camera named {name}" if name else "no camera set")}
            tmp, why = await self.eventloop.run_in_thread(
                self._snapshot_why, url)
            if tmp is None:
                logging.info("[pushraker] editor snapshot from %s: %s",
                             url, why)
                # The picture a notification would carry instead
                tmp = await self.eventloop.run_in_thread(
                    self._problem_picture, why)
                if tmp is None:
                    return {"image": None, "error": why}
            path = tmp
        elif kind == "graphic" and key in cfgmod.TEMPLATE:
            rows = self._sample_rows(key)
            if rows and str(args.get("remaining", "true")).lower() \
                    == "false":
                rows = self._no_amounts(rows)
            if rows:
                tmp = await self.eventloop.run_in_thread(
                    self._render_rows, rows)
                path = tmp
        if not path or not os.path.isfile(path):
            return {"image": None}
        try:
            with open(path, "rb") as f:
                data = base64.b64encode(f.read()).decode()
        finally:
            if tmp:
                shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
        return {"image": "data:image/jpeg;base64," + data}

    @staticmethod
    def _email_hint(why: str) -> List[str]:
        text = why or ""
        if "Unauthorized IP" in text or "Unauthorised IP" in text:
            return ["The mail server doesn't accept connections from this "
                    "network's IP address. On Brevo, allow it, or turn off "
                    "IP blocking, under Security > Authorised IPs."]
        if "535" in text or "534" in text or "authentication" in text.lower():
            return ["The mail server rejected the username or password. "
                    "Gmail needs an app password; Brevo needs an SMTP key "
                    "(not your account password)."]
        return []

    # ---- helpers -------------------------------------------------------

    @staticmethod
    def _option(config: ConfigHelper, key: str) -> Optional[str]:
        """An option as a template: the URLs refer to their tokens and
        passwords as {secrets.notifications.<name>}, kept in Moonraker's
        secrets file (never served or logged) by notifications-config.py."""
        if config.get(key, None) is None:
            return None
        try:
            return str(config.gettemplate(key).render()).strip()
        except Exception as e:
            raise config.error(f"[{config.get_name()}] {key}: {e}")


    def _spawn(self, coro: Awaitable) -> None:
        task = self.eventloop.create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logging.error("[pushraker] task failed: %s",
                              t.exception(), exc_info=t.exception())
        task.add_done_callback(_done)

    async def _query(self, objects: Dict[str, Any]) -> Dict[str, Any]:
        kapis: APIComp = self.server.lookup_component("klippy_apis")
        try:
            return await kapis.query_objects(objects, default={})
        except Exception as e:
            logging.error("[pushraker] state query failed: %s", e)
            return {}

    def _with_printer_fields(self, objects: Dict[str, Any]
                             ) -> Dict[str, Any]:
        """A subscription or query with the fields the printer's own
        adjust_status reads added."""
        out = dict(objects)
        for obj, fields in self.printer.status_fields.items():
            have = out.get(obj, [])
            if obj in out and have is None:
                continue            # already the whole object
            out[obj] = list(dict.fromkeys(list(have or []) + list(fields)))
        return out

    def _klippy_shutdown(self) -> bool:
        return compat.klippy_shutdown(self.server)

    def _live_fault(self, ps: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The fault in print_stats, unless it's the one a resume already
        put behind us (Klipper doesn't clear it on RESUME)."""
        ex = coded(ps)
        if ex is not None and fault_key(ex) == self._stale_fault:
            return None
        return ex

    def _fault_recent(self, key: FaultKey) -> bool:
        last = self._faults_sent.get(key)
        return last is not None and \
            time.monotonic() - last < self.repeat_interval

    def _mark_fault(self, key: FaultKey) -> None:
        self._faults_sent[key] = time.monotonic()
        self._last_fault_send = time.monotonic()

    def _fault_row(self) -> Optional[str]:
        """Where a fault that ended a print is reported."""
        if "error" in self.rows:
            return "error"
        if "cancelled" in self.rows:
            return "cancelled"
        return None

    def _fetch_snapshot_sync(self, quiet: bool = False,
                             url: Optional[str] = None) -> Optional[str]:
        url = url or self.snapshot_url
        if not url:
            return None
        data, why = self._picture(url)
        if data is None:
            if not quiet:
                logging.warning("[pushraker] no snapshot from %s: %s", url,
                                why)
            # No stand-in picture: the notification says why in its text
            return SnapshotProblem("", why)
        tmpdir = tempfile.mkdtemp(prefix="pushraker_")
        path = os.path.join(tmpdir, "snapshot.jpg")
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            logging.warning("[pushraker] snapshot not saved: %s", e)
            return None
        # A printer's own picture taken earlier (printers.Frame): how old
        taken = getattr(data, "taken", None)
        note = camera_age_line(
            time.time() - taken if taken is not None else None,
            getattr(self.printer, "frame_note", ""))
        return SnapshotPath(path, note) if note else path

    def _picture(self, url: str) -> Tuple[Optional[bytes], str]:
        """A JPEG from a camera: the printer's own ("printer:<name>",
        printers.Printer.snapshot) or an http(s) address. Blocking."""
        if url.startswith("printer:"):
            # _job_ended starts at -1e9: with no print ended since Moonraker
            # started, "since_end" is huge (the profile then goes by the
            # timelapse file's own time)
            ended = getattr(self, "_job_ended", None)
            ctx = {"state": self._status["print_stats"].get("state"),
                   "since_end": (time.monotonic() - ended)
                   if ended else None}
            try:
                return self.printer.snapshot(url[len("printer:"):], ctx)
            except Exception as e:
                return None, f"the printer's camera failed ({e})"
        return self._read_picture(url)

    @staticmethod
    def _read_picture(url: str) -> Tuple[Optional[bytes], str]:
        """A JPEG from a camera address: a snapshot, the first frame of an
        MJPEG stream (an address that streams), or a PNG or WebP picture
        converted. Or why there's none. http and https only."""
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        # Video streams need a decoder (ffmpeg) or a live connection
        kind = "RTSP" if scheme in ("rtsp", "rtsps") else \
            "WebRTC" if scheme.startswith(("webrtc", "ws")) else \
            "HLS" if parts.path.lower().endswith(".m3u8") else ""
        if kind:
            return None, f"Error: {kind} stream snapshots unsupported."
        if scheme not in ("http", "https"):
            return None, "only http and https camera addresses are read"
        deadline = time.monotonic() + SNAPSHOT_TOTAL
        try:
            with urllib.request.urlopen(url, timeout=SNAPSHOT_TIMEOUT) as resp:
                buf = b""
                while len(buf) <= SNAPSHOT_MAX:
                    if time.monotonic() > deadline:
                        return None, ("the camera took longer than "
                                      f"{SNAPSHOT_TOTAL:.0f} seconds")
                    # What has arrived (read() waits for all 64 kB)
                    chunk = resp.read1(65536) if hasattr(resp, "read1") \
                        else resp.read(65536)
                    if not chunk:
                        break
                    buf += chunk
                    start = buf.find(b"\xff\xd8")
                    if start >= 0:
                        end = jpeg_end(buf, start)
                        if end:
                            return buf[start:end], ""
        except Exception as e:
            return None, f"the camera didn't answer ({e})"
        if len(buf) > SNAPSHOT_MAX:
            return None, "no picture in the first 5 MB the camera sent"
        start = buf.find(b"\xff\xd8")
        if start >= 0:
            return buf[start:], ""
        try:
            import io
            from PIL import Image
            img = _opened(Image, io.BytesIO(buf)).convert("RGB")
            out = io.BytesIO()
            img.save(out, "JPEG", quality=90)
            return out.getvalue(), ""
        except Exception:
            head = buf[:40].decode("latin-1", "replace").strip()
            return None, ("the camera sent something that isn't a picture"
                          + (f" (it starts: {head!r})" if head else
                             " (nothing)"))

    @staticmethod
    def _problem_picture(why: str) -> Optional[str]:
        """In place of a camera picture that couldn't be read: a picture
        saying why, so the notification shows what went wrong."""
        if images is None:
            return None
        tmpdir = tempfile.mkdtemp(prefix="pushraker_")
        try:
            return images.problem("No camera picture", why,
                                  os.path.join(tmpdir, "snapshot.jpg"))
        except Exception as e:
            logging.warning("[pushraker] problem picture: %s", e)
            shutil.rmtree(tmpdir, ignore_errors=True)
            return None

    def _snapshot_why(self, url: str) -> Tuple[Optional[str], str]:
        """A snapshot for the editor, or why there's none."""
        data, why = self._picture(url)
        if data is None:
            return None, why
        tmpdir = tempfile.mkdtemp(prefix="pushraker_")
        path = os.path.join(tmpdir, "snapshot.jpg")
        with open(path, "wb") as f:
            f.write(data)
        return path, ""

    async def _fetch_snapshot(self, quiet: bool = False,
                              key: str = "") -> Optional[str]:
        """A snapshot from the notification's camera (`key`: its template)
        or the printer's."""
        return await self.eventloop.run_in_thread(
            self._fetch_snapshot_sync, quiet, self.snapshot_urls.get(key))

    async def _wait_for_snapshot(self, timeout: float,
                                 key: str = "") -> Optional[str]:
        """Snapshot, waiting up to `timeout` for the camera to come up."""
        deadline = time.monotonic() + timeout
        while True:
            last = time.monotonic() + PL_CAMERA_POLL >= deadline
            path = await self._fetch_snapshot(quiet=not last, key=key)
            if (path and not getattr(path, "why", "")) or last:
                return path
            await asyncio.sleep(PL_CAMERA_POLL)

    def _meta(self, filename: str, fm: Any = None) -> Dict[str, Any]:
        """Moonraker's metadata for a file, with what the file's own
        comments say where Moonraker has nothing (pushraker.gmeta: an
        older Moonraker doesn't know the Orca family of slicers). Read once
        per version of the file."""
        if fm is None:
            fm = self.server.lookup_component("file_manager")
        meta = fm.get_metadata_storage().get(filename, {}) or {}
        if not filename:
            return dict(meta)
        try:
            path = os.path.join(fm.get_directory("gcodes"), filename)
            st = os.stat(path)
        except Exception:
            return dict(meta)
        key = (path, st.st_size, st.st_mtime_ns)
        own = self._gmeta_cache.get(key)
        if own is None:
            own = gmeta.from_file(path)
            if len(self._gmeta_cache) > 50:
                self._gmeta_cache.clear()
            self._gmeta_cache[key] = own
        return gmeta.merged(meta, own)

    def _thumbnail(self, filename: str) -> Optional[str]:
        try:
            fm = self.server.lookup_component("file_manager")
            meta = self._meta(filename, fm)
            root = fm.get_directory("gcodes")
        except Exception as e:
            logging.warning("[pushraker] metadata lookup failed: %s",
                            e)
            return None
        thumbs = [t for t in meta.get("thumbnails") or []
                  if t.get("relative_path")]
        if thumbs:
            best = max(thumbs, key=lambda t: t.get("width", 0) or 0)
            rel = best["relative_path"]
            for path in (os.path.join(root, os.path.dirname(filename), rel),
                         os.path.join(root, rel)):
                if os.path.isfile(path):
                    return path
        # None from Moonraker (an older one doesn't know the Orca family of
        # slicers): the file's own thumbnail block
        return self._header_thumbnail(os.path.join(root, filename))

    def _header_thumbnail(self, gcode: str) -> Optional[str]:
        """The G-code file's own thumbnail (pushraker.thumbs), kept in
        <data>/pushraker/thumbs per file version (the newest 30)."""
        try:
            st = os.stat(gcode)
        except OSError:
            return None
        key = hashlib.sha1(f"{gcode}|{st.st_size}|{st.st_mtime_ns}"
                           .encode("utf-8")).hexdigest()[:16]
        for ext in (".png", ".jpg"):
            cached = os.path.join(self._thumb_dir, key + ext)
            if os.path.isfile(cached):
                return cached
        found = thumbs.extract(gcode)
        if found is None:
            return None
        data, ext = found
        try:
            os.makedirs(self._thumb_dir, exist_ok=True)
            path = os.path.join(self._thumb_dir, key + ext)
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
            kept = sorted((os.path.join(self._thumb_dir, n)
                           for n in os.listdir(self._thumb_dir)),
                          key=lambda p: os.path.getmtime(p), reverse=True)
            for old in kept[30:]:
                os.remove(old)
        except OSError as e:
            logging.warning("[pushraker] thumbnail: %s", e)
            return None
        return path

    async def _send(
        self, rid: str, title: str, body: str,
        filename: str = "", snapshot: Optional[str] = None,
        snapshot_ready: bool = False, delay: float = 0.,
        camera_wait: float = 0., event: Optional[Dict[str, Any]] = None,
        key: Optional[str] = None,
        sets: Optional[Dict[str, str]] = None,
        append: str = "",
    ) -> bool:
        """Send one notification to each of its destinations; images are
        optional and never block it.

        `delay` postpones the snapshot (e.g. until the head has moved away
        after a pause). Each channel sends one notification at a time, in
        the order they happened, so one that is retrying or delayed is not
        overtaken (e.g. resumed arriving before paused). `camera_wait`
        gives the camera that long to come up (e.g. right after boot).
        """
        row = self.rows.get(rid)
        if row is None:
            return False
        key = key or rid
        # event.time: this moment, even when the sending waits
        event = dict(event or {}, _at=time.time())
        await self._parity(key, title, body, event)
        image, dests = row
        # Take a place in each channel's queue now, before any waiting
        tickets = [self._reserve(d.channel, rid) for d in dests]
        try:
            if delay:
                await asyncio.sleep(delay)
            given = sets or {}
            built_title, built_body = title, body
            title, body, sets = await self._compose(key, title, body, event)
            # What the G-code itself added: at the end; what it set wins
            # over the template's
            if append:
                body = self._lines(body, append)
            sets = dict(sets, **given)
            # The status card (Discord, email): the text rendered again
            # with event.card, so it leaves out what the card shows; a
            # template can turn the card off ({% set card = false %})
            card, ctitle, cbody = None, title, body
            if rid not in NO_CARD_ROWS and \
                    any(self._takes_card(d) for d in dests) and \
                    self._card_on(key, sets):
                ctitle, cbody, csets = await self._compose(
                    key, built_title, built_body, dict(event, card=True))
                if append:
                    cbody = self._lines(cbody, append)
                if self._card_on(key, dict(csets, **given)):
                    card = await self._status_card(rid)
                if card is None:
                    ctitle, cbody = title, body
            topic = sets.get("topic") or self._template(key).get("topic") \
                or ""
            if sets.get("priority") or topic:
                dests = self._at_priority(rid, dests, sets.get("priority"),
                                          topic)
            # The image a template set (a spool picture only where the
            # notification draws one)
            if sets.get("image") and IMAGE_SET[sets["image"]] != "spool":
                image = IMAGE_SET[sets["image"]]
            if camera_wait and image == "snapshot" and not snapshot_ready:
                path = await self._wait_for_snapshot(camera_wait, key)
            else:
                path = await self._image(image, filename, snapshot,
                                         snapshot_ready, key)
            # A camera picture that was asked for and failed: sent all the
            # same, with the print's render if it has one, the text saying
            # why
            body = with_camera_error(body, path)
            cbody = with_camera_error(cbody, path)
            attach = path or None
            if getattr(path, "why", "") and filename:
                attach = self._thumbnail(filename)
            named = self._named_copy(attach, title, filename)
            report: List[Dict[str, Any]] = []
            try:
                results = self._outcomes(rid, dests, await asyncio.gather(*(
                    self._deliver(rid, d, t, [(ctitle, cbody, named)], report,
                                  card)
                    if card and self._takes_card(d) else
                    self._deliver(rid, d, t, [(title, body, named)], report)
                    for d, t in zip(dests, tickets)), return_exceptions=True))
                self._mark_sent(rid, event["_at"], all(results))
                self._console_report(report)
            finally:
                # Only the copy's own folder: never the original's (a
                # Moonraker thumbnail, the render cache)
                if named is not None and named not in (path, attach):
                    shutil.rmtree(os.path.dirname(named), ignore_errors=True)
                if path and image == "snapshot":
                    shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        finally:
            for t in tickets:
                await t.gate.done(t.ticket)
        return all(results)

    def _at_priority(self, rid: str, dests: List[Destination],
                     prio: Optional[str] = None,
                     topic: str = "") -> List[Destination]:
        """The push destinations of a row at the priority and topic a
        template or the editor set (email and the webhook have neither).
        A topic the service doesn't have is left out."""
        base = self.priority_urls.get(rid)
        url = None
        if prio:
            url = self.priority_urls.get(
                f"macro_{prio}" if rid.startswith("macro_")
                else f"{rid}@{prio}")
        url = url or base
        if not url:
            return dests
        if topic:
            moved = cfgmod.with_topic(url, topic)
            if moved is None:
                logging.info("[pushraker] %s: topic %r isn't one this "
                             "service takes; sent to the default", rid,
                             topic)
            else:
                url = moved
        if url == base:
            return dests
        ap = apprise.Apprise()
        if not ap.add(url):
            return dests
        for srv in ap:
            srv.socket_read_timeout = max(srv.socket_read_timeout,
                                          SEND_READ_TIMEOUT)
            srv.socket_connect_timeout = max(srv.socket_connect_timeout,
                                             SEND_CONNECT_TIMEOUT)
        return [Destination(d.channel, ap, d.email)
                if not d.email and d.channel != "webhook" else d
                for d in dests]

    @staticmethod
    def _outcomes(rid: str, dests: List[Destination],
                  results: List[Any]) -> List[bool]:
        """gather(return_exceptions=True) hands back exception objects,
        which are truthy: a delivery that crashed is logged and counts as
        failed, not sent."""
        out = []
        for d, r in zip(dests, results):
            if isinstance(r, BaseException):
                logging.error("[pushraker] %s (%s): send crashed: "
                              "%r", rid, d.channel, r, exc_info=r)
                out.append(False)
            else:
                out.append(bool(r))
        return out

    def _image_name(self, title: str, filename: str, ext: str) -> str:
        """File name for a notification's picture, so saved or exported
        images say what they were: time, printer, notification, file, e.g.
        2026-10-22_17-05-03_U1-martha_50pct_Benchy.jpg. Letters, digits,
        . _ - only (it is also the email's inline image reference)."""
        now = datetime.datetime.now(self._zone()) if self._zone() \
            else \
            datetime.datetime.now()
        # The notification as its title says it, without the emoji and the
        # printer's name ("⏳ U1-martha 50%" -> "50%")
        event = title.split(" ", 1)[1] if " " in title else title
        if event.startswith(self.name + " "):
            event = event[len(self.name) + 1:]
        event = event.replace("%", "pct")

        def clean(text: str, cap: int) -> str:
            text = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
            return text[:cap].rstrip("-.")
        parts = [now.strftime("%Y-%m-%d_%H-%M-%S"), clean(self.name, 32),
                 clean(event, 48), clean(shown(filename), 64)]
        return "_".join(p for p in parts if p) + ext

    def _named_copy(
        self, path: Optional[str], title: str, filename: str = ""
    ) -> Optional[str]:
        """A copy of the picture under its descriptive name, in its own
        temporary folder (the original may be a Moonraker thumbnail, or
        shared with another notification). The original on failure."""
        if path is None:
            return None
        try:
            name = self._image_name(title, filename or self._job_filename,
                                    os.path.splitext(path)[1] or ".jpg")
            tmpdir = tempfile.mkdtemp(prefix="pushraker_")
            dest = os.path.join(tmpdir, name)
            shutil.copyfile(path, dest)
            return dest
        except Exception as e:
            logging.warning("[pushraker] image name: %s", e)
            return path

    def _reserve(self, channel: str, rid: str) -> Ticket:
        """Place in a channel's send order, taken when the notification
        happens."""
        gate = self._gates.setdefault(channel, ChannelGate())
        return Ticket(gate, gate.ticket(rid in URGENT_ROWS), time.monotonic())

    def _prepare(
        self, rid: str, dest: Destination, title: str, body: str,
        path: Optional[str], card: Optional[Dict[str, Any]] = None
    ) -> Tuple[str, str, Dict[str, str]]:
        """Title, text and (email) headers for one destination: the same for
        every kind of notification. Email: HTML card and thread headers;
        Telegram: escaped HTML and named links; Discord: escaped Markdown and
        links."""
        if dest.email:
            return self._email_prepare(rid, title, body, path, card)
        body = self._fit_body(dest.channel, body)
        if dest.channel == "telegram":
            title, body = self._telegram_prepare(rid, title, body)
        elif dest.channel == "gotify":
            body = self._gotify_markdown(body.strip() or title)
            links = " · ".join(f"[{self._md_escape(t)}]({u})"
                               for t, u in self._links(rid))
            if links:
                body += "\n\n" + links
        elif dest.channel == "discord" and discord is not None:
            body = discord.escape(body.strip() or title)
            links = " · ".join(discord.link(t, u) for t, u in self._links(rid))
            if links:
                body += "\n\n" + links
        return title, body, {}

    def _fit_body(self, channel: str, body: str) -> str:
        """Cut a body (with its data) to the service's limit, leaving room
        for the links some services get in the text."""
        limit = BODY_LIMITS.get(channel)
        if limit is None or self._fits(channel, body):
            return body
        chars, n = limit
        room = max(64, n - 200)
        if chars:
            return body[:room - 1].rstrip() + "…"
        return body.encode()[:room - 3].decode("utf-8", "ignore").rstrip() + "…"

    @staticmethod
    def _md_escape(text: str) -> str:
        return re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", text)

    def _gotify_markdown(self, text: str) -> str:
        """Gotify shows Markdown: escape it, and keep line breaks (a single
        newline is a space in Markdown)."""
        return "\n\n".join(
            "  \n".join(self._md_escape(line) for line in para.split("\n"))
            for para in text.split("\n\n"))

    def _email_prepare(
        self, rid: str, title: str, body: str, path: Optional[str] = None,
        card: Optional[Dict[str, Any]] = None
    ) -> Tuple[str, str, Dict[str, str]]:
        """Emails about one print go in one thread: the same subject
        (printer and file name; the notification's title moves into the
        email) and References to the same thread id. Others keep their
        title as subject. Sent as an HTML card (email_html)
        with the image inline. The headers are set right before each attempt
        (the channel sends one at a time)."""
        thread = self._thread_for(rid)
        headers: Dict[str, str] = {}
        # Gmail hides text a thread already showed ("•••"), so a repeated
        # notification (same fault twice) would look empty: the time at the
        # top and bottom keeps every email distinct.
        now = datetime.datetime.now(self._zone()) if self._zone() \
            else \
            datetime.datetime.now()
        subject = title
        if thread is not None:
            subject = f"{self.name}: {shown(thread['file'])}"
            ref = f"<{thread['id']}@push-notifications.u1>"
            headers = {"In-Reply-To": ref, "References": ref}
        text = body.strip() or title
        if card and card.get("file"):
            # The card shows the file: not in the text as well
            names = {str(card["file"]), str(card["file"]).rsplit("/", 1)[-1]}
            text = "\n".join(ln for ln in text.split("\n")
                             if ln.strip() not in names).strip("\n") or title
        if email_html is not None:
            page = email_html.render(
                title, text, self._links(rid), NOTIFY_TYPES.get(rid, "info"),
                os.path.basename(path) if path else None, now, self.name,
                card=card)
            return subject, page, headers
        body = self._lines(text, "", *(f"{t}: {u}" for t, u in
                                       self._links(rid)))
        if thread is not None:
            body = self._lines(f"{title} · {now:%H:%M}", "", body, "",
                               f"Sent {now:%Y-%m-%d %H:%M:%S}")
        return subject, body, headers

    def _thread_for(self, rid: str) -> Optional[Dict[str, str]]:
        self._low_load()          # restores the thread after a restart
        th = self._thread
        if th is None:
            return None
        if rid in THREAD_ROWS:
            return th
        if rid == "power_loss":
            return th if self._pl_file and \
                self._pl_file == os.path.basename(th["file"]) else None
        # Faults: while printing, or right as the print ended
        if self._job_active or (
                time.monotonic() - self._job_ended < THREAD_FAULT_WINDOW):
            return th
        return None

    def _thread_start(self, filename: str, recovered: bool) -> None:
        self._low_load()
        if recovered and self._thread and self._thread["file"] == filename:
            return              # power-loss recovery: same thread
        self._thread = {"id": f"{int(time.time())}.{os.getpid()}."
                              f"{abs(hash(filename)) % 100000}",
                        "file": filename}
        self._low_save()

    def _telegram_prepare(
        self, rid: str, title: str, body: str
    ) -> Tuple[str, str]:
        """Telegram is sent as HTML: the text is escaped, and the links
        are added as named links. Apprise joins blank lines in HTML, so a
        blank line is kept as a line with a space."""
        def esc(t: str) -> str:
            return html.escape(t, quote=False)
        text = esc(body.strip() or title)
        links = " · ".join(f'<a href="{html.escape(u)}">{esc(t)}</a>'
                           for t, u in self._links(rid))
        if links:
            text += "\n\n" + links
        return esc(title), text.replace("\n\n", "\n \n")

    def _links(self, rid: str) -> List[Tuple[str, str]]:
        """(name, url) of the links added to emails and Telegram."""
        out = []
        if self.web_ui_url:
            out.append(("Web UI", self.web_ui_url))
        if self.camera_url:
            out.append(("Live Camera", self.camera_url))
        if rid in FAULT_ROWS and self.error_index_url:
            out.append(("Error Index", self.error_index_url))
        return out

    async def _image(
        self, image: str, filename: str, snapshot: Optional[str],
        snapshot_ready: bool, key: str = ""
    ) -> Optional[str]:
        if image == "snapshot":
            return snapshot if snapshot_ready else \
                await self._fetch_snapshot(key=key)
        if image == "render" and filename:
            return self._thumbnail(filename)
        return None

    async def _wait_network(self, rid: str, title: str = "") -> None:
        if has_network():
            return
        logging.info("[pushraker] %s: no network, waiting up to "
                     "%ds", rid, NETWORK_WAIT)
        if title:
            self._console_join(("wait", title), "")
        deadline = time.monotonic() + NETWORK_WAIT
        while time.monotonic() < deadline:
            await asyncio.sleep(NETWORK_POLL)
            if has_network():
                logging.info("[pushraker] %s: network is up", rid)
                return
        logging.warning("[pushraker] %s: still no network, "
                        "trying anyway", rid)

    async def _deliver(
        self, rid: str, dest: Destination, t: Ticket,
        msgs: List[Tuple[str, str, Optional[str]]],
        report: Optional[List[Dict[str, Any]]] = None,
        card: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send one or more messages (title, text, image) to one
        destination, in its channel's turn. Doesn't remove the images
        (shared by destinations). Each outcome goes in `report`, for the
        console. `card`: the status card (Discord, email)."""
        ok = True
        # Email draws the card into its page; Discord adds it to the embed
        # (held for discord.py while Apprise sends)
        email_card = card if dest.email else None
        card = card if not dest.email and dest.channel == "discord" \
            and discord is not None else None
        for shown_title, body, path in msgs:
            title, body, headers = self._prepare(rid, dest, shown_title,
                                                 body, path, email_card)
            result: Dict[str, Any] = dict(title=shown_title,
                                          channel=dest.channel)
            if card:
                discord.hold_card(title, card)
            try:
                ok = await self._attempts(rid, dest, t, title, body, headers,
                                          path, result) and ok
            except Exception as e:
                # Reported on the console as a failure too (the caller
                # logs it with its traceback)
                result.update(ok=False, cause=f"error: {type(e).__name__}",
                              attempts=result.get("attempts")
                              or 1 + len(SEND_RETRY_DELAYS))
                if report is not None:
                    report.append(result)
                raise
            finally:
                if card:
                    discord.drop_card(title, card)
            if report is not None:
                report.append(result)
        return ok

    @staticmethod
    def _takes_card(dest: Destination) -> bool:
        """Discord and email show the status card; the others have no
        room for it."""
        return bool(dest.email) or dest.channel == "discord"

    def _card_on(self, key: str, sets: Dict[str, str]) -> bool:
        """The status card for this notification: its setting (on unless
        turned off), or what its template set."""
        if sets.get("card") in ("true", "false"):
            return sets["card"] == "true"
        return bool(self._template(key).get("card", True))

    async def _status_card(self, rid: str) -> Optional[Dict[str, Any]]:
        """The printer's state for the status card (Discord:
        discord.card_embed; email: email_html); None when it can't be
        read. A notification that means a state Klipper may not show yet
        (complete, cancelled, paused, an error) sets it."""
        try:
            ps = self._status["print_stats"]
            state = CARD_ROW_STATE.get(rid) or str(ps.get("state") or "")
            ext = str(self._status["toolhead"].get("extruder")
                      or "extruder")
            got = await self._query({ext: ["temperature", "target"],
                                     "heater_bed": ["temperature",
                                                    "target"]})
            card: Dict[str, Any] = {"state": state, "name": self.name}
            # Several toolheads: the one in use, by name
            m = RX_EXTRUDER.fullmatch(ext)
            if m and len(list(self.printer.extruders)) > 1:
                card["extruder_label"] = self._toolhead(int(m.group(1) or 0))
            for key, obj in (("extruder", ext), ("bed", "heater_bed")):
                h = got.get(obj) or {}
                if h.get("temperature") is not None:
                    card[key] = (float(h["temperature"]),
                                 float(h.get("target") or 0.))
            filename = self._job_filename or str(ps.get("filename") or "")
            if not filename:
                return card
            card["file"] = shown(filename)
            if state in ("printing", "paused"):
                pd = float(ps.get("print_duration") or 0.)
                card["progress"] = self._progress()
                card["print_time"] = format_duration(pd)
                left = self._left_seconds(self._time_method())
                if left is not None:
                    card["eta"] = time.time() + max(0., left)
                    # Email: the clock time in the printer's time zone
                    # (Discord shows each reader's own)
                    card["eta_text"] = self._clock(max(0., left))
                info = ps.get("info") or {}
                card["layer"] = info.get("current_layer")
                card["layers"] = info.get("total_layer")
            total = float(ps.get("total_duration") or 0.)
            if total:
                card["total_time"] = format_duration(total)
            return card
        except Exception as e:
            logging.warning("[pushraker] status card: %s", e)
            return None

    # -- console --

    def _console(self, line: str) -> None:
        # The console setting: every line, only the failures ("!!"), or
        # none
        mode = getattr(self, "console_mode", "all")
        if mode == "none" or (mode == "failures"
                              and not line.startswith("!!")):
            return
        # pushraker's own line: not a console message to evaluate custom
        # notifications at (one sent at every line would answer itself)
        self._own_lines.append(line)
        try:
            self.server.send_event("server:gcode_response", line)
        except Exception as e:
            logging.debug("[pushraker] console: %s", e)

    @staticmethod
    def _services(channels: List[str]) -> str:
        seen = sorted(set(channels), key=lambda c: CHANNEL_ORDER.index(c)
                      if c in CHANNEL_ORDER else len(CHANNEL_ORDER))
        return ", ".join(CHANNEL_NAMES.get(c, c) for c in seen)

    def _console_join(self, key: Tuple[Any, ...], channel: str) -> None:
        """A line that others like it (same notification, cause, attempt)
        may join for CONSOLE_GROUP seconds before it's printed."""
        first = key not in self._console_pending
        self._console_pending.setdefault(key, []).append(channel)
        if first:
            self._spawn(self._console_flush(key))

    async def _console_flush(self, key: Tuple[Any, ...]) -> None:
        await asyncio.sleep(CONSOLE_GROUP)
        channels = self._console_pending.pop(key, [])
        if key[0] == "wait":
            self._console(f"Waiting up to {NETWORK_WAIT / 60:.0f} minutes "
                          f"for network to return, to send notification "
                          f"\"{key[1]}\"")
            return
        _kind, title, cause, attempt, attempts, retry = key
        self._console(f"!! Failed to send notification \"{title}\" to "
                      f"{self._services(channels)} ({cause}), attempt "
                      f"{attempt}/{attempts}, will retry in {retry} seconds")

    def _console_report(self, report: List[Dict[str, Any]]) -> None:
        """After a notification's sends: what went where, then what
        failed for good (one line per cause)."""
        titles: List[str] = []
        for r in report:
            if r["title"] not in titles:
                titles.append(r["title"])
        for title in titles:
            mine = [r for r in report if r["title"] == title]
            sent = [r for r in mine if r.get("ok")]
            if sent:
                pic = [r["channel"] for r in sent if r.get("picture")]
                text = [r["channel"] for r in sent if not r.get("picture")]
                parts = []
                if pic:
                    parts.append(f"{self._services(pic)}, with picture")
                if text:
                    parts.append(self._services(text))
                self._console(f"Sent notification \"{title}\" to "
                              + ", and to ".join(parts))
            causes: Dict[Tuple[str, int], List[str]] = {}
            for r in mine:
                if not r.get("ok") and r.get("attempts"):
                    causes.setdefault((r.get("cause") or "failed",
                                       r["attempts"]), []).append(r["channel"])
            for (cause, n), channels in causes.items():
                self._console(f"!! Failed to send notification \"{title}\" "
                              f"to {self._services(channels)} ({cause}), "
                              f"attempt {n}/{n}")

    def _expired(self, rid: str, t: Ticket) -> bool:
        return rid in EXPIRING_ROWS and \
            time.monotonic() - t.created > STATUS_EXPIRY

    async def _attempts(
        self, rid: str, dest: Destination, t: Ticket, title: str, body: str,
        headers: Dict[str, str], path: Optional[str],
        result: Optional[Dict[str, Any]] = None
    ) -> bool:
        """One message with retries. The channel is busy only during an
        attempt, but this notification's ticket keeps the channel's later
        (non-fault) notifications waiting until it is sent or given up,
        so they arrive in order; a fault can go ahead between attempts."""
        what = f"{rid} ({dest.channel})"
        ap = dest.ap
        body = body.strip() or title
        if dest.channel == "gotify":
            path = None         # Gotify messages can't carry attachments
        ok = False
        attempts = 1 + len(SEND_RETRY_DELAYS)
        kind = NOTIFY_TYPES.get(rid, "info")
        result = {} if result is None else result
        shown_title = result.get("title", title)
        pictured = False
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(SEND_RETRY_DELAYS[attempt - 1])
            await self._wait_network(what, shown_title)
            await t.gate.acquire(t.ticket)
            try:
                if self._expired(rid, t):
                    self._skip(what, "too old (sent more than %d min after "
                               "it happened)" % (STATUS_EXPIRY // 60))
                    return False
                gap = SEND_GAP.get(dest.channel, 0.)
                if gap:
                    # Holding the channel: the next one waits behind this
                    wait = t.gate.last_sent + gap - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                if dest.email:
                    # Thread headers for email only: a webhook's own
                    # +Header parameters would be wiped
                    for srv in ap:
                        if hasattr(srv, "headers"):
                            srv.headers = dict(headers)
                # Each attempt waits for the server's answer before the next
                # is scheduled. The last one is text only, in case the image
                # is what the server rejects (e.g. no attachments allowed).
                self.apprise_log.take(dest.channel)
                if attempt < attempts - 1 or path is None:
                    pictured = path is not None
                    ok = await ap.async_notify(
                        body=body, title=title, attach=path, notify_type=kind)
                else:
                    pictured = False
                    if email_html is not None and email_html.is_page(body):
                        last = email_html.without_image(body)
                    else:
                        last = body + "\n(image could not be attached)"
                    ok = await ap.async_notify(
                        body=last, title=title, notify_type=kind)
            finally:
                t.gate.last_sent = time.monotonic()
                await t.gate.release(t.ticket)
            if ok:
                break
            cause = short_cause(self.apprise_log.take(dest.channel))
            result.update(cause=cause, attempts=attempts)
            if attempt < attempts - 1:
                self._console_join(
                    ("fail", shown_title, cause, attempt + 1, attempts,
                     SEND_RETRY_DELAYS[attempt]), dest.channel)
                logging.warning(
                    "[pushraker] %s: attempt %d failed, "
                    "retrying in %ds%s", what, attempt + 1,
                    SEND_RETRY_DELAYS[attempt],
                    " without the image"
                    if attempt == attempts - 2 and path is not None
                    else "")
        result.update(ok=bool(ok), picture=bool(ok) and pictured)
        if ok:
            logging.info("[pushraker] %s: sent", what)
        else:
            logging.error("[pushraker] %s: send failed after %d "
                          "attempts", what, attempts)
        return bool(ok)

    @staticmethod
    def _skip(what: str, why: str) -> None:
        logging.info("[pushraker] %s: not sent, %s", what, why)

    def _clock(self, seconds_from_now: float) -> str:
        tz = self._zone()
        if tz is None:
            return ""
        now = datetime.datetime.now(tz)
        at = now + datetime.timedelta(seconds=seconds_from_now)
        days = (at.date() - now.date()).days
        return at.strftime("%H:%M") if days == 0 else \
            f"+{days}d {at.strftime('%H:%M')}"

    # ---- time left -------------------------------------------------------

    def _time_method(self) -> str:
        """The method in use: the setting, else the printer's default."""
        m = {"first_layer": "slicer_first_layer"}.get(
            self.time_left_method, self.time_left_method)
        return m if m in self._time_methods() else self.printer.time_default

    def _time_methods(self) -> Dict[str, Tuple[str, str]]:
        """id -> (label, help), the generic ones and the printer's own."""
        out = dict(TIME_METHODS)
        out.update(self.printer.time_methods)
        return out

    def _left_seconds(self, method: str) -> Optional[float]:
        """Seconds of printing left by one method, None when it can't be
        computed now (no estimate, nothing printed yet, done).

        slicer       the slicer's estimate minus the print time so far
        first_layer  the same, counting from when layer 1 began (the
                     pre-print routine isn't in the slicer's estimate)
        file         print time so far / file progress, minus print time
                     (Fluidd's and Mainsail's "file" estimate)
        filament     the same by filament used / filament total
        blend        KlipperScreen's "auto": the slicer (from the first
                     layer) until 30 % of the file, then a weighted mix of
                     slicer, filament and file, leaning on file as the
                     print goes on
        m73          the slicer's own M73 R markers in the file, at the
                     current position (interpolated); blend without them
        The harness may add methods (Printer.time_methods / left_seconds).
        """
        ps = self._status["print_stats"]
        pd = float(ps.get("print_duration") or 0.)
        p = self._progress()
        if p >= 1.:
            return None
        est = self._estimated_time(self._job_filename)
        pd1 = pd - (self._layer1_pd or 0.)     # print time since layer 1
        if method == "slicer":
            return est - pd if est > 0 else None
        if method == "slicer_first_layer":
            return est - pd1 if est > 0 else None
        if method == "file":
            return pd / p - pd if pd > 0 and p > 0 else None
        if method == "filament":
            used = float(ps.get("filament_used") or 0.)
            total = self._filament_total(self._job_filename)
            return pd / (used / total) - pd \
                if pd > 0 and total > 0 and 0 < used < total else None
        if method == "m73":
            left = self._m73_left()
            return left if left is not None else self._left_seconds("blend")
        if method == "blend":
            if est > 0 and p <= BLEND_ABOVE:
                left = est - pd1
                # Already past the slicer's estimate: the pace is all
                # there is
                return left if left > 0 or not (pd > 0 and p > 0) \
                    else pd / p - pd
            total_file = pd / p if pd > 0 and p > 0 else 0.
            used = float(ps.get("filament_used") or 0.)
            ftot = self._filament_total(self._job_filename)
            total_fil = pd / (used / ftot) if pd > 0 and ftot > 0 and \
                0 < used < ftot else 0.
            if not total_file:
                return est - pd1 if est > 0 else None
            # The slicer's total, placed on the first-layer clock
            slicer_total = est + (self._layer1_pd or 0.)
            w_s = 1. + BLEND_ABOVE - p if est > 0 and pd < slicer_total \
                else 0.
            w_f = min(p - BLEND_ABOVE, 0.33) if total_fil and pd < total_fil \
                else 0.
            w_p = p - BLEND_ABOVE
            total = (slicer_total * w_s + total_fil * w_f + total_file * w_p) \
                / (w_s + w_f + w_p)
            return total - pd
        try:
            return self.printer.left_seconds(method, {
                "estimated": est, "print_duration": pd, "progress": p,
                "sd_progress": float(
                    self._status["virtual_sdcard"].get("progress") or 0.),
                "layer1_pd": self._layer1_pd})
        except Exception as e:
            logging.warning("[pushraker] time left (%s): %s", method, e)
            return None

    def _m73_left(self) -> Optional[float]:
        """Minutes-left markers around the current file position, read as
        seconds (interpolated between the marker before and after)."""
        marks = self._job_m73
        pos = self._status["virtual_sdcard"].get("file_position")
        if not marks or pos is None:
            return None
        pos = int(pos)
        before = None
        for off, mins in marks:
            if off <= pos:
                before = (off, mins)
            else:
                if before is None:
                    return mins * 60.
                frac = (pos - before[0]) / max(1, off - before[0])
                return (before[1] + (mins - before[1]) * frac) * 60.
        return before[1] * 60. if before else None

    def _filament_total(self, filename: str) -> float:
        try:
            fm = self.server.lookup_component("file_manager")
            meta = self._meta(filename, fm)
            return float(meta.get("filament_total") or 0.)
        except Exception:
            return 0.

    def _time_left(self, method: Optional[str] = None) -> str:
        """"~41m left, ETA 21:52" by the method in use (or `method`); ""
        when nothing can be said yet."""
        left = self._left_seconds(method or self._time_method())
        if left is None:
            return ""
        left = max(0., left)
        clock = self._clock(left)
        # "~": time left is an estimate (the slicer estimate is labelled)
        return f"~{format_duration(left)} left" + (f", ETA {clock}" if clock
                                                   else "")

    def _estimated_time(self, filename: str) -> float:
        try:
            fm = self.server.lookup_component("file_manager")
            meta = self._meta(filename, fm)
            return float(meta.get("estimated_time") or 0.)
        except Exception:
            return 0.

    def _slicer_estimate(self, filename: str) -> str:
        est = self._estimated_time(filename)
        if est <= 0.:
            return ""
        # Before printing begins the ETA allows for the printer's usual
        # preparation, and says "~" (job.time.prep)
        prep = self._prep_left(float(
            self._status["print_stats"].get("print_duration") or 0.))
        clock = self._clock(est + prep)
        return f"Estimated print time {format_duration(est)}" + (
            f", ETA {'~' if prep else ''}{clock}" if clock else "")

    def _custom(self, rid: str) -> Optional[Dict[str, Any]]:
        """A custom notification's settings, by the component's name for
        it (custom_<name>)."""
        for c in (self.settings or {}).get("custom") or []:
            if cfgmod.custom_rid(c["name"]) == rid:
                return c
        return None

    def _template(self, key: str) -> Dict[str, Any]:
        """A notification's template as set (its edits over the
        default)."""
        if key.startswith("custom_"):
            return dict(self._custom(key) or {})
        if key not in cfgmod.TEMPLATE:
            return {}
        return cfgmod.template(self.settings or {}, key)

    async def _compose(self, key: str, title: str, body: str,
                       event: Optional[Dict[str, Any]]
                       ) -> Tuple[str, str, Dict[str, str]]:
        """The notification's title and text from its template. An edited
        template that fails sends the default's text, with what went
        wrong; the default failing (it shouldn't) sends what was built
        here."""
        tpl = self._template(key)
        if not tpl:
            return title, body, {}
        d = dflt.default(key)
        try:
            ctx = await self._template_context(
                [tpl["title"], tpl["contents"]], False, event)
            return await self._render_pair(tpl["title"], tpl["contents"],
                                           ctx)
        except jj.TemplateError as e:
            edited = d is None or (tpl["title"], tpl["contents"]) != d
            logging.warning("[pushraker] %s template: %s", key, e)
            if not edited:
                return title, body, {}
            if d is None:       # a custom notification: no default
                return title, self._lines(
                    body, f"⚠️ Template error: {e}"), {}
            try:
                ctx = await self._template_context(list(d), False, event)
                t, c, sets = await self._render_pair(d[0], d[1], ctx)
                return t, self._lines(c, f"⚠️ Template error (sent the default): {e}"), \
                    sets
            except jj.TemplateError:
                return title, self._lines(
                    body, f"⚠️ Template error (sent the default): {e}"), {}

    async def _parity(self, key: str, title: str, body: str,
                      event: Optional[Dict[str, Any]]) -> None:
        """Moving to templates: with PUSHRAKER_PARITY set (the tests), the
        notification's default template must give what was built here."""
        if not os.environ.get("PUSHRAKER_PARITY") or \
                key.startswith(("_", "custom_")):
            return
        d = dflt.default(key)
        if d is None:
            PARITY_LOG.append((key, "missing", "", ""))
            return
        try:
            ctx = await self._template_context(list(d), False, event)
            got = (await self._render_pair(d[0], d[1], ctx))[:2]
        except Exception as e:
            PARITY_LOG.append((key, "error", f"{title}\n{body}", str(e)))
            return
        want = (title, body)
        PARITY_LOG.append((key, "ok" if got == want else "differs",
                           "\n".join(want), "\n".join(got)))

    @staticmethod
    def _lines(*parts: str) -> str:
        return "\n".join(p for p in parts if p)

    def _title(self, key: str, **kw: Any) -> str:
        return TITLES[key].format(name=self.name, **kw)

    # ---- job events ----------------------------------------------------

    async def _on_job_event(
        self, job_event: JobEvent, prev_stats: Dict[str, Any],
        new_stats: Dict[str, Any]
    ) -> None:
        ps = new_stats
        filename = ps.get("filename") or ""
        ex = self._live_fault(ps)
        if job_event == JobEvent.STARTED:
            self._stale_fault = None
            self._job_gen += 1
            gen, job = self._job_gen, self._job_number + 1
            progress = await self._start_job(filename)
            if gen != self._job_gen:
                # It ended while being seeded (another may have started
                # since: that one goes on)
                if job == self._job_number:
                    self._job_active = False
                return
            # Snapmaker resumes a power-loss print as a new job, part-way
            # into the file with its print time kept. A small file's start
            # G-code alone is past 1 %, so the print time decides there.
            recovered = bool(self.printer.power_loss_env_paths) and \
                progress >= RECOVERY_MIN_PROGRESS and (
                    float(ps.get("print_duration") or 0.) > RECOVERY_MIN_TIME
                    or progress >= RECOVERY_SURE_PROGRESS)
            self._thread_start(filename, recovered)
            self._preprint_seed(recovered)
            if recovered:
                # Snapmaker resumes a power-loss print as a new job
                self._spawn(self._send(
                    "resumed", self._title("recovered"),
                    self._lines(shown(filename), self._time_left()),
                    event={"recovered": True}))
            else:
                self._spawn(self._send(
                    "started", self._title("started"),
                    self._lines(shown(filename),
                                self._slicer_estimate(filename),
                                self._queue_line(filename, starting=True),
                                self._pauses_line(),
                                self._preprint_line()),
                    filename=filename))
            # After the started notification has taken its place in the
            # queues, so filament warnings always arrive after it
            self._start_filament_watch(filename, progress, check_start=True)
        elif job_event == JobEvent.PAUSED:
            self._spawn(self._note_pause())
            if ex is not None and "error" in self.rows and \
                    self._refill_expected(ex):
                self._mark_fault(fault_key(ex))
                self._spawn(self._runout_hold(filename, ex))
            elif ex is not None and "error" in self.rows:
                self._mark_fault(fault_key(ex))
                self._spawn(self._send(
                    "error", self._title("error", kind="paused"),
                    f"{shown(filename)}\n{describe(ex)}",
                    delay=PAUSE_SNAPSHOT_DELAY,
                    event={"kind": "paused", "file": shown(filename),
                           "fault": fault_event(ex)}))
            elif "paused" in self.rows and self._job_pauses:
                self._spawn(self._file_pause_alert(filename))
            else:
                self._spawn(self._unplanned_pause(filename))
        elif job_event == JobEvent.RESUMED:
            self._pause_now = None
            self._driver_hot_sent = False   # a hot driver may warn again
            self._resumes += 1
            if ex is not None:
                self._stale_fault = fault_key(ex)
            self._status["print_stats"].update(
                {k: ps[k] for k in ("print_duration",) if k in ps})
            self._spawn(self._send(
                "resumed", self._title("resumed"),
                self._lines(shown(filename), self._time_left()),
                event={"recovered": False}))
        elif job_event == JobEvent.ERROR:
            # A Klipper shutdown ends the job with an error too: that goes
            # to the shutdown row (the exception handler would otherwise
            # find it already reported here)
            shutdown = self._klippy_shutdown()
            rid = "shutdown" if shutdown else "error"
            if self._job_done_sent or \
                    (ex is not None and self._fault_recent(fault_key(ex))):
                self._skip(rid, "already reported")
            elif rid in self.rows:
                event: Dict[str, Any] = {"kind": "error",
                                         "file": shown(filename)}
                if ex is not None:
                    self._mark_fault(fault_key(ex))
                    detail = f"{describe(ex)}"
                    event["fault"] = fault_event(ex)
                else:
                    detail = ps.get("message") or "Print failed"
                    event["message"] = detail
                if shutdown:
                    self._last_fault_send = time.monotonic()
                self._spawn(self._send(
                    rid, self._title("shutdown") if shutdown
                    else self._title("error", kind="error"),
                    f"{shown(filename)}\n{detail}", event=event))
        elif job_event in (JobEvent.COMPLETE, JobEvent.CANCELLED):
            if self._job_done_sent:
                self._skip(str(job_event), "already reported by the print hook")
            else:
                # The print hooks did not report it (e.g. no PRINT_END)
                logging.info("[pushraker] %s: no print hook "
                             "report, sending from the job event", job_event)
                self._spawn(self._report_end(
                    "complete" if job_event == JobEvent.COMPLETE
                    else "cancelled", ps))
        if job_event.finished:
            self._pause_now = None
            self._job_active = False
            self._job_ended = time.monotonic()
            self._job_gen += 1
            # Any end of a print: Bed cooled starts waiting
            self._spawn(self._watch_bed(
                "complete" if job_event == JobEvent.COMPLETE
                else "error" if job_event == JobEvent.ERROR
                else "cancelled", ps.get("filename") or ""))
            self._filament_job += 1

    async def _search_job_file(self, filename: str) -> None:
        """What only the whole file says: the slicer's time-left markers and
        the pauses in it. Not read with every notification off: nothing
        would use it, and a large file takes a small printer a while."""
        self._job_m73, self._job_pauses = [], []
        self._pauses_seen, self._upcoming_sent = set(), set()
        self._job_searched = bool(self.rows)
        if not self._job_searched:
            return
        job = self._job_number
        layer = int((self._status["print_stats"].get("info") or {})
                    .get("current_layer") or 0)
        m73 = await self.eventloop.run_in_thread(self._scan_m73, filename)
        pauses = await self.eventloop.run_in_thread(
            self._scan_pauses, filename)
        if job != self._job_number:
            return                      # another job began meanwhile
        self._job_m73, self._job_pauses = m73, pauses
        # Upcoming pause: a job joined part-way (Moonraker restarted) has
        # already had the ones it is past or inside the window of
        self._upcoming_sent = {
            i for i, p in enumerate(pauses)
            if p["layer"] and layer >= 1
            and layer >= p["layer"] - self.upcoming_layers}

    async def _start_job(self, filename: str, query: bool = True) -> float:
        """Reset per-job state. Progress already made (power-loss resume,
        Moonraker restart) is treated as already notified. The job is only
        marked active once seeded, so status updates arriving meanwhile
        can't report old progress."""
        self._job_active = False
        self._job_done_sent = False
        self._job_number += 1
        job = self._job_number
        self._pause_now = None
        if query:
            state = await self._query(self._with_printer_fields(
                {"print_stats": ["info"], "virtual_sdcard": ["file_position"],
                 **({"print_task_config": PREPRINT_FIELDS}
                    if self.printer.preprint_calibrations else {})}))
            for obj in self._status:
                self._status[obj].update(state.get(obj) or {})
            self.printer.adjust_status(state, self._status)
        # The file's own metadata, where Moonraker has none, read in a thread
        # (a fraction of a second on a slow printer), then cached
        try:
            await self.eventloop.run_in_thread(self._meta, filename)
        except Exception as e:
            logging.warning("[pushraker] file metadata: %s", e)
        if job != self._job_number:
            return self._progress()     # another job began meanwhile
        self._gcode_bytes = self._get_gcode_bytes(filename)
        self._job_filename = filename
        layer = ((self._status["print_stats"].get("info") or {})
                 .get("current_layer") or 0)
        self._first_layer_sent = int(layer) > self.layers_complete
        self._layer_started_sent = int(layer) >= 1
        self._driver_hot_sent = False
        # Chamber: a job joined past its first layer has no wait to report
        self._ch = {"phase": "done" if int(layer) >= 1 else "none",
                    "target": 0., "source": "", "ref": None, "ref_time": 0.,
                    "stall_sent": False, "used": False, "faults": set(),
                    "fault": None, "connected": None,
                    "wait_start": 0., "announced": False, "gen": 0}
        by_object = await self.eventloop.run_in_thread(
            self._is_by_object, filename)
        sliced = await self.eventloop.run_in_thread(
            self._sliced_at, filename)
        slicer = await self.eventloop.run_in_thread(
            self._slicer_settings, filename)
        if job != self._job_number:
            return self._progress()
        self._by_object, self._job_sliced = by_object, sliced
        self._job_slicer = slicer
        self._layer1_pd = None
        await self._search_job_file(filename)
        if job != self._job_number:
            return self._progress()     # another job began meanwhile
        self._obj_start = {}
        self._obj_first_sent = set()
        self._obj_cur = self._status["exclude_object"].get("current_object")
        if self._obj_cur:
            # Joined part-way through this object (power loss, Moonraker
            # restart): its layers so far are unknown, so don't report them
            self._obj_start[self._obj_cur] = -10 ** 6
            self._obj_first_sent.add(self._obj_cur)
        if self._by_object:
            logging.info("[pushraker] %s is printed by object",
                         shown(filename))
        pct = self._progress() * 100.
        # Custom notifications' events: only what happens from now on
        self._ev_layer = int(layer)
        self._ev_pct = int(pct)
        self._ev_tool = str(self._status["toolhead"].get("extruder") or "")
        self._ev_excluded = set(
            self._status["exclude_object"].get("excluded_objects") or [])
        self._milestones_sent = {m for m in MILESTONES if m <= pct}
        self._report_next = None
        if self._first_layer_sent or self._milestones_sent:
            self._skip("progress", f"job already at layer {layer}, {pct:.0f}%")
        self._runout_at.clear()
        self._job_active = True
        return pct / 100.

    # ---- print hooks ---------------------------------------------------

    async def _on_remote(self, event: str = "", **_kw: Any) -> None:
        if event in ("complete", "cancelled"):
            self._job_done_sent = True
            state = await self._query({"print_stats": None})
            ps = state.get("print_stats") or {}
            ex = self._live_fault(ps)
            reported = ex is not None and self._fault_recent(fault_key(ex))
            if event == "cancelled" and ex is not None and not reported:
                # Mark now, so the job 'error' event that follows a
                # fault-cancel is not reported a second time
                self._mark_fault(fault_key(ex))
            self._spawn(self._report_end(event, ps, from_hook=True,
                                         fault_reported=reported))
        else:
            logging.warning("[pushraker] unknown hook event: %s",
                            event)

    async def _report_end(
        self, event: str, ps: Dict[str, Any], from_hook: bool = False,
        fault_reported: bool = False
    ) -> None:
        """`fault_reported`: the fault behind this cancel was already sent
        with its pause, so this is a plain cancel that names it."""
        self._job_done_sent = True
        filename = ps.get("filename") or ""
        ex = self._live_fault(ps)
        # The print time as the hook saw it (job.time.elapsed)
        self._status["print_stats"].update(
            {k: ps[k] for k in ("print_duration",) if k in ps})
        if event == "complete":
            rid, title = "complete", self._title("complete")
            body = self._lines(
                shown(filename),
                "Print time: "
                f"{format_duration(ps.get('print_duration', 0))}",
                self._queue_line(filename, starting=False))
            via = self._bed_cooled_via()
            if via:
                body += f"\n\nNotification will be sent via {via} when " \
                    "bed has cooled"
            event: Dict[str, Any] = {}
        elif ex is not None and fault_reported:
            rid, title = "cancelled", self._title("cancelled")
            body = f"{shown(filename)}\nAfter: {describe(ex)}"
            event = {"kind": "cancelled", "file": shown(filename),
                     "fault": fault_event(ex), "after_fault": True}
        elif ex is not None:
            rid = self._fault_row()
            if rid is None:
                return
            if self._fault_recent(fault_key(ex)) and rid == "error" \
                    and not from_hook:
                self._skip("error", f"{format_code(ex)} already reported")
                return
            self._mark_fault(fault_key(ex))
            title = self._title("error", kind="cancelled") \
                if rid == "error" else self._title("cancelled")
            body = f"{shown(filename)}\n{describe(ex)}"
            event = {"kind": "cancelled", "file": shown(filename),
                     "fault": fault_event(ex)}
        else:
            rid, title, body = "cancelled", self._title("cancelled"), shown(filename)
            event = {"kind": "cancelled", "file": shown(filename)}
        row = self.rows.get(rid)
        if row is None:
            return
        # Grab the snapshot right away: the hook reports once the toolhead
        # has lifted, and the stock macro keeps raising it from there
        snapshot = await self._fetch_snapshot() if row[0] == "snapshot" \
            else None
        await self._send(rid, title, body, snapshot=snapshot,
                         snapshot_ready=True, event=event)

    def _bed_cooled_via(self) -> str:
        """How Bed cooled will be sent (push & email, push, email), for
        Print complete to say; empty when it won't be."""
        v = self._pushraker_values()
        bed = v.get("bed_cooled") or {}
        push = bed.get("push") and v["push"]["enabled"]
        email = bed.get("email") and v["email"]["enabled"]
        return " & ".join(m for m, on in (("push", push), ("email", email))
                          if on)

    async def _watch_bed(self, ended: str, filename: str,
                         ended_ago: float = 0.) -> None:
        """Bed cooled: after a print ends (complete, cancelled or failed), once
        the bed is below the set temperature. Not when it already was (an
        unheated bed), when a new print job starts, or after
        BED_COOL_MAX. `ended_ago`: seconds since the end, for a watch
        resumed after a restart (_resume_bed_watch). One watch at a time."""
        if "bed_cooled" not in self.rows or self._bed_watching:
            return
        self._bed_watching = True
        try:
            await self._watch_bed_run(ended, filename, ended_ago)
        finally:
            self._bed_watching = False

    async def _resume_bed_watch(self) -> None:
        """After Moonraker restarted (an update, a crash) the bed watch of a
        print that just ended is gone: resumed when Klipper reports the job
        ended (complete, cancelled, error), Moonraker's job history has its
        end within BED_COOL_MAX, and it is the same file. Sent once; the
        watch itself skips a bed already cool."""
        if "bed_cooled" not in self.rows or self._bed_watching:
            return
        ps = self._status.get("print_stats") or {}
        ended = {"complete": "complete", "cancelled": "cancelled",
                 "error": "error"}.get(str(ps.get("state") or ""))
        if not ended:
            return
        try:
            hist = self.server.lookup_component("history", None)
            ids = list(getattr(hist, "cached_job_ids", None) or [])
            job = await hist.get_job(ids[-1]) if ids else None
        except Exception as e:
            logging.debug("[pushraker] bed_cooled resume: %s", e)
            job = None
        if not isinstance(job, dict) or not job.get("end_time"):
            return
        filename = str(job.get("filename") or "")
        if filename != str(ps.get("filename") or ""):
            return
        ago = time.time() - float(job["end_time"])
        if not 0 <= ago < BED_COOL_MAX:
            return
        logging.info("[pushraker] bed_cooled: resuming the watch for %s "
                     "(ended %s ago)", filename, format_duration(ago))
        await self._watch_bed(ended, filename, ended_ago=ago)

    async def _watch_bed_run(self, ended: str, filename: str,
                             ended_ago: float) -> None:
        job, start = self._job_number, time.monotonic() - ended_ago
        limit = self.bed_cool
        first = True
        while time.monotonic() - start < BED_COOL_MAX:
            if self._job_number != job:
                self._skip("bed_cooled", "a new print job started")
                return
            try:
                state = await self._query({"heater_bed": ["temperature"]})
            except Exception as e:
                logging.info("[pushraker] bed_cooled: %s", e)
                state = {}
            bed = state.get("heater_bed")
            if first and not bed:
                self._skip("bed_cooled", "no heated bed")
                return
            temp = (bed or {}).get("temperature")
            if temp is not None and float(temp) < limit:
                if first:
                    self._skip("bed_cooled", f"the bed was already below "
                               f"{limit:.0f} °C")
                    return
                if self._job_number != job:
                    return
                took = format_duration(time.monotonic() - start)
                await self._send(
                    "bed_cooled",
                    self._title("bed_cooled", limit=f"{limit:.0f}"),
                    f"{shown(filename)}\nBed {float(temp):.0f} °C, {took} "
                    "after the print "
                    + {"complete": "finished",
                       "error": "failed"}.get(ended, "was cancelled"),
                    filename=filename,
                    event={"kind": ended, "file": shown(filename),
                           "limit": limit, "temperature": float(temp),
                           "cooled_in": took})
                return
            first = False
            await asyncio.sleep(BED_COOL_POLL)
        self._skip("bed_cooled", f"the bed stayed over {limit:.0f} °C for "
                   f"{format_duration(BED_COOL_MAX)}")

    # ---- job queue -----------------------------------------------------

    def _queue_line(self, filename: str, starting: bool) -> str:
        """Moonraker's job queue, if it has jobs: "5 prints remaining in
        queue (total 9h 12m)". At print start the count and the time
        include the print that just started; when a print ends they are
        what is still queued. Nothing when the queue is empty."""
        try:
            jq = self.server.lookup_component("job_queue", None)
        except Exception:
            jq = None
        if jq is None:
            return ""
        if not starting:
            return self._queue_end_lines(filename)
        files = [str(j) for j in list(getattr(jq, "queued_jobs", {})
                                      .values())]
        state = getattr(jq, "queue_state", "")
        # The queue starts its next job before taking it off the list
        if starting and files and state in ("loading", "starting") and \
                files[0] == filename:
            files = files[1:]
        if not files:
            return ""
        if starting:
            files = [filename] + files
        total = sum(self._estimated_time(f) for f in files)
        n = len(files)
        line = (f"Print 1/{n} remaining in queue" if starting
                else f"{n} print{'s' if n != 1 else ''} remaining in queue")
        return line + (f" (total {format_duration(total)})" if total > 0
                       else "")

    def _queue_end_lines(self, filename: str) -> str:
        """When a print ends: "1 print remaining in queue", or "3 prints
        remaining in queue (Estimated print time: 5h 10m, Materials:
        PLA/PETG, Filament: 212 g)", then "Next job: <file>"."""
        q = self._queue_values(filename, None)
        n = q["remaining"]
        if not n:
            return ""
        line = f"{n} print{'s' if n != 1 else ''} remaining in queue"
        if n > 1:
            parts = []
            if q["time"]:
                parts.append("Estimated print time: "
                             + tp.fmt_value(q["time"], ""))
            if q["materials"]:
                parts.append("Materials: " + "/".join(q["materials"]))
            if q["grams"]:
                parts.append(f"Filament: {int(q['grams'] + 0.5)} g")
            if parts:
                line += " (" + ", ".join(parts) + ")"
        return line + "\nNext job: " + q["items"][0]["name"]

    # ---- exceptions ----------------------------------------------------

    # Event handlers must return quickly; do the waiting in a task.
    def _on_gcode_response(self, response: str) -> None:
        """Notifications from G-code and macros: a console line
        "notify <title> || <message> || <priority>" (RESPOND
        PREFIX=notify MSG=...). The title is everything before the first
        " || ", the priority the last field if it is one of min..max, the
        message everything in between. On printers without this component
        the line is only console output."""
        for line in str(response or "").splitlines():
            if self._ppw is not None and not self._pp_sent:
                self._ppw.console(line)
            if line in self._own_lines:
                self._own_lines.remove(line)
            elif line.strip() and not line.startswith(
                    (CUSTOM_PREFIX, MACRO_PREFIX, PAUSE_PREFIX,
                     HOOK_PREFIX)):
                self._custom_fire("console", {"message": line.strip()})
                if line.startswith("!! "):
                    self._console_errors.append(
                        (time.monotonic(), line[3:].strip()))
            if line.startswith(HOOK_PREFIX):
                self._spawn(self._on_remote(
                    event=line[len(HOOK_PREFIX):].strip()))
                continue
            if line.startswith(PAUSE_PREFIX):
                why = line[len(PAUSE_PREFIX):].strip()
                self._pause_said = (time.monotonic(), why) if why else None
                continue
            if line.startswith((CUSTOM_PREFIX, MACRO_PREFIX)) and \
                    not self.external_gcode:
                self._skip("macro", "G-code and macros may not send "
                           "notifications (settings)")
                continue
            if line.startswith(CUSTOM_PREFIX):
                rest = line[len(CUSTOM_PREFIX):].strip()
                m = RX_CUSTOM_CALL.fullmatch(rest)
                customs = (self.settings or {}).get("custom") or []
                if m is None:
                    word = rest.split(" ", 1)[0]
                    hint = f"; did you mean MSG=pushraker.{word}?" if any(
                        c["name"].lower() == word.lower()
                        for c in customs) else ""
                    logging.info("[pushraker] notify_custom: %r is not "
                                 "pushraker.<name>%s", rest[:60], hint)
                    continue
                name, extra = m.group(1).lower(), (m.group(2) or "").strip()
                c = next((c for c in customs
                          if c["name"].lower() == name), None)
                if c is None:
                    # No such custom notification: the external
                    # notification, so the message isn't lost
                    logging.info("[pushraker] notify_custom: no custom "
                                 "notification named %s", name)
                    rid = f"macro_{self.macro_priority}"
                    if rid in self.rows:
                        self._spawn(self._macro(rid, name, extra,
                                                self.macro_priority))
                    continue
                self._spawn(self._send_custom(
                    c, "gcode", extra,
                    {"source": cfgmod.GCODE_SOURCE, "webhook": False}))
                continue
            if not line.startswith(MACRO_PREFIX):
                continue
            parts = line[len(MACRO_PREFIX):].split(MACRO_SEP)
            priority = self.macro_priority
            if len(parts) > 1 and parts[-1].strip().lower() in MACRO_LEVELS:
                priority = parts.pop().strip().lower()
            title = parts[0].strip()
            message = MACRO_SEP.join(parts[1:]).strip()
            rid = f"macro_{priority}"
            if not title or rid not in self.rows:
                if title:
                    self._skip("macro", f"{priority} notifications are off")
                continue
            self._spawn(self._macro(rid, title, message, priority))

    # ---- custom notifications ------------------------------------------

    async def _send_custom(self, c: Dict[str, Any], trigger: str,
                           extra: str = "",
                           values: Optional[Dict[str, Any]] = None) -> None:
        """Send a custom notification (its condition turned true, or
        G-code asked for it). `extra`: Jinja the G-code added, rendered on
        its own and put at the end; what it sets wins over the
        template's."""
        rid = cfgmod.custom_rid(c["name"])
        if rid not in self.rows:
            self._skip(rid, "off")
            return
        self._custom_sent[c["name"]] = time.monotonic()
        self._custom_job[c["name"]] = (self._job_number, self._resumes)
        event = {"name": c["name"], "trigger": trigger, **(values or {})}
        added, sets = "", {}
        if extra:
            extra = extra.replace("\\n", "\n")
            try:
                ctx = await self._template_context([extra], event=event)
                _t, added, sets = await self._render_pair("", extra, ctx)
            except jj.TemplateError as e:
                added = f"⚠️ Template error in the G-code: {e}"
            sets = self._gcode_sets(sets, f"custom {c['name']}")
        await self._send(
            rid, f"🔔 {self.name} {c['name']}", "",
            filename=self._job_filename if self._job_active else "",
            event=event, sets=sets, append=added)

    def _custom_due(self, c: Dict[str, Any]) -> bool:
        """Whether a condition that just turned true (or is true at its
        event) may send now: never within a minute of the last one (10
        seconds for an event); once per print job, or at most every N
        minutes, when asked."""
        name = c["name"]
        last = self._custom_sent.get(name)
        now = time.monotonic()
        gap = CUSTOM_GAP if c.get("evaluate", "poll") == "poll" \
            else CUSTOM_EVENT_GAP
        if last is not None and now - last < gap:
            return False
        if c["repeat"] == "job":
            return self._custom_job.get(name, (None,))[0] != \
                self._job_number
        if c["repeat"] == "job_pause":
            return self._custom_job.get(name) != (self._job_number,
                                                  self._resumes)
        if c["repeat"] == "minutes" and last is not None:
            return now - last >= c["repeat_minutes"] * 60.
        return True

    async def _custom_check(self) -> None:
        """One look at every custom notification's condition: one query
        for all of them; one that turns true (false before) is sent."""
        # One whose When ran too long waits until its When is changed
        items = [c for c in (self.settings or {}).get("custom") or []
                 if c["when"] and c.get("evaluate", "poll") == "poll"
                 and cfgmod.custom_rid(c["name"]) in self.rows
                 and self._custom_stuck.get(c["name"]) != c["when"]]
        live = {c["name"] for c in items}
        for name in list(self._custom_was):
            if name not in live:
                del self._custom_was[name]
        if not items:
            return
        texts = [cfgmod.when_template(c["when"]) for c in items]
        ctx = await self._template_context(texts)
        for c, text in zip(items, texts):
            name = c["name"]
            try:
                now = (await self._render(text, dict(
                    ctx, event=dict(ctx["event"], name=name,
                                    trigger="condition")))
                ) == "1"
            except jj.TemplateTimeout as e:
                self._custom_stuck[name] = c["when"]
                logging.warning("[pushraker] ⚠️ custom notification %s, "
                                "When: %s; not checked again until its When "
                                "is changed", name, e)
                continue
            except jj.TemplateError as e:
                if self._custom_err.get(name) != str(e):
                    logging.warning("[pushraker] custom notification %s, "
                                    "When: %s", name, e)
                    self._custom_err[name] = str(e)
                continue
            self._custom_err.pop(name, None)
            # The first look only learns the state: a condition already
            # true when pushraker starts isn't news
            was = self._custom_was.get(name)
            self._custom_was[name] = now
            self._custom_state[name] = bool(now)
            if now and was is False and self._custom_due(c):
                self._spawn(self._send_custom(c, "condition"))

    def _mark_sent(self, rid: str, at: float, ok: bool) -> None:
        """pushraker.*: a notification was sent (ok: it got through to
        every destination)."""
        # By its row: progress_25 is Progress, macro_high the G-code one
        row = cfgmod.OPTION_KEYS.get(rid, rid)
        st = self._sent.setdefault(row, {"count": 0, "failed_count": 0})
        if st.get("job") != self._job_number:
            st["job"], st["job_count"] = self._job_number, 0
        st["at"] = at
        st["count"] += 1
        st["job_count"] += 1
        st["failed"] = not ok
        st["failed_count"] += 0 if ok else 1
        self._sent_last = row

    async def _note_pause(self) -> None:
        """job.pause: whether this pause was written into the file."""
        try:
            state = await self._query({"virtual_sdcard": ["file_position"]})
        except Exception:
            state = {}
        pos = (state.get("virtual_sdcard") or {}).get("file_position")
        if self._ps_state() not in ("paused", "printing") or \
                not self._job_active:
            return                  # resumed or ended meanwhile
        i = self._file_pause(pos) if self._job_pauses else None
        if i is None:
            self._pause_now = {"planned": False}
            return
        p = self._job_pauses[i]
        self._pause_now = {"planned": True, "number": i + 1,
                           "layer": p["layer"] or None,
                           "kind": p["kind"] or "pause",
                           "message": p["message"] or None}

    def _pushraker_values(self) -> Dict[str, Any]:
        """pushraker.*: its settings and what each notification sent since
        it started. A dict's "" is the value of the name itself (fired is
        yes/no and has .time and .ago)."""
        s = self.settings or {}
        now = time.time()
        rows = s.get("rows") or {}

        def stats(row: str) -> Dict[str, Any]:
            return self._sent.get(row) or {}

        def sent(st: Dict[str, Any], name: str) -> Dict[str, Any]:
            at = st.get("at")
            return {
                "fired": {"": bool(at),
                          "time": self._time_view(at, f"{name}.fired.time")
                          if at else None,
                          "ago": int(now - at) if at else None},
                "count": st.get("count", 0),
                "job_count": st.get("job_count", 0)
                if st.get("job") == self._job_number else 0,
                "failed": {"": bool(st.get("failed")),
                           "count": st.get("failed_count", 0)}}

        def settings(r: Dict[str, Any], tpl: Dict[str, Any]
                     ) -> Dict[str, Any]:
            push, email = bool(r.get("enabled")), bool(r.get("email"))
            return {"enabled": push or email, "push": push, "email": email,
                    "priority": r.get("priority") or "default",
                    "image": tpl.get("image") or None,
                    "camera": tpl.get("camera") or None}

        out: Dict[str, Any] = {}
        for row in rows:
            key = row if row in cfgmod.TEMPLATE else next(
                (k for k, t in cfgmod.TEMPLATE.items() if t[1] == row), None)
            tpl = cfgmod.template(s, key) if key else {}
            out[row] = dict(settings(rows[row], tpl),
                            **sent(stats(row), f"pushraker.{row}"))
        custom: Dict[str, Any] = {}
        for c in s.get("custom") or []:
            rid = cfgmod.custom_rid(c["name"])
            name = f"pushraker.{c['name']}"
            custom[c["name"]] = dict(
                settings(c, c), **sent(stats(rid), name),
                when={"": c.get("when") or None,
                      "state": self._custom_state.get(c["name"])},
                evaluate=c.get("evaluate") or "poll")
        last_st = self._sent.get(self._sent_last or "") or {}
        last = self._sent_last
        if last and last.startswith("custom_"):
            last = last[len("custom_"):]
        on = bool(s.get("enabled"))

        def safe(f: Callable[[Dict[str, Any]], Any], default: Any) -> Any:
            # Settings not (yet) whole: as if not set up
            try:
                return f(s)
            except (KeyError, TypeError):
                return default
        out.update({
            "enabled": on,
            "version": __version__,
            "started": {"": self._time_values(self._boot_at)["clock"],
                        "ago": int(now - self._boot_at)},
            "push": {"enabled": on and bool(s.get("push_enabled"))
                     and safe(cfgmod.push_configured, False),
                     "service": cfgmod.PROVIDER_LABELS.get(
                         s.get("provider") or "") or None,
                     "server": s.get("server") or None,
                     "topic": s.get("topic") or None},
            "email": {"enabled": on and safe(cfgmod.email_configured,
                                             False),
                      "to": safe(cfgmod.recipients, [])},
            "last": dict({"": last, "name": last},
                         **sent(last_st, "pushraker.last"))
            if last else None,
            "failed": {"": bool(last_st.get("failed")),
                       "count": sum(v.get("failed_count", 0)
                                    for v in self._sent.values())}})
        # Custom ones by their name (pushraker.benchy_detected, as in
        # G-code); a built-in one keeps a name both have
        for name, v in custom.items():
            out.setdefault(name, v)
        return out

    def _pushraker_view(self) -> jj.View:
        """pushraker.* for a template: read when the template reads it, on
        Moonraker's event loop (what was sent changes under a render)."""
        values: Optional[Dict[str, Any]] = None

        def node(path: List[str]) -> Any:
            nonlocal values
            if values is None:
                values = self._pushraker_values()
            cur: Any = values
            for p in path:
                if not isinstance(cur, dict) or p == "":
                    return None
                cur = cur.get(p)
            return cur

        def look(path: List[str]) -> Any:
            v = node(path)
            return v.get("") if isinstance(v, dict) else v

        def branch(path: List[str]) -> bool:
            return isinstance(node(path), dict)

        def items(path: List[str]) -> Optional[list]:
            v = node(path)
            return v if isinstance(v, list) else None
        return self._live_view(look, branch, items, "pushraker")

    def _ps_state(self) -> str:
        return str(self._status["print_stats"].get("state") or "")

    def _custom_events(self, data: Dict[str, Any]) -> None:
        """A status update during a print job: the events custom
        notifications can be evaluated at. An object excluded counts while
        paused too; the rest only while printing, and a tool change only
        from the first layer (the U1 switches toolheads to calibrate)."""
        ex = data.get("exclude_object") or {}
        if "excluded_objects" in ex:
            now = set(ex.get("excluded_objects") or [])
            for name in sorted(now - self._ev_excluded):
                self._custom_fire("excluded",
                                  {"object": self._object_info(name)})
            self._ev_excluded = now
        printing = self._ps_state() == "printing"
        layer = int(((self._status["print_stats"].get("info") or {})
                     .get("current_layer")) or 0)
        tool = (data.get("toolhead") or {}).get("extruder")
        if tool is not None and str(tool) != self._ev_tool:
            prev, self._ev_tool = self._ev_tool, str(tool)
            if printing and layer >= 1 and prev:
                self._custom_fire("tool", {"toolhead": str(tool),
                                           "previous_toolhead": prev})
        if not printing:
            return
        if layer >= 1 and layer != self._ev_layer:
            prev, self._ev_layer = self._ev_layer, layer
            self._custom_fire("layer", {"layer": layer,
                                        "previous_layer": prev or None})
        pct = int(self._progress() * 100.)
        if pct > self._ev_pct:
            self._ev_pct = pct
            self._custom_fire("progress", {"progress": pct})

    def _custom_fire(self, kind: str, values: Dict[str, Any]) -> None:
        """An event happened: the custom notifications evaluated at it
        (none: nothing to do, which is most of the time)."""
        items = [c for c in (self.settings or {}).get("custom") or []
                 if c.get("evaluate") == kind
                 and cfgmod.custom_rid(c["name"]) in self.rows
                 and self._custom_stuck.get(c["name"]) != c["when"]]
        if not items:
            return
        if self._ev_busy >= CUSTOM_EVENT_PENDING:
            if not self._ev_dropped:
                logging.warning("[pushraker] ⚠️ events are coming faster "
                                "than custom notifications' When can be "
                                "evaluated; some are skipped")
            self._ev_dropped = True
            return
        self._ev_dropped = False
        self._ev_busy += 1
        self._spawn(self._custom_event(kind, items, values))

    async def _custom_event(self, kind: str, items: List[Dict[str, Any]],
                            values: Dict[str, Any]) -> None:
        """Evaluate each one's When at this event (empty: always true);
        one that's true, and due, is sent."""
        try:
            await self._custom_event_run(kind, items, values)
        finally:
            self._ev_busy -= 1

    async def _custom_event_run(self, kind: str,
                                items: List[Dict[str, Any]],
                                values: Dict[str, Any]) -> None:
        texts = [cfgmod.when_template(c["when"]) for c in items if c["when"]]
        ctx = await self._template_context(texts) if texts else {}
        for c in items:
            name = c["name"]
            if c["when"]:
                try:
                    true = (await self._render(
                        cfgmod.when_template(c["when"]), dict(
                            ctx, event=dict(ctx["event"], name=name,
                                            trigger=kind, **values)))
                            ) == "1"
                except jj.TemplateTimeout as e:
                    self._custom_stuck[name] = c["when"]
                    logging.warning("[pushraker] ⚠️ custom notification "
                                    "%s, When: %s; not evaluated again "
                                    "until its When is changed", name, e)
                    continue
                except jj.TemplateError as e:
                    if self._custom_err.get(name) != str(e):
                        logging.warning("[pushraker] custom notification "
                                        "%s, When: %s", name, e)
                        self._custom_err[name] = str(e)
                    continue
                self._custom_err.pop(name, None)
                self._custom_state[name] = true
                if not true:
                    continue
            if not self._custom_due(c):
                continue
            # Marked now: the next event may come before the send starts
            self._custom_sent[name] = time.monotonic()
            self._custom_job[name] = (self._job_number, self._resumes)
            self._spawn(self._send_custom(c, kind, values=values))

    async def _custom_watch(self) -> None:
        """Custom notifications' conditions, every CUSTOM_INTERVAL
        seconds while Klipper is up."""
        while True:
            await asyncio.sleep(CUSTOM_INTERVAL)
            if not self._ready_once or self._klippy_shutdown():
                continue
            try:
                await self._custom_check()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.warning("[pushraker] custom notifications: %s", e)

    def _gcode_sets(self, sets: Dict[str, str], what: str
                    ) -> Dict[str, str]:
        """What Jinja from G-code set (which may come from a file someone
        shared): a topic not on the public ntfy server, where anyone can
        read any topic, so it can't send the printer's details elsewhere."""
        sets = dict(sets)
        st = self.settings or {}
        if sets.get("topic") and st.get("provider") == "ntfy" and \
                cfgmod.is_public(str(st.get("server") or "")):
            logging.warning("[pushraker] ⚠️ %s: topic %r not used: on the "
                            "public ntfy server G-code can't choose the "
                            "topic", what, sets.pop("topic"))
        return sets

    async def _macro(self, rid: str, title: str, message: str,
                     priority: str, image: Optional[str] = None,
                     picture: Optional[str] = None,
                     source: str = "") -> None:
        """A notification from G-code. Its title and message may hold Jinja
        of their own (in a Klipper macro written inside {% raw %} ...
        {% endraw %}, so Klipper passes it on): rendered here, with the same
        values as any template. One that fails is sent as written, with
        why."""
        # \n in a G-code message: a line break
        title, message = title.replace("\\n", " "), \
            message.replace("\\n", "\n")
        texts = [t for t in (title, message) if "{{" in t or "{%" in t]
        sets: Dict[str, str] = {}
        if texts:
            try:
                ctx = await self._template_context(texts)
                # priority, image, topic, timezone set in it: as in any
                # template
                title, message, sets = await self._render_pair(
                    title, message, ctx)
            except jj.TemplateError as e:
                message = self._lines(message,
                                      f"⚠️ Template error in the G-code (sent as written): {e}")
        sets = self._gcode_sets(sets, "macro")
        # From the API: its image choice wins; a picture it sent is the
        # camera picture
        if image:
            sets["image"] = image
        if picture:
            sets["image"] = "camera"
        # A priority set in it: that priority's row (each has its own
        # services, and may be off)
        want = sets.pop("priority", None)
        if want:
            if f"macro_{want}" not in self.rows:
                self._skip("macro", f"{want} notifications are off")
                if picture:
                    shutil.rmtree(os.path.dirname(picture),
                                  ignore_errors=True)
                return
            rid, priority = f"macro_{want}", want
        await self._send(
            rid, self._title("macro", title=title), message,
            filename=self._job_filename if self._job_active else "",
            snapshot=picture, snapshot_ready=bool(picture),
            key="macro", event={"title": title, "message": message or None,
                                "priority": priority,
                                "source": source or cfgmod.GCODE_SOURCE,
                                "webhook": bool(source)}, sets=sets)

    def _hook_for(self, key: str) -> Optional[Dict[str, str]]:
        """The incoming webhook a key belongs to (compared in constant
        time), or None."""
        found = None
        for h in (self.settings or {}).get("hooks") or []:
            if hmac.compare_digest(h["key"].encode(), key.encode()):
                found = h
        return found

    async def _ep_hook(self, web_request: Any) -> Dict[str, Any]:
        """POST /server/pushraker/hook?key=<key>: a notification from
        another program, through its incoming webhook. Either {title,
        message, priority, image}, sent as an external notification, or
        {notification: <name>, values: {...}} to send one of the custom
        notifications (an unknown name: the external notification
        instead). event.source is the webhook's name. Answers whether it
        was queued, and if not, why."""
        args = dict(web_request.get_args())
        hook = self._hook_for(str(args.pop("key", "") or ""))
        if hook is None:
            raise self.server.error("unknown key", 401)
        source = hook["name"]
        name = str(args.get("notification") or "").strip()
        if name:
            customs = (self.settings or {}).get("custom") or []
            c = next((c for c in customs
                      if c["name"].lower() == name.lower()), None)
            values = args.get("values") or {}
            if not isinstance(values, dict):
                raise self.server.error("values must be an object", 400)
            if c is not None:
                rid = cfgmod.custom_rid(c["name"])
                if rid not in self.rows:
                    return {"queued": False, "notification": rid,
                            "why": "this notification is off"}
                self._spawn(self._send_custom(
                    c, "webhook", values=dict(values, source=source,
                                              webhook=True)))
                return {"queued": True, "notification": rid}
            # Unknown: the external notification, titled with the name
            args.setdefault("title", name)
        title = str(args.get("title") or "").strip()
        if not title:
            raise self.server.error("a title is required", 400)
        message = str(args.get("message") or "")
        priority = str(args.get("priority") or self.macro_priority
                       ).strip().lower()
        if priority not in MACRO_LEVELS:
            raise self.server.error(
                "priority: one of " + ", ".join(MACRO_LEVELS), 400)
        rid = f"macro_{priority}"
        if rid not in self.rows:
            return {"queued": False, "notification": rid,
                    "why": f"{priority} external notifications are off"}
        image = str(args.get("image") or "").strip()
        choice, picture = None, None
        if image in ("camera", "none"):
            choice = image
        elif image:
            try:
                picture = await self.eventloop.run_in_thread(
                    self._api_picture, image)
            except ValueError as e:
                raise self.server.error(f"image: {e}", 400)
        self._spawn(self._macro(rid, title, message, priority,
                                image=choice, picture=picture,
                                source=source))
        return {"queued": True, "notification": rid}

    async def _ep_hooks(self, web_request: Any) -> Dict[str, Any]:
        """The incoming webhooks, for the settings page: GET lists them
        (name, key); POST {add: name} makes one with a new random key,
        {delete: name} removes one. Kept in pushraker.secrets."""
        assert self.store is not None
        hooks = list((self.settings or {}).get("hooks") or [])
        if web_request.get_action() == "POST":
            args = dict(web_request.get_args())
            add = str(args.get("add") or "").strip()
            drop = str(args.get("delete") or "").strip()
            if add:
                if not cfgmod.RX_HOOK_NAME.fullmatch(add):
                    raise self.server.error(
                        "A name of letters, digits, spaces, . _ or -, up "
                        "to 40 characters", 400)
                if add.lower() == cfgmod.GCODE_SOURCE or any(
                        h["name"].lower() == add.lower() for h in hooks):
                    raise self.server.error(
                        f"There is already one named {add}", 400)
                hooks.append({"name": add,
                              "key": secrets.token_urlsafe(30)})
            elif drop:
                hooks = [h for h in hooks
                         if h["name"].lower() != drop.lower()]
            else:
                raise self.server.error("Nothing to do", 400)
            s = dict(self.settings or {}, hooks=hooks)
            try:
                self.store.save(s)
            except (OSError, cfgmod.SecretsNotRestored) as e:
                raise self.server.error(f"Could not save: {e}", 500)
            self.settings = s
        return {"path": HOOK_ENDPOINT,
                "hooks": [dict(h) for h in hooks]}

    @staticmethod
    def _api_picture(data: str) -> str:
        """A picture another program sent (base64, optionally as a data:
        URL), saved as a JPEG for sending. Blocking."""
        if data.startswith("data:"):
            data = data.split(",", 1)[1] if "," in data else ""
        try:
            raw = base64.b64decode("".join(data.split()), validate=True)
        except (ValueError, TypeError):
            raise ValueError("not base64, camera or none")
        if not raw:
            raise ValueError("empty")
        if len(raw) > API_PICTURE_MAX:
            raise ValueError(f"over {API_PICTURE_MAX // (1024 * 1024)} MB")
        try:
            import io
            from PIL import Image
            img = _opened(Image, io.BytesIO(raw)).convert("RGB")
            out = io.BytesIO()
            img.save(out, "JPEG", quality=90)
            raw = out.getvalue()
        except ImportError:
            if not raw.startswith(b"\xff\xd8"):
                raise ValueError("only JPEG on this printer")
        except TooLarge:
            raise
        except Exception:
            raise ValueError("not a picture")
        tmpdir = tempfile.mkdtemp(prefix="pushraker_")
        path = os.path.join(tmpdir, "snapshot.jpg")
        with open(path, "wb") as f:
            f.write(raw)
        return path

    def _track_calibration(self) -> None:
        """Manual calibrations (touchscreen: bed levelling, XYZ offset,
        flow, input shaper), one row: "<which> complete" when its machine
        state ends (idle, or straight into the next queued calibration),
        and "user intervention needed" when it reaches a step that waits
        for a person. The bed mesh inside a print job's start routine sets
        the same state, so nothing is reported while a print job is
        active."""
        if "calibration" not in self.rows:
            return
        msm = self._status["machine_state_manager"]
        try:
            state = int(msm.get("main_state"))
            action = int(msm.get("action_code") or 0)
        except (TypeError, ValueError):
            return
        if self._job_active:
            self._calibrating = self._cal_action = None
            return
        if state != self._calibrating:
            done, self._calibrating = self._calibrating, None
            self._cal_action = None
            self._cal_hold += 1
            cal = self.printer.calibrations
            if done is not None and state == self.printer.msm_abnormal:
                self._spawn(self._send(
                    "calibration",
                    self._title("calibration_failed",
                                what=cal[done]),
                    "The printer reports an abnormal state; check the "
                    "screen.", camera_wait=0., event={"calibration": {
                        "name": cal[done], "result": "failed"}}))
            elif done is not None and (state == self.printer.msm_idle
                                       or state in cal):
                self._spawn(self._send(
                    "calibration",
                    self._title("calibration", what=cal[done]),
                    "Printer is idle." if state == self.printer.msm_idle else
                    f"{cal[state]} starts next.", camera_wait=0.,
                    event={"calibration": {
                        "name": cal[done], "result": "complete",
                        "next": cal.get(state)}}))
            if state in cal:
                self._calibrating = state
            else:
                return
        if action == self._cal_action:
            return
        self._cal_action = action
        self._cal_hold += 1
        what = self.printer.calibrations[state]
        if action in self.printer.manual_clean:
            self._spawn(self._send(
                "calibration", self._title("intervention"),
                self._lines(what, f"Brush the nozzle of Toolhead "
                            f"{self.printer.manual_clean[action]}, then "
                            "tap the screen."),
                camera_wait=0., event={"calibration": {
                    "name": what, "result": "intervention",
                    "waiting_for": "brush",
                    "extruder": self._ext_name(
                        self.printer.manual_clean[action] - 1)}}))
        elif action == 0:
            self._spawn(self._intervention_hold(self._cal_hold, what))

    # ---- chamber temperature -------------------------------------------

    def _chamber_now(self) -> Tuple[float, Optional[float], str]:
        """(target, chamber temperature, source) right now: the first
        heater_generic with a target, else Snapmaker's chamber wait while it
        runs. No target: (0, None, "")."""
        for h in self._ch_heaters:
            st = self._status.get(h) or {}
            try:
                target = float(st.get("target") or 0.)
                temp = st.get("temperature")
                if target > 0:
                    return target, (None if temp is None else float(temp)), h
            except (TypeError, ValueError):
                continue
        pur = self._status.get("purifier") or {}
        msm = self._status["machine_state_manager"]
        try:
            target = float(pur.get("desired_chamber_temp") or 0.)
            action = int(msm.get("action_code") or 0)
        except (TypeError, ValueError):
            return 0., None, ""
        if pur.get("power_detected") and target > 0:
            temp = (self._status.get(self.printer.chamber_sensor)
                    or {}).get("temperature")
            waiting = action == self.printer.action_preheat_chamber
            return target, (None if temp is None else float(temp)), \
                "purifier" if waiting else "purifier_idle"
        return 0., None, ""

    def _track_chamber(self) -> None:
        """Before the first layer: waiting / reached / timed out / not
        heating. Through the whole job: DragonBreath faults and losing it."""
        ch = self._ch
        ps = self._status["print_stats"]
        filename = shown(ps.get("filename") or self._job_filename)
        layer = (ps.get("info") or {}).get("current_layer")
        try:
            layer = int(layer or 0)
        except (TypeError, ValueError):
            layer = 0
        target, temp, source = self._chamber_now()
        if source == DRAGONBREATH or source.endswith(" " + DRAGONBREATH):
            ch["used"] = True
        now = time.monotonic()
        deg = lambda t: f"{t:.0f} °C"
        state = lambda t, T: f"Chamber {deg(t)}, target {deg(T)}."
        if ch["phase"] in ("none", "waiting") and temp is not None:
            if layer >= 1:
                if ch["phase"] == "waiting" and ch["announced"]:
                    T = ch["target"]
                    if temp >= T - CHAMBER_TOLERANCE:
                        self._chamber_send("chamber_reached", "chamber_reached",
                                           filename, state(temp, T),
                                           "Printing…", event=dict(
                                               temperature=temp, target=T))
                    else:
                        self._chamber_send("chamber_fault", "chamber_timeout",
                                           filename, state(temp, T),
                                           "Printing below target chamber "
                                           "temperature…", event=dict(
                                               kind="timeout",
                                               temperature=temp, target=T))
                ch["phase"] = "done"
            elif ch["phase"] == "none" and target > 0 and \
                    source != "purifier_idle" and (
                        temp < target if source == "purifier"
                        else temp < target - CHAMBER_TOLERANCE):
                ch.update(phase="waiting", target=target, source=source,
                          ref=temp, ref_time=now, wait_start=now,
                          announced=False, gen=ch["gen"] + 1)
                self._spawn(self._chamber_announce(ch["gen"], filename))
            elif ch["phase"] == "waiting":
                if target > 0 and source != "purifier_idle":
                    ch["target"] = target
                T = ch["target"]
                purifier_done = ch["source"] == "purifier" and \
                    source != "purifier"
                if temp >= T or purifier_done:
                    if not ch["announced"]:
                        pass    # over before it counted as a wait: silent
                    elif temp >= T:
                        self._chamber_send("chamber_reached",
                                           "chamber_reached", filename,
                                           state(temp, T), "Printing…",
                                           event=dict(temperature=temp,
                                                      target=T))
                    else:
                        # Snapmaker's wait gave up (no rise for its TIMEOUT)
                        self._chamber_send("chamber_fault", "chamber_timeout",
                                           filename, state(temp, T),
                                           "Printing below target chamber "
                                           "temperature…", event=dict(
                                               kind="timeout",
                                               temperature=temp, target=T))
                    ch["phase"] = "done"
                elif ch["ref"] is None or \
                        temp >= ch["ref"] + CHAMBER_STALL_RISE:
                    ch.update(ref=temp, ref_time=now)
                elif not ch["stall_sent"] and \
                        now - ch["ref_time"] >= CHAMBER_STALL_TIME:
                    ch["stall_sent"] = True
                    self._chamber_send(
                        "chamber_fault", "chamber_stalled", filename,
                        f"No rise in {CHAMBER_STALL_TIME / 60:.0f} min.",
                        f"Printer still waiting for {deg(T)} "
                        f"(currently {deg(temp)})…", event=dict(
                            kind="stalled", temperature=temp, target=T,
                            stalled_minutes=round(CHAMBER_STALL_TIME / 60)))
        if not self._ch_device:
            return
        dev = self._status.get(DRAGONBREATH) or {}
        if not ch["used"]:
            ch["connected"] = dev.get("connected")
            return

        def heater_t() -> Optional[float]:
            t = (self._status.get(f"heater_generic {DRAGONBREATH}") or {}) \
                .get("temperature")
            return temp if t is None else float(t)

        def fault_event(kind: str, **kw: Any) -> Dict[str, Any]:
            return dict(kind=kind, waiting=ch["phase"] == "waiting",
                        target=ch.get("target"), temperature=temp,
                        heater_temperature=heater_t(), **kw)

        def next_line() -> str:
            t = heater_t()
            if ch["phase"] == "waiting":
                return (f"Printer still waiting for {deg(ch['target'])}"
                        + (f" (currently {deg(t)})…" if t is not None
                           else "…"))
            return ("Print job continuing"
                    + (f", chamber {deg(t)}…" if t is not None else "…"))
        connected = dev.get("connected")
        if ch["connected"] and connected is False:
            self._chamber_send(
                "chamber_fault", "chamber_disconnected", filename,
                "DragonBreath heater not responding, should shut off when "
                "disconnected from printer.", next_line(),
                event=fault_event("disconnected"))
        ch["connected"] = connected
        reason = str(dev.get("fault_reason") or "fault").strip()
        if dev.get("fault"):
            if ch["fault"] != reason and reason not in ch["faults"]:
                ch["faults"].add(reason)
                self._chamber_send(
                    "chamber_fault", "chamber_fault", filename,
                    f"DragonBreath heater fault: {reason}.", next_line(),
                    event=fault_event("fault", reason=reason))
            ch["fault"] = reason
        else:
            ch["fault"] = None

    async def _chamber_announce(self, gen: int, filename: str) -> None:
        """"Waiting for chamber temperature", once the wait has lasted
        CHAMBER_WAIT_MIN (a wait that ended sooner sends nothing)."""
        await asyncio.sleep(CHAMBER_WAIT_MIN)
        ch = self._ch
        if not self._job_active or ch.get("gen") != gen or \
                ch["phase"] != "waiting":
            return
        ch["announced"] = True
        _target, temp, _source = self._chamber_now()
        if temp is None:
            temp = ch["ref"] or 0.
        self._chamber_send("chamber_waiting", "chamber_waiting", filename,
                           f"Chamber {temp:.0f} °C, target "
                           f"{ch['target']:.0f} °C.", "Printer waiting…",
                           event=dict(temperature=temp, target=ch["target"]))

    def _chamber_send(self, rid: str, title: str, filename: str,
                      *lines: str,
                      event: Optional[Dict[str, Any]] = None) -> None:
        if rid not in self.rows:
            return
        self._spawn(self._send(rid, self._title(title),
                               self._lines(filename, *lines),
                               event={"chamber": event or {},
                                      "file": filename}))

    # ---- filament loaded / unloaded ----------------------------------

    def _track_filament_change(self) -> None:
        ptc = self._status["print_task_config"]
        exist = [bool(x) for x in (ptc.get("filament_exist") or [])]
        if not exist:
            return
        for ch in range(len(exist)):
            name = self._printer_filament(ptc, ch)
            if name:
                self._exist_names[ch] = name
        if self._exist_seen is None or len(self._exist_seen) != len(exist):
            self._exist_seen = exist        # seed: nothing to report yet
            return
        for ch, (was, now) in enumerate(zip(self._exist_seen, exist)):
            if was != now:
                self._exist_gen += 1
                self._spawn(self._filament_change(ch, now, self._exist_gen))

    async def _filament_change(self, ch: int, now: bool, gen: int) -> None:
        await asyncio.sleep(FILAMENT_CHANGE_SETTLE)
        if gen != self._exist_gen:
            return      # changed again meanwhile: the newer wait reports
        ptc = self._status["print_task_config"]
        exist = [bool(x) for x in (ptc.get("filament_exist") or [])]
        if ch >= len(exist) or exist[ch] != now or self._exist_seen is None:
            return
        if self._exist_seen[ch] == now:
            return      # already reported (e.g. the same change twice)
        self._exist_seen[ch] = now
        if self._has_feeder(ch):
            # The sensor is at the feeder's inlet: its feeder says when
            # the filament is loaded into the extruder, or unloaded
            return
        await self._report_filament_change(ch, now)

    def _track_feed(self, obj: str, values: Dict[str, Any]) -> None:
        """A feeder's toolheads: a load or unload from the screen ending."""
        for key, v in (values or {}).items():
            ch = self._ext_index(key)
            if ch is None or not isinstance(v, dict) or \
                    "channel_state" not in v:
                continue
            state = str(v.get("channel_state") or "")
            was = self._feed_state.get((obj, key))
            self._feed_state[(obj, key)] = state
            if was is None or was == state:
                continue        # the first look only learns the state
            logging.info("[pushraker] %s %s: %s -> %s", obj, key, was, state)
            # Loaded is fed into the extruder: load_finish. Filament going
            # into or coming back out of the feeder (preload_*, wait_insert)
            # is neither loaded nor unloaded. An unload ends in
            # unload_finish, or, with the filament pulled out before the
            # feeder gets there, goes straight on to wait_insert
            if state == "unload_finish" or (
                    state == "wait_insert" and was.startswith("unload_")
                    and was != "unload_finish"):
                self._spawn(self._feed_change(ch, False))
            elif state == "load_finish":
                self._spawn(self._feed_change(ch, True))

    def _has_feeder(self, ch: int) -> bool:
        return any(self._ext_index(key) == ch
                   for _obj, key in self._feed_state)

    async def _feed_change(self, ch: int, now: bool) -> None:
        # The printer's filament info arrives shortly after
        await asyncio.sleep(FILAMENT_CHANGE_SETTLE)
        await self._report_filament_change(ch, now)

    async def _report_filament_change(self, ch: int, now: bool) -> None:
        said = self._fil_said.get(ch)
        if said and said[0] == now and \
                time.monotonic() - said[1] < FILAMENT_CHANGE_SAME:
            return      # the feeder and the sensor saw the same change
        self._fil_said[ch] = (now, time.monotonic())
        ptc = self._status["print_task_config"]
        if self._job_active or "filament_change" not in self.rows or \
                ("loaded" if now else "unloaded") \
                not in self.filament_change_events:
            return      # a print job's runouts and refills say it instead
        # Loaded: the printer's filament info arrives shortly after the
        # sensor; unloaded: what it had (the info may be cleared by now)
        ids = list(ptc.get("filament_spool_id") or [])
        sid = ids[ch] if ch < len(ids) else 0
        spool = await self._spool(sid) if now and self._spoolman_active() \
            else None
        remaining = self._remaining(spool)
        # Unloaded: what it had. Loaded: never the last filament's name
        name = self._spool_name(spool) or self._printer_filament(ptc, ch) \
            or ("" if now else self._exist_names.get(ch, ""))
        if now and name:
            self._exist_names[ch] = name
        elif not now:
            self._exist_names.pop(ch, None)
        # Loaded with nothing known about it (e.g. its tag wasn't read)
        title = self._title(
            "filament_unloaded" if not now else
            "filament_loaded" if name else "filament_loaded_unknown")
        full = self._full_weight(spool)
        left = ""
        if remaining is not None and remaining > 0:
            # 161/1000 g left: of the spool's full weight, when known
            left = f"{remaining:.0f}/{full:.0f} g left" if full else \
                f"{remaining:.0f} g left"
        body = self._lines(
            f"{self._toolhead(ch)}: {name}" if name else self._toolhead(ch),
            left)
        # The spool picture: its colour from Spoolman or the printer, the
        # amount only when Spoolman knows it
        row = dict(toolhead=self._toolhead(ch), word="",
                   status=self._loaded_status(remaining,
                                              self._full_weight(spool)),
                   needs="", remaining=remaining, full=self._full_weight(spool),
                   colour=self._spool_colour(spool, ch), name=name)
        await self._send_parts("filament_change", [(title, body, [row])],
                               event={"loaded": now,
                                      "extruder": self._ext_name(ch),
                                      "filament": {
                                          "name": name or None,
                                          "grams_left": remaining
                                          if remaining and remaining > 0
                                          else None,
                                          "grams_full": full or None,
                                          "spool_id": sid or None}})

    async def _intervention_hold(self, hold: int, what: str) -> None:
        start = time.monotonic()
        while True:
            now = time.monotonic()
            if self._status["idle_timeout"].get("state") == "Printing":
                self._cal_busy_at = now
            due = max(start, self._cal_busy_at) + INTERVENTION_HOLD
            if now >= due:
                break
            await asyncio.sleep(min(due - now, 1.))
            if hold != self._cal_hold or self._job_active:
                return      # the calibration moved on (or ended) meanwhile
        await self._send("calibration", self._title("intervention"),
                         self._lines(what, "The screen is waiting for you."),
                         camera_wait=0., event={"calibration": {
                             "name": what, "result": "intervention",
                             "waiting_for": "screen"}})

    async def _on_exception(self, excep: Dict[str, Any]) -> None:
        if fault_key(excep) == self._stale_fault:
            self._stale_fault = None    # it happened again
        self._spawn(self._handle_exception(dict(excep)))

    async def _on_klippy_shutdown(self) -> None:
        self._spawn(self._handle_shutdown())

    async def _handle_exception(self, excep: Dict[str, Any]) -> None:
        key = fault_key(excep)
        level = int(excep.get("level") or 0)
        if level < self.min_level:
            return
        if key in self._faults_pending or self._fault_recent(key):
            self._skip("fault", f"{format_code(excep)} already reported")
            return
        self._faults_pending.add(key)
        try:
            # Let a pause/cancel caused by this fault report it first
            await asyncio.sleep(self.settle_time)
            if self._fault_recent(key):
                self._skip("fault", f"{format_code(excep)} reported with the pause or cancel")
                return
            state = await self._query({"print_stats": None, "webhooks": None})
            ps = state.get("print_stats") or {}
            shutdown = (state.get("webhooks") or {}).get("state") == "shutdown"
            if shutdown:
                rid, title = "shutdown", self._title("shutdown")
            elif level <= 1:
                rid, title = "warning", self._title("warning")
            else:
                rid, title = "error", self._title("error", kind="fault")
            if rid not in self.rows:
                return
            details = describe(excep)
            filename = ps.get("filename") or ""
            if filename and ps.get("state") in ("printing", "paused"):
                details = f"{shown(filename)}\n{details}"
            else:
                filename = ""
            self._mark_fault(key)
            await self._send(rid, title, details.strip(), event={
                "kind": "fault", "file": shown(filename),
                "fault": fault_event(excep)})
        finally:
            self._faults_pending.discard(key)

    async def _handle_shutdown(self) -> None:
        # Fallback for shutdowns that never produced a coded exception.
        if "shutdown" not in self.rows:
            return
        await asyncio.sleep(self.settle_time + 2.)
        if time.monotonic() - self._last_fault_send < self.settle_time + 10.:
            self._skip("shutdown", "already reported with its error code")
            return
        state = await self._query({"print_stats": None, "webhooks": None})
        wh = state.get("webhooks") or {}
        if wh.get("state") != "shutdown":
            return
        ps = state.get("print_stats") or {}
        msg = (wh.get("state_message") or "").strip()
        msg = msg.splitlines()[0] if msg else "Klipper shutdown"
        # print_stats keeps the last file name after the job: name it only
        # if the shutdown interrupted it
        filename = (ps.get("filename") or "") \
            if ps.get("state") in ("printing", "paused") else ""
        self._last_fault_send = time.monotonic()
        await self._send("shutdown", self._title("shutdown"),
                         f"{shown(filename)}\n{msg}" if filename else msg,
                         event={"kind": "shutdown", "file": shown(filename),
                                "message": msg})

    # ---- print progress ------------------------------------------------

    async def _on_klippy_ready(self) -> None:
        first_ready = not self._ready_once
        self._ready_once = True
        # Klipper restarted: its macro variables are back at their defaults
        self.hook_values = {}
        kapis: APIComp = self.server.lookup_component("klippy_apis")
        chamber = {}
        try:
            objs = await kapis.get_object_list(default=[])
        except Exception:
            objs = []
        self.printer = printers.detect(objs)
        # Zmod, Kiln OS, the FLSUN T1: their own print recovery (makes the
        # Power loss recovery row available)
        await self.printer.find_recovery(self._query)
        self._status_seen = False
        try:
            info = await kapis.get_klippy_info()
            self._klipper_version = (info or {}).get("software_version")
            self._hostname = str((info or {}).get("hostname") or "")
        except Exception:
            self._klipper_version = None
        self._spawn(self._discover_cameras())
        if first_ready:
            logging.info("[pushraker] printer: %s (drivers: %s, "
                         "extruders: %d)", self.printer.name,
                         ", ".join(self.printer.drivers) or "none",
                         len(self.printer.extruders))
        if self.store is not None:
            # The printer, its webcams and Spoolman are known now
            self.store.unavailable = tuple(self.printer.rows_unavailable)
            try:
                if not self.store.exists():
                    # A settings file to edit by hand from the start: the
                    # older setup's settings when the harness names them,
                    # else this printer's defaults
                    self.store.save(self._first_settings())
                    logging.info("[pushraker] wrote %s",
                                 self.store.settings_path)
                await self._reload("klippy ready")
            except Exception as e:
                logging.error("[pushraker] settings: %s", e)
        for obj in list(self.printer.drivers) + self.printer.extruders:
            self._status.setdefault(obj, {})
        self._ace_on = ACE_OBJECT in objs
        self._runout_sensors = [o for o in objs
                                if o.startswith(RUNOUT_SENSORS)]
        for obj in self._runout_sensors:
            self._status.setdefault(obj, {})
        self._runout_state, self._runout_at = {}, {}
        self._afc_on = "AFC" in objs
        self._hh_on = "mmu" in objs
        # AFC lanes (printers/afc.py): subscribed through the printer's
        # status_fields
        self._afc_lanes = list(self.printer.afc_lanes)
        for obj in ([afc.OBJECT] if self._afc_lanes else []) + \
                self._afc_lanes:
            self._status.setdefault(obj, {})
        self._feeds = [o for o in objs if o.startswith(FEED_PREFIX)]
        for obj in self._feeds:
            self._status.setdefault(obj, {})
        # Subscribed whether or not their rows are on: the rows can be
        # turned on from the page at any time (the objects are cheap)
        if True:
            self._ch_heaters = [o for o in objs
                                if o.startswith("heater_generic ")]
            self._ch_sensor = bool(self.printer.chamber_sensor) and \
                self.printer.chamber_sensor in objs
            self._ch_purifier = "purifier" in objs
            self._ch_device = DRAGONBREATH in objs
            chamber = dict(
                {h: ["temperature", "target"] for h in self._ch_heaters},
                **({self.printer.chamber_sensor: ["temperature"]}
                   if self._ch_sensor else {}),
                **({"purifier": ["power_detected", "desired_chamber_temp"]}
                   if self._ch_purifier else {}),
                **({DRAGONBREATH: ["fault", "fault_reason", "connected"]}
                   if self._ch_device else {}))
            for obj in chamber:
                self._status.setdefault(obj, {})
        try:
            status = await kapis.subscribe_objects(self._with_printer_fields(
                dict({"print_stats": ["state", "filename", "info",
                                      "print_duration", "total_duration",
                                      "filament_used"],
                      "virtual_sdcard": ["progress", "file_position"],
                      "exclude_object": ["objects", "current_object",
                                         "excluded_objects"],
                      **{d: ["temperature"] for d in self.printer.drivers},
                      # Always: the runout hold and the backup-spool switch
                      # read the toolhead map and the refill settings from
                      # it, with or without Spoolman
                      **({"print_task_config": PTC_FIELDS}
                         if self.printer.toolhead_map else {}),
                      **{e: NOZZLE_FIELDS for e in self.printer.extruders}},
                     **({"machine_state_manager": ["main_state",
                                                   "action_code"]}
                        if "machine_state_manager" in objs else {}),
                     **{"idle_timeout": ["state"]},
                     **{"toolhead": ["extruder"]},
                     **({ACE_OBJECT: ACE_FIELDS} if self._ace_on else {}),
                     **{f: None for f in self._feeds},
                     **{r: ["filament_detected", "enabled"]
                        for r in self._runout_sensors},
                     **chamber)),
                *((self._on_status_update,) if self._status_cb else ()),
                default={})
        except Exception as e:
            logging.error("[pushraker] subscribe failed: %s", e)
            status = {}
        for obj in self._status:
            self._status[obj].update(status.get(obj) or {})
        self.printer.adjust_status(status, self._status)
        self._calibrating = self._cal_action = None   # Klipper restarted
        self._ace_src = self._ace_sources()
        if self.printer.afc:
            self.printer.afc.seed(self._status)
        self._exist_seen = None
        self._exist_gen += 1
        self._track_filament_change()
        self._feed_state.clear()
        for obj in self._feeds:
            self._track_feed(obj, self._status[obj])
        self._cal_hold += 1
        ps = self._status["print_stats"]
        if ps.get("state") in ("printing", "paused"):
            # Started before Moonraker: track it without re-notifying
            await self._start_job(ps.get("filename") or "", query=False)
            self._start_filament_watch(ps.get("filename") or "",
                                       self._progress(), check_start=False)
        else:
            self._job_active = False
        # A print that ended just before a restart: its Bed cooled
        self._spawn(self._resume_bed_watch())
        if first_ready and "power_loss" in self.rows and \
                self._booted_recently():
            if self.printer.power_loss_env_paths:
                self._spawn(self._check_power_loss())
            elif self.printer.recovery:
                self._spawn(self._check_interrupted())
        if first_ready:
            self._spawn(self._check_printer_on())
        elif "klipper_restart" in self.rows:
            self._spawn(self._send(
                "klipper_restart", self._title("klipper_restart"),
                "The printer is ready again."))

    def _chosen_cameras(self) -> Set[str]:
        """The cameras the settings use (the default and per notification):
        always offered, whatever they give."""
        s = getattr(self, "settings", None) or {}
        out = {str(s.get("camera") or "")}
        for tpl in (s.get("templates") or {}).values():
            if isinstance(tpl, dict) and tpl.get("camera"):
                out.add(str(tpl["camera"]))
        out.discard("")
        return out

    async def _check_webcams(self) -> None:
        """Moonraker's webcams whose snapshot address gives no JPEG or PNG
        (the same probe as discovery), once per Klippy ready: not offered
        (_env). Only an explicit snapshot address is asked; one made from a
        stream (an MJPEG stream's first frame) is left alone."""
        bad: Set[str] = set()
        try:
            wc = self.server.lookup_component("webcam", None)
            found = wc.get_webcams() if wc is not None else {}
            if inspect.isawaitable(found):
                found = await found
            for name, cam in dict(found).items():
                snap = str(getattr(cam, "snapshot_url", "") or "")
                if not snap or not getattr(cam, "enabled", True):
                    continue
                try:
                    url = await cam.get_snapshot_url(convert_local=False)
                except Exception:
                    url = snap if "://" in snap else \
                        "http://127.0.0.1/" + snap.lstrip("/")
                url = await self.eventloop.run_in_thread(
                    discover.local_url, url)
                if not await self.eventloop.run_in_thread(PROBE_IMAGE, url):
                    bad.add(str(name))
        except Exception as e:
            logging.warning("[pushraker] webcam check: %s", e)
            return
        self._bad_webcams = bad
        if bad:
            logging.info("[pushraker] webcams with no snapshot picture, not "
                         "offered unless chosen: %s", ", ".join(sorted(bad)))

    async def _discover_cameras(self) -> None:
        """Camera servers Moonraker doesn't know (pushraker.discover), once
        per Klippy ready: they appear in the camera choices; none is ever
        chosen for the user."""
        self._found_cams = {}
        await self._check_webcams()
        try:
            known = [c.get("snapshot", "") for c in
                     (await self._env()).cameras.values()]
            found = await self.eventloop.run_in_thread(FIND_CAMERAS, known)
        except Exception as e:
            logging.warning("[pushraker] camera discovery: %s", e)
            found = {}
        self._found_cams = found
        if found:
            self.env = await self._env()
            logging.info("[pushraker] cameras Moonraker doesn't list: %s",
                         ", ".join(f"{n} ({c['snapshot']})"
                                   for n, c in found.items()))
        await self._discover_web_pages()

    async def _discover_web_pages(self) -> None:
        """The printer's web pages (pushraker.discover.web_pages), once per
        Klippy ready, leaving out Moonraker's port and the cameras'."""
        skip = set()
        try:
            skip.add(int(self.server.get_host_info().get("port") or 7125))
        except Exception:
            skip.add(7125)
        for cam in self.env.cameras.values():
            m = re.match(r":(\d+)", str(cam.get("stream") or ""))
            if m:
                skip.add(int(m.group(1)))
        try:
            self._web_pages = await self.eventloop.run_in_thread(
                FIND_WEB_PAGES, sorted(skip))
        except Exception as e:
            logging.warning("[pushraker] web page discovery: %s", e)
            return
        if self._web_pages:
            logging.info("[pushraker] web pages: %s", ", ".join(
                f"{p['name']} (port {p['port']})" for p in self._web_pages))

    async def _on_status_event(self, data: Dict[str, Any],
                               *_: Any) -> None:
        """server:status_update (older Moonraker): every object any
        component subscribed to; ours are picked out like a callback's."""
        if isinstance(data, dict) and self._ready_once:
            await self._on_status_update(data, None)

    async def _on_status_update(
        self, data: Dict[str, Any], _eventtime: Optional[float]
    ) -> None:
        if not self._status_seen:
            # Once per Klippy ready: proof the subscription works, and which
            # way this Moonraker delivers it
            self._status_seen = True
            logging.info("[pushraker] status updates arriving (%s): %s",
                         "callback" if self._status_cb
                         else "server:status_update",
                         ", ".join(sorted(o for o in data
                                          if o in self._status)) or "-")
        for obj, values in data.items():
            if obj in self._status and isinstance(values, dict):
                self._status[obj].update(values)
        self.printer.adjust_status(data, self._status)
        if self._ppw is not None and not self._pp_sent:
            self._ppw.status(data)
        ps = self._status["print_stats"]
        if "print_task_config" in data and self._job_active:
            self._check_spool_switch()
        idle = (data.get("idle_timeout") or {}).get("state")
        if idle == "Printing" or (idle == "Ready" and self._idle_was == "Printing"):
            # Busy, or busy until just now: the intervention hold counts
            # from the moment Klipper went idle
            self._cal_busy_at = time.monotonic()
        if idle:
            self._idle_was = idle
        if "machine_state_manager" in data:
            self._track_calibration()
            self._track_preprint()
        if "filament_exist" in (data.get("print_task_config") or {}):
            self._track_filament_change()
        for obj in self._feeds:
            if obj in data:
                self._track_feed(obj, data[obj])
        for obj in self._runout_sensors:
            if "filament_detected" in (data.get(obj) or {}):
                self._track_runout(obj, data[obj]["filament_detected"])
        if ACE_OBJECT in data:
            self._track_ace()
        if self.printer.afc and (afc.OBJECT in data or any(
                o in data for o in self._afc_lanes)):
            self._track_afc()
        if self._job_active and self._ch:
            self._track_chamber()
        if self._job_active:
            self._custom_events(data)
        if not self._job_active or ps.get("state") != "printing":
            return
        filename = ps.get("filename") or ""
        if "driver_hot" in self.rows and not self._driver_hot_sent and \
                any(d in data for d in self.printer.drivers):
            temps = {axis: (self._status.get(d) or {}).get("temperature")
                     for d, axis in self.printer.drivers.items()}
            hot = [a for a, t in temps.items()
                   if t is not None and float(t) >= self.driver_hot]
            if hot:
                self._driver_hot_sent = True
                self._spawn(self._send(
                    "driver_hot", self._title("driver_hot"),
                    self._lines(shown(filename), *(
                        f"{a} driver: {temps[a]:.0f} °C"
                        + (f" (alert at {self.driver_hot:.0f} °C)"
                           if a in hot else "")
                        for a in self.printer.drivers.values()
                        if temps[a] is not None)),
                    event={"limit": self.driver_hot, "drivers": [
                        {"name": a, "temperature": float(temps[a]),
                         "hot": a in hot}
                        for a in self.printer.drivers.values()
                        if temps[a] is not None]}))
        if "upcoming_pause" in self.rows and self._job_pauses:
            self._upcoming_pause(filename)
        if self._by_object and not self._objects():
            # No EXCLUDE_OBJECT markers (label objects off): nothing to
            # track per object, so it's reported like a by-layer job
            self._by_object = False
            logging.info("[pushraker] no object markers in %s: "
                         "reported as one job", shown(filename))
        if self._layer1_pd is None:
            # Before anything sent at layer 1, so its text and its
            # template's job.time see the same time left
            layer = (ps.get("info") or {}).get("current_layer")
            if layer is not None and int(layer) >= 1:
                self._layer1_pd = float(ps.get("print_duration") or 0.)
        if not self._pp_sent:
            # Layer 1 began: the start routine is over, even if a chosen
            # calibration was skipped (a toolhead already calibrated)
            layer = (ps.get("info") or {}).get("current_layer")
            if layer is not None and int(layer) >= 1:
                self._preprint_done(filename)
        if "layer_started" in self.rows and not self._layer_started_sent:
            # Layer 1 begins once the start routine (homing, bed mesh,
            # flow calibration) is over: time to watch the first layer
            layer = (ps.get("info") or {}).get("current_layer")
            if layer is not None and int(layer) >= 1:
                self._layer_started_sent = True
                self._spawn(self._send(
                    "layer_started", self._title("layer_started"),
                    self._lines(shown(filename), self._time_left())))
        if self._by_object:
            self._track_objects(filename)
        elif "first_layer" in self.rows and not self._first_layer_sent:
            layer = (ps.get("info") or {}).get("current_layer")
            if layer is not None and int(layer) > self.layers_complete:
                self._first_layer_sent = True
                self._spawn(self._send(
                    "first_layer", self._title(
                        "first_layer",
                        ordinal=ORDINALS[self.layers_complete]),
                    self._lines(shown(filename), self._time_left()),
                    event={"layer": self.layers_complete}))
        pct = self._progress() * 100.
        crossed = [m for m in MILESTONES
                   if m <= pct and m not in self._milestones_sent]
        if crossed:
            # Only report the highest one if several were crossed at once
            self._milestones_sent.update(crossed)
            for m in sorted(crossed, reverse=True):
                if f"progress_{m}" in self.rows:
                    self._spawn(self._send(
                        f"progress_{m}", self._title("progress", pct=m),
                        self._lines(shown(filename), self._time_left()),
                        event={"progress": m}, key="progress"))
                    break
        if "status_report" in self.rows:
            self._status_report(filename, pct)

    def _status_report(self, filename: str, pct: float) -> None:
        """Every report_interval minutes of print time (print_duration,
        which Klipper stops while paused), the first one an interval after
        the job started; none at the very end."""
        pd = float(self._status["print_stats"].get("print_duration") or 0.)
        if self._report_next is None:
            self._report_next = pd + self.report_interval * 60.
            return
        if pd < self._report_next or pct >= 100.:
            return
        self._report_next = pd + self.report_interval * 60.
        info = self._status["print_stats"].get("info") or {}
        layer, total = info.get("current_layer"), info.get("total_layer")
        parts = [f"{pct:.0f}% complete"]
        if self._by_object and self._obj_cur:
            parts.append(self._object_info(self._obj_cur)["name"])
        if layer:
            parts.append(f"layer {int(layer)}"
                         + (f" of {int(total)}" if total else ""))
        self._spawn(self._send(
            "status_report", self._title("status_report"),
            self._lines(shown(filename), ", ".join(parts) + ".",
                        self._time_left())))

    def _sliced_at(self, filename: str) -> Optional[datetime.datetime]:
        """When the slicer wrote the file (its header): in UTC when the
        slicer says so, else as written (the slicer's own clock). Runs in a
        thread: it reads the file."""
        if not filename:
            return None
        try:
            fm = self.server.lookup_component("file_manager")
            path = os.path.join(fm.get_directory("gcodes"), filename)
            with open(path, "rb") as f:
                m = RX_SLICED.search(f.read(HEADER_HEAD))
            if m is None:
                return None
            hms = m.group(2).decode()
            at = datetime.datetime.strptime(
                m.group(1).decode() + " " + hms,
                "%Y-%m-%d %H:%M:%S" if hms.count(":") == 2
                else "%Y-%m-%d %H:%M")
            return at.replace(tzinfo=datetime.timezone.utc) \
                if m.group(3) else at
        except Exception as e:
            logging.warning("[pushraker] could not read %s: %s",
                            shown(filename), e)
            return None

    def _is_by_object(self, filename: str) -> bool:
        """Whether the slicer's config block (at the end of the file) says
        the print job is by object. Runs in a thread: it reads the file."""
        if not filename:
            return False
        try:
            fm = self.server.lookup_component("file_manager")
            path = os.path.join(fm.get_directory("gcodes"), filename)
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - CONFIG_TAIL))
                return RX_BY_OBJECT.search(f.read()) is not None
        except Exception as e:
            logging.warning("[pushraker] could not read %s: %s",
                            shown(filename), e)
            return False

    @staticmethod
    def _pieces(f: Any) -> Iterator[Tuple[int, bytes]]:
        """The file in pieces of whole lines, each with where it begins."""
        at = 0
        while True:
            data = f.read(FILE_PIECE)
            if not data:
                return
            # ...up to a line's end
            data += f.readline(FILE_LINE_MAX)
            yield at, data
            at += len(data)

    def _scan_m73(self, filename: str) -> List[Tuple[int, float]]:
        """The slicer's own time-left markers, M73 R<minutes>, with their
        byte offsets (PrusaSlicer, Orca and its forks write one per layer
        or percent). Runs in a thread: it reads the whole file, a piece
        at a time."""
        if not filename:
            return []
        try:
            fm = self.server.lookup_component("file_manager")
            path = os.path.join(fm.get_directory("gcodes"), filename)
            out: List[Tuple[int, float]] = []
            with open(path, "rb") as f:
                for at, data in self._pieces(f):
                    for hit in RX_MAYBE_M73.finditer(b"\n" + data):
                        m = RX_M73.match(hit.group(1))
                        if m:
                            out.append((at + hit.start(), float(m.group(1))))
            return out
        except Exception as e:
            logging.warning("[pushraker] could not read %s: %s",
                            shown(filename), e)
            return []

    def _slicer_settings(self, filename: str) -> Dict[str, str]:
        """The slicer's "; key = value" settings at the end of the file.
        Runs in a thread: it reads the file."""
        if not filename:
            return {}
        try:
            fm = self.server.lookup_component("file_manager")
            path = os.path.join(fm.get_directory("gcodes"), filename)
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - CONFIG_TAIL))
                return tp.slicer_settings(f.read())
        except Exception as e:
            logging.warning("[pushraker] could not read %s: %s",
                            shown(filename), e)
            return {}

    def _scan_pauses(self, filename: str) -> List[Dict[str, Any]]:
        """The pauses the print job's file asks for: [{offset, layer,
        message, kind}], in file order. Runs in a thread: it reads the
        file."""
        if not filename:
            return []
        out: List[Dict[str, Any]] = []
        try:
            fm = self.server.lookup_component("file_manager")
            path = os.path.join(fm.get_directory("gcodes"), filename)
            layer = 0
            m117 = (b"", -10 ** 9)   # last M117 text and where
            with open(path, "rb") as f:
                for at, line in (
                        (begin + hit.start(), hit.group(1))
                        for begin, data in self._pieces(f)
                        for hit in RX_MAYBE.finditer(b"\n" + data)):
                    m = RX_LAYER.match(line)
                    if m:
                        layer = int(m.group(2)) + 1 if m.group(2) else layer + 1
                        continue
                    m = RX_M117.match(line)
                    if m:
                        m117 = (m.group(1).strip(), at)
                        continue
                    if RX_PAUSE_MARK.match(line):
                        if out and at - out[-1]["offset"] <= PAUSE_MERGE:
                            continue
                        out.append(dict(offset=at, layer=layer, message="",
                                        kind=""))
                        continue
                    m = RX_PAUSE_CMD.match(line)
                    if not m:
                        continue
                    kind = ("filament change"
                            if m.group(1).upper() == b"M600" else "")
                    msg = (m.group(3) or b"").strip()
                    if not msg and at - m117[1] <= PAUSE_MERGE:
                        msg = m117[0]
                    text = msg.decode("utf-8", "replace")
                    if out and at - out[-1]["offset"] <= PAUSE_MERGE \
                            and not out[-1]["kind"]:
                        out[-1].update(message=out[-1]["message"] or text,
                                       kind=kind)
                        continue
                    out.append(dict(offset=at, layer=layer, kind=kind,
                                    message=text))
        except Exception as e:
            logging.warning("[pushraker] could not read %s: %s",
                            shown(filename), e)
        if out:
            logging.info("[pushraker] %s has %d pause(s) in the "
                         "file: %s", shown(filename), len(out),
                         ", ".join(f"layer {p['layer']} @{p['offset']}"
                                   for p in out))
        return out

    # ---- pre-print calibrations ----------------------------------------

    def _preprint_seed(self, recovered: bool) -> None:
        """At the job's start: which pre-print calibrations were chosen
        (print_task_config), and so which runs to wait for."""
        self._pp_names, self._pp_pending = [], set()
        self._pp_running, self._pp_sent = None, True
        self._ppw = None
        if getattr(self.printer, "generic_preprint", False) and \
                not recovered:
            # What runs isn't known in advance: watched until layer 1
            self._ppw = preprint.PreprintWatch(self.printer.objects)
            self._pp_sent = False
            return
        cal = self.printer.preprint_calibrations
        if not cal or recovered:
            return
        ptc = self._status["print_task_config"]
        used = list(ptc.get("extruders_used") or [])
        which = list(ptc.get("flow_calib_extruders") or [])
        for flag, name in cal.items():
            if not ptc.get(flag):
                continue
            self._pp_names.append(name)
            per_tool = sorted({i for c, (f, i) in
                               self.printer.preprint_codes.items()
                               if f == flag and i is not None})
            if not per_tool:
                self._pp_pending.add((flag, None))
                continue
            for i in per_tool:
                if (i >= len(which) or which[i]) and \
                        (i >= len(used) or used[i]):
                    self._pp_pending.add((flag, i))
        self._pp_sent = not self._pp_names

    def _preprint_line(self) -> str:
        if not self._pp_names:
            return ""
        # A blank line before it unless the pauses line has one
        return ("" if self._job_pauses else "\n") + \
            "📐 Pre-print calibrations selected: " + \
            ", ".join(self._pp_names) + "."

    def _track_preprint(self) -> None:
        """During the job's start routine: each chosen calibration's
        action_code while it runs, back to idle when done; when none is
        left, they are complete (also when layer 1 begins first)."""
        if self._pp_sent or not self._job_active:
            return
        try:
            action = int(self._status["machine_state_manager"]
                         .get("action_code") or 0)
        except (TypeError, ValueError):
            return
        step = self.printer.preprint_codes.get(action)
        if step is not None:
            self._pp_running = step
            return
        if self._pp_running is None or action != 0:
            return
        self._pp_pending.discard(self._pp_running)
        self._pp_running = None
        if not self._pp_pending:
            self._preprint_done(self._job_filename)

    def _preprint_done(self, filename: str) -> None:
        self._pp_sent = True
        if self._ppw is not None:
            # The generic watch: what ran, with how long; nothing ran,
            # nothing to say
            self._ppw.first_layer()
            self._pp_names = self._ppw.ran()
            self._ppw = None
            if not self._pp_names:
                return
        if cfgmod.PREPRINT_ROW not in self.rows:
            return
        done = ", ".join(self._pp_names)
        self._spawn(self._send(
            cfgmod.PREPRINT_ROW, self._title("preprint_done"),
            self._lines(shown(filename),
                        f"{done} done. Starting the print job.",
                        self._time_left()),
            filename=filename))

    def _pauses_line(self) -> str:
        """For the started notification: how many pauses the file has."""
        ps = self._job_pauses
        if not ps:
            return ""
        layers = [p["layer"] for p in ps if p["layer"]]
        where = ""
        if len(layers) == len(ps):
            where = (f" (layer {layers[0]})" if len(layers) == 1 else
                     " (layers " + ", ".join(str(n) for n in layers) + ")")
        return ("\n⏸️ Print job contains a pause" if len(ps) == 1 else
                f"\n⏸️ Print job contains {len(ps)} pauses") + where + "."

    def _upcoming_pause(self, filename: str) -> None:
        """Upcoming pause: once per pause in the file whose layer is
        known, when the print is this many layers before it (or at layer 1,
        when the pause comes sooner than that)."""
        layer = int(((self._status["print_stats"].get("info") or {})
                     .get("current_layer")) or 0)
        if layer < 1:
            return
        n = len(self._job_pauses)
        for i, p in enumerate(self._job_pauses):
            at = p["layer"]
            if not at or i in self._upcoming_sent:
                continue
            if layer >= at:
                # Already at it: the pause itself is reported
                self._upcoming_sent.add(i)
                continue
            left = at - layer
            if left > self.upcoming_layers:
                continue
            self._upcoming_sent.add(i)
            layers = f"{left} layer" + ("" if left == 1 else "s")
            line = ("Upcoming pause" + (f" {i + 1} of {n}" if n > 1 else "")
                    + f" at layer {at}, in {layers}.")
            self._spawn(self._send(
                "upcoming_pause", self._title("upcoming_pause", left=layers),
                self._lines(shown(filename), line),
                event={"layer": layer, "layers_left": left,
                       "layers_before": self.upcoming_layers,
                       "pause": {"number": i + 1, "layer": at}}))

    def _file_pause(self, position: Any) -> Optional[int]:
        """Index of the file's pause the print job stopped at, if the file
        position is just past one of them and it hasn't been reported."""
        try:
            pos = int(position)
        except (TypeError, ValueError):
            return None
        for i, p in enumerate(self._job_pauses):
            if i not in self._pauses_seen and \
                    p["offset"] <= pos <= p["offset"] + PAUSE_WINDOW:
                return i
        return None

    def _track_runout(self, sensor: str, detected: Any) -> None:
        """A runout sensor's filament_detected: when it goes from filament
        to none, the time (a pause soon after is "Filament ran out")."""
        was = self._runout_state.get(sensor)
        now = detected if isinstance(detected, bool) else None
        if was is True and now is False:
            self._runout_at[sensor] = time.monotonic()
        self._runout_state[sensor] = now

    async def _pause_reason(self) -> Dict[str, str]:
        """Why the print job paused, when something says so: event.reason
        (empty when unknown), .reason_source and .reason_detail. The first
        that answers: what a macro said just before (notify_pause), an
        MMU's own reason (Happy Hare, AFC), a runout sensor that lost its
        filament just before, a Klipper error in the console just
        before."""
        now = time.monotonic()
        out = {"reason": "", "reason_source": "", "reason_detail": ""}

        def found(reason: str, source: str, detail: str = ""
                  ) -> Dict[str, str]:
            reason = " ".join(str(reason).split()).rstrip(". ")
            if len(reason) > PAUSE_REASON_MAX:
                reason = reason[:PAUSE_REASON_MAX - 1].rstrip() + "…"
            return {"reason": reason, "reason_source": source,
                    "reason_detail": detail}
        said, self._pause_said = self._pause_said, None
        if said is not None and now - said[0] <= PAUSE_REASON_WAIT:
            return found(said[1], "macro")
        objs: Dict[str, Any] = {
            s: ["filament_detected", "enabled"] for s in self._runout_sensors}
        if self._afc_on:
            objs["AFC"] = ["message", "error_state"]
        if self._hh_on:
            objs["mmu"] = ["reason_for_pause", "is_paused", "print_state"]
        state = await self._query(objs) if objs else {}
        # Happy Hare says why it paused, in words for people
        mmu = state.get("mmu") or {}
        why = str(mmu.get("reason_for_pause") or "").strip()
        if why and (mmu.get("is_paused") or str(
                mmu.get("print_state") or "").startswith("pause")):
            return found(why, "happy_hare")
        afc = state.get("AFC") or {}
        msg = afc.get("message")
        text = str((msg or {}).get("message") or "") \
            if isinstance(msg, dict) else str(msg or "")
        kind = str((msg or {}).get("type") or "") \
            if isinstance(msg, dict) else ""
        if text and (afc.get("error_state") or kind == "error"):
            return found(text, "afc")
        # A runout sensor that went from filament to none just before (the
        # latest first), and is still on and still empty
        for s, at in sorted(self._runout_at.items(), key=lambda x: -x[1]):
            st = state.get(s) or self._status.get(s) or {}
            if now - at <= RUNOUT_PAUSE_WINDOW and \
                    st.get("enabled", True) and \
                    st.get("filament_detected") is False:
                return found("Filament ran out", "runout_sensor",
                             s.split(" ", 1)[1])
        for at, line in reversed(self._console_errors):
            if now - at <= PAUSE_CONSOLE_WAIT and line:
                return found(line, "console")
        return out

    async def _unplanned_pause(self, filename: str) -> None:
        """Print paused, not planned in the file: with why, when known."""
        why = await self._pause_reason()
        line = ""
        if why["reason"]:
            line = f"Why: {why['reason']}" + (
                f" ({why['reason_detail']})" if why["reason_detail"]
                else "") + "."
        event = {"planned": False, **why}
        if why["reason_source"] == "runout_sensor":
            # Filament ran out: the empty spool instead of the camera
            row = await self._runout_row()
            await self._send_parts("paused", [(
                self._title("paused"), self._lines(shown(filename), line),
                [row])], event=event, spool_instead=True)
            return
        await self._send("paused", self._title("paused"),
                         self._lines(shown(filename), line),
                         delay=PAUSE_SNAPSHOT_DELAY, event=event)

    async def _runout_row(self) -> Dict[str, Any]:
        """The toolhead in use, drawn as an empty spool in its filament's
        colour, with its name when known."""
        m = RX_EXTRUDER.fullmatch(await self._current_extruder())
        ch = int(m.group(1) or 0) if m else 0
        ptc = self._status.get("print_task_config") or {}
        ids = list(ptc.get("filament_spool_id") or [])
        sid = ids[ch] if ch < len(ids) else 0
        spool = await self._spool(sid) if sid and self._spoolman_active() \
            else None
        name = self._spool_name(spool) or self._printer_filament(ptc, ch)
        return dict(toolhead=self._toolhead(ch), word="Ran out.",
                    status="red", needs="", remaining=0., full=None,
                    colour=self._spool_colour(spool, ch), name=name)

    async def _file_pause_alert(self, filename: str) -> None:
        state = await self._query({"virtual_sdcard": ["file_position"]})
        pos = (state.get("virtual_sdcard") or {}).get("file_position")
        i = self._file_pause(pos)
        if i is None:
            await self._unplanned_pause(filename)
            return
        self._pauses_seen.add(i)
        p = self._job_pauses[i]
        n = len(self._job_pauses)
        what = (f"Pause {i + 1} of {n}" if n > 1 else "Pause") + (
            f" at layer {p['layer']}" if p["layer"] else "") + (
            " for a filament change" if p["kind"] else "")
        line = f"{what}, as planned in the print job."
        if p["message"]:
            line += f' "{p["message"]}"'
        # Print paused, planned: its default template sends it at the
        # highest priority (the file wants something from you)
        await self._send("paused", self._title("file_pause"),
                         self._lines(shown(filename), line,
                                     "Waiting for you to resume…"),
                         delay=PAUSE_SNAPSHOT_DELAY,
                         event={"planned": True, "pause": {
                             "number": i + 1, "layer": p["layer"] or None,
                             "kind": p["kind"] or "pause",
                             "message": p["message"] or None}})

    def _objects(self) -> List[str]:
        return [str(o.get("name") or "") for o in
                self._status["exclude_object"].get("objects") or []]

    def _object_line(self, name: str) -> str:
        """'Object 2 of 3: Assembly' for a notification body."""
        o = self._object_info(name)
        where = f"Object {o['number']} of {o['count']}" if o["number"] \
            else "Object"
        return f"{where}: {o['name']}"

    def _object_info(self, name: str) -> Dict[str, Any]:
        """An object's name as shown (Orca's <model>_id_<n>_copy_<m> as the
        model, numbered when it's on the plate more than once), its number
        and how many objects there are."""
        objects = self._objects()
        n = objects.index(name) + 1 if name in objects else 0
        # Orca names objects <model>_id_<n>_copy_<m>; show the model, and
        # a number when the same model is on the plate more than once
        pretty = name
        m = RX_OBJECT_NAME.match(name)
        if m:
            base = m.group(1)
            same = [o for o in objects
                    if (RX_OBJECT_NAME.match(o) or m).group(1) == base]
            pretty = f"{base} #{same.index(name) + 1}" if len(same) > 1 \
                else base
        return {"name": pretty, "number": n or None, "count": len(objects)}

    def _track_objects(self, filename: str) -> None:
        """Print-by-object: report an object's first layers and its
        completion. Layer numbers run on across the objects (Orca), so an
        object's layer is counted from the layer it began on; a new object
        beginning means the previous one is complete."""
        ex = self._status["exclude_object"]
        cur = ex.get("current_object") or None
        layer = int((self._status["print_stats"].get("info") or {})
                    .get("current_layer") or 0)
        if cur and cur != self._obj_cur:
            prev = self._obj_cur
            self._obj_cur = cur
            if cur not in self._obj_start and \
                    self._ps_state() == "printing":
                self._custom_fire("object", {
                    "object": self._object_info(cur),
                    "previous_object": self._object_info(prev)
                    if prev else None})
            self._obj_start.setdefault(cur, layer)
            if prev is not None and prev != cur and \
                    prev not in (ex.get("excluded_objects") or []):
                self._object_done(prev, filename)
        cur = self._obj_cur
        if not cur or "first_layer" not in self.rows or \
                cur in self._obj_first_sent or \
                cur in (ex.get("excluded_objects") or []):
            return
        if self.first_layer_objects != "each" and self._first_layer_sent:
            return
        if layer - self._obj_start.get(cur, layer) >= self.layers_complete:
            self._obj_first_sent.add(cur)
            self._first_layer_sent = True
            self._spawn(self._send(
                "first_layer",
                self._title("first_layer",
                            ordinal=ORDINALS[self.layers_complete]),
                self._lines(shown(filename), self._object_line(cur),
                            self._time_left()),
                event={"layer": self.layers_complete,
                       "object": self._object_info(cur)}))

    def _object_done(self, name: str, filename: str) -> None:
        if "complete" not in self.rows or self.complete_objects != "each":
            return
        self._spawn(self._send(
            "complete", self._title("object_complete"),
            self._lines(shown(filename), self._object_line(name),
                        self._time_left()),
            event={"object": self._object_info(name)}))

    def _get_gcode_bytes(self, filename: str) -> Tuple[Any, Any]:
        if not filename:
            return (None, None)
        try:
            fm = self.server.lookup_component("file_manager")
            meta = self._meta(filename, fm)
            return (meta.get("gcode_start_byte"), meta.get("gcode_end_byte"))
        except Exception as e:
            logging.warning("[pushraker] metadata lookup failed: %s",
                            e)
            return (None, None)

    def _progress(self) -> float:
        # Same calculation as Fluidd's default ("file relative"), which is
        # also what the Snapmaker app shows.
        sd = self._status["virtual_sdcard"]
        start, end = self._gcode_bytes
        pos = sd.get("file_position")
        if start is not None and end is not None and pos is not None:
            if pos <= start:
                return 0.
            if pos >= end:
                return 1.
            if end > start:
                return (pos - start) / (end - start)
        return float(sd.get("progress") or 0.)

    # ---- power loss ----------------------------------------------------

    @staticmethod
    def _uptime() -> Optional[float]:
        try:
            with open(UPTIME_PATH) as f:
                return float(f.read().split()[0])
        except Exception:
            return None

    @classmethod
    def _booted_recently(cls) -> bool:
        up = cls._uptime()
        return up is not None and up < BOOT_WINDOW

    @staticmethod
    def _boot_id() -> str:
        """This boot's ID (a new one at every boot), "" where there is
        none."""
        try:
            with open(BOOT_ID_PATH) as f:
                return f.read().strip()
        except Exception:
            return ""

    async def _check_printer_on(self) -> None:
        """Printer on: Klipper's first ready after the printer was
        switched on. A Moonraker that starts later (a restart, an update)
        is not the printer coming on; nor is one that restarts soon after
        boot, when this boot had its notification already."""
        up = self._uptime()
        if up is None or up >= BOOT_WINDOW:
            return
        bid = self._boot_id()
        self._low_load()
        if bid:
            if bid == self._boot_seen:
                return
            self._boot_seen = bid
            self._low_save()
        if "printer_on" not in self.rows:
            return
        ago = uptime_text(up)
        await self._send("printer_on", self._title("printer_on"),
                         f"The printer booted {ago} ago.",
                         event={"uptime": ago})

    async def _check_power_loss(self) -> None:
        # pl_env_valid is set once the MCUs have reported their saved
        # state, which can take a while after klippy_ready.
        deadline = time.monotonic() + PL_WAIT_TIME
        while time.monotonic() < deadline:
            result = await self._query({"virtual_sdcard": ["pl_env_valid"]})
            if (result.get("virtual_sdcard") or {}).get("pl_env_valid"):
                break
            await asyncio.sleep(2.)
        else:
            return
        filename = ""
        env_path = next((p for p in self.printer.power_loss_env_paths
                         if os.path.isfile(p)), None)
        if env_path is not None:
            try:
                with open(env_path, "r") as f:
                    filename = os.path.basename(
                        json.load(f).get("file_path") or "")
            except Exception as e:
                logging.warning("[pushraker] power-loss file "
                                "unreadable: %s", e)
        self._pl_file = filename
        details = "Print interrupted by power loss. " \
            "Resume is available on the touchscreen."
        await self._send("power_loss", self._title("power_loss"),
                         f"{shown(filename)}\n{details}" if filename else details,
                         camera_wait=PL_CAMERA_WAIT,
                         event={"file": shown(filename)})

    async def _check_interrupted(self) -> None:
        """Zmod, Kiln OS, the FLSUN T1: the print job a power cut (or a
        crash) interrupted, from the firmware's own record, and how to
        resume it there."""
        try:
            info = await self.printer.interrupted_print(self._query)
        except Exception as e:
            logging.warning("[pushraker] print recovery record "
                            "unreadable: %s", e)
            return
        if not info:
            return
        filename = info["file"]
        self._pl_file = filename
        z = "%.2f" % info["z"] if info.get("z") is not None else ""
        took = format_duration(info["duration"]) \
            if info.get("duration") else ""
        details = "Print interrupted by power loss or a crash" + \
            (f" at Z {z} mm" if z else "") + \
            (f" after {took}" if took else "") + \
            f". {info['resume']} Don't move the bed or the toolhead first."
        await self._send("power_loss", self._title("power_loss"),
                         f"{shown(filename)}\n{details}" if filename
                         else details,
                         camera_wait=PL_CAMERA_WAIT,
                         event={"file": shown(filename), "z": z,
                                "duration": took,
                                "resume": info["resume"]})

    # ---- Spoolman: filament checks ----------------------------------------
    #
    # Toolheads are numbered 1-4 for people; channels are 0-3. The slicer's
    # filaments (T0..) are mapped to channels by print_task_config's
    # extruder_map_table, and each channel's Spoolman spool is in
    # filament_spool_id. Only toolheads the print uses are checked.
    #
    #  * filament_short: a toolhead has not enough filament for the rest of
    #    the print (red), or only just enough (orange, within FILAMENT_CLOSE).
    #    Checked at print start (one notification for all toolheads at risk)
    #    and every FILAMENT_POLL during the print (only when a toolhead gets
    #    worse than already reported). Nothing is sent when all is fine.
    #  * filament_low: a spool is down to filament_low_percent of a full
    #    spool or filament_low_grams, whichever comes first. Once per spool
    #    (remembered across restarts) until it is refilled or replaced.
    #  * spool_switch: the printer refilled from another toolhead.

    def _spoolman_active(self) -> bool:
        return bool(self.spoolman_url) and any(
            r in self.rows for r in SPOOLMAN_ROWS)

    def _start_filament_watch(
        self, filename: str, progress: float, check_start: bool
    ) -> None:
        self._job_map = list(
            self._status["print_task_config"].get("extruder_map_table") or [])
        self._job_ptc = dict(self._status["print_task_config"])
        self._job_tools = set()
        self._job_weights = {}
        self._switched_to = set()
        self._slot_empty_sent = set()
        self._job_progress0 = progress
        self._spool_start = {}
        self._spool_now = {}
        self._tool_spools = {}
        self._filament_job += 1
        self._spawn(self._filament_watch(
            self._filament_job, filename, progress, check_start))

    async def _spool(self, spool_id: int) -> Optional[Dict[str, Any]]:
        if not spool_id:
            return None
        try:
            http = self.server.lookup_component("http_client")
            resp = await http.get(
                f"{self.spoolman_url}/api/v1/spool/{spool_id}",
                enable_cache=False)
            if resp.status_code == 200:
                return resp.json()
            logging.warning("[pushraker] Spoolman spool %d: HTTP "
                            "%s", spool_id, resp.status_code)
        except Exception as e:
            logging.warning("[pushraker] Spoolman spool %d: %s",
                            spool_id, e)
        return None

    @staticmethod
    def _remaining(spool: Optional[Dict[str, Any]]) -> Optional[float]:
        r = (spool or {}).get("remaining_weight")
        return float(r) if isinstance(r, (int, float)) else None

    @staticmethod
    def _full_weight(spool: Optional[Dict[str, Any]]) -> Optional[float]:
        """A full spool's filament weight: the spool's own initial weight,
        else the filament's net weight."""
        sp = spool or {}
        for w in (sp.get("initial_weight"),
                  (sp.get("filament") or {}).get("weight")):
            if isinstance(w, (int, float)) and w > 0:
                return float(w)
        return None

    @staticmethod
    def _toolhead(channel: int) -> str:
        return f"Toolhead {channel + 1}"

    @staticmethod
    def _spool_name(spool: Optional[Dict[str, Any]]) -> str:
        fil = (spool or {}).get("filament") or {}
        vendor = (fil.get("vendor") or {}).get("name") or ""
        fname = fil.get("name") or fil.get("material") or ""
        # Spoolman filament names often already start with the vendor
        if vendor and fname.lower().startswith(vendor.lower()):
            vendor = ""
        return " ".join(x for x in (vendor, fname) if x)

    def _spool_colour(self, spool: Optional[Dict[str, Any]],
                      ch: int) -> Any:
        """The filament's colour for the picture: one RGB, or a list of
        them for a multi-colour filament (Spoolman's multi_color_hexes,
        else the printer's filament_color_multi), falling back to the
        single colour (Spoolman's color_hex, the printer's rgba)."""
        if images is None:
            return None
        fil = (spool or {}).get("filament") or {}
        multi = [images.parse_hex(v) for v in
                 str(fil.get("multi_color_hexes") or "").split(",") if v]
        multi = [c for c in multi if c]
        if len(multi) > 1:
            return multi
        single = images.parse_hex(fil.get("color_hex"))
        if single:
            return single
        if multi:
            return multi[0]
        ptc = self._job_ptc or self._status["print_task_config"]
        pm = list(ptc.get("filament_color_multi") or [])
        if ch < len(pm) and isinstance(pm[ch], dict):
            cols = [images.parse_hex(v) for v in (pm[ch].get("colors") or [])]
            cols = [c for c in cols if c]
            if len(cols) > 1:
                return cols
            if cols:
                return cols[0]
        cols = list(ptc.get("filament_color_rgba") or [])
        if ch < len(cols):
            return images.parse_hex(cols[ch])
        return None

    @staticmethod
    def _cap(text: str, cap: Optional[int]) -> str:
        if cap is None or len(text) <= cap:
            return text
        return text[:max(1, cap - 1)].rstrip() + "…"

    @staticmethod
    def _printer_filament(ptc: Dict[str, Any], ch: int) -> str:
        """The filament as the printer knows it (no Spoolman): vendor and
        type, e.g. "Elegoo PLA"."""
        parts = []
        for k in ("filament_vendor", "filament_type"):
            v = list(ptc.get(k) or [])
            val = str(v[ch]).strip() if ch < len(v) else ""
            if val and val.upper() != "NONE":
                parts.append(val)
        return " ".join(parts)

    def _desc(self, ch: int, name: str, sid: int,
              cap: Optional[int] = None) -> str:
        inner = ", ".join(x for x in (self._cap(name, cap),
                                      f"spool #{sid}" if sid else "") if x)
        return f"{self._toolhead(ch)} ({inner})" if inner \
            else self._toolhead(ch)

    def _needed_grams(self, filename: str) -> Dict[int, float]:
        """Slicer filament weight per slicer filament (T0..)."""
        try:
            fm = self.server.lookup_component("file_manager")
            meta = self._meta(filename, fm)
        except Exception:
            return {}
        weights = meta.get("filament_weight")
        if isinstance(weights, (int, float)):
            weights = [weights]
        if not isinstance(weights, list):
            total = meta.get("filament_weight_total")
            weights = [total] if total else []
        return {i: float(w) for i, w in enumerate(weights)
                if isinstance(w, (int, float)) and w > 0}

    def _nozzle(self, ch: int) -> Tuple[Any, Any]:
        ex = self.printer.extruders
        st = self._status.get(ex[ch] if ch < len(ex) else "") or {}
        return st.get("nozzle_diameter"), st.get("nozzle_volume_type")

    @staticmethod
    def _colour_multi(src: Dict[str, Any], c: int) -> Any:
        """The printer compares colours on filament_color_multi (the whole
        set, for multi-colour filaments); older firmware has only
        filament_color_rgba."""
        multi = list(src.get("filament_color_multi") or [])
        if c < len(multi) and isinstance(multi[c], dict) and multi[c]:
            return multi[c]
        rgba = list(src.get("filament_color_rgba") or [])
        return {"colors": [str(rgba[c])[:6].upper()]} if c < len(rgba) \
            else None

    def _refill_check(self, ptc: Dict[str, Any], ch: int, c: int,
                      src: Dict[str, Any]) -> Tuple[bool, str]:
        """Whether the printer may refill `ch` from `c`, as
        print_task_config.py (cmd_INNER_AUTO_REPLENISH_FILAMENT) decides
        it, and if not, why, in words for the notification ("" when `c`
        isn't even the same material, which isn't worth a line)."""
        def field(d: Dict[str, Any], k: str, i: int) -> str:
            v = list(d.get(k) or [])
            return str(v[i]).strip() if i < len(v) else ""
        exist = list(ptc.get("filament_exist") or [])
        if c < len(exist) and not exist[c]:
            return False, ""
        same_type = field(ptc, "filament_type", c).lower() == \
            field(src, "filament_type", ch).lower() != ""
        nd, nv = self._nozzle(ch)
        cd, cv = self._nozzle(c)
        if nd is not None and cd is not None and (nd != cd or nv != cv):
            return False, (f"nozzle {cd} vs {nd} mm" if nd != cd
                           else f"{cv or 'other'} nozzle vs {nv or 'other'}"
                           ) if same_type else ""
        if field(ptc, "filament_vendor", c).upper() in ("", "NONE"):
            return False, ("no filament info set on the printer (vendor "
                           "NONE)" if same_type else "")
        for k, what in (("filament_vendor", "vendor"),
                        ("filament_type", "type"),
                        ("filament_sub_type", "sub-type")):
            if field(ptc, k, c).lower() != field(src, k, ch).lower():
                return False, (f"different {what} ({field(ptc, k, c) or 'none'}"
                               f" vs {field(src, k, ch) or 'none'})"
                               if same_type else "")
        if not ptc.get("replenish_ignore_color") and \
                self._colour_multi(ptc, c) != self._colour_multi(src, ch):
            return False, "colour differs (refill needs an exact match)"
        return True, ""

    def _backups(self, ptc: Dict[str, Any], ch: int,
                 attrs_from: Optional[Dict[str, Any]] = None) -> List[int]:
        """Channels the printer can refill `ch` from, in the order it would
        use them (each one refilled from in turn as the one before runs
        out). `attrs_from` gives `ch`'s own filament (e.g. as it was at
        print start, before it ran out).

        print_task_config.py (cmd_INNER_AUTO_REPLENISH_FILAMENT): same
        nozzle, a vendor set (not NONE), vendor, type and sub-type equal.
        Of those, the first exact colour match (filament_color_multi) in
        toolhead order; else, with "ignore colour", the nearest first
        colour (Rec. 601 weighted RGB distance). When that spool runs out,
        the next is chosen the same way from it."""
        if not ptc.get("auto_replenish_filament"):
            return []
        ignore = bool(ptc.get("replenish_ignore_color"))

        def first_colour(src: Dict[str, Any], c: int) -> str:
            m = self._colour_multi(src, c) or {}
            cols = list(m.get("colors") or [])
            return str(cols[0]).upper()[:6] if cols else ""

        def distance(a: str, b: str) -> float:
            try:
                d = [int(a[i:i + 2], 16) - int(b[i:i + 2], 16)
                     for i in (0, 2, 4)]
            except ValueError:
                return float("inf")
            return ((0.299 * d[0]) ** 2 + (0.587 * d[1]) ** 2
                    + (0.114 * d[2]) ** 2) ** 0.5
        ids = list(ptc.get("filament_spool_id") or [])
        src = attrs_from or ptc
        relaxed = dict(ptc, replenish_ignore_color=True)
        left = [c for c in range(len(ids)) if c != ch
                and self._refill_check(relaxed, ch, c, src)[0]]
        order: List[int] = []
        cur_src, cur = src, ch
        while left:
            exact = [c for c in left if self._colour_multi(ptc, c)
                     == self._colour_multi(cur_src, cur)]
            if exact:
                pick = exact[0]
            elif ignore:
                tc = first_colour(cur_src, cur)
                pick = min(left, key=lambda c: (
                    distance(first_colour(ptc, c), tc), c))
            else:
                break
            order.append(pick)
            left.remove(pick)
            cur_src, cur = ptc, pick
        return order

    def _refill_blockers(self, ptc: Dict[str, Any], ch: int,
                         attrs_from: Optional[Dict[str, Any]] = None
                         ) -> List[Tuple[int, str]]:
        """Toolheads with the same material as `ch` that the printer will
        not refill from, and why: the moment to fix it is now."""
        src = attrs_from or ptc
        ids = list(ptc.get("filament_spool_id") or [])
        out = []
        for c in range(len(ids)):
            if c == ch:
                continue
            ok, why = self._refill_check(ptc, ch, c, src)
            if not ok and why:
                out.append((c, why))
        return out

    @staticmethod
    def _status_of(remaining: float, need: float) -> str:
        """red: not enough; orange: enough, but only just; green: fine."""
        if remaining < need:
            return "red"
        if remaining < need + max(FILAMENT_CLOSE_G, need * FILAMENT_CLOSE):
            return "orange"
        return "green"

    def _seen(self, sid: int, remaining: Optional[float]) -> None:
        """Spoolman's weight for a spool, as read during the job."""
        if not sid or remaining is None or remaining <= 0:
            return
        self._spool_start.setdefault(sid, remaining)
        self._spool_now[sid] = remaining

    def _used(self) -> Optional[Dict[int, float]]:
        """Grams each spool lost since the job started, or None if Spoolman
        isn't tracking usage (nothing used yet well into the print)."""
        used = {sid: max(0., g - self._spool_now.get(sid, g))
                for sid, g in self._spool_start.items()}
        if sum(used.values()) < USAGE_MIN_G and \
                self._progress() > USAGE_GRACE:
            return None
        return used

    def _need_now(self, ch: int) -> Optional[float]:
        """Grams the rest of the print job still needs from channel `ch`:
        the slicer's total for the slicer filaments on it now, minus what
        their spools (including refill spools they moved from) used since
        the job started, per Spoolman. None when that can't be measured:
        no slicer weights, Spoolman not tracking usage, or the watch began
        partway through the job (e.g. power-loss recovery)."""
        if not self._job_weights or \
                self._job_progress0 > RECOVERY_MIN_PROGRESS:
            return None
        used = self._used()
        if used is None:
            return None
        emap = self._job_map or []
        tools = [t for t in self._job_weights
                 if (emap[t] if t < len(emap) else t) == ch]
        if not tools:
            return None
        total = sum(self._job_weights[t] for t in tools)
        spools: Set[int] = set()
        for t in tools:
            spools |= self._tool_spools.get(t, set())
        return max(0., total - sum(used.get(sid, 0.) for sid in spools))

    # -- low-spool memory (once per spool until it is refilled) --

    def _low_load(self) -> Dict[str, float]:
        if self._low_sent is None:
            if (not os.path.exists(self._low_path)
                    and os.path.exists(self._old_low_path)):
                try:
                    os.replace(self._old_low_path, self._low_path)
                except OSError:
                    pass
            try:
                with open(self._low_path) as f:
                    data = json.load(f)
                self._low_sent = {str(k): float(v) for k, v in
                                  (data.get("low_sent") or {}).items()}
                self._boot_seen = str(data.get("boot") or "")
                th = data.get("thread")
                if self._thread is None and isinstance(th, dict) and \
                        th.get("id") and "file" in th:
                    self._thread = {"id": str(th["id"]),
                                    "file": str(th["file"])}
            except Exception:
                self._low_sent = {}
        return self._low_sent

    def _low_save(self) -> None:
        try:
            tmp = self._low_path + ".tmp"
            state = {"low_sent": self._low_sent or {}}
            if self._thread:
                state["thread"] = self._thread
            if self._boot_seen:
                state["boot"] = self._boot_seen
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, self._low_path)
        except Exception as e:
            logging.warning("[pushraker] can't save %s: %s",
                            self._low_path, e)

    def _low_threshold(self, full: Optional[float]) -> float:
        """Whichever comes first: % of a full spool, or grams."""
        pct = (self.filament_low_percent / 100. * full
               if self.filament_low_percent and full else 0.)
        return max(pct, self.filament_low_grams or 0.)

    def _low_mark(self, sid: int) -> None:
        self._low_load()[str(sid)] = time.time()
        self._low_save()

    async def _check_low(
        self, ptc: Dict[str, Any], ch: int, sid: int,
        spool: Optional[Dict[str, Any]], remaining: float,
        needs: Dict[int, float], at_start: bool = False
    ) -> Optional[Dict[str, Any]]:
        """The spool if it just went below the running-low threshold (sent
        together with the others from the same check, see _low_alert). At
        the start of a print job, also a spool that was reported before:
        it may not have been in the printer, or printed with, for weeks."""
        if remaining <= 0:
            return None         # amount unknown
        sent = self._low_load()
        thr = self._low_threshold(self._full_weight(spool))
        key = str(sid)
        if at_start and thr and remaining <= thr:
            self._low_mark(sid)
            if "filament_low" not in self.rows:
                return None
            return await self._issue(ptc, ch, sid, spool, remaining,
                                     needs.get(ch) or 0., needs)
        if key in sent and (not thr or remaining > thr):
            # Refilled, re-weighed or replaced: may alert again later
            del sent[key]
            self._low_save()
            return None
        if not thr or remaining > thr or key in sent:
            return None
        self._low_mark(sid)
        if "filament_low" not in self.rows:
            return None
        # With refill on, the spools the printer would refill it from
        return await self._issue(ptc, ch, sid, spool, remaining,
                                 needs.get(ch) or 0., needs)

    @staticmethod
    def _enough(it: Dict[str, Any]) -> bool:
        return it["rem"] >= it["need"]

    def _low_need_line(self, it: Dict[str, Any]) -> str:
        """Running low isn't running out: say whether this print fits."""
        return (f"This print needs ~{it['need']:.0f} g: "
                + ("enough is left for it." if self._enough(it)
                   else "more than is left."))

    def _low_text(self, it: Dict[str, Any], cap: Optional[int]) -> str:
        left = (f"{it['rem']:.0f} of {it['full']:.0f} g left" if it["full"]
                else f"{it['rem']:.0f} g left")
        lines = [f"{self._desc(it['ch'], it['name'], it['sid'], cap)}: "
                 f"{left}.",
                 self._low_need_line(it) if it["need"] else ""]
        for b in it["backups"]:
            if b.get("ace"):
                lines.append(f"Quad Replenish is on: "
                             f"{self._bdesc(b, cap)}, is an exact match.")
                continue
            lines.append(
                f"Refill is on: {self._bdesc(b, cap)}"
                + (f", {b['rem']:.0f} g left" if b["rem"] > 0
                   else ", amount left unknown")
                + f", is {self._match_text(b)}.")
        if not it["backups"] and it["refill_on"]:
            lines.append("Refill is on. " + (
                "No exact match spool for refill found on printer."
                if it["exact"] else
                "No compatible spool for refill found on printer."))
        if not it["backups"]:
            lines.extend(self._ace_none_lines(it["ch"]))
        lines.extend(self._blocker_lines(it))
        return self._lines(*lines)

    @staticmethod
    def _match_text(b: Dict[str, Any]) -> str:
        return ("an exact match" if b.get("exact") else
                "an inexact match (same filament, different colour)")

    def _blocker_lines(self, it: Dict[str, Any]) -> List[str]:
        return [f"Won't refill from {self._toolhead(c)}: {why}."
                for c, why in it.get("blockers") or []]

    def _low_row(self, it: Dict[str, Any]) -> Dict[str, Any]:
        """Like the not-enough picture (with the refill spool, or a note
        that there is none), worded as running low."""
        row = self._issue_row(dict(it, status="orange"))
        row.update(word="Running low.",
                   needs=((f"Needs ~{it['need']:.0f} g, "
                           + ("enough left." if self._enough(it)
                              else "more than left."))
                          if it["need"] else ""))
        for r in row.get("refills") or []:
            r["status"] = "ink" if not it["need"] else r["status"]
        return row

    async def _low_alert(self, items: List[Optional[Dict[str, Any]]]) -> None:
        """Spools that went below the threshold in the same check: one
        notification, in toolhead order (split only if the service's
        length limit requires it)."""
        lows = sorted((it for it in items if it), key=lambda i: i["ch"])
        if not lows:
            return
        title = self._title("filament_low") if len(lows) == 1 else \
            self._title("filament_lows", n=len(lows))
        await self._send_parts("filament_low", None, packer=(
            title, "", lows, self._low_text, self._low_row),
            event_fn=self._issues_event("", len(lows)))

    # -- not enough filament --

    async def _issue(
        self, ptc: Dict[str, Any], ch: int, sid: int,
        spool: Optional[Dict[str, Any]], remaining: float, need: float,
        needs: Dict[int, float]
    ) -> Dict[str, Any]:
        """Everything a not-enough notification says about one toolhead,
        including the spools the printer could refill it from."""
        ids = list(ptc.get("filament_spool_id") or [])
        it: Dict[str, Any] = dict(
            ch=ch, sid=sid, name=self._spool_name(spool), rem=remaining,
            full=self._full_weight(spool), colour=self._spool_colour(spool, ch),
            need=need, status=self._status_of(remaining, need),
            refill_on=bool(ptc.get("auto_replenish_filament")),
            exact=not ptc.get("replenish_ignore_color"), backups=[])
        unknown_backup = False
        total = max(0., remaining)

        own_colour = self._colour_multi(self._job_ptc or ptc, ch)
        it["blockers"] = self._refill_blockers(ptc, ch, self._job_ptc or None) \
            if it["refill_on"] else []
        for c in self._backups(ptc, ch, self._job_ptc or None):
            b_sid = ids[c] if c < len(ids) else 0
            b = await self._spool(b_sid)
            b_rem = self._remaining(b)
            if b_rem is None:
                continue
            own = needs.get(c, 0.)
            if b_rem <= 0:
                # Loaded, but Spoolman thinks it's empty: amount unknown
                unknown_backup = True
            elif b_rem - own <= 0:
                # The print needs all of it itself: nothing to spare
                continue
            else:
                total += b_rem - own
            it["backups"].append(dict(
                ch=c, sid=b_sid, name=self._spool_name(b), rem=b_rem,
                full=self._full_weight(b), colour=self._spool_colour(b, c),
                own=own, exact=self._colour_multi(ptc, c) == own_colour))
        # multiACE: the slots Quad Replenish would reload from, before the
        # other toolheads (quad_first, the default) or after them. Their
        # amounts are not known here.
        ace_backups = self._ace_backups(ch)
        if ace_backups:
            unknown_backup = True
            it["backups"] = (ace_backups + it["backups"]
                             if self._ace().get("quad_first", True)
                             else it["backups"] + ace_backups)
        it["total"] = total
        it["together"] = self._status_of(total, need)
        it["unknown_backup"] = unknown_backup
        if unknown_backup and it["together"] != "green":
            it["together"] = "orange"
        if remaining <= 0:
            it["status"] = "unknown"
        return it

    def _issue_text(self, it: Dict[str, Any], cap: Optional[int]) -> str:
        desc = self._desc(it['ch'], it['name'], it['sid'], cap)
        if it["status"] == "unknown":
            lines = [f"{desc}: amount of filament left is unknown (Spoolman "
                     f"shows {it['rem']:.0f} g). Needs ~{it['need']:.0f} g."]
        else:
            what = ("not enough filament." if it["status"] == "red"
                    else "remaining filament may be insufficient.")
            lines = [f"{desc}: {what} Needs ~{it['need']:.0f} g, "
                     f"{it['rem']:.0f} g left."]
        if it["backups"]:
            for b in it["backups"]:
                if b.get("ace"):
                    lines.append(f"Quad Replenish is on: "
                                 f"{self._bdesc(b, cap)}, is an exact match.")
                    continue
                lines.append(
                    f"Refill is on: {self._bdesc(b, cap)}"
                    + (f", {b['rem']:.0f} g left" if b["rem"] > 0
                       else ", amount left unknown")
                    + f", is {self._match_text(b)}." + (
                        f" This print also needs ~{b['own']:.0f} g from it."
                        if b["own"] and b["rem"] > 0 else ""))
            unknown = it["unknown_backup"] or it["status"] == "unknown"
            if unknown and it["together"] == "green":
                lines.append(f"Together at least {it['total']:.0f} g: "
                             "enough for this print.")
            elif unknown:
                lines.append(f"Together {it['total']:.0f} g plus an unknown "
                             "amount: may be insufficient.")
            else:
                lines.append(f"Together {it['total']:.0f} g: " + {
                    "green": "enough for this print.",
                    "orange": "may be insufficient.",
                    "red": "still not enough."}[it["together"]])
        elif it["refill_on"]:
            lines.append("Refill is on. " + (
                "No exact match spool for refill found on printer."
                if it["exact"] else
                "No compatible spool for refill found on printer."))
        if not it["backups"]:
            lines.extend(self._ace_none_lines(it["ch"]))
        lines.extend(self._blocker_lines(it))
        return "\n".join(lines)

    def _issue_row(self, it: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(toolhead=self._toolhead(it["ch"]),
                   word={"red": "Not enough.", "orange": "May be insufficient.",
                         "unknown": "Amount unknown."}[it["status"]],
                   status=it["status"], needs=f"Needs ~{it['need']:.0f} g.",
                   remaining=it["rem"], full=it["full"], colour=it["colour"],
                   name=it["name"], unknown=it["status"] == "unknown")
        if it["backups"]:
            # The whole chain, in the order the printer would use it
            row["refills"] = [dict(
                toolhead=self._blabel(b), remaining=b["rem"],
                full=b["full"], colour=b["colour"], name=b["name"],
                status=it["together"],
                unknown=b["rem"] is not None and b["rem"] <= 0,
                match="Exact match" if b.get("exact") else "Inexact match")
                for b in it["backups"]]
        elif it["refill_on"]:
            blockers = it.get("blockers") or []
            if blockers:
                c, why = blockers[0]
                row["note"] = ["Refill is on.", f"Won't refill from "
                               f"{self._toolhead(c)}:", why]
            else:
                row["note"] = ["Refill is on.",
                               "No exact match spool for" if it["exact"]
                               else "No compatible spool for",
                               "refill found on printer."]
        elif self._ace_head(it["ch"]) is not None:
            row["note"] = self._ace_none_lines(it["ch"])
        return row

    def _issue_event(self, it: Dict[str, Any],
                     cap: Optional[int]) -> Dict[str, Any]:
        """One toolhead in event.issues: the spool, what the print job
        needs, the backups the printer would refill from (in order) and
        what together they hold. label: as the notification writes it."""
        return {
            "label": self._desc(it["ch"], it["name"], it["sid"], cap),
            "extruder": self._ext_name(it["ch"]),
            "name": it["name"] or None, "spool_id": it["sid"] or None,
            "status": it["status"], "grams_left": it["rem"],
            "grams_full": it.get("full"), "grams_needed": it.get("need"),
            "enough": self._enough(it) if it.get("need") else None,
            "refill": bool(it.get("refill_on")),
            "refill_exact": bool(it.get("exact")),
            "backups": [{
                "label": self._bdesc(b, cap), "ace": bool(b.get("ace")),
                "extruder": None if b.get("ace") else self._ext_name(b["ch"]),
                "slot": self._ace_label(*b["ace"]) if b.get("ace") else None,
                "name": b["name"] or None, "spool_id": b.get("sid") or None,
                "grams_left": b["rem"], "grams_full": b.get("full"),
                "also_needed": b["own"] if b.get("own") and b["rem"]
                and b["rem"] > 0 else None,
                "exact": bool(b.get("exact"))}
                for b in it.get("backups") or []],
            "together": {
                "grams": it.get("total"), "status": it.get("together"),
                "unknown": bool(it.get("unknown_backup")
                                or it["status"] == "unknown")},
            "quad_replenish": self._qr_event(it["ch"])
            if not it.get("backups") else None,
            "blockers": [{"extruder": self._ext_name(c), "reason": why}
                         for c, why in it.get("blockers") or []]}

    def _issues_event(self, file: str, count: int) -> Any:
        def make(items: List[Dict[str, Any]], caps: List[Optional[int]],
                 head: str, part: Optional[int], parts: int
                 ) -> Dict[str, Any]:
            return {"file": head or file or None, "count": count,
                    "issues": [self._issue_event(it, cap)
                               for it, cap in zip(items, caps)],
                    "part": part, "parts": parts if part else None}
        return make

    def _short_title(self, issues: List[Dict[str, Any]]) -> str:
        if len(issues) == 1:
            return self._title({"red": "filament_short",
                                "orange": "filament_close",
                                "unknown": "filament_unknown"}[
                                    issues[0]["status"]])
        return self._title("filament_problems", n=len(issues))

    async def _short_alert(
        self, filename: str, issues: List[Dict[str, Any]]
    ) -> None:
        """One notification (or as few as the service's length limit
        allows) for all toolheads at risk, in toolhead order."""
        issues = sorted(issues, key=lambda i: i["ch"])
        title = self._short_title(issues)
        await self._send_parts("filament_short", None, packer=(
            title, shown(filename), issues, self._issue_text,
            self._issue_row), event_fn=self._issues_event(
                shown(filename), len(issues)))

    async def _filament_watch(
        self, job: int, filename: str, progress: float, check_start: bool
    ) -> None:
        ptc = (await self._query({"print_task_config": PTC_FIELDS})
               ).get("print_task_config") or {}
        self._status["print_task_config"].update(ptc)
        self._job_ptc = dict(ptc)
        ids = list(ptc.get("filament_spool_id") or [])
        emap = list(ptc.get("extruder_map_table") or [])
        self._job_map = emap
        weights = self._needed_grams(filename)
        self._job_weights = weights
        self._job_tools = set(weights) or {
            t for t, c in enumerate(emap[:len(ids)]) if isinstance(c, int)}
        if not self._spoolman_active():
            return      # seeded for the runout hold and the backup switch
        need: Dict[int, float] = {}
        for tool, grams in weights.items():
            ch = emap[tool] if tool < len(emap) else tool
            if isinstance(ch, int) and 0 <= ch < len(ids):
                # Started partway (power-loss recovery): what's left of the
                # job can't be measured, so only the spools are watched
                need[ch] = need.get(ch, 0.) + (
                    grams if progress <= RECOVERY_MIN_PROGRESS else 0.)
                if ids[ch]:
                    self._tool_spools.setdefault(tool, set()).add(ids[ch])
        if not need:
            used = list(ptc.get("extruders_used") or [])
            need = {ch: 0. for ch, u in enumerate(used) if u}
        # channel -> {sid, reported: 0 nothing, 1 orange, 2 red}
        track: Dict[int, Dict[str, Any]] = {}
        issues = []
        spools: Dict[int, Tuple[Optional[Dict[str, Any]], float]] = {}
        for ch in sorted(need):
            sid = ids[ch] if ch < len(ids) else 0
            if not sid:
                self._skip(f"filament ({self._toolhead(ch)})",
                           "no Spoolman spool assigned")
                continue
            spool = await self._spool(sid)
            remaining = self._remaining(spool)
            if remaining is None:
                self._skip(f"filament (spool #{sid})",
                           "Spoolman has no remaining weight for it")
                continue
            track[ch] = dict(sid=sid, reported=0)
            spools[ch] = (spool, remaining)
            self._seen(sid, remaining)
            # Spoolman at 0 g (or less) for a loaded spool: amount unknown
            if remaining <= 0 and not self.filament_unknown:
                continue
            if need[ch] > 0 and (remaining <= 0 or self._status_of(
                    remaining, need[ch]) != "green"):
                it = await self._issue(ptc, ch, sid, spool, remaining,
                                       need[ch], need)
                # Unknown amounts are only reported at print start
                track[ch]["reported"] = RANK.get(it["status"], 0)
                issues.append(it)
        warned: Set[int] = set()
        if issues and check_start and "filament_short" in self.rows:
            # One warning at print start: a spool that is not enough (or
            # only just) is not also reported as running low
            for it in issues:
                self._low_mark(it["sid"])
                warned.add(it["sid"])
            await self._short_alert(filename, issues)
        await self._low_alert([
            await self._check_low(ptc, ch, track[ch]["sid"], spool,
                                  remaining, need, at_start=check_start)
            for ch, (spool, remaining) in spools.items()
            if track[ch]["sid"] not in warned])
        if not track:
            return
        logging.info("[pushraker] filament: watching %s", ", ".join(
            f"{self._toolhead(ch)} spool #{t['sid']}"
            for ch, t in track.items()))
        while True:
            await asyncio.sleep(FILAMENT_POLL)
            if job != self._filament_job or not self._job_active:
                return
            if self._status["print_stats"].get("state") != "printing":
                continue
            await self._poll_spools(filename, track)

    async def _poll_spools(
        self, filename: str, track: Dict[int, Dict[str, Any]]
    ) -> None:
        ptc = self._status["print_task_config"]
        ids = list(ptc.get("filament_spool_id") or [])
        # Toolheads the printer switched to (refill) are watched too
        for ch in self._switched_to - set(track):
            if ch < len(ids) and ids[ch]:
                track[ch] = dict(sid=ids[ch], reported=0)
        fetched: Dict[int, Tuple[int, Optional[Dict[str, Any]],
                                 Optional[float]]] = {}
        for ch, t in track.items():
            sid = ids[ch] if ch < len(ids) and ids[ch] else t["sid"]
            spool = await self._spool(sid)
            remaining = self._remaining(spool)
            self._seen(sid, remaining)
            fetched[ch] = (sid, spool, remaining)
        needs = {ch: self._need_now(ch) or 0. for ch in track}
        issues = []
        lows = []
        for ch, t in track.items():
            sid, spool, remaining = fetched[ch]
            if remaining is None:
                continue
            if sid != t["sid"]:
                logging.info("[pushraker] filament: %s now spool "
                             "#%d (%.0f g)", self._toolhead(ch), sid,
                             remaining)
                t.update(sid=sid, reported=0)
            need = needs.get(ch) or 0.
            if remaining <= 0:
                continue        # amount unknown: nothing to compare
            status = self._status_of(remaining, need) if need > 0 \
                else "green"
            # Only when it got worse than already reported; then it isn't
            # also reported as running low
            if RANK[status] > t["reported"] and "filament_short" in self.rows:
                t["reported"] = RANK[status]
                issues.append(await self._issue(
                    ptc, ch, sid, spool, remaining, need, needs))
                self._low_mark(sid)
            else:
                lows.append(await self._check_low(ptc, ch, sid, spool,
                                                  remaining, needs))
        if issues:
            await self._short_alert(filename, issues)
        await self._low_alert(lows)

    def _refill_expected(self, ex: Dict[str, Any]) -> bool:
        """A filament runout on a toolhead with a backup spool the printer
        will refill from by itself. Only when the refill would be reported
        (the Switched to backup spool row): a held-and-dropped error with
        nothing in its place would make the refill invisible."""
        if "spool_switch" not in self.rows:
            return False
        try:
            # 523 is the whole toolhead module (tangles, pickup and park
            # failures too); code 0 with "runout" is the runout itself
            runout = self.printer.runout_exception_id is not None and \
                int(ex.get("id", -1)) == self.printer.runout_exception_id and \
                int(ex.get("code", -1)) == 0 and \
                "runout" in str(ex.get("message", "")).lower()
            ch = int(ex.get("index", -1))
        except (TypeError, ValueError):
            return False
        ptc = self._status["print_task_config"]
        return runout and ch >= 0 and bool(
            self._backups(ptc, ch, self._job_ptc or None)
            or self._ace_candidates(ch))

    async def _runout_hold(self, filename: str, ex: Dict[str, Any]) -> None:
        refills = self._refills
        ch = int(ex.get("index", -1))
        ace = self._ace_head(ch) is not None
        if ace:
            self._ace_runouts.add(ch)
        deadline = time.monotonic() + (ACE_REFILL_WAIT if ace else REFILL_WAIT)
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                if self._refills != refills:
                    self._skip("error", "runout refilled from a backup "
                               "spool (reported as Switched to backup spool)")
                    return
                if self._status["print_stats"].get("state") != "paused":
                    break   # resumed or ended without a refill being seen
        finally:
            self._ace_runouts.discard(ch)
        await self._send("error", self._title("error", kind="paused"),
                         f"{shown(filename)}\n{describe(ex)}",
                         event={"kind": "paused", "file": shown(filename),
                                "fault": fault_event(ex)})

    def _check_spool_switch(self) -> None:
        """A slicer filament moved to another toolhead mid-print: the
        printer refilled from a backup spool."""
        ptc = self._status["print_task_config"]
        new = list(ptc.get("extruder_map_table") or [])
        old = self._job_map or []
        if not new or new == old:
            return
        self._job_map = new
        if not old:
            return
        logging.info("[pushraker] filament: toolhead map changed "
                     "%s -> %s", old[:4], new[:4])
        # The printer refills while the print job is paused (it pauses on
        # the runout, swaps the map, then resumes), and resets the map when
        # the job ends: only a change during the job counts, and only one
        # that looks like a refill: every moved slicer filament leaves the
        # same (empty) toolhead, for a toolhead the printer is allowed to
        # refill it from. The reset comes ~10 s after the print-end hook,
        # while print_stats still says "printing", so the hook report
        # counts as the end too.
        if (self._job_done_sent or self._status["print_stats"].get("state")
                not in ("printing", "paused")):
            return
        moved = [t for t in range(min(len(old), len(new)))
                 if old[t] != new[t] and t in self._job_tools]
        if not moved or len(set(old[t] for t in moved)) != 1:
            return
        for tool in moved:
            if new[tool] not in self._backups(ptc, old[tool],
                                              self._job_ptc or None):
                logging.info("[pushraker] filament: toolhead %d -> "
                             "%d is not a refill, ignored",
                             old[tool] + 1, new[tool] + 1)
                continue
            self._switched_to.add(new[tool])
            self._refills += 1
            ids = list(ptc.get("filament_spool_id") or [])
            if new[tool] < len(ids) and ids[new[tool]]:
                self._tool_spools.setdefault(tool, set()).add(ids[new[tool]])
            if "spool_switch" in self.rows:
                self._spawn(self._switch_alert(tool, old[tool], new[tool]))

    async def _switch_alert(self, tool: int, frm: int, to: int) -> None:
        ptc = self._status["print_task_config"]
        ids = list(ptc.get("filament_spool_id") or [])
        f_sid = ids[frm] if frm < len(ids) else 0
        t_sid = ids[to] if to < len(ids) else 0
        if not f_sid:
            # The emptied toolhead's spool is unassigned on runout (SpoolLink
            # clears it before the refill): name the spool it had at start
            start = list((self._job_ptc or {}).get("filament_spool_id") or [])
            f_sid = start[frm] if frm < len(start) else 0
        f_spool, t_spool = await self._spool(f_sid), await self._spool(t_sid)
        f_rem = self._remaining(f_spool) or 0.
        t_rem = self._remaining(t_spool)
        need = self._need_now(to)
        filename = self._status["print_stats"].get("filename") or ""
        f_name = self._spool_name(f_spool) or \
            self._printer_filament(self._job_ptc or ptc, frm)
        t_name = self._spool_name(t_spool) or self._printer_filament(ptc, to)
        body = self._lines(
            shown(filename),
            f"From {self._desc(frm, f_name, f_sid)}.",
            f"To {self._desc(to, t_name, t_sid)}"
            + (f", {t_rem:.0f} g left" if t_rem is not None else "") + ".")
        row = dict(toolhead=self._toolhead(frm), word="Switched to refill.",
                   status="red", needs="", remaining=f_rem,
                   full=self._full_weight(f_spool),
                   colour=self._spool_colour(f_spool, frm), name=f_name,
                   refills=[dict(
                       toolhead=self._toolhead(to), remaining=t_rem or 0.,
                       full=self._full_weight(t_spool),
                       colour=self._spool_colour(t_spool, to), name=t_name,
                       status=(self._status_of(t_rem, need)
                               if need and t_rem is not None else "ink"))])
        await self._send_parts("spool_switch", [(
            self._title("spool_switch"), body, [row])], event={
                "ace": False, "file": shown(filename),
                "from": {"label": self._desc(frm, f_name, f_sid),
                         "extruder": self._ext_name(frm),
                         "name": f_name or None, "spool_id": f_sid or None},
                "to": {"label": self._desc(to, t_name, t_sid),
                       "extruder": self._ext_name(to),
                       "name": t_name or None, "spool_id": t_sid or None,
                       "grams_left": t_rem}})

    # -- multiACE --
    #
    # klipper/extras/ace.py exposes an `ace` object: head_source (the ACE
    # and slot feeding each head), aces[].slots[] (status, material,
    # brand, colour), mode, head_ace, quad_replenish, quad_first. Quad
    # Replenish (ace.py _quad_replenish_candidate) reloads a head that ran
    # out from the first slot whose gate has filament and whose declared
    # material equals the head's (colour too, when both declare one):
    # head mode, the other slots of the head's own ACE in slot order;
    # otherwise the same slot of the other ACEs. Nothing in the status
    # says "refilled": head_source changing while the runout is held is
    # the signal. Indices are 0-based, shown 1-based as multiACE does.

    def _ace(self) -> Dict[str, Any]:
        return self._status.get(ACE_OBJECT) or {}

    def _ace_sources(self) -> Dict[str, Tuple[int, int]]:
        """head_source as {head: (ace, slot)} for the heads an ACE feeds."""
        out: Dict[str, Tuple[int, int]] = {}
        for h, src in (self._ace().get("head_source") or {}).items():
            if isinstance(src, dict) and src.get("ace_index") is not None \
                    and src.get("slot") is not None:
                out[str(h)] = (int(src["ace_index"]), int(src["slot"]))
        return out

    def _ace_head(self, ch: int) -> Optional[Tuple[int, int]]:
        return self._ace_sources().get(str(ch))

    def _ace_slot(self, a: int, s: int) -> Dict[str, Any]:
        for i, unit in enumerate(self._ace().get("aces") or []):
            if int(unit.get("idx", i)) == a:
                slots = list(unit.get("slots") or [])
                return slots[s] if 0 <= s < len(slots) else {}
        return {}

    def _ace_ident(self, a: int, s: int) -> Optional[Tuple[str, str]]:
        """A slot's declared identity, (material, colour): material in
        lower case, colour as 6 hex digits or "" when not declared; None
        when the slot declares no material."""
        slot = self._ace_slot(a, s)
        mat = str(slot.get("material") or "").strip().lower()
        if not mat:
            return None
        col = slot.get("color")
        if isinstance(col, (list, tuple)) and len(col) == 3:
            try:
                hexcol = "%02X%02X%02X" % tuple(int(c) for c in col)
            except (TypeError, ValueError):
                hexcol = ""
        else:
            hexcol = str(col or "").strip().lstrip("#").upper()[:6]
        return mat, hexcol

    def _ace_candidates(self, ch: int) -> List[Tuple[int, int]]:
        """The slots Quad Replenish would reload head `ch` from, in the
        order it tries them (ace.py _quad_replenish_candidate)."""
        ace = self._ace()
        if not ace.get("quad_replenish"):
            return []
        src = (ace.get("head_source") or {}).get(str(ch))
        if not isinstance(src, dict) or src.get("ace_index") is None \
                or src.get("slot") is None:
            return []
        sa, ss = int(src["ace_index"]), int(src["slot"])
        want_t = str(src.get("type") or "").strip().lower()
        want_c = str(src.get("color") or "").strip().lstrip("#").upper()[:6]
        if not want_t:
            ident = self._ace_ident(sa, ss)
            if ident is None:
                return []
            want_t, want_c = ident
        if ace.get("mode") == "head":
            try:
                wired = int((ace.get("head_ace") or {}).get(str(ch), ch))
            except (TypeError, ValueError):
                wired = ch
            lanes = [(wired, s) for s in range(4)
                     if not (wired == sa and s == ss)]
        else:
            idxs = sorted(int(u.get("idx", i)) for i, u in
                          enumerate(ace.get("aces") or []))
            lanes = [(a, ch) for a in idxs if a != sa]
        out = []
        for a, s in lanes:
            if self._ace_slot(a, s).get("status") != "ready":
                continue    # gate empty, or busy
            ident = self._ace_ident(a, s)
            if ident is None:
                continue
            mat, col = ident
            if mat != want_t or (want_c and col and col != want_c):
                continue
            out.append((a, s))
        return out

    @staticmethod
    def _ace_label(a: int, s: int) -> str:
        return f"ACE {a + 1} slot {s + 1}"

    def _ace_name(self, a: int, s: int, ch: int) -> str:
        """Brand and material of a slot ("Generic PLA"), falling back to
        what head `ch` captured when it loaded from it."""
        slot = self._ace_slot(a, s)
        parts = [str(slot.get(k) or "").strip() for k in ("brand", "material")]
        name = " ".join(x for x in parts if x)
        if name:
            return name
        src = (self._ace().get("head_source") or {}).get(str(ch)) or {}
        parts = [str(src.get(k) or "").strip() for k in ("brand", "type")]
        return " ".join(x for x in parts if x)

    def _ace_colour(self, a: int, s: int, ch: int) -> Any:
        if images is None:
            return None
        ident = self._ace_ident(a, s)
        if ident and ident[1]:
            return images.parse_hex(ident[1])
        src = (self._ace().get("head_source") or {}).get(str(ch)) or {}
        return images.parse_hex(src.get("color"))

    def _ace_backups(self, ch: int) -> List[Dict[str, Any]]:
        """Quad Replenish's slots for head `ch` as backup entries (like
        _issue's toolhead backups; amounts unknown)."""
        return [dict(ch=ch, ace=(a, s), sid=0, name=self._ace_name(a, s, ch),
                     rem=None, full=None, colour=self._ace_colour(a, s, ch),
                     own=0., exact=True)
                for a, s in self._ace_candidates(ch)]

    def _ace_none_lines(self, ch: int) -> List[str]:
        """Why Quad Replenish has nothing for head `ch` (an ACE-fed head
        only)."""
        src = self._ace_head(ch)
        if src is None:
            return []
        if not self._ace().get("quad_replenish"):
            return ["Quad Replenish is off."]
        where = f"ACE {src[0] + 1}" if self._ace().get("mode") == "head" \
            else "the other ACEs"
        return ["Quad Replenish is on.",
                f"No matching slot on {where}."]

    def _qr_event(self, ch: int) -> Optional[Dict[str, Any]]:
        """event.*.quad_replenish for an ACE-fed head: on, and where it
        looks for a matching slot ("ACE 1", or "the other ACEs")."""
        src = self._ace_head(ch)
        if src is None:
            return None
        return {"on": bool(self._ace().get("quad_replenish")),
                "where": f"ACE {src[0] + 1}"
                if self._ace().get("mode") == "head" else "the other ACEs"}

    def _next_event(self, ch: int) -> List[Dict[str, Any]]:
        """The slots Quad Replenish would load next for head `ch`."""
        return [{"label": self._bdesc(b), "slot": self._ace_label(*b["ace"]),
                 "name": b["name"] or None}
                for b in self._ace_backups(ch)] \
            if self._ace_candidates(ch) else []

    def _blabel(self, b: Dict[str, Any]) -> str:
        return self._ace_label(*b["ace"]) if b.get("ace") \
            else self._toolhead(b["ch"])

    def _bdesc(self, b: Dict[str, Any], cap: Optional[int] = None) -> str:
        if b.get("ace"):
            name = self._cap(b["name"], cap)
            return f"{self._ace_label(*b['ace'])} ({name})" if name \
                else self._ace_label(*b["ace"])
        return self._desc(b["ch"], b["name"], b["sid"], cap)

    def _job_channels(self) -> Set[int]:
        emap = self._job_map or []
        chs = {emap[t] for t in self._job_tools
               if t < len(emap) and isinstance(emap[t], int)}
        return chs or set(range(len(self.printer.extruders)))

    def _track_ace(self) -> None:
        """head_source changing for a head whose runout is being held: a
        Quad Replenish reload (the print job resumes by itself). A slot
        feeding a toolhead of the job going empty: the toolhead is on the
        last of that spool (the filament path between the ACE and the
        nozzle), reported once per slot."""
        new = self._ace_sources()
        old, self._ace_src = self._ace_src, new
        state = self._status["print_stats"].get("state")
        if not self._job_active or state not in ("printing", "paused"):
            return
        for h in list(self._ace_runouts):
            o, n = old.get(str(h)), new.get(str(h))
            if n is not None and n != o:
                self._ace_runouts.discard(h)
                self._refills += 1
                logging.info("[pushraker] filament: Toolhead %d "
                             "reloaded from %s", h + 1, self._ace_label(*n))
                if "spool_switch" in self.rows:
                    self._spawn(self._ace_switch_alert(h, o, n))
        if "slot_empty" not in self.rows or state != "printing":
            return
        for h, (a, s) in new.items():
            ch = int(h)
            if ch not in self._job_channels() or (a, s) in self._slot_empty_sent:
                continue
            if self._ace_slot(a, s).get("status") == "empty":
                self._slot_empty_sent.add((a, s))
                self._spawn(self._slot_empty_alert(ch, a, s))

    def _ace_next_lines(self, ch: int, runs_out: str) -> List[str]:
        nxt = self._ace_candidates(ch)
        if nxt:
            return [f"Next: {self._bdesc(b)}, an exact match."
                    for b in self._ace_backups(ch)]
        none = self._ace_none_lines(ch)
        if none:
            none[-1] = none[-1].rstrip(".") + f": {runs_out}"
        return none

    def _ace_row(self, ch: int, a: int, s: int, word: str,
                 remaining: Optional[float], status: str,
                 refills: List[Dict[str, Any]]) -> Dict[str, Any]:
        row = dict(toolhead=self._ace_label(a, s), word=word, status=status,
                   needs="", remaining=remaining, full=None,
                   colour=self._ace_colour(a, s, ch),
                   name=self._ace_name(a, s, ch))
        if refills:
            row["refills"] = [dict(
                toolhead=self._blabel(b), remaining=None, full=None,
                colour=b["colour"], name=b["name"], status="ink",
                match="Exact match") for b in refills]
        elif self._ace_none_lines(ch):
            row["note"] = self._ace_none_lines(ch)
        return row

    async def _slot_empty_alert(self, ch: int, a: int, s: int) -> None:
        filename = self._status["print_stats"].get("filename") or ""
        th = self._toolhead(ch)
        body = self._lines(
            shown(filename),
            f"{self._ace_label(a, s)} ({self._ace_name(a, s, ch)}), feeding "
            f"{th}, has run out. {th} is printing what is left in the "
            "filament path.",
            *self._ace_next_lines(
                ch, f"the print job will pause when {th} runs out."))
        row = self._ace_row(ch, a, s, "Ran empty.", 0., "red",
                            self._ace_backups(ch))
        await self._send_parts("slot_empty", [(
            self._title("slot_empty"), body, [row])], event={
                "file": shown(filename), "extruder": self._ext_name(ch),
                "slot": {"label": self._ace_label(a, s),
                         "name": self._ace_name(a, s, ch) or None},
                "next": self._next_event(ch),
                "quad_replenish": self._qr_event(ch)})

    async def _ace_switch_alert(self, ch: int, old: Optional[Tuple[int, int]],
                                new: Tuple[int, int]) -> None:
        filename = self._status["print_stats"].get("filename") or ""
        frm = (f"{self._ace_label(*old)} ({self._ace_name(*old, ch)})"
               if old else "an empty slot")
        body = self._lines(
            shown(filename),
            f"From {frm} on {self._toolhead(ch)}.",
            f"To {self._ace_label(*new)} ({self._ace_name(*new, ch)}).",
            *self._ace_next_lines(
                ch, f"the print job will pause when it runs out."))
        row = self._ace_row(ch, *(old or new), "Switched to refill.", 0.,
                            "red", [dict(ace=new, ch=ch,
                                         name=self._ace_name(*new, ch),
                                         colour=self._ace_colour(*new, ch))]
                            + self._ace_backups(ch))
        await self._send_parts("spool_switch", [(
            self._title("spool_switch"), body, [row])], event={
                "ace": True, "file": shown(filename),
                "extruder": self._ext_name(ch),
                "from": {"label": frm if old else None,
                         "slot": self._ace_label(*old) if old else None,
                         "name": self._ace_name(*old, ch) if old else None},
                "to": {"label": f"{self._ace_label(*new)} "
                                f"({self._ace_name(*new, ch)})",
                       "slot": self._ace_label(*new),
                       "name": self._ace_name(*new, ch) or None},
                "next": self._next_event(ch),
                "quad_replenish": self._qr_event(ch)})

    # -- AFC --
    #
    # printers/afc.py says what changed on AFC's objects; the
    # notifications are made here (Spoolman, the settings).

    def _afc_ch(self, obj: str) -> int:
        """The toolhead the lane feeds (its extruder), 0 when not known."""
        ext = afc.extruder(self._status, obj)
        return self.printer.extruders.index(ext) \
            if ext in self.printer.extruders else 0

    async def _afc_spool(self, obj: str) -> Dict[str, Any]:
        """The lane's spool: name, grams left and full, colour, Spoolman
        id; Spoolman's when the lane has a spool and Spoolman is in use,
        else what AFC knows (material, colour, weight)."""
        lane = self._status.get(obj) or {}
        try:
            sid = int(lane.get("spool_id") or 0)
        except (TypeError, ValueError):
            sid = 0
        spool = await self._spool(sid) if self._spoolman_active() else None
        name = self._spool_name(spool) or str(lane.get("material") or "")
        remaining = self._remaining(spool)
        if remaining is None:
            w = lane.get("weight")
            remaining = float(w) if isinstance(w, (int, float)) and w > 0 \
                else None
        colour = self._spool_colour(spool, self._afc_ch(obj)) if spool \
            else None
        if colour is None and images is not None:
            colour = images.parse_hex(lane.get("color"))
        return dict(sid=sid, name=name.strip(), remaining=remaining,
                    full=self._full_weight(spool), colour=colour)

    def _afc_row(self, obj: str, sp: Dict[str, Any], word: str,
                 status: str) -> Dict[str, Any]:
        return dict(toolhead=afc.label(self._status, obj), word=word,
                    status=status, needs="", remaining=sp["remaining"],
                    full=sp["full"], colour=sp["colour"], name=sp["name"])

    def _track_afc(self) -> None:
        """What changed on AFC's objects (printers/afc.py): a backup lane
        taking over, a lane loaded or unloaded outside a print job."""
        state = self._status["print_stats"].get("state")
        busy = self._job_active or state in ("printing", "paused")
        for kind, obj, to in self.printer.afc.changes(self._status):
            if kind == "switch":
                if "spool_switch" in self.rows:
                    self._refills += 1
                    self._spawn(self._afc_switch_alert(obj, to))
            # During a print job every filament change loads and unloads: only
            # what is done outside one counts
            elif not busy and "filament_change" in self.rows and \
                    kind in self.filament_change_events:
                self._spawn(self._afc_change_alert(obj, kind == "loaded"))

    async def _afc_change_alert(self, obj: str, now: bool) -> None:
        sp = await self._afc_spool(obj)
        name = sp["name"]
        title = self._title(
            "filament_unloaded" if not now else
            "filament_loaded" if name else "filament_loaded_unknown")
        left = ""
        if sp["remaining"] is not None and sp["remaining"] > 0:
            left = f"{sp['remaining']:.0f}/{sp['full']:.0f} g left" \
                if sp["full"] else f"{sp['remaining']:.0f} g left"
        label = afc.label(self._status, obj)
        body = self._lines(f"{label}: {name}" if name else label, left)
        await self._send_parts(
            "filament_change", [(title, body, [self._afc_row(
                obj, sp, "", self._loaded_status(sp["remaining"],
                                                 sp["full"]))])],
            event={"loaded": now, "extruder": self._ext_name(
                       self._afc_ch(obj)),
                   "lane": {"label": label,
                            "name": afc.short(obj) or None},
                   "filament": {
                       "name": name or None,
                       "grams_left": sp["remaining"]
                       if sp["remaining"] and sp["remaining"] > 0
                       else None,
                       "grams_full": sp["full"] or None,
                       "spool_id": sp["sid"] or None}})

    async def _afc_switch_alert(self, frm: str, to: str) -> None:
        filename = self._status["print_stats"].get("filename") or ""
        f_sp, t_sp = await self._afc_spool(frm), await self._afc_spool(to)

        def desc(obj: str, sp: Dict[str, Any]) -> str:
            label = afc.label(self._status, obj) if obj else "a lane"
            inner = ", ".join(x for x in (
                sp["name"], f"spool #{sp['sid']}" if sp["sid"] else "") if x)
            return f"{label} ({inner})" if inner else label
        t_rem = t_sp["remaining"]
        body = self._lines(
            shown(filename),
            f"From {desc(frm, f_sp)}.",
            f"To {desc(to, t_sp)}"
            + (f", {t_rem:.0f} g left" if t_rem is not None else "") + ".")
        row = self._afc_row(frm, f_sp, "Switched to refill.", "red") \
            if frm else self._afc_row(to, t_sp, "Switched to refill.", "red")
        row["remaining"] = 0.
        row["refills"] = [dict(
            toolhead=afc.label(self._status, to), remaining=t_rem or 0.,
            full=t_sp["full"], colour=t_sp["colour"], name=t_sp["name"],
            status="ink")]
        to_ev = {"label": desc(to, t_sp),
                 "extruder": self._ext_name(self._afc_ch(to)),
                 "lane": afc.short(to),
                 "name": t_sp["name"] or None,
                 "spool_id": t_sp["sid"] or None}
        if t_rem is not None:
            to_ev["grams_left"] = t_rem
        await self._send_parts("spool_switch", [(
            self._title("spool_switch"), body, [row])], event={
                "ace": False, "afc": True, "file": shown(filename),
                "from": {"label": desc(frm, f_sp),
                         "extruder": self._ext_name(self._afc_ch(frm)),
                         "lane": afc.short(frm) or None,
                         "name": f_sp["name"] or None,
                         "spool_id": f_sp["sid"] or None},
                "to": to_ev})

    # -- sending, split to fit the service --

    @staticmethod
    def _fits(channel: str, text: str) -> bool:
        limit = BODY_LIMITS.get(channel)
        if limit is None:
            return True
        chars, n = limit
        return (len(text) if chars else len(text.encode())) <= n

    def _pack(
        self, channel: str, header: str, issues: List[Dict[str, Any]],
        text_fn: Any
    ) -> List[Tuple[List[int], str]]:
        """Split the issues into as few messages as fit the channel. One
        toolhead's text is never split: if it doesn't fit on its own, the
        file name and then the spool names are shortened (all names to the
        same length, just enough). self._pack_used: per part, the header
        and each issue's name cap."""
        def body(head: str, blocks: List[str]) -> str:
            return "\n\n".join([head + "\n" + blocks[0]] + blocks[1:]) \
                if head else "\n\n".join(blocks)

        caps: Dict[int, Optional[int]] = {}

        def fitted(i: int) -> Tuple[str, str]:
            caps[i] = None
            for head in (header, self._cap(header, FILE_CAP)):
                block = text_fn(issues[i], None)
                if self._fits(channel, body(head, [block])):
                    return head, block
            head = self._cap(header, FILE_CAP)
            longest = max([len(issues[i]["name"])] +
                          [len(b["name"]) for b in issues[i]["backups"]])
            lo, hi = NAME_CAP_MIN, max(NAME_CAP_MIN, longest)
            while lo < hi:      # longest cap that fits
                mid = (lo + hi + 1) // 2
                if self._fits(channel, body(head, [text_fn(issues[i], mid)])):
                    lo = mid
                else:
                    hi = mid - 1
            caps[i] = lo
            return head, text_fn(issues[i], lo)

        out: List[Tuple[List[int], str]] = []
        used: List[Tuple[str, Dict[int, Optional[int]]]] = []
        idx: List[int] = []
        blocks: List[str] = []
        head_cur = header
        for i in range(len(issues)):
            head, block = fitted(i)
            if idx:
                for h in (head_cur, self._cap(header, FILE_CAP)):
                    if self._fits(channel, body(h, blocks + [block])):
                        head_cur = h
                        idx.append(i)
                        blocks.append(block)
                        break
                else:
                    out.append((idx, body(head_cur, blocks)))
                    used.append((head_cur, {j: caps[j] for j in idx}))
                    idx, blocks, head_cur = [i], [block], head
            else:
                idx, blocks, head_cur = [i], [block], head
        if idx:
            out.append((idx, body(head_cur, blocks)))
            used.append((head_cur, {j: caps[j] for j in idx}))
        self._pack_used = used
        return out

    def _render_rows(self, rows: List[Dict[str, Any]]) -> Optional[str]:
        if images is None:
            return None
        tmpdir = tempfile.mkdtemp(prefix="pushraker_")
        try:
            return images.render(rows, os.path.join(tmpdir, "spools.jpg"))
        except Exception as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            logging.warning("[pushraker] spool image failed: %s", e)
            return None

    async def _send_parts(
        self, rid: str,
        messages: Optional[List[Tuple[str, str, List[Dict[str, Any]]]]],
        packer: Optional[Tuple[Any, ...]] = None,
        event: Optional[Dict[str, Any]] = None,
        event_fn: Any = None,
        spool_instead: bool = False,
    ) -> bool:
        """Send one or more messages, each with its own spool picture, to
        each of the row's destinations, in their channels' turn. Either
        fixed `messages` (title, body, image rows), or `packer` = (title,
        header, issues, text_fn, row_fn), split per channel to fit.
        spool_instead: the spool picture where the row would carry the
        camera or the render, unless its template set the image."""
        row = self.rows.get(rid)
        if row is None:
            return False
        kind, dests = row
        tickets = [self._reserve(d.channel, rid) for d in dests]
        paths: Dict[Tuple[int, ...], Optional[str]] = {}
        shared_by: Dict[str, Optional[str]] = {}

        async def shared(k: str) -> Optional[str]:
            """The render or snapshot, once for all destinations."""
            if k not in shared_by:
                shared_by[k] = await self._image(
                    k, self._job_filename if self._job_active else "",
                    None, False, rid)
            return shared_by[k]
        try:
            remaining = self._template(rid).get("remaining", True)
            per_dest: List[List[Tuple[str, str, Optional[str]]]] = []
            sent_to: List[Destination] = []
            for d in dests:
                prio: Optional[str] = None
                d_topic = ""
                d_kind = kind
                if packer is None:
                    msgs = []
                    for t, b, rows in messages or []:
                        await self._parity(rid, t, b, event)
                        t, b, sets = await self._compose(rid, t, b, event)
                        prio = prio or sets.get("priority")
                        d_topic = d_topic or sets.get("topic", "")
                        if spool_instead and not sets.get("image") and \
                                d_kind in ("render", "snapshot"):
                            d_kind = "spool"
                        d_kind = IMAGE_SET.get(sets.get("image", ""), d_kind)
                        msgs.append((t, b, rows))
                    keyed = [((k,), m) for k, m in enumerate(msgs)]
                else:
                    title, header, issues, text_fn, row_fn = packer
                    parts = self._pack(d.channel, header, issues, text_fn)
                    used = self._pack_used
                    keyed = []
                    for n, (idx, body) in enumerate(parts, 1):
                        t = title if len(parts) == 1 \
                            else f"{title} ({n}/{len(parts)})"
                        if event_fn is not None:
                            head, caps = used[n - 1]
                            ev = event_fn(
                                [issues[i] for i in idx],
                                [caps[i] for i in idx], head,
                                n if len(parts) > 1 else None, len(parts))
                            await self._parity(rid, t, body, ev)
                            t, body, sets = await self._compose(
                                rid, t, body, ev)
                            prio = prio or sets.get("priority")
                            d_topic = d_topic or sets.get("topic", "")
                            d_kind = IMAGE_SET.get(sets.get("image", ""),
                                                   d_kind)
                        keyed.append((tuple(idx), (
                            t, body, [row_fn(issues[i]) for i in idx])))
                out = []
                for key, (t, b, rows) in keyed:
                    path = await shared(d_kind) if d_kind in (
                        "render", "snapshot") else None
                    # A camera that gave no picture, or an old one: the
                    # text says so; no picture ("") is never attached
                    b = with_camera_error(b, path)
                    if getattr(path, "why", "") and self._job_active \
                            and self._job_filename:
                        path = self._thumbnail(self._job_filename)
                    path = path or None
                    if d_kind == "spool":
                        if key not in paths:
                            if not remaining:
                                rows = self._no_amounts(rows)
                            drawn = await self.eventloop.run_in_thread(
                                self._render_rows, rows)
                            paths[key] = self._named_copy(drawn, t)
                            if drawn and paths[key] != drawn:
                                shutil.rmtree(os.path.dirname(drawn),
                                              ignore_errors=True)
                        path = paths[key]
                    out.append((t, b, path))
                per_dest.append(out)
                # The priority and topic a template set, for this
                # destination
                topic = d_topic or self._template(rid).get("topic") or ""
                sent_to.append(self._at_priority(rid, [d], prio, topic)[0]
                               if prio or topic else d)
            report: List[Dict[str, Any]] = []
            results = self._outcomes(rid, dests, await asyncio.gather(*(
                self._deliver(rid, d, t, msgs, report)
                for d, t, msgs in zip(sent_to, tickets, per_dest)),
                return_exceptions=True))
            self._console_report(report)
            if dests:
                self._mark_sent(rid, time.time(), all(results))
        finally:
            for t in tickets:
                await t.gate.done(t.ticket)
            for p in list(paths.values()) + (
                    [shared_by["snapshot"]] if "snapshot" in shared_by
                    else []):
                if p:
                    shutil.rmtree(os.path.dirname(p), ignore_errors=True)
        return all(results)

    @staticmethod
    def _no_amounts(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The spool picture without how much is left (the template's
        "filament remaining" off): spools drawn full, no colours."""
        def plain(sp: Dict[str, Any]) -> Dict[str, Any]:
            sp = dict(sp, remaining=None, unknown=False, status="ink",
                      needs="")
            if sp.get("refills"):
                sp["refills"] = [plain(r) for r in sp["refills"]]
            return sp
        return [plain(r) for r in rows]


def load_component(config: ConfigHelper) -> PushNotifications:
    return PushNotifications(config)
