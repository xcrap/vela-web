-- Install once as the database owner. The runtime role needs no DDL rights.
BEGIN;
CREATE SCHEMA vela_auth;
REVOKE ALL ON SCHEMA vela_auth FROM PUBLIC;
SET LOCAL search_path = vela_auth, pg_catalog, pg_temp;

CREATE TABLE auth_schema (
    version INTEGER PRIMARY KEY,
    scope UUID NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO auth_schema(version) VALUES(1);

CREATE TABLE auth_users (
    -- A deleted account may leave an upload directory keyed by its ID.
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    verified_at BIGINT,
    salt BYTEA NOT NULL CHECK(length(salt) = 16),
    password_hash BYTEA NOT NULL CHECK(length(password_hash) = 32),
    rounds INTEGER NOT NULL CHECK(rounds BETWEEN 600000 AND 1200000)
);

CREATE TABLE auth_permissions (
    user_id BIGINT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    permission TEXT NOT NULL,
    PRIMARY KEY (user_id, permission)
);

CREATE TABLE auth_sessions (
    token_hash BYTEA PRIMARY KEY NOT NULL CHECK(length(token_hash) = 32),
    user_id BIGINT REFERENCES auth_users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created BIGINT NOT NULL,
    last_used BIGINT NOT NULL
);
CREATE INDEX auth_sessions_user ON auth_sessions(user_id);

CREATE TABLE auth_values (
    token_hash BYTEA NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (token_hash, name)
);

CREATE TABLE auth_attempts (
    email TEXT PRIMARY KEY NOT NULL,
    attempts INTEGER NOT NULL,
    expires BIGINT NOT NULL
);

CREATE TABLE auth_codes (
    user_id BIGINT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('verify','reset')),
    token_hash BYTEA UNIQUE NOT NULL CHECK(length(token_hash) = 32),
    expires BIGINT NOT NULL,
    PRIMARY KEY (user_id, purpose)
);

CREATE TABLE auth_tokens (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_hash BYTEA UNIQUE NOT NULL CHECK(length(token_hash) = 32),
    user_id BIGINT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    permission TEXT NOT NULL,
    expires BIGINT NOT NULL
);
CREATE INDEX auth_tokens_user ON auth_tokens(user_id);

-- Only a confirmed seed can gate a login. Pending setup belongs to one browser.
CREATE TABLE auth_enrollments (
    session BYTEA PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    wrapped BYTEA NOT NULL CHECK(length(wrapped) = 40),
    expires BIGINT NOT NULL
);
CREATE TABLE auth_factors (
    user_id BIGINT PRIMARY KEY REFERENCES auth_users(id) ON DELETE CASCADE,
    wrapped BYTEA NOT NULL CHECK(length(wrapped) = 40),
    last_step BIGINT NOT NULL
);
CREATE TABLE auth_recoveries (
    user_id BIGINT NOT NULL REFERENCES auth_factors(user_id) ON DELETE CASCADE,
    digest BYTEA NOT NULL CHECK(length(digest) = 32),
    PRIMARY KEY (user_id, digest)
);
CREATE TABLE auth_challenges (
    session BYTEA PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    user_id BIGINT NOT NULL REFERENCES auth_factors(user_id) ON DELETE CASCADE,
    expires BIGINT NOT NULL
);
CREATE INDEX auth_challenges_user ON auth_challenges(user_id);

CREATE TABLE auth_oauth_states (
    session BYTEA PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    digest BYTEA UNIQUE NOT NULL CHECK(length(digest) = 32),
    verifier TEXT NOT NULL,
    expires BIGINT NOT NULL
);
CREATE TABLE auth_identities (
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id BIGINT NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    PRIMARY KEY (provider, subject),
    UNIQUE(user_id, provider)
);

CREATE TABLE _vx_limits (
    bucket TEXT PRIMARY KEY NOT NULL,
    hits BIGINT NOT NULL,
    expires BIGINT NOT NULL
);
CREATE INDEX _vx_limits_expiry ON _vx_limits(expires);

-- 0 persists, 1 survives the next request, 2 expires at the next request.
ALTER TABLE auth_values ADD COLUMN flash INTEGER NOT NULL DEFAULT 0 CHECK(flash BETWEEN 0 AND 2);
ALTER TABLE auth_tokens ADD COLUMN abilities JSONB NOT NULL DEFAULT '[]';

-- A provider callback and an independent mailbox proof precede registration.
ALTER TABLE auth_oauth_states ADD COLUMN enrollment TEXT;
CREATE TABLE auth_signup (
    session BYTEA PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    email TEXT NOT NULL,
    digest BYTEA NOT NULL UNIQUE CHECK(length(digest)=32),
    expires BIGINT NOT NULL
);

CREATE INDEX auth_sessions_last_used ON auth_sessions(last_used);
CREATE INDEX auth_sessions_created ON auth_sessions(created);
CREATE INDEX auth_attempts_expires ON auth_attempts(expires);

-- Revoke every way back into a session when credentials or privileges change.
-- Use a fixed path for maintenance connections, including those outside Vela.
CREATE FUNCTION revoke_sessions(uid BIGINT) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, vela_auth, pg_temp AS $$
BEGIN
    PERFORM id FROM auth_users WHERE id=uid FOR UPDATE;
    DELETE FROM auth_sessions WHERE user_id=uid;
    DELETE FROM auth_tokens WHERE user_id=uid;
    DELETE FROM auth_challenges WHERE user_id=uid;
END
$$;

CREATE FUNCTION permission_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, vela_auth, pg_temp AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM revoke_sessions(OLD.user_id);
    END IF;
    IF TG_OP = 'INSERT' OR (TG_OP = 'UPDATE' AND NEW.user_id <> OLD.user_id) THEN
        PERFORM revoke_sessions(NEW.user_id);
    END IF;
    RETURN NULL;
END
$$;
CREATE TRIGGER auth_permissions_changed AFTER INSERT OR UPDATE OR DELETE ON auth_permissions
    FOR EACH ROW EXECUTE FUNCTION permission_changed();

CREATE FUNCTION credentials_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, vela_auth, pg_temp AS $$
BEGIN
    IF NEW.email <> OLD.email THEN
        NEW.verified_at = NULL;
    END IF;
    DELETE FROM auth_codes WHERE user_id=NEW.id;
    DELETE FROM auth_identities WHERE user_id=NEW.id;
    PERFORM revoke_sessions(NEW.id);
    RETURN NEW;
END
$$;
CREATE TRIGGER auth_credentials_changed BEFORE UPDATE OF password_hash,email ON auth_users
    FOR EACH ROW EXECUTE FUNCTION credentials_changed();

COMMIT;
