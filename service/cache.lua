-- Each entry expires on its own. Its key shares the queue's hash tag so
-- claiming a lease and enqueueing a refresh use the same atomic operation.
local function cache(k, a, now)
    local op, key, owner, value, config = unpack(a)
    local entry = k[9]
    local counter = op == "cache:counter" or op == "cache:reset" or op == "cache:add"
    local kind = counter and "tally:" or "swr:"
    if #k ~= 9 or not key or #key == 0 or #key > 1024 or
       entry ~= k[1]:sub(1, -6) .. kind .. key then return problem("Invalid cache key") end
    if op == "cache:forget" or op == "cache:reset" then
        redis.call("DEL", entry)
        return ""
    elseif counter then
        if op == "cache:add" then
            local ttl = number(value, 1, 31536000)
            if not ttl then return problem("Invalid counter TTL") end
            -- Redis checks signed overflow. Read the result as text to avoid
            -- rounding a 64-bit counter through a Lua double.
            local result = redis.pcall("INCRBY", entry, owner)
            if type(result) == "table" and result.err then
                if result.err:find("overflow") then return "overflow" end
                return result
            end
            redis.call("EXPIRE", entry, ttl, "NX")
        end
        return redis.call("GET", entry) or "0"
    end
    local fresh, stale, refreshLease
    if op == "cache:flexible" or op == "cache:store" or op == "cache:fill" or op == "cache:refresh" then
        local ok, window = pcall(cjson.decode, config or "")
        if ok and type(window) == "table" then
            fresh, stale = number(window[1], 1, 31536000), number(window[2], 0, 31536000)
            refreshLease = number(window[3], 1, 86400)
        end
        if not fresh or not stale or not refreshLease then return problem("Invalid cache TTL") end
    end

    local lease, deadline = unpack(redis.call("HMGET", entry, "lease", "until"))
    local active = lease and tonumber(deadline) > now
    if op == "cache:release" then
        if lease == owner then redis.call("HDEL", entry, "lease", "until") end
        return ""
    elseif op == "cache:active" then
        return active and lease == owner and "1" or "0"
    elseif op == "cache:store" or op == "cache:fill" or op == "cache:refresh" then
        if op == "cache:refresh" and (not active or lease ~= owner) then return "0" end
        if op == "cache:fill" then
            local winner = redis.call("HGET", entry, "value")
            if winner then return winner end
        end
        if not value or #value > 1048576 then return problem("Invalid cache value") end
        redis.call("HSET", entry, "value", value, "fresh", now + fresh)
        redis.call("HDEL", entry, "lease", "until")
        redis.call("EXPIRE", entry, fresh + stale)
        if op == "cache:fill" then return value end
        return op == "cache:refresh" and "1" or ""
    elseif op ~= "cache:lookup" and op ~= "cache:flexible" then
        return problem("Unknown cache operation")
    end

    local queued = op == "cache:flexible"
    local ttl = queued and refreshLease or number(value, 1, 86400)
    if not ttl or #owner ~= 32 or not owner:match("^[0-9a-f]+$") then return problem("Invalid cache lease") end
    local data, valid = unpack(redis.call("HMGET", entry, "value", "fresh"))
    if not data then return false end
    if tonumber(valid) > now then return queued and data or "F" .. data end
    if active then return queued and data or "S" .. data end
    if queued then
        local payload = cjson.encode({key=key, lease=owner, fresh=fresh, stale=stale})
        if not validJob(value, payload) then return problem("Invalid cache handler") end
        insert(k, now, value, payload, 0, "refresh:" .. owner)
    end
    redis.call("HSET", entry, "lease", owner, "until", now + ttl)
    return queued and data or "L" .. owner .. data
end
