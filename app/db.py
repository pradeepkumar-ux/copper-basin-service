import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "copper_basin.db")


def get_conn(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session(db_path: str | None = None):
    conn = get_conn(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | None = None) -> None:
    with db_session(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS members (
                tenant_id TEXT NOT NULL,
                member_key TEXT NOT NULL,
                first_name TEXT NOT NULL,
                last_name TEXT NOT NULL,
                sex TEXT,
                birth_year INTEGER,
                preferred_language TEXT,
                phone TEXT,
                care_manager TEXT,
                risk_score REAL,
                raw_open_gaps_json TEXT NOT NULL,
                last_contact_at TEXT,
                last_contact_outcome TEXT,
                pref_phone INTEGER NOT NULL DEFAULT 1,
                pref_sms INTEGER NOT NULL DEFAULT 0,
                do_not_contact INTEGER NOT NULL DEFAULT 0,
                enrollment_status TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, member_key)
            );

            CREATE TABLE IF NOT EXISTS claims (
                tenant_id TEXT NOT NULL,
                claim_hash TEXT NOT NULL,
                member_key TEXT NOT NULL,
                code TEXT NOT NULL,
                service_date TEXT NOT NULL,
                received_date TEXT NOT NULL,
                note TEXT NOT NULL,
                ingested_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, claim_hash)
            );

            CREATE INDEX IF NOT EXISTS idx_claims_tenant_member
                ON claims (tenant_id, member_key);

            CREATE TABLE IF NOT EXISTS ingest_runs (
                tenant_id TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                source_type TEXT NOT NULL,
                source_name TEXT,
                records_seen INTEGER NOT NULL,
                records_applied INTEGER NOT NULL,
                records_skipped INTEGER NOT NULL,
                ingested_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, payload_hash)
            );
            """
        )
