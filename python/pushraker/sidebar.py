# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""Mainsail's sidebar: a "Push notifications" link to the settings page.

Mainsail reads custom sidebar links from .theme/navi.json in Moonraker's
"config" root: a list of {title, href, target, position, icon}. This adds
pushraker's entry there (or takes it out again), keeping every other
entry. Its href is the settings page Moonraker serves, a path on the
address Mainsail itself was opened with (Mainsail's nginx passes /server
to Moonraker), so it works whatever the printer's address or port.

.theme may be a theme's own git checkout, linked into the config folder:
navi.json is then kept out of that repo's git status (.git/info/exclude).
A theme that tracks a navi.json of its own is left alone.

Fluidd has no custom sidebar links, so there is nothing to add for it.
"""

import json
import os
import subprocess
from typing import Any, List

# The page the link opens (component.PAGE_ENDPOINT); the entry is found
# again by it
HREF = "/server/pushraker/page"
TITLE = "Push notifications"
POSITION = 85
# mdi-bell-outline
ICON = ("M10 21H14C14 22.1 13.1 23 12 23S10 22.1 10 21M21 19V20H3V19L5 "
        "17V11C5 7.9 7 5.2 10 4.3V4C10 2.9 10.9 2 12 2S14 2.9 14 4V4.3C17 "
        "5.2 19 7.9 19 11V17L21 19M17 11C17 8.2 14.8 6 12 6S7 8.2 7 11V18H"
        "17V11Z")
# The setting's words
SHOWN, HIDDEN = "shown", "hidden"
CHOICES = (SHOWN, HIDDEN)


def entry() -> dict:
    return {"title": TITLE, "href": HREF, "target": "_blank",
            "position": POSITION, "icon": ICON}


def _ours(e: Any) -> bool:
    return isinstance(e, dict) and str(e.get("href", "")).startswith(HREF)


def _repo(path: str) -> str:
    """The git checkout path is in, if any."""
    d = path
    while d and d != os.path.dirname(d):
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return ""


def _tracked(repo: str, rel: str) -> bool:
    try:
        r = subprocess.run(["git", "-C", repo, "ls-files", "--error-unmatch",
                            rel], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _exclude(repo: str, rel: str) -> None:
    info = os.path.join(repo, ".git", "info")
    if not os.path.isdir(os.path.join(repo, ".git")):
        return      # a worktree or submodule (.git is a file): leave it
    os.makedirs(info, exist_ok=True)
    path = os.path.join(info, "exclude")
    lines: List[str] = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    if "/" + rel in lines:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(("" if not lines or lines[-1] == "" else "\n")
                + "/" + rel + "\n")


def apply(config_dir: str, want: bool) -> str:
    """Adds (want True) or removes pushraker's entry in
    <config_dir>/.theme/navi.json. Returns what it did, "" if nothing
    changed. Never raises for a file it can't use: it says why instead."""
    if not config_dir:
        return ""
    theme = os.path.join(config_dir, ".theme")
    if not os.path.isdir(theme):
        if not want:
            return ""
        try:
            os.makedirs(theme, exist_ok=True)
        except OSError as e:
            return f"Mainsail sidebar link not added: {e}"
    real = os.path.realpath(theme)
    navi = os.path.join(real, "navi.json")
    # Only a theme's own checkout (.theme itself): a config folder backed
    # up with git (klipper-backup and the like) keeps navi.json in it
    repo = _repo(real)
    if repo != real:
        repo = ""
    rel = os.path.relpath(navi, repo).replace(os.sep, "/") if repo else ""
    if repo and _tracked(repo, rel):
        return (f"Mainsail sidebar link not changed: {rel} belongs to the "
                f"theme in {repo}")
    entries: List[Any] = []
    if os.path.exists(navi):
        try:
            with open(navi, encoding="utf-8") as f:
                entries = json.load(f)
        except (OSError, ValueError) as e:
            return f"Mainsail sidebar link not changed: navi.json ({e})"
        if not isinstance(entries, list):
            return ("Mainsail sidebar link not changed: navi.json isn't a "
                    "list")
    new = [e for e in entries if not _ours(e)] + ([entry()] if want else [])
    if new == entries:
        return ""
    try:
        if new:
            tmp = navi + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(new, f, indent=2)
                f.write("\n")
            os.replace(tmp, navi)
        else:
            os.remove(navi)
        if repo and want:
            _exclude(repo, rel)
    except OSError as e:
        return f"Mainsail sidebar link not changed: {e}"
    return (f"Mainsail sidebar link {'added to' if want else 'removed from'}"
            f" {navi}")
