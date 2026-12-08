"""Hash-chained SQLite WAL receipt ledger with idempotency, cache, and atomic fsync export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from graphite_elec_query.wal_vault_db import WalVaultDB

from .contracts import (
    ChainVerificationResult,
    EditionSupersededError,
    GENESIS_HASH,
    IdempotencyKeyConflictError,
    LedgerExportError,
    LedgerReceipt,
    ReceiptReplayError,
)



def compute_request_digest(
    *,
    raw_query: str,
    process_mode: str,
    spec_text: str,
    timestamp_utc: str,
    raw_logits: dict[str, float] | None,
    routing_key: str,
) -> str:
    """Compute a stable digest over everything that can change a rewrite verdict.

    The digest deliberately excludes ``query_id`` itself (it is the idempotency
    key) and any wall-clock receipt fields: a client retrying the *same* request
    after a lost response must produce the same digest.
    """
    canonical = json.dumps(
        {
            "raw_query": raw_query,
            "process_mode": process_mode,
            "spec_text": spec_text,
            "timestamp_utc": timestamp_utc,
            "raw_logits": _canonical_logits(raw_logits),
            "routing_key": routing_key,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_logits(raw_logits: dict[str, float] | None) -> dict[str, float] | None:
    if raw_logits is None:
        return None
    # Rounding to 10 decimals mirrors the JSON round-trip most HTTP clients perform.
    return {str(k): round(float(v), 10) for k, v in raw_logits.items()}


def compute_response_digest(response_payload: dict[str, object]) -> str:
    """Digest the externally visible response body for replay-consistency checks."""
    canonical = json.dumps(response_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReceiptReplay:
    """Result of an idempotent receipt lookup: the stored receipt and response snapshot."""

    receipt: LedgerReceipt
    response_payload: dict[str, object]
    request_digest: str
    replayed: bool


@dataclass(frozen=True)
class ReceiptCommit:
    """Result of committing a rewrite: the persisted receipt and the authoritative response body.

    ``replayed`` distinguishes a fresh commit from a concurrent/repeated retry that
    joined the existing receipt. ``response_payload`` is always the snapshot stored
    with the receipt, so every caller of the same query_id sees one identical body.
    """

    receipt: LedgerReceipt
    response_payload: dict[str, object] | None
    replayed: bool


def compute_entry_hash(
    *,
    receipt_id: str,
    query_id: str,
    edition_id: str,
    config_hash: str,
    route_bucket: str,
    prev_hash: str,
    payload: dict[str, object],
    created_at_utc: str,
) -> str:
    """Compute canonical SHA-256 hash over receipt fields and previous link hash."""
    canonical = json.dumps(
        {
            "receipt_id": receipt_id,
            "query_id": query_id,
            "edition_id": edition_id,
            "config_hash": config_hash,
            "route_bucket": route_bucket,
            "prev_hash": prev_hash,
            "payload": payload,
            "created_at_utc": created_at_utc,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def atomic_write_json(target_path: str | Path, data: object) -> Path:
    """Write JSON atomically via temp file + flush + os.fsync + os.replace."""
    target = Path(target_path)
    parent = target.parent
    try:
        if parent.exists() and not parent.is_dir():
            raise NotADirectoryError(f"Export parent path is a regular file: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"Export target path is a directory: {target}")
    except OSError as exc:
        raise LedgerExportError("ERR_EXPORT_PATH_UNWRITABLE", str(exc)) from exc

    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(prefix=".ledger_", suffix=".tmp", dir=str(parent))
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise LedgerExportError("ERR_ATOMIC_EXPORT_FAILED", str(exc)) from exc
    return target


class EdmRewriteLedgerService:
    """Persists SHA-256 hash-chained rewrite receipts and caches lookups by config_hash."""

    def __init__(self, db: WalVaultDB) -> None:
        self.db = db
        self._cache: dict[tuple[str, int], list[LedgerReceipt]] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def invalidate_cache(self, old_config_hash: str | None = None) -> int:
        """Invalidate receipt query cache when dictionary edition config_hash changes."""
        if old_config_hash is None:
            removed = len(self._cache)
            self._cache.clear()
            return removed
        stale_keys = [k for k in self._cache if k[0] == old_config_hash]
        for k in stale_keys:
            del self._cache[k]
        return len(stale_keys)

    def cache_size(self) -> int:
        return len(self._cache)

    def _lookup_idempotent_in_tx(
        self,
        conn: object,
        query_id: str,
        request_digest: str,
    ) -> ReceiptReplay | None:
        """Inside the write transaction, replay a prior receipt or reject a conflicting reuse."""
        row = conn.execute(  # type: ignore[attr-defined]
            "SELECT * FROM rewrite_idempotency WHERE query_id = ?",
            (query_id,),
        ).fetchone()
        if row is None:
            return None
        if str(row["request_digest"]) != request_digest:
            raise IdempotencyKeyConflictError(
                query_id,
                f"query_id '{query_id}' was already used for a different rewrite request; "
                "reuse a fresh query_id for a changed payload",
            )
        receipt_row = conn.execute(  # type: ignore[attr-defined]
            "SELECT * FROM rewrite_receipts WHERE seq_no = ?",
            (int(row["receipt_seq_no"]),),
        ).fetchone()
        if receipt_row is None or str(receipt_row["entry_hash"]) != str(row["entry_hash"]):
            raise ReceiptReplayError(
                query_id,
                f"Idempotency record for '{query_id}' no longer matches its receipt",
            )
        return ReceiptReplay(
            receipt=self._row_to_receipt(dict(receipt_row)),
            response_payload=json.loads(str(row["response_json"])),
            request_digest=str(row["request_digest"]),
            replayed=True,
        )

    def _assert_edition_still_routable_in_tx(
        self,
        conn: object,
        edition_id: str,
        config_hash: str,
        routing_key: str | None,
    ) -> None:
        """Refuse to commit a receipt for an edition that can no longer serve this route."""
        state_row = conn.execute(  # type: ignore[attr-defined]
            "SELECT * FROM active_edition_state WHERE singleton_id = 1"
        ).fetchone()
        active_id = str(state_row["active_edition_id"]) if state_row is not None else None
        if state_row is None:
            raise EditionSupersededError(edition_id, config_hash, None)

        if routing_key is not None:
            # Recompute the deterministic route inside the write transaction. A
            # canary shrink, rollback, or publish that raced ahead must not let a
            # receipt pinned to the withdrawn edition through.
            selected = self._resolve_route_in_tx(state_row, routing_key)
            if selected != edition_id:
                raise EditionSupersededError(edition_id, config_hash, selected)

        edition_row = conn.execute(  # type: ignore[attr-defined]
            "SELECT status, config_hash FROM dictionary_editions WHERE edition_id = ?",
            (edition_id,),
        ).fetchone()
        if edition_row is None:
            raise EditionSupersededError(edition_id, config_hash, active_id)
        if str(edition_row["config_hash"]) != config_hash:
            raise EditionSupersededError(edition_id, config_hash, active_id)

    @staticmethod
    def _resolve_route_in_tx(state_row: object, routing_key: str) -> str:
        """Mirror the vault's deterministic active-or-canary routing using the live state row."""
        from graphite_elec_query.graphite_dict_vault import deterministic_canary_bucket

        bucket = deterministic_canary_bucket(routing_key or "default-workshop")
        canary_id = state_row["canary_edition_id"]  # type: ignore[index]
        percent = int(state_row["canary_percent"])  # type: ignore[index]
        if canary_id and percent > 0 and bucket < percent:
            return str(canary_id)
        return str(state_row["active_edition_id"])  # type: ignore[index]

    def get_receipt_by_query_id(self, query_id: str) -> LedgerReceipt | None:
        """Fetch the most recent receipt for a query_id directly from SQLite."""
        row = self.db.fetch_one(
            "SELECT * FROM rewrite_receipts WHERE query_id = ? ORDER BY seq_no DESC LIMIT 1",
            (query_id,),
        )
        return self._row_to_receipt(row) if row is not None else None

    def lookup_idempotent(self, query_id: str) -> ReceiptReplay | None:
        """Return a previously stored receipt + response snapshot for a query_id, if any."""
        row = self.db.fetch_one(
            "SELECT * FROM rewrite_idempotency WHERE query_id = ?",
            (query_id,),
        )
        if row is None:
            return None
        receipt = self.get_receipt_by_query_id(query_id)
        if receipt is None:
            raise ReceiptReplayError(
                query_id, f"Idempotency record exists for '{query_id}' but its receipt was not found"
            )
        if str(row["entry_hash"]) != receipt.entry_hash:
            raise ReceiptReplayError(
                query_id,
                f"Idempotency record for '{query_id}' points at a receipt with a different entry_hash",
            )
        response_payload = json.loads(str(row["response_json"]))
        return ReceiptReplay(
            receipt=receipt,
            response_payload=response_payload,
            request_digest=str(row["request_digest"]),
            replayed=True,
        )

    def append_receipt(
        self,
        *,
        query_id: str,
        edition_id: str,
        config_hash: str,
        route_bucket: str,
        payload: dict[str, object],
        created_at_utc: str | None = None,
        request_digest: str | None = None,
        response_payload: dict[str, object] | None = None,
        response_builder: "object | None" = None,
        guard_edition_state: bool = False,
        routing_key: str | None = None,
        want_commit: bool = False,
    ) -> LedgerReceipt | ReceiptCommit:
        """Append a tamper-evident receipt inside a BEGIN IMMEDIATE WAL transaction.

        When ``request_digest`` is supplied the append becomes idempotent on
        ``query_id``: a retry with the same digest replays the stored response
        snapshot without adding a second ledger row, while a retry with a
        different digest raises :class:`IdempotencyKeyConflictError`.

        ``response_builder`` is a callable ``(receipt) -> dict`` used when the
        response body must embed the receipt fields (receipt_id, seq_no, hash),
        which only exist partway through this transaction. Pass ``want_commit``
        to receive a :class:`ReceiptCommit` carrying the authoritative snapshot
        (fresh or replayed) instead of a bare receipt.

        When ``guard_edition_state`` is true the transaction re-reads the active
        edition state and refuses to write if the routed edition was superseded
        by a publish/canary/rollback that raced ahead of the commit.
        """
        ts = created_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        with self.db.begin_immediate() as conn:
            if request_digest is not None:
                replay = self._lookup_idempotent_in_tx(conn, query_id, request_digest)
                if replay is not None:
                    self.invalidate_cache(config_hash)
                    if want_commit:
                        return ReceiptCommit(
                            receipt=replay.receipt,
                            response_payload=replay.response_payload,
                            replayed=True,
                        )
                    return replay.receipt

            # Only a *new* request has to prove the routed edition is still live;
            # a replay of an already-committed receipt is valid by construction.
            if guard_edition_state:
                self._assert_edition_still_routable_in_tx(conn, edition_id, config_hash, routing_key)

            receipt_id = f"rcpt-{uuid.uuid4().hex[:16]}"
            last_row = conn.execute(
                "SELECT entry_hash FROM rewrite_receipts ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_HASH
            entry_hash = compute_entry_hash(
                receipt_id=receipt_id,
                query_id=query_id,
                edition_id=edition_id,
                config_hash=config_hash,
                route_bucket=route_bucket,
                prev_hash=prev_hash,
                payload=payload,
                created_at_utc=ts,
            )
            cur = conn.execute(
                """
                INSERT INTO rewrite_receipts (
                    receipt_id, query_id, edition_id, config_hash,
                    route_bucket, prev_hash, entry_hash, payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    query_id,
                    edition_id,
                    config_hash,
                    route_bucket,
                    prev_hash,
                    entry_hash,
                    payload_json,
                    ts,
                ),
            )
            seq_no = int(cur.lastrowid)

            receipt = LedgerReceipt(
                seq_no=seq_no,
                receipt_id=receipt_id,
                query_id=query_id,
                edition_id=edition_id,
                config_hash=config_hash,
                route_bucket=route_bucket,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                payload=dict(payload),
                created_at_utc=ts,
            )

            stored_payload = response_payload
            if request_digest is not None:
                if response_builder is not None:
                    stored_payload = response_builder(receipt)  # type: ignore[operator]
                if stored_payload is not None:
                    response_json = json.dumps(stored_payload, ensure_ascii=False, sort_keys=True)
                    conn.execute(
                        """
                        INSERT INTO rewrite_idempotency (
                            query_id, request_digest, receipt_seq_no, receipt_id,
                            entry_hash, response_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (query_id, request_digest, seq_no, receipt_id, entry_hash, response_json, ts),
                    )

        self.invalidate_cache(config_hash)
        if want_commit:
            return ReceiptCommit(receipt=receipt, response_payload=stored_payload, replayed=False)
        return receipt

    def list_receipts(
        self,
        *,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> tuple[list[LedgerReceipt], bool]:
        """Return recent receipts, using config_hash-keyed cache when filtering by active config_hash."""
        eff_limit = max(1, min(500, int(limit)))
        if config_hash is not None:
            key = (config_hash, eff_limit)
            cached = self._cache.get(key)
            if cached is not None:
                self.cache_hits += 1
                return list(cached), True
            self.cache_misses += 1
            rows = self.db.fetch_all(
                "SELECT * FROM rewrite_receipts WHERE config_hash = ? ORDER BY seq_no DESC LIMIT ?",
                (config_hash, eff_limit),
            )
            receipts = [self._row_to_receipt(r) for r in rows]
            self._cache[key] = receipts
            return list(receipts), False

        rows = self.db.fetch_all(
            "SELECT * FROM rewrite_receipts ORDER BY seq_no DESC LIMIT ?",
            (eff_limit,),
        )
        return [self._row_to_receipt(r) for r in rows], False

    def verify_chain(self) -> ChainVerificationResult:
        """Recompute every SHA-256 link in order to detect payload tampering or broken prev_hash."""
        rows = self.db.fetch_all("SELECT * FROM rewrite_receipts ORDER BY seq_no ASC")
        expected_prev = GENESIS_HASH
        for row in rows:
            seq_no = int(row["seq_no"])
            if str(row["prev_hash"]) != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    checked_count=seq_no,
                    broken_seq_no=seq_no,
                    reason_code="CHAIN_PREV_HASH_MISMATCH",
                    details=(f"seq_no={seq_no} expected prev_hash={expected_prev}, got {row['prev_hash']}",),
                )
            payload = json.loads(str(row["payload_json"]))
            recomputed = compute_entry_hash(
                receipt_id=str(row["receipt_id"]),
                query_id=str(row["query_id"]),
                edition_id=str(row["edition_id"]),
                config_hash=str(row["config_hash"]),
                route_bucket=str(row["route_bucket"]),
                prev_hash=expected_prev,
                payload=payload,
                created_at_utc=str(row["created_at_utc"]),
            )
            if recomputed != str(row["entry_hash"]):
                return ChainVerificationResult(
                    valid=False,
                    checked_count=seq_no,
                    broken_seq_no=seq_no,
                    reason_code="CHAIN_TAMPER_DETECTED",
                    details=(f"seq_no={seq_no} entry_hash mismatch after payload recomputation",),
                )
            expected_prev = recomputed

        return ChainVerificationResult(
            valid=True,
            checked_count=len(rows),
            broken_seq_no=None,
            reason_code="CHAIN_VALID",
            details=(),
        )

    def export_receipts_atomic(self, target_path: str | Path) -> dict[str, object]:
        """Verify chain integrity and export all receipts atomically to JSON."""
        verification = self.verify_chain()
        receipts, _ = self.list_receipts(limit=500)
        bundle = {
            "exported_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "verification": verification.to_dict(),
            "receipt_count": len(receipts),
            "receipts": [r.to_dict() for r in reversed(receipts)],
        }
        written = atomic_write_json(target_path, bundle)
        return {
            "path": str(written),
            "receipt_count": len(receipts),
            "chain_valid": verification.valid,
        }

    @staticmethod
    def _row_to_receipt(row: dict[str, object]) -> LedgerReceipt:
        return LedgerReceipt(
            seq_no=int(row["seq_no"]),
            receipt_id=str(row["receipt_id"]),
            query_id=str(row["query_id"]),
            edition_id=str(row["edition_id"]),
            config_hash=str(row["config_hash"]),
            route_bucket=str(row["route_bucket"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            payload=json.loads(str(row["payload_json"])),
            created_at_utc=str(row["created_at_utc"]),
        )
