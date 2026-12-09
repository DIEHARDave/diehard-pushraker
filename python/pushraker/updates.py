# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""Software updates (the Software updates notification): when to check
Moonraker's update manager, and what in its answer is an update.

Pure helpers, no Moonraker: the component (component.py) runs the
schedule and sends; compat.update_status() asks Moonraker.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, Iterable, List, Tuple

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
NOTIFY = ("changes", "always")
DEFAULT_TIMES = "09:00"
DEFAULT_DAYS = "daily"
DEFAULT_NOTIFY = "changes"
RX_ENTRY = re.compile(r"[A-Za-z0-9_.\-]{1,64}")


def parse_times(text: str) -> List[Tuple[int, int]]:
    """"09:00, 21:30" as [(9, 0), (21, 30)], sorted. ValueError says
    what's wrong."""
    out = []
    for part in re.split(r"[,\s]+", text or ""):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", part)
        if m is None or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ValueError(f"'{part}' is not a time (HH:MM)")
        out.append((int(m.group(1)), int(m.group(2))))
    if not out:
        raise ValueError("no time given")
    return sorted(set(out))


def parse_days(text: str) -> List[int]:
    """daily, weekdays, weekends or days (mon, tue...) as weekday numbers
    (0 Monday), sorted. ValueError says what's wrong."""
    text = (text or DEFAULT_DAYS).strip().lower()
    if text in ("daily", "every day", "all", "*"):
        return list(range(7))
    if text == "weekdays":
        return list(range(5))
    if text == "weekends":
        return [5, 6]
    out = []
    for part in re.split(r"[,\s]+", text):
        if not part:
            continue
        if part[:3] not in DAYS:
            raise ValueError(f"'{part}' is not a day (mon to sun, daily, "
                             "weekdays, weekends)")
        out.append(DAYS.index(part[:3]))
    if not out:
        raise ValueError("pick at least one day")
    return sorted(set(out))


def times_text(times: List[Tuple[int, int]]) -> str:
    return ", ".join("%02d:%02d" % t for t in times)


def days_text(days: List[int]) -> str:
    if len(days) == 7:
        return "daily"
    if days == list(range(5)):
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAYS[d] for d in days)


def ignore_list(text: str) -> List[str]:
    """The update manager entries left out, from "a, b"."""
    return sorted({p.strip() for p in (text or "").split(",") if p.strip()},
                  key=str.lower)


def next_run(now: datetime.datetime, times: List[Tuple[int, int]],
             days: List[int]) -> datetime.datetime:
    """The first scheduled time after now (now carries the time zone)."""
    for add in range(8):
        day = (now + datetime.timedelta(days=add)).date()
        if day.weekday() not in days:
            continue
        for h, m in times:
            at = datetime.datetime.combine(
                day, datetime.time(h, m), tzinfo=now.tzinfo)
            if at > now:
                return at
    return now + datetime.timedelta(days=1)


def order(item: Dict[str, Any]) -> int:
    """The order entries are listed in: what restarts Moonraker (or the
    printer) last."""
    name, kind = item["name"].lower(), str(item.get("kind") or "").lower()
    if kind.endswith("_os") or kind == "os" or name.endswith(" os"):
        return 4
    if name == "moonraker":
        return 3
    if name == "system":
        return 2
    if name == "klipper":
        return 1
    return 0


_GITHUB = re.compile(r"^(?:https?://|ssh://git@|git@)github\.com[/:]"
                     r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def changes_url(info: Dict[str, Any]) -> str:
    """Where to read what an update changes, as Mainsail links it: on
    GitHub, the commits between the installed and the new version (a
    git repo), or the new release (a web client). "" when there's
    none."""
    kind = str(info.get("configured_type") or "")
    if kind == "web":
        owner = str(info.get("owner") or "")
        repo = str(info.get("repo_name") or "")
        tag = str(info.get("remote_version") or "")
        if owner and repo and "?" not in (owner, repo) \
                and tag not in ("", "?"):
            return f"https://github.com/{owner}/{repo}/releases/tag/{tag}"
        return ""
    m = _GITHUB.match(str(info.get("remote_url") or "").strip())
    old = str(info.get("current_hash") or "")
    new = str(info.get("remote_hash") or "")
    if not m or not re.fullmatch(r"[0-9a-f]{7,40}", old) \
            or not re.fullmatch(r"[0-9a-f]{7,40}", new) or old == new:
        return ""
    return f"https://github.com/{m[1]}/{m[2]}/compare/{old}...{new}"


def pending(version_info: Dict[str, Any], ignore: Iterable[str] = ()
            ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(updates, problems) from the update manager's version_info (what
    /machine/update/status answers).

    An update: a newer remote version, commits behind, or system packages.
    A problem: an entry with an update that Moonraker would refuse (not a
    valid install, local changes, a corrupt repo); its "why" says which.
    Each: name, kind, text ("v1.2.0 → v1.3.0 (+4 commits)"), and for
    software its version, remote version and, when there's one, url
    (what the update changes, changes_url)."""
    ignore = {str(n).lower() for n in ignore}
    updates: List[Dict[str, Any]] = []
    problems: List[Dict[str, Any]] = []
    for name, info in (version_info or {}).items():
        if str(name).lower() in ignore or not isinstance(info, dict):
            continue
        kind = str(info.get("configured_type") or "")
        if name == "system" or kind == "system":
            try:
                count = int(info.get("package_count") or 0)
            except (TypeError, ValueError):
                count = 0
            if count:
                updates.append({"name": name, "kind": "system",
                                "text": f"{count} package"
                                        f"{'s' if count != 1 else ''}",
                                "version": "", "remote": ""})
            continue
        version = str(info.get("version") or "?")
        remote = str(info.get("remote_version") or "?")
        behind = info.get("commits_behind_count")
        if behind is None:
            behind = len(info.get("commits_behind") or [])
        try:
            behind = int(behind or 0)
        except (TypeError, ValueError):
            behind = 0
        newer = remote not in ("?", "") and remote != version
        if not newer and behind <= 0:
            continue
        text = f"{version} → {remote}" if newer else version
        if behind > 0:
            text += f" (+{behind} commit{'s' if behind != 1 else ''})"
        item = {"name": name, "kind": kind, "text": text,
                "version": version, "remote": remote}
        url = changes_url(info)
        if url:
            item["url"] = url
        why = ""
        if info.get("is_valid") is False:
            why = "not a valid install"
        elif info.get("is_dirty"):
            why = "has local changes"
        elif info.get("corrupt"):
            why = "repo is corrupt"
        if why:
            item["why"] = why
            problems.append(item)
        else:
            updates.append(item)
    updates.sort(key=lambda i: (order(i), i["name"].lower()))
    problems.sort(key=lambda i: (order(i), i["name"].lower()))
    return updates, problems


def signature(updates: List[Dict[str, Any]],
              problems: List[Dict[str, Any]]) -> List[str]:
    """What was reported, to tell whether a later check found anything
    new (notify: changes)."""
    return sorted([f"{i['name']}={i['text']}" for i in updates]
                  + [f"{i['name']}={i['text']}!{i['why']}"
                     for i in problems])


def body(updates: List[Dict[str, Any]],
         problems: List[Dict[str, Any]]) -> str:
    """The text the default template writes (templates/updates.j2)."""
    lines = [f"{i['name']}: {i['text']}" for i in updates]
    lines += [f"{i['name']}: {i['text']}, can't update: {i['why']}"
              for i in problems]
    return "\n".join(lines)
