-- Extension of the H2 registry. Neither the H1 preview nor the G collector uses these tables.
CREATE TABLE h3 (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=1),
    beat INTEGER,
    frozen INTEGER NOT NULL DEFAULT 0 CHECK(frozen IN (0,1)),
    sequence INTEGER NOT NULL DEFAULT 0
) STRICT;
INSERT INTO h3(slot,schema_version) VALUES(1,1);
CREATE TABLE revoked (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL
) STRICT;
CREATE INDEX revocations_by_user ON revoked(uid,seq);

CREATE TABLE sources (
    repo INTEGER PRIMARY KEY,
    storage TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16)))),
    generation INTEGER NOT NULL,
    initialized INTEGER NOT NULL DEFAULT 0 CHECK(initialized IN (0,1)),
    checked INTEGER,
    next_poll INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    totals TEXT CHECK(json_valid(totals)),
    failure TEXT
) STRICT;
CREATE TABLE cooldown (
    installation INTEGER PRIMARY KEY,
    retry_at INTEGER NOT NULL
) STRICT;
CREATE TABLE work (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('full','poll','push')),
    head TEXT,
    created INTEGER NOT NULL,
    due INTEGER NOT NULL,
    turn INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','done','cancelled','failed')),
    lease TEXT,
    until INTEGER,
    CHECK((status='running')=(lease IS NOT NULL)),
    CHECK((status='running')=(until IS NOT NULL))
) STRICT;
CREATE INDEX work_lookup ON work(repo,generation,status,kind);
CREATE INDEX work_due ON work(status,due);
CREATE UNIQUE INDEX run_one_per_repo ON work(repo) WHERE status='running';
CREATE UNIQUE INDEX run_one_full ON work(kind) WHERE status='running' AND kind='full';
CREATE TABLE receipts (
    delivery TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    event TEXT NOT NULL,
    received INTEGER NOT NULL,
    job INTEGER REFERENCES work,
    conflicts INTEGER NOT NULL DEFAULT 0
) STRICT;

-- A registration is a new namespace even if the numeric repository ID is reused.
CREATE TRIGGER collect_registration AFTER INSERT ON repositories BEGIN
    DELETE FROM sources WHERE repo=NEW.repo;
    INSERT INTO sources(repo,generation) VALUES(NEW.repo,NEW.generation);
END;
CREATE TRIGGER fence_generation AFTER UPDATE OF generation ON repositories
WHEN OLD.generation <> NEW.generation BEGIN
    UPDATE work SET status='cancelled',lease=NULL,until=NULL
      WHERE repo=NEW.repo AND status IN ('queued','running','failed');
    UPDATE sources SET generation=NEW.generation,checked=NULL,totals=NULL,version=0,
      failure=NULL,next_poll=0 WHERE repo=NEW.repo;
END;
-- A missed wake-up is harmless. The scheduler picks up every next_poll=0 row.
INSERT INTO sources(repo,generation) SELECT repo,generation FROM repositories;
