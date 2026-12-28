-- Account IDs come from the active auth store. A team has exactly one owner.
CREATE TABLE teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 80),
    owner_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX teams_owner ON teams(owner_id);

CREATE TABLE team_members (
    team_id INTEGER NOT NULL REFERENCES teams(id),
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','member')),
    PRIMARY KEY (team_id, user_id)
);
CREATE INDEX memberships_by_user ON team_members(user_id);
CREATE VIEW team_roles AS
    SELECT id AS team_id, owner_id AS user_id, 'owner' AS role FROM teams
    UNION ALL SELECT team_id, user_id, role FROM team_members;

CREATE TABLE team_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL REFERENCES teams(id),
    user_id INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    UNIQUE (team_id, user_id)
);
CREATE INDEX invitations_by_user ON team_invites(user_id, expires);

CREATE TABLE team_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL REFERENCES teams(id),
    label TEXT NOT NULL CHECK(length(label) BETWEEN 1 AND 120),
    cents INTEGER NOT NULL CHECK(typeof(cents)='integer' AND cents BETWEEN 1 AND 100000000),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','paid','void')),
    issued_by INTEGER NOT NULL,
    issued_at INTEGER NOT NULL DEFAULT (unixepoch()),
    closed_by INTEGER,
    closed_at INTEGER,
    CHECK((status='open' AND closed_by IS NULL AND closed_at IS NULL)
        OR (status<>'open' AND closed_by IS NOT NULL AND closed_at IS NOT NULL))
);
CREATE INDEX invoices_by_team ON team_invoices(team_id, id);

-- The queue write and its triggering action commit together. Messages carry
-- no invoice descriptions, amounts or private file references.
CREATE TRIGGER team_invited AFTER INSERT ON team_invites BEGIN
    INSERT INTO _vx_jobs(name,payload) VALUES('notify',
        json_object('recipient','teams:'||NEW.user_id,'message','Invitation to team #'||NEW.team_id));
END;
CREATE TRIGGER team_joined AFTER INSERT ON team_members BEGIN
    DELETE FROM team_invites WHERE team_id=NEW.team_id AND user_id=NEW.user_id;
    INSERT INTO _vx_jobs(name,payload)
        SELECT 'notify',json_object('recipient','teams:'||owner_id,
            'message','Account #'||NEW.user_id||' joined team #'||NEW.team_id)
        FROM teams WHERE id=NEW.team_id;
END;
CREATE TRIGGER team_role_changed AFTER UPDATE OF role ON team_members BEGIN
    INSERT INTO _vx_jobs(name,payload) VALUES('notify',
        json_object('recipient','teams:'||NEW.user_id,'message','Your role on team #'||NEW.team_id||' is now '||NEW.role));
END;
CREATE TRIGGER team_removed AFTER DELETE ON team_members BEGIN
    INSERT INTO _vx_jobs(name,payload) VALUES('notify',
        json_object('recipient','teams:'||OLD.user_id,'message','You left team #'||OLD.team_id));
END;
CREATE TRIGGER invoice_issued AFTER INSERT ON team_invoices BEGIN
    INSERT INTO _vx_jobs(name,payload)
        SELECT 'notify',json_object('recipient','teams:'||user_id,
            'message','New invoice #'||NEW.id||' for team #'||NEW.team_id)
        FROM team_roles WHERE team_id=NEW.team_id;
END;
CREATE TRIGGER invoice_closed AFTER UPDATE OF status ON team_invoices BEGIN
    INSERT INTO _vx_jobs(name,payload)
        SELECT 'notify',json_object('recipient','teams:'||user_id,
            'message','Invoice #'||NEW.id||' for team #'||NEW.team_id||' marked '||NEW.status)
        FROM team_roles WHERE team_id=NEW.team_id;
END;
