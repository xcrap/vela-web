-- Batch records share the queue's hash slot. Limit work per function call:
-- each batch has at most 256 jobs, with no payloads in the progress record.
local function batchState(b)
    if b.cancelled > 0 then return "cancelled" end
    if b.completed == b.total then return "done" end
    if b.failed > 0 and (b.mode ~= "continue" or b.completed + b.failed == b.total) then
        return "failed"
    end
    return "running"
end

local function storeBatch(k, now, b)
    b.state = batchState(b)
    b.pending = b.total - b.completed - b.failed - b.cancelled
    if b.pending == 0 then b.finished_at = b.finished_at or now end
    for _, hook in ipairs(b.hooks) do
        if b.state == hook.event and not hook.sent then
            hook.job = insert(k, now, hook.name, b.batch_key, 0, "")
            hook.sent = true
        end
    end
    save(k[1], "batch:" .. b.batch_key, b)
end

-- Keep delayed siblings' original deadlines while a parallel batch is paused.
local function hold(k, b, id)
    local score = redis.call("ZSCORE", k[2], id)
    if score then
        b.held[id] = score
        redis.call("ZREM", k[2], id)
        redis.call("HINCRBY", k[1], "blocked", 1)
    end
end

local function resumeJob(k, b, id)
    if id and b.held[id] then
        redis.call("ZADD", k[2], b.held[id], id)
        redis.call("HINCRBY", k[1], "blocked", -1)
        b.held[id] = nil
    end
end

-- Called by queue:finish and by the lease-expiry path, never by a stale owner.
settleBatch = function(k, now, job, success)
    local b = get(k[1], "batch:" .. job.batch)
    if success then
        b.completed = b.completed + 1
        if b.mode == "chain" then resumeJob(k, b, b.ids[b.completed + 1]) end
    elseif job.failed_at then
        b.failed = b.failed + 1
        if b.mode == "parallel" and b.failed == 1 then
            for _, id in ipairs(b.ids) do hold(k, b, id) end
        end
    elseif b.mode == "parallel" and b.failed > 0 then
        hold(k, b, job.id)
    end
    storeBatch(k, now, b)
end

local function submitBatch(k, now, key, b, mode, token, plan)
    if #token > 160 or #plan > 1048576 then return problem("Batch submission too large") end
    if token == "" then
        if mode ~= "chain" and mode ~= "parallel" and mode ~= "continue" then
            return problem("Invalid batch mode")
        end
        if b and b.mode ~= mode then return problem("Batch mode changed") end
        b = b or {batch_key=key, mode=mode, total=0, completed=0, cancelled=0, failed=0,
                  ids={}, held={}, parts={}, hooks={}, created_at=now}
    elseif not b or b.state ~= "running" then return problem("Expected a running batch") end
    local field = "part:" .. #key .. ":" .. key .. ":" .. token
    local old = redis.call("HGET", k[1], field)
    if old then
        if old ~= plan then return problem("Batch submission changed") end
        return ""
    end
    local ok, rows = pcall(cjson.decode, plan)
    if not ok or type(rows) ~= "table" or #rows == 0 or #rows + b.total > 256 then
        return problem("Expected 1 to 256 batch jobs")
    end
    -- Redis functions do not roll back earlier writes on a Lua error.
    -- Check every member, including types and bounds, before allocating IDs.
    for _, row in ipairs(rows) do
        if type(row) ~= "table" or type(row.name) ~= "string" or
           (row.payload ~= nil and type(row.payload) ~= "string") or
           not validJob(row.name, row.payload or "") or (row.payload or ""):find("%z") then
            return problem("Invalid batch job")
        end
        for f, v in pairs(row) do
            if f == "tries" or f == "timeout" then
                if type(v) ~= "number" or not number(v, 1, f == "tries" and 100 or 3600) then
                    return problem("Invalid batch job limits")
                end
            elseif f ~= "name" and f ~= "payload" then return problem("Unknown batch field") end
        end
    end
    redis.call("HSET", k[1], field, plan)
    table.insert(b.parts, field)
    for _, row in ipairs(rows) do
        local id = insert(k, now, row.name, row.payload or "", 0, "", row.tries, row.timeout, false, key)
        if b.mode == "chain" and b.total > 0 then hold(k, b, id) end
        table.insert(b.ids, id)
        b.total = b.total + 1
    end
    storeBatch(k, now, b)
    return ""
end

local function hasHooks(k, b)
    for _, hook in ipairs(b.hooks) do
        if hook.job and redis.call("HEXISTS", k[1], "job:" .. hook.job) == 1 then return true end
    end
    return false
end

local function dropBatch(k, b)
    for _, field in ipairs(b.parts) do redis.call("HDEL", k[1], field) end
    for _, id in ipairs(b.ids) do
        if b.held[id] then redis.call("HINCRBY", k[1], "blocked", -1) end
        for i = 2, 4 do redis.call("ZREM", k[i], id) end
        redis.call("HDEL", k[1], "job:" .. id)
    end
    redis.call("HDEL", k[1], "batch:" .. b.batch_key)
end

local function batches(k, a, now)
    local op, key = a[1], a[2]
    if op == "batch:prune" then
        local hours = number(key, 1, 876000)
        if not hours then return problem("Invalid retention hours") end
        local page = redis.call("HSCAN", k[1], a[3] or "0", "MATCH", "batch:*", "COUNT", 16)
        local removed = 0
        for i = 2, #page[2], 2 do
            local b = cjson.decode(page[2][i])
            if b.finished_at and not hasHooks(k, b) and
               (b.completed == b.total or b.cancelled > 0) and b.finished_at <= now - hours * 3600 then
                dropBatch(k, b)
                removed = removed + 1
            end
        end
        return cjson.encode({cursor=page[1], removed=removed})
    end
    if #key < 1 or #key > 160 then return problem("Invalid batch key") end
    local b = get(k[1], "batch:" .. key)
    if op == "batch:submit" then return submitBatch(k, now, key, b, a[3], a[4], a[5]) end
    if not b then return problem("Unknown batch") end
    if op == "batch:status" then
        b.ids, b.parts, b.held, b.hooks = nil, nil, nil, nil
        b.finished_at = b.finished_at or cjson.null
        return cjson.encode(b)
    elseif op == "batch:after" then
        local event, name = a[3], a[4]
        if (event ~= "done" and event ~= "failed" and event ~= "cancelled") or not validJob(name, "") then
            return problem("Invalid batch hook")
        end
        for _, hook in ipairs(b.hooks) do
            if hook.name == name and hook.event == event then return "" end
        end
        if #b.hooks >= 32 then return problem("Too many batch hooks") end
        table.insert(b.hooks, {event=event, name=name})
    elseif op == "batch:cancel" and b.pending > 0 then
        b.cancelled = b.pending
        for _, id in ipairs(b.ids) do
            if b.held[id] then redis.call("HINCRBY", k[1], "blocked", -1) end
            for i = 2, 4 do redis.call("ZREM", k[i], id) end
            redis.call("HDEL", k[1], "job:" .. id)
        end
        b.held, b.ids = {}, {}
    elseif op == "batch:retry" and b.failed > 0 and b.cancelled == 0 then
        for _, id in ipairs(b.ids) do
            if redis.call("ZREM", k[4], id) > 0 then
                local job = get(k[1], "job:" .. id)
                job.failed_at, job.attempts, job.error = nil, 0, nil
                save(k[1], "job:" .. id, job)
                redis.call("ZADD", k[2], now, id)
            elseif b.mode == "parallel" then resumeJob(k, b, id) end
        end
        b.failed, b.finished_at = 0, nil
    elseif op == "batch:forget" and b.pending == 0 and not hasHooks(k, b) then
        dropBatch(k, b)
        return ""
    else return problem("Invalid batch state") end
    storeBatch(k, now, b)
    return ""
end
