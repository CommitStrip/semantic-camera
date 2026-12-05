"""Build a genuine pre-v11 structure, preserving seeded test records."""


def downgrade_fixture(conn):
    conn.execute('PRAGMA foreign_keys=OFF')
    for table in ('event_evidence', 'recording_refs', 'runs'):
        conn.execute('DROP TABLE IF EXISTS ' + table)
    conn.execute('''CREATE TABLE old_observations (
        observation_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL,
        run_id TEXT NOT NULL, frame_id TEXT, observed_at REAL NOT NULL,
        time_kind TEXT NOT NULL, kind TEXT NOT NULL, object_ref TEXT,
        sub INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL,
        evidence_refs TEXT NOT NULL DEFAULT '[]', received_at REAL NOT NULL,
        CHECK(time_kind IN ('host_receive', 'source_capture')))''')
    columns = ','.join(row[1] for row in conn.execute('PRAGMA table_info(old_observations)'))
    conn.execute('INSERT INTO old_observations SELECT ' + columns + ' FROM observations')
    conn.execute('DROP TABLE observations')
    conn.execute('ALTER TABLE old_observations RENAME TO observations')
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0]
    sql = sql.replace('CREATE TABLE events', 'CREATE TABLE old_events')
    sql = sql.replace('  pinned         INTEGER NOT NULL DEFAULT 0,', '')
    sql = sql.replace('  CHECK (pinned IN (0, 1)),', '')
    conn.execute(sql)
    columns = ','.join(row[1] for row in conn.execute('PRAGMA table_info(old_events)'))
    conn.execute('INSERT INTO old_events SELECT ' + columns + ' FROM events')
    conn.execute('DROP TABLE events')
    conn.execute('ALTER TABLE old_events RENAME TO events')
    conn.commit()
