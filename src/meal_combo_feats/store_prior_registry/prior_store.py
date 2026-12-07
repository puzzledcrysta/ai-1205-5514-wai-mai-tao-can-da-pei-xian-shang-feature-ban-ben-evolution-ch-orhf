from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Sequence

from meal_combo_feats.core import open_meal_store
from .contracts import StorePriorRecord

PRIOR_DIM = 5


def normalize_prior_vector(prior_vector: Sequence[float]) -> list[float]:
    vec = [float(x) for x in prior_vector[:PRIOR_DIM]]
    while len(vec) < PRIOR_DIM:
        vec.append(0.0)
    return vec


def row_to_prior_record(row: object) -> StorePriorRecord:
    mapping = dict(row)  # type: ignore[arg-type]
    return StorePriorRecord(
        store_id=str(mapping["store_id"]),
        schema_digest=str(mapping["schema_digest"]),
        edition_id=str(mapping["edition_id"]),
        prior_vector=[float(x) for x in json.loads(str(mapping["prior_vector_json"]))],
        source=str(mapping["source"]),
        created_at_ms=int(mapping["created_at_ms"]),
        updated_at_ms=int(mapping["updated_at_ms"]),
    )


def upsert_store_prior(
    db_path: str | Path,
    store_id: str,
    schema_digest: str,
    edition_id: str,
    prior_vector: Sequence[float],
    source: str,
) -> StorePriorRecord:
    """Persist (store_id, schema_digest)-scoped prior inside a WAL transaction."""
    vec = normalize_prior_vector(prior_vector)
    now_ms = int(time.time() * 1000)
    vec_json = json.dumps(vec, ensure_ascii=False, sort_keys=True)

    with open_meal_store(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT created_at_ms FROM store_prior_registry "
                "WHERE store_id = ? AND schema_digest = ?",
                (store_id, schema_digest),
            ).fetchone()
            created_ms = int(existing["created_at_ms"]) if existing is not None else now_ms
            conn.execute(
                """
                INSERT INTO store_prior_registry (
                    store_id, schema_digest, edition_id, prior_vector_json,
                    source, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(store_id, schema_digest) DO UPDATE SET
                    edition_id = excluded.edition_id,
                    prior_vector_json = excluded.prior_vector_json,
                    source = excluded.source,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (store_id, schema_digest, edition_id, vec_json, source, created_ms, now_ms),
            )
            saved = conn.execute(
                "SELECT * FROM store_prior_registry WHERE store_id = ? AND schema_digest = ?",
                (store_id, schema_digest),
            ).fetchone()
            conn.execute("COMMIT")
            return row_to_prior_record(saved)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def fetch_store_prior(
    db_path: str | Path,
    store_id: str,
    schema_digest: str,
) -> StorePriorRecord | None:
    """Return the prior only when both store and exact schema_digest match."""
    with open_meal_store(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM store_prior_registry WHERE store_id = ? AND schema_digest = ?",
            (store_id, schema_digest),
        ).fetchone()
    return row_to_prior_record(row) if row is not None else None


def list_priors_for_digest(db_path: str | Path, schema_digest: str) -> list[StorePriorRecord]:
    with open_meal_store(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM store_prior_registry WHERE schema_digest = ? ORDER BY store_id ASC",
            (schema_digest,),
        ).fetchall()
    return [row_to_prior_record(r) for r in rows]


def count_store_priors(db_path: str | Path) -> int:
    with open_meal_store(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM store_prior_registry").fetchone()
    return int(row["cnt"]) if row is not None else 0
