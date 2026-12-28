-- 0 persists, 1 survives the next request, 2 expires at the next request.
ALTER TABLE auth_values ADD COLUMN flash INTEGER NOT NULL DEFAULT 0 CHECK(flash BETWEEN 0 AND 2);
ALTER TABLE auth_tokens ADD COLUMN abilities TEXT NOT NULL DEFAULT '[]';
UPDATE auth_tokens SET abilities=json_array(permission) WHERE permission<>'';

-- A provider callback and an independent mailbox proof precede registration.
ALTER TABLE auth_oauth_states ADD COLUMN enrollment TEXT;
CREATE TABLE auth_signup (
    session BLOB PRIMARY KEY NOT NULL REFERENCES auth_sessions(token_hash) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    email TEXT NOT NULL,
    digest BLOB NOT NULL UNIQUE CHECK(length(digest)=32),
    expires INTEGER NOT NULL
);
CREATE TRIGGER auth_remove_signup AFTER DELETE ON auth_sessions BEGIN
    DELETE FROM auth_signup WHERE session=OLD.token_hash;
END;

-- Scope changes invalidate a pending second step as well as a full login.
CREATE TRIGGER auth_challenge_grant AFTER INSERT ON auth_permissions BEGIN
    DELETE FROM auth_challenges WHERE user_id=NEW.user_id;
END;
CREATE TRIGGER auth_challenge_revoke AFTER DELETE ON auth_permissions BEGIN
    DELETE FROM auth_challenges WHERE user_id=OLD.user_id;
END;
CREATE TRIGGER auth_challenge_change AFTER UPDATE ON auth_permissions BEGIN
    DELETE FROM auth_challenges WHERE user_id IN (NEW.user_id, OLD.user_id);
END;
