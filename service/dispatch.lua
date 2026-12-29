local function events(k, a, now)
    local op, event, handler = a[1], a[2], a[3]
    local listeners = get(k[1], "listeners") or {}
    if op == "event:list" then return encode(listeners) end
    if #event == 0 or #event > 100 then return problem("Invalid event") end
    if op == "event:emit" then
        if #handler > 16384 then return problem("Event payload too large") end
        for _, row in ipairs(listeners) do
            if row.event == event then insert(k, now, row.handler, handler, 0, "") end
        end
    else
        if not validJob(handler, "") then return problem("Invalid listener") end
        for i, row in ipairs(listeners) do
            if row.event == event and row.handler == handler then
                if op == "event:forget" then
                    table.remove(listeners, i)
                    save(k[1], "listeners", listeners)
                end
                return ""
            end
        end
        if op == "event:listen" then
            if #listeners >= 256 then return problem("Listener limit reached") end
            table.insert(listeners, {event=event, handler=handler})
            save(k[1], "listeners", listeners)
        end
    end
    return ""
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
    if op == "queue:slack" then return slackAction(k, a, now) end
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
