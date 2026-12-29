PRAGMA application_id=0x454e4333;
PRAGMA user_version=2;
CREATE TABLE IF NOT EXISTS head(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY CHECK(id=1),base INTEGER NOT NULL,body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records(
 epoch TEXT, bucket TEXT, store TEXT, key TEXT, pos INTEGER, value TEXT CHECK(json_valid(value)),
 PRIMARY KEY(epoch,store,key), UNIQUE(epoch,store,pos)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_bucket ON records(epoch,bucket,store,pos);
CREATE TABLE IF NOT EXISTS undo(id INTEGER PRIMARY KEY CHECK(id=1),epoch TEXT NOT NULL,expires REAL NOT NULL,action TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
 epoch TEXT, key TEXT, pos INTEGER, priority INTEGER, host TEXT, ready REAL, backend INTEGER,
 cost REAL, stamp REAL, front INTEGER, size REAL, series TEXT, season INTEGER, episode REAL,
 cont INTEGER, streak INTEGER, scopes TEXT, PRIMARY KEY(epoch,key), UNIQUE(epoch,pos)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_host ON jobs(epoch,host,pos);
CREATE INDEX IF NOT EXISTS by_ready ON jobs(epoch,backend,ready,pos);
CREATE INDEX IF NOT EXISTS by_priority ON jobs(epoch,priority DESC,front DESC,cost,pos);
CREATE TABLE IF NOT EXISTS cooldown(epoch TEXT, scope TEXT, until REAL, PRIMARY KEY(epoch,scope)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_shortest ON jobs(epoch,priority DESC,front DESC,CASE WHEN front THEN 0 ELSE cost END,pos,backend,ready);
CREATE INDEX IF NOT EXISTS by_age ON jobs(epoch,priority DESC,backend,ready,stamp,front,cost,pos);
CREATE INDEX IF NOT EXISTS missing_age ON jobs(epoch) WHERE stamp=0;
