# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""AFC (https://github.com/AFCProject/AFC-Klipper-Add-On), on a printer
without a toolhead map of its own: what changed on its Klipper objects.

AFC exposes an `AFC` object (current_load: the lane loaded into the
toolhead, or None) and one object per lane (AFC_lane, AFC_stepper in older
releases: status, map: the tool it stands for, extruder, material, color,
spool_id, weight: grams left). Only its objects are read, never its
messages: a backup lane taking over (infinite spool) shows as that lane's
status, Infinite Runout, while AFC swaps.

Tracker.changes() says what changed since the last look; the component
sends the notifications (it has Spoolman and the settings)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

OBJECT = "AFC"
LANE_PREFIXES = ("AFC_lane ", "AFC_stepper ")
FIELDS = ["current_load"]
LANE_FIELDS = ["status", "map", "extruder", "material", "color",
               "spool_id", "weight"]
INFINITE = "Infinite Runout"
# The rows AFC makes available
ROWS = ("filament_change", "spool_switch")

Status = Dict[str, Dict[str, Any]]
# ("loaded", lane, ""), ("unloaded", lane, ""), ("switch", from, to):
# lanes as their object names ("" when not known)
Change = Tuple[str, str, str]


def lanes(objects: Sequence[str]) -> List[str]:
    """The AFC lane objects, or [] without AFC."""
    if OBJECT not in objects:
        return []
    return [o for o in objects if o.startswith(LANE_PREFIXES)]


def status_fields(lane_objects: Sequence[str]) -> Dict[str, List[str]]:
    """What to subscribe to."""
    return {OBJECT: list(FIELDS),
            **{o: list(LANE_FIELDS) for o in lane_objects}}


def short(obj: str) -> str:
    """A lane's name as AFC gives it: "AFC_lane lane1" -> "lane1"."""
    return obj.split(" ", 1)[-1] if obj else ""


def lane_object(lane_objects: Sequence[str], name: Any) -> str:
    """A lane's object from its short name (lane1) or object name; ""
    when there is none."""
    for obj in lane_objects:
        if name and (obj == name or short(obj) == name):
            return obj
    return ""


def label(status: Status, obj: str, name: Optional[str] = None) -> str:
    """A lane as AFC names it, with the tool it stands for: "lane2
    (T1)"."""
    text = short(obj) if obj else str(name or "a lane")
    tool = (status.get(obj) or {}).get("map") if obj else None
    if isinstance(tool, (list, tuple)):
        tool = ", ".join(str(x) for x in tool if x)
    return f"{text} ({tool})" if tool else text


def extruder(status: Status, obj: str) -> str:
    """The extruder the lane feeds, "" when not known."""
    return str((status.get(obj) or {}).get("extruder") or "")


class Tracker:
    """What was last seen of AFC's objects; changes() compares."""

    def __init__(self, lane_objects: Sequence[str]) -> None:
        self.lanes = list(lane_objects)
        self._seen: Status = {}
        self._load: Optional[str] = None

    def seed(self, status: Status) -> None:
        """The starting point (at Klippy ready): nothing is reported for
        what is already there."""
        self._load = (status.get(OBJECT) or {}).get("current_load") or None
        self._seen = {o: dict(status.get(o) or {}) for o in self.lanes}

    def changes(self, status: Status) -> List[Change]:
        """What changed since the last look: a backup lane taking over
        (its status becomes Infinite Runout; AFC's current_load is still
        the lane that ran out), and the loaded lane changing."""
        out: List[Change] = []
        load = (status.get(OBJECT) or {}).get("current_load") or None
        for obj in self.lanes:
            now = status.get(obj) or {}
            was = self._seen.get(obj) or {}
            self._seen[obj] = dict(now)
            if now.get("status") == INFINITE and \
                    was.get("status") != INFINITE:
                out.append(("switch", lane_object(self.lanes, load), obj))
        old, self._load = self._load, load
        if load != old:
            out.append(("loaded", lane_object(self.lanes, load), "")
                       if load is not None else
                       ("unloaded", lane_object(self.lanes, old), ""))
        return out
