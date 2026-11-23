# Use a durable SQLite submission queue

ARR Orchestrator stores confirmed download submissions in a durable SQLite queue.
A single internal worker processes the queue.
The deployment does not require Redis, Celery, or another queue service.

Search, content matching, and user confirmation remain outside the submission queue.
The system queues a request only after the administrator confirms its route and options.

Each request has a stable request identifier and release fingerprint.
These values prevent duplicate processing from repeated user actions.

The browser receives an opaque candidate identifier and safe display fields.
Unconfirmed release payloads remain in a short-lived server memory cache.
An expired candidate requires a new search.

The system encrypts sensitive submission fields before queue persistence.
It retains them while a request is active or has an unknown submission result.
It removes download URLs and magnet URLs after submission, cancellation, or definitive failure.
It retains only the display snapshot, fingerprint, state, and audit fields.

The worker can retry failures that occur before external submission.
It does not retry an external submission after an indeterminate response.
It records this result as `SUBMISSION_UNKNOWN`.

The system reconciles `SUBMISSION_UNKNOWN` through the submission owner's queue and history.
It marks the request as submitted when it finds the release fingerprint.
It does not infer failure when the fingerprint is absent.
The administrator can mark it submitted, confirm resubmission risk, or cancel the request.
ARR Orchestrator does not query a download client directly.

The queue survives application restarts.
A time-limited lease prevents concurrent processing of one job.
The single-worker design matches the single-administrator deployment model.
