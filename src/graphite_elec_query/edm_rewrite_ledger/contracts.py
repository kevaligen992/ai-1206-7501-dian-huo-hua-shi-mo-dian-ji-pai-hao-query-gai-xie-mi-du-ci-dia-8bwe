"""Contracts for tamper-evident EDM rewrite audit receipts and atomic JSON exports."""

from __future__ import annotations

from dataclasses import dataclass, field


GENESIS_HASH: str = "0" * 64


class LedgerExportError(RuntimeError):
    """Raised when atomic receipt export or ledger persistence fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class IdempotencyKeyConflictError(RuntimeError):
    """Raised when the same query_id is reused for a materially different request."""

    def __init__(self, query_id: str, message: str) -> None:
        super().__init__(message)
        self.code = "ERR_IDEMPOTENCY_KEY_CONFLICT"
        self.query_id = query_id


class ReceiptReplayError(RuntimeError):
    """Raised when a stored idempotent response snapshot no longer matches its receipt digest."""

    def __init__(self, query_id: str, message: str) -> None:
        super().__init__(message)
        self.code = "ERR_RESPONSE_SNAPSHOT_MISMATCH"
        self.query_id = query_id


class EditionSupersededError(RuntimeError):
    """Raised when the routed edition is no longer active/canary at receipt commit time."""

    def __init__(self, edition_id: str, expected_config_hash: str, active_edition_id: str | None) -> None:
        msg = (
            f"Edition '{edition_id}' ({expected_config_hash}) was superseded before the rewrite receipt "
            f"could be committed; current active edition is '{active_edition_id}'"
        )
        super().__init__(msg)
        self.code = "ERR_EDITION_SUPERSEDED"
        self.edition_id = edition_id
        self.expected_config_hash = expected_config_hash
        self.active_edition_id = active_edition_id


@dataclass(frozen=True)
class LedgerReceipt:
    """Single hash-chained audit receipt persisted for an EDM electrode rewrite."""

    seq_no: int
    receipt_id: str
    query_id: str
    edition_id: str
    config_hash: str
    route_bucket: str
    prev_hash: str
    entry_hash: str
    payload: dict[str, object]
    created_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "seq_no": self.seq_no,
            "receipt_id": self.receipt_id,
            "query_id": self.query_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "route_bucket": self.route_bucket,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "payload": dict(self.payload),
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """Verification report across the full SHA-256 hash chain."""

    valid: bool
    checked_count: int
    broken_seq_no: int | None = None
    reason_code: str = "CHAIN_VALID"
    details: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "checked_count": self.checked_count,
            "broken_seq_no": self.broken_seq_no,
            "reason_code": self.reason_code,
            "details": list(self.details),
        }
