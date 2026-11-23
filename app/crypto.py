from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class ApiKeyCipher:
    def __init__(self, key: bytes):
        if len(key) != 32:
            raise ValueError("The master key must contain 32 bytes.")
        self._cipher = AESGCM(key)

    @classmethod
    def from_file(cls, path: Path) -> ApiKeyCipher:
        try:
            key = base64.b64decode(path.read_text().strip(), validate=True)
        except (OSError, ValueError) as error:
            raise ValueError("The master key file is invalid.") from error
        return cls(key)

    def encrypt(self, instance_id: str, api_key: str) -> str:
        return self._encrypt(api_key, self._instance_aad(instance_id))

    def decrypt(self, instance_id: str, envelope_text: str) -> str:
        return self._decrypt(envelope_text, self._instance_aad(instance_id))

    def encrypt_prowlarr(self, api_key: str) -> str:
        return self._encrypt(api_key, self._prowlarr_aad())

    def decrypt_prowlarr(self, envelope_text: str) -> str:
        return self._decrypt(envelope_text, self._prowlarr_aad())

    def encrypt_submission(self, request_id: str, payload: str) -> str:
        return self._encrypt(payload, self._submission_aad(request_id))

    def decrypt_submission(self, request_id: str, envelope_text: str) -> str:
        return self._decrypt(envelope_text, self._submission_aad(request_id))

    def _encrypt(self, api_key: str, aad: bytes) -> str:
        nonce = os.urandom(12)
        ciphertext = self._cipher.encrypt(nonce, api_key.encode(), aad)
        envelope = {
            "version": 1,
            "nonce": base64.b64encode(nonce).decode(),
            "ciphertext": base64.b64encode(ciphertext).decode(),
        }
        return json.dumps(envelope, separators=(",", ":"))

    def _decrypt(self, envelope_text: str, aad: bytes) -> str:
        envelope = json.loads(envelope_text)
        nonce = base64.b64decode(envelope["nonce"], validate=True)
        ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
        return self._cipher.decrypt(nonce, ciphertext, aad).decode()

    @staticmethod
    def _instance_aad(instance_id: str) -> bytes:
        return f"arr_instances:{instance_id}:api_key_encrypted".encode()

    @staticmethod
    def _prowlarr_aad() -> bytes:
        return b"prowlarr_settings:1:api_key_encrypted"

    @staticmethod
    def _submission_aad(request_id: str) -> bytes:
        return f"submission_jobs:{request_id}:payload_encrypted".encode()

