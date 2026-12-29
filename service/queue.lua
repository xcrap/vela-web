#!lua name=vela_queue_v1
-- All keys for a named queue share a hash tag. Use Redis time for every lease.
local function problem(message)
    return redis.error_reply("VX " .. message)
end

local function number(raw, minimum, maximum)
    local n = tonumber(raw)
    if n and n == math.floor(n) and n >= minimum and n <= maximum then return n end
end

local function validJob(name, payload)
    return #name <= 80 and name:match("^[%w._-]+$") and #payload <= 16384
end

local function encode(rows)
    if #rows == 0 then return "[]" end
    return cjson.encode(rows)
end

local function get(state, key)
    local value = redis.call("HGET", state, key)
    if value then return cjson.decode(value) end
end

local function save(state, key, value)
    redis.call("HSET", state, key, cjson.encode(value))
end

local function due(key, now, limit)
    return redis.call("ZRANGEBYSCORE", key, "-inf", now, "LIMIT", 0, limit)
end

local function insert(k, now, name, payload, delay, unique, tries, timeout, debounce, batch, reply)
    local state, ready = k[1], k[2]
    if unique ~= "" then
        local existing = redis.call("HGET", state, unique)
        if existing then
            local prior = get(state, "job:" .. existing)
            if debounce and prior.attempts == 0 and prior.name == name then
                prior.payload = payload
                save(state, "job:" .. existing, prior)
                redis.call("ZADD", ready, now + delay, existing)
                return existing
            end
            return ""
        end
    end
    local id = tostring(redis.call("HINCRBY", state, "serial", 1))
    local job = {id=id, name=name, payload=payload, unique=unique, attempts=0, batch=batch, reply=reply,
                 tries=tries or 3, timeout=timeout or 30}
    save(state, "job:" .. id, job)
    if unique ~= "" then redis.call("HSET", state, unique, id) end
    redis.call("ZADD", ready, now + delay, id)
    return id
end

local function releaseUnique(state, job)
    if job.unique ~= "" and redis.call("HGET", state, job.unique) == job.id then
        redis.call("HDEL", state, job.unique)
    end
end

-- A pending-job key is released on completion. Keep the Slack receipt for
-- the whole signature window, independent of job retries and cancellation.
local function slackAction(k, a, now)
    local receipt, name, payload = a[2], a[3], a[4]
    local entry = k[9]
    if #k ~= 9 or not receipt or #receipt > 546 or not receipt:match("^[%w._:-]+$") or
       entry ~= k[1]:sub(1, -6) .. "slack:" .. receipt or
       not name or not payload or not validJob(name, payload) then return problem("Invalid Slack job") end
    local prior = redis.call("GET", entry)
    if prior == "accepted" then return "duplicate" end
    if prior then return problem("Invalid Slack receipt") end
    local reply
    if a[1] == "queue:slack-reply" then
        local valid, data = pcall(cjson.decode, a[5] or "")
        if not valid or type(data) ~= "table" or type(data.sealed) ~= "string" or
           #data.sealed > 1024 or not data.sealed:match("^v1%.") or
           not number(data.expires, now + 1, now + 2100) then return problem("Invalid Slack grant") end
        reply = {sealed=data.sealed, expires=tonumber(data.expires)}
    end
    -- Redis functions isolate concurrent calls but do not roll back errors.
    -- Check the ready set's type and write permissions before inserting.
    redis.call("ZCARD", k[2])
    if not redis.acl_check_cmd("HSET", k[1], "job:0", "") or
       not redis.acl_check_cmd("ZADD", k[2], "0", "0") or
       not redis.acl_check_cmd("SET", entry, "accepted", "EX", "601") then
        return problem("Slack queue permissions required")
    end
    insert(k, now, name, payload, 0, "", nil, nil, nil, nil, reply)
    redis.call("SET", entry, "accepted", "EX", 601)
    return "accepted"
end

local settleBatch

local function finish(k, now, job, message)
    local state, ready, reserved, failed = k[1], k[2], k[3], k[4]
    redis.call("ZREM", reserved, job.id)
    job.lease, job.reply_owner = nil, nil
    if message == "" then
        releaseUnique(state, job)
        redis.call("HDEL", state, "job:" .. job.id)
        if job.batch then settleBatch(k, now, job, true) end
        return
    end
    job.error = message
    if job.attempts >= job.tries then
        releaseUnique(state, job)
        job.reply = nil
        job.failed_at = now
        redis.call("ZADD", failed, now, job.id)
    else
        local delay = message == "lease expired" and 0 or math.min(3600, 2 ^ job.attempts)
        redis.call("ZADD", ready, now + delay, job.id)
    end
    save(state, "job:" .. job.id, job)
    if job.batch then settleBatch(k, now, job, false) end
end

local function jobs(k, a, now)
    local op, id = a[1], a[2]
    local state, ready, reserved, failed = k[1], k[2], k[3], k[4]
    if op == "queue:push" then
        local name, payload, key = a[2], a[3], a[5] or ""
        local delay = number(a[4] or "0", 0, 31536000)
        local tries = number(a[6] or "3", 1, 100)
        local timeout = number(a[7] or "30", 1, 3600)
        if not validJob(name, payload) or not delay or #key > 252 or not tries or not timeout then
            return problem("Invalid job name, payload, delay, timeout, tries or key")
        end
        local unique = key ~= "" and "unique:" .. key or ""
        return insert(k, now, name, payload, delay, unique, tries, timeout, a[8] == "1")
    elseif op == "queue:reserve" then
        if redis.call("HGET", state, "paused") then return "" end
        for _, expired in ipairs(due(reserved, now, 32)) do
            finish(k, now, get(state, "job:" .. expired), "lease expired")
        end
        local nextId = due(ready, now, 1)[1]
        if not nextId then return "" end
        local job = get(state, "job:" .. nextId)
        job.attempts = job.attempts + 1
        job.lease = tostring(redis.call("HINCRBY", state, "serial", 1))
        job.error = nil
        if job.reply and job.reply.expires <= now then job.reply = nil end
        if job.reply and id and #id == 44 then job.reply_owner = id end
        redis.call("ZREM", ready, nextId)
        redis.call("ZADD", reserved, now + job.timeout + 30, nextId)
        save(state, "job:" .. nextId, job)
        -- Only expose whether the worker has a grant. Keep sealed data out
        -- of worker payloads, job status output and reservation responses.
        job.slack_response = job.reply_owner and true or nil
        job.reply_owner, job.reply = nil, nil
        return cjson.encode(job)
    elseif op == "queue:stats" then
        local waiting = redis.call("ZCOUNT", ready, "-inf", now)
        local rows = {}
        local function add(name, count)
            if count > 0 then table.insert(rows, {state=name, count=count}) end
        end
        add("blocked", tonumber(redis.call("HGET", state, "blocked") or "0"))
        add("delayed", redis.call("ZCARD", ready) - waiting)
        add("failed", redis.call("ZCARD", failed))
        add("ready", waiting)
        add("reserved", redis.call("ZCARD", reserved))
        return encode(rows)
    elseif op == "queue:failed" then
        local rows = {}
        for _, ID in ipairs(redis.call("ZREVRANGE", failed, 0, 99)) do
            local job = get(state, "job:" .. ID)
            job.unique, job.payload = nil, nil
            table.insert(rows, job)
        end
        return encode(rows)
    end
    local job = get(state, "job:" .. id)
    if op == "queue:slack-claim" then
        local untilAt = tonumber(redis.call("ZSCORE", reserved, id))
        if not job or not job.reply or not job.reply_owner or job.reply_owner ~= a[3] or
           job.name ~= a[4] or job.attempts ~= tonumber(a[5]) or job.reply.expires <= now or
           not untilAt or untilAt <= now + 30 then return "" end
        local claim = cjson.encode({sealed=job.reply.sealed, expires=job.reply.expires,
                                    deadline=untilAt - 30, payload=job.payload})
        job.reply, job.reply_owner = nil, nil
        save(state, "job:" .. id, job)
        return claim
    end
    if op == "queue:current" or op == "queue:finish" then
        if not job or job.lease ~= a[3] then return "0" end
        if op == "queue:finish" then finish(k, now, job, a[4]) end
        return "1"
    end
    if not job then return problem("Unknown job") end
    if job.batch then return problem("Manage this job through its batch") end
    if op == "queue:cancel" then
        redis.call("ZREM", ready, id)
        redis.call("ZREM", failed, id)
        finish(k, now, job, "")
        return ""
    elseif op == "queue:retry" and job.failed_at then
        if job.unique ~= "" and redis.call("HSETNX", state, job.unique, id) == 0 then
            return problem("Another job holds the unique key")
        end
        job.failed_at, job.attempts, job.error = nil, 0, nil
        save(state, "job:" .. id, job)
        redis.call("ZREM", failed, id)
        redis.call("ZADD", ready, now, id)
        return ""
    end
    return problem("Expected a failed job")
end

local function schedules(k, a, now)
    local op, name = a[1], a[2]
    local state, schedule = k[1], k[5]
    if op == "schedule:add" then
        local period = number(a[4], 1, 31536000)
        if not validJob(name, a[3]) or not period then return problem("Invalid schedule") end
        save(state, "task:" .. name, {name=name, payload=a[3], period=period})
        redis.call("ZADD", schedule, "NX", now, name)
    elseif op == "schedule:remove" then
        redis.call("ZREM", schedule, name)
        redis.call("HDEL", state, "task:" .. name)
    elseif op == "schedule:list" then
        local rows = {}
        for _, task in ipairs(redis.call("ZRANGE", schedule, 0, 99)) do
            local item = get(state, "task:" .. task)
            item.payload, item.next_at = nil, tonumber(redis.call("ZSCORE", schedule, task))
            table.insert(rows, item)
        end
        return encode(rows)
    elseif op == "schedule:run" then
        local count = 0
        for _, task in ipairs(due(schedule, now, 100)) do
            local item = get(state, "task:" .. task)
            local at = tonumber(redis.call("ZSCORE", schedule, task))
            local nextAt = at + (math.floor((now - at) / item.period) + 1) * item.period
            if insert(k, now, task, item.payload, 0, "scheduled:" .. task) ~= "" then count = count + 1 end
            redis.call("ZADD", schedule, nextAt, task)
        end
        return tostring(count)
    end
    return ""
end
