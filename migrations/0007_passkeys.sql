ALTER TABLE administrators ADD COLUMN passkey_user_id TEXT;

CREATE TABLE passkey_credentials (
    credential_id TEXT PRIMARY KEY,
    administrator_id INTEGER NOT NULL DEFAULT 1 REFERENCES administrators(administrator_id) ON DELETE CASCADE,
    public_key_b64 TEXT NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0 CHECK (sign_count >= 0),
    credential_device_type TEXT NOT NULL CHECK (credential_device_type IN ('singleDevice', 'multiDevice')),
    credential_backed_up INTEGER NOT NULL DEFAULT 0 CHECK (credential_backed_up IN (0, 1)),
    aaguid TEXT NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000',
    name TEXT NOT NULL CHECK (length(name) > 0),
    transports_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
