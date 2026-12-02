from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


SCHEMA = '''
CREATE TABLE IF NOT EXISTS decisions (
    epoch INTEGER NOT NULL,
    run TEXT NOT NULL,
    signature TEXT NOT NULL,
    at INTEGER NOT NULL,
    route TEXT NOT NULL,
    response TEXT NOT NULL,
    condition TEXT NOT NULL DEFAULT '',
    chain TEXT NOT NULL DEFAULT '',
    chain_seq INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (epoch, run)
);
CREATE TABLE IF NOT EXISTS outcomes (
    event TEXT PRIMARY KEY,
    epoch INTEGER NOT NULL,
    run TEXT NOT NULL,
    at INTEGER NOT NULL,
    failed INTEGER NOT NULL CHECK (failed IN (0,1)),
    route TEXT NOT NULL,
    UNIQUE (epoch, run),
    FOREIGN KEY (epoch, run) REFERENCES decisions (epoch, run)
);
CREATE INDEX IF NOT EXISTS by_observation ON outcomes (epoch, at, route);
CREATE INDEX IF NOT EXISTS by_condition ON decisions (epoch, route, condition, at);
CREATE INDEX IF NOT EXISTS by_chain ON decisions (epoch, chain);
'''

# Columns added after the initial snapshot; databases created by older builds
# are upgraded in place so a restart never loses the receipt/chain history.
MIGRATION_COLUMNS = (
    ('condition', "TEXT NOT NULL DEFAULT ''"),
    ('chain', "TEXT NOT NULL DEFAULT ''"),
    ('chain_seq', 'INTEGER NOT NULL DEFAULT 1'),
)


def migrate(conn):
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()
    if table is None:
        # Fresh database: SCHEMA below creates the table with every column.
        return
    existing = {row['name'] for row in conn.execute('PRAGMA table_info(decisions)')}
    for name, declaration in MIGRATION_COLUMNS:
        if name not in existing:
            conn.execute(f'ALTER TABLE decisions ADD COLUMN {name} {declaration}')


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.open() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            migrate(conn)
            conn.executescript(SCHEMA)

    @contextmanager
    def open(self, *, writer=False):
        with closing(sqlite3.connect(self.path, timeout=6, isolation_level=None)) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.row_factory = sqlite3.Row
            if writer:
                conn.execute('BEGIN IMMEDIATE')
            with conn:
                yield conn


def decision(conn, epoch, run):
    return conn.execute('SELECT * FROM decisions WHERE epoch=? AND run=?', (epoch, run)).fetchone()
