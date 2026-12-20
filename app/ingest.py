import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from app.db import db_session
from app.logging_cfg import get_logger

logger = get_logger("copper_basin.ingest")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def ingest_members_payload(
    payload: dict[str, Any],
    tenant_id: str = "copper-basin",
    source_name: str = "api",
    db_path: str | None = None,
) -> dict[str, Any]:
    snapshot_date = payload["snapshot_date"]
    records = payload.get("data", [])
    payload_hash = _stable_hash({"type": "members", "snapshot_date": snapshot_date, "data": records})

    applied = 0
    skipped = 0
    now = _utc_now()

    with db_session(db_path) as conn:
        existing_run = conn.execute(
            "SELECT 1 FROM ingest_runs WHERE tenant_id = ? AND payload_hash = ?",
            (tenant_id, payload_hash),
        ).fetchone()
        if existing_run:
            logger.info(
                "member_ingest_duplicate_skipped",
                extra={"extra_fields": {"tenant_id": tenant_id, "source": source_name, "records": len(records)}},
            )
            return {
                "status": "duplicate_skipped",
                "tenant_id": tenant_id,
                "records_seen": len(records),
                "records_applied": 0,
                "records_skipped": len(records),
            }

        for rec in records:
            member_key = rec["member_key"]
            prefs = rec.get("contact_prefs") or {}
            incoming_gaps = sorted(set(rec.get("open_gaps") or []))

            row = conn.execute(
                "SELECT snapshot_date, last_contact_at, last_contact_outcome FROM members WHERE tenant_id = ? AND member_key = ?",
                (tenant_id, member_key),
            ).fetchone()

            if row and row["snapshot_date"] > snapshot_date:
                # Incoming snapshot is older than stored event time -> ignore stale overwrite
                skipped += 1
                continue

            # Preserve newer last_contact_at even if snapshot_date is equal
            last_contact_at = rec.get("last_contact_at")
            last_contact_outcome = rec.get("last_contact_outcome")
            if row and row["last_contact_at"]:
                stored_dt = _parse_iso(row["last_contact_at"])
                incoming_dt = _parse_iso(last_contact_at)
                if stored_dt and (not incoming_dt or stored_dt > incoming_dt):
                    last_contact_at = row["last_contact_at"]
                    last_contact_outcome = row["last_contact_outcome"]

            conn.execute(
                """
                INSERT INTO members (
                    tenant_id, member_key, first_name, last_name, sex, birth_year,
                    preferred_language, phone, care_manager, risk_score,
                    raw_open_gaps_json, last_contact_at, last_contact_outcome,
                    pref_phone, pref_sms, do_not_contact, enrollment_status,
                    snapshot_date, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, member_key) DO UPDATE SET
                    first_name = excluded.first_name,
                    last_name = excluded.last_name,
                    sex = excluded.sex,
                    birth_year = excluded.birth_year,
                    preferred_language = excluded.preferred_language,
                    phone = excluded.phone,
                    care_manager = excluded.care_manager,
                    risk_score = excluded.risk_score,
                    raw_open_gaps_json = excluded.raw_open_gaps_json,
                    last_contact_at = excluded.last_contact_at,
                    last_contact_outcome = excluded.last_contact_outcome,
                    pref_phone = excluded.pref_phone,
                    pref_sms = excluded.pref_sms,
                    do_not_contact = excluded.do_not_contact,
                    enrollment_status = excluded.enrollment_status,
                    snapshot_date = excluded.snapshot_date,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    member_key,
                    rec["first_name"],
                    rec["last_name"],
                    rec.get("sex"),
                    rec.get("birth_year"),
                    rec.get("preferred_language"),
                    rec.get("phone"),
                    rec.get("care_manager"),
                    rec.get("risk_score"),
                    json.dumps(incoming_gaps),
                    last_contact_at,
                    last_contact_outcome,
                    int(bool(prefs.get("phone", False))),
                    int(bool(prefs.get("sms", False))),
                    int(bool(prefs.get("do_not_contact", False))),
                    rec.get("enrollment_status", "active"),
                    snapshot_date,
                    now,
                ),
            )
            applied += 1

        conn.execute(
            """
            INSERT INTO ingest_runs (
                tenant_id, payload_hash, source_type, source_name,
                records_seen, records_applied, records_skipped, ingested_at
            ) VALUES (?, ?, 'members', ?, ?, ?, ?, ?)
            """,
            (tenant_id, payload_hash, source_name, len(records), applied, skipped, now),
        )

    logger.info(
        "member_ingest_completed",
        extra={
            "extra_fields": {
                "tenant_id": tenant_id,
                "source": source_name,
                "seen": len(records),
                "applied": applied,
                "skipped": skipped,
            }
        },
    )
    return {
        "status": "ingested",
        "tenant_id": tenant_id,
        "records_seen": len(records),
        "records_applied": applied,
        "records_skipped": skipped,
    }


def ingest_claims_payload(
    payload: dict[str, Any],
    tenant_id: str = "copper-basin",
    source_name: str = "api",
    db_path: str | None = None,
) -> dict[str, Any]:
    records = payload.get("data", [])
    payload_hash = _stable_hash({"type": "claims", "data": records})

    applied = 0
    skipped = 0
    now = _utc_now()

    with db_session(db_path) as conn:
        existing_run = conn.execute(
            "SELECT 1 FROM ingest_runs WHERE tenant_id = ? AND payload_hash = ?",
            (tenant_id, payload_hash),
        ).fetchone()
        if existing_run:
            logger.info(
                "claims_ingest_duplicate_skipped",
                extra={"extra_fields": {"tenant_id": tenant_id, "source": source_name, "records": len(records)}},
            )
            return {
                "status": "duplicate_skipped",
                "tenant_id": tenant_id,
                "records_seen": len(records),
                "records_applied": 0,
                "records_skipped": len(records),
            }

        for rec in records:
            claim_hash = _stable_hash(
                {
                    "member_key": rec["member_key"],
                    "code": rec["code"],
                    "service_date": rec["service_date"],
                    "received_date": rec["received_date"],
                    "note": rec["note"],
                }
            )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO claims (
                    tenant_id, claim_hash, member_key, code,
                    service_date, received_date, note, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    claim_hash,
                    rec["member_key"],
                    rec["code"],
                    rec["service_date"],
                    rec["received_date"],
                    rec["note"],
                    now,
                ),
            )
            if cur.rowcount > 0:
                applied += 1
            else:
                skipped += 1

        conn.execute(
            """
            INSERT INTO ingest_runs (
                tenant_id, payload_hash, source_type, source_name,
                records_seen, records_applied, records_skipped, ingested_at
            ) VALUES (?, ?, 'claims', ?, ?, ?, ?, ?)
            """,
            (tenant_id, payload_hash, source_name, len(records), applied, skipped, now),
        )

    logger.info(
        "claims_ingest_completed",
        extra={
            "extra_fields": {
                "tenant_id": tenant_id,
                "source": source_name,
                "seen": len(records),
                "applied": applied,
                "skipped": skipped,
            }
        },
    )
    return {
        "status": "ingested",
        "tenant_id": tenant_id,
        "records_seen": len(records),
        "records_applied": applied,
        "records_skipped": skipped,
    }


def materialize_golden_member(row: dict[str, Any], claims: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Applies event-time merge between a member snapshot and claims:
    any 'closes_gap' claim with service_date >= snapshot_date closes that gap,
    regardless of whether the claim arrived before or after the member export.
    """
    raw_gaps = json.loads(row["raw_open_gaps_json"])
    snapshot_date = row["snapshot_date"]

    closed_by_claims = {
        c["code"]
        for c in claims
        if c["note"] == "closes_gap" and c["service_date"] >= snapshot_date
    }
    effective_open_gaps = [g for g in raw_gaps if g not in closed_by_claims]

    return {
        "tenant_id": row["tenant_id"],
        "member_key": row["member_key"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "sex": row["sex"],
        "birth_year": row["birth_year"],
        "preferred_language": row["preferred_language"],
        "phone": row["phone"],
        "care_manager": row["care_manager"],
        "risk_score": row["risk_score"],
        "open_gaps": effective_open_gaps,
        "closed_gaps_from_claims": sorted(closed_by_claims & set(raw_gaps)),
        "recent_claims": [
            {
                "code": c["code"],
                "service_date": c["service_date"],
                "received_date": c["received_date"],
                "note": c["note"],
            }
            for c in claims
        ],
        "last_contact_at": row["last_contact_at"],
        "last_contact_outcome": row["last_contact_outcome"],
        "contact_prefs": {
            "phone": bool(row["pref_phone"]),
            "sms": bool(row["pref_sms"]),
            "do_not_contact": bool(row["do_not_contact"]),
        },
        "enrollment_status": row["enrollment_status"],
        "snapshot_date": snapshot_date,
    }
