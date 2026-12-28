CREATE TABLE _vx_limits (
    bucket TEXT PRIMARY KEY NOT NULL,
    hits INTEGER NOT NULL,
    expires INTEGER NOT NULL
);
CREATE INDEX _vx_limits_expiry ON _vx_limits(expires);
