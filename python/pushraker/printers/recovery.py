# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""Print recovery after a power cut, on firmwares that keep their own
record of the interrupted print job (a printer profile with
power_loss_env_paths, the Snapmaker U1, has its own and doesn't use this):

  zmod   Zmod (Flashforge AD5X, Adventurer 5M, Creator 5): while printing it
         keeps /opt/config/mod_data/klipper_data.json, deleted when the
         print job ends; ZRESTORE resumes it
  kiln   Kiln OS (Flashforge AD5X): the ad5x_resume Klipper object
         (available, file, z); RESUME_INTERRUPTED CONFIRM=1 resumes it
  flsun  the FLSUN T1: its power_loss_recover keeps was_interrupted,
         sd_filename, z_pos and print_duration in save_variables (it has no
         status of its own, so Klipper doesn't list it); the printer's
         screen offers to resume

Zmod's record is a file and the T1's a saved variable, so the Klipper
object list alone can't tell them: find() also looks at those."""

from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence

# Zmod's recovery record: written while printing, removed when a print ends
ZMOD_RESTORE = "/opt/config/mod_data/klipper_data.json"

# How each firmware's recovery is started (the notification says it)
RESUME = {"zmod": "Resume it with ZRESTORE (or the prompt on the screen).",
          "kiln": "Resume it with RESUME_INTERRUPTED CONFIRM=1.",
          "flsun": "The printer's screen offers to resume it."}

Query = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


async def _variables(query: Query) -> Dict[str, Any]:
    res = await query({"save_variables": ["variables"]})
    v = (res.get("save_variables") or {}).get("variables")
    return v if isinstance(v, dict) else {}


async def find(objects: Sequence[str], query: Query) -> str:
    """Which firmware's recovery the printer has: "zmod", "kiln", "flsun",
    or "" for none. `query`: Klipper objects -> their status."""
    if "ad5x_resume" in objects:
        return "kiln"
    if "save_variables" in objects and \
            "was_interrupted" in await _variables(query):
        return "flsun"
    if os.path.isdir(os.path.dirname(ZMOD_RESTORE)):
        return "zmod"
    return ""


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _zmod() -> Optional[Dict[str, Any]]:
    try:
        with open(ZMOD_RESTORE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    fp = d.get("file_params") or {}
    pos = d.get("position") or []
    return {"file": str(fp.get("file_path") or ""),
            "z": _number(pos[2]) if isinstance(pos, list)
            and len(pos) > 2 else None,
            "duration": None}


async def interrupted(source: str, query: Query
                      ) -> Optional[Dict[str, Any]]:
    """The print job the last power cut (or crash) interrupted, from the
    firmware's own record: {"file": its path or name, "z": mm or None,
    "duration": seconds printed or None, "resume": how to resume it}; None
    when there is none. Zmod's file is read here (blocking, small)."""
    if source == "kiln":
        res = await query({"ad5x_resume": None})
        st = res.get("ad5x_resume") or {}
        info = {"file": str(st.get("file") or ""), "z": _number(st.get("z")),
                "duration": None} if st.get("available") else None
    elif source == "flsun":
        v = await _variables(query)
        info = {"file": str(v.get("sd_filename") or ""),
                "z": _number(v.get("z_pos")),
                "duration": _number(v.get("print_duration"))} \
            if v.get("was_interrupted") is True else None
    elif source == "zmod":
        info = _zmod()
    else:
        info = None
    if info is not None:
        info["file"] = os.path.basename(info["file"])
        info["resume"] = RESUME[source]
    return info
