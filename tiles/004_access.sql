-- Mock identities are separate from commit authors. A catalog entry can be
-- administered before its first collection creates a projects row.
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    code_digest BLOB NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
);
CREATE TABLE memberships (
    repo INTEGER NOT NULL,
    account INTEGER NOT NULL REFERENCES accounts,
    role TEXT NOT NULL CHECK(role IN ('admin','viewer')),
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(repo,account)
) WITHOUT ROWID;
CREATE TABLE sessions (
    digest BLOB PRIMARY KEY NOT NULL,
    account INTEGER NOT NULL REFERENCES accounts,
    started INTEGER NOT NULL,
    seen INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    revoked INTEGER
) WITHOUT ROWID;
CREATE INDEX account_sessions ON sessions(account,expires);
CREATE TABLE filter_namespace (
    id INTEGER PRIMARY KEY CHECK(id=1),
    secret BLOB NOT NULL
);
INSERT INTO filter_namespace VALUES(1,randomblob(32));
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    occurred TEXT NOT NULL,
    actor INTEGER REFERENCES accounts,
    repo INTEGER,
    action TEXT NOT NULL,
    target TEXT,
    result INTEGER NOT NULL
);
CREATE INDEX project_audit ON audit_log(repo,id DESC);
CREATE TRIGGER audit_immutable BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT,'Read-only audit entry');
END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT,'Read-only audit entry');
END;
CREATE TABLE request_limits (
    bucket TEXT NOT NULL,
    subject TEXT NOT NULL,
    window INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY(bucket,subject)
) WITHOUT ROWID;
