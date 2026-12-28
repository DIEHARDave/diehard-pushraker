#!/usr/bin/env python3
"""Offline checks for the HelixScreen part (helixscreen/pushraker, the
Notifications screen plugin): python tests/test_helixscreen.py

- manifest.json parses, names the plugin's id and its update source
- every ui/*.xml parses; each plugin_table and bound subject the XML uses
  is defined in main.lua, and each plugin_event it sends has a handler
- main.lua calls only the Moonraker methods the components register
- every installer links the screen part and every uninstaller removes it
- main.lua compiles (when luac5.4 is on the PATH, or in WSL)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import xml.dom.minidom

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(HERE, "helixscreen", "pushraker")
failures = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


def read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as f:
        return f.read()


manifest = json.loads(read("helixscreen", "pushraker", "manifest.json"))
check(manifest["id"] == "pushraker", "manifest id is pushraker")
check(manifest["updates"] == {"entry": "diehard-pushraker",
                              "repo": "DIEHARDave/diehard-pushraker",
                              "path": "helixscreen/pushraker"},
      "manifest's update source is this repository's folder")
check("moonraker_write" in manifest["permissions"], "manifest asks for moonraker_write")

lua = read("helixscreen", "pushraker", "main.lua")
tables = set(re.findall(r'helix\.ui\.table\("([a-z0-9_-]+)"', lua))
subjects = set(re.findall(r'helix\.subject\.(?:string|int)\("([a-z0-9_-]+)"', lua))
handlers = set(re.findall(r'helix\.ui\.on\("([a-z0-9_-]+)"', lua))
handlers |= set(re.findall(r'"(tab_[a-z]+)"', lua))
overlays = set(re.findall(r'helix\.ui\.overlay\("pushraker__([a-z0-9_-]+)"', lua))

ui = os.path.join(PLUGIN, "ui")
components = set()
for name in sorted(os.listdir(ui)):
    text = read("helixscreen", "pushraker", "ui", name)
    try:
        xml.dom.minidom.parseString(text)
        ok = True
    except Exception:
        ok = False
    check(ok, f"ui/{name} parses")
    check(name.startswith("pushraker__") and name.endswith(".xml"),
          f"ui/{name} has the plugin's prefix")
    components.add(name[len("pushraker__"):-len(".xml")])
    for t in re.findall(r'<plugin_table name="pushraker__([a-z0-9_-]+)"', text):
        check(t in tables, f"ui/{name}: table {t} is defined in main.lua")
    for s in re.findall(r'(?:bind_text|subject)="pushraker__([a-z0-9_-]+)"', text):
        check(s in subjects, f"ui/{name}: subject {s} is defined in main.lua")
    for h in re.findall(r'user_data="pushraker__([a-z0-9_-]+)"', text):
        check(h in handlers, f"ui/{name}: event {h} has a handler")
for o in overlays:
    check(o in components, f"overlay {o} has ui/pushraker__{o}.xml")
for w in manifest.get("widgets", []):
    check(w["component"][len("pushraker__"):] in components,
          f"widget {w['id']}'s component exists")
for s in manifest.get("settings", []):
    if s["type"] == "action":
        check(s["callback"][len("pushraker__"):] in handlers,
              f"setting {s['key']}'s callback has a handler")

# Moonraker methods: an endpoint with GET and POST has get_/post_ names
methods = set(re.findall(r'"(server\.[a-z_]+\.[a-z_]+)"', lua))
known = {"server.pushraker.get_config", "server.pushraker.post_config",
         "server.pushraker.test",
         "server.pushraker_addons.get_power", "server.pushraker_addons.post_power",
         "server.pushraker_updates.get_settings", "server.pushraker_updates.post_settings"}
check(methods and methods <= known, "main.lua calls only known methods: " + ", ".join(sorted(methods - known)))
comp = read("python", "pushraker", "component.py")
check('("config", ["GET", "POST"], self._ep_config)' in comp and
      '("test", ' in comp, "pushraker registers config (GET, POST) and test")
upd = read("moonraker", "components", "pushraker_updates.py")
check("pushraker_addons/power" in upd and "pushraker_updates/settings" in upd,
      "pushraker_updates registers the add-on and update settings endpoints")
lua = read("helixscreen", "pushraker", "main.lua")
check("addons.native" in lua and "save_config({console = v})" in lua
      and "save_config({discord_card = v == \"on\"})" in lua
      and "not u.native" in lua,
      "Add-ons with a pushraker that has them: its own console, Discord card "
      "and update notice settings")
settings = read("python", "pushraker", "settings.py")
check('"console"' in settings,
      "the vendored pushraker has its own console setting")
check("cfg.discord_card ~= nil and" in lua,
      "Add-ons offers the Discord card switch only where pushraker has one")

# Installers
check('helixscreen/link.sh" "$CONFIG_DIR"' in read("platform", "zmod", "install.sh"),
      "Zmod install.sh links the screen part")
check('helixscreen/link.sh" --remove "$CONFIG_DIR"' in read("platform", "zmod", "uninstall.sh"),
      "Zmod uninstall.sh removes it")
check('helixscreen/link.sh" "$CONFIG_DIR"' in read("platform", "flsun", "install.sh"),
      "FLSUN install.sh links the screen part")
check('helixscreen/link.sh" --remove "$CONFIG_DIR"' in read("platform", "flsun", "uninstall.sh"),
      "FLSUN uninstall.sh removes it")
check('helixscreen.sh"' in read("root", "install.sh"), "Kiln root/install.sh links it")
check('helixscreen.sh" --remove' in read("root", "uninstall.sh"), "Kiln root/uninstall.sh removes it")
check("exec /bin/sh ./install.sh" in read("root", "update.sh"),
      "Kiln root/update.sh runs install.sh (so the link too)")
modes = subprocess.run(["git", "ls-files", "-s", "helixscreen/link.sh", "root/helixscreen.sh"],
                       cwd=HERE, capture_output=True, text=True).stdout.split("\n")
check(sum(1 for m in modes if m.startswith("100755")) == 2,
      "link.sh and root/helixscreen.sh executable in git")
for script in ("helixscreen/link.sh", "root/helixscreen.sh"):
    sh = shutil.which("sh")
    if sh:
        r = subprocess.run([sh, "-n", script], cwd=HERE, capture_output=True, text=True)
        check(r.returncode == 0, f"{script} parses: {r.stderr.strip()}")

# Lua
luac = shutil.which("luac5.4") or shutil.which("luac")
cmd = [luac, "-p", "main.lua"] if luac else None
if not cmd and shutil.which("wsl"):
    cmd = ["wsl", "-e", "luac5.4", "-p", "main.lua"]
if cmd:
    try:
        r = subprocess.run(cmd, cwd=PLUGIN, capture_output=True, text=True, timeout=60)
        check(r.returncode == 0, "main.lua compiles: " + (r.stderr.strip() or "ok"))
    except Exception as e:
        print(f"skip main.lua compile ({e})")
else:
    print("skip main.lua compile (no luac5.4)")

print()
if failures:
    print(f"{len(failures)} FAILED")
    sys.exit(1)
print("all ok")
