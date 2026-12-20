"""The on-disk schema for the task store.

DDL lives here as data so both fresh creation and integrity validation read the
same definition: validation checks that every table below exists, which is only
meaningful if there is one list.
"""
from __future__ import annotations

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY,
        goal TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        event_count INTEGER NOT NULL DEFAULT 0,
        last_event_seq INTEGER NOT NULL DEFAULT -1,
        pending_requests TEXT NOT NULL DEFAULT '[]',
        answered_requests TEXT NOT NULL DEFAULT '[]',
        pending_inputs TEXT NOT NULL DEFAULT '{}',
        action_count INTEGER NOT NULL DEFAULT 0,
        screenshot_count INTEGER NOT NULL DEFAULT 0,
        recovered_at REAL
    )
    """,
    """
    CREATE TABLE transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        from_state TEXT NOT NULL,
        to_state TEXT NOT NULL,
        event TEXT NOT NULL,
        reason_code TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )
    """,
    "CREATE INDEX idx_transitions_task ON transitions(task_id, id)",
    """
    CREATE TABLE events (
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        ts REAL NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (task_id, seq)
    )
    """,
    "CREATE UNIQUE INDEX idx_events_event_id ON events(task_id, event_id)",
    """
    CREATE TABLE approvals (
        approval_id TEXT PRIMARY KEY,
        task_id TEXT,
        action_hash TEXT NOT NULL,
        risk TEXT NOT NULL DEFAULT '',
        decision TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        consumed_at REAL,
        nonce TEXT NOT NULL DEFAULT '',
        signature TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'human',
        result_json TEXT
    )
    """,
    "CREATE INDEX idx_approvals_task ON approvals(task_id)",
    """
    CREATE TABLE approval_decisions (
        decision_id TEXT PRIMARY KEY,
        approval_id TEXT NOT NULL,
        task_id TEXT,
        action_hash TEXT NOT NULL,
        decision TEXT NOT NULL,
        actor TEXT NOT NULL,
        ts REAL NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        result_json TEXT
    )
    """,
    "CREATE INDEX idx_approval_decisions_approval ON approval_decisions(approval_id)",
)

REQUIRED_TABLES = frozenset({
    "meta", "tasks", "transitions", "events", "approvals", "approval_decisions",
})

# Columns read back by the task record mapper; kept next to the DDL so a schema
# change that forgets the mapper is visible in one file.
TASK_INSERT_SQL = """
    INSERT INTO tasks (
        task_id, goal, state, created_at, updated_at, event_count,
        last_event_seq, pending_requests, answered_requests,
        pending_inputs, action_count, screenshot_count, recovered_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

TASK_UPSERT_SQL = TASK_INSERT_SQL + """
    ON CONFLICT(task_id) DO UPDATE SET
        goal = excluded.goal,
        state = excluded.state,
        updated_at = excluded.updated_at,
        event_count = MAX(tasks.event_count, excluded.event_count),
        last_event_seq = MAX(tasks.last_event_seq, excluded.last_event_seq),
        pending_requests = excluded.pending_requests,
        answered_requests = excluded.answered_requests,
        pending_inputs = excluded.pending_inputs,
        action_count = MAX(tasks.action_count, excluded.action_count),
        screenshot_count = MAX(tasks.screenshot_count, excluded.screenshot_count),
        recovered_at = COALESCE(excluded.recovered_at, tasks.recovered_at)
"""
