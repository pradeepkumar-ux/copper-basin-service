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
