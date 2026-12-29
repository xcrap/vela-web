-- Runs keep one immutable raw plan. Metadata and saved results are separate
-- fields so a status lookup never has to read all completed outputs.
local function field(key, position)
    return "step:" .. #key .. ":" .. key .. ":" .. position
end

local function saveRun(k, run)
    save(k[1], "run:" .. run.run_key, run)
    if run.state == "ready" or run.state == "running" or run.state == "sleeping" or
       (run.state == "waiting" and run.deadline) then
        redis.call("ZADD", k[6], run.available_at, run.run_key)
    else
        redis.call("ZREM", k[6], run.run_key)
    end
end

local function checkpoint(k, run, now, name, result, total)
    local pos = run.position
    local entry = field(run.run_key, pos)
    if name == "parallel" then redis.call("HDEL", k[1], "branches:" .. entry) end
    redis.call("HSET", k[1], entry, result)
    save(k[1], "meta:" .. entry, {position=pos, name=name, completed_at=now, attempts=math.max(1, run.attempts)})
    run.position = pos + 1
    run.state = run.position == total and "done" or "ready"
    run.available_at, run.attempts = now, 0
    run.waiting_for, run.deadline, run.lease, run.error = nil, nil, nil, nil
    saveRun(k, run)
end

local function failRun(k, run, message)
    run.state, run.error, run.lease = "failed", message, nil
    saveRun(k, run)
    return "failed"
end

local function claimRun(k, now)
    local state = k[1]
    if redis.call("HGET", state, "paused") then return "" end
    local key = due(k[6], now, 1)[1]
    if not key then return "" end
    local run = get(state, "run:" .. key)
    local raw = redis.call("HGET", state, "plan:" .. key)
    local plan = cjson.decode(raw)
    local step = plan[run.position + 1]
    if type(step) ~= "table" then return failRun(k, run, "invalid workflow step") end
    if step.wait then
        local name = step.wait
        local signal = "signal:" .. field(key, name)
        local payload = redis.call("HGET", state, signal)
        if payload then
            checkpoint(k, run, now, name, payload, #plan)
            redis.call("HDEL", state, signal)
        elseif run.deadline and now >= run.deadline then
            return failRun(k, run, "signal timed out")
        else
            run.state, run.waiting_for = "waiting", name
            if step.timeout then
                run.deadline = run.deadline or now + step.timeout
                run.available_at = run.deadline
            end
            saveRun(k, run)
        end
        return "advanced"
    elseif step.sleep then
        if run.state == "sleeping" then
            checkpoint(k, run, now, "sleep", "null", #plan)
        else
            run.state, run.available_at = "sleeping", now + step.sleep
            saveRun(k, run)
        end
        return "advanced"
    end
    if run.attempts >= (step.tries or 3) then return failRun(k, run, "final step lease expired") end
    run.state, run.attempts = "running", run.attempts + 1
    run.lease = tostring(redis.call("HINCRBY", state, "serial", 1))
    run.available_at = now + (step.timeout or 30) + 30
    saveRun(k, run)
    run.plan = raw
    return cjson.encode(run)
end

local function validPlan(raw)
    if #raw > 262144 then return false end
    local ok, plan = pcall(cjson.decode, raw)
    if not ok or type(plan) ~= "table" or #plan < 1 or #plan > 100 then return false end
    local waits = {}
    for i, step in ipairs(plan) do
        if type(step) ~= "table" then return false end
        if step.wait then
            if type(step.wait) ~= "string" or #step.wait > 100 or not step.wait:match("^[%w._-]+$") or
                    waits[step.wait] or step.job or step.sleep then return false end
            if step.timeout and (type(step.timeout) ~= "number" or not number(step.timeout, 1, 31536000)) then return false end
            waits[step.wait] = true
        elseif step.sleep then
            if type(step.sleep) ~= "number" or not number(step.sleep, 1, 31536000) or step.job then return false end
        else
            if step.parallel then
                if type(step.parallel) ~= "table" or #step.parallel < 1 or #step.parallel > 8 then return false end
            elseif type(step.job) ~= "string" or not validJob(step.job, "") then return false end
            if step.timeout and (type(step.timeout) ~= "number" or not number(step.timeout, 1, 3600)) then return false end
            if step.tries and (type(step.tries) ~= "number" or not number(step.tries, 1, 100)) then return false end
            if step.from and not number(step.from, 0, i - 2) then return false end
        end
    end
    return true
end

-- Read the bounded plan rather than scanning a shared queue. A wait name
-- occurs at most once and consuming its payload removes the signal field.
local function awaits(state, run, name)
    if not run or run.state == "cancelled" or run.state == "failed" or run.state == "done" then
        return false
    end
    local plan = get(state, "plan:" .. run.run_key)
    for i = run.position + 1, #plan do
        if plan[i].wait == name then return true end
    end
    return false
end

local function inbox(state, key)
    local names, entries, bytes = {}, {}, 2
    for _, step in ipairs(get(state, "plan:" .. key)) do
        if step.wait then table.insert(names, step.wait) end
    end
    table.sort(names)
    for _, name in ipairs(names) do
        local payload = redis.call("HGET", state, "signal:" .. field(key, name))
        if payload then
            local row = cjson.encode({name=name, payload=payload})
            bytes = bytes + #row + (#entries > 0 and 1 or 0)
            if bytes > 1048576 then return problem("Workflow inbox exceeds 1 MiB") end
            table.insert(entries, row)
        end
    end
    return "[" .. table.concat(entries, ",") .. "]"
end

local function flows(k, a, now)
    local op, key, state = a[1], a[2], k[1]
    if op == "workflow:claim" then return claimRun(k, now) end
    if op == "workflow:list" then
        local rows = {}
        for _, name in ipairs(redis.call("ZREVRANGE", k[7], 0, 99)) do
            local row = get(state, "run:" .. name)
            row.lease = nil
            table.insert(rows, row)
        end
        return encode(rows)
    end
    if not key or #key == 0 or #key > 128 then return problem("Invalid workflow key") end
    local run = get(state, "run:" .. key)
    if op == "workflow:start" then
        if run then
            if redis.call("HGET", state, "plan:" .. key) ~= a[3] then return problem("Workflow key already has a different plan") end
            return ""
        end
        if not validPlan(a[3]) then return problem("Invalid workflow plan") end
        local serial = redis.call("HINCRBY", state, "serial", 1)
        redis.call("HSET", state, "plan:" .. key, a[3])
        redis.call("ZADD", k[7], serial, key)
        saveRun(k, {run_key=key, state="ready", position=0, attempts=0, serial=serial, available_at=now})
        return ""
    end
    if op == "workflow:branch" or op == "workflow:store" then
        if not run or run.state ~= "running" or run.lease ~= a[3] then return problem("Expired workflow lease") end
        local entry = "branches:" .. field(key, run.position)
        local done = get(state, entry) or {}
        if not number(a[4], 0, 7) then return problem("Invalid branch") end
        if op == "workflow:branch" then return done[a[4]] and ("+" .. done[a[4]]) or "" end
        if #a[5] > 16384 then return problem("Branch result too large") end
        done[a[4]] = a[5]
        save(state, entry, done)
        return ""
    end
    if op == "workflow:current" or op == "workflow:finish" then
        if not run or run.state ~= "running" or run.lease ~= a[3] then return "0" end
        if op == "workflow:finish" then
            local plan = get(state, "plan:" .. key)
            local step = plan[run.position + 1]
            if a[4] == "" then
                if #a[5] > 16384 then return problem("Step result too large") end
                checkpoint(k, run, now, step.job or "parallel", a[5], #plan)
            elseif run.attempts >= (step.tries or 3) or a[4] == "invalid workflow plan" then
                failRun(k, run, a[4])
            else
                run.state, run.error, run.lease = "ready", a[4], nil
                run.available_at = now + math.min(3600, 2 ^ run.attempts)
                saveRun(k, run)
            end
        end
        return "1"
    end
    if op == "workflow:awaits" then
        return awaits(state, run, a[3]) and "1" or "0"
    elseif op == "workflow:inbox" then
        return run and inbox(state, key) or ""
    elseif op == "workflow:entry" then
        if not run or not a[3] then return "" end
        local payload = redis.call("HGET", state, "signal:" .. field(key, a[3]))
        -- Distinguish an empty payload from an absent entry.
        return payload and ("+" .. payload) or ""
    elseif op == "workflow:withdraw" then
        if not run or not a[3] or run.waiting_for == a[3] then return "0" end
        return tostring(redis.call("HDEL", state, "signal:" .. field(key, a[3])))
    elseif op == "workflow:suspension" then
        if not run then return "" end
        local name = run.waiting_for
        if not name or (run.state ~= "waiting" and run.state ~= "ready" and run.state ~= "paused") then
            return "[]"
        end
        local delivered = redis.call("HEXISTS", state, "signal:" .. field(key, name))
        return cjson.encode({{signal=name, deadline=run.deadline or 0,
                              paused=run.state == "paused" and 1 or 0, delivered=delivered}})
    end
    if not run then return problem("Unknown workflow") end
    if op == "workflow:status" then
        run.lease = nil
        local rows = {}
        for i = 0, run.position - 1 do
            table.insert(rows, get(state, "meta:" .. field(key, i)))
        end
        if #rows > 0 then run.completed = rows end
        return cjson.encode(run)
    elseif op == "workflow:result" then
        local result = redis.call("HGET", state, field(key, a[3]))
        if not result then return problem("Step not completed") end
        return result
    elseif op == "workflow:cancel" and run.state ~= "done" and run.state ~= "cancelled" then
        run.state, run.lease = "cancelled", nil
    elseif op == "workflow:retry" and run.state == "failed" then
        run.state, run.attempts, run.error, run.available_at = "ready", 0, nil, now
        run.deadline, run.waiting_for = nil, nil
    elseif op == "workflow:pause" and (run.state == "ready" or run.state == "sleeping" or run.state == "waiting") then
        run.prior, run.state = run.state, "paused"
    elseif op == "workflow:continue" and run.state == "paused" then
        run.state, run.prior = run.prior, nil
    elseif op == "workflow:forget" and (run.state == "done" or run.state == "failed" or run.state == "cancelled") then
        for i, step in ipairs(get(state, "plan:" .. key)) do
            local entry = field(key, i - 1)
            redis.call("HDEL", state, entry, "meta:" .. entry, "branches:" .. entry)
            if step.wait then redis.call("HDEL", state, "signal:" .. field(key, step.wait)) end
        end
        redis.call("HDEL", state, "run:" .. key, "plan:" .. key)
        redis.call("ZREM", k[7], key)
        return ""
    elseif op == "workflow:resume" then
        if not a[4] or #a[4] > 16384 or not awaits(state, run, a[3]) then
            return problem("Unknown or completed wait")
        end
        if redis.call("HSETNX", state, "signal:" .. field(key, a[3]), a[4]) == 0 then
            return problem("Signal already delivered")
        end
        if run.waiting_for == a[3] then
            if run.state == "paused" then run.prior = "ready" else run.state = "ready" end
            run.available_at = now
        end
    else
        return problem("Invalid workflow state for this operation")
    end
    saveRun(k, run)
    return ""
end
