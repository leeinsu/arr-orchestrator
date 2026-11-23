CREATE TABLE administrators (
    administrator_id INTEGER PRIMARY KEY CHECK (administrator_id = 1),
    password_hash TEXT NOT NULL,
    auth_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE auth_audit_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL CHECK (
        event_type IN ('LOGIN_SUCCEEDED', 'LOGIN_FAILED')
    ),
    client_address TEXT NOT NULL,
    created_at TEXT NOT NULL
);
