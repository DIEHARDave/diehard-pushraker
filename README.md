# diehard-pushraker

> **Parts:** the printers, boards, readers and other gear that go with this project are listed at [projects.die-hard.net/gear](https://projects.die-hard.net/gear) (Amazon affiliate links).

[pushraker](https://github.com/noon92/pushraker) push notifications, with
DIEHARDave's add-ons, as one plugin for three printer systems:

- **Kiln OS** (FlashForge AD5X), as a Kiln plugin
- **Zmod** (FlashForge AD5X, Creator 5), as a Zmod plugin
- **FLSUN T1 Pro** with [DeltaKit Moonraker](https://github.com/DIEHARDave/deltakit-moonraker), through [DeltaKit Updater](https://github.com/DIEHARDave/deltakit-updater)

pushraker sends a notification when a print starts, pauses, resumes,
completes or is cancelled, at progress steps and the first layer, and on
faults and shutdowns. Notifications can carry a camera snapshot, the model
preview or a spool picture, and can go to ntfy, Pushover, Gotify, Telegram,
Discord, a webhook or e-mail (through [Apprise](https://github.com/caronc/apprise)).
You set it all up on its own web page, and changes apply at once with no
restart. The [pushraker guide](https://github.com/noon92/pushraker/blob/main/docs/guide.md)
covers the settings.

The add-ons:

- **[Discord cards](#discord-cards)**: Discord messages laid out as status cards.
- **[Update notices](#update-notices)**: a daily check for software updates,
  posted to Discord with an Update button per entry.
- **The version line** at the top of the settings page:
  *Guide · pushraker 0.3.6 - with DIEHARDave's plugins 0.1.0*. It tells you
  whether pushraker itself or the add-ons changed.

The plugin ships pushraker and the pure-Python packages it needs in
`python/` (`tools/vendor.py`), so it's the same pushraker on every printer
and nothing is installed with pip. Where Moonraker's Python already has a
package (Apprise, Pillow and Jinja2 on Zmod and the T1), that copy is used.

<p align="center">
  <img src="docs/images/settings-page.png" alt="pushraker settings page" width="480">
</p>

## Discord cards

A Discord message gets status card fields under pushraker's title and
text:

- Status, Extruder Temp and Bed Temp, side by side.
- During a print: a progress bar, then Print Time, ETA (shown in each
  reader's own time zone) and Layer, then File.
- When a print ends: ✅ Completed or 🚫 Cancelled, with Total Time and File.
- The printer's name and the time it was sent, in the footer.

The color follows the printer: green while printing or complete, orange
when paused, blue when ready. pushraker's error and failure notifications
stay red. The camera snapshot stays inside the card, below the fields.

`moonraker/components/pushraker_cards.py` does this without changing
pushraker's files. If a pushraker release changes what it hooks into,
pushraker's plain Discord message goes out instead. To turn the cards off,
set `discord_cards: False` under `[pushraker_cards]` and restart Moonraker.

<p align="center">
  <img src="docs/images/discord-started.png" alt="Print started card" width="300">
  <img src="docs/images/discord-progress.png" alt="Progress card with camera snapshot" width="300">
  <img src="docs/images/discord-complete.png" alt="Print complete card" width="300">
</p>

## Update notices

Once a day (or on your own schedule), the printer asks Moonraker's update
manager for updates and posts one Discord card that lists everything with
a newer version: Klipper, Moonraker, Fluidd/Mainsail, plugins and the OS
(Kiln OS, Zmod). Each entry has its own **Update** button beside it, inside
the card. At the bottom, **Open &lt;printer&gt; in browser** links to the
printer's web UI. There is no remote "update all" on purpose: one entry
per click.

<p align="center">
  <img src="docs/images/discord-update-notice.png" alt="Discord update notice: four updates, each with an Update button, and an Open in browser link" width="360">
</p>

- **With a Discord bot** (pushraker's *Discord DM* setting, or a
  `bot_token` of its own): the buttons are real. A click asks you to
  confirm, then the printer runs the update and edits the card with the
  result and what is still left. Discord delivers the click over the bot's
  Gateway, a connection the printer opens to Discord, so it works from
  anywhere and no port needs forwarding. Only you (the DM's recipient or the
  bot's owner) and `allowed_users` can click. Anyone else gets a private
  "not allowed" reply.
- **With a channel webhook** (pushraker's *Discord* setting): Discord
  doesn't let webhooks receive clicks, so the buttons are links to a
  confirm page on the printer (`/pushraker-updates/`). They work at home or
  over a VPN.

Updates are refused while printing. When Moonraker (or the OS) updates
itself it restarts, and the card gets the result once it's back. An entry
with local changes is listed with a warning instead of a button.

Set them up on the settings page: the **DIEHARDave's plugins** section
below Custom (where this plugin's additions to pushraker are) has a
**System** group with a **Software updates** row. Its Push box turns the notices on or off, and
**Edit** opens the schedule: check times, days, whether to send only when
something new is out, the time zone, entries to leave out, and **Check
now**. Save & Apply saves it, with no restart.

<p align="center">
  <img src="docs/images/settings-system.png" alt="The System section on the settings page: Software updates with its schedule open" width="640">
</p>

The page's settings are kept in `printer_data/.pushraker_updates.json`.
`[pushraker_updates]` in the plugin's Moonraker config (see
[What it changes](#what-it-changes)) has the defaults, and the options the
page doesn't show:

- `check_time`: one or more `HH:MM`.
- `check_days`: `daily`, `weekdays`, or days such as `mon, thu`.
- `timezone`: by default pushraker's time zone setting, else the printer's.
- `notify`: `changes` (only when something new shows up) or `always`.
- `ignore`, `confirm`, `allowed_users`, `web_ui_url`, `other_services`.
- `bot_token` + `channel` (optional): real buttons in a server channel.

To check now: the console macro `PUSHRAKER_CHECK_UPDATES` (Kiln, Zmod), or
`curl -X POST http://localhost:7125/server/pushraker_updates/check`.

## Printer on / Klipper restarted

The **Power** group under **DIEHARDave's plugins** has two more rows. They
go to pushraker's own destinations (the push service, email, and the
webhook, which gets everything that is on) and use its delivery, so a
notice sent before Wi-Fi is up waits for the network.

- **🟢 Printer on** (Push on by default): the first time Klipper is ready
  after the printer boots, at high priority. It says how long ago the
  printer booted. "Boots" means the printer came up less than 10 minutes
  ago. A Moonraker restart alone doesn't count.
- **🔄 Klipper restarted** (off by default): every later Klipper ready,
  such as `RESTART`, `FIRMWARE_RESTART` or saving the config.

**Console** (same section): what pushraker prints in the Klipper console
after a send. *Sent and failed* is pushraker's own behavior. *Only failures*
(the default here) drops the "Sent notification …" and "Waiting … for a
network" lines and keeps the "!! Failed …" ones. *Nothing* prints none.

- **🔌 Print interrupted** (Push on by default, highest priority): at that
  same first ready after boot, a print the power cut (or a crash) ended. It
  names the file, the Z height and how to resume it. It reads the printer's
  own recovery data: Zmod's `mod_data/klipper_data.json` (written while
  printing, removed when a print ends), Kiln OS's `ad5x_resume`, and the
  FLSUN T1's `was_interrupted` saved variable. The row shows only on
  printers that have one of these.

**AFC** (same section, shown when AFC is installed), from AFC's own status,
so it works with any AFC unit:

- **🧵 Filament loaded / unloaded**: a lane loaded to or unloaded from the
  toolhead by hand. Tool changes during a print don't count.
- **🔄 Switched to backup spool**: a lane ran out and AFC went on with its
  runout lane (infinite spool).
- **🧵 Lane ran out** (high priority): a lane ran out with no runout lane
  set, so AFC paused the print.

If Klipper can't get ready (an MCU error or a shutdown at boot), none of the
Power rows is sent. pushraker's own *Klipper shutdown* row covers that. The
choices are kept in `printer_data/.pushraker_updates.json`
(`GET/POST /server/pushraker_addons/power`).

## Install

Turn off whatever else sends print notifications first (kiln-notify,
Zmod's notify, FLSUN_notify), and the older plugins this one replaces
(see [Moving from the old plugins](#moving-from-the-old-plugins)).

### Kiln OS

Requires Kiln OS with plugin API 1.6 or later (v1.0.0). Over SSH as root
(Kiln's default password is `root`):

```sh
cd /data/ad5x/plugins
su klipper -s /bin/sh -c 'git clone https://github.com/DIEHARDave/diehard-pushraker.git'
```

Then in the console (Fluidd, Mainsail or HelixScreen):

```
ENABLE_PLUGIN NAME=diehard-pushraker ROOT=1
```

`ROOT=1` lets the plugin's root script add the settings page to nginx:
inside the port 81 server of [mainsail-kiln](https://github.com/DIEHARDave/mainsail-kiln)
(2.1.0 or later), else on a server of its own on port 82 (Kiln's port 80
server is in the read-only image).

### Zmod

1. Add this to `mod_data/user.moonraker.conf`:

   ```ini
   [update_manager diehard-pushraker]
   type: git_repo
   channel: stable
   path: /root/printer_data/config/mod_data/plugins/diehard-pushraker
   origin: https://github.com/DIEHARDave/diehard-pushraker.git
   is_system_service: False
   primary_branch: main
   ```

2. In the console:

   ```
   ENABLE_PLUGIN name=diehard-pushraker
   ```

   The printer reboots.

### FLSUN T1 Pro

Needs [DeltaKit Moonraker](https://github.com/DIEHARDave/deltakit-moonraker):
pushraker needs Python 3.9 or newer, and FLSun's own Moonraker runs on 3.7.

Through [DeltaKit Updater](https://github.com/DIEHARDave/deltakit-updater): set
`diehard-pushraker: yes` in `deltakit_plugins.cfg`. By hand, as `pi` (the
default password is `1`):

```sh
cd ~
git clone https://github.com/DIEHARDave/diehard-pushraker.git
~/diehard-pushraker/install.sh
```

### Then

Open the settings page, add where the notifications should go, choose
which events you want, and Save & Apply. Notifications are off until you
do.

- Kiln OS and Zmod: **http://&lt;printer&gt;:81/notifications/**, on the same
  port as the second web UI of [mainsail-kiln](https://github.com/DIEHARDave/mainsail-kiln)
  (2.1.0+) or [zmod_dualweb](https://github.com/DIEHARDave/zmod_dualweb)
  (1.0.0+). Without either: **http://&lt;printer&gt;:82/notifications/**.
- FLSUN T1: **http://&lt;printer&gt;/notifications/** (also on Fluidd's port 81)

In **Mainsail**, the sidebar gets a **Push notifications** link (between
Timelapse and Machine) that opens the page in a new tab, whatever port it
is on. Fluidd has no custom sidebar links yet.

<p align="center">
  <img src="docs/images/mainsail-sidebar.png" alt="Mainsail sidebar with the Push notifications link" width="220">
</p>

## On the printer screen (HelixScreen)

Where [HelixScreen](https://github.com/prestonbrown/helixscreen) runs, the
installer also links **Notifications**, a HelixScreen plugin
(`helixscreen/pushraker`), into `config/helixscreen/plugins`. Turn it on
in HelixScreen: **Settings > Plugins > diehard-pushraker**. Then add its home
tile, or open it from that same settings entry.

Three tabs, each a list; tap a row to pick from its options, and the
choice is saved right away:

- **Notifications**: each of pushraker's notifications off, or on with a
  priority (min, low, default, high, max), and e-mail on or off when e-mail
  is set up.
- **Add-ons**: Printer on, Klipper restarted, Print interrupted and the AFC
  notices; what pushraker prints in the Klipper console; the software
  update checks and when they send the notice.
- **General**: notifications on or off as a whole; the push service, e-mail
  and the webhook on or off; and a test send.

The service and its credentials, the messages and custom notifications are
set up on the web settings page only. Updates of diehard-pushraker update
the screen plugin too: it is a link into the plugin folder. Installed
HelixScreen later? Run the installer again (Kiln OS: `ENABLE_PLUGIN
NAME=diehard-pushraker ROOT=1`).

## What it changes

**Kiln OS** (`plugin.json`, `plugin.cfg`, `moonraker.conf`, `root/`):

- **Moonraker:** Kiln loads the components in `moonraker/components` and
  the plugin's `moonraker.conf` (`[pushraker]`, `[pushraker_cards]`,
  `[pushraker_updates]`, the update entry).
- **Klipper:** pushraker's macros, plus `[pushraker_hooks]`
  (`extras/pushraker_hooks.py`), which makes Kiln's `PRINT_END` and
  `CANCEL_PRINT` run `_PRINT_END_NTFY` / `_CANCEL_PRINT_NTFY` first. The
  print-end and cancel snapshots are then taken before the toolhead parks.
  Kiln's files are not touched.
- **nginx (root):** `/data/ad5x/nginx/port81.d/diehard-pushraker.conf`, the
  settings page and the update confirm page as locations that
  mainsail-kiln's port 81 server includes. Without mainsail-kiln 2.1.0+,
  also `/data/ad5x/nginx/diehard-pushraker.conf`, a server on port 82 with
  those pages and the Moonraker API they use.
  `DISABLE_PLUGIN NAME=diehard-pushraker` removes both.

**Zmod** (`diehard-pushraker.cfg`, `diehard-pushraker.moonraker.conf`,
`platform/zmod/`):

- **Moonraker** (in Zmod's chroot): links the components into Moonraker's
  `components` and includes `diehard-pushraker.moonraker.conf` from
  `mod_data/plugins.moonraker.conf`.
- **Klipper:** pushraker's macros, and the print-end and cancel snapshots
  taken before the toolhead parks:
  - Zmod's `END_PRINT` starts with `_NOTIFY TYPE=end`, an empty hook that
    Zmod's notify plugin fills. This plugin fills it with pushraker's
    print-end hook instead (so it can't run next to notify).
  - Zmod's `CANCEL_PRINT` has no such hook: `[pushraker_hooks]` (linked
    into Klipper's extras) runs pushraker's cancel hook at its start, once
    per cancel (Zmod passes a cancel to the native screen, which sends it
    back).
- **Settings page:** at every Klipper start, `platform/zmod/web.sh` puts it
  in `mod_data/dualweb.d/diehard-pushraker.conf`, which
  [zmod_dualweb](https://github.com/DIEHARDave/zmod_dualweb)'s port 81
  server includes. Without zmod_dualweb 1.0.0+ it runs a second nginx on
  port 82 instead, built from Zmod's own nginx template.
  `PUSHRAKER_WEB` shows where it is, `PUSHRAKER_WEB STOP=1` stops the port
  82 server.

`DISABLE_PLUGIN name=diehard-pushraker` takes it all out again.

**FLSUN T1 Pro** (`platform/flsun/`):

- **Moonraker:** pushraker's installer (run from `python/`) adds its
  component shim and `[pushraker]` to `moonraker.conf`. The card and update
  components are linked in, and `~/printer_data/config/diehard-pushraker.conf`
  (included from `moonraker.conf`) holds `[pushraker_cards]`,
  `[pushraker_updates]` and the update entry.
- **Klipper:** pushraker's macros in `pushraker.cfg`, included from
  `printer.cfg`. `PRINT_END` in [DeltaKit Macros](https://github.com/DIEHARDave/deltakit-macros),
  and `END_PRINT` and `CANCEL_PRINT` in [DeltaKit Klipper](https://github.com/DIEHARDave/deltakit-klipper),
  call pushraker's hooks before the nozzle parks.
- **nginx:** `/notifications/` and `/pushraker-updates/` in Mainsail's
  (port 80) and Fluidd's (port 81) sites.
- **The `diehard-pushraker` service** runs `platform/flsun/sync.sh` at boot
  and after each update: it wires in what changed and restarts only that
  (Klipper only when no print is running). `journalctl -u diehard-pushraker`
  shows what the last sync did.

On every printer, Moonraker adds the **Push notifications** link to
Mainsail's `config/.theme/navi.json` at each start, keeping any other
entries. When `.theme` is a theme plugin's folder (FF_Themes,
DeltaKit Theme), the file is kept out of that repo's git status, so the theme
doesn't show up as changed in the update manager. `sidebar_link: False`
under `[pushraker_updates]` takes it out, and so does uninstalling.

On every printer with HelixScreen, the installer links
`config/helixscreen/plugins/pushraker` to the plugin's `helixscreen/pushraker`
([On the printer screen](#on-the-printer-screen-helixscreen)); a copy put
there by hand is moved to `config/helixscreen/pushraker-plugin-backup-<date>`
first. Uninstalling removes the link.

On every printer, the notification settings are in
`printer_data/config/pushraker.conf`, and tokens and passwords in
`printer_data/pushraker.secrets` (outside the config folder, never served).
Uninstalling keeps both, so a reinstall picks them up again.

## What is pushraker's and what is this plugin's

Most of what this plugin first added is now part of pushraker itself.
With pushraker 0.4.9:

- **pushraker's own:** Printer on, Klipper restarted, Print interrupted
  (power loss recovery on Zmod, Kiln OS and the T1), the AFC notices
  (filament loaded / unloaded, backup spool), the Klipper console setting,
  and the Discord status card (set per notification on its page). They are
  rows and settings on pushraker's page and in the screen plugin's
  Notifications tab.
- **This plugin turns its own copies off** when the vendored pushraker has
  them (it reads pushraker's list of notifications), so nothing is sent
  twice. At the first start it copies what was set on its own page into
  pushraker.conf once (state `native_migrated` in
  `.pushraker_updates.json`).
- **Still this plugin's:** the software update notices (with the Discord
  Update buttons and the LAN confirm page), the settings page on a port of
  its own, the Mainsail sidebar link, the installers for Kiln OS, Zmod and
  the T1, and the screen plugin.
- **Not sent any more:** "lane ran out, no backup lane" for AFC. pushraker
  doesn't have it, because AFC doesn't publish that state yet.

`python tools/vendor.py` refills `python/` from PyPI (latest pushraker, or
a version given as the first argument; `--git URL@ref` or `--wheel FILE`
for a build that isn't on PyPI).

## Updates

Fluidd or Mainsail, Software Updates: **diehard-pushraker**. Kiln OS
and Zmod: reboot after an update. A Klipper `RESTART` isn't enough: the old
pushraker stays loaded in Moonraker. FLSUN T1: the service syncs by itself.

## Moving from the old plugins

This plugin replaces pushraker-kiln, zmod_pushraker and FLSUN_pushraker
(archived). Turn the old one off first. The notification settings stay
where they are, so the new plugin picks them up:

- Kiln OS: `DISABLE_PLUGIN NAME=pushraker`
- Zmod: `DISABLE_PLUGIN name=zmod_pushraker`, then remove its
  `[update_manager zmod_pushraker]` from `user.moonraker.conf`
- FLSUN T1: `flsun_pushraker: no` in `deltakit_plugins.cfg` (or
  `~/FLSUN_pushraker/uninstall.sh`)

## For maintainers

- `python tools/vendor.py [version]` refills `python/` from PyPI (any OS
  with pip): py3-none-any wheels only, PyYAML built without its C
  extension, then applies the fixes listed in `PATCHES`: a settings page
  fix for printers without the U1's filament change row (sent upstream),
  and the add-on version line.
- New pushraker releases are picked up by a daily check
  (`.github/workflows/pushraker-release.yml`). It opens a pull request
  that re-vendors `python/` and reports the page fix and test results.
  Try it on a printer before merging (the PR says how), then bump
  `plugin.json` and tag.
- `tests/`: offline checks, one file per printer system plus the update
  notices (`pip install apprise requests jinja2 pillow tornado`).
- The first Moonraker start after an install or update compiles the
  package on the printer and takes about 25 s longer. A Kiln plugin using
  AFC can time out waiting for Moonraker during that start: run
  `FIRMWARE_RESTART` if PREP fails.

## License

GPLv3, as pushraker. See [LICENSE](LICENSE).
