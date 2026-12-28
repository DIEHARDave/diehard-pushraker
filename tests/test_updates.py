#!/usr/bin/env python3
"""Offline checks for pushraker_updates.py: python tests/test_updates.py

A fake
Moonraker (update manager, klippy connection, pushraker's destinations)
and a fake Discord (every HTTP call recorded, canned answers):

- which entries count as updates, and their order (Moonraker, OS last)
- check_time / check_days and the next run
- a check with a channel webhook: link buttons to the page; notify:
  changes sends once; force sends again
- a check with a bot DM: interactive buttons; the Gateway is wanted
- clicks: another printer's card, a stranger, an old card, confirm,
  cancel, while printing, the update itself and the edited card
- a list cut short by Moonraker's restart continues at start
- "Printer on" / "Klipper restarted": which Klipper ready sends which,
  the page's choices, pushraker's destinations for them
"""

import asyncio
import glob
import importlib.util
import json
import os
import sys
import subprocess
import tempfile
import types
import datetime

# tests/ is one level below the plugin
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
failures = []
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        failures.append(msg)


path = [p for p in glob.glob(os.path.join(HERE, "**", "pushraker_updates.py"),
                             recursive=True) if "__pycache__" not in p][0]
spec = importlib.util.spec_from_file_location("pushraker_updates", path)
pu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pu)

# ---- the AD5X-2's status of 2026-11-18, trimmed, plus made-up entries ----
VI = {
    "moonraker": {"configured_type": "kiln_app", "version": "v0.11.0-4",
                  "remote_version": "v0.11.0-4", "is_valid": True},
    "klipper": {"configured_type": "kiln_app", "version": "v0.13.0-827",
                "remote_version": "v0.13.0-827", "is_valid": True},
    "fluidd": {"configured_type": "web", "version": "v1.38.0",
               "remote_version": "v1.38.1", "is_valid": True},
    "ff_nfc": {"configured_type": "git_repo", "version": "v0.2.6-2",
               "remote_version": "v0.2.6-2", "is_valid": True,
               "is_dirty": False, "commits_behind_count": 0},
    "Kiln OS": {"configured_type": "kiln_os", "version": "v1.0.0-rc3",
                "remote_version": "v1.0.0-rc3", "is_valid": True},
}

ups, probs = pu.pending(VI)
check([u["name"] for u in ups] == ["fluidd"] and not probs,
      "AD5X-2 status: only fluidd has an update")
check(ups[0]["text"] == "v1.38.0 → v1.38.1", "fluidd's text: " + ups[0]["text"])

more = json.loads(json.dumps(VI))
more["moonraker"]["remote_version"] = "v0.11.0-9"
more["Kiln OS"]["remote_version"] = "v1.0.0"
more["klipper"]["commits_behind_count"] = 3
more["klipper"]["remote_version"] = "v0.13.0-830"
more["ff_nfc"].update(remote_version="v0.2.7-0", is_dirty=True)
more["system"] = {"package_count": 2, "package_list": ["a", "b"]}
ups, probs = pu.pending(more, ignore={"fluidd"})
check([u["name"] for u in ups] == ["klipper", "system", "moonraker",
                                   "Kiln OS"],
      "order: klipper, system, moonraker, OS last; ignore works")
check([p["name"] for p in probs] == ["ff_nfc"] and
      probs[0]["why"] == "has local changes",
      "a dirty repo is a problem, not a button")
check("(+3 commits)" in ups[0]["text"], "commits behind shown")
check(ups[1]["text"] == "2 packages", "system packages counted")

# ---- schedule -------------------------------------------------------------
check(pu.parse_times("21:30, 9:00") == [(9, 0), (21, 30)], "check_time list")
check(pu.parse_days("weekdays") == [0, 1, 2, 3, 4] and
      pu.parse_days("Sat, sun") == [5, 6], "check_days names")
for bad in ("25:00", "nine"):
    try:
        pu.parse_times(bad)
        check(False, f"check_time {bad} refused")
    except ValueError:
        check(True, f"check_time {bad} refused")
utc = datetime.timezone.utc
wed = datetime.datetime(2026, 11, 18, 10, 0, tzinfo=utc)   # a Wednesday
check(pu.next_run(wed, [(9, 0)], list(range(7))) ==
      datetime.datetime(2026, 11, 19, 9, 0, tzinfo=utc),
      "09:00 daily at 10:00 Wed: Thu 09:00")
check(pu.next_run(wed, [(9, 0), (21, 0)], list(range(7))) ==
      datetime.datetime(2026, 11, 18, 21, 0, tzinfo=utc),
      "second time the same day")
check(pu.next_run(wed, [(9, 0)], [6]) ==
      datetime.datetime(2026, 11, 22, 9, 0, tzinfo=utc),
      "sun only: next Sunday")
try:
    from zoneinfo import ZoneInfo
    den = ZoneInfo("America/Denver")
except Exception:
    den = None
if den is not None:
    at = pu.next_run(wed.astimezone(den), [(9, 0)], list(range(7)))
    check(at.astimezone(utc) == datetime.datetime(2026, 11, 18, 16, 0,
                                                   tzinfo=utc),
          "09:00 America/Denver = 16:00 UTC (10:00 UTC is 03:00 there)")

# ---- fake Moonraker -------------------------------------------------------


class ServerError(Exception):
    def __init__(self, msg, status_code=400):
        super().__init__(msg)
        self.status_code = status_code


class RequestType:
    GET = "GET"
    POST = "POST"


class APIDef:
    def __init__(self, fn):
        self.fn = fn

    async def request(self, args, rtype):
        return await self.fn(args, rtype)


fake_common = types.ModuleType("fake_moonraker_common")
fake_common.RequestType = RequestType


class APIDefinition:
    _cache = {}


fake_common.APIDefinition = APIDefinition
sys.modules["fake_moonraker_common"] = fake_common


class UpdateManager:
    def __init__(self):
        self.vi = json.loads(json.dumps(VI))
        self.upgraded = []
        self.refreshes = 0
        self.fail = {}
        c = APIDefinition._cache
        c["/machine/update/refresh"] = APIDef(self.refresh)
        c["/machine/update/status"] = APIDef(self.status)
        c["/machine/update/upgrade"] = APIDef(self.upgrade)

    async def refresh(self, args, rtype):
        self.refreshes += 1
        return {"version_info": self.vi, "busy": False}

    async def status(self, args, rtype):
        return {"version_info": self.vi, "busy": False}

    async def upgrade(self, args, rtype):
        name = args["name"]
        self.upgraded.append(name)
        if name in self.fail:
            raise ServerError(self.fail[name], 500)
        info = self.vi[name]
        info["version"] = info["remote_version"]
        return "ok"


class Loop:
    def __init__(self):
        self.aioloop = asyncio.get_event_loop()

    def create_task(self, coro):
        return asyncio.ensure_future(coro)

    async def run_in_thread(self, fn, *args):
        return fn(*args)


class Kconn:
    printing = False

    def is_printing(self):
        return self.printing


class Srv:
    """An Apprise server object as pushraker builds them."""
    def __init__(self, schema, user=None, host=None, fullpath=None, qsd=None):
        self._default_args = {"schema": schema, "user": user, "host": host,
                              "fullpath": fullpath, "qsd": qsd or {}}


class Dest:
    def __init__(self, *srvs):
        self.ap = list(srvs)


class Push:
    name = "AD5X-2"
    tz = utc
    web_ui_url = ""
    rows = {}


class Server:
    error = ServerError

    def __init__(self, data):
        self.loop = Loop()
        self.data = data
        self.comps = {"klippy_connection": Kconn(), "pushraker": Push()}
        self.endpoints = {}
        self.remote = {}
        self.events = {}

    def get_event_loop(self):
        return self.loop

    def get_app_args(self):
        return {"data_path": self.data}

    def register_endpoint(self, path, methods, cb):
        self.endpoints[path] = cb

    def register_remote_method(self, name, cb):
        self.remote[name] = cb

    def register_event_handler(self, name, cb):
        self.events[name] = cb

    def lookup_component(self, name):
        return self.comps[name]


class Config:
    def __init__(self, server, opts):
        self.server, self.opts = server, opts
        self.error = ValueError

    def get_server(self):
        return self.server

    def get_name(self):
        return "pushraker_updates"

    def get(self, key, default=""):
        return self.opts.get(key, default)

    def getboolean(self, key, default):
        v = self.opts.get(key)
        return default if v is None else str(v).lower() in ("true", "1")

    def gettemplate(self, key):
        v = self.opts[key]
        return types.SimpleNamespace(render=lambda: v)


# ---- fake Discord ---------------------------------------------------------
calls = []
msg_ids = iter(range(900000000000000000, 900000000000001000))


async def fake_http(self, method, url, headers=None, body=None):
    calls.append((method, url, headers or {}, body))
    if url.endswith("/users/@me/channels"):
        return 200, {"id": "111111111111111111"}
    if "/channels/" in url and url.endswith("/messages") and method == "POST":
        return 200, {"id": str(next(msg_ids))}
    if url.endswith("/oauth2/applications/@me"):
        return 200, {"id": "5", "owner": {"id": "222222222222222222"}}
    return 200, {}

pu.PushrakerUpdates._http = fake_http
started_gateways = []


async def no_gateway(self):
    started_gateways.append(self.key)

real_run = pu.Gateway.run
pu.Gateway.run = no_gateway
pu.local_address = lambda: "10.0.1.179"


made = []


def make(opts, rows, data=None):
    data = data or tempfile.mkdtemp()
    server = Server(data)
    server.comps["pushraker"].rows = rows
    um = UpdateManager()
    comp = pu.PushrakerUpdates(Config(server, opts))
    made.append(comp)
    return comp, server, um, data


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def walk(payload):
    out = []

    def go(c):
        out.append(c)
        for k in ("components",):
            for x in c.get(k) or []:
                go(x)
        if c.get("accessory"):
            go(c["accessory"])
    for c in payload.get("components") or []:
        go(c)
    return out


def buttons(payload):
    return [c for c in walk(payload) if c.get("type") == 2]


def text(payload):
    parts = [c["content"] for c in walk(payload) if c.get("type") == 10]
    for e in payload.get("embeds") or []:
        parts += [e.get("title", ""), e.get("description", "")]
    return "\n".join(parts)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)

asyncio.set_event_loop(asyncio.new_event_loop())

# ---- webhook: link buttons ------------------------------------------------
hook_rows = {"complete": ("render", [Dest(Srv(
    "discordhook", host="123456789012345678", fullpath="/tok-en",
    qsd={"name": "AD5X-2"}))])}
comp, server, um, data = make({}, hook_rows)
run(comp.component_init())
calls.clear()
res = run(comp.check())
check(res["sent"] and res["to"] == ["discord webhook"], f"webhook check sent: {res.get('to')}")
post = [c for c in calls if "/webhooks/" in c[1]]
check(len(post) == 1 and "with_components=true" in post[0][1],
      "one webhook post, with_components=true")
card = post[0][3]
btns = buttons(card)
check(card.get("flags") == 1 << 15 and card["components"][0]["type"] == 17,
      "one card: a Components V2 container")
sec = [c for c in walk(card) if c.get("type") == 9]
check(len(sec) == 1 and "fluidd" in sec[0]["components"][0]["content"] and
      sec[0]["accessory"]["style"] == 5 and sec[0]["accessory"]["url"] ==
      "http://10.0.1.179:82/pushraker-updates/?name=fluidd",
      "fluidd's link button sits beside it in the card")
check([b["label"] for b in btns] == ["Update", "Open AD5X-2 in browser"] and
      btns[-1]["url"] == "http://10.0.1.179/",
      "no Update all; a link to the web UI instead: "
      + str([b.get("label") for b in btns]))
check(card["username"] == "AD5X-2", "webhook keeps the printer name")
calls.clear()
res = run(comp.check())
check(not res["sent"] and "already" in res["why"] and not calls,
      "notify: changes: same updates not sent again")
res = run(comp.check(force=True))
check(res["sent"], "force sends again")
check(not started_gateways, "no Gateway for a webhook-only setup")
um.vi["fluidd"]["version"] = "v1.38.1"
res = run(comp.check())
check(not res["sent"] and res["why"] == "up to date" and
      comp.state["notice"] is None, "up to date clears the notice")
server.comps["klippy_connection"].printing = True
try:
    run(comp.check())
    check(False, "check refused while printing")
except pu.Busy:
    check(True, "check refused while printing (retried later)")
server.comps["klippy_connection"].printing = False

# Discord refuses the link buttons: the links go in the text
um.vi["fluidd"]["version"] = "v1.38.0"
calls.clear()
orig = pu.PushrakerUpdates._http


async def refuse_components(self, method, url, headers=None, body=None):
    calls.append((method, url, headers or {}, body))
    if "/webhooks/" in url and body.get("components"):
        return 400, {"message": "Invalid Form Body"}
    return 200, {}

pu.PushrakerUpdates._http = refuse_components
res = run(comp.check(force=True))
check(res["sent"] and len(calls) == 2 and
      "[update](http://10.0.1.179:82/pushraker-updates/?name=fluidd)" in
      calls[1][3]["embeds"][0]["description"] and
      "in browser](http://10.0.1.179/)" in calls[1][3]["embeds"][0]["description"],
      "refused link buttons: sent again with the links in the text")
pu.PushrakerUpdates._http = orig

# ---- bot DM: real buttons ---------------------------------------------------
USER = "333333333333333333"
dm_rows = {"complete": ("render", [Dest(Srv(
    "discorddm", user="BOT.TOKEN", host=USER))]),
    "error": ("render", [Dest(Srv(
        "discorddm", user="BOT.TOKEN", host=USER))])}
um_vi_more = json.loads(json.dumps(VI))
um_vi_more["moonraker"]["remote_version"] = "v0.11.0-9"
comp, server, um, data = make({}, dm_rows)
um.vi = um_vi_more
run(comp.component_init())
calls.clear()
res = run(comp.check())
posts = [c for c in calls if c[1].endswith("/messages")]
check(res["sent"] and len(posts) == 1,
      "bot DM: one message for two rows with the same DM")
check(posts[0][2].get("Authorization") == "Bot BOT.TOKEN", "sent as the bot")
btns = buttons(posts[0][3])
pid, nonce = comp.state["printer"], comp.state["notice"]["nonce"]
check([b.get("custom_id") for b in btns] ==
      [f"pru:{pid}:{nonce}:u:0", f"pru:{pid}:{nonce}:u:1", None] and
      btns[-1]["style"] == 5,
      "buttons: Update fluidd, Update moonraker (in the card), web UI link")
check(started_gateways == [pu.key_of("BOT.TOKEN")],
      "Gateway opened for the bot with buttons out")
gw = comp._gateways[pu.key_of("BOT.TOKEN")]
msg_id = comp.state["notice"]["messages"][0]["message"]


def click(cid, user=USER):
    return {"id": "1", "token": "itok", "type": 3,
            "channel_id": "111111111111111111",
            "message": {"id": msg_id}, "user": {"id": user},
            "data": {"custom_id": cid}}


def replies():
    return [c for c in calls if "/interactions/" in c[1]]

calls.clear()
run(comp.on_interaction(gw, click(f"pru:ffffff:{nonce}:u:0")))
check(not calls, "another printer's card: no answer (that printer answers)")
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:y:0",
                                  user="444444444444444444")))
r = replies()
check(len(r) == 1 and r[0][3]["type"] == 4 and
      r[0][3]["data"]["flags"] == 64 and not um.upgraded,
      "a stranger gets a private refusal; nothing runs")
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:00000000:y:0")))
check("out of date" in replies()[0][3]["data"]["content"],
      "an old card's button is refused")
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:y:*")))
check("Unknown" in replies()[0][3]["data"]["content"] and not um.upgraded,
      "an Update all click (first cards) runs nothing")
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:u:1")))
r = replies()[0][3]
cbtn = buttons(r["data"])
check(r["type"] == 7 and cbtn[0]["custom_id"] == f"pru:{pid}:{nonce}:y:1"
      and len(cbtn) == 2 and "restart" in text(r["data"]),
      "Update moonraker asks to confirm, says Moonraker restarts")
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:n:-")))
r = replies()[0][3]
check(r["type"] == 7 and len(buttons(r["data"])) == 3,
      "Cancel puts the buttons back")
server.comps["klippy_connection"].printing = True
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:y:0")))
check("printing" in replies()[0][3]["data"]["content"] and not um.upgraded,
      "confirm while printing: refused")
server.comps["klippy_connection"].printing = False
calls.clear()
run(comp.on_interaction(gw, click(f"pru:{pid}:{nonce}:y:0")))
run(settle())
check(um.upgraded == ["fluidd"], "confirm runs the fluidd update")
edits = [c for c in calls if c[0] == "PATCH"]
final = edits[-1][3]
desc = text(final)
check("✅ **fluidd** v1.38.1" in desc and "Still available" in desc and
      "moonraker" in desc, "the card shows the result and what is left")
running = [c for c in calls if c[0] == "POST" and "/interactions/" in c[1]]
check(running and not [b for b in buttons(running[-1][3]["data"])],
      "no buttons while it runs")
fbtn = [b for b in buttons(final) if b.get("custom_id")]
new_nonce = comp.state["notice"]["nonce"]
check(new_nonce != nonce and len(fbtn) == 1 and
      fbtn[0]["custom_id"] == f"pru:{pid}:{new_nonce}:u:0",
      "new buttons (new nonce) for moonraker only")
check(comp.state["queue"] is None, "the list is done")

# ---- Moonraker's own update: cut short by its restart, finished at start ---
comp.state["queue"] = {"names": [], "results": [],
    "current": "moonraker", "user": USER,
    "message": {"bot": pu.key_of("BOT.TOKEN"),
                "channel": "111111111111111111", "message": msg_id}}
comp._save()
um.vi["moonraker"]["version"] = "v0.11.0-9"     # it did update
comp2, server2, um2, _ = make({}, dm_rows, data=data)
um2.vi = um.vi
calls.clear()
run(comp2.component_init())
run(settle())
run(asyncio.sleep(0.05))
run(settle())
check(um2.upgraded == [], "after the restart: nothing runs again")
desc = text([c for c in calls if c[0] == "PATCH"][-1][3])
check("✅ **moonraker** v0.11.0-9" in desc and "Update done" in desc,
      "the card shows moonraker's result, from its version")
check(comp2.state["queue"] is None and comp2.state["notice"] is None,
      "everything updated: no notice left")

# a failing update
comp3, server3, um3, _ = make({}, dm_rows)
um3.vi["fluidd"]["remote_version"] = "v1.38.1"
um3.fail["fluidd"] = "Error updating fluidd: download failed"
run(comp3.component_init())
run(comp3.check())
n3 = comp3.state["notice"]["nonce"]
gw3 = comp3._gateways[pu.key_of("BOT.TOKEN")]
msg_id = comp3.state["notice"]["messages"][0]["message"]
calls.clear()
run(comp3.on_interaction(gw3, click(f"pru:{comp3.state['printer']}:{n3}:y:0")))
run(settle())
final = [c for c in calls if c[0] == "PATCH"][-1][3]
check("⚠️ Update failed" in text(final) and
      "download failed" in text(final),
      "a failed update shows the error")

# confirm: False: one click runs it
comp4, _, um4, _ = make({"confirm": "False"}, dm_rows)
run(comp4.component_init())
run(comp4.check())
b4 = buttons(comp4._card(comp4.state["notice"], "bot"))
check(b4[0]["custom_id"].split(":")[3] == "y", "confirm: False skips the question")

# many updates: at most SECTIONS_MAX entries, under Discord's 40 components
many = {"nonce": "n", "items": [{"name": f"p{i}", "text": "a → b", "kind": ""}
                                for i in range(30)], "problems": []}
c = comp4._card(many, "bot")
check(len(walk(c)) <= 40 and "and 20 more" in text(c),
      f"30 updates: {len(walk(c))} components, the rest in the web UI")

# own bot in a server channel; only the owner and allowed_users may click
comp5, _, _, _ = make({"bot_token": "OWN.BOT", "channel": "555555555555555555",
                       "allowed_users": "666666666666666666"}, hook_rows)
run(comp5.component_init())
calls.clear()
res = run(comp5.check())
urls = [c[1] for c in calls]
check(any(u.endswith("/channels/555555555555555555/messages") for u in urls)
      and not any("/webhooks/" in u for u in urls),
      "own bot posts in its channel; webhooks: auto skips the webhook")
b = comp5._destinations()["bots"][pu.key_of("OWN.BOT")]
allowed = run(comp5._allowed(b))
check(allowed == {"222222222222222222", "666666666666666666"},
      "allowed: the bot's owner and allowed_users")

# the settings page's add-on version
check([pu.addons_version(v) for v in ("v1.2.0-0", "v1.2.0-3", "?", "", "0.3")]
      == ["1.2.0", "1.2.0-3", "", "", "0.3"], "add-on version text")
comp6, server6, um5, _ = make({}, hook_rows)
um5.vi["diehard-pushraker"] = {"configured_type": "git_repo",
                            "version": "v1.1.0-2", "remote_version": "v1.1.0-2"}
info = run(server6.endpoints["/server/pushraker_addons/info"](None))
check(info == {"name": "diehard-pushraker", "version": "1.1.0-2",
               "url": "https://github.com/DIEHARDave/diehard-pushraker"},
      f"add-on info finds the installed plugin's entry: {info}")
pages = [p for p in glob.glob(os.path.join(HERE, "**", "*.py"), recursive=True)
         if os.path.basename(p) == "vendor.py"]
check(pages and all("/server/pushraker_addons/info" in open(p, encoding="utf-8").read()
                    for p in pages),
      "the page patch (tools/vendor.py) asks for the add-on version")

# ---- the settings page's System section ---------------------------------
class Req:
    def __init__(self, method, args=None):
        self.method, self.args = method, args or {}

    def get_request_type(self):
        return types.SimpleNamespace(name=self.method)

    def get_action(self):
        return self.method

    def get_client_connection(self):     # over Moonraker's websocket
        return self

    def get_args(self):
        return self.args

    def get_boolean(self, key, default):
        return default


check(pu.normalize({"check_time": "21:00,9:00", "check_days": ["sun", "mon"],
                    "ignore": "b, a"}) ==
      {"enabled": True, "check_time": "09:00, 21:00",
       "check_days": "mon, sun", "timezone": "", "notify": "changes",
       "ignore": ["a", "b"], "confirm": True, "other_services": False},
      "settings normalized: times sorted, days by name, ignore a list")
check(pu.normalize({"check_time": "07:30", "check_days": [d for d, _ in
      [("mon", 0), ("tue", 0), ("wed", 0), ("thu", 0), ("fri", 0),
       ("sat", 0), ("sun", 0)]]})["check_days"] == "daily",
      "all seven days are daily")
for bad, why in (({"check_time": "25:00"}, "check_time"),
                 ({"check_days": []}, "check_days"),
                 ({"notify": "sometimes"}, "notify"),
                 ({"timezone": "Mars/Base"}, "timezone")):
    try:
        pu.normalize(dict({"check_time": "09:00"}, **bad))
        check(False, f"bad {why} refused")
    except ValueError as e:
        check(why in str(e), f"bad {why} refused: {e}")

data7 = tempfile.mkdtemp()
comp7, server7, um7, _ = make({"check_time": "09:00", "notify": "changes"},
                              hook_rows, data=data7)
run(comp7.component_init())
ep = server7.endpoints["/server/pushraker_updates/settings"]
got = run(ep(Req("GET")))
check(got["settings"]["check_time"] == "09:00" and got["settings"]["enabled"]
      and "fluidd" in got["entries"] and got["defaults"] == got["settings"],
      "GET: the moonraker.conf values, and the update manager's entries")
try:
    run(ep(Req("POST", {"check_time": "nope"})))
    check(False, "POST with a bad time refused")
except ServerError as e:
    check(e.status_code == 400 and comp7.settings["check_time"] == "09:00",
          "POST with a bad time refused (400), nothing changed")
got = run(ep(Req("POST", {"enabled": False, "check_time": "06:15, 18:45",
                          "check_days": ["sat", "sun"], "notify": "always",
                          "ignore": ["mainsail"], "junk": 1})))
check(not comp7.enabled and comp7.times == [(6, 15), (18, 45)] and
      comp7.days == [5, 6] and comp7.repeat == "always" and
      comp7.ignore == {"mainsail"}, "POST applies at once")
check(got["next_check"] is None, "off: no next check")
got = run(ep(Req("POST", {"enabled": True})))
check(got["next_check"] and got["next_check"][11:16] in ("06:15", "18:45"),
      f"the answer already has the new next check: {got['next_check']}")
run(ep(Req("POST", {"enabled": False})))
saved = json.load(open(os.path.join(data7, ".pushraker_updates.json")))
check(saved["settings"] == {"enabled": False, "check_time": "06:15, 18:45",
                            "check_days": "sat, sun", "notify": "always",
                            "ignore": ["mainsail"]},
      "only what differs from moonraker.conf is kept")
run(comp7.close())
comp8, server8, _, _ = make({"check_time": "09:00"}, hook_rows, data=data7)
check(comp8.settings["check_time"] == "06:15, 18:45" and not comp8.enabled,
      "saved settings win over moonraker.conf after a restart")
# The scheduler follows a change at once
run(comp8.component_init())
run(settle())
check(comp8._next is None, "off: the scheduler waits")
run(server8.endpoints["/server/pushraker_updates/settings"](
    Req("POST", {"enabled": True})))
run(settle())
run(asyncio.sleep(0.01))
run(settle())
check(comp8._next is not None and (comp8._next.hour, comp8._next.minute)
      in ((6, 15), (18, 45)), f"on again: next check {comp8._next}")
run(comp8.close())

# ---- which port the pages are on; Mainsail's sidebar link -----------------
tmp9 = tempfile.mkdtemp()
srv81 = os.path.join(tmp9, "nginx.conf")
snip = os.path.join(tmp9, "port81.d", "diehard-pushraker.conf")
pairs = ((srv81, snip),)
check(pu.pages_port(pairs) == ":82", "no port 81 server: :82")
open(srv81, "w").write("server {\n  listen 81;\n  include %s/*.conf;\n}\n"
                       % os.path.dirname(snip))
check(pu.pages_port(pairs) == ":82", "port 81 includes the folder, no snippet yet: :82")
os.makedirs(os.path.dirname(snip))
open(snip, "w").write("location /notifications/ {}\n")
check(pu.pages_port(pairs) == ":81", "port 81 server with the snippet: :81")
open(srv81, "w").write("server {\n  listen 81;\n}\n")
check(pu.pages_port(pairs) == ":82", "an older port 81 server without the include: :82")

cfg = tempfile.mkdtemp()
msg = pu.sidebar_entry(cfg, True)
navi = json.load(open(os.path.join(cfg, ".theme", "navi.json")))
check(len(navi) == 1 and navi[0]["href"] == pu.NAVI_HREF and
      navi[0]["target"] == "_blank" and "added" in msg,
      "no .theme yet: created, with the entry")
mine = {"title": "Spoolman", "href": "http://x:7912"}
json.dump([mine] + navi, open(os.path.join(cfg, ".theme", "navi.json"), "w"))
check(pu.sidebar_entry(cfg, True) == "", "already there: nothing written")
pu.sidebar_entry(cfg, False)
check(json.load(open(os.path.join(cfg, ".theme", "navi.json"))) == [mine],
      "removed again, other entries kept")
# .theme linked into a theme repo (FF_Themes): kept out of its git status
if subprocess.run(["git", "--version"], capture_output=True).returncode == 0:
    repo = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", repo], check=True)
    os.makedirs(os.path.join(repo, "themes", "zmod-ad5x"))
    open(os.path.join(repo, "themes", "zmod-ad5x", "custom.css"), "w").write("")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    cfg2 = tempfile.mkdtemp()
    target = os.path.join(repo, "themes", "zmod-ad5x")
    try:
        os.symlink(target, os.path.join(cfg2, ".theme"),
                   target_is_directory=True)
        linked = True
    except OSError:
        linked = False      # Windows without symlink rights
    if linked:
        pu.sidebar_entry(cfg2, True)
        st = subprocess.run(["git", "-C", repo, "status", "--porcelain"],
                            capture_output=True, text=True).stdout
        check(os.path.exists(os.path.join(target, "navi.json")) and
              "navi.json" not in st,
              "inside a theme repo: written there, not in its git status")
        open(os.path.join(target, "navi.json"), "w").write("[]")
        subprocess.run(["git", "-C", repo, "add", "-f", "themes/zmod-ad5x/navi.json"], check=True)
        check("belongs to the theme" in pu.sidebar_entry(cfg2, True),
              "a theme's own tracked navi.json is left alone")
    else:
        print("skip theme repo check (no symlinks here)")

# status endpoint, remote method registered
st = run(server.endpoints["/server/pushraker_updates/status"](None))
check("next_check" in st and "pushraker_check_updates" in server.remote,
      "status endpoint and Klipper remote method")

# ---- the Gateway against a stand-in Discord Gateway (needs tornado) ------
try:
    import tornado.web
    import tornado.websocket
except ImportError:
    tornado = None
    print("skip Gateway checks (pip install tornado)")
if tornado is not None:
    seen = []
    clicks = []

    class FakeGateway(tornado.websocket.WebSocketHandler):
        def send(self, msg):
            try:
                self.write_message(msg)
            except tornado.websocket.WebSocketClosedError:
                pass    # the client already went (op 7: it reconnects)

        def open(self):
            self.n = len(seen)
            self.send(json.dumps(
                {"op": 10, "d": {"heartbeat_interval": 50}}))

        def on_message(self, raw):
            p = json.loads(raw)
            seen.append(p["op"])
            if p["op"] == 1:
                self.send(json.dumps({"op": 11}))
            elif p["op"] == 2:
                self.send(json.dumps({
                    "op": 0, "s": 1, "t": "READY",
                    "d": {"session_id": "S1",
                          "resume_gateway_url": URL}}))
                self.send(json.dumps({
                    "op": 0, "s": 2, "t": "INTERACTION_CREATE",
                    "d": {"type": 3, "id": "9", "token": "t",
                          "data": {"custom_id": "pru:x:y:u:0"}}}))
                # Discord asks to reconnect: the client resumes
                self.send(json.dumps({"op": 7}))
            elif p["op"] == 6:
                seen.append(("resume", p["d"]["session_id"], p["d"]["seq"]))
                self.close(4004)

    app = tornado.web.Application([(r"/", FakeGateway)])
    srv = app.listen(0, "127.0.0.1")
    port = list(srv._sockets.values())[0].getsockname()[1]
    URL = f"ws://127.0.0.1:{port}"
    pu.GATEWAY = URL
    pu.Gateway.run = real_run

    class Owner:
        def _spawn(self, coro):
            asyncio.ensure_future(coro)

        async def on_interaction(self, gw, d):
            clicks.append(d["data"]["custom_id"])

    g = pu.Gateway(Owner(), "k", "TOKEN")

    async def go():
        await asyncio.wait_for(g.run(), 20)
    orig_sleep = asyncio.sleep

    async def fast_sleep(t, *a):
        await orig_sleep(min(t, 0.05), *a)
    pu.asyncio.sleep = fast_sleep
    try:
        run(go())
    except asyncio.TimeoutError:
        pass
    pu.asyncio.sleep = orig_sleep
    check(seen[:1] == [2], "Gateway: IDENTIFY after HELLO")
    check(clicks == ["pru:x:y:u:0"], "Gateway: the click reaches the component")
    check(("resume", "S1", 2) in seen, "Gateway: op 7 -> RESUME with session and seq")
    check(g.state.startswith("stopped") and "token" in g.state,
          "Gateway: close 4004 stops it (wrong token): " + g.state)
    srv.stop()

# ---- Printer on / Klipper restarted ---------------------------------------
pd = pu.normalize_power(None)
check(pd["printer_on"] == {"push": True, "email": False} and
      pd["klipper_restart"] == {"push": False, "email": False} and
      all(pd[r]["push"] for r in ("power_loss", "afc_filament", "afc_backup",
                                  "afc_runout")),
      "power defaults: Klipper restarted off, the others push")
check(pu.normalize_power({"klipper_restart": {"push": 1, "junk": 1},
                          "nope": {"push": True}})["klipper_restart"]
      == {"push": True, "email": False}, "power: saved over defaults, junk dropped")
t, b = pu.power_text("printer_on", "AD5X-2", 95.)
check(t == "🟢 AD5X-2 is on" and b == "The printer booted 1 min 35 s ago.",
      f"printer on text: {t} / {b}")
t, b = pu.power_text("printer_on", "AD5X-2", 42.)
check(b == "The printer booted 42 s ago.", f"printer on, under a minute: {b}")
t, b = pu.power_text("klipper_restart", "AD5X-2", None)
check(t == "🔄 AD5X-2: Klipper restarted" and
      b == "The printer is ready again.", f"restart text: {t} / {b}")

data10 = tempfile.mkdtemp()
comp10, server10, _, _ = make({}, {}, data=data10)
check("server:klippy_ready" in server10.events, "listens for klippy_ready")
pep = server10.endpoints["/server/pushraker_addons/power"]
got = run(pep(Req("GET")))
check(got["rows"] == pu.normalize_power(None) and got["last"] is None,
      "power GET: defaults")
got = run(pep(Req("POST", {"klipper_restart": {"push": True, "email": True},
                           "printer_on": {"email": True}, "junk": 1})))
check(got["rows"]["printer_on"] == {"push": True, "email": True} and
      got["rows"]["klipper_restart"] == {"push": True, "email": True} and
      got["rows"]["power_loss"] == {"push": True, "email": False},
      "power POST: merged per row")
check(got["available"] == ["printer_on", "klipper_restart"],
      "no recovery data or AFC seen: only the two power rows offered")
run(pep(Req("POST", {"printer_on": {"push": False, "email": False}})))
run(comp10.close())
comp11, server11, _, _ = make({}, {}, data=data10)
check(comp11.power["printer_on"] == {"push": False, "email": False} and
      comp11.power["klipper_restart"]["push"], "power choices survive a restart")

# Which ready sends which (the sending itself recorded)
sent_rows = []


async def fake_notice(rid):
    sent_rows.append(rid)
    return True
real_uptime, real_boot = pu.uptime, pu.boot_id
pu.boot_id = lambda: ""
for up, first_expect in ((42., ["printer_on"]), (5000., [])):
    pu.uptime = lambda up=up: up
    c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
    c._power_notice = fake_notice
    sent_rows.clear()
    run(sv.events["server:klippy_ready"]())
    run(settle())
    check(sent_rows == first_expect,
          f"first ready at uptime {up:.0f} s: {first_expect or 'nothing'}")
    run(sv.events["server:klippy_ready"]())
    run(settle())
    check(sent_rows == first_expect,
          "a later ready: nothing (Klipper restarted is off by default)")
    c.power["klipper_restart"]["push"] = True
    run(sv.events["server:klippy_ready"]())
    run(settle())
    check(sent_rows == first_expect + ["klipper_restart"],
          "a later ready with Klipper restarted on: sent")
    run(c.close())
pu.uptime = lambda: 42.
c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
c._power_notice = fake_notice
c.power["printer_on"] = {"push": False, "email": False}
sent_rows.clear()
run(sv.events["server:klippy_ready"]())
run(settle())
check(sent_rows == [], "Printer on off: nothing at boot")
run(c.close())

# Once per boot: a Moonraker restart soon after boot sends nothing
pu.boot_id = lambda: "boot-a"
data12 = tempfile.mkdtemp()
c, sv, _, _ = make({}, {}, data=data12)
c._power_notice = fake_notice
sent_rows.clear()
run(sv.events["server:klippy_ready"]())
run(settle())
run(c.close())
c, sv, _, _ = make({}, {}, data=data12)
c._power_notice = fake_notice
run(sv.events["server:klippy_ready"]())
run(settle())
check(sent_rows == ["printer_on"],
      "Moonraker restarted in the same boot: no second Printer on")
run(c.close())
pu.boot_id = lambda: "boot-b"
c, sv, _, _ = make({}, {}, data=data12)
c._power_notice = fake_notice
run(sv.events["server:klippy_ready"]())
run(settle())
check(sent_rows == ["printer_on", "printer_on"], "the next boot: Printer on")
run(c.close())
pu.uptime, pu.boot_id = real_uptime, real_boot

# ---- Print interrupted ----------------------------------------------------
zf = os.path.join(tempfile.mkdtemp(), "klipper_data.json")
json.dump({"position": [94.5, 69.7, 3, 1785.9], "file_params": {
    "file_position": 2474032,
    "file_path": "/usr/data/gcodes/3mf_print/Clicker_PLA.gcode"}},
    open(zf, "w"))
zi = pu.zmod_interrupted(zf)
check(zi == {"file": "Clicker_PLA.gcode", "z": 3.0, "duration": None,
             "how": "zmod"}, f"Zmod recovery data read: {zi}")
check(pu.zmod_interrupted(zf + ".gone") is None, "no Zmod file: nothing")
t, b = pu.interrupted_text("AD5X-1", zi)
check(t == "🔌 AD5X-1: print interrupted" and
      b.startswith("Clicker_PLA.gcode stopped at Z 3.00 mm (power cut or "
                   "crash).\nResume it with ZRESTORE"), f"Zmod text: {b}")
t, b = pu.interrupted_text("T1", {"file": "cat.gcode", "z": 35.1,
                                   "duration": 3725., "how": "flsun"})
check("after 1 h 2 min" in b and "screen offers" in b, f"T1 text: {b}")


class Kapis:
    def __init__(self, objs, status):
        self.objs, self.status, self.subs = objs, status, []

    async def get_object_list(self, default=None):
        return self.objs

    async def query_objects(self, q, default=None):
        return {k: self.status.get(k, {}) for k in q}

    async def subscribe_objects(self, q, cb, default=None):
        self.subs.append((q, cb))
        return {k: self.status.get(k, {}) for k in q}

    async def start_print(self, filename, wait_klippy_started=False,
                          user=None):
        self.started = filename
        return "ok"


for objs, st, want, src in (
        (["ad5x_resume"], {"ad5x_resume": {"available": True, "file": "a.gcode",
                                           "z": 12.4}}, "a.gcode", "kiln"),
        (["ad5x_resume"], {"ad5x_resume": {"available": False}}, None, "kiln"),
        (["save_variables"], {"save_variables": {
            "variables": {"was_interrupted": True,
                          "sd_filename": "/home/pi/printer_data/gcodes/c.gcode",
                          "z_pos": 35.1, "print_duration": 600}}}, "c.gcode",
         "flsun"),
        (["save_variables"], {"save_variables": {
            "variables": {"was_interrupted": False}}}, None, "flsun")):
    c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
    sv.comps["klippy_apis"] = Kapis(objs, st)
    got = run(c._interrupted())
    check((got or {}).get("file") == want and c._pl_source == src,
          f"{src} recovery: {want or 'nothing'}")
    run(c.close())
c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
sv.comps["klippy_apis"] = Kapis(["save_variables"], {"save_variables": {
    "variables": {"total_time": 5}}})
check(run(c._interrupted()) is None and c._pl_source == "",
      "save_variables without was_interrupted: no recovery data")
run(c.close())

# The boot: Printer on, then Print interrupted
sent_rows2 = []
c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
sv.comps["klippy_apis"] = Kapis(["ad5x_resume"], {"ad5x_resume": {
    "available": True, "file": "a.gcode", "z": 1.0}})


async def fake_power(rid):
    sent_rows2.append(rid)
    return True


async def fake_row(rid, title, body):
    sent_rows2.append((rid, title, body))
    return True
c._power_notice, c._row_notice = fake_power, fake_row
run(c._boot_notices())
check(sent_rows2[0] == "printer_on" and sent_rows2[1][0] == "power_loss" and
      "a.gcode stopped at Z 1.00 mm" in sent_rows2[1][2] and
      "RESUME_INTERRUPTED CONFIRM=1" in sent_rows2[1][2],
      f"boot: Printer on, then Print interrupted: {sent_rows2}")
c.power["power_loss"] = {"push": False, "email": False}
sent_rows2.clear()
run(c._boot_notices())
check(sent_rows2 == ["printer_on"], "Print interrupted off: only Printer on")
run(c.close())

# ---- AFC --------------------------------------------------------------------
afc_status = {
    "AFC": {"current_load": "lane4", "message": {"message": "", "type": ""},
            "error_state": False},
    "print_stats": {"state": "standby"},
    "AFC_lane lane1": {"status": "Loaded", "map": ["T0"], "runout_lane": "lane3",
                       "filament_name": "PLA Basic Black", "weight": 820.4},
    "AFC_lane lane3": {"status": "Loaded", "map": ["T2"], "material": "PLA",
                       "color": "#FF0000", "weight": 0},
    "AFC_lane lane4": {"status": "Tooled", "map": ["T3"],
                       "filament_name": "PLA+ 2.0 Lavender Purple"}}
c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
kap = Kapis(["AFC", "AFC_lane lane1", "AFC_lane lane3", "AFC_lane lane4",
             "print_stats"], afc_status)
sv.comps["klippy_apis"] = kap
afc_sent = []


async def afc_row(rid, title, body):
    afc_sent.append((rid, title, body))
    return True
c._row_notice = afc_row
run(c._afc_subscribe())
run(settle())
check(c._afc_on and kap.subs and "AFC_lane lane1" in kap.subs[0][0] and
      not afc_sent and c._afc_current == "lane4",
      "AFC: subscribed, the current state sends nothing")
got = run(sv.endpoints["/server/pushraker_addons/power"](Req("GET")))
check(got["available"][-3:] == ["afc_filament", "afc_backup", "afc_runout"],
      "AFC rows offered when AFC is there")
up = c._afc_update
run(up({"AFC": {"current_load": None}}))
run(up({"AFC": {"current_load": "lane1"}}))
run(settle())
check([a[1] for a in afc_sent] == ["🧵 AD5X-2 filament unloaded",
                                   "🧵 AD5X-2 filament loaded"] and
      afc_sent[0][2] == "lane4 (T3): PLA+ 2.0 Lavender Purple" and
      afc_sent[1][2] == "lane1 (T0): PLA Basic Black, 820 g left",
      f"loaded / unloaded by hand: {afc_sent}")
afc_sent.clear()
run(up({"print_stats": {"state": "printing"}}))
run(up({"AFC": {"current_load": None}}))
run(up({"AFC": {"current_load": "lane3"}}))
run(up({"AFC": {"current_load": "lane1"}}))
run(settle())
check(afc_sent == [], "tool changes during a print: nothing")
run(up({"AFC_lane lane3": {"status": "Infinite Runout"}}))
run(up({"AFC_lane lane3": {"status": "Infinite Runout"}}))
run(settle())
check(len(afc_sent) == 1 and afc_sent[0][0] == "afc_backup" and
      afc_sent[0][2] == "lane1 (T0) ran out. Now printing from lane3 (T2): "
      "PLA #FF0000.", f"backup spool, once: {afc_sent}")
afc_sent.clear()
# Zmod: the start macro loads lanes before print_stats says printing
run(up({"print_stats": {"state": "complete"}}))
run(kap.start_print("a.gcode.3mf"))
run(up({"AFC": {"current_load": "lane1"}}))
run(up({"AFC": {"current_load": None}}))
run(up({"AFC": {"current_load": "lane3"}}))
run(settle())
check(kap.started == "a.gcode.3mf" and afc_sent == [],
      f"loads while a requested print starts: nothing: {afc_sent}")
run(up({"print_stats": {"state": "printing"}}))
run(up({"print_stats": {"state": "complete"}}))
run(up({"AFC": {"current_load": None}}))
run(settle())
check(len(afc_sent) == 1 and afc_sent[0][1] == "🧵 AD5X-2 filament unloaded",
      f"after that print: by hand counts again: {afc_sent}")
afc_sent.clear()
run(up({"AFC": {"current_load": "lane1"}}))
run(settle())
afc_sent.clear()
c._afc_starting = 0.
msg = ("Runout triggered for lane lane1 and runout lane is not setup to "
       "switch to another lane.\nPlease manually load next spool into "
       "toolhead and then hit resume to continue.")
run(up({"AFC": {"message": {"message": msg, "type": "error"}}}))
run(up({"AFC": {"message": {"message": msg, "type": "error"}}}))
run(up({"AFC": {"message": {"message": "Something else", "type": "error"}}}))
run(settle())
check(len(afc_sent) == 1 and afc_sent[0][1] == "🧵 AD5X-2: lane1 ran out" and
      "No backup lane" in afc_sent[0][2], f"lane ran out, once: {afc_sent}")
afc_sent.clear()


class SpoolPush:
    name = "AD5X-2"
    spoolman_url = "http://spoolman:7912/"


class SpoolResp:
    status_code = 200

    def json(self):
        return {"id": 7, "remaining_weight": 359.4}


class SpoolHttp:
    """Spoolman: spool 7 has 359 g left; anything else fails."""
    urls = []

    async def get(self, url, enable_cache=True):
        self.urls.append(url)
        if url.endswith("/spool/7"):
            return SpoolResp()
        raise RuntimeError("down")


sv.comps["pushraker"] = SpoolPush()
sv.comps["http_client"] = SpoolHttp()
run(up({"print_stats": {"state": "complete"}}))
run(up({"AFC_lane lane1": {"spool_id": 7}}))
run(up({"AFC": {"current_load": None}}))
run(up({"AFC": {"current_load": "lane1"}}))
run(settle())
check(len(afc_sent) == 2 and SpoolHttp.urls[-1] ==
      "http://spoolman:7912/api/v1/spool/7" and
      afc_sent[1][2] == "lane1 (T0): PLA Basic Black, 359 g left",
      f"with a spool ID: Spoolman's weight, not AFC's 820 g: {afc_sent}")
afc_sent.clear()
run(up({"AFC_lane lane1": {"spool_id": 8}}))
run(up({"AFC": {"current_load": None}}))
run(up({"AFC": {"current_load": "lane1"}}))
run(settle())
check(afc_sent[1][2] == "lane1 (T0): PLA Basic Black, 820 g left",
      f"Spoolman unreachable: AFC's weight: {afc_sent}")
afc_sent.clear()
c.power["afc_filament"] = {"push": False, "email": False}
run(up({"print_stats": {"state": "complete"}}))
run(up({"AFC": {"current_load": None}}))
run(settle())
check(afc_sent == [], "loaded / unloaded off: nothing")
run(c.close())
c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
sv.comps["klippy_apis"] = Kapis(["print_stats"], {})
run(c._afc_subscribe())
check(not c._afc_on, "no AFC: no AFC rows")
run(c.close())

# The console: pushraker's lines after a send, filtered
check([pu.console_shows(m, l) for m in pu.CONSOLE_MODES
       for l in ('Sent notification "x" to ntfy', '!! Failed to send')] ==
      [True, True, False, True, False, False],
      "console: all / only failures / nothing")
check(comp11.console == "failures", "console default: only failures")


class PushConsole:
    def __init__(self):
        self.lines = []

    def _console(self, line):
        self.lines.append(line)


c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
pc = PushConsole()
sv.comps["pushraker"] = pc
c._hook_console()
c._hook_console()
pc._console('Sent notification "a" to Discord')
pc._console('!! Failed to send notification "a" to ntfy (timeout), attempt 3/3')
check(pc.lines == ['!! Failed to send notification "a" to ntfy (timeout), '
                   'attempt 3/3'], f"wrapped once, failures only: {pc.lines}")
got = run(sv.endpoints["/server/pushraker_addons/power"](
    Req("POST", {"console": "all"})))
pc._console("Sent notification \"b\" to Discord")
check(got["console"] == "all" and len(pc.lines) == 2,
      "console all: sent lines show again, at once")
run(sv.endpoints["/server/pushraker_addons/power"](
    Req("POST", {"console": "loud"})))
check(c.console == "all", "an unknown console mode is ignored")
run(sv.endpoints["/server/pushraker_addons/power"](
    Req("POST", {"console": "none"})))
pc._console("!! Failed")
check(len(pc.lines) == 2 and c.state["console"] == "none",
      "console nothing: failures hidden too; saved")
run(c.close())

# The send: through pushraker's _send, with the row only for that send


class PushSend:
    name = "AD5X-2"
    tz = utc
    web_ui_url = ""
    _ready_once = True
    settings = {"enabled": True}
    env = None

    def __init__(self):
        self.rows = {"complete": ("render", [])}
        self.got = []

    async def _send(self, rid, title, body):
        self.got.append((rid, title, body, rid in self.rows,
                         self.rows.get(rid)))
        return True


c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
ps = PushSend()
sv.comps["pushraker"] = ps
c._power_dests = lambda push, rid: ["dest"]
ok = run(c._power_notice("printer_on"))
check(ok and len(ps.got) == 1 and ps.got[0][0] == "_diehard_printer_on" and
      ps.got[0][3] and ps.got[0][4] == ("none", ["dest"]) and
      ps.got[0][1] == "🟢 AD5X-2 is on", f"sent through pushraker: {ps.got}")
check(set(ps.rows) == {"complete"}, "the row is gone after the send")
check(c.state["power_last"]["row"] == "printer_on" and
      c.state["power_last"]["ok"], "the last send is kept for the page")
c._power_dests = lambda push, rid: []
ps.got.clear()
check(not run(c._power_notice("printer_on")) and not ps.got,
      "no destination: nothing sent")
run(c.close())

# pushraker's destinations, from its own settings code
PY = os.path.join(HERE, "python")
sys.path.insert(0, PY)
mr = types.ModuleType("moonraker")
mrc = types.ModuleType("moonraker.common")
mrc.JobEvent = type("JobEvent", (), {})
mrc.KlippyState = type("KlippyState", (), {})
sys.modules.setdefault("moonraker", mr)
sys.modules.setdefault("moonraker.common", mrc)
try:
    from pushraker import settings as cfgmod
    import pushraker.component  # noqa: F401
except Exception as e:
    cfgmod = None
    check(False, f"pushraker imports for the destination test: {e}")
if cfgmod is not None:
    st = cfgmod.defaults("AD5X-2")
    st.update(enabled=True, server="https://ntfy.sh", topic="t0pic",
              webhook_enabled=True, webhook_url="http://10.0.1.206:9/h")
    ps = PushSend()
    ps.settings, ps.env = st, cfgmod.Env()
    c, sv, _, _ = make({}, {}, data=tempfile.mkdtemp())
    d = c._power_dests(ps, "printer_on")
    check([x.channel for x in d] == ["ntfy", "webhook"] and
          not any(x.email for x in d),
          f"Printer on: ntfy + the webhook ({[x.channel for x in d]})")
    url = next(iter(d[0].ap)).url(privacy=False)
    check("priority=high" in url and "t0pic" in url, "ntfy at high priority")
    check(c._power_dests(ps, "klipper_restart") == [],
          "Klipper restarted off: no destination, not even the webhook")
    c.power["klipper_restart"] = {"push": False, "email": True}
    check([x.channel for x in c._power_dests(ps, "klipper_restart")]
          == ["webhook"], "email ticked but not set up: only the webhook")
    st["enabled"] = False
    check(c._power_dests(ps, "printer_on") == [],
          "pushraker turned off: nothing")
    run(c.close())

# A pushraker with the add-ons itself (the vendored test build): this
# plugin sends nothing of its own, and copies its saved choices once into
# pushraker.conf
if cfgmod is not None and "printer_on" in pu.native_rows():
    class PushNative:
        name = "AD5X-2"
        tz = utc
        web_ui_url = ""
        rows = {}
        store = object()

        def __init__(self):
            # pushraker's real defaults, checked with its real validate()
            # on save, as on a printer (it wants a whole settings set)
            self.settings = cfgmod.defaults("AD5X-2")
            self.saved = []
            self.console_lines = []

        def _console(self, line):
            self.console_lines.append(line)

        async def _save(self, data):
            self.settings = cfgmod.validate(data, self.settings)
            self.saved.append(data)
            return []

    c, sv, _, data = make({}, {}, data=tempfile.mkdtemp())
    pn = PushNative()
    sv.comps["pushraker"] = pn
    sv.comps["klippy_apis"] = Kapis(
        ["AFC", "AFC_lane lane1", "print_stats"], {})
    sv.comps["pushraker_cards"] = types.SimpleNamespace(configured=True)
    c.power["klipper_restart"] = {"push": True, "email": False}
    c.power["afc_backup"] = {"push": False, "email": True}
    c.console = "failures"
    c._hook_console()
    check(pn._console.__func__ is PushNative._console,
          "native: pushraker's own console setting, no wrapper")
    res = run(sv.endpoints["/server/pushraker_addons/power"](Req("GET")))
    check(res.get("native") and res["available"] == [],
          "native: the page's add-on rows are pushraker's own")
    run(sv.events["server:klippy_ready"]())
    run(settle())
    got = pn.saved[0] if pn.saved else {}
    rows = got.get("rows") or {}
    def has(rid, **want):
        row = rows.get(rid) or {}
        return all(row.get(k) == v for k, v in want.items())
    check(has("printer_on", enabled=True, email=False, priority="high")
          and has("klipper_restart", enabled=True, email=False)
          and has("spool_switch", enabled=False, email=True)
          and has("power_loss", priority="max")
          and rows.get("filament_change", {}).get("enabled")
          and rows.get("slot_empty", {}).get("enabled"),
          f"native: power and AFC choices copied into pushraker's rows "
          f"({rows})")
    check(got.get("console") == "failures" and "discord_card" not in got,
          f"native: console copied; pushraker 0.4.5 sets the Discord card "
          f"per notification, so none is copied ({got})")
    check("updates" not in rows and "update_times" not in got,
          f"native: pushraker 0.4.5 has no Software updates row, so this "
          f"plugin keeps its own update checks ({got})")
    check(c.state.get("native_migrated") == pu.NATIVE_MIGRATION,
          "native: copied once (remembered)")
    run(sv.events["server:klippy_ready"]())
    run(settle())
    check(len(pn.saved) == 1, "native: not copied again")
    try:
        run(sv.endpoints["/server/pushraker_updates/settings"](
            Req("POST", {"notify": "always"})))
        refused = False
    except ServerError:
        refused = True
    view = run(sv.endpoints["/server/pushraker_updates/settings"](Req("GET")))
    check(not refused and not view.get("native")
          and view["settings"]["notify"] == "always",
          "native: this plugin's update checks still work (not in pushraker)")
    # Another website's page can't change anything (pushraker's door.py)
    from pushraker import door

    class Http(Req):
        def get_client_connection(self):
            return None

    class Handler:
        """Tornado's request handler, which door.py finds up the calls."""
        def __init__(self, method, headers):
            self.request = types.SimpleNamespace(
                method=method, headers=dict(Host="10.0.1.5:81", **headers))

        async def go(self, endpoint, args):
            return await endpoint(Http(self.request.method, args))

    evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site",
            "User-Agent": "Mozilla/5.0"}
    own = {"Origin": "http://10.0.1.5:81", "Sec-Fetch-Site": "same-origin",
           "User-Agent": "Mozilla/5.0"}
    sent = []

    async def checked(force=False):
        sent.append(force)
        return {}
    real_check, c.check = c.check, checked
    for path, args in (("/server/pushraker_updates/settings", {"notify": "changes"}),
                       ("/server/pushraker_addons/power", {"console": "none"}),
                       ("/server/pushraker_updates/check", {})):
        def went(headers, extra=None):
            try:
                run(Handler("POST", headers).go(sv.endpoints[path],
                                                dict(args, **(extra or {}))))
                return True
            except Exception as e:
                return e
        check("another website" in str(went(evil)),
              f"{path}: refused from another website")
        check(went(own) is True, f"{path}: taken from the printer's page")
        check(went(evil, {door.ARG: door.KEY}) is True
              and went({"User-Agent": "curl/8"}) is True,
              f"{path}: taken with the page's key, and from curl")
    c.check = real_check
    check(len(sent) == 3, f"the refused update check didn't run ({sent})")
    # No AFC on the printer: the AFC rows aren't touched
    c2, sv2, _, _ = make({}, {}, data=tempfile.mkdtemp())
    pn2 = PushNative()
    sv2.comps["pushraker"] = pn2
    sv2.comps["klippy_apis"] = Kapis(["print_stats"], {})
    before = json.loads(json.dumps(pn2.settings["rows"]))
    run(c2._migrate_native())
    rows2 = (pn2.saved[0] if pn2.saved else {}).get("rows") or {}
    check("printer_on" in rows2
          and rows2.get("filament_change") == before.get("filament_change")
          and rows2.get("slot_empty") == before.get("slot_empty")
          and rows2.get("spool_switch") == before.get("spool_switch"),
          f"native, no AFC: AFC rows left as they are ({sorted(rows2)})")
    # pushraker's own AFC notices: a requested print's start macro loads
    # count as the job's, not as by hand
    class PushAfc(PushNative):
        def __init__(self):
            super().__init__()
            self._job_active = False
            self._status = {"print_stats": {"state": "complete"}}
            self.seen = []

        def _track_afc(self):
            self.seen.append(self._job_active)
    c3, sv3, _, _ = make({}, {}, data=tempfile.mkdtemp())
    pa = PushAfc()
    sv3.comps["pushraker"] = pa
    kap3 = Kapis(["AFC", "AFC_lane lane1", "print_stats"], {})
    sv3.comps["klippy_apis"] = kap3
    run(sv3.events["server:klippy_ready"]())
    run(settle())
    pa._track_afc()
    run(kap3.start_print("a.gcode.3mf"))
    pa._track_afc()
    after_start = pa._job_active
    pa._status["print_stats"]["state"] = "printing"
    pa._track_afc()
    pa._status["print_stats"]["state"] = "complete"
    pa._track_afc()
    run(sv3.events["server:klippy_ready"]())
    run(settle())
    check(pa.seen == [False, True, False, False] and not after_start,
          f"native AFC: busy while a requested print starts, by hand "
          f"before and after it, wrapped once ({pa.seen})")

for c in made:
    run(c.close())
run(settle())

print()
print(f"{len(failures)} failure(s)" if failures else "all passed")
sys.exit(1 if failures else 0)
