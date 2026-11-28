"""Content hash for the local evaluation file.

A mismatched hash shows that the file was edited without going through the store.
Replacing both the body and the hash together is not detected. A separate chain
file is future work and is described in the evaluation docs.
"""

from __future__ import annotations

import hashlib
import json

from app.evaluation.errors import VerificationError


def canonical(record: dict) -> str:
    body = {key: value for key, value in record.items() if key != "content_hash"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(record: dict) -> str:
    return hashlib.sha256(canonical(record).encode()).hexdigest()


def stamp(record: dict) -> dict:
    stamped = dict(record)
    stamped["content_hash"] = content_hash(stamped)
    return stamped


def verify(record: dict) -> None:
    recorded = record.get("content_hash")
    if not recorded or recorded != content_hash(record):
        raise VerificationError("evaluation record hash does not match its contents")
