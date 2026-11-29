from __future__ import annotations

import csv
from collections import Counter
import hmac
import io
import json
import os
import re
import threading
import time
import uuid
import gzip
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any

from flask import Flask, Response, jsonify, render_template, request, session, redirect, url_for
import requests
from vehicle_technical import source_record, kostka_candidates
from vehicle_workflow import ALLOWED_STATUSES, FOLLOWUP_STATUSES, is_handled, is_manual_ok, is_followup, current_workflow_status
from status_projection import ISSUE_STATUSES
from web_accounts import authenticate, personal_accounts_enabled, personal_session_valid, session_fingerprint

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.secret_key = os.getenv("DENNI_POV_SESSION_SECRET", "")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Strict", PERMANENT_SESSION_LIFETIME=28800)

_lock = threading.Lock()
_db_init_lock = threading.Lock()
_db_schema_ready = False
_STATE_FILE = Path(os.getenv("CLOUD_STATE_FILE", "/tmp/denni_pov_state.json"))
_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
_KOSTKA_URL = "https://api.dataovozidlech.cz/api/vehicletechnicaldata/v2"
_KOSTKA_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}\Z")
_kostka_worker_lock = threading.Lock()
_KOSTKA_REFRESH_DAYS = 30
_KOSTKA_MAX_PER_CHECK = 15


class KostkaLimitReached(RuntimeError):
    """The provider asked us to pause requests for this API key."""


def _kostka_keys() -> list[str]:
    return list(dict.fromkeys(key for key in (
        os.getenv("DATOVA_KOSTKA_API_KEY", "").strip(),
        os.getenv("DATOVA_KOSTKA_API_KEY_1", "").strip(),
        os.getenv("DATOVA_KOSTKA_API_KEY_2", "").strip(),
    ) if key))


def _kostka_saved(vin: str) -> tuple[dict[str, Any], str] | None:
    if not _DATABASE_URL:
        return None
    with _db_connect() as conn:
        with conn.cursor() as cur:
            _db_init(cur)
            cur.execute("SELECT data, fetched_at FROM denni_pov_vehicle_technical WHERE vin = %s", (vin,))
            row = cur.fetchone()
            conn.commit()
    return (row[0], row[1].isoformat()) if row else None


def _kostka_fetch(vin: str, keys: list[str]) -> dict[str, Any] | None:
    for key in keys:
        response = requests.get(_KOSTKA_URL, params={"vin": vin},
                                headers={"api_key": key}, timeout=12)
        if response.status_code in (401, 403):
            continue
        if response.status_code in (429, 503) or response.status_code >= 500:
            raise KostkaLimitReached("Datová kostka požaduje pauzu mezi dotazy.")
        response.raise_for_status()
        payload = response.json()
        data = payload.get("Data") if isinstance(payload, dict) else None
        return data if isinstance(payload, dict) and payload.get("Status") == 1 and isinstance(data, dict) and data else None
    raise ValueError("API klíč Datové kostky nebyl přijat.")


def _kostka_update(vins: list[str]) -> None:
    if not _kostka_worker_lock.acquire(blocking=False):
        return
    try:
        keys = _kostka_keys()
        if not keys or not _DATABASE_URL:
            return
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT vin FROM denni_pov_vehicle_technical
                    WHERE vin = ANY(%s) AND fetched_at >= NOW() - (%s * INTERVAL '1 day')
                """, (vins, _KOSTKA_REFRESH_DAYS))
                fresh = {row[0] for row in cur.fetchall()}
                conn.commit()
        attempted = 0
        for vin in dict.fromkeys(vins):
            if vin in fresh:
                continue
            if attempted >= _KOSTKA_MAX_PER_CHECK:
                break
            attempted += 1
            try:
                technical = _kostka_fetch(vin, keys)
                with _db_connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            INSERT INTO denni_pov_vehicle_technical (vin, data, fetched_at)
                            VALUES (%s, %s::jsonb, NOW())
                            ON CONFLICT (vin) DO UPDATE
                            SET data = EXCLUDED.data, fetched_at = EXCLUDED.fetched_at
                            WHERE EXCLUDED.data <> '{}'::jsonb OR denni_pov_vehicle_technical.data = '{}'::jsonb
                        """, (vin, json.dumps(technical or {}, ensure_ascii=False)))
                        conn.commit()
            except KostkaLimitReached:
                print("Datová kostka: limit požadavků, další VIN počkají na následující kontrolu.")
                break
            except (requests.RequestException, ValueError, PersistenceUnavailable) as exc:
                print(f"Datová kostka {vin}: {exc.__class__.__name__}")
                if isinstance(exc, (ValueError, PersistenceUnavailable)):
                    break
            time.sleep(1)
    except Exception as exc:
        print(f"Automatické načtení Datové kostky selhalo: {exc.__class__.__name__}")
    finally:
        _kostka_worker_lock.release()


def _kostka_start(state: dict[str, Any]) -> None:
    vins = kostka_candidates(state)
    if vins and _DATABASE_URL and _kostka_keys():
        threading.Thread(target=_kostka_update, args=(vins,), daemon=True,
                         name="datova-kostka-refresh").start()

class PersistenceUnavailable(RuntimeError):
    """Raised when durable annotation storage is not available."""


def _safe_db_error(exc: Exception) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    if _DATABASE_URL:
        message = message.replace(_DATABASE_URL, "[DATABASE_URL]")
    return message[:500]


_transaction_connection = ContextVar('pov_transaction', default=None)

class _BorrowedConnection:
    def __init__(self, conn): self._conn = conn
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self, *args, **kw): return self._conn.cursor(*args, **kw)
    def commit(self): pass
    def rollback(self): pass

@contextmanager
def _state_transaction():
    if _transaction_connection.get() is not None or not _DATABASE_URL:
        yield
        return
    with _db_connect() as conn:
        _db_init(conn.cursor())
        conn.commit()
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(719152636049)")
            token = _transaction_connection.set(conn)
            try:
                yield
            finally:
                _transaction_connection.reset(token)


def _db_connect():
    active = _transaction_connection.get()
    if active is not None:
        return _BorrowedConnection(active)
    if not _DATABASE_URL:
        raise PersistenceUnavailable("DATABASE_URL není na Renderu nastavená.")
    try:
        import psycopg
        return psycopg.connect(_DATABASE_URL, connect_timeout=8)
    except Exception as exc:
        raise PersistenceUnavailable(_safe_db_error(exc)) from exc


def _db_probe() -> tuple[bool, str]:
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return True, ""
    except PersistenceUnavailable as exc:
        return False, str(exc)


def _normalize_annotations(source: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    source = source if isinstance(source, dict) else {}
    return {
        str(key).strip().upper(): {
            "note": str((value or {}).get("note") or ""),
            "workflow_status": str((value or {}).get("workflow_status") or ""),
            "updated_at": str((value or {}).get("updated_at") or ""),
            **{field: str(value.get(field) or "") for field in ("workflow_updated_at", "workflow_updated_by", "updated_by", "automatic_problem_status", "automatic_problem_at")},
        }
        for key, value in source.items()
        if isinstance(value, dict) and str(key or "").strip()
    }


_PRAGUE_TZ = ZoneInfo("Europe/Prague")


def _now_dt() -> datetime:
    return datetime.now(_PRAGUE_TZ)


def _now() -> str:
    return _now_dt().strftime("%d.%m.%Y %H:%M:%S")


def _today_iso() -> str:
    return _now_dt().date().isoformat()


def _run_is_stale(data: dict[str, Any], max_minutes: int = 10) -> bool:
    if not data.get("running"):
        return False
    started = str(data.get("started_at") or "").strip()
    if not started:
        return True
    try:
        started_dt = datetime.strptime(started, "%d.%m.%Y %H:%M:%S").replace(tzinfo=_PRAGUE_TZ)
    except ValueError:
        return True
    return (_now_dt() - started_dt).total_seconds() > max_minutes * 60


def _date_from_display(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return datetime.strptime(text[:10], "%d.%m.%Y").date().isoformat()
    except ValueError:
        return ""


def _default_state() -> dict[str, Any]:
    return {
        "running": False,
        "started_at": None,
        "finished_at": None,
        "error": None,
        "progress": {"percent": 0, "phase": "Připraveno", "eta_seconds": 0},
        "sources": {
            "tirbazar": {"state": "idle", "status": "Čekám na synchronizaci", "detail": "Kancelářský agent / TIRBazar SQL"},
            "uniqa": {"state": "idle", "status": "Čekám na synchronizaci", "detail": "AIV / Denní POV / Aktivní"},
            "allianz": {"state": "idle", "status": "Čekám na synchronizaci", "detail": "Flotilové PDF"},
        },
        "summary": {"active": 0, "ok_total": 0, "ok_uniqa": 0, "ok_allianz": 0, "missing": 0, "absent_insured": 0, "absent_uninsured": 0, "deposit": 0, "sold_uniqa": 0, "extra_uniqa": 0},
        "results": [],
        "audit": {},
        "changes": {"count": 0, "items": [], "summary_delta": {}, "compared_to": None},
        "annotations": {},
        "csv_available": False,
        "synced_at": None,
        "agent": None,
        "_command": None,
        "_vehicle_lookup": None,
        "_audit_export": None,
    }


def _db_init_uncached(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_state (
            id INTEGER PRIMARY KEY,
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_history (
            id BIGSERIAL PRIMARY KEY,
            checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TEXT,
            finished_at TEXT,
            summary JSONB NOT NULL,
            results JSONB NOT NULL,
            error TEXT,
            alert_sent BOOLEAN NOT NULL DEFAULT FALSE,
            changes JSONB NOT NULL DEFAULT '{}'::jsonb,
            daily_date DATE
        )
    """)
    cur.execute("ALTER TABLE denni_pov_history ADD COLUMN IF NOT EXISTS changes JSONB NOT NULL DEFAULT '{}'::jsonb")
    cur.execute("ALTER TABLE denni_pov_history ADD COLUMN IF NOT EXISTS daily_date DATE")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS denni_pov_history_daily_date_uidx ON denni_pov_history (daily_date) WHERE daily_date IS NOT NULL")
    # Neměnný audit každého dokončeného běhu. Denní historie se může během dne
    # aktualizovat, ale tento log se nikdy nepřepisuje.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_run_history (
            id BIGSERIAL PRIMARY KEY,
            checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TEXT,
            finished_at TEXT,
            summary JSONB NOT NULL,
            results JSONB NOT NULL,
            error TEXT,
            changes JSONB NOT NULL DEFAULT '{}'::jsonb
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS denni_pov_run_history_checked_idx ON denni_pov_run_history (checked_at DESC)")
    cur.execute("ALTER TABLE denni_pov_run_history ADD COLUMN IF NOT EXISTS run_id TEXT")
    cur.execute("ALTER TABLE denni_pov_run_history ADD COLUMN IF NOT EXISTS source_snapshot BYTEA")
    cur.execute("ALTER TABLE denni_pov_run_history ADD COLUMN IF NOT EXISTS snapshot_sha256 TEXT")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS denni_pov_run_history_run_id_uidx ON denni_pov_run_history(run_id) WHERE run_id IS NOT NULL")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_annotations (
            vehicle_key TEXT PRIMARY KEY,
            note TEXT NOT NULL DEFAULT '',
            workflow_status TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_annotation_history (
            id BIGSERIAL PRIMARY KEY,
            vehicle_key TEXT NOT NULL,
            vin TEXT NOT NULL DEFAULT '',
            spz TEXT NOT NULL DEFAULT '',
            vehicle TEXT NOT NULL DEFAULT '',
            original_status TEXT NOT NULL DEFAULT '',
            old_workflow_status TEXT NOT NULL DEFAULT '',
            new_workflow_status TEXT NOT NULL DEFAULT '',
            old_note TEXT NOT NULL DEFAULT '',
            new_note TEXT NOT NULL DEFAULT '',
            changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            changed_at_text TEXT NOT NULL DEFAULT ''
        )
    """)
    # Additive migration: historical authors remain unknown, never fabricated.
    for column in ("workflow_updated_at", "workflow_updated_by", "updated_by", "automatic_problem_status", "automatic_problem_at"):
        cur.execute(f"ALTER TABLE denni_pov_annotations ADD COLUMN IF NOT EXISTS {column} TEXT NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE denni_pov_annotation_history ADD COLUMN IF NOT EXISTS changed_by TEXT NOT NULL DEFAULT ''")
    cur.execute("CREATE INDEX IF NOT EXISTS denni_pov_annotation_history_key_idx ON denni_pov_annotation_history (vehicle_key, id DESC)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS denni_pov_vehicle_technical (
            vin TEXT PRIMARY KEY,
            data JSONB NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)



def _db_init(cur) -> None:
    """Initialize the schema once per web process, not on every state poll."""
    global _db_schema_ready
    if _db_schema_ready:
        return
    with _db_init_lock:
        if _db_schema_ready:
            return
        _db_init_uncached(cur)
        # Commit before publishing the process-wide flag so another thread can
        # immediately use the tables from its own connection.
        cur.connection.commit()
        _db_schema_ready = True


def _db_load() -> dict[str, Any] | None:
    if not _DATABASE_URL:
        return None
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("SELECT payload FROM denni_pov_state WHERE id = 1")
                row = cur.fetchone()
                conn.commit()
                if row:
                    payload = row[0]
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    if isinstance(payload, dict):
                        return payload
    except Exception as exc:
        print(f"Render Postgres load fallback: {exc}")
    return None


def _db_save(data: dict[str, Any]) -> bool:
    if not _DATABASE_URL:
        return False
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    INSERT INTO denni_pov_state (id, payload, updated_at)
                    VALUES (1, %s::jsonb, NOW())
                    ON CONFLICT (id)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
                """, (json.dumps(data, ensure_ascii=False),))
                conn.commit()
        return True
    except Exception as exc:
        print(f"Render Postgres save fallback: {exc}")
        return False


def _merge_change_items(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = list(existing or [])
    seen = {
        (
            str(item.get("type") or ""),
            str(item.get("key") or ""),
            str(item.get("old_status") or item.get("old_spz") or ""),
            str(item.get("new_status") or item.get("new_spz") or ""),
        )
        for item in merged
    }
    for item in incoming or []:
        signature = (
            str(item.get("type") or ""),
            str(item.get("key") or ""),
            str(item.get("old_status") or item.get("old_spz") or ""),
            str(item.get("new_status") or item.get("new_spz") or ""),
        )
        if signature not in seen:
            clean = dict(item)
            clean["detected_at"] = clean.get("detected_at") or _now()
            merged.append(clean)
            seen.add(signature)
    return merged


def _daily_history_existing(day_iso: str) -> dict[str, Any] | None:
    if not _DATABASE_URL:
        return None
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT id, changes, started_at, finished_at
                    FROM denni_pov_history
                    WHERE daily_date = %s
                    LIMIT 1
                """, (day_iso,))
                row = cur.fetchone()
                conn.commit()
        if not row:
            return None
        return {
            "id": row[0],
            "changes": row[1] if isinstance(row[1], dict) else {},
            "started_at": row[2] or "",
            "finished_at": row[3] or "",
        }
    except Exception as exc:
        print(f"Daily history load failed: {exc}")
        return None


def _history_save_daily(data: dict[str, Any], alert_sent: bool) -> dict[str, Any]:
    day_iso = _today_iso()
    existing = _daily_history_existing(day_iso) or {}
    old_changes = existing.get("changes") if isinstance(existing.get("changes"), dict) else {}
    new_changes = data.get("changes") if isinstance(data.get("changes"), dict) else {}
    merged_items = _merge_change_items(old_changes.get("items") or [], new_changes.get("items") or [])
    daily_changes = {
        "count": len(merged_items),
        "items": merged_items,
        "summary_delta": new_changes.get("summary_delta") or old_changes.get("summary_delta") or {},
        "compared_to": old_changes.get("compared_to") or new_changes.get("compared_to"),
        "day": day_iso,
    }
    data["changes"] = daily_changes

    if not _DATABASE_URL:
        return daily_changes
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    INSERT INTO denni_pov_history
                        (daily_date, started_at, finished_at, summary, results, error, alert_sent, changes)
                    VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s::jsonb)
                    ON CONFLICT (daily_date) WHERE daily_date IS NOT NULL
                    DO UPDATE SET
                        checked_at = NOW(),
                        started_at = COALESCE(denni_pov_history.started_at, EXCLUDED.started_at),
                        finished_at = EXCLUDED.finished_at,
                        summary = EXCLUDED.summary,
                        results = EXCLUDED.results,
                        error = EXCLUDED.error,
                        alert_sent = denni_pov_history.alert_sent OR EXCLUDED.alert_sent,
                        changes = EXCLUDED.changes
                """, (
                    day_iso,
                    existing.get("started_at") or data.get("started_at"),
                    data.get("finished_at"),
                    json.dumps(data.get("summary") or {}, ensure_ascii=False),
                    json.dumps(data.get("results") or [], ensure_ascii=False),
                    data.get("error"),
                    alert_sent,
                    json.dumps(daily_changes, ensure_ascii=False),
                ))
                conn.commit()
    except Exception as exc:
        print(f"Daily history save failed: {exc}")
        if _transaction_connection.get() is not None:
            raise PersistenceUnavailable(_safe_db_error(exc)) from exc
    return daily_changes

def _run_history_last_successful() -> dict[str, Any] | None:
    """Poslední dokončený úspěšný běh. Používá se jako pevná srovnávací základna."""
    if not _DATABASE_URL:
        return None
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT started_at, finished_at, summary, results, changes
                    FROM denni_pov_run_history
                    WHERE COALESCE(error, '') = ''
                    ORDER BY id DESC
                    LIMIT 1
                """)
                row = cur.fetchone()
                conn.commit()
        if not row:
            return None
        return {
            "started_at": row[0] or "",
            "finished_at": row[1] or "",
            "summary": row[2] if isinstance(row[2], dict) else {},
            "results": row[3] if isinstance(row[3], list) else [],
            "changes": row[4] if isinstance(row[4], dict) else {},
        }
    except Exception as exc:
        print(f"Run history load failed: {exc}")
        if _transaction_connection.get() is not None:
            raise PersistenceUnavailable(_safe_db_error(exc)) from exc
        return None


def _run_history_save(data: dict[str, Any]) -> None:
    """Uloží neměnný snapshot každého dokončeného běhu."""
    if not _DATABASE_URL:
        return
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    INSERT INTO denni_pov_run_history
                        (started_at, finished_at, summary, results, error, changes, run_id, source_snapshot, snapshot_sha256)
                    VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s::jsonb, %s, %s, %s)
                    ON CONFLICT (run_id) WHERE run_id IS NOT NULL DO NOTHING
                """, (
                    data.get("started_at"),
                    data.get("finished_at"),
                    json.dumps(data.get("summary") or {}, ensure_ascii=False),
                    json.dumps(data.get("results") or [], ensure_ascii=False),
                    data.get("error"),
                    json.dumps(data.get("changes") or {}, ensure_ascii=False),
                    data.get("run_id") or None,
                    gzip.compress(json.dumps(data.get("_source_snapshot") or {}, ensure_ascii=False).encode()),
                    hashlib.sha256(json.dumps(data.get("_source_snapshot") or {}, ensure_ascii=False).encode()).hexdigest(),
                ))
                conn.commit()
    except Exception as exc:
        print(f"Run history save failed: {exc}")
        if _transaction_connection.get() is not None:
            raise PersistenceUnavailable(_safe_db_error(exc)) from exc


def _vehicle_run_history(vin: str, limit: int = 60) -> list[dict[str, Any]]:
    """Audit jednoho VIN napříč skutečnými dokončenými běhy."""
    if not _DATABASE_URL:
        return []
    vin = str(vin or "").strip().upper()
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT id, checked_at, finished_at,
                        COALESCE((SELECT jsonb_agg(item) FROM jsonb_array_elements(results) item
                                  WHERE upper(item->>'vin') = %s), '[]'::jsonb)
                    FROM denni_pov_run_history
                    ORDER BY id DESC
                    LIMIT %s
                """, (vin, max(1, min(limit, 365)),))
                runs = cur.fetchall()
                conn.commit()
        audit = []
        for run_id, checked_at, finished_at, results in runs:
            rows = results if isinstance(results, list) else []
            row = next((r for r in rows if isinstance(r, dict)
                        and str(r.get("vin") or "").strip().upper() == vin), None)
            audit.append({
                "run_id": run_id,
                "checked_at": checked_at.isoformat() if checked_at else "",
                "finished_at": finished_at or "",
                "present": row is not None,
                "status": str((row or {}).get("status_raw") or (row or {}).get("status") or ""),
                "spz": str((row or {}).get("spz_tir") or (row or {}).get("spz_uniqa") or ""),
                "vehicle": str((row or {}).get("vozidlo") or ""),
                "detail": str((row or {}).get("detail") or ""),
                "row": row or None,
            })
        return audit
    except Exception as exc:
        print(f"Vehicle run history failed: {exc}")
        return []


def _history_load(limit: int = 100) -> list[dict[str, Any]]:
    if not _DATABASE_URL:
        return []
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT id, checked_at, started_at, finished_at, summary, error, alert_sent, changes, daily_date
                    FROM denni_pov_history
                    ORDER BY COALESCE(daily_date, checked_at::date) DESC, id DESC
                    LIMIT %s
                """, (max(1, min(limit, 500)),))
                rows = cur.fetchall()
                conn.commit()
        return [
            {
                "id": row[0],
                "checked_at": row[1].astimezone(ZoneInfo("Europe/Prague")).strftime("%d.%m.%Y %H:%M:%S") if row[1] else "",
                "started_at": row[2] or "",
                "finished_at": row[3] or "",
                "summary": row[4] if isinstance(row[4], dict) else {},
                "error": row[5] or "",
                "alert_sent": bool(row[6]),
                "changes": row[7] if isinstance(row[7], dict) else {},
                "day": row[8].isoformat() if row[8] else "",
            }
            for row in rows
        ]
    except Exception as exc:
        print(f"History load failed: {exc}")
        return []


def _annotations_load_strict(legacy: dict[str, Any] | None = None) -> dict[str, dict[str, str]]:
    legacy_clean = _normalize_annotations(legacy)
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)

                # One-time / safety migration of any legacy in-state annotations.
                for vehicle_key, value in legacy_clean.items():
                    cur.execute("""
                        INSERT INTO denni_pov_annotations (vehicle_key, note, workflow_status, updated_at)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (vehicle_key) DO NOTHING
                    """, (
                        vehicle_key,
                        value.get("note", "")[:2000],
                        value.get("workflow_status", "")[:50],
                        value.get("updated_at") or _now(),
                    ))

                cur.execute("""
                    SELECT vehicle_key, note, workflow_status, updated_at, workflow_updated_at, workflow_updated_by, updated_by, automatic_problem_status, automatic_problem_at
                    FROM denni_pov_annotations
                """)
                rows = cur.fetchall()
                conn.commit()

        return {
            str(row[0]).strip().upper(): {
                "note": row[1] or "",
                "workflow_status": row[2] or "",
                "updated_at": row[3] or "",
                "workflow_updated_at": row[4] or "",
                "workflow_updated_by": row[5] or "",
                "updated_by": row[6] or "",
                "automatic_problem_status": row[7] or "",
                "automatic_problem_at": row[8] or "",
            }
            for row in rows
        }
    except PersistenceUnavailable:
        raise
    except Exception as exc:
        raise PersistenceUnavailable(_safe_db_error(exc)) from exc


def _annotations_load(legacy: dict[str, Any] | None = None) -> dict[str, dict[str, str]]:
    """Best-effort read for rendering; durable writes never use this fallback."""
    try:
        return _annotations_load_strict(legacy)
    except PersistenceUnavailable as exc:
        print(f"Annotations read fallback: {exc}")
        return _normalize_annotations(legacy)


def _reconcile_current_workflow(rows: list[dict[str, Any]]) -> None:
    """Close obsolete handling after a complete successful check, preserving audit."""
    current = {_result_key(row): row for row in rows}
    actor = "SYSTÉM – automatická kontrola"
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("SELECT vehicle_key FROM denni_pov_annotations WHERE workflow_status <> '' ORDER BY vehicle_key")
                keys = [row[0] for row in cur.fetchall()]
                for key in keys:
                    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
                    cur.execute("SELECT note, workflow_status, automatic_problem_status FROM denni_pov_annotations WHERE vehicle_key = %s", (key,))
                    saved = cur.fetchone()
                    if not saved or not saved[1]:
                        continue
                    row = current.get(key)
                    if not row or str(row.get("status_raw") or "").upper() == "NELZE OVĚŘIT":
                        continue
                    meta = {"workflow_status": saved[1], "automatic_problem_status": saved[2]}
                    raw = str(row.get("status_raw") or row.get("status") or "").upper()
                    if current_workflow_status(row, meta):
                        # Bind legacy decisions to this issue without inventing an author.
                        cur.execute("UPDATE denni_pov_annotations SET automatic_problem_status = %s WHERE vehicle_key = %s", (raw, key))
                        continue
                    stamp = _now_dt().isoformat(timespec="seconds")
                    cur.execute("""
                        UPDATE denni_pov_annotations SET workflow_status = '',
                            automatic_problem_status = '', automatic_problem_at = '',
                            updated_at = %s, updated_by = %s WHERE vehicle_key = %s
                    """, (stamp, actor, key))
                    cur.execute("""
                        INSERT INTO denni_pov_annotation_history
                            (vehicle_key, vin, spz, vehicle, original_status,
                             old_workflow_status, new_workflow_status,
                             old_note, new_note, changed_at_text, changed_by)
                        VALUES (%s, %s, %s, %s, %s, %s, '', %s, %s, %s, %s)
                    """, (key, str(row.get("vin") or (key if not key.startswith("SPZ:") else "")),
                          str(row.get("spz_tir") or row.get("spz_uniqa") or ""),
                          str(row.get("vozidlo") or ""), raw or "MIMO AKTUÁLNÍ VÝSLEDKY",
                          saved[1], saved[0], saved[0], stamp, actor))
            conn.commit()
    except Exception as exc:
        raise PersistenceUnavailable(_safe_db_error(exc)) from exc



def _annotation_save(vehicle_key: str, note: str, workflow_status: str,
                     snapshot: dict[str, Any] | None = None, actor: str = "") -> dict[str, str]:
    """Atomically save the annotation and append an audit event under a per-key lock."""
    if workflow_status not in ALLOWED_STATUSES or not actor:
        raise ValueError("Stav vyžaduje platnou identitu autora.")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                # Also serializes concurrent first writes, before a row exists.
                cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (vehicle_key,))
                cur.execute(
                    "SELECT note, workflow_status, workflow_updated_at, workflow_updated_by, updated_at, updated_by, automatic_problem_status, automatic_problem_at FROM denni_pov_annotations WHERE vehicle_key = %s",
                    (vehicle_key,),
                )
                old = cur.fetchone() or ("", "", "", "", "", "", "", "")
                changed = old[0] != note or old[1] != workflow_status
                stamp = _now_dt().isoformat(timespec="seconds")
                status_changed = old[1] != workflow_status and not (old[1] in FOLLOWUP_STATUSES and workflow_status in FOLLOWUP_STATUSES) and not (is_manual_ok({"workflow_status": old[1]}) and is_manual_ok({"workflow_status": workflow_status}))
                meta = {"note": note, "workflow_status": workflow_status,
                        "updated_at": stamp if changed else old[4],
                        "updated_by": actor if changed else old[5],
                        "workflow_updated_at": stamp if status_changed else old[2],
                        "workflow_updated_by": actor if status_changed else old[3],
                        "automatic_problem_status": str(snapshot.get("status_raw") or "").upper(),
                        "automatic_problem_at": stamp if status_changed else old[7]}
                # Keep an empty tombstone on reset so old cached annotations cannot
                # resurrect a decision via the legacy ON CONFLICT DO NOTHING import.
                cur.execute("""
                    INSERT INTO denni_pov_annotations
                        (vehicle_key, note, workflow_status, updated_at, updated_by, workflow_updated_at, workflow_updated_by, automatic_problem_status, automatic_problem_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (vehicle_key) DO UPDATE SET
                        note = EXCLUDED.note, workflow_status = EXCLUDED.workflow_status,
                        updated_at = EXCLUDED.updated_at, updated_by = EXCLUDED.updated_by,
                        workflow_updated_at = EXCLUDED.workflow_updated_at,
                        workflow_updated_by = EXCLUDED.workflow_updated_by,
                        automatic_problem_status = EXCLUDED.automatic_problem_status,
                        automatic_problem_at = EXCLUDED.automatic_problem_at
                """, (vehicle_key, note, workflow_status, meta["updated_at"], meta["updated_by"],
                      meta["workflow_updated_at"], meta["workflow_updated_by"], meta["automatic_problem_status"], meta["automatic_problem_at"]))
                if changed:
                    cur.execute("""
                        INSERT INTO denni_pov_annotation_history
                            (vehicle_key, vin, spz, vehicle, original_status,
                             old_workflow_status, new_workflow_status,
                             old_note, new_note, changed_at_text, changed_by)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """, (vehicle_key, str(snapshot.get("vin") or ""),
                          str(snapshot.get("spz_tir") or snapshot.get("spz_uniqa") or ""),
                          str(snapshot.get("vozidlo") or ""),
                          str(snapshot.get("status_raw") or snapshot.get("status") or ""),
                          old[1], workflow_status, old[0], note, stamp, actor))
                conn.commit()
                return meta
    except PersistenceUnavailable:
        raise
    except Exception as exc:
        raise PersistenceUnavailable(_safe_db_error(exc)) from exc


def _annotation_history_load(limit: int = 300) -> list[dict[str, Any]]:
    if not _DATABASE_URL:
        return []
    try:
        with _db_connect() as conn:
            with conn.cursor() as cur:
                _db_init(cur)
                cur.execute("""
                    SELECT vehicle_key, vin, spz, vehicle, original_status,
                           old_workflow_status, new_workflow_status,
                           old_note, new_note, changed_at_text, changed_by
                    FROM denni_pov_annotation_history
                    ORDER BY id DESC
                    LIMIT %s
                """, (max(1, min(limit, 1000)),))
                rows = cur.fetchall()

                # Current annotations are also included even if they predate the audit table.
                cur.execute("""
                    SELECT vehicle_key, note, workflow_status, updated_at, workflow_updated_at, workflow_updated_by, updated_by, automatic_problem_status, automatic_problem_at
                    FROM denni_pov_annotations
                """)
                current_rows = cur.fetchall()
                conn.commit()

        history = [{
            "vehicle_key": row[0] or "",
            "vin": row[1] or "",
            "spz": row[2] or "",
            "vehicle": row[3] or "",
            "original_status": row[4] or "",
            "old_workflow_status": row[5] or "",
            "new_workflow_status": row[6] or "",
            "old_note": row[7] or "",
            "new_note": row[8] or "",
            "changed_at": row[9] or "",
            "changed_by": row[10] or "",
            "source": "history",
        } for row in rows]

        keys_in_history = {str(item.get("vehicle_key") or "") for item in history}
        for vehicle_key, note, workflow_status, updated_at, workflow_at, workflow_by, updated_by, problem_status, problem_at in current_rows:
            if (note or workflow_status) and str(vehicle_key or "") not in keys_in_history:
                history.append({
                    "vehicle_key": vehicle_key or "",
                    "vin": vehicle_key if not str(vehicle_key or "").startswith("SPZ:") else "",
                    "spz": str(vehicle_key or "")[4:] if str(vehicle_key or "").startswith("SPZ:") else "",
                    "vehicle": "",
                    "original_status": "",
                    "old_workflow_status": "",
                    "new_workflow_status": workflow_status or "",
                    "old_note": "",
                    "new_note": note or "",
                    "changed_at": updated_at or "",
                    "changed_by": updated_by or "",
                    "source": "current",
                })
        def history_time(item):
            value = str(item.get("changed_at") or "")
            try:
                return datetime.fromisoformat(value).timestamp()
            except ValueError:
                try:
                    return datetime.strptime(value, "%d.%m.%Y %H:%M:%S").replace(tzinfo=_PRAGUE_TZ).timestamp()
                except ValueError:
                    return 0
        history.sort(key=history_time, reverse=True)
        return history[:max(1, min(limit, 1000))]
    except Exception as exc:
        print(f"Annotation history load failed: {exc}")
        return []

def _load_state() -> dict[str, Any]:
    # PostgreSQL is the sole authoritative state store. Never load stale disk data.
    if not _DATABASE_URL:
        raise PersistenceUnavailable("PostgreSQL není nakonfigurováno.")
    data = _db_load()
    if data is None:
        raise PersistenceUnavailable("PostgreSQL není dostupné nebo neobsahuje hlavní stav. Starý soubor nelze použít.")
    base = _default_state()
    base.update(data)
    if not isinstance(base.get("sources"), dict): base["sources"] = _default_state()["sources"]
    if not isinstance(base.get("summary"), dict): base["summary"] = _default_state()["summary"]
    if not isinstance(base.get("results"), list): base["results"] = []
    if not isinstance(base.get("changes"), dict): base["changes"] = _default_state()["changes"]
    if not isinstance(base.get("annotations"), dict): base["annotations"] = {}
    if not isinstance(base.get("progress"), dict): base["progress"] = _default_state()["progress"]
    return base


def _save_state(data: dict[str, Any]) -> None:
    # Failed writes must not be reported as successful or stored on ephemeral disk.
    if not _db_save(data):
        raise PersistenceUnavailable("Uložení do PostgreSQL selhalo; žádná náhradní kopie nebyla použita.")


def _result_key(row: dict[str, Any]) -> str:
    vin = str(row.get("vin") or "").strip().upper()
    spz = str(row.get("spz_tir") or row.get("spz_uniqa") or "").strip().upper()
    return vin or f"SPZ:{spz}"


def _compare_runs(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    prev_rows = {_result_key(r): r for r in (previous.get("results") or []) if _result_key(r)}
    curr_rows = {_result_key(r): r for r in (current.get("results") or []) if _result_key(r)}
    items: list[dict[str, Any]] = []

    def vehicle_payload(row: dict[str, Any]) -> dict[str, str]:
        return {
            "vin": str(row.get("vin") or ""),
            "spz": str(row.get("spz_tir") or row.get("spz_uniqa") or ""),
            "vozidlo": str(row.get("vozidlo") or ""),
        }

    for key, row in curr_rows.items():
        old = prev_rows.get(key)
        if old is None:
            items.append({"type": "NEW", "key": key, **vehicle_payload(row), "new_status": str(row.get("status_raw") or row.get("status") or "")})
            continue

        old_status = str(old.get("status_raw") or old.get("status") or "")
        new_status = str(row.get("status_raw") or row.get("status") or "")
        old_spz = str(old.get("spz_tir") or old.get("spz_uniqa") or "")
        new_spz = str(row.get("spz_tir") or row.get("spz_uniqa") or "")

        if old_status != new_status:
            items.append({
                "type": "STATUS",
                "key": key,
                **vehicle_payload(row),
                "old_status": old_status,
                "new_status": new_status,
            })
        if old_spz != new_spz:
            items.append({
                "type": "SPZ",
                "key": key,
                **vehicle_payload(row),
                "old_spz": old_spz,
                "new_spz": new_spz,
            })

    for key, row in prev_rows.items():
        if key not in curr_rows:
            items.append({"type": "REMOVED", "key": key, **vehicle_payload(row), "old_status": str(row.get("status_raw") or row.get("status") or "")})

    prev_summary = previous.get("summary") or {}
    curr_summary = current.get("summary") or {}
    summary_delta = {}
    for field in ("active", "ok_total", "missing", "absent_insured", "absent_uninsured", "deposit", "sold_uniqa", "extra_uniqa"):
        old_value = int(prev_summary.get(field) or 0)
        new_value = int(curr_summary.get(field) or 0)
        if old_value != new_value:
            summary_delta[field] = {"from": old_value, "to": new_value, "delta": new_value - old_value}

    return {
        "count": len(items),
        "items": items,
        "summary_delta": summary_delta,
        "compared_to": previous.get("finished_at") or previous.get("synced_at"),
    }


def _same_local_day(value: Any, day_iso: str) -> bool:
    return _date_from_display(value) == day_iso


def _public_state(data: dict[str, Any], strict_annotations: bool = False) -> dict[str, Any]:
    public = dict(data)
    from data_freshness import snapshot_freshness
    public['freshness'] = snapshot_freshness(data)
    public.pop("_command", None)
    public.pop("_source_snapshot", None)
    public.pop("_last_good", None)
    public.pop("annotations", None)
    public.pop("sql_technical", None)
    # Full OID audits belong only to the owner-bound export. Repeating megabytes
    # of audit data in the dashboard's two-second polling stalls small instances.
    public.pop("audit", None)
    public.pop("_audit_export_snapshot", None)
    annotations = (_annotations_load_strict(data.get("annotations")) if strict_annotations
                   else _annotations_load(data.get("annotations")))
    rows = []
    for original in data.get("results") or []:
        row = dict(original)
        if str(row.get("status_raw") or "").upper() == "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ":
            row["detail"] = "Vykoupené, nepřítomné, ale pojištěné – správný stav je NEPOJIŠTĚNO."
        meta = annotations.get(_result_key(row), {})
        row["note"] = str(meta.get("note") or "")
        row["workflow_status"] = current_workflow_status(row, meta)
        row["workflow_updated_at"] = str(meta.get("workflow_updated_at") or "") if row["workflow_status"] else ""
        row["workflow_updated_by"] = str(meta.get("workflow_updated_by") or "") if row["workflow_status"] else ""
        # Backwards-compatible field; historical findings never override current data.
        row["open_problem_status"] = ""
        if row["note"]:
            row["original_detail"] = row.get("detail", "")
            row["detail"] = row["note"]
        if row["workflow_status"]:
            row["original_status"] = row.get("status", "")
            # Workflow is a separate field; never replace the insurance verdict.
        rows.append(row)
    public["results"] = rows
    summary = dict(data.get("summary") or {})

    # Veřejný souhrn se počítá z aktuálních řádků, nikoli z historicky
    # uložených agregací. Tím se čísla na dashboardu, API a ve filtrech
    # nemohou rozcházet ani po změně pravidel počítání.
    raw_counts = Counter(str(row.get("status_raw") or "").upper() for row in rows)
    active_statuses = {
        "OK",
        "CHYBÍ V UNIQA",
        "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ",
        "NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ",
        "SPZ NESOUHLASÍ",
        "DVOJÍ POJIŠTĚNÍ",
        "NELZE OVĚŘIT",
    }
    source_active = (data.get("summary") or {}).get("active")
    try:
        summary["active"] = int(source_active)
    except (TypeError, ValueError):
        summary["active"] = sum(
            1 for row in rows
            if str(row.get("status_raw") or "").upper() in active_statuses
        )
    if rows and all(isinstance(row.get("pov_active"), bool) for row in rows):
        summary["active"] = sum(row["pov_active"] for row in rows)
    summary["ok_total"] = raw_counts.get("OK", 0)
    summary["absent_uninsured"] = raw_counts.get("NEPŘÍTOMNÉ, ALE NEPOJIŠTĚNÉ", 0)
    summary["deposit"] = raw_counts.get("NEPOJIŠTĚNO, ALE DEPOZIT", 0)
    summary["deposit_insured"] = raw_counts.get("DEPOZIT, ALE POJIŠTĚNÉ", 0)
    summary["spz_mismatch"] = raw_counts.get("SPZ NESOUHLASÍ", 0)
    summary["double_insured"] = sum(1 for row in rows if str(row.get("status_raw") or "").upper() == "DVOJÍ POJIŠTĚNÍ" and not is_handled(row))
    summary["unverified"] = raw_counts.get("NELZE OVĚŘIT", 0)

    resolved_statuses = ALLOWED_STATUSES - {""}
    issue_statuses = {
        "CHYBÍ V UNIQA",
        "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ",
        "PRODANÉ, ALE POJIŠTĚNÉ",
        "NAVÍC V UNIQA",
        "NAVÍC V ALLIANZ",
        "DVOJÍ POJIŠTĚNÍ",
        "DEPOZIT, ALE POJIŠTĚNÉ",
        "SPZ NESOUHLASÍ",
        "NELZE OVĚŘIT",
    }

    resolved_issue_rows = [
        row for row in rows
        if str(row.get("status_raw") or "").upper() in issue_statuses
        and is_manual_ok(row)
    ]
    # Manual approvals remain separate from objective insurance counts.
    resolved_active_rows = [
        row for row in resolved_issue_rows
        if str(row.get("status_raw") or "").upper() in {
            "CHYBÍ V UNIQA",
            "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ",
            "DVOJÍ POJIŠTĚNÍ",
        }
    ]
    # Manual resolution is NOT evidence of valid insurance. It cannot turn an
    # objectively uninsured vehicle into one marked as insured.
    summary["resolved_active"] = len(resolved_active_rows)

    summary["missing"] = sum(
        1 for row in rows
        if str(row.get("status_raw") or "").upper() == "CHYBÍ V UNIQA"
        and str(row.get("workflow_status") or "").upper() not in resolved_statuses
    )
    summary["absent_insured"] = sum(
        1 for row in rows
        if str(row.get("status_raw") or "").upper() == "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ"
        and not is_handled(row)
    )
    summary["sold_uniqa"] = sum(
        1 for row in rows
        if str(row.get("status_raw") or "").upper() == "PRODANÉ, ALE POJIŠTĚNÉ"
        and str(row.get("workflow_status") or "").upper() not in resolved_statuses
    )
    summary["extra_uniqa"] = sum(
        1 for row in rows
        if str(row.get("status_raw") or "").upper() in {"NAVÍC V UNIQA", "NAVÍC V ALLIANZ"}
        and str(row.get("workflow_status") or "").upper() not in resolved_statuses
    )
    summary["manual_ok"] = sum(is_manual_ok(row) for row in rows)
    summary["followup"] = sum(is_followup(row) for row in rows)
    summary["new_problems"] = sum(str(row.get("status_raw") or "").upper() in issue_statuses and not is_handled(row) for row in rows)
    public["summary"] = summary
    public["csv_available"] = bool(rows)
    return public


def _normalize_agent_id(value: Any) -> str:
    return re.sub(r"[^A-Z0-9_.-]", "", str(value or "").strip().upper())


def _expected_agent_id() -> str:
    return _normalize_agent_id(os.getenv("DENNI_POV_ALLOWED_AGENT_ID", "VCSERVER"))


def _token_authorized() -> bool:
    expected = os.getenv("SYNC_TOKEN_NEXT", "") or os.getenv("SYNC_TOKEN", "")
    if not expected: return False
    supplied = request.headers.get("Authorization", "")
    if hmac.compare_digest(supplied, f"Bearer {expected}"):
        return True
    try:
        previous = os.getenv('SYNC_TOKEN_PREVIOUS', '') or (os.getenv('SYNC_TOKEN', '') if os.getenv('SYNC_TOKEN_NEXT') else '')
        return bool(previous and time.time() < float(os.getenv('SYNC_TOKEN_PREVIOUS_UNTIL', '0')) and
                    hmac.compare_digest(supplied, f'Bearer {previous}'))
    except ValueError:
        return False


def _authorized() -> bool:
    if not _token_authorized():
        print("POV_AUTH_REJECT reason=token endpoint=" + request.path, flush=True)
        return False
    supplied_agent = _normalize_agent_id(request.headers.get("X-Denni-Pov-Agent", ""))
    expected_agent = _expected_agent_id()
    valid_agent = bool(expected_agent and hmac.compare_digest(supplied_agent, expected_agent))
    if not valid_agent:
        print("POV_AUTH_REJECT reason=agent_id endpoint=" + request.path
              + " supplied=" + (supplied_agent or "EMPTY")
              + " expected=" + (expected_agent or "EMPTY"), flush=True)
    return valid_agent





# Browser session is separate from the bearer-authenticated VCSERVER agent.
_login_attempts = {}
_login_attempt_lock = threading.Lock()

@app.route("/login", methods=["GET", "POST"])
def login():
    # Opening the login page always requires an explicit form submission.
    session.clear()
    personal = personal_accounts_enabled()
    error = ""
    if request.method == "POST":
        user = str(request.form.get("username") or "")
        password = str(request.form.get("password") or "")
        attempt_key = hashlib.sha256((str(request.remote_addr) + ':' + user.casefold()).encode()).hexdigest()
        with _login_attempt_lock:
            now = time.monotonic()
            for key in list(_login_attempts):
                _login_attempts[key] = [stamp for stamp in _login_attempts[key] if now - stamp < 300]
                if not _login_attempts[key]: _login_attempts.pop(key)
            if len(_login_attempts.get(attempt_key, [])) >= 10:
                return jsonify(ok=False,message='Příliš mnoho neúspěšných přihlášení. Zkuste to později.'),429
        if personal:
            identity = authenticate(user, password) if app.secret_key else None
            valid = bool(identity)
            user = identity or ""
        else:
            expected_user = os.getenv("DENNI_POV_WEB_USER", "vanscentre")
            expected_password = os.getenv("DENNI_POV_WEB_PASSWORD", "")
            valid = bool(app.secret_key and expected_password and
                         hmac.compare_digest(user, expected_user) and
                         hmac.compare_digest(password, expected_password))
        if valid:
            with _login_attempt_lock:
                _login_attempts.pop(attempt_key, None)
            session.clear()
            session.permanent = False
            session["denni_pov_authenticated"] = True
            session["denni_pov_username"] = user
            if personal:
                session["denni_pov_account_fingerprint"] = session_fingerprint(user)
            session["denni_pov_login_entry"] = True
            return redirect(url_for("index"))
        with _login_attempt_lock:
            if len(_login_attempts) < 10000:
                _login_attempts.setdefault(attempt_key, []).append(time.monotonic())
        error = "Nesprávné jméno nebo heslo."
    return Response(render_template("login.html", error=error, personal_accounts=personal), mimetype="text/html",
                    headers={"Cache-Control": "no-store"})


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.before_request
def _require_web_auth():
    path = request.path
    if path in {"/health", "/login"} or path.startswith("/static/"):
        return None
    if path in {'/dmsdata', '/dmsdata/'}:
        key = os.getenv('DENNI_POV_EXPORT_TOKEN', '')
        if key and hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + key):
            return None
        import base64
        username = os.getenv("DMSDATA_USERNAME", "data")
        password = os.getenv("DMSDATA_PASSWORD", "")
        auth = request.headers.get("Authorization", "")
        if password and request.method in {"GET", "HEAD"}:
            expected = "Basic " + base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
            if hmac.compare_digest(auth.encode("utf-8"), expected.encode("ascii")):
                return None
    if path.startswith("/api/agent/") or path == "/api/sync":
        return None  # Existing agent bearer + identity authorization.
    if path.startswith("/mcp/") or path in {"/api/assistant/run", "/api/assistant/status"}:
        # Machine API routes enforce their own capability/bearer tokens.
        # Do not redirect MCP JSON-RPC clients to the HTML login page.
        return None
    if path == "/api/state" and request.method == "GET":
        if request.headers.get("Authorization", "").startswith("Bearer ") and _authorized():
            return None
    if (personal_accounts_enabled() and not personal_session_valid(session)):
        session.clear()
    if not app.secret_key or not session.get("denni_pov_authenticated"):
        if path in {"/dmsdata", "/dmsdata/"}:
            return jsonify({"ok": False, "message": "Přihlášení je vyžadováno."}), 401, {"WWW-Authenticate": 'Basic realm="DENNI POV DMS", charset="UTF-8"', "Cache-Control": "no-store"}
        if path.startswith(("/api/", "/download/")):
            return jsonify({"ok": False, "message": "Přihlášení je vyžadováno."}), 401
        return redirect(url_for("login"))
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("Origin", "")
        if origin:
            from urllib.parse import urlparse
            parsed = urlparse(origin)
            if parsed.scheme != "https" or parsed.netloc != request.host:
                return jsonify({"ok": False, "message": "Nepovolený původ požadavku."}), 403
    return None


@app.after_request
def _sensitive_no_cache(response):
    if request.path != "/health":
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
    return response

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    with _lock:
        data = _load_state()
    return jsonify(_public_state(data))


@app.get("/api/vehicle-technical/<vin>")
def api_vehicle_technical(vin: str):
    """Read the saved technical record for a vehicle in the dashboard."""
    vin = re.sub(r"\s+", "", vin).upper()
    if not _KOSTKA_VIN.fullmatch(vin):
        return jsonify({"ok": False, "message": "Neplatné VIN vozidla."}), 400

    with _lock:
        state = _load_state()
        results = state.get("results") or []
    if not any(re.sub(r"\s+", "", str(row.get("vin") or "")).upper() == vin
               for row in results if isinstance(row, dict)):
        return jsonify({"ok": False, "message": "Vozidlo není v aktuálním přehledu."}), 404

    sql = source_record(state, vin)
    if sql:
        return jsonify({"ok": True, "vin": vin, "source": "sql",
                        "source_label": "SQL Vans Centre", "oid": sql.get("oid"),
                        "data": sql["data"],
                        "fetched_at": (state.get("sql_technical") or {}).get("fetched_at") or state.get("finished_at")})
    if sql is None:
        # Keep previously obtained data visible during migration; do not issue
        # new Kostka requests until SQL membership is known.
        try:
            legacy = _kostka_saved(vin)
        except Exception:
            legacy = None
        if legacy and legacy[0]:
            return jsonify({"ok": True, "vin": vin, "source": "kostka",
                            "source_label": "Datová kostka · dříve uložené údaje, SQL zatím neověřeno",
                            "sql_pending": True, "data": legacy[0], "fetched_at": legacy[1]})
        return jsonify({"ok": True, "vin": vin, "source": "unknown",
                        "message": "Zdroj údajů se ověří při příští pravidelné kontrole SQL."})

    configured = bool(_kostka_keys() and _DATABASE_URL)
    if configured:
        _kostka_start(state)
    source = {"source": "kostka", "source_label": "Datová kostka"}
    try:
        saved = _kostka_saved(vin)
    except Exception:
        return jsonify({"ok": False, "message": "Uložené technické údaje teď nejsou dostupné."}), 503
    if saved:
        if saved[0]:
            return jsonify({"ok": True, "vin": vin, "source": "kostka", "source_label": "Datová kostka", "data": saved[0], "fetched_at": saved[1]})
        return jsonify({"ok": True, "vin": vin, **source, "message": "Datová kostka k tomuto VIN nemá technické údaje."})
    message = ("Technické údaje se načítají na pozadí." if configured else
               "API Datové kostky není na serveru nastavené.")
    return jsonify({"ok": True, "vin": vin, **source, "pending": configured, "message": message})


@app.get("/api/history")
def api_history():
    limit = request.args.get("limit", "100")
    try:
        limit_i = int(limit)
    except ValueError:
        limit_i = 100
    return jsonify({"ok": True, "history": _history_load(limit_i)})


@app.get("/api/vehicle-history/<vin>")
def api_vehicle_history(vin: str):
    vin = re.sub(r"\s+", "", str(vin or "")).upper()
    if not _KOSTKA_VIN.fullmatch(vin):
        return jsonify({"ok": False, "message": "Neplatné VIN vozidla."}), 400
    history = _vehicle_run_history(vin, request.args.get("limit", 60, type=int) or 60)
    return jsonify({"ok": True, "vin": vin, "history": history})


@app.get("/api/manual-history")
def api_manual_history():
    limit = request.args.get("limit", "300")
    try:
        limit_i = int(limit)
    except ValueError:
        limit_i = 300
    return jsonify({"ok": True, "history": _annotation_history_load(limit_i)})


@app.post("/api/result-meta")
def api_result_meta():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "persisted": False, "message": "Neplatná data."}), 400

    key = str(payload.get("key") or "").strip().upper()
    if not key:
        return jsonify({"ok": False, "persisted": False, "message": "Chybí identifikace vozidla."}), 400

    note = str(payload.get("note") or "").strip()[:2000]
    workflow_status = str(payload.get("workflow_status") or "").strip().upper()
    if workflow_status not in ALLOWED_STATUSES:
        return jsonify({"ok": False, "persisted": False, "message": "Nepovolený status."}), 400

    # Identity is trusted session data, never accepted from the request body.
    actor = str(session.get("denni_pov_username") or "")
    if not actor:
        return jsonify({"ok": False, "persisted": False, "message": "Pro ruční změnu se znovu přihlaste."}), 401

    # PostgreSQL is authoritative. Never claim success if this write fails.
    with _lock:
        current_data = _load_state()
        snapshot = next(
            (dict(row) for row in (current_data.get("results") or []) if _result_key(row) == key),
            {},
        )
    try:
        if not snapshot:
            return jsonify({"ok": False, "persisted": False, "message": "Vozidlo není v aktuální kontrole."}), 404
        meta = _annotation_save(key, note, workflow_status, snapshot, actor=actor)
    except PersistenceUnavailable as exc:
        print(f"Annotation durable save failed for {key}: {exc}")
        return jsonify({
            "ok": False,
            "persisted": False,
            "storage": "postgres",
            "message": "Status ani poznámka NEBYLY uloženy. Trvalé úložiště PostgreSQL není dostupné.",
            "detail": str(exc),
        }), 503

    # Keep an in-state copy only as a migration/cache aid. It is not the source of truth.
    try:
        with _lock:
            data = _load_state()
            annotations = data.setdefault("annotations", {})
            annotations[key] = meta
            _save_state(data)
    except PersistenceUnavailable as exc:
        print(f"Annotation cache refresh failed after durable save: {exc}")

    return jsonify({
        "ok": True,
        "persisted": True,
        "storage": "postgres",
        "message": "Status a poznámka byly trvale uloženy a jsou sdílené mezi počítači.",
    })

@app.post("/api/vehicle-lookup")
def api_vehicle_lookup():
    payload = request.get_json(silent=True) or {}
    query = re.sub(r"\s+", "", str(payload.get("query") or "")).upper()
    if not query:
        return jsonify({"ok": False, "message": "Zadejte VIN nebo SPZ."}), 400
    is_vin = bool(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", query))
    is_oid = bool(re.fullmatch(r"[0-9]{1,10}", query))
    if not is_vin and not is_oid and not re.fullmatch(r"[A-Z0-9]{4,10}", query):
        return jsonify({"ok": False, "message": "Zadejte platný VIN nebo SPZ."}), 400
    with _lock, _state_transaction():
        data = _load_state()
        # Ruční SQL vyhledávání je živý dotaz do celé databáze TIRBazar.
        # Nikdy nevracíme starý výsledek z cache pro stejné VIN/RZ.
        current_command = data.get("_command") if isinstance(data.get("_command"), dict) else None
        if current_command:
            return jsonify({"ok": False, "status": "busy", "message": "Agent právě zpracovává jiný požadavek. Zkuste to za chvíli."}), 409
        command_id = uuid.uuid4().hex
        data["_vehicle_lookup"] = {"id": command_id, "query": query, "status": "pending", "found": False, "vehicle": None, "error": ""}
        data["_command"] = {"id": command_id, "action": "lookup_vehicle", "query": query, "query_type": "vin" if is_vin else "oid" if is_oid else "spz", "requested_at": _now()}
        _save_state(data)
    return jsonify({"ok": True, "id": command_id, "query": query, "status": "pending", "message": "Požadavek byl odeslán do TIRBazar."}), 202


@app.get("/api/vehicle-lookup/<query>")
def api_vehicle_lookup_status(query: str):
    query = re.sub(r"\s+", "", str(query or "")).upper()
    with _lock, _state_transaction():
        lookup = (_load_state().get("_vehicle_lookup") or {})
    if str(lookup.get("query") or "") != query:
        return jsonify({"ok": False, "status": "unknown", "message": "Požadavek nebyl nalezen."}), 404
    return jsonify({"ok": lookup.get("status") == "done", **lookup})


@app.post("/api/run")
def api_run():
    with _lock, _state_transaction():
        data = _load_state()
        if data.get("running") and not _run_is_stale(data):
            return jsonify({"ok": False, "message": "Kontrola už probíhá."}), 409
        if data.get("running") and _run_is_stale(data):
            data["running"] = False
            data["error"] = "Předchozí kontrola překročila 10 minut a byla automaticky uvolněna."
            data["_command"] = None
        if data.get("_command"):
            return jsonify({"ok": False, "message": "Agent má čekající požadavek. Zkuste to za chvíli."}), 409
        command_id = uuid.uuid4().hex
        data["running"] = True
        data["started_at"] = _now()
        data["finished_at"] = None
        data["error"] = None
        data["progress"] = {"percent": 3, "phase": "Čekám na kancelářský agent", "eta_seconds": 90}
        data["_command"] = {"id": command_id, "action": "run_check", "requested_at": _now(),
                            "audit_no_notifications": bool((request.get_json(silent=True) or {}).get('audit_no_notifications'))}
        data["sources"] = {
            "tirbazar": {"state": "loading", "status": "Čekám na kancelářský agent…", "detail": "TIRBazar SQL je dostupný pouze z interní sítě"},
            "uniqa": {"state": "idle", "status": "Čekám…", "detail": "AIV / Denní POV / Aktivní"},
            "allianz": {"state": "idle", "status": "Čekám…", "detail": "Flotilové PDF"},
        }
        _save_state(data)
    return jsonify({"ok": True, "request_id": command_id, "status": "pending",
                    "started_at": data["started_at"],
                    "message": "Požadavek na kontrolu odeslán kancelářskému agentovi."}), 202


@app.get("/api/agent/command")
def agent_command():
    if not _token_authorized():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    supplied_agent = _normalize_agent_id(request.headers.get("X-Denni-Pov-Agent", ""))
    expected_agent = _expected_agent_id()
    with _lock, _state_transaction():
        data = _load_state()
        verified_agent = _normalize_agent_id((data.get("agent") or {}).get("id"))
        # Jednorázová kompatibilita dovolí staré verzi na VCSERVER stáhnout
        # příkaz, provést vlastní Git aktualizaci a restartovat se. Jakmile se
        # VCSERVER jednou ověří, požadavky bez identity jsou trvale odmítnuty.
        legacy_bootstrap = not supplied_agent and verified_agent != expected_agent
        if not legacy_bootstrap and supplied_agent != expected_agent:
            print("POV_AUTH_REJECT reason=agent_command_id supplied="
                  + (supplied_agent or "EMPTY") + " expected=" + (expected_agent or "EMPTY"), flush=True)
            return jsonify({"ok": False, "message": "Tento počítač není povolený agent."}), 403
        command = data.get("_command")
    return jsonify({"ok": True, "command": command})


@app.post("/api/agent/lookup-result")
def agent_lookup_result():
    if not _authorized(): return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "message": "Neplatná data."}), 400
    command_id = str(payload.get("id") or "").strip()
    if not command_id:
        return jsonify({"ok": False, "message": "Chybí ID požadavku."}), 400
    with _lock, _state_transaction():
        data = _load_state()
        pending = data.get("_vehicle_lookup") if isinstance(data.get("_vehicle_lookup"), dict) else {}
        if str(pending.get("id") or "") != command_id:
            return jsonify({"ok": False, "message": "Požadavek už není aktuální."}), 409
        if isinstance(payload.get('vehicle'), dict):
            from lookup_projection import project_lookup_vehicle
            payload['vehicle']=project_lookup_vehicle(payload['vehicle'], _latest_source_snapshot())
        data["_vehicle_lookup"] = {
            "id": command_id,
            "query": str(payload.get("query") or pending.get("query") or "").strip().upper(),
            "vin": str(payload.get("vin") or pending.get("vin") or "").strip().upper(),
            "status": "done" if not payload.get("error") else "error",
            "found": bool(payload.get("found")),
            "vehicle": payload.get("vehicle") if isinstance(payload.get("vehicle"), dict) else None,
            "error": str(payload.get("error") or ""),
            "finished_at": _now(),
        }
        if isinstance(data.get("_command"), dict) and str(data["_command"].get("id") or "") == command_id:
            data["_command"] = None
        _save_state(data)
    return jsonify({"ok": True})




@app.post("/api/agent/sql-sample-result")
def agent_sql_sample_result():
    if not _authorized():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    command_id = str(payload.get("id") or "").strip()
    with _lock, _state_transaction():
        data = _load_state()
        pending = data.get("_sql_sample") if isinstance(data.get("_sql_sample"), dict) else {}
        startup_diag = command_id == "startup-sql-sample-20261002"
        if not command_id or (not startup_diag and str(pending.get("id") or "") != command_id):
            return jsonify({"ok": False, "message": "Požadavek už není aktuální."}), 409
        error = str(payload.get("error") or "")
        result = {
            "id": command_id,
            "status": "error" if error else "done",
            "rows": payload.get("rows") if isinstance(payload.get("rows"), list) else [],
            "state_columns": payload.get("state_columns") if isinstance(payload.get("state_columns"), list) else [],
            "state_values": payload.get("state_values") if isinstance(payload.get("state_values"), list) else [],
            "sql_diagnostics": payload.get("sql_diagnostics") if isinstance(payload.get("sql_diagnostics"), dict) else {},
            "sql_counts": payload.get("sql_counts") if isinstance(payload.get("sql_counts"), dict) else {},
            "error": error,
            "finished_at": _now(),
        }
        data["_sql_sample"] = result
        if isinstance(data.get("_command"), dict) and str(data["_command"].get("id") or "") == command_id:
            data["_command"] = None
        _save_state(data)
    # TEMP diagnostika: výsledek jde do aplikačního logu, ne do veřejného API.
    print("SQL_SAMPLE_RESULT " + json.dumps({'id':command_id,'status':result['status'],'rows':len(result['rows'])}, ensure_ascii=False), flush=True)
    return jsonify({"ok": True})


@app.post("/api/agent/known-sold-result")
def agent_known_sold_result():
    if not _authorized():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    result = {
        "id": str(payload.get("id") or ""),
        "lines": payload.get("lines") if isinstance(payload.get("lines"), list) else [],
        "error": str(payload.get("error") or ""),
        "finished_at": _now(),
    }
    print("KNOWN_SOLD_RESULT " + json.dumps(result, ensure_ascii=False), flush=True)
    return jsonify({"ok": True})

@app.post("/api/service-diagnostics")
def request_service_diagnostics():
    """Authenticated browser can request a fixed, read-only log snapshot."""
    with _lock, _state_transaction():
        data = _load_state()
        if data.get("_command"):
            return jsonify({"ok": False, "message": "Agent má rozpracovaný požadavek."}), 409
        command_id = uuid.uuid4().hex
        data["_service_diagnostics"] = {"id": command_id, "status": "pending", "requested_at": _now()}
        data["_command"] = {"id": command_id, "action": "service_diagnostics", "requested_at": _now()}
        _save_state(data)
    return jsonify({"ok": True, "status": "pending", "id": command_id}), 202


@app.get("/api/service-diagnostics")
def get_service_diagnostics():
    with _lock, _state_transaction():
        result = (_load_state().get("_service_diagnostics") or {})
    return jsonify({"ok": True, **result})


@app.post("/api/agent/diagnostics-result")
def receive_service_diagnostics():
    if not _authorized():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "message": "Neplatný formát."}), 400
    with _lock, _state_transaction():
        data = _load_state()
        pending = data.get("_service_diagnostics") or {}
        command_id = str(payload.get("id") or "")
        if not command_id or command_id != str(pending.get("id") or ""):
            return jsonify({"ok": False, "message": "Neaktuální požadavek."}), 409
        if str(payload.get("agent") or "").upper() != _expected_agent_id():
            return jsonify({"ok": False, "message": "Neplatná identita agenta."}), 403
        logs = payload.get("logs") if isinstance(payload.get("logs"), list) else []
        data["_service_diagnostics"] = {
            "id": command_id, "status": "ready", "agent": _expected_agent_id(),
            "commit": str(payload.get("commit") or "")[:64],
            "credential_protected": bool(payload.get("credential_protected")),
            "outbox_pending": int(payload.get("outbox_pending") or 0),
            "checked_at": str(payload.get("checked_at") or "")[:40],
            "message": str(payload.get("message") or "")[:300],
            "logs": [{"file": str(item.get("file") or "")[:100],
                      "modified_at": str(item.get("modified_at") or "")[:40],
                      "tail": str(item.get("tail") or "")[-8000:]}
                     for item in logs[:6] if isinstance(item, dict)],
        }
        if isinstance(data.get("_command"), dict) and str(data["_command"].get("id") or "") == command_id:
            data["_command"] = None
        _save_state(data)
    return jsonify({"ok": True})


@app.post("/api/audit-export")
def request_audit_export():
    with _lock, _state_transaction():
        data = _load_state()
        if data.get('_command') and (data.get('_command') or {}).get('action') != 'export_audit':
            return jsonify(ok=False,message='Agent má čekající požadavek.'),409
        archived = _latest_source_snapshot() if '_latest_source_snapshot' in globals() else None
        if archived and archived.get('audit') and archived.get('finished_at'):
            command_id = uuid.uuid4().hex
            view = _public_state(dict(archived, annotations=data.get('annotations') or {}), strict_annotations=True)
            view['audit'] = dict(archived['audit'], results=_public_state(dict(archived, results=archived['audit']['results']), strict_annotations=True)['results'])
            data['_audit_export_snapshot'] = view
            data['_audit_export'] = dict(id=command_id,status='ready',finished_at=archived['finished_at'],ready_epoch=time.time())
            _save_state(data)
            return jsonify(ok=True,id=command_id,status='ready',finished_at=archived['finished_at'])
        pending = data.get("_audit_export") if isinstance(data.get("_audit_export"), dict) else {}
        if pending.get("status") == "pending":
            return jsonify({"ok": True, "status": "pending", "id": pending.get("id")})
        command_id = uuid.uuid4().hex
        data["_audit_export_snapshot"] = None
        data["_audit_export"] = {"id": command_id, "status": "pending", "requested_at": _now()}
        data["_command"] = {"id": command_id, "action": "export_audit", "requested_at": _now()}
        _save_state(data)
    return jsonify({"ok": True, "status": "pending", "id": command_id})


@app.get("/api/audit-export")
def audit_export_status():
    with _lock, _state_transaction():
        data = _load_state()
        pending = data.get("_audit_export") if isinstance(data.get("_audit_export"), dict) else {}
    return jsonify({"ok": True, "id": pending.get("id"), "status": pending.get("status") or "idle", "error": pending.get("error") or ""})


@app.post("/api/agent/audit-result")
def agent_audit_result():
    if not _authorized():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    command_id = str(payload.get("id") or "")
    audit = payload.get("audit") if isinstance(payload.get("audit"), dict) else {}
    snapshot = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else {}
    if not audit.get("sql") or not snapshot.get("finished_at") or snapshot.get("error") or not isinstance(audit.get("results"), list):
        return jsonify({"ok": False, "message": "Audit needs matching completed snapshot."}), 400
    from audit_validation import validate_complete_audit
    try:
        validate_complete_audit(audit)
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 409
    with _lock, _state_transaction():
        data = _load_state()
        pending = data.get("_audit_export") if isinstance(data.get("_audit_export"), dict) else {}
        if str(pending.get("id") or "") != command_id:
            return jsonify({"ok": False, "message": "Požadavek už není aktuální."}), 409
        data["audit"] = {}  # The immutable export snapshot below owns the full audit.
        # Export and dashboard must apply the same persisted manual annotations.
        # Keep raw insurance verdict in status_raw; resolved is a separate workflow field.
        try:
            export_view = _public_state(dict(snapshot, results=audit.get("results") or snapshot.get("results") or [], annotations=data.get("annotations") or {}), strict_annotations=True)
        except PersistenceUnavailable:
            return jsonify({"ok": False, "message": "Nelze ověřit uložené poznámky a ruční stavy v PostgreSQL. Audit odmítnut."}), 503
        export_audit = dict(audit, results=export_view["results"])
        data["_audit_export_snapshot"] = dict(export_view, audit=export_audit)
        data["_audit_export"] = {"id": command_id, "status": "ready", "finished_at": _now(), "ready_epoch": __import__("time").time()}
        if isinstance(data.get("_command"), dict) and str(data["_command"].get("id") or "") == command_id:
            data["_command"] = None
        _save_state(data)
    return jsonify({"ok": True})


@app.post("/api/sync")
def api_sync():
    if not _authorized(): return jsonify({"ok": False, "message": "Unauthorized"}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict): return jsonify({"ok": False, "message": "Neplatná data synchronizace."}), 400
    required = ("sources", "summary", "results")
    if any(key not in payload for key in required): return jsonify({"ok": False, "message": "Synchronizace nemá všechny povinné části."}), 400
    if not isinstance(payload.get("sources"), dict) or not isinstance(payload.get("summary"), dict) or not isinstance(payload.get("results"), list):
        return jsonify({"ok": False, "message": "Neplatný formát synchronizace."}), 400

    final_run = not bool(payload.get("running"))
    if final_run and not payload.get("error"):
        sources = payload["sources"]
        tir = sources.get("tirbazar")
        tir = tir if isinstance(tir, dict) else {}
        source_state = str(tir.get("state") or "").strip().lower()
        summary = payload["summary"]
        results = payload["results"]
        # Fail closed: an empty/failed SQL source must never produce a green check.
        # Do not trust the browser or a cached snapshot as evidence of SQL access.
        active = summary.get("active")
        try:
            active = int(active)
        except (TypeError, ValueError):
            active = 0
        if source_state not in {"ok", "success", "done", "ready", "completed"} or active <= 0 or not results:
            payload["error"] = "Kontrola neprovedena – aktuální a úplná data z TIRBazar SQL nebyla potvrzena."
            payload["summary"] = {}
            payload["results"] = []
    if final_run and not payload.get('error'):
        if int(payload.get('comparison_version') or 0) >= 3 or os.getenv('DENNI_POV_REQUIRE_MANIFEST') == '1':
            from sync_contract import validate_snapshot
            try:
                validate_snapshot(payload)
            except (ValueError, KeyError, TypeError) as exc:
                return jsonify(ok=False, message=str(exc)), 409
    alert_sent = False

    with _lock, _state_transaction():
        previous = _load_state()
        run_id = str(payload.get('run_id') or '')
        payload_agent = payload.get('agent') if isinstance(payload.get('agent'), dict) else {}
        if _normalize_agent_id(payload_agent.get('id')) != _expected_agent_id():
            return jsonify(ok=False, message='Neplatná identita agenta.'), 403
        if final_run and run_id:
            with _db_connect() as conn:
                with conn.cursor() as cur:
                    cur.execute('SELECT 1 FROM denni_pov_run_history WHERE run_id=%s', (run_id,))
                    if cur.fetchone():
                        return jsonify(ok=True, already_received=True, run_id=run_id)
        if run_id and previous.get('run_id') == run_id:
            if not previous.get('running') and previous.get('last_successful_at') and not previous.get('error'):
                return jsonify(ok=True, already_received=True, run_id=run_id)
            if int(payload.get('message_seq') or 0) <= int(previous.get('message_seq') or 0):
                return jsonify(ok=False, message='Starší průběžná zpráva.'), 409
        pending = previous.get("_command") if isinstance(previous.get("_command"), dict) else {}
        pending_check_id = str(pending.get("id") or "") if pending.get("action") == "run_check" else ""
        received_check_id = str(payload.get("check_id") or "").strip()
        # A delayed durable message is archived even after a newer run/request.
        # It must never overwrite the currently published dataset or annotations.
        if final_run and run_id:
            try:
                older = (datetime.strptime(str(payload.get('finished_at') or ''), '%d.%m.%Y %H:%M:%S') <
                         datetime.strptime(str(previous.get('last_successful_at') or ''), '%d.%m.%Y %H:%M:%S'))
            except ValueError:
                older = False
            superseded_request = bool(received_check_id and received_check_id != pending_check_id)
            conflicts_with_pending = bool(pending_check_id and received_check_id != pending_check_id)
            if older or superseded_request or conflicts_with_pending:
                _run_history_save(dict(payload, _source_snapshot=dict(payload)))
                return jsonify(ok=True, archived_only=True, run_id=run_id)
        # Only the matching agent run can update a pending manual check.
        if pending_check_id and received_check_id != pending_check_id:
            return jsonify({"ok": False, "message": "Výsledek nepatří k právě spuštěné kontrole."}), 409
        if received_check_id and not pending_check_id:
            return jsonify({"ok": False, "message": "Neaktuální nebo dokončená kontrola."}), 409
        payload_agent = payload.get("agent") if isinstance(payload.get("agent"), dict) else {}
        if _normalize_agent_id(payload_agent.get("id")) != _expected_agent_id():
            return jsonify({"ok": False, "message": "Neplatná identita agenta."}), 403
        comparison_base = _run_history_last_successful() if final_run and not payload.get("error") else None
        quality_complete = final_run and not payload.get("error") and all((payload.get("sources", {}).get(k) or {}).get("state") == "ok" for k in ("tirbazar", "uniqa", "allianz"))
        if quality_complete:
            # Finish a legacy decision already resolved in the previous successful
            # snapshot before considering a possible recurrence of the same issue.
            last_successful_at = previous.get("last_successful_at") or previous.get("finished_at")
            if comparison_base and comparison_base.get("finished_at") == last_successful_at:
                _reconcile_current_workflow(comparison_base.get("results") or [])
            _reconcile_current_workflow(payload.get("results") or [])
        annotations = _annotations_load(previous.get("annotations"))
        data = dict(previous)
        data["annotations"] = annotations
        data["last_successful_at"] = previous.get("last_successful_at") or (
            previous.get("finished_at") if not previous.get("error") else None
        )
        for key in ("running", "started_at", "finished_at", "error", "sources", "summary", "results", "progress", "agent", "sql_technical", "comparison_version", "run_id", "message_seq", "manifest"):
            if key in payload: data[key] = payload[key]
        agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
        if _normalize_agent_id(agent.get("id")) != _expected_agent_id():
            return jsonify({"ok": False, "message": "Neplatná identita agenta."}), 403
        data["running"] = bool(payload.get("running"))
        if data['running']:
            # Progress is independent from the last valid published dataset.
            for key in ('results', 'summary', 'sql_technical', 'finished_at'):
                data[key] = previous.get(key)
        else:
            data["finished_at"] = (payload.get("finished_at") or _now()) if not data.get("error") else None
            if not data.get("error"):
                data["progress"] = {"percent": 100, "phase": "Hotovo", "eta_seconds": 0}
        data["synced_at"] = _now()
        data["check_id"] = received_check_id
        # Progress must not erase the pending run command.
        data["_command"] = (None if final_run and pending.get("action") == "run_check" else previous.get("_command"))
        failed_final = final_run and bool(data.get("error"))
        # A failed/transport-interrupted run must not erase the last valid
        # vehicle list. Keep the error visible, but retain the prior results
        # until a complete successful run replaces them.
        if failed_final and previous.get("results"):
            data["results"] = previous.get("results") or []
            data["sql_technical"] = previous.get("sql_technical")
            data["summary"] = previous.get("summary") or {}
        elif final_run and not failed_final:
            data["last_successful_at"] = data.get("finished_at")
        data["csv_available"] = bool(data.get("results"))
        # Srovnáváme výhradně s posledním dokončeným snapshotem, ne s průběžným
        # stavem /api/sync. Průběžná synchronizace totiž může results dočasně
        # vyprázdnit a dříve pak vozidlo vypadalo jako nově nalezené bez vysvětlení.
        if failed_final:
            data["changes"] = previous.get("changes") or _default_state()["changes"]
        elif final_run and comparison_base and comparison_base.get("results"):
            run_changes = _compare_runs(comparison_base, data)
            if _same_local_day(comparison_base.get("finished_at"), _today_iso()):
                prior_daily = previous.get("changes") if isinstance(previous.get("changes"), dict) else {}
                merged_items = _merge_change_items(prior_daily.get("items") or [], run_changes.get("items") or [])
                data["changes"] = {
                    "count": len(merged_items),
                    "items": merged_items,
                    "summary_delta": run_changes.get("summary_delta") or prior_daily.get("summary_delta") or {},
                    "compared_to": prior_daily.get("compared_to") or run_changes.get("compared_to"),
                    "day": _today_iso(),
                }
            else:
                run_changes["day"] = _today_iso()
                data["changes"] = run_changes
        elif final_run:
            data["changes"] = {"count": 0, "items": [], "summary_delta": {}, "compared_to": previous.get("finished_at") or previous.get("synced_at"), "day": _today_iso()}
        else:
            data["changes"] = previous.get("changes") or _default_state()["changes"]

        data["quality_complete"] = bool(quality_complete)
        if final_run and not failed_final:
            data["_source_snapshot"] = dict(payload)
            data["changes"] = _history_save_daily(data, alert_sent)
            _run_history_save(data)
        data.pop("_source_snapshot", None)
        _save_state(data)

    if final_run and not data.get("error"):
        _kostka_start(data)

    return jsonify({"ok": True, "message": "Data byla synchronizována na Render.", "alert_sent": alert_sent})



def _excel_text(value: Any) -> str:
    text = str(value or "")
    return re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", text)


def _build_xlsx_report(data: dict[str, Any]) -> bytes:
    from xlsx_report import write_report
    output = io.BytesIO()
    write_report(data, output)
    return output.getvalue()


from export_jobs import install_export_routes
install_export_routes(app, lambda: _load_state(), _lock)


def _csv_literal(value):
    text = str(value or '')
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text

def _build_csv_report(data: dict[str, Any]) -> str:
    """Build the stable UTF-8 CSV representation of the latest POV check."""
    rows = list(data.get("results") or [])
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(["Stav", "Pojišťovna", "VIN", "SPZ", "Datum výkupu", "Datum prodeje", "Výsledek", "Poznámka"])
    for row in rows:
        writer.writerow([
            row.get("status", ""),
            row.get("pojistovna", ""),
            row.get("vin", ""),
            row.get("spz_tir") or row.get("spz_uniqa") or "",
            row.get("vykup", ""),
            row.get("prodej", ""),
            row.get("detail", ""),
            _csv_literal(row.get("note", "")),
        ])
    return "\ufeff" + stream.getvalue()


def _csv_response(filename: str, *, inline: bool = False) -> Response:
    with _lock:
        data = _public_state(_load_state())
        rows = list(data.get("results") or [])
    if not rows: return jsonify({"ok": False, "message": "CSV zatím není k dispozici."}), 404
    disposition = "inline" if inline else "attachment"
    return Response(
        _build_csv_report(data),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            "Cache-Control": "no-store, max-age=0",
        },
    )


@app.get("/download/csv")
def download_csv():
    return _csv_response("denni_pov_online.csv")


@app.get("/dmsdata")
@app.get("/dmsdata/")
def dmsdata_csv():
    """Stable URL for DMS and other systems consuming the latest POV result."""
    return _csv_response("denni_pov_kontrola.csv", inline=True)


@app.get("/health")
def health():
    db_ready, db_error = _db_probe()
    return jsonify({"ok": db_ready, "service": "DENNI POV - KONTROLA", "mode": "online",
        "version": "2026-11-07.1", "commit": os.getenv('RENDER_GIT_COMMIT', ''),
        "storage": "postgres", "persistence": {"ready": db_ready, "configured": bool(_DATABASE_URL),
        "annotations": "postgres" if db_ready else "unavailable", "error": db_error}}), (200 if db_ready else 503)


from credential_rollover import install as _install_rollover
_install_rollover(app, _expected_agent_id)

from admin_audit import install as _install_admin_audit
import sys as _sys
_install_admin_audit(app, _sys.modules[__name__])
