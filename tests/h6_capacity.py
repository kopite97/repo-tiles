"""Read through stdin only by the disposable, offline H5 ops container."""

from pathlib import Path
from time import time
from cryptography.fernet import Fernet
from h2 import registry
from h2.github import Repo, Installation, Problem
from h3 import worker, recovery
from h5 import config, ops

if __name__ != "__main__" or __file__ != "<stdin>" or not Path("/.dockerenv").exists():
    raise SystemExit("Run with h5_release.py drill in the isolated ops container")

root = Path('/tmp')
control, data = root/'control.sqlite3', root/'data'
now = int(time())
launch = config.Launch(1, now+600, login='public', general=True, discover=True, register=True)
cfg = config.Settings('a'*32, 5001, 'synthetic', 'client', frozenset(), frozenset({999}),
                      'admin.example.invalid', 'view.example.invalid', 'hook.example.invalid',
                      None, False, (), True, launch)
ops.initialize(control, cfg)
for n in range(11):
    uid = n+100
    registry.account(control, now, uid, 'u'+str(uid), cfg)
    inst = Installation(n+1000, uid, 'u'+str(uid), 'User')
    repo = Repo(n+1, inst, 'trial', 'private', True)
    try:
        registry.register(control, now, uid, repo, '{}', consent=True, app=cfg)
        assert n < 10
    except Problem as failure:
        assert n == 10 and failure.status == 429
assert ops.status(control, cfg)['repositories'] == 10
def fill(db, target):
    db.execute('CREATE TABLE padding(b BLOB)')
    while registry.size(db) < target - 128*1024:
        db.execute('INSERT INTO padding VALUES(zeroblob(65536))')
    return registry.size(db)
with registry.write(control) as db:
    job = dict(db.execute('SELECT * FROM sources JOIN repositories USING(repo) WHERE repo=1').fetchone())
    size = fill(db, registry.CONTROL_LIMIT)
with worker.source(data, job, create=True) as child:
    worker.budget(data, worker.location(data, job['storage']), child)
    size += fill(child, registry.HISTORY_LIMIT)
assert 95*registry.MIB < size <= 96*registry.MIB
archive, ledger = root/'trial', root/'ledger'
key, second = Fernet.generate_key(), Fernet.generate_key()
recovery.backup(control, data, archive, key)
ops.checkpoint(control, cfg, ledger, second)
result = ops.audit(control, cfg, archive, ledger, root/'restore', key, second)
assert result['frozen'] and result['admins'] == result['active_addresses'] == 0
print('10 allowed, 11th refused; SQLite bytes',size,'encrypted bytes',archive.stat().st_size,'frozen with zero grants')
