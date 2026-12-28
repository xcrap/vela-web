-- Only a confirmed seed can gate a login. Pending setup belongs to one browser.
CREATE TABLE auth_enrollments (
    session BLOB PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    wrapped BLOB NOT NULL CHECK(length(wrapped) = 40),
    expires INTEGER NOT NULL
);
CREATE TABLE auth_factors (
    user_id INTEGER PRIMARY KEY REFERENCES auth_users(id) ON DELETE CASCADE,
    wrapped BLOB NOT NULL CHECK(length(wrapped) = 40),
    last_step INTEGER NOT NULL
);
CREATE TABLE auth_recoveries (
    user_id INTEGER NOT NULL REFERENCES auth_factors(user_id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest) = 32),
    PRIMARY KEY (user_id, digest)
);
CREATE TABLE auth_challenges (
    session BLOB PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES auth_factors(user_id) ON DELETE CASCADE,
    expires INTEGER NOT NULL
);
CREATE INDEX auth_challenges_user ON auth_challenges(user_id);

CREATE TABLE auth_oauth_states (
    session BLOB PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    digest BLOB UNIQUE NOT NULL CHECK(length(digest) = 32),
    verifier TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE TABLE auth_identities (
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
    PRIMARY KEY (provider, subject),
    UNIQUE(user_id, provider)
);

-- Include maintenance connections that do not enable foreign keys.
CREATE TRIGGER auth_end_session AFTER DELETE ON auth_sessions BEGIN
    DELETE FROM auth_challenges WHERE session = OLD.token_hash;
    DELETE FROM auth_enrollments WHERE session = OLD.token_hash;
    DELETE FROM auth_oauth_states WHERE session = OLD.token_hash;
END;
CREATE TRIGGER auth_new_credentials AFTER UPDATE OF password_hash,email ON auth_users BEGIN
    DELETE FROM auth_challenges WHERE user_id = NEW.id;
    DELETE FROM auth_identities WHERE user_id = NEW.id;
END;
CREATE TRIGGER auth_remove_factor AFTER DELETE ON auth_factors BEGIN
    DELETE FROM auth_challenges WHERE user_id = OLD.user_id;
    DELETE FROM auth_recoveries WHERE user_id = OLD.user_id;
END;
CREATE TRIGGER auth_remove_security AFTER DELETE ON auth_users BEGIN
    DELETE FROM auth_factors WHERE user_id = OLD.id;
    DELETE FROM auth_identities WHERE user_id = OLD.id;
END;
