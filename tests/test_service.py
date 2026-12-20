import os
import pytest
from fastapi.testclient import TestClient

os.environ["AUTO_SEED"] = "false"

from app import db as db_mod
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test.db")
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    with TestClient(app) as c:
        yield c


def _sample_member(member_key="SYN-M-100", risk=2.5, gaps=None, status="active", dnc=False, last_contact=None):
    return {
        "member_key": member_key,
        "first_name": "Alex",
        "last_name": "Rivera",
        "sex": "F",
        "birth_year": 1965,
        "preferred_language": "en",
        "phone": "(612) 555-0100",
        "care_manager": "Farouk S.",
        "risk_score": risk,
        "open_gaps": gaps if gaps is not None else ["BCS-E", "COL-E"],
        "last_contact_at": last_contact,
        "last_contact_outcome": "no_answer" if last_contact else None,
        "contact_prefs": {"phone": True, "sms": False, "do_not_contact": dnc},
        "enrollment_status": status,
    }


def test_health_and_ready(client):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200


def test_idempotent_replay_does_not_double_count(client):
    payload = {"snapshot_date": "2026-12-10", "data": [_sample_member()]}
    r1 = client.post("/v1/ingest/members", json=payload)
    assert r1.status_code == 200
    assert r1.json()["records_applied"] == 1

    r2 = client.post("/v1/ingest/members", json=payload)
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate_skipped"

    status = client.get("/v1/status").json()
    assert status["golden_members"] == 1


def test_event_time_merge_ignores_older_snapshot(client):
    newer = {"snapshot_date": "2026-12-15", "data": [_sample_member(risk=3.9)]}
    older = {"snapshot_date": "2026-12-01", "data": [_sample_member(risk=1.1)]}

    client.post("/v1/ingest/members", json=newer)
    client.post("/v1/ingest/members", json=older)

    member = client.get("/v1/members/SYN-M-100").json()
    assert member["risk_score"] == 3.9
    assert member["snapshot_date"] == "2026-12-15"


def test_claims_close_gap_regardless_of_arrival_order(client):
    # Claims arrive BEFORE member export
    claims = {
        "data": [
            {
                "member_key": "SYN-M-100",
                "code": "BCS-E",
                "service_date": "2026-12-12",
                "received_date": "2026-12-13",
                "note": "closes_gap",
            },
            {
                "member_key": "SYN-M-100",
                "code": "FLU",
                "service_date": "2026-12-12",
                "received_date": "2026-12-13",
                "note": "informational",
            },
        ]
    }
    client.post("/v1/ingest/claims", json=claims)
    client.post("/v1/ingest/members", json={"snapshot_date": "2026-12-10", "data": [_sample_member()]})

    member = client.get("/v1/members/SYN-M-100").json()
    assert member["open_gaps"] == ["COL-E"]
    assert member["closed_gaps_from_claims"] == ["BCS-E"]


def test_priority_excludes_deceased_dnc_and_zero_gaps(client):
    payload = {
        "snapshot_date": "2026-12-10",
        "data": [
            _sample_member("SYN-M-1", risk=3.5, gaps=["COL-E"], status="active", dnc=False),
            _sample_member("SYN-M-2", risk=4.5, gaps=["COL-E"], status="deceased", dnc=False),
            _sample_member("SYN-M-3", risk=4.5, gaps=["COL-E"], status="active", dnc=True),
            _sample_member("SYN-M-4", risk=4.5, gaps=[], status="active", dnc=False),
            _sample_member("SYN-M-5", risk=1.0, gaps=["COL-E"], status="active", dnc=False),
        ],
    }
    client.post("/v1/ingest/members", json=payload)

    res = client.get("/v1/care-managers/Farouk S./priority").json()
    keys = [m["member_key"] for m in res["data"]]
    assert keys == ["SYN-M-1", "SYN-M-5"]


def test_tenant_isolation(client):
    client.post(
        "/v1/ingest/members",
        headers={"X-Tenant-ID": "aco-alpha"},
        json={"snapshot_date": "2026-12-10", "data": [_sample_member("SYN-M-999")]},
    )
    assert client.get("/v1/members/SYN-M-999", headers={"X-Tenant-ID": "aco-alpha"}).status_code == 200
    assert client.get("/v1/members/SYN-M-999", headers={"X-Tenant-ID": "aco-beta"}).status_code == 404


def test_helio_sms_export_minimum_necessary_and_strict_exclusions(client):
    eligible = _sample_member("SYN-M-ELIG", status="active", dnc=False)
    eligible["contact_prefs"]["sms"] = True

    deceased = _sample_member("SYN-M-DEC", status="deceased", dnc=False)
    deceased["contact_prefs"]["sms"] = True

    dnc_member = _sample_member("SYN-M-DNC", status="active", dnc=True)
    dnc_member["contact_prefs"]["sms"] = True

    no_sms = _sample_member("SYN-M-NOSMS", status="active", dnc=False)
    no_sms["contact_prefs"]["sms"] = False

    wrong_num = _sample_member("SYN-M-WRONG", status="active", dnc=False)
    wrong_num["contact_prefs"]["sms"] = True
    wrong_num["last_contact_outcome"] = "wrong_number"

    no_gaps = _sample_member("SYN-M-NOGAP", gaps=[], status="active", dnc=False)
    no_gaps["contact_prefs"]["sms"] = True

    client.post(
        "/v1/ingest/members",
        json={
            "snapshot_date": "2026-12-10",
            "data": [eligible, deceased, dnc_member, no_sms, wrong_num, no_gaps],
        },
    )

    csv_res = client.get("/v1/exports/helio-sms.csv")
    assert csv_res.status_code == 200
    assert csv_res.headers["X-Export-Row-Count"] == "1"
    assert csv_res.headers["X-Export-Excluded-Count"] == "5"

    lines = csv_res.text.strip().splitlines()
    assert lines[0] == "member_key,first_name,phone,preferred_language"
    assert len(lines) == 2
    assert "SYN-M-ELIG" in lines[1]
    # Verify clinical/extra PHI fields are absent
    for forbidden in ["Rivera", "BCS-E", "COL-E", "1965", "Farouk"]:
        assert forbidden not in csv_res.text

    manifest = client.get("/v1/exports/helio-sms/manifest").json()
    assert manifest["row_count"] == 1
    assert manifest["excluded_count"] == 5
    assert manifest["excluded_breakdown"]["deceased"] == 1
    assert manifest["excluded_breakdown"]["do_not_contact"] == 1
    assert manifest["excluded_breakdown"]["sms_not_opted_in"] == 1
    assert manifest["excluded_breakdown"]["wrong_or_missing_phone"] == 1
    assert manifest["excluded_breakdown"]["no_open_gaps"] == 1


def test_helio_sms_export_feature_flag_and_auth_guard(client, monkeypatch):
    monkeypatch.setenv("ENABLE_HELIO_SMS_EXPORT", "false")
    assert client.get("/v1/exports/helio-sms.csv").status_code == 503

    monkeypatch.setenv("ENABLE_HELIO_SMS_EXPORT", "true")
    monkeypatch.setenv("HELIO_EXPORT_API_KEY", "secret-token")
    assert client.get("/v1/exports/helio-sms.csv").status_code == 401
    assert (
        client.get("/v1/exports/helio-sms.csv", headers={"X-Export-Key": "secret-token"}).status_code
        == 200
    )
