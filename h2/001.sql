-- H2 registry. Separate application id and layout from H1, ingestion and widget storage.
CREATE TABLE registry (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    app_id INTEGER NOT NULL,
    origin TEXT NOT NULL,
    client_id TEXT NOT NULL
) STRICT;

CREATE TABLE accounts (
    uid INTEGER PRIMARY KEY,
    login TEXT NOT NULL
) STRICT;

CREATE TABLE repositories (
    repo INTEGER PRIMARY KEY,
    installation INTEGER NOT NULL,
    owner INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('Organization','User')),
    full_name TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK(visibility IN ('private','public')),
    status TEXT NOT NULL CHECK(status IN ('registered','held','disconnected')),
    generation INTEGER NOT NULL CHECK(generation>0),
    version INTEGER NOT NULL CHECK(version>0),
    defaults TEXT NOT NULL CHECK(json_valid(defaults))
) STRICT;

CREATE TABLE memberships (
    repo INTEGER NOT NULL REFERENCES repositories(repo),
    uid INTEGER NOT NULL REFERENCES accounts(uid),
    role TEXT NOT NULL CHECK(role IN ('admin','suspended','invited')),
    invited_by INTEGER REFERENCES accounts(uid),
    expires INTEGER,
    PRIMARY KEY(repo,uid),
    CHECK((role='invited')=(expires IS NOT NULL)),
    CHECK((role='invited')=(invited_by IS NOT NULL))
) STRICT;
CREATE INDEX memberships_by_account ON memberships(uid);

CREATE TABLE audit (
    id INTEGER PRIMARY KEY,
    occurred INTEGER NOT NULL,
    actor INTEGER,
    action TEXT NOT NULL,
    repo INTEGER,
    subject INTEGER,
    version INTEGER,
    result INTEGER NOT NULL
) STRICT;
CREATE INDEX audit_by_repo ON audit(repo,id DESC);
CREATE TRIGGER no_audit_edits BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER no_audit_deletes BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'append only'); END;

PRAGMA application_id=1381257778;
PRAGMA user_version=1;
