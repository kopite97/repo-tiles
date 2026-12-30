-- This is an extension of the H3 registry. A fresh registration gets a new storage ID.
CREATE TABLE h4 (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    version INTEGER NOT NULL CHECK(version=1)
) STRICT;
INSERT INTO h4 VALUES(1,1);

CREATE TABLE widget_defaults (
    storage TEXT PRIMARY KEY,
    style TEXT NOT NULL CHECK(json_valid(style))
) STRICT;
CREATE TABLE widgets (
    id TEXT PRIMARY KEY,
    repo INTEGER NOT NULL,
    storage TEXT NOT NULL,
    generation INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    draft TEXT NOT NULL CHECK(json_valid(draft)),
    published INTEGER,
    paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1)),
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    CHECK(NOT archived OR published IS NULL),
    CHECK(NOT paused OR published IS NOT NULL),
    FOREIGN KEY(id,published) REFERENCES publications(widget,revision)
) STRICT;
CREATE INDEX by_registration ON widgets(storage,repo);

CREATE TABLE publications (
    widget TEXT NOT NULL REFERENCES widgets(id),
    revision INTEGER NOT NULL,
    created INTEGER NOT NULL,
    document TEXT NOT NULL CHECK(json_valid(document)),
    PRIMARY KEY(widget,revision)
) STRICT;
CREATE TRIGGER fixed_publication BEFORE UPDATE ON publications
BEGIN SELECT RAISE(ABORT,'immutable publication'); END;
CREATE TRIGGER retain_publication BEFORE DELETE ON publications
BEGIN SELECT RAISE(ABORT,'immutable publication'); END;

CREATE TABLE addresses (
    key TEXT PRIMARY KEY CHECK(length(key)=32),
    widget TEXT NOT NULL REFERENCES widgets(id),
    retired INTEGER NOT NULL DEFAULT 0 CHECK(retired IN (0,1))
) STRICT;
CREATE UNIQUE INDEX one_address ON addresses(widget) WHERE retired=0;
CREATE TRIGGER retired_forever BEFORE UPDATE ON addresses
WHEN OLD.retired OR NEW.key<>OLD.key OR NEW.widget<>OLD.widget
BEGIN SELECT RAISE(ABORT,'immutable address'); END;
CREATE TRIGGER retain_address BEFORE DELETE ON addresses
BEGIN SELECT RAISE(ABORT,'retain address'); END;
CREATE TABLE widget_requests (
    uid INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY(uid,request_id)
) STRICT;

-- Closing a connection and retiring all its addresses must commit together.
CREATE TRIGGER stop_publication AFTER UPDATE OF status ON repositories
WHEN NEW.status IN ('held','disconnected') AND NEW.status<>OLD.status BEGIN
    UPDATE widgets SET paused=1,version=version+1
        WHERE repo=NEW.repo AND published IS NOT NULL AND paused=0;
    UPDATE addresses SET retired=1 WHERE NEW.status='disconnected' AND retired=0
        AND widget IN (SELECT id FROM widgets WHERE repo=NEW.repo);
    UPDATE widgets SET archived=1,paused=0,published=NULL,version=version+1
        WHERE NEW.status='disconnected' AND repo=NEW.repo AND archived=0;
END;
