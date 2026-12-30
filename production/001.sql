-- A production DB belongs to exactly one approved installation.
CREATE TABLE state (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    identity TEXT NOT NULL,
    repo INTEGER NOT NULL UNIQUE,
    installation INTEGER NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Seoul' CHECK(timezone='Asia/Seoul'),
    version INTEGER NOT NULL DEFAULT 0,
    reachable INTEGER NOT NULL DEFAULT 0 CHECK(reachable>=0),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1)),
    checked INTEGER,
    authorized INTEGER,
    next_poll INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    beat INTEGER,
    probe INTEGER,
    backed_up INTEGER
) STRICT;

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('push','poll','full')),
    head TEXT,
    created INTEGER NOT NULL,
    due INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','failed','done','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    lease TEXT,
    until INTEGER,
    added INTEGER,
    finished INTEGER,
    CHECK((status='running')=(lease IS NOT NULL)),
    CHECK((status='running')=(until IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX one_running ON jobs(status) WHERE status='running';
CREATE INDEX by_status ON jobs(status,due);

CREATE TABLE deliveries (
    delivery TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    event TEXT NOT NULL,
    received INTEGER NOT NULL,
    job INTEGER REFERENCES jobs
) STRICT;

-- Only persisted cursors and sanitized metadata may survive an interrupted read.
CREATE TABLE tips (
    job INTEGER NOT NULL REFERENCES jobs,
    head TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 100 CHECK(size IN (100,97)),
    page INTEGER,
    PRIMARY KEY(job,head)
) WITHOUT ROWID, STRICT;
CREATE TABLE seen (
    job INTEGER NOT NULL,
    head TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha TEXT NOT NULL,
    PRIMARY KEY(job,head,size,sha),
    FOREIGN KEY(job,head) REFERENCES tips ON DELETE CASCADE
) WITHOUT ROWID, STRICT;
CREATE TABLE stage (
    job INTEGER NOT NULL REFERENCES jobs,
    sha TEXT NOT NULL,
    author INTEGER,
    authored TEXT NOT NULL,
    tree TEXT NOT NULL,
    parents TEXT NOT NULL CHECK(json_valid(parents)),
    bot INTEGER NOT NULL CHECK(bot IN (0,1)),
    PRIMARY KEY(job,sha)
) WITHOUT ROWID, STRICT;

CREATE TABLE commits (
    repo INTEGER NOT NULL REFERENCES state(repo),
    sha TEXT NOT NULL CHECK(length(sha)=40),
    author INTEGER CHECK(author>0),
    authored TEXT NOT NULL,
    tree TEXT NOT NULL,
    parents TEXT NOT NULL CHECK(json_valid(parents)),
    bot INTEGER NOT NULL CHECK(bot IN (0,1)),
    day TEXT NOT NULL,
    included INTEGER NOT NULL CHECK(included IN (0,1)),
    PRIMARY KEY(repo,sha)
) WITHOUT ROWID, STRICT;
CREATE TABLE branches (
    ref TEXT PRIMARY KEY CHECK(length(ref)=64),
    head TEXT NOT NULL
) STRICT;
CREATE TABLE daily (
    day TEXT NOT NULL,
    author INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK(amount>0),
    PRIMARY KEY(day,author)
) WITHOUT ROWID, STRICT;
CREATE TABLE alerts (
    kind TEXT PRIMARY KEY,
    last_seen INTEGER NOT NULL,
    occurrences INTEGER NOT NULL
) STRICT;
CREATE TABLE outstanding (
    id INTEGER PRIMARY KEY,
    expires INTEGER NOT NULL
) STRICT;
PRAGMA application_id=1381257265;
PRAGMA user_version=1;
