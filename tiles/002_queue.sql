-- Local mock installations are scoped to a single repository.
ALTER TABLE projects ADD COLUMN installation_id INTEGER NOT NULL DEFAULT 0;
ALTER TABLE projects ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1));
ALTER TABLE projects ADD COLUMN next_poll INTEGER NOT NULL DEFAULT 0;
ALTER TABLE projects ADD COLUMN last_check INTEGER;
ALTER TABLE projects ADD COLUMN limited_until INTEGER NOT NULL DEFAULT 0;
UPDATE projects SET installation_id=8000+repo,next_poll=unixepoch()+900;

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    repo INTEGER NOT NULL REFERENCES projects,
    kind TEXT NOT NULL CHECK(kind IN ('push','manual','poll')),
    ref TEXT NOT NULL DEFAULT '',
    head TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('queued','running','retry','failed','done','cancelled')),
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    next_run INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until INTEGER,
    owner TEXT,
    pages INTEGER NOT NULL DEFAULT 0,
    received INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0,
    mock_fault TEXT CHECK(mock_fault IN ('rate','outage')),
    error TEXT,
    CHECK((status='running') = (owner IS NOT NULL)),
    CHECK((status='running') = (lease_until IS NOT NULL))
);
CREATE UNIQUE INDEX active_target ON jobs(repo,ref,head)
    WHERE status IN ('queued','running','retry');
CREATE UNIQUE INDEX one_worker ON jobs(repo) WHERE status='running';
CREATE INDEX job_ready ON jobs(status,next_run);
CREATE INDEX project_jobs ON jobs(repo,id DESC);

CREATE TABLE deliveries (
    delivery_id TEXT PRIMARY KEY NOT NULL,
    repo INTEGER NOT NULL REFERENCES projects,
    received INTEGER NOT NULL,
    event TEXT NOT NULL,
    action TEXT NOT NULL,
    job_id INTEGER REFERENCES jobs
);

-- Keep pre-publication pages separate from full import runs and reader snapshots.
CREATE TABLE job_targets (
    job_id INTEGER NOT NULL REFERENCES jobs,
    sha TEXT NOT NULL,
    next_page INTEGER,
    received INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(job_id,sha)
);
CREATE TABLE job_stage (
    job_id INTEGER NOT NULL REFERENCES jobs,
    sha TEXT NOT NULL,
    author_id INTEGER,
    authored_utc TEXT NOT NULL,
    tree_sha TEXT NOT NULL,
    parents TEXT NOT NULL CHECK(json_valid(parents)),
    is_bot INTEGER NOT NULL,
    PRIMARY KEY(job_id,sha)
) WITHOUT ROWID;

-- Deterministic mock upstream. Only a sequence of synthetic actions is persisted.
CREATE TABLE mock_events (
    seq INTEGER PRIMARY KEY,
    repo INTEGER NOT NULL REFERENCES projects,
    action TEXT NOT NULL CHECK(action IN ('push','force','delete','create','bulk'))
);
