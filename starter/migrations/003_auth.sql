CREATE TABLE auth_users (
    -- A deleted account may leave an upload directory keyed by its ID.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    verified_at INTEGER,
    salt BLOB NOT NULL CHECK(length(salt) = 16),
    password_hash BLOB NOT NULL CHECK(length(password_hash) = 32),
    rounds INTEGER NOT NULL CHECK(rounds BETWEEN 600000 AND 1200000)
);

CREATE TABLE auth_permissions (
    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    permission TEXT NOT NULL,
    PRIMARY KEY (user_id, permission)
);

CREATE TABLE auth_sessions (
    token_hash BLOB PRIMARY KEY NOT NULL CHECK(length(token_hash) = 32),
    user_id INTEGER REFERENCES auth_users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created INTEGER NOT NULL,
    last_used INTEGER NOT NULL
);
CREATE INDEX auth_sessions_user ON auth_sessions(user_id);

CREATE TABLE auth_values (
    token_hash BLOB NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (token_hash, name)
);

CREATE TABLE auth_attempts (
    email TEXT PRIMARY KEY NOT NULL,
    attempts INTEGER NOT NULL,
    expires INTEGER NOT NULL
);

CREATE TABLE auth_codes (
    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('verify','reset')),
    token_hash BLOB UNIQUE NOT NULL CHECK(length(token_hash) = 32),
    expires INTEGER NOT NULL,
    PRIMARY KEY (user_id, purpose)
);

CREATE TABLE auth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash BLOB UNIQUE NOT NULL CHECK(length(token_hash) = 32),
    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    permission TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE INDEX auth_tokens_user ON auth_tokens(user_id);

-- Permission changes require a fresh sign-in.
CREATE TRIGGER auth_grant AFTER INSERT ON auth_permissions BEGIN
    DELETE FROM auth_sessions WHERE user_id = NEW.user_id;
    DELETE FROM auth_tokens WHERE user_id = NEW.user_id;
END;
CREATE TRIGGER auth_revoke AFTER DELETE ON auth_permissions BEGIN
    DELETE FROM auth_sessions WHERE user_id = OLD.user_id;
    DELETE FROM auth_tokens WHERE user_id = OLD.user_id;
END;
CREATE TRIGGER auth_change AFTER UPDATE ON auth_permissions BEGIN
    DELETE FROM auth_sessions WHERE user_id IN (OLD.user_id, NEW.user_id);
    DELETE FROM auth_tokens WHERE user_id IN (OLD.user_id, NEW.user_id);
END;
CREATE TRIGGER auth_email AFTER UPDATE OF email ON auth_users BEGIN
    UPDATE auth_users SET verified_at=NULL WHERE id=NEW.id;
    DELETE FROM auth_codes WHERE user_id = NEW.id;
    DELETE FROM auth_sessions WHERE user_id = NEW.id;
    DELETE FROM auth_tokens WHERE user_id = NEW.id;
END;
CREATE TRIGGER auth_password AFTER UPDATE OF password_hash ON auth_users BEGIN
    DELETE FROM auth_codes WHERE user_id = NEW.id;
    DELETE FROM auth_sessions WHERE user_id = NEW.id;
    DELETE FROM auth_tokens WHERE user_id = NEW.id;
END;

-- Enforce revocation even during offline account maintenance.
CREATE TRIGGER auth_remove_values AFTER DELETE ON auth_sessions BEGIN
    DELETE FROM auth_values WHERE token_hash = OLD.token_hash;
END;
CREATE TRIGGER auth_remove_user AFTER DELETE ON auth_users BEGIN
    DELETE FROM auth_codes WHERE user_id = OLD.id;
    DELETE FROM auth_sessions WHERE user_id = OLD.id;
    DELETE FROM auth_tokens WHERE user_id = OLD.id;
    DELETE FROM auth_permissions WHERE user_id = OLD.id;
END;
