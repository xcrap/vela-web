-- Validate the entire fan-out before inserting anything. Redis functions
-- isolate calls, but a Lua error cannot roll back earlier writes.
local function emitGroup(k, now, listeners, group)
    if type(group) ~= "table" or #group == 0 or #group > 256 then return problem("Invalid event group") end
    local jobs, bytes = {}, 0
    for _, item in ipairs(group) do
        if type(item) ~= "table" or #item ~= 4 or type(item[1]) ~= "string" or
           #item[1] == 0 or #item[1] > 100 or item[1]:sub(1,1) == "#" or
           type(item[2]) ~= "string" or #item[2] > 16384 or type(item[3]) ~= "string" or #item[3] > 64 or
           type(item[4]) ~= "number" or not number(item[4], 0, 31536000) then
            return problem("Invalid event group entry")
        end
        for _, row in ipairs(listeners) do
            if row.event == item[1] then
                bytes = bytes + #item[2]
                if #jobs >= 1024 or bytes > 4194304 then return problem("Event fan-out too large") end
                local unique = ""
                if row.delay then
                    unique = "event:" .. #row.event .. ":" .. row.event .. ":" .. row.handler .. ":" .. item[3]
                end
                table.insert(jobs, {row.handler, item[2], item[4] + (row.delay or 0), unique})
            end
        end
    end
    if #jobs > 0 then
        redis.call("ZCARD", k[2])
        if not redis.acl_check_cmd("HINCRBY", k[1], "serial", "1") or
           not redis.acl_check_cmd("HSET", k[1], "job:0", "") or
           not redis.acl_check_cmd("ZADD", k[2], "0", "0") then
            return problem("Event queue permissions required")
        end
    end
    for _, job in ipairs(jobs) do
        insert(k, now, job[1], job[2], job[3], job[4], 3, 30, true)
    end
    return "queued"
end

local function events(k, a, now)
    local op, event, handler = a[1], a[2], a[3]
    local listeners = get(k[1], "listeners") or {}
    if op == "event:list" then return encode(listeners) end
    if op == "event:group" then
        if not event or #event > 1048576 then return problem("Event group too large") end
        local ok, group = pcall(cjson.decode, event)
        if not ok then return problem("Invalid event group") end
        return emitGroup(k, now, listeners, group)
    end
    if not event or #event == 0 or #event > 100 or not handler then return problem("Invalid event") end
    if op == "event:emit" then
        local reply = emitGroup(k, now, listeners, {{event, handler, "", 0}})
        if reply ~= "queued" then return reply end
        return ""
    end
    if not validJob(handler, "") then return problem("Invalid listener") end
    local delay
    if op == "event:debounce" then
        delay = number(a[4] or "", 1, 31536000)
        if not delay then return problem("Invalid debounce window") end
    elseif op ~= "event:forget" and op ~= "event:listen" then return problem("Invalid event operation") end
    for i, row in ipairs(listeners) do
        if row.event == event and row.handler == handler then
            if op == "event:forget" then table.remove(listeners, i)
            else row.delay = delay end
            save(k[1], "listeners", listeners)
            return delay and "registered" or ""
        end
    end
    if op ~= "event:forget" then
        if #listeners >= 256 then return problem("Listener limit reached") end
        table.insert(listeners, {event=event, handler=handler, delay=delay})
        save(k[1], "listeners", listeners)
    end
    return delay and "registered" or ""
end

local function flags(k, a)
    local op, name, scope = a[1], a[2], a[3]
    if op == "flag:list" then
        local page = redis.call("HSCAN", k[8], a[2] or "0", "COUNT", 32)
        local rows = {}
        for i = 2, #page[2], 2 do table.insert(rows, cjson.decode(page[2][i])) end
        return cjson.encode({cursor=page[1], rows=rows})
    end
    if #name == 0 or #name > 100 or #scope > 256 then return problem("Invalid flag or scope") end
    local key = #name .. ":" .. name
    if op == "flag:forget" then
        redis.call("HDEL", k[8], key .. scope)
    elseif op == "flag:set" then
        local percent = number(a[5], 0, 100)
        if not percent or #a[4] > 16384 or not pcall(cjson.decode, a[4]) then return problem("Invalid flag value") end
        if redis.call("HLEN", k[8]) >= 10000 and redis.call("HEXISTS", k[8], key .. scope) == 0 then
            return problem("Flag limit reached")
        end
        save(k[8], key .. scope, {name=name, scope=scope, value=a[4], percent=percent})
    elseif op == "flag:get" then
        local flag = get(k[8], key .. scope) or get(k[8], key)
        if flag and flag.percent > tonumber(a[4]) then return flag.value end
        return "false"
    end
    return ""
end

redis.register_function("vela_queue_v1", function(k, a)
    local now = tonumber(redis.call("TIME")[1])
    local op = a[1]
    if op:match("^cache:") then return cache(k, a, now) end
    if op == "queue:slack" or op == "queue:slack-reply" then return slackAction(k, a, now) end
    if #k ~= 8 then return problem("Expected Vela queue keys") end
    if op == "queue:pause" then redis.call("HSET", k[1], "paused", 1)
    elseif op == "queue:resume" then redis.call("HDEL", k[1], "paused")
    elseif op == "queue:restart" then redis.call("HINCRBY", k[1], "restart", 1)
    elseif op == "queue:generation" then return redis.call("HGET", k[1], "restart") or "0"
    elseif op:match("^batch:") then return batches(k, a, now)
    elseif op:match("^queue:") then return jobs(k, a, now)
    elseif op:match("^schedule:") then return calendar(k, a, now)
    elseif op:match("^workflow:") then return flows(k, a, now)
    elseif op:match("^event:") then return events(k, a, now)
    elseif op:match("^flag:") then return flags(k, a)
    else return problem("Unknown service operation") end
    return ""
end)
