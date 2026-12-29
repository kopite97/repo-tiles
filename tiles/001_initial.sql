CREATE TABLE projects (
    repo INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    default_branch TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Seoul',
    sample_day TEXT NOT NULL,
    active_run INTEGER,
    last_success TEXT,
    FOREIGN KEY (repo, active_run) REFERENCES runs(repo, id)
);

CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    repo INTEGER NOT NULL REFERENCES projects,
    status TEXT NOT NULL CHECK(status IN ('running','paused','failed','complete')),
    phase TEXT NOT NULL CHECK(phase IN ('branches','history','verify','done')),
    branch_page INTEGER NOT NULL DEFAULT 1,
    branch_size INTEGER NOT NULL,
    history_size INTEGER NOT NULL,
    pages INTEGER NOT NULL DEFAULT 0,
    history_pages INTEGER NOT NULL DEFAULT 0,
    received INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    started TEXT NOT NULL,
    updated TEXT NOT NULL,
    UNIQUE(repo,id)
);
CREATE UNIQUE INDEX one_open_run ON runs(repo) WHERE status <> 'complete';

-- Each branch list is scoped to a run. Verification also uses a durable cursor.
CREATE TABLE branches (
    repo INTEGER NOT NULL,
    run INTEGER NOT NULL,
    ref TEXT NOT NULL,
    head TEXT NOT NULL,
    verifying INTEGER NOT NULL CHECK(verifying IN (0,1)),
    PRIMARY KEY(repo,run,verifying,ref),
    FOREIGN KEY(repo,run) REFERENCES runs(repo,id)
) WITHOUT ROWID;

CREATE TABLE heads (
    repo INTEGER NOT NULL,
    run INTEGER NOT NULL,
    sha TEXT NOT NULL,
    next_page INTEGER,
    received INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(repo,run,sha),
    FOREIGN KEY(repo,run) REFERENCES runs(repo,id)
) WITHOUT ROWID;

CREATE TABLE commits (
    repo INTEGER NOT NULL,
    sha TEXT NOT NULL CHECK(length(sha)=40),
    author_id INTEGER,
    authored_utc TEXT NOT NULL,
    tree_sha TEXT NOT NULL,
    parent_count INTEGER NOT NULL CHECK(parent_count>=0),
    is_bot INTEGER NOT NULL CHECK(is_bot IN (0,1)),
    first_run INTEGER NOT NULL,
    PRIMARY KEY(repo,sha),
    FOREIGN KEY(repo,first_run) REFERENCES runs(repo,id)
) WITHOUT ROWID;
CREATE INDEX commits_time ON commits(repo,authored_utc,author_id);
CREATE INDEX commits_run ON commits(repo,first_run);

-- The target of an edge may be on a later page. Check closure before publishing.
CREATE TABLE commit_parents (
    repo INTEGER NOT NULL,
    sha TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position>=0),
    parent_sha TEXT NOT NULL,
    PRIMARY KEY(repo,sha,position),
    UNIQUE(repo,sha,parent_sha),
    FOREIGN KEY(repo,sha) REFERENCES commits(repo,sha)
) WITHOUT ROWID;

CREATE TABLE widgets (
    id TEXT PRIMARY KEY NOT NULL,
    repo INTEGER NOT NULL REFERENCES projects,
    status TEXT NOT NULL CHECK(status IN ('draft','active','paused','retired')),
    version INTEGER NOT NULL CHECK(version>0),
    config TEXT NOT NULL CHECK(json_valid(config))
);
CREATE TABLE widget_links (
    key TEXT PRIMARY KEY NOT NULL,
    widget_id TEXT NOT NULL REFERENCES widgets,
    revoked TEXT
);
CREATE UNIQUE INDEX live_link ON widget_links(widget_id) WHERE revoked IS NULL;
