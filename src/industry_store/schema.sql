PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, title TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES sources, started TEXT NOT NULL,
 state TEXT NOT NULL, phase TEXT NOT NULL, finished TEXT, error TEXT,
 selection TEXT NOT NULL, received INTEGER DEFAULT 0, selected INTEGER DEFAULT 0,
 added INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS versions(
 id INTEGER PRIMARY KEY, source TEXT NOT NULL REFERENCES sources, key TEXT NOT NULL,
 digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(source,key,digest));
CREATE TABLE IF NOT EXISTS observations(
 run TEXT NOT NULL REFERENCES runs, version INTEGER NOT NULL REFERENCES versions,
 observed TEXT NOT NULL, evidence TEXT NOT NULL, locator TEXT NOT NULL,
 hash TEXT NOT NULL, PRIMARY KEY(run,version));
CREATE TABLE IF NOT EXISTS observation_lines(
 run TEXT NOT NULL, version INTEGER NOT NULL, line INTEGER NOT NULL CHECK(line > 0),
 PRIMARY KEY(run,version),
 FOREIGN KEY(run,version) REFERENCES observations(run,version));
CREATE TABLE IF NOT EXISTS current_records(
 source TEXT NOT NULL, key TEXT NOT NULL, version INTEGER NOT NULL REFERENCES versions,
 run TEXT NOT NULL REFERENCES runs, observed TEXT NOT NULL,
 PRIMARY KEY(source,key));
CREATE TABLE IF NOT EXISTS observation_files(
 run TEXT NOT NULL, version INTEGER NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL,
 PRIMARY KEY(run,version,path),
 FOREIGN KEY(run,version) REFERENCES observations(run,version));

CREATE TABLE IF NOT EXISTS load_batches(
 id TEXT PRIMARY KEY, action TEXT NOT NULL, started TEXT NOT NULL,
 state TEXT NOT NULL, items TEXT NOT NULL);
