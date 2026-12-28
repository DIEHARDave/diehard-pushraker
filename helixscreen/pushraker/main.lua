-- Notifications: diehard-pushraker's settings on the printer screen.
--
-- Three tabs, each a list where a tap opens the setting's options (as the
-- Snapmaker U1's System tab in Printer Plugins does); picking one saves it
-- right away:
--
--   Notifications  pushraker's notifications (print started, paused,
--                  complete, errors, ...): off, or on with a priority, and
--                  e-mail on or off when e-mail is set up.
--                  server.pushraker.get_config / post_config, which merge
--                  a partial update ({rows = {<id> = {enabled, priority,
--                  email}}}) over the stored settings.
--                  With a pushraker that has the add-ons itself
--                  (addons.native), they are rows of this tab like the
--                  others, and Add-ons keeps only their settings
--                  (console, Discord status card, update notice), saved
--                  through server.pushraker.post_config.
--   Add-ons        diehard-pushraker's own notices (printer on, Klipper
--                  restarted, print interrupted, AFC), what pushraker prints
--                  in the Klipper console, and the software update checks.
--                  server.pushraker_addons.get_power / post_power and
--                  server.pushraker_updates.get_settings / post_settings.
--   General        notifications on or off as a whole, the push service,
--                  e-mail and webhook on or off, and a test send
--                  (server.pushraker.test).
--
-- What needs typing (the service and its credentials, message templates,
-- custom notifications) stays on the web settings page.

local PRIORITIES = {"min", "low", "default", "high", "max"}
local PROVIDERS = {
    ntfy = "ntfy", gotify = "Gotify", pushover = "Pushover",
    telegram = "Telegram", discord = "Discord", discord_dm = "Discord (direct message)",
}
-- diehard-pushraker's add-on notices, as its web page names them
local ADDONS = {
    {"printer_on", "Printer on"},
    {"klipper_restart", "Klipper restarted"},
    {"power_loss", "Print interrupted"},
    {"afc_filament", "AFC: filament loaded / unloaded"},
    {"afc_backup", "AFC: switched to backup spool"},
    {"afc_runout", "AFC: lane ran out"},
}
local CONSOLE = {
    {"all", "Sent and failed"},
    {"failures", "Only failures"},
    {"none", "Nothing"},
}
local NOTIFY = {
    {"changes", "Only when something changed"},
    {"always", "After every check"},
}
local WEB_HINT = "Services, messages and custom notifications: the web settings page (Notifications in Mainsail's or Fluidd's sidebar)."

local s_tab = helix.subject.int("tab", 0)
local s_status = helix.subject.string("status", "")
local s_hint = helix.subject.string("hint", WEB_HINT)
local s_tile = helix.subject.string("tile_line", "-")
local s_choose_title = helix.subject.string("choose_title", "")
local s_choose_text = helix.subject.string("choose_text", "")

local cfg = nil       -- server.pushraker.get_config
local addons = nil    -- server.pushraker_addons.get_power
local updates = nil   -- server.pushraker_updates.get_settings (settings part)
local page = nil      -- the overlay handles
local chooser = nil
local choosing = nil  -- {title, text, options = {{key, label}}, current, apply}
local saving = false

-- helix.moonraker.call answers with the result on some builds and the whole
-- JSON-RPC message on others.
local function unwrap(res)
    if type(res) == "table" and type(res.result) == "table" then return res.result end
    return res
end

local function rpc(method, params)
    -- No params at all rather than an empty table (which could go out as [])
    local res, err
    if params == nil then
        res, err = helix.moonraker.call(method)
    else
        res, err = helix.moonraker.call(method, params)
    end
    if res == nil then return nil, tostring(err or "no answer") end
    return unwrap(res)
end

local function on_off(v) return v and "On" or "Off" end

local function label_of(list, key)
    for _, o in ipairs(list) do
        if o[1] == key then return o[2] end
    end
    return tostring(key or "")
end

-- ---------- tables ----------

local events = helix.ui.table("events", {
    columns = {{title = "Notification", width = 50}, {title = "Push", width = 30}, {title = "E-mail"}},
    on_activate = function(key) open_event(key) end,
})
local extras = helix.ui.table("addons", {
    columns = {{title = "Setting", width = 56}, {title = ""}},
    on_activate = function(key) open_addon(key) end,
})
local general = helix.ui.table("general", {
    columns = {{title = "Setting", width = 46}, {title = ""}},
    on_activate = function(key) open_general(key) end,
})
local options = helix.ui.table("options", {
    columns = {{title = "Option", width = 70}, {title = ""}},
    on_activate = function(key) pick(key) end,
})

local function push_text(row)
    if not row.enabled then return "Off" end
    if row.priority == "default" then return "On" end
    return "On, " .. tostring(row.priority)
end

local function fill_events()
    local rows = {}
    if cfg then
        local meta = cfg.meta or {}
        local email = cfg.email_enabled
        for _, r in ipairs(meta.rows or {}) do
            local row = (cfg.rows or {})[r.id]
            if r.available and not r.hidden and row then
                rows[#rows + 1] = {key = r.id, r.label or r.id, push_text(row),
                    email and on_off(row.email) or "-"}
            end
        end
    end
    events:set_rows(rows)
end

local function fill_addons()
    local rows = {}
    if addons and addons.native and cfg then
        -- pushraker has the add-on notices itself now (they are in the
        -- Notifications tab); what is left here are its settings for them
        rows[#rows + 1] = {key = "n_console", "Klipper console after a send", label_of(CONSOLE, cfg.console or "all")}
        -- discord_card: one switch for every notice in the fork builds;
        -- pushraker 0.4.5 has it per notification on its own page instead
        if cfg.discord_card ~= nil and (cfg.provider == "discord" or cfg.provider == "discord_dm") then
            rows[#rows + 1] = {key = "n_card", "Discord status card", on_off(cfg.discord_card)}
        end
        local upd = (cfg.rows or {}).updates
        if upd and upd.enabled then
            rows[#rows + 1] = {key = "n_upd_notify", "Software updates notice", label_of(NOTIFY, cfg.update_notify or "changes")}
        end
    elseif addons then
        local avail = {}
        for _, rid in ipairs(addons.available or {}) do avail[rid] = true end
        for _, a in ipairs(ADDONS) do
            local row = (addons.rows or {})[a[1]]
            if avail[a[1]] and row then
                rows[#rows + 1] = {key = "power:" .. a[1], a[2], on_off(row.push)}
            end
        end
        if addons.console then
            rows[#rows + 1] = {key = "console", "Klipper console after a send", label_of(CONSOLE, addons.console)}
        end
    end
    if updates then
        rows[#rows + 1] = {key = "upd_enabled", "Software update checks", on_off(updates.enabled)}
        if updates.enabled then
            rows[#rows + 1] = {key = "upd_notify", "Update notice", label_of(NOTIFY, updates.notify)}
        end
    end
    extras:set_rows(rows)
end

local function provider_text()
    local name = PROVIDERS[cfg.provider]
    if not name or name == "" then return "Not set up" end
    return name .. (cfg.push_enabled and "" or " (off)")
end

local function fill_general()
    local rows = {}
    if cfg then
        rows[#rows + 1] = {key = "enabled", "Notifications", on_off(cfg.enabled)}
        rows[#rows + 1] = {key = "push", "Push service", provider_text()}
        rows[#rows + 1] = {key = "email", "E-mail", on_off(cfg.email_enabled)}
        rows[#rows + 1] = {key = "webhook", "Webhook", on_off(cfg.webhook_enabled)}
        rows[#rows + 1] = {key = "test", "Send a test notification", "Tap to send"}
    end
    general:set_rows(rows)
end

local function tile_text()
    if not cfg then return "-" end
    if not cfg.enabled then return "Off" end
    local summary = (cfg.meta or {}).summary
    if type(summary) == "string" and summary ~= "" then return summary end
    return "On"
end

local function fill()
    fill_events()
    fill_addons()
    fill_general()
    s_tile:set(tile_text())
end

-- ---------- loading ----------

local function load()
    local c, err = rpc("server.pushraker.get_config")
    if c == nil then
        s_status:set("pushraker did not answer: " .. err)
        s_tile:set("-")
        return false
    end
    cfg = c
    local a = rpc("server.pushraker_addons.get_power")
    addons = type(a) == "table" and a or nil
    local u = rpc("server.pushraker_updates.get_settings")
    updates = (type(u) == "table" and type(u.settings) == "table" and not u.native) and u.settings or nil
    fill()
    s_status:set("Tap a row to change it.")
    return true
end

-- ---------- saving ----------

-- A new state from a POST: pushraker's config view, the add-ons, or the
-- update settings (each answers with its whole view).
local function save(method, params, after)
    if saving then
        helix.ui.toast("Still saving the last change", "warning")
        return
    end
    saving = true
    s_status:set("Saving...")
    local res, err = rpc(method, params)
    saving = false
    if res == nil then
        s_status:set("Not saved")
        helix.ui.toast("Not saved: " .. err, "error")
        return
    end
    after(res)
    fill()
    s_status:set("Saved.")
    local notes = type(res.notes) == "table" and res.notes or {}
    if type(notes[1]) == "string" and notes[1] ~= "" then
        helix.ui.toast(notes[1], "info")
    else
        helix.ui.toast("Saved", "success")
    end
end

local function save_config(data)
    save("server.pushraker.post_config", data, function(res) cfg = res end)
end

local function save_addons(data)
    save("server.pushraker_addons.post_power", data, function(res) addons = res end)
end

local function save_updates(data)
    save("server.pushraker_updates.post_settings", data, function(res)
        if type(res.settings) == "table" then updates = res.settings end
    end)
end

-- ---------- the options overlay ----------

local function open_chooser(c)
    choosing = c
    s_choose_title:set(c.title)
    s_choose_text:set(c.text or "Pick an option.")
    local rows = {}
    for _, o in ipairs(c.options) do
        rows[#rows + 1] = {key = o[1], o[2], o[1] == c.current and "current" or ""}
    end
    options:set_rows(rows)
    if not (chooser and chooser.is_open()) then
        chooser = helix.ui.overlay("pushraker__choose", {
            on_close = function() chooser = nil end,
        })
    end
end

function pick(key)
    local c = choosing
    if chooser then chooser.close() end
    choosing = nil
    if not c or key == c.current then return end
    c.apply(key)
end

local function on_off_options() return {{"on", "On"}, {"off", "Off"}} end

function open_event(id)
    if not cfg then return end
    local row = (cfg.rows or {})[id]
    if not row then return end
    local label = id
    for _, r in ipairs((cfg.meta or {}).rows or {}) do
        if r.id == id then label = r.label or id end
    end
    local opts = {{"off", "Push off"}}
    for _, p in ipairs(PRIORITIES) do
        opts[#opts + 1] = {"p:" .. p, "Push on, " .. p .. " priority"}
    end
    local email = cfg.email_enabled
    if email then
        opts[#opts + 1] = {"email:on", "E-mail on"}
        opts[#opts + 1] = {"email:off", "E-mail off"}
    end
    local current = row.enabled and ("p:" .. tostring(row.priority)) or "off"
    open_chooser({
        title = label,
        text = "Push now: " .. push_text(row)
            .. (email and (". E-mail: " .. on_off(row.email)) or "")
            .. ". Priority: how loud the push service delivers it (min and low arrive silently).",
        options = opts,
        current = current,
        apply = function(key)
            local patch
            if key == "off" then
                patch = {enabled = false}
            elseif key == "email:on" or key == "email:off" then
                if (key == "email:on") == (row.email == true) then return end
                patch = {email = key == "email:on"}
            else
                patch = {enabled = true, priority = key:sub(3)}
            end
            save_config({rows = {[id] = patch}})
        end,
    })
end

function open_addon(key)
    if key == "n_console" and cfg then
        open_chooser({
            title = "Klipper console",
            text = "What pushraker prints in the Klipper console after it sends a notification.",
            options = CONSOLE,
            current = cfg.console or "all",
            apply = function(v) save_config({console = v}) end,
        })
    elseif key == "n_card" and cfg then
        open_chooser({
            title = "Discord status card",
            text = "Each Discord message also shows the printer's state, temperatures, progress and time left.",
            options = on_off_options(),
            current = cfg.discord_card and "on" or "off",
            apply = function(v) save_config({discord_card = v == "on"}) end,
        })
    elseif key == "n_upd_notify" and cfg then
        open_chooser({
            title = "Software updates notice",
            text = "When a scheduled check sends the Software updates notice.",
            options = NOTIFY,
            current = cfg.update_notify or "changes",
            apply = function(v) save_config({update_notify = v}) end,
        })
    elseif key == "console" and addons then
        open_chooser({
            title = "Klipper console",
            text = "What pushraker prints in the Klipper console after it sends a notification.",
            options = CONSOLE,
            current = addons.console,
            apply = function(v) save_addons({console = v}) end,
        })
    elseif key == "upd_enabled" and updates then
        open_chooser({
            title = "Software update checks",
            text = "diehard-pushraker checks for software updates on a schedule (set on the web page) and sends an update notice.",
            options = on_off_options(),
            current = updates.enabled and "on" or "off",
            apply = function(v) save_updates({enabled = v == "on"}) end,
        })
    elseif key == "upd_notify" and updates then
        open_chooser({
            title = "Update notice",
            text = "When a check sends the update notice.",
            options = NOTIFY,
            current = updates.notify,
            apply = function(v) save_updates({notify = v}) end,
        })
    elseif addons and key:sub(1, 6) == "power:" then
        local rid = key:sub(7)
        local row = (addons.rows or {})[rid]
        if not row then return end
        open_chooser({
            title = label_of(ADDONS, rid),
            text = "A diehard-pushraker notice, sent through the push service.",
            options = on_off_options(),
            current = row.push and "on" or "off",
            apply = function(v) save_addons({[rid] = {push = v == "on"}}) end,
        })
    end
end

local function send_test()
    if saving then
        helix.ui.toast("Still saving the last change", "warning")
        return
    end
    saving = true
    s_status:set("Sending a test notification...")
    local res, err = rpc("server.pushraker.test")
    saving = false
    if res == nil then
        s_status:set("Test not sent")
        helix.ui.toast("Test not sent: " .. err, "error")
        return
    end
    local lines = type(res.lines) == "table" and res.lines or {}
    local last = lines[#lines]
    s_status:set(type(last) == "string" and last or "Test done.")
    helix.ui.toast(type(last) == "string" and last or "Test done",
        res.ok and "success" or "warning")
end

function open_general(key)
    if not cfg then return end
    if key == "enabled" then
        open_chooser({
            title = "Notifications",
            text = "Off: pushraker sends nothing at all. The settings stay.",
            options = on_off_options(),
            current = cfg.enabled and "on" or "off",
            apply = function(v) save_config({enabled = v == "on"}) end,
        })
    elseif key == "push" then
        if not PROVIDERS[cfg.provider] then
            helix.ui.toast("Set up a push service on the web settings page", "info")
            return
        end
        open_chooser({
            title = "Push service: " .. PROVIDERS[cfg.provider],
            text = "The service, its address and its credentials are set on the web settings page.",
            options = on_off_options(),
            current = cfg.push_enabled and "on" or "off",
            apply = function(v) save_config({push_enabled = v == "on"}) end,
        })
    elseif key == "email" or key == "webhook" then
        local field = key .. "_enabled"
        open_chooser({
            title = key == "email" and "E-mail" or "Webhook",
            text = "Set up its server and address on the web settings page first; pushraker refuses to turn it on without them.",
            options = on_off_options(),
            current = cfg[field] and "on" or "off",
            apply = function(v) save_config({[field] = v == "on"}) end,
        })
    elseif key == "test" then
        helix.ui.confirm("Send a test notification?",
            "pushraker sends one to every service that is on, with a camera snapshot if it has one.", {
            confirm_text = "Send",
            on_confirm = function() send_test() end,
        })
    end
end

-- ---------- entry points ----------

local function open_page()
    if page and page.is_open() then return end
    page = helix.ui.overlay("pushraker__page", {
        on_close = function() page = nil end,
    })
    s_status:set("Reading the settings...")
    load()
end

helix.ui.on("open", function() open_page() end)
helix.ui.on("refresh", function()
    s_status:set("Reading the settings...")
    load()
end)
for i, name in ipairs({"tab_events", "tab_addons", "tab_general"}) do
    helix.ui.on(name, function() s_tab:set(i - 1) end)
end

-- The tile's line: read once Moonraker is likely up, then again now and then
-- (a change on the web page shows here too).
local tile_retry = false
local function tile_refresh()
    if page and page.is_open() then return end
    if not load() and not tile_retry then
        tile_retry = true
        helix.timer.after(60 * 1000, function()
            tile_retry = false
            tile_refresh()
        end)
    end
end
helix.timer.after(5 * 1000, tile_refresh)
helix.timer.every(15 * 60 * 1000, tile_refresh)
