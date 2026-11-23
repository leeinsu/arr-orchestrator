# Use an external application master key

ARR Orchestrator uses one external master key for data encryption.
The key encrypts ARR credentials, Prowlarr credentials, and sensitive queue payloads.

A Docker Secret file supplies the key.
An environment variable can contain only the Secret file path.
The application does not store the master key in SQLite.
It does not derive the key from the administrator password.
It does not generate a replacement key during startup.

The application stops startup when the key is absent or invalid.
Every restart must use a key that can decrypt existing encrypted data.

The application provides an offline key rotation command.
The command requires old and new Secret file paths.
It creates a SQLite backup before changing encrypted data.
It verifies every ciphertext with the old key before writing.
It re-encrypts all values in one SQLite transaction.
Any failure rolls back the complete transaction.
The command does not create, replace, or delete Secret files.

The application uses AES-256-GCM from the Python `cryptography` library.
The Secret contains a Base64-encoded random 32-byte key.
Each encryption operation creates a new random 12-byte nonce.
Each stored envelope contains a format version, nonce, ciphertext, and authentication tag.
Authenticated data binds each value to its table, row identifier, and field name.
Schema migrations must preserve this context or re-encrypt affected values.
