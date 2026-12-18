local ButtonDialog = require("ui/widget/buttondialog")
local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local LuaSettings = require("luasettings")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Screen = require("device").screen
local TextViewer = require("ui/widget/textviewer")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local lfs = require("libs/libkoreader-lfs")
local ltn12 = require("ltn12")
local socketutil = require("socketutil")
local url = require("socket.url")
local _ = require("gettext")

local json = require("json")

local function as_str(v)
    return type(v) == "string" and v or ""
end

local DEFAULT_MESSAGE_LIMIT = 25

local T3Code = WidgetContainer:extend{
    name = "t3code",
    is_doc_only = false,
}

function T3Code:init()
    self.settings_path = DataStorage:getSettingsDir() .. "/t3code.lua"
    self.settings = LuaSettings:open(self.settings_path)
    self.server_url = as_str(self.settings:readSetting("server_url"))
    self.auth_token = as_str(self.settings:readSetting("auth_token"))
    self.order = self.settings:readSetting("order") or "newest"
    self.message_limit = tonumber(self.settings:readSetting("message_limit")) or DEFAULT_MESSAGE_LIMIT
    self.project_filter = self.settings:readSetting("project_filter") or "all"
    self.show_work = self.settings:readSetting("show_work") == true
    self.default_project = ""
    self.ui.menu:registerToMainMenu(self)
end

function T3Code:saveSettings()
    self.settings:saveSetting("server_url", self.server_url)
    self.settings:saveSetting("auth_token", self.auth_token)
    self.settings:saveSetting("order", self.order)
    self.settings:saveSetting("message_limit", self.message_limit)
    self.settings:saveSetting("project_filter", self.project_filter)
    self.settings:saveSetting("show_work", self.show_work)
    self.settings:flush()
end

function T3Code:addToMainMenu(menu_items)
    menu_items.t3code = {
        text = _("T3 Code"),
        sorting_hint = "tools",
        callback = function()
            self:openMain()
        end,
    }
end

function T3Code:showToast(msg, timeout)
    UIManager:show(InfoMessage:new{
        text = msg,
        timeout = timeout or 3,
    })
end

function T3Code:withBusy(label, fn)
    local busy = InfoMessage:new{
        text = label,
    }
    UIManager:show(busy)
    UIManager:forceRePaint()
    local ok, r1, r2 = pcall(fn)
    UIManager:close(busy)
    if not ok then
        return nil, tostring(r1)
    end
    return r1, r2
end

function T3Code:normalizeBaseUrl(raw)
    local s = as_str(raw):gsub("%s+", "")
    s = s:gsub("/+$", "")
    if s == "" then
        return ""
    end
    if not s:match("^https?://") then
        s = "http://" .. s
    end
    return s
end

function T3Code:resolveCssPaths(css_text)
    if css_text == "" then
        return ""
    end
    local koreader_dir = as_str(lfs.currentdir())
    if koreader_dir == "" then
        koreader_dir = "."
    end
    koreader_dir = koreader_dir:gsub("/+$", "")
    local safe_dir = koreader_dir:gsub("%%", "%%%%")
    return css_text:gsub("{{KOREADER_DIR}}", safe_dir)
end

function T3Code:httpRequest(method, path, payload)
    local base = self:normalizeBaseUrl(self.server_url)
    if base == "" then
        return nil, _("Bridge URL is not configured")
    end
    local full_url = base .. path
    local chunks = {}
    local headers = {
        ["Accept"] = "application/json",
    }
    if self.auth_token ~= "" then
        headers["Authorization"] = "Bearer " .. self.auth_token
    end
    local body_str
    local source
    if payload ~= nil then
        body_str = json.encode(payload)
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = tostring(#body_str)
        source = ltn12.source.string(body_str)
    end

    socketutil:set_timeout(12, 25)
    local ok_req, code, _resp_headers, status_line = http.request{
        url = full_url,
        method = method,
        headers = headers,
        source = source,
        sink = ltn12.sink.table(chunks),
    }
    socketutil:reset_timeout()

    if not ok_req then
        return nil, _("Connection failed: ") .. tostring(code)
    end

    local raw_body = table.concat(chunks)
    local decoded
    if raw_body ~= "" then
        local ok_dec, parsed = pcall(json.decode, raw_body)
        if ok_dec and type(parsed) == "table" then
            decoded = parsed
        end
    end

    local status_num = tonumber(code) or 0
    if status_num < 200 or status_num >= 300 then
        local err_msg = (decoded and decoded.error) or status_line or ("HTTP " .. tostring(code))
        return nil, tostring(err_msg)
    end

    if not decoded then
        return nil, _("Invalid JSON response from bridge")
    end
    return decoded, nil
end

function T3Code:withOnline(fn)
    if NetworkMgr:willRerunWhenOnline(fn) then
        return
    end
    fn()
end

function T3Code:openMain()
    if self:normalizeBaseUrl(self.server_url) == "" then
        self:promptServerUrl(function()
            self:openMain()
        end)
        return
    end
    self:withOnline(function()
        self:fetchAndShowThreads(false, _("Loading T3 threads..."))
    end)
end

function T3Code:formatThreadLabel(t)
    local prefix = ""
    local pending = tonumber(t.pendingRequestCount) or 0
    if pending > 0 then
        prefix = "[!] "
    elseif t.status == "running" then
        prefix = "[RUN] "
    elseif t.status == "failed" then
        prefix = "[ERR] "
    elseif t.pinned then
        prefix = "[*] "
    end
    local title = as_str(t.title)
    if title == "" then
        title = "(untitled)"
    end
    return prefix .. title
end

function T3Code:formatThreadMandatory(t)
    local work = as_str(t.workSummary)
    if work ~= "" then
        return work
    end
    local parts = {}
    if t.status == "running" then
        table.insert(parts, "working")
    elseif t.status == "failed" then
        table.insert(parts, "failed")
    elseif t.status == "interrupted" then
        table.insert(parts, "stopped")
    end
    local model = as_str(t.model)
    if model ~= "" then
        table.insert(parts, model)
    end
    local age = as_str(t.age)
    if age ~= "" then
        table.insert(parts, age)
    end
    return table.concat(parts, " · ")
end

function T3Code:buildThreadMenuItems(threads)
    local new_thread_hint = self.project_filter
    if new_thread_hint == "all" then
        new_thread_hint = self.default_project ~= "" and self.default_project or _("default project")
    end
    local items = {
        {
            text = _("+ New Thread"),
            mandatory = new_thread_hint,
            callback = function()
                self:promptNewThread()
            end,
        },
        {
            text = _("Refresh Threads"),
            mandatory = tostring(#threads) .. _(" threads"),
            callback = function()
                self:withOnline(function()
                    self:fetchAndShowThreads(true, _("Refreshing threads..."))
                end)
            end,
        },
        {
            text = _("Filter Project"),
            mandatory = self.project_filter,
            callback = function()
                self:withOnline(function()
                    self:pickProjectFilter()
                end)
            end,
        },
        {
            text = _("Settings"),
            mandatory = self.show_work and _("work: expanded") or _("work: compact"),
            callback = function()
                self:openSettingsMenu()
            end,
        },
    }

    if #threads == 0 then
        table.insert(items, {
            text = _("(No threads found)"),
            dim = true,
            select_enabled = false,
        })
        return items
    end

    for index, t in ipairs(threads) do
        local thread_ref = t
        table.insert(items, {
            text = self:formatThreadLabel(thread_ref),
            mandatory = self:formatThreadMandatory(thread_ref),
            callback = function()
                self:withOnline(function()
                    self:openThread(thread_ref.threadId, nil, _("Loading thread..."))
                end)
            end,
            hold_callback = function()
                self:showThreadActions(thread_ref)
            end,
        })
    end
    return items
end

function T3Code:fetchAndShowThreads(refresh_existing, busy_label)
    local q = "/threads?limit=40&project=" .. url.escape(self.project_filter or "all")
    local data, err = self:withBusy(busy_label or _("Loading threads..."), function()
        return self:httpRequest("GET", q)
    end)
    if err then
        self:showToast(_("T3 bridge error: ") .. err, 5)
        if not self.thread_menu then
            self:showOfflineFallbackMenu(err)
        end
        return
    end

    if as_str(data.defaultProject) ~= "" then
        self.default_project = data.defaultProject
    end

    local threads = data.threads or {}
    local items = self:buildThreadMenuItems(threads)

    if refresh_existing and self.thread_menu then
        self.thread_menu:switchItemTable(_("T3 Code"), items, 1)
        return
    end

    if self.thread_menu then
        UIManager:close(self.thread_menu)
        self.thread_menu = nil
    end

    local menu
    menu = Menu:new{
        title = _("T3 Code"),
        item_table = items,
        width = Screen:getWidth(),
        height = Screen:getHeight(),
        is_borderless = true,
        is_popout = false,
        show_parent = self.ui,
        onMenuSelect = function(m, item)
            if item.sub_item_table == nil then
                if item.select_enabled == false then
                    return true
                end
                if item.callback then
                    item.callback()
                end
            else
                m.item_table.title = m.title
                table.insert(m.item_table_stack, m.item_table)
                m:switchItemTable(item.text, item.sub_item_table)
            end
            return true
        end,
        onMenuHold = function(_, item)
            if item.hold_callback then
                item.hold_callback()
            end
            return true
        end,
        close_callback = function()
            if self.thread_menu == menu then
                self.thread_menu = nil
            end
        end,
    }
    self.thread_menu = menu
    UIManager:show(menu)
end

function T3Code:showOfflineFallbackMenu(err)
    local dlg
    dlg = ButtonDialog:new{
        title = _("Cannot reach T3 bridge\n") .. tostring(self.server_url) .. "\n\n" .. tostring(err),
        buttons = {
            {
                {
                    text = _("Retry"),
                    callback = function()
                        UIManager:close(dlg)
                        self:openMain()
                    end,
                },
                {
                    text = _("Bridge URL"),
                    callback = function()
                        UIManager:close(dlg)
                        self:promptServerUrl(function()
                            self:openMain()
                        end)
                    end,
                },
            },
            {
                {
                    text = _("Auth Token"),
                    callback = function()
                        UIManager:close(dlg)
                        self:promptAuthToken(function()
                            self:openMain()
                        end)
                    end,
                },
                {
                    text = _("Close"),
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
end

function T3Code:showThreadActions(thread_ref)
    local dlg
    local title = as_str(thread_ref.title)
    if title == "" then
        title = thread_ref.threadId
    end
    dlg = ButtonDialog:new{
        title = title,
        buttons = {
            {
                {
                    text = _("Open Thread"),
                    callback = function()
                        UIManager:close(dlg)
                        self:withOnline(function()
                            self:openThread(thread_ref.threadId, nil, _("Loading thread..."))
                        end)
                    end,
                },
            },
            {
                {
                    text = _("Quick Reply"),
                    callback = function()
                        UIManager:close(dlg)
                        self:promptReply(thread_ref.threadId, title, function()
                            self:withOnline(function()
                                self:fetchAndShowThreads(true, _("Refreshing threads..."))
                            end)
                        end)
                    end,
                },
            },
            {
                {
                    text = _("Cancel"),
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
end

function T3Code:pickProjectFilter()
    local data, err = self:withBusy(_("Loading projects..."), function()
        return self:httpRequest("GET", "/projects")
    end)
    if err then
        self:showToast(_("Failed to load projects: ") .. err, 4)
        return
    end
    if as_str(data.defaultProject) ~= "" then
        self.default_project = data.defaultProject
    end
    local buttons = {
        {
            {
                text = _("All projects"),
                callback = function()
                    self.project_filter = "all"
                    self:saveSettings()
                    UIManager:close(self._proj_dlg)
                    self:fetchAndShowThreads(true, _("Refreshing threads..."))
                end,
            },
        },
    }
    for index, p in ipairs(data.projects or {}) do
        local proj = p
        table.insert(buttons, {
            {
                text = string.format("%s (%s)", as_str(proj.title) ~= "" and proj.title or proj.workspaceRoot, proj.workspaceRoot),
                callback = function()
                    self.project_filter = proj.workspaceRoot
                    self:saveSettings()
                    UIManager:close(self._proj_dlg)
                    self:fetchAndShowThreads(true, _("Refreshing threads..."))
                end,
            },
        })
    end
    table.insert(buttons, {
        {
            text = _("Cancel"),
            callback = function()
                UIManager:close(self._proj_dlg)
            end,
        },
    })
    self._proj_dlg = ButtonDialog:new{
        title = _("Filter by Project"),
        buttons = buttons,
    }
    UIManager:show(self._proj_dlg)
end

function T3Code:openThread(thread_id, existing_viewer, busy_label)
    local path = string.format(
        "/threads/%s?messages=%d&order=%s&work=%s",
        url.escape(thread_id),
        self.message_limit,
        url.escape(self.order),
        self.show_work and "1" or "0"
    )
    local data, err = self:withBusy(busy_label or _("Refreshing thread..."), function()
        return self:httpRequest("GET", path)
    end)
    if err then
        self:showToast(_("Failed to load thread: ") .. err, 5)
        return
    end

    if existing_viewer then
        UIManager:close(existing_viewer)
    end

    local thread = data.thread or {}
    local raw_title = as_str(thread.title)
    if raw_title == "" then
        raw_title = thread_id
    end
    local display_title = (thread.status == "running") and ("[WORKING] " .. raw_title) or raw_title

    local html_text = as_str(data.einkHtml)
    local css_text = self:resolveCssPaths(as_str(data.einkCss))
    local plain_text = as_str(data.einkText)
    local use_html = html_text ~= ""
    local text = use_html and html_text or (plain_text ~= "" and plain_text or _("(No content)"))

    local viewer
    viewer = TextViewer:new{
        title = display_title,
        text = text,
        text_format = use_html and "html" or nil,
        width = Screen:getWidth() - Screen:scaleBySize(16),
        height = Screen:getHeight() - Screen:scaleBySize(16),
        justified = false,
        auto_para_direction = true,
        buttons_table = {
            {
                {
                    text = _("Close"),
                    is_enter_default = true,
                    callback = function()
                        UIManager:close(viewer)
                    end,
                },
                {
                    text = self.order == "newest" and _("Oldest 1st") or _("Newest 1st"),
                    callback = function()
                        self.order = (self.order == "newest") and "oldest" or "newest"
                        self:saveSettings()
                        self:withOnline(function()
                            self:openThread(thread_id, viewer, _("Reordering..."))
                        end)
                    end,
                },
                {
                    text = _("Refresh"),
                    callback = function()
                        self:withOnline(function()
                            self:openThread(thread_id, viewer, _("Refreshing..."))
                        end)
                    end,
                    hold_callback = function()
                        self.show_work = not self.show_work
                        self:saveSettings()
                        self:withOnline(function()
                            self:openThread(
                                thread_id,
                                viewer,
                                self.show_work and _("Expanding activity...") or _("Collapsing activity...")
                            )
                        end)
                    end,
                },
                {
                    text = _("Reply"),
                    callback = function()
                        self:promptReply(thread_id, raw_title, function()
                            self:withOnline(function()
                                self:openThread(thread_id, viewer, _("Updating status..."))
                            end)
                        end)
                    end,
                },
            },
        },
    }
    if use_html and viewer.box_widget then
        if css_text ~= "" and viewer.box_widget.setContent then
            if viewer.box_widget.document then
                viewer.box_widget.document:close()
                viewer.box_widget.document = nil
            end
            viewer.box_widget:setContent(text, css_text, Screen:scaleBySize(viewer.text_font_size or 20))
            if viewer.scroll_widget then
                viewer.scroll_widget:resetScroll()
            end
        end
        viewer.box_widget.html_link_tapped_callback = function(link)
            local uri = type(link) == "table" and as_str(link.uri) or as_str(link)
            if uri:find("toggle-work", 1, true) then
                self.show_work = not self.show_work
                self:saveSettings()
                self:withOnline(function()
                    self:openThread(
                        thread_id,
                        viewer,
                        self.show_work and _("Expanding activity...") or _("Collapsing activity...")
                    )
                end)
                return
            end
            local target_id = uri:match("t3%-open/(.+)$")
            if target_id and target_id ~= "" then
                target_id = url.unescape(target_id)
                self:withOnline(function()
                    self:openThread(target_id, nil, _("Opening linked thread..."))
                end)
                return
            end
            if uri ~= "" then
                self:showToast(_("Link: ") .. uri, 4)
            end
        end
    end
    UIManager:show(viewer)
end

function T3Code:promptReply(thread_id, title, on_sent)
    local dlg
    dlg = InputDialog:new{
        title = _("Reply to: ") .. (title or thread_id),
        input = "",
        input_hint = _("Message for agent..."),
        fullscreen = true,
        condensed = true,
        allow_newline = true,
        scroll_by_pan = true,
        buttons = {
            {
                {
                    text = _("Cancel"),
                    id = "close",
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
                {
                    text = _("Send"),
                    is_enter_default = false,
                    callback = function()
                        local msg = dlg:getInputText() or ""
                        msg = msg:match("^%s*(.-)%s*$")
                        if msg == "" then
                            self:showToast(_("Message cannot be empty"), 2)
                            return
                        end
                        UIManager:close(dlg)
                        self:withOnline(function()
                            local res, err = self:withBusy(_("Sending reply..."), function()
                                return self:httpRequest(
                                    "POST",
                                    "/threads/" .. url.escape(thread_id) .. "/send",
                                    { message = msg }
                                )
                            end)
                            if err or not res or not res.ok then
                                self:showToast(_("Send failed: ") .. tostring(err or "unknown error"), 5)
                                return
                            end
                            if on_sent then
                                on_sent()
                            else
                                self:showToast(_("Sent to agent."), 2)
                            end
                        end)
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
    dlg:onShowKeyboard()
end

function T3Code:promptNewThread()
    local explicit_project = (self.project_filter and self.project_filter ~= "all") and self.project_filter or ""
    local display_project = explicit_project ~= "" and explicit_project
        or (self.default_project ~= "" and self.default_project or _("default project"))
    local dlg
    dlg = InputDialog:new{
        title = _("New T3 Thread (") .. display_project .. ")",
        input = "",
        input_hint = _("What should the agent do?"),
        fullscreen = true,
        condensed = true,
        allow_newline = true,
        scroll_by_pan = true,
        buttons = {
            {
                {
                    text = _("Cancel"),
                    id = "close",
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
                {
                    text = _("Start"),
                    is_enter_default = false,
                    callback = function()
                        local msg = dlg:getInputText() or ""
                        msg = msg:match("^%s*(.-)%s*$")
                        if msg == "" then
                            self:showToast(_("Prompt cannot be empty"), 2)
                            return
                        end
                        UIManager:close(dlg)
                        self:withOnline(function()
                            local res, err = self:withBusy(_("Starting thread..."), function()
                                return self:httpRequest("POST", "/threads", {
                                    project = explicit_project,
                                    message = msg,
                                })
                            end)
                            if err or not res or not res.ok then
                                self:showToast(_("Start failed: ") .. tostring(err or "unknown error"), 5)
                                return
                            end
                            self:fetchAndShowThreads(true, _("Refreshing threads..."))
                            local new_id = res.threadId or (res.thread and res.thread.threadId)
                            if new_id and new_id ~= "" then
                                self:openThread(new_id, nil, _("Opening thread..."))
                            end
                        end)
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
    dlg:onShowKeyboard()
end

function T3Code:openSettingsMenu()
    local token_label = self.auth_token ~= "" and _("set") or _("none")
    local dlg
    dlg = ButtonDialog:new{
        title = _("T3 Code Settings"),
        buttons = {
            {
                {
                    text = _("Bridge URL: ") .. (self.server_url ~= "" and self.server_url or _("(not set)")),
                    callback = function()
                        UIManager:close(dlg)
                        self:promptServerUrl(function()
                            self:withOnline(function()
                                self:fetchAndShowThreads(true, _("Refreshing threads..."))
                            end)
                        end)
                    end,
                },
            },
            {
                {
                    text = _("Auth Token: ") .. token_label,
                    callback = function()
                        UIManager:close(dlg)
                        self:promptAuthToken(function()
                            self:withOnline(function()
                                self:fetchAndShowThreads(true, _("Refreshing threads..."))
                            end)
                        end)
                    end,
                },
            },
            {
                {
                    text = _("Work Activity: ") .. (self.show_work and _("Expanded") or _("Compact")),
                    callback = function()
                        self.show_work = not self.show_work
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:openSettingsMenu()
                    end,
                },
            },
            {
                {
                    text = _("Default Order: ") .. (self.order == "newest" and _("Newest first") or _("Oldest first")),
                    callback = function()
                        self.order = (self.order == "newest") and "oldest" or "newest"
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:openSettingsMenu()
                    end,
                },
            },
            {
                {
                    text = _("Messages per thread: ") .. tostring(self.message_limit),
                    callback = function()
                        if self.message_limit == 15 then
                            self.message_limit = 25
                        elseif self.message_limit == 25 then
                            self.message_limit = 50
                        else
                            self.message_limit = 15
                        end
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:openSettingsMenu()
                    end,
                },
            },
            {
                {
                    text = _("Close"),
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
end

function T3Code:promptServerUrl(on_saved)
    local dlg
    dlg = InputDialog:new{
        title = _("T3 Bridge URL"),
        input = self.server_url,
        input_hint = _("http://192.168.1.100:8198"),
        buttons = {
            {
                {
                    text = _("Cancel"),
                    id = "close",
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
                {
                    text = _("Save"),
                    is_enter_default = true,
                    callback = function()
                        local normalized = self:normalizeBaseUrl(dlg:getInputText())
                        if normalized == "" then
                            self:showToast(_("Bridge URL cannot be empty"), 2)
                            return
                        end
                        self.server_url = normalized
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:showToast(_("Saved: ") .. self.server_url, 2)
                        if on_saved then
                            on_saved()
                        end
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
    dlg:onShowKeyboard()
end

function T3Code:promptAuthToken(on_saved)
    local dlg
    dlg = InputDialog:new{
        title = _("Bridge Bearer Token (leave blank for none)"),
        input = self.auth_token,
        input_hint = _("Optional KOREADER_T3_TOKEN"),
        buttons = {
            {
                {
                    text = _("Cancel"),
                    id = "close",
                    callback = function()
                        UIManager:close(dlg)
                    end,
                },
                {
                    text = _("Clear"),
                    callback = function()
                        self.auth_token = ""
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:showToast(_("Auth token cleared"), 2)
                        if on_saved then
                            on_saved()
                        end
                    end,
                },
                {
                    text = _("Save"),
                    is_enter_default = true,
                    callback = function()
                        local tok = as_str(dlg:getInputText()):match("^%s*(.-)%s*$") or ""
                        self.auth_token = tok
                        self:saveSettings()
                        UIManager:close(dlg)
                        self:showToast(tok ~= "" and _("Auth token saved") or _("Auth token cleared"), 2)
                        if on_saved then
                            on_saved()
                        end
                    end,
                },
            },
        },
    }
    UIManager:show(dlg)
    dlg:onShowKeyboard()
end

return T3Code
