-- main.lua: two-pass loudness normalisation for mpv.
--
-- Press the key to turn normalisation on: loud_norm.py measures the audio
-- track that is playing (cached in a JSON file next to the media) and a
-- constant-gain filter is applied. It stays on for the following files, each
-- measured in turn, until the key is pressed again. Pressing the key while an
-- analysis is running cancels it.
--
-- The settings key opens loudnorm_gui.py (speakers, scanners, targets, mix
-- levels, audio track). Settings are saved to script-opts/<script name>.json.
local mp = require('mp')
local utils = require('mp.utils')
local options = require('mp.options')

local o = {
    script_dir = mp.get_script_directory(),
    key_toggle = 'n', -- keep original key
    key_settings = 'N',
    -- Where the "Running LoudNorm analysis..." status appears:
    -- top-left, top-center, top-right, center, bottom-left, bottom-center, bottom-right
    status_position = 'top-left',
}
options.read_options(o)

-- ASS \an alignment codes (numpad layout) for each status_position value
local ASS_ALIGN = {
    ["bottom-left"] = 1, ["bottom-center"] = 2, ["bottom-right"] = 3,
    ["center"] = 5,
    ["top-left"] = 7, ["top-center"] = 8, ["top-right"] = 9,
}

local LABEL = "ln"          -- our filter is @ln in the af chain
local SETTINGS = mp.command_native({ "expand-path",
    "~~/script-opts/" .. mp.get_script_name() .. ".json" })

local enabled = false       -- the user turned normalisation on (survives file changes)
local applied_key = nil     -- source the active filter was measured for
local scan = nil            -- running analysis: { key, id, started }

----------------------------------------------------------------------------
-- Status overlay
----------------------------------------------------------------------------

local ov = mp.create_osd_overlay("ass-events")
local status_timer = nil

local function hide_status()
    if status_timer then
        status_timer:kill()
        status_timer = nil
    end
    ov:remove()
end

local function show_status(started)
    hide_status()
    local align = ASS_ALIGN[o.status_position] or ASS_ALIGN["top-left"]
    local function draw()
        local secs = math.floor(mp.get_time() - started)
        ov.data = string.format("{\\an%d}{\\b1}{\\fs20}Running LoudNorm analysis... %d:%02d",
            align, math.floor(secs / 60), secs % 60)
        ov:update()
    end
    -- Cached results come back almost at once: only show the status if the
    -- analysis is actually taking a while, so it doesn't flash.
    status_timer = mp.add_timeout(0.3, function()
        draw()
        status_timer = mp.add_periodic_timer(1, draw)
    end)
end

----------------------------------------------------------------------------
-- Filter
----------------------------------------------------------------------------

local function filter_active()
    for _, f in ipairs(mp.get_property_native("af") or {}) do
        if f.label == LABEL then return true end
    end
    return false
end

local function remove_filter()
    if filter_active() then
        mp.commandv("af", "remove", "@" .. LABEL)
    end
    applied_key = nil
end

local function apply_filter(key, result)
    remove_filter()
    local ok, err = mp.commandv("af", "append", "@" .. LABEL .. ":lavfi=" .. result.filter)
    if not ok or not filter_active() then
        mp.msg.error("mpv rejected the filter " .. result.filter .. ": " .. tostring(err))
        mp.osd_message("LoudNorm: mpv rejected the filter (see log)", 5)
        return
    end
    applied_key = key
    mp.osd_message(string.format("LoudNorm on: %+.1f dB%s (%s, speakers: %s)", result.gain_db,
        result.peak_limited and ", peak-limited" or "", result.scanner,
        tostring(result.speakers)))
end

----------------------------------------------------------------------------
-- Analysis
----------------------------------------------------------------------------

-- The audio being played: { file, index, key }, or nil and a reason.
local function current_source()
    local track = mp.get_property_native("current-tracks/audio")
    if not track then return nil, "no audio track" end

    local file = track.external and track["external-filename"] or mp.get_property("path")
    if not file then return nil, "no file loaded" end
    if file:find("^%a[%w+.-]*://") then
        return nil, "only local files can be analysed"
    end
    file = utils.join_path(mp.get_property("working-directory", ""), file)

    local index = track["ff-index"]
    return { file = file, index = index, key = file .. "#" .. tostring(index) }
end

local function cancel_scan()
    if scan then
        mp.abort_async_command(scan.id)
        scan = nil
    end
    hide_status()
end

local function last_line(text)
    local last
    for line in (text or ""):gmatch("[^\r\n]+") do
        if line:match("%S") then last = line end
    end
    return last
end

local function on_scan_done(this, success, res, err)
    if scan ~= this then return end   -- cancelled, or superseded by another scan
    scan = nil
    hide_status()

    local stderr = (res and res.stderr or ""):gsub("%s+$", "")
    if stderr ~= "" then mp.msg.info(stderr) end

    if not success or not res or res.status ~= 0 then
        local reason = last_line(stderr) or (res and res.error_string) or err or "unknown error"
        reason = reason:gsub("^LoudNorm: ", "")
        mp.msg.error("analysis failed: " .. reason)
        mp.osd_message("LoudNorm failed: " .. reason, 5)
        return
    end

    local result = utils.parse_json(res.stdout or "")
    if type(result) ~= "table" or type(result.filter) ~= "string" then
        mp.msg.error("unexpected output from loud_norm.py: " .. tostring(res.stdout))
        mp.osd_message("LoudNorm failed: unexpected output (see log)", 5)
        return
    end
    mp.msg.info(string.format("%s: I=%s LUFS TP=%s dBTP -> %s",
        result.scanner, tostring(result.input_i), tostring(result.input_tp), result.filter))

    -- Only apply it to the audio it was measured on.
    local src = current_source()
    if enabled and src and src.key == this.key then
        apply_filter(this.key, result)
    end
end

local function start_scan(src)
    cancel_scan()
    local args = { "python3", utils.join_path(o.script_dir, "loud_norm.py"),
                   "--settings", SETTINGS }
    if src.index then
        args[#args + 1] = "--stream"
        args[#args + 1] = tostring(src.index)
    end
    args[#args + 1] = "--"
    args[#args + 1] = src.file

    local this = { key = src.key, started = mp.get_time() }
    scan = this
    this.id = mp.command_native_async({
        name = "subprocess",
        args = args,
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
    }, function(success, res, err) on_scan_done(this, success, res, err) end)
    show_status(this.started)
end

-- Bring the filter in line with the audio now playing (while enabled).
local function refresh(verbose)
    local src, why = current_source()
    if not src then
        cancel_scan()
        remove_filter()
        if verbose then mp.osd_message("LoudNorm on, but " .. why) end
        return
    end
    if applied_key == src.key and filter_active() then return end   -- already right
    if scan and scan.key == src.key then return end                 -- already measuring
    remove_filter()   -- never let another track's gain linger
    start_scan(src)
end

local function toggle()
    enabled = not enabled
    if enabled then
        refresh(true)
    else
        cancel_scan()
        remove_filter()
        mp.osd_message("LoudNorm off")
    end
end

----------------------------------------------------------------------------
-- Settings window
----------------------------------------------------------------------------

local gui = nil   -- async id while the window is open

-- Select the internal audio track with this ffmpeg stream index.
local function select_stream(index)
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == "audio" and not t.external and t["ff-index"] == index then
            mp.set_property_number("aid", t.id)
            return
        end
    end
end

local function on_settings_closed(opened_for, success, res, err)
    gui = nil
    local result = success and res and res.status == 0 and utils.parse_json(res.stdout or "")
    if type(result) ~= "table" then
        if res and res.killed_by_us then return end
        local stderr = res and res.stderr or ""
        if stderr:match("%S") then mp.msg.error(stderr) end
        local reason = (last_line(stderr) or (res and res.error_string) or err or "unknown error")
            :gsub("^LoudNorm: ", "")
        mp.osd_message("LoudNorm settings failed: " .. reason, 5)
        return
    end
    if result.action ~= "apply" then return end

    -- Switch track if another one was picked for the file that is still playing.
    local src = current_source()
    if opened_for and src and src.file == opened_for.file and result.stream
            and result.stream ~= opened_for.index then
        select_stream(result.stream)
    end

    -- Settings changed: re-measure (or reuse saved results) and re-apply.
    enabled = true
    cancel_scan()
    remove_filter()
    refresh(true)
end

local function open_settings()
    if gui then
        mp.osd_message("LoudNorm settings are already open")
        return
    end
    local src = current_source()
    local args = { "python3", utils.join_path(o.script_dir, "loudnorm_gui.py"),
                   "--settings", SETTINGS }
    if src then
        if src.index then
            args[#args + 1] = "--stream"
            args[#args + 1] = tostring(src.index)
        end
        args[#args + 1] = "--"
        args[#args + 1] = src.file
    end
    mp.osd_message("Opening LoudNorm settings...")
    gui = mp.command_native_async({
        name = "subprocess",
        args = args,
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
    }, function(success, res, err) on_settings_closed(src, success, res, err) end)
end

----------------------------------------------------------------------------

mp.add_key_binding(o.key_toggle, "toggle-loudnorm", toggle)
mp.add_key_binding(o.key_settings, "loudnorm-settings", open_settings)

-- mpv keeps audio filters across playlist entries. Drop ours before the next
-- file opens (the player waits for this hook), so the previous file's gain is
-- never applied to it.
mp.add_hook("on_load", 50, function()
    cancel_scan()
    remove_filter()
end)

-- New file loaded or audio track switched: measure it if we're on.
mp.observe_property("current-tracks/audio", "native", function()
    if enabled then refresh(false) end
end)
