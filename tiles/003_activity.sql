-- The immutable version includes the collection watermark and every user decision.
CREATE TABLE rule_sets (
    repo INTEGER NOT NULL REFERENCES projects,
    version INTEGER NOT NULL,
    run INTEGER NOT NULL,
    timezone TEXT NOT NULL,
    exclusions TEXT NOT NULL CHECK(json_valid(exclusions)),
    status TEXT NOT NULL CHECK(status IN ('building','ready','incomplete','failed')),
    cause TEXT NOT NULL,
    restored_from INTEGER,
    restricted INTEGER NOT NULL CHECK(restricted IN (0,1)),
    created TEXT NOT NULL,
    finished TEXT,
    file_pages INTEGER NOT NULL DEFAULT 0,
    tree_reads INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(repo,version),
    FOREIGN KEY(repo,run) REFERENCES runs(repo,id)
) WITHOUT ROWID;
ALTER TABLE projects ADD COLUMN active_version INTEGER;

-- ID 0 is the unlinked-author bucket. A correction applies only to the selected SHA.
CREATE TABLE authors (
    repo INTEGER NOT NULL,
    version INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    alias TEXT NOT NULL,
    bot TEXT NOT NULL CHECK(bot IN ('auto','human','bot')),
    PRIMARY KEY(repo,version,author_id),
    FOREIGN KEY(repo,version) REFERENCES rule_sets
) WITHOUT ROWID;
CREATE TABLE author_map (
    repo INTEGER NOT NULL,
    version INTEGER NOT NULL,
    sha TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    PRIMARY KEY(repo,version,sha),
    FOREIGN KEY(repo,version,author_id) REFERENCES authors,
    FOREIGN KEY(repo,sha) REFERENCES commits
) WITHOUT ROWID;

CREATE TABLE classifications (
    repo INTEGER NOT NULL,
    version INTEGER NOT NULL,
    sha TEXT NOT NULL,
    day TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    is_merge INTEGER NOT NULL CHECK(is_merge IN (0,1)),
    is_bot INTEGER NOT NULL CHECK(is_bot IN (0,1)),
    verdict TEXT NOT NULL CHECK(verdict IN ('include','empty','excluded','pending')),
    reason TEXT NOT NULL,
    PRIMARY KEY(repo,version,sha),
    FOREIGN KEY(repo,version,author_id) REFERENCES authors,
    FOREIGN KEY(repo,sha) REFERENCES commits
) WITHOUT ROWID;
CREATE INDEX decisions ON classifications(repo,version,verdict,day);
CREATE TABLE daily_activity (
    repo INTEGER NOT NULL,
    version INTEGER NOT NULL,
    day TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    is_merge INTEGER NOT NULL,
    is_bot INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK(amount>0),
    PRIMARY KEY(repo,version,day,author_id,is_merge,is_bot),
    FOREIGN KEY(repo,version,author_id) REFERENCES authors
) WITHOUT ROWID;
CREATE INDEX by_member ON daily_activity(repo,version,author_id,day);

-- An optional synthetic push for exploring edge cases without changing existing fixtures.
ALTER TABLE mock_events RENAME TO old_mock_events;
CREATE TABLE mock_events (
    seq INTEGER PRIMARY KEY,
    repo INTEGER NOT NULL REFERENCES projects,
    action TEXT NOT NULL CHECK(action IN ('push','force','delete','create','bulk','examples'))
);
INSERT INTO mock_events SELECT seq,repo,action FROM old_mock_events;
DROP TABLE old_mock_events;
CREATE INDEX delivery_job ON deliveries(job_id);
