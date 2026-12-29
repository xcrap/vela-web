-- Only compact calendar metadata goes through cjson on each tick. The queue
-- hash holds each payload separately so neither listing nor clock discovery
-- needs to read it. Changes and enqueueing happen inside a single FCALL.
local function setCalendar(state, tasks, a)
    local task, name, payload = a[2], a[3], a[4]
    local ok, config = pcall(cjson.decode, a[5] or "")
    if not ok or type(config) ~= "table" or #config ~= 4 or
       #task < 1 or #task > 160 or task:find("%z") or not validJob(name, payload) then
        return problem("Invalid calendar job")
    end
    local clock, zone, days, monthday = unpack(config)
    if type(clock) ~= "string" or not clock:match("^[012]%d:[0-5]%d$") or clock > "23:59" or
       type(zone) ~= "string" or #zone > 128 or not zone:match("^[%w_+./-]+$") or
       type(days) ~= "string" or #days > 7 or not days:match("^[1-7]+$") or
       type(monthday) ~= "number" or not number(monthday, 0, 31) then
        return problem("Invalid calendar schedule")
    end
    local old = tasks[task]
    if not old then
        local count = 0
        for _ in pairs(tasks) do count = count + 1 end
        if count >= 256 then return problem("Calendar task limit reached") end
    end
    tasks[task] = {task=task, name=name, clock=clock, zone=zone, days=days, monthday=monthday,
                   last_day=old and old.last_day}
    redis.call("HSET", state, "calendar", cjson.encode(tasks), "payload:" .. task, payload)
    return ""
end

local function calendar(k, a, now)
    local op, state = a[1], k[1]
    if op == "schedule:add" or op == "schedule:remove" then return schedules(k, a, now) end
    local tasks = get(state, "calendar") or {}
    if op == "schedule:at" then
        return setCalendar(state, tasks, a)
    elseif op == "schedule:remove-at" then
        tasks[a[2]] = nil
        save(state, "calendar", tasks)
        redis.call("HDEL", state, "payload:" .. a[2])
        return ""
    elseif op == "schedule:clock" then
        local zones = {}
        for _, task in pairs(tasks) do zones[task.zone] = true end
        return cjson.encode({now=now, zones=zones})
    elseif op == "schedule:list" then
        local rows = cjson.decode(schedules(k, a, now))
        local order = {}
        for key in pairs(tasks) do table.insert(order, key) end
        table.sort(order)
        for _, key in ipairs(order) do table.insert(rows, tasks[key]) end
        return encode(rows)
    elseif op ~= "schedule:run" then
        return problem("Unknown scheduler operation")
    end

    local sampled = tonumber(a[2])
    if not sampled and not next(tasks) then return schedules(k, a, now) end
    if not sampled then return problem("Expected scheduler sample") end
    if math.floor(sampled / 60) ~= math.floor(now / 60) then return "stale" end
    local ok, zones = pcall(cjson.decode, a[3] or "")
    if not ok or type(zones) ~= "table" then return problem("Invalid scheduler times") end
    for _, localTime in pairs(zones) do
        if type(localTime) ~= "table" or type(localTime[1]) ~= "string" or
           not localTime[1]:match("^%d%d%d%d%-%d%d%-%d%d$") or type(localTime[2]) ~= "string" or
           type(localTime[3]) ~= "string" or not localTime[3]:match("^[1-7]$") or
           not number(localTime[4], 1, 31) then return problem("Invalid scheduler time") end
    end
    local count, changed = tonumber(schedules(k, a, now)), false
    for key, task in pairs(tasks) do
        local t = zones[task.zone]
        if t and t[2] == task.clock and task.days:find(t[3], 1, true) and
           (task.monthday == 0 or t[4] == task.monthday) and (not task.last_day or task.last_day < t[1]) then
            local payload = redis.call("HGET", state, "payload:" .. key)
            if insert(k, now, task.name, payload, 0, "calendar:" .. key) ~= "" then count = count + 1 end
            task.last_day, changed = t[1], true
        end
    end
    if changed then save(state, "calendar", tasks) end
    return tostring(count)
end
