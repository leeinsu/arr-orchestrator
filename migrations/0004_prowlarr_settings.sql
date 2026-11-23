CREATE TABLE prowlarr_settings (
    settings_id INTEGER PRIMARY KEY CHECK (settings_id = 1),
    base_url TEXT NOT NULL,
    api_key_encrypted TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
