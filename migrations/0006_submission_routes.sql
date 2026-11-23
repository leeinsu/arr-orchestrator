DROP INDEX submission_jobs_eligible_idx;

ALTER TABLE submission_jobs RENAME TO submission_jobs_managed;

CREATE TABLE submission_jobs (
    request_id TEXT PRIMARY KEY,
    route TEXT NOT NULL CHECK (route IN ('managed', 'direct', 'fallback')),
    state TEXT NOT NULL CHECK (
        state IN (
            'READY', 'LEASED', 'SUBMITTING', 'SUBMITTED',
            'RETRY_WAIT', 'SUBMISSION_UNKNOWN', 'FAILED', 'CANCELLED'
        )
    ),
    stage TEXT NOT NULL CHECK (stage IN ('ENSURE_CONTENT', 'PUSH_RELEASE')),
    instance_id TEXT REFERENCES arr_instances(instance_id) ON DELETE RESTRICT,
    candidate_title TEXT NOT NULL CHECK (length(candidate_title) > 0),
    release_fingerprint TEXT NOT NULL CHECK (length(release_fingerprint) > 0),
    payload_encrypted TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    parent_request_id TEXT REFERENCES submission_jobs(request_id) ON DELETE RESTRICT,
    external_reference TEXT,
    last_error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (route = 'managed' AND instance_id IS NOT NULL)
        OR (route IN ('direct', 'fallback') AND instance_id IS NULL)
    ),
    CHECK (
        (lease_owner IS NULL AND lease_expires_at IS NULL)
        OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)
    )
);

INSERT INTO submission_jobs
SELECT * FROM submission_jobs_managed;

UPDATE submission_jobs_managed SET parent_request_id = NULL;

DROP TABLE submission_jobs_managed;

CREATE INDEX submission_jobs_eligible_idx
ON submission_jobs(state, next_attempt_at, created_at, request_id);
