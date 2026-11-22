"""Bound tool text before it becomes part of the model's history."""
from dataclasses import dataclass

from .blob_store import BlobStore

SOFT_LIMIT_CHARS = 4000
HEAD_CHARS = 2200
TAIL_CHARS = 1200


@dataclass(frozen=True)
class IngressResult:
    text: str
    blob_id: str | None = None


def admit(text: str, store: BlobStore, *, kind: str, turn_id: str) -> IngressResult:
    if kind == "pytest":
        raise ValueError("pytest output requires a structured TestDigest")
    if len(text) <= SOFT_LIMIT_CHARS:
        return IngressResult(text)
    blob_id = store.put(text, kind=kind, turn_id=turn_id)
    marker = (f"\n[Output stored as {blob_id}. Inspect with lf.blobs.grep("
              f"'{blob_id}', pattern) or lf.blobs.slice('{blob_id}', start_line, end_line).]\n")
    return IngressResult(text[:HEAD_CHARS] + marker + text[-TAIL_CHARS:], blob_id)
