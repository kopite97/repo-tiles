-- Only installed on a fresh v2 registry. Policy and consent must agree.
CREATE TABLE h6_launch(
    slot INTEGER PRIMARY KEY CHECK(slot=1), document TEXT NOT NULL CHECK(json_valid(document)),
    halted INTEGER NOT NULL DEFAULT 0 CHECK(halted IN (0,1))
) STRICT;
CREATE TABLE h6_revisions(
    revision INTEGER PRIMARY KEY, binding TEXT UNIQUE NOT NULL
) STRICT;
CREATE VIEW h6_live AS SELECT document FROM h6_launch
    WHERE halted=0 AND unixepoch()<json_extract(document,'$.until') AND (SELECT frozen FROM h3)=0;
CREATE VIEW h6_selection AS
    SELECT value->>0 AS uid,value->>1 AS owner,value->>2 AS installation,value->>3 AS repo
    FROM h6_live,json_each(document,'$.scope');

CREATE TABLE h6_history(
    repo INTEGER PRIMARY KEY REFERENCES connection_consent(repo) ON DELETE CASCADE,
    owner INTEGER NOT NULL, installation INTEGER NOT NULL,
    uid INTEGER NOT NULL REFERENCES accounts(uid), consented INTEGER NOT NULL,
    storage TEXT NOT NULL, evidence INTEGER NOT NULL REFERENCES audit(id)
) STRICT;
CREATE TABLE h6_invitations(
    uid INTEGER PRIMARY KEY CHECK(uid>0), login TEXT NOT NULL, granted INTEGER NOT NULL,
    issuer INTEGER NOT NULL CHECK(issuer<>uid)
) STRICT;
CREATE TABLE h6_publications(
    widget TEXT PRIMARY KEY, revision INTEGER NOT NULL, uid INTEGER NOT NULL, days INTEGER NOT NULL
) STRICT;
CREATE VIEW h6_admitted AS
    SELECT value AS uid FROM h6_live,json_each(document,'$.operators')
    WHERE json_extract(document,'$.login')='invited'
    UNION SELECT i.uid FROM h6_invitations i,h6_live
    WHERE json_extract(document,'$.login')='invited' AND i.issuer=json_extract(document,'$.operators[0]');
CREATE VIEW h6_collectible AS
    SELECT r.owner,r.installation,r.repo,r.generation
    FROM repositories r JOIN sources s USING(repo,generation)
    JOIN connection_consent c USING(repo,owner,installation)
    JOIN h6_history h USING(repo,owner,installation,storage)
    JOIN audit a ON a.id=h.evidence AND a.actor=h.uid AND a.repo=r.repo AND a.occurred=h.consented
      AND a.action='history' AND a.result=200
    JOIN h6_live l
    WHERE r.status='registered' AND json_extract(l.document,'$.history')
      AND (json_extract(l.document,'$.login')<>'invited' OR
           (r.kind='User' AND c.uid=r.owner AND h.uid=r.owner AND r.owner IN (SELECT uid FROM h6_admitted)
            AND EXISTS (SELECT 1 FROM memberships WHERE repo=r.repo AND uid=r.owner AND role='admin')))
      AND EXISTS (SELECT 1 FROM audit WHERE actor=c.uid AND repo=c.repo AND occurred=c.consented
                  AND action='consent' AND result=200)
      AND NOT EXISTS (SELECT 1 FROM protected_repos WHERE repo=r.repo)
      AND EXISTS (SELECT 1 FROM memberships m WHERE m.repo=r.repo AND m.role='admin'
          AND (json_extract(l.document,'$.general') OR EXISTS (
            SELECT 1 FROM h6_selection t WHERE t.uid=m.uid AND t.owner=r.owner
            AND t.installation=r.installation AND t.repo=m.repo)))
      AND (json_extract(l.document,'$.general') OR EXISTS
        (SELECT 1 FROM h6_selection x WHERE x.uid=h.uid AND x.owner=r.owner
         AND x.installation=r.installation AND x.repo=r.repo));

CREATE TRIGGER h6_accounts BEFORE INSERT ON accounts WHEN NOT EXISTS (
    SELECT 1 FROM h6_live WHERE json_extract(document,'$.login')='public' OR NEW.uid IN (SELECT uid FROM h6_admitted)
    OR (json_extract(document,'$.login')='operators' AND NEW.uid IN
        (SELECT value FROM json_each(document,'$.operators'))))
    BEGIN SELECT RAISE(ABORT,'signup closed'); END;
CREATE TRIGGER h6_connect BEFORE INSERT ON connection_consent WHEN NOT EXISTS (
    SELECT 1 FROM h6_live WHERE json_extract(document,'$.register') AND
    (json_extract(document,'$.login')<>'invited' OR
     (NEW.owner=NEW.uid AND NEW.uid IN (SELECT uid FROM h6_admitted))) AND
    (json_extract(document,'$.general') OR EXISTS (SELECT 1 FROM h6_selection WHERE uid=NEW.uid
        AND owner=NEW.owner AND installation=NEW.installation AND repo=NEW.repo)))
    BEGIN SELECT RAISE(ABORT,'registration closed'); END;
CREATE TRIGGER h6_no_consent_edit BEFORE UPDATE ON connection_consent
    BEGIN SELECT RAISE(ABORT,'renew consent explicitly'); END;
CREATE TRIGGER h6_no_history_edit BEFORE UPDATE ON h6_history
    BEGIN SELECT RAISE(ABORT,'renew history explicitly'); END;
CREATE TRIGGER h6_collect BEFORE INSERT ON work WHEN
    NOT EXISTS (SELECT 1 FROM h6_collectible WHERE repo=NEW.repo AND generation=NEW.generation)
    OR (SELECT count(*) FROM work WHERE status IN ('queued','running','failed'))>=128
    BEGIN SELECT RAISE(ABORT,'collection unavailable'); END;
CREATE TRIGGER h6_cancel_history AFTER DELETE ON h6_history BEGIN
    UPDATE work SET status='cancelled',lease=NULL,until=NULL WHERE repo=OLD.repo
        AND status IN ('queued','running','failed');
    DELETE FROM h6_proofs WHERE repo=OLD.repo;
    UPDATE widgets SET paused=1,version=version+1
        WHERE repo=OLD.repo AND published IS NOT NULL AND paused=0;
END;
