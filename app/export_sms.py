import csv
import io
from datetime import datetime, timezone
from typing import Any

MINIMUM_NECESSARY_FIELDS = ["member_key", "first_name", "phone", "preferred_language"]


def build_helio_sms_export(
    members: list[dict[str, Any]],
    tenant_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Produces minimum-necessary SMS rows for Helio Health Platform and an audit manifest.
    Strictly excludes deceased, non-active, do_not_contact, non-SMS-opted-in,
    wrong/missing phone, and zero-open-gap members. Never exports clinical gaps,
    risk scores, last_name, birth_year, or sex to the third-party vendor.
    """
    excluded = {
        "deceased": 0,
        "non_active_other": 0,
        "do_not_contact": 0,
        "sms_not_opted_in": 0,
        "wrong_or_missing_phone": 0,
        "no_open_gaps": 0,
    }
    rows: list[dict[str, Any]] = []

    for m in members:
        status = m.get("enrollment_status")
        if status == "deceased":
            excluded["deceased"] += 1
            continue
        if status != "active":
            excluded["non_active_other"] += 1
            continue

        prefs = m.get("contact_prefs") or {}
        if prefs.get("do_not_contact"):
            excluded["do_not_contact"] += 1
            continue
        if not prefs.get("sms"):
            excluded["sms_not_opted_in"] += 1
            continue

        phone = (m.get("phone") or "").strip()
        if not phone or m.get("last_contact_outcome") == "wrong_number":
            excluded["wrong_or_missing_phone"] += 1
            continue

        if not m.get("open_gaps"):
            excluded["no_open_gaps"] += 1
            continue

        rows.append(
            {
                "member_key": m["member_key"],
                "first_name": m["first_name"],
                "phone": phone,
                "preferred_language": m.get("preferred_language") or "en",
            }
        )

    rows.sort(key=lambda r: r["member_key"])
    manifest = {
        "tenant_id": tenant_id,
        "vendor": "helio_health_platform",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fields_exported": MINIMUM_NECESSARY_FIELDS,
        "total_evaluated": len(members),
        "row_count": len(rows),
        "excluded_count": sum(excluded.values()),
        "excluded_breakdown": excluded,
    }
    return rows, manifest


def render_helio_sms_csv(rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=MINIMUM_NECESSARY_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()
