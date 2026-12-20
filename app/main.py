import glob
import json
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, Response

from app.db import DB_PATH, db_session, init_db
from app.export_sms import build_helio_sms_export, render_helio_sms_csv
from app.ingest import ingest_claims_payload, ingest_members_payload, materialize_golden_member
from app.logging_cfg import get_logger
from app.priority import score_member_for_outreach

logger = get_logger("copper_basin.api")
DEFAULT_TENANT = "copper-basin"


def seed_initial_data(data_dir: str = "data", tenant_id: str = DEFAULT_TENANT) -> None:
    if not os.path.isdir(data_dir):
        return
    for path in sorted(glob.glob(os.path.join(data_dir, "members_page_*.json"))):
        with open(path, "r", encoding="utf-8") as f:
            ingest_members_payload(json.load(f), tenant_id=tenant_id, source_name=os.path.basename(path))
    claims_path = os.path.join(data_dir, "recent_claims.json")
    if os.path.isfile(claims_path):
        with open(claims_path, "r", encoding="utf-8") as f:
            ingest_claims_payload(json.load(f), tenant_id=tenant_id, source_name="recent_claims.json")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if os.getenv("AUTO_SEED", "true").lower() == "true":
        seed_initial_data()
    yield


app = FastAPI(title="Copper Basin Golden Member Service", version="1.1.0", lifespan=lifespan)


def _load_claims_map(conn, tenant_id: str, member_keys: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not member_keys:
        return {}
    placeholders = ",".join("?" for _ in member_keys)
    rows = conn.execute(
        f"SELECT * FROM claims WHERE tenant_id = ? AND member_key IN ({placeholders}) ORDER BY service_date DESC",
        [tenant_id, *member_keys],
    ).fetchall()
    result: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        result.setdefault(r["member_key"], []).append(dict(r))
    return result


def _check_helio_export_guard(x_export_key: str | None) -> None:
    if os.getenv("ENABLE_HELIO_SMS_EXPORT", "true").lower() != "true":
        raise HTTPException(status_code=503, detail="helio_sms_export_disabled")
    expected_key = os.getenv("HELIO_EXPORT_API_KEY", "").strip()
    if expected_key and x_export_key != expected_key:
        raise HTTPException(status_code=401, detail="invalid_export_key")


def _load_all_golden_members(tenant_id: str) -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM members WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        keys = [r["member_key"] for r in rows]
        claims_map = _load_claims_map(conn, tenant_id, keys)
    return [materialize_golden_member(dict(r), claims_map.get(r["member_key"], [])) for r in rows]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    try:
        with db_session() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ready", "store": "sqlite", "db_path": DB_PATH}
    except Exception:
        raise HTTPException(status_code=503, detail="database_unavailable")


@app.post("/v1/ingest/members")
def ingest_members(
    payload: dict[str, Any],
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
):
    if "snapshot_date" not in payload or "data" not in payload:
        raise HTTPException(status_code=400, detail="Missing snapshot_date or data")
    return ingest_members_payload(payload, tenant_id=x_tenant_id, source_name="http_upload")


@app.post("/v1/ingest/claims")
def ingest_claims(
    payload: dict[str, Any],
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
):
    if "data" not in payload:
        raise HTTPException(status_code=400, detail="Missing data")
    return ingest_claims_payload(payload, tenant_id=x_tenant_id, source_name="http_upload")


@app.get("/v1/members/{member_key}")
def get_member(
    member_key: str,
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
):
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM members WHERE tenant_id = ? AND member_key = ?",
            (x_tenant_id, member_key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Member not found")
        claims = _load_claims_map(conn, x_tenant_id, [member_key]).get(member_key, [])
        return materialize_golden_member(dict(row), claims)


@app.get("/v1/members")
def search_members(
    q: str | None = Query(default=None, description="Search by member_key or name"),
    care_manager: str | None = Query(default=None),
    enrollment_status: str | None = Query(default=None),
    gap: str | None = Query(default=None, description="Filter by open gap code"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
):
    clauses = ["tenant_id = ?"]
    params: list[Any] = [x_tenant_id]
    if care_manager:
        clauses.append("care_manager = ?")
        params.append(care_manager)
    if enrollment_status:
        clauses.append("enrollment_status = ?")
        params.append(enrollment_status)
    if q:
        clauses.append("(member_key LIKE ? OR first_name LIKE ? OR last_name LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])

    where_sql = " AND ".join(clauses)
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM members WHERE {where_sql} ORDER BY risk_score DESC",
            params,
        ).fetchall()
        keys = [r["member_key"] for r in rows]
        claims_map = _load_claims_map(conn, x_tenant_id, keys)

    golden = [materialize_golden_member(dict(r), claims_map.get(r["member_key"], [])) for r in rows]
    if gap:
        golden = [m for m in golden if gap in m["open_gaps"]]

    return {
        "tenant_id": x_tenant_id,
        "total": len(golden),
        "limit": limit,
        "offset": offset,
        "data": golden[offset : offset + limit],
    }


@app.get("/v1/care-managers/{care_manager}/priority")
def care_manager_priority_list(
    care_manager: str,
    limit: int = Query(default=25, ge=1, le=200),
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM members WHERE tenant_id = ? AND care_manager = ?",
            (x_tenant_id, care_manager),
        ).fetchall()
        keys = [r["member_key"] for r in rows]
        claims_map = _load_claims_map(conn, x_tenant_id, keys)

    ranked = []
    for r in rows:
        m = materialize_golden_member(dict(r), claims_map.get(r["member_key"], []))
        eligible, score, reasons = score_member_for_outreach(m)
        if eligible:
            ranked.append({**m, "priority_score": score, "priority_reasons": reasons})

    ranked.sort(key=lambda x: (-x["priority_score"], x["member_key"]))
    return {
        "tenant_id": x_tenant_id,
        "care_manager": care_manager,
        "eligible_count": len(ranked),
        "data": ranked[:limit],
    }


@app.get("/v1/exports/helio-sms.csv")
def export_helio_sms_csv(
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
    x_export_key: str | None = Header(default=None, alias="X-Export-Key"),
):
    _check_helio_export_guard(x_export_key)
    members = _load_all_golden_members(x_tenant_id)
    rows, manifest = build_helio_sms_export(members, tenant_id=x_tenant_id)
    csv_text = render_helio_sms_csv(rows)

    logger.info(
        "helio_sms_export_generated",
        extra={
            "extra_fields": {
                "tenant_id": x_tenant_id,
                "row_count": manifest["row_count"],
                "excluded_count": manifest["excluded_count"],
            }
        },
    )
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="helio_sms_{x_tenant_id}.csv"',
            "X-Export-Row-Count": str(manifest["row_count"]),
            "X-Export-Excluded-Count": str(manifest["excluded_count"]),
            "X-Export-Generated-At": manifest["generated_at"],
        },
    )


@app.get("/v1/exports/helio-sms/manifest")
def export_helio_sms_manifest(
    x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID"),
    x_export_key: str | None = Header(default=None, alias="X-Export-Key"),
):
    _check_helio_export_guard(x_export_key)
    members = _load_all_golden_members(x_tenant_id)
    _, manifest = build_helio_sms_export(members, tenant_id=x_tenant_id)
    return manifest


@app.get("/v1/status")
def status_json(x_tenant_id: str = Header(default=DEFAULT_TENANT, alias="X-Tenant-ID")):
    with db_session() as conn:
        member_count = conn.execute(
            "SELECT COUNT(*) AS c FROM members WHERE tenant_id = ?", (x_tenant_id,)
        ).fetchone()["c"]
        claim_count = conn.execute(
            "SELECT COUNT(*) AS c FROM claims WHERE tenant_id = ?", (x_tenant_id,)
        ).fetchone()["c"]
        runs = conn.execute(
            "SELECT source_type, source_name, records_seen, records_applied, records_skipped, ingested_at "
            "FROM ingest_runs WHERE tenant_id = ? ORDER BY ingested_at DESC LIMIT 10",
            (x_tenant_id,),
        ).fetchall()
    return {
        "tenant_id": x_tenant_id,
        "golden_members": member_count,
        "claims_stored": claim_count,
        "last_run": dict(runs[0]) if runs else None,
        "recent_runs": [dict(r) for r in runs],
    }


@app.get("/", response_class=HTMLResponse)
def status_view():
    data = status_json(DEFAULT_TENANT)
    rows_html = "".join(
        f"<tr><td>{r['source_type']}</td><td>{r['source_name']}</td>"
        f"<td>{r['records_seen']}</td><td>{r['records_applied']}</td>"
        f"<td>{r['records_skipped']}</td><td>{r['ingested_at']}</td></tr>"
        for r in data["recent_runs"]
    )
    return f"""
    <html><head><title>Copper Basin Ingest Status</title>
    <style>body{{font-family:sans-serif;max-width:820px;margin:2rem auto;padding:0 1rem}}
    table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #ddd;padding:8px;text-align:left}}</style>
    </head><body>
      <h1>Copper Basin — Service Status</h1>
      <p><b>Tenant:</b> {data['tenant_id']} | <b>Golden Members:</b> {data['golden_members']} | <b>Claims:</b> {data['claims_stored']}</p>
      <p><a href="/docs">OpenAPI Docs</a> | <a href="/health">Health</a> | <a href="/ready">Ready</a> | <a href="/v1/status">JSON Status</a> | <a href="/v1/exports/helio-sms.csv">Helio SMS CSV</a> | <a href="/v1/exports/helio-sms/manifest">Export Manifest</a></p>
      <h3>Recent Ingest Runs</h3>
      <table><tr><th>Type</th><th>Source</th><th>Seen</th><th>Applied</th><th>Skipped</th><th>Ingested At</th></tr>{rows_html}</table>
    </body></html>
    """
