from __future__ import annotations

import argparse
import os
import platform
import smtplib
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# The Windows embedded runtime starts with an isolated module search path.
# Resolve application modules only after adding the service's own directory.
from vehicle_workflow import is_handled
from status_projection import ISSUE_STATUSES
import requests


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


_configure_stdio()

def _write_stuck_log(snapshot: dict[str, Any]) -> None:
    """Zapíše diagnostiku, pokud kontrola překročí watchdog limit."""
    try:
        if os.name == "nt":
            log_dir = Path(os.getenv("LOCALAPPDATA", str(BASE_DIR))) / "DENNI_POV_KONTROLA"
        else:
            log_dir = BASE_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "stuck-check.log"

        sources = snapshot.get("sources") or {}
        progress = snapshot.get("progress") or {}
        lines = [
            "=" * 72,
            f"ČAS: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}",
            f"UDÁLOST: KONTROLA ZASEKNUTA - WATCHDOG {MAX_CHECK_SECONDS // 60} MIN",
            f"START: {snapshot.get('started_at') or '-'}",
            f"FÁZE: {progress.get('phase') or '-'}",
            f"PROGRESS: {progress.get('percent') if progress.get('percent') is not None else '-'} %",
            f"TIRBAZAR: {(sources.get('tirbazar') or {}).get('state', '-')} | {(sources.get('tirbazar') or {}).get('status', '-')}",
            f"Uniqa: {(sources.get('uniqa') or {}).get('state', '-')} | {(sources.get('uniqa') or {}).get('status', '-')}",
            f"Allianz: {(sources.get('allianz') or {}).get('state', '-')} | {(sources.get('allianz') or {}).get('status', '-')}",
            f"CHYBA: {snapshot.get('error') or '-'}",
            "",
        ]
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
        print(f"Diagnostický log zaseknutí uložen: {log_path}")
    except Exception as exc:
        print("Diagnostický log zaseknutí se nepodařilo uložit:", exc)


CLOUD_URL = os.getenv("DENNI_POV_CLOUD_URL", "https://denni-pov-kontrola.onrender.com").rstrip("/")
from agent_credentials import load_token, bootstrap as bootstrap_credentials
import agent_outbox
import uuid
_ACTIVE_RUN_ID = ''
_MESSAGE_SEQ = 0
AGENT_ID = platform.node().strip().upper()
ALLOWED_AGENT_ID = os.getenv("DENNI_POV_ALLOWED_AGENT_ID", "VCSERVER").strip().upper()
POLL_SECONDS = int(os.getenv("DENNI_POV_POLL_SECONDS", "15"))
MAX_CHECK_SECONDS = int(os.getenv("DENNI_POV_MAX_CHECK_SECONDS", "600"))
SERVICE_MODE = os.getenv("DENNI_POV_SERVICE_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
PRAGUE_TZ = ZoneInfo("Europe/Prague")
AUTO_CHECK_TIMES = ((10, 0), (17, 0))
_ACTIVE_CHECK_ID = ""  # ID ruční kontroly, prázdné při automatickém běhu


def _next_scheduled_run(now: datetime | None = None) -> datetime:
    """Return the next 10:00 or 17:00 run in Europe/Prague."""
    current = now.astimezone(PRAGUE_TZ) if now else datetime.now(PRAGUE_TZ)
    for hour, minute in AUTO_CHECK_TIMES:
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate > current:
            return candidate
    tomorrow = current + timedelta(days=1)
    hour, minute = AUTO_CHECK_TIMES[0]
    return tomorrow.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _auto_update_from_github() -> None:
    base_dir = Path(__file__).resolve().parent
    if not (base_dir / ".git").exists(): return
    try:
        before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=base_dir, capture_output=True, text=True, timeout=15).stdout.strip()
        if SERVICE_MODE:
            fetch = subprocess.run(["git", "fetch", "origin", "main"], cwd=base_dir, capture_output=True, text=True, timeout=60)
            if fetch.returncode != 0:
                print("Automatická aktualizace z GitHubu se nepodařila:", (fetch.stderr or fetch.stdout).strip()); return
            update = subprocess.run(["git", "reset", "--hard", "origin/main"], cwd=base_dir, capture_output=True, text=True, timeout=30)
        else:
            update = subprocess.run(["git", "pull", "--ff-only", "origin", "main"], cwd=base_dir, capture_output=True, text=True, timeout=60)
        if update.returncode != 0:
            print("Automatická aktualizace z GitHubu se nepodařila:", (update.stderr or update.stdout).strip()); return
        after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=base_dir, capture_output=True, text=True, timeout=15).stdout.strip()
        if before and after and before != after:
            print("Stažena nová verze z GitHubu.")
            requirements = base_dir / "requirements.txt"
            if requirements.exists():
                deps = subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(requirements)], cwd=base_dir, capture_output=True, text=True, timeout=180)
                if deps.returncode != 0:
                    print("Varování: aktualizace Python balíčků se nepodařila:", (deps.stderr or deps.stdout).strip())
            print("Restartuji agenta na nové verzi...")
            os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
    except Exception as exc:
        print("Kontrola aktualizace GitHubu selhala:", exc)


def _load_local_app():
    if os.name == "nt":
        import windows_bootstrap
        return windows_bootstrap.web_app
    import local_app
    return local_app


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {load_token()}",
        "Content-Type": "application/json",
        "User-Agent": f"DENNI-POV-Agent/{platform.system()}",
        "X-Denni-Pov-Agent": AGENT_ID,
    }


def _validate_agent_computer() -> None:
    """Zabrání spuštění produkčního agenta mimo jediný povolený server."""
    if AGENT_ID != ALLOWED_AGENT_ID:
        raise RuntimeError(
            f"Tento agent smí běžet pouze na počítači {ALLOWED_AGENT_ID}. "
            f"Aktuální počítač je {AGENT_ID or 'NEZNÁMÝ'}."
        )


def _reset_for_run(local_app) -> None:
    with local_app._lock:
        local_app._state["running"] = True
        local_app._state["started_at"] = local_app._now()
        local_app._state["finished_at"] = None
        local_app._state["error"] = None
        local_app._state["results"] = []
        local_app._state["last_csv"] = None
        local_app._state["audit"] = {}
        local_app._state["sources"] = {
            "tirbazar": {"state": "loading", "status": "Načítám vstupní data přehledu vozidel…", "detail": "SQL Server / pouze čtení"},
            "uniqa": {"state": "idle", "status": "Čekám…", "detail": "Aktivní smlouvy"},
            "allianz": {"state": "idle", "status": "Čekám…", "detail": "Aktivní smlouvy"},
        }


def _progress_for(snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("error"):
        return {"percent": 100, "phase": "Kontrola skončila chybou", "eta_seconds": 0}
    if not snapshot.get("running"):
        return {"percent": 100, "phase": "Hotovo", "eta_seconds": 0}
    sources = snapshot.get("sources") or {}
    tir = (sources.get("tirbazar") or {}).get("state", "idle")
    uniqa = (sources.get("uniqa") or {}).get("state", "idle")
    allianz = (sources.get("allianz") or {}).get("state", "idle")
    if tir == "loading":
        return {"percent": 15, "phase": "Načítám vstupní data přehledu vozidel", "eta_seconds": 70}
    if tir == "ok" and uniqa in {"idle", "loading"}:
        return {"percent": 50, "phase": "Kontroluji přehled pojištěných vozidel – Uniqa", "eta_seconds": 35}
    if uniqa in {"ok", "error"} and allianz in {"idle", "loading"}:
        return {"percent": 82, "phase": "Kontroluji přehled pojištěných vozidel – Allianz", "eta_seconds": 12}
    if allianz in {"ok", "error"}:
        return {"percent": 94, "phase": "Porovnávám TIRBazar × Uniqa × Allianz", "eta_seconds": 5}
    return {"percent": 8, "phase": "Připravuji kontrolu", "eta_seconds": 80}


def _decorate_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    snapshot = dict(snapshot)
    snapshot["progress"] = _progress_for(snapshot)
    snapshot["agent"] = {"id": AGENT_ID, "computer": platform.node(), "system": platform.system()}
    snapshot["check_id"] = _ACTIVE_CHECK_ID
    global _MESSAGE_SEQ
    _MESSAGE_SEQ += 1
    snapshot['run_id'] = _ACTIVE_RUN_ID
    snapshot['message_seq'] = _MESSAGE_SEQ
    snapshot['comparison_version'] = 3
    if snapshot.get('running') or snapshot.get('error'):
        snapshot.pop('audit', None)
    else:
        from sync_contract import make_manifest
        snapshot['manifest'] = make_manifest(snapshot)
    return snapshot


def _send_snapshot(snapshot: dict[str, Any]) -> None:
    response = requests.post(f"{CLOUD_URL}/api/sync", headers=_headers(), json=snapshot, timeout=45)
    response.raise_for_status()


def push_snapshot(snapshot: dict[str, Any]) -> None:
    if snapshot.get('running'):
        _send_snapshot(snapshot)
    else:
        agent_outbox.enqueue(snapshot)
        try:
            agent_outbox.flush(_send_snapshot)
        except requests.RequestException as exc:
            print('Výsledek je bezpečně uložen v odchozí frontě; přenos se zopakuje:', exc.__class__.__name__)


def _send_result_email(snapshot: dict[str, Any]) -> bool:
    if snapshot.get("error"):
        return False

    host = os.getenv("SMTP_HOST", "smtp.websupport.cz").strip()
    port = int(os.getenv("SMTP_PORT", "465") or 465)
    user = os.getenv("SMTP_USER", "kontrolapojisteni@vanscentre.com").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    from_addr = os.getenv("ALERT_EMAIL_FROM", user).strip()
    to_addr = os.getenv("ALERT_EMAIL_TO", "jakubwurm@vanscentre.com").strip()
    use_tls = os.getenv("SMTP_TLS", "0").strip().lower() not in {"0", "false", "no", "off"}

    if not host or not user or not password or not from_addr or not to_addr:
        print("E-mail výsledku nebyl odeslán: chybí SMTP nastavení nebo uložené heslo.")
        return False

    # Po finální synchronizaci použij veřejný stav z webu. Ten už zahrnuje
    # trvalé ruční stavy řešení a stejné počítání jako dashboard.
    email_snapshot = snapshot
    try:
        response = requests.get(f"{CLOUD_URL}/api/state", headers=_headers(), timeout=20)
        response.raise_for_status()
        cloud_state = response.json()
        if isinstance(cloud_state, dict) and isinstance(cloud_state.get("summary"), dict):
            if cloud_state.get("finished_at") != snapshot.get("finished_at") or cloud_state.get("running") or cloud_state.get("error"):
                return False
            email_snapshot = cloud_state
        else:
            return False
    except Exception as exc:
        print("E-mail neodeslán: výsledek webu nelze ověřit:", exc)
        return False

    summary = email_snapshot.get("summary") or {}
    groups = {"POJISTIT": [], "ODPOJISTIT": [], "K PROVĚŘENÍ": []}
    reasons = {
        "CHYBÍ V UNIQA": ("POJISTIT", "Chybí pojištění"),
        "NEPŘÍTOMNÉ, ALE POJIŠTĚNÉ": ("ODPOJISTIT", "Nepřítomné"),
        "PRODANÉ, ALE POJIŠTĚNÉ": ("ODPOJISTIT", "Prodáno"),
        "DEPOZIT, ALE POJIŠTĚNÉ": ("ODPOJISTIT", "Depozit"),
        "NAVÍC V UNIQA": ("K PROVĚŘENÍ", "Navíc v UNIQA"),
        "NAVÍC V ALLIANZ": ("K PROVĚŘENÍ", "Navíc v Allianz"),
        "DVOJÍ POJIŠTĚNÍ": ("K PROVĚŘENÍ", "Dvojí pojištění"),
        "SPZ NESOUHLASÍ": ("K PROVĚŘENÍ", "Nesoulad SPZ"),
        "NELZE OVĚŘIT": ("K PROVĚŘENÍ", "Nelze ověřit"),
    }
    rows = email_snapshot.get("results") or []
    for row in rows:
        raw = str(row.get("status_raw") or "").strip().upper()
        if raw not in ISSUE_STATUSES or is_handled(row):
            continue
        group, reason = reasons.get(raw, ("K PROVĚŘENÍ", "Nestandardní výsledek"))
        spz = str(row.get("spz_tir") or row.get("spz_uniqa") or "").strip()
        number = str(row.get("cislo_vozidla") or "").strip()
        identifier = spz or str(row.get("vin") or "").strip() or "Bez identifikátoru"
        if number:
            identifier += " | " + number
        vehicle = str(row.get("vozidlo") or "").strip()
        groups[group].append(" – ".join(part for part in (identifier, vehicle, reason if group != "POJISTIT" else "") if part))

    problems = sum(len(items) for items in groups.values())
    if not problems:
        print("Kontrola bez otevřených případů – e-mail se neodesílá.")
        return False

    subject = (
        f"DENNÍ POV | Pojistit: {len(groups['POJISTIT'])} | "
        f"Odpojistit: {len(groups['ODPOJISTIT'])} | Prověřit: {len(groups['K PROVĚŘENÍ'])}"
    )
    lines = [
        "DENNÍ POV – výsledek kontroly",
        str(email_snapshot.get("finished_at") or snapshot.get("finished_at") or datetime.now().strftime("%d.%m.%Y %H:%M:%S")),
        "",
        f"Aktivní vozidla: {int(summary.get('active') or 0)}",
        f"Správně pojištěno: {int(summary.get('ok_total') or 0)}",
        f"Pojistit: {len(groups['POJISTIT'])} | Odpojistit: {len(groups['ODPOJISTIT'])} | Prověřit: {len(groups['K PROVĚŘENÍ'])}",
    ]
    for group, items in groups.items():
        if items:
            lines.extend(["", f"{group} ({len(items)})"])
            lines.extend(sorted(items))
    lines.extend(["", f"Detail a řešení: {CLOUD_URL}"])

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content("\n".join(lines))

    try:
        smtp_class = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with smtp_class(host, port, timeout=12) as smtp:
            if use_tls and port != 465:
                smtp.starttls()
            smtp.login(user, password)
            smtp.send_message(msg)
        print(f"E-mail s výsledkem kontroly byl odeslán na {to_addr}.")
        return True
    except Exception as exc:
        print("E-mail výsledku se nepodařilo odeslat:", exc)
        return False


def run_local_check(progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    local_app = _load_local_app()
    _reset_for_run(local_app)
    worker = threading.Thread(target=local_app._run_check_worker, daemon=True)
    worker.start()
    deadline = time.monotonic() + MAX_CHECK_SECONDS
    while worker.is_alive():
        if time.monotonic() >= deadline:
            snapshot = _decorate_snapshot(local_app._snapshot())
            phase = str((snapshot.get("progress") or {}).get("phase") or "neznámá fáze")
            _write_stuck_log(snapshot)
            raise TimeoutError(
                f"Kontrola překročila maximální dobu {MAX_CHECK_SECONDS // 60} minut. "
                f"Poslední fáze: {phase}. Agent bude automaticky restartován."
            )
        if progress_callback:
            try:
                progress_callback(_decorate_snapshot(local_app._snapshot()))
            except Exception as exc:
                print("Průběžný stav se nepodařilo odeslat:", exc)
        worker.join(timeout=3)
    return _decorate_snapshot(local_app._snapshot())


def get_command() -> dict[str, Any] | None:
    response = requests.get(f"{CLOUD_URL}/api/agent/command", headers=_headers(), timeout=20)
    response.raise_for_status()
    payload = response.json()
    command = payload.get("command")
    return command if isinstance(command, dict) else None


def _lookup_vehicle_in_full_tirbazar(query: str, query_type: str) -> dict[str, Any] | None:
    """Samostatné ruční vyhledávání v celé tabulce dbo.Vozidlo bez filtrů POV."""
    from config import load_config
    config = load_config()
    needle = "".join(ch for ch in str(query or "").upper() if ch.isalnum())
    if not needle:
        return None

    import tirbazar

    password = tirbazar.get_password()
    base_dir = Path(__file__).resolve().parent
    freetds_conf = base_dir / "freetds.conf"
    tsql = tirbazar.Path("/opt/homebrew/bin/tsql")
    if not freetds_conf.exists():
        raise RuntimeError(f"Chybí {freetds_conf}")
    if not tsql.exists():
        raise RuntimeError(f"Chybí {tsql}")

    # Hledání je přímo v dbo.Vozidlo. Není zde GCRecord IS NULL ani žádný
    # filtr stavu, země, výkupu/prodeje nebo pravidel kontroly pojištění.
    if query_type == 'oid':
        where_sql = 'v.OID = ' + str(int(needle))
    elif query_type == "vin":
        where_sql = (
            "UPPER(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(v.VIN, ''))), "
            "' ', ''), '-', ''), '.', '')) = '" + needle + "'"
        )
    else:
        where_sql = (
            "UPPER(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(ISNULL(CASE "
            "WHEN v.NovaRegistracniZnacka IS NOT NULL AND LTRIM(RTRIM(v.NovaRegistracniZnacka)) <> '' "
            "THEN v.NovaRegistracniZnacka ELSE v.RegistracniZnacka END, ''))), "
            "' ', ''), '-', ''), '.', '')) = '" + needle + "'"
        )

    sql = f"""
USE TIRBazar;
GO
SET NOCOUNT ON;
GO
SELECT TOP 1
    '__LOOKUP__|' +
    CAST(v.OID AS VARCHAR(20)) + '|' +
    ISNULL(REPLACE(REPLACE(LTRIM(RTRIM(v.VIN)), CHAR(13), ''), CHAR(10), ''), '') + '|' +
    ISNULL(REPLACE(REPLACE(LTRIM(RTRIM(CASE
        WHEN v.NovaRegistracniZnacka IS NOT NULL AND LTRIM(RTRIM(v.NovaRegistracniZnacka)) <> ''
        THEN v.NovaRegistracniZnacka ELSE v.RegistracniZnacka END)), CHAR(13), ''), CHAR(10), ''), '') + '|' +
    ISNULL(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(CASE
        WHEN prodej.DatumProdeje IS NOT NULL
         AND prodej.DatumProdeje >= COALESCE(normalni_vykup.DatumVykupu, komise_vykup.DatumVykupu, '19000101')
         AND prodej.DatumProdeje >= COALESCE(komise_vykup.DatumVykupu, normalni_vykup.DatumVykupu, '19000101')
        THEN 'Prodané' ELSE v.Stav END)), CHAR(13), ' '), CHAR(10), ' '), '|', '/'), '') + '|' +
    ISNULL(CONVERT(VARCHAR(19), CASE
        WHEN normalni_vykup.DatumVykupu >= ISNULL(komise_vykup.DatumVykupu, '19000101') THEN normalni_vykup.DatumVykupu
        ELSE komise_vykup.DatumVykupu END, 120), '') + '|' +
    ISNULL(CONVERT(VARCHAR(19), prodej.DatumProdeje, 120), '') + '|' +
    ISNULL(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(COALESCE(
        NULLIF(stat_puvodu.PopisStatu COLLATE DATABASE_DEFAULT, ''),
        NULLIF(v.ZemePuvodu COLLATE DATABASE_DEFAULT, ''),
        v.ZemePuvoduKod COLLATE DATABASE_DEFAULT, ''
    ))), CHAR(13), ' '), CHAR(10), ' '), '|', '/'), '') + '|' +
    ISNULL(REPLACE(REPLACE(REPLACE(LTRIM(RTRIM(v.Poznamky)), CHAR(13), ' '), CHAR(10), ' '), '|', '/'), '')
FROM dbo.Vozidlo v
OUTER APPLY (
    SELECT TOP 1 LTRIM(RTRIM(s.PopisStatu)) COLLATE DATABASE_DEFAULT AS PopisStatu
    FROM dbo.CL_StatPuvodu s
    WHERE LTRIM(RTRIM(s.KodStatu)) COLLATE DATABASE_DEFAULT =
          LTRIM(RTRIM(v.ZemePuvoduKod)) COLLATE DATABASE_DEFAULT
) stat_puvodu
OUTER APPLY (
    SELECT MAX(vv.DatumVykupu) AS DatumVykupu
    FROM dbo.VykupVozidla vv
    WHERE vv.Vozidlo = v.OID
) normalni_vykup
OUTER APPLY (
    SELECT MAX(vk.DatumVykupu) AS DatumVykupu
    FROM dbo.VykoupeniZKomise vk
    WHERE vk.Vozidlo = v.OID
) komise_vykup
OUTER APPLY (
    SELECT MAX(p.DatumProdeje) AS DatumProdeje
    FROM dbo.Prodej p
    WHERE p.Vozidlo = v.OID
) prodej
WHERE {where_sql}
ORDER BY
    CASE WHEN v.GCRecord IS NULL THEN 0 ELSE 1 END,
    CASE
        WHEN normalni_vykup.DatumVykupu >= ISNULL(komise_vykup.DatumVykupu, '19000101') THEN normalni_vykup.DatumVykupu
        ELSE komise_vykup.DatumVykupu
    END DESC,
    v.OID DESC;
GO
exit
"""
    tirbazar.validate_read_only(sql)

    env = os.environ.copy()
    env["FREETDSCONF"] = str(freetds_conf)
    env["TDSVER"] = "7.2"
    try:
        result = tirbazar.subprocess.run(
            [str(tsql), "-S", "tirbazar", "-U", config.username, "-P", password],
            input=sql, capture_output=True, text=True, env=env, timeout=120,
        )
    finally:
        password = ""

    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "").strip())

    for original in (result.stdout or "").splitlines():
        line = original.strip()
        if "__LOOKUP__|" not in line:
            continue
        parts = line[line.find("__LOOKUP__|"):].split("|", 8)
        if len(parts) != 9:
            continue
        _, oid, vin, spz, stav, datum_vykupu, datum_prodeje, zeme_puvodu, poznamky = parts
        return {
            "oid": int(oid.strip()) if oid.strip().isdigit() else oid.strip(),
            "vin": vin.strip(), "spz": spz.strip(), "stav": stav.strip(),
            "datum_vykupu": datum_vykupu.strip(), "datum_prodeje": datum_prodeje.strip(),
            "zeme_puvodu": zeme_puvodu.strip(), "poznamky": poznamky.strip(),
            "znacka": "", "model": "",
        }
    return None


def _lookup_insurance_context(vin: str, spz: str) -> dict[str, Any]:
    """Vrátí poslední známý výsledek POV pro nalezené vozidlo z webového snapshotu."""
    vin_n = "".join(ch for ch in str(vin or "").upper() if ch.isalnum())
    spz_n = "".join(ch for ch in str(spz or "").upper() if ch.isalnum())
    try:
        response = requests.get(f"{CLOUD_URL}/api/state", headers=_headers(), timeout=20)
        response.raise_for_status()
        state = response.json()
        for row in state.get("results") or []:
            row_vin = "".join(ch for ch in str(row.get("vin") or "").upper() if ch.isalnum())
            row_spz = "".join(ch for ch in str(row.get("spz_tir") or row.get("spz_uniqa") or "").upper() if ch.isalnum())
            if (vin_n and row_vin == vin_n) or (spz_n and row_spz == spz_n):
                return {
                    "in_last_check": True,
                    "status": row.get("status") or row.get("status_raw") or "",
                    "status_raw": row.get("status_raw") or "",
                    "detail": row.get("detail") or "",
                    "insurer": row.get("insurer") or row.get("pojistovna") or "",
                    "spz_insurance": row.get("spz_uniqa") or "",
                    "last_check": state.get("finished_at") or state.get("synced_at") or "",
                }
        return {
            "in_last_check": False,
            "status": "",
            "status_raw": "",
            "detail": "",
            "insurer": "",
            "spz_insurance": "",
            "last_check": state.get("finished_at") or state.get("synced_at") or "",
        }
    except Exception:
        return {"in_last_check": False, "status": "", "status_raw": "", "detail": "", "insurer": "", "spz_insurance": "", "last_check": ""}


def _lookup_filter_reason(vehicle: dict[str, Any]) -> dict[str, str]:
    """Stejná pravidla v lidské podobě pro ruční SQL vyhledávání."""
    state = str(vehicle.get("stav") or "").strip().upper()
    sold_at = str(vehicle.get("datum_prodeje") or "").strip()
    purchased_at = str(vehicle.get("datum_vykupu") or "").strip()
    # U starších karet někdy zůstává stav VYKOUPENÉ i po prodeji.
    # Pro POV je směrodatný poslední pohyb vozidla.
    if sold_at and (not purchased_at or sold_at >= purchased_at):
        state = "PRODANÉ"
        vehicle["stav"] = "Prodané"
    purchase = bool(str(vehicle.get("datum_vykupu") or "").strip())
    country = str(vehicle.get("zeme_puvodu") or "").strip().upper()
    spz = str(vehicle.get("spz") or "").strip()
    vin = str(vehicle.get("vin") or "").strip()
    note = str(vehicle.get("poznamky") or "").upper()

    if not vin:
        return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": "Vozidlo nemá VIN, který je hlavním identifikátorem kontroly."}
    if state in {"PRODANÉ", "PRODANE"}:
        return {"decision": "KONTROLA POJIŠTĚNÍ NAVÍC", "expected": "NEPOJIŠTĚNO", "reason": "Aktuální stav TIRBazar je PRODANÉ; systém pouze ověřuje, zda pojištění nezůstalo aktivní."}
    if state in {"VYKOUPENÉ", "VYKOUPENE"}:
        if "DEPOZIT" in note:
            return {"decision": "KONTROLA POJIŠTĚNÍ NAVÍC", "expected": "NEPOJIŠTĚNO", "reason": "Aktuální stav je VYKOUPENÉ a poznámka obsahuje DEPOZIT; kontroluje se, zda pojištění nezůstalo aktivní."}
        return {"decision": "ZAŘAZENO DO POV", "expected": "POJIŠTĚNO", "reason": "Vykoupené vozidlo má být pojištěné."}
    if state in {"NEPŘÍTOMNÉ", "NEPRITOMNE"}:
        if purchase:
            return {"decision": "ZAŘAZENO DO POV", "expected": "NEPOJIŠTĚNO", "reason": "Nepřítomné vozidlo s evidovaným výkupem má být nepojištěné."}
        return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": "Nepřítomné vozidlo bez evidovaného výkupu se nekontroluje."}
    if state in {"REZERVOVANÉ", "REZERVOVANE", "V KOMISI"}:
        if purchase:
            return {"decision": "ZAŘAZENO DO POV", "expected": "POJIŠTĚNO", "reason": "Rezervace / komise má evidovaný výkup, proto vstupuje do POV kontroly."}
        return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": "Rezervace / komise bez evidovaného výkupu neznamená povinnost POV."}
    if state in {"PRONAJATÉ", "PRONAJATE", "VOLNÉ", "VOLNE", "PARKOVANÉ", "PARKOVANE", "PARKOVÁNÍ UKONČENO", "PARKOVANI UKONCENO", "VRÁCENÉ Z KOMISE", "VRACENE Z KOMISE"}:
        return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": f"Stav {vehicle.get('stav') or 'vozidla'} se podle pravidel běžně do POV kontroly nezařazuje."}
    if country and country not in {"CZ", "ČR", "CESKA REPUBLIKA", "ČESKÁ REPUBLIKA"} and not spz:
        return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": "Vozidlo je z jiné země a nemá evidovanou registrační značku."}
    return {"decision": "FILTROVÁNO", "expected": "MIMO POV", "reason": "Aktuální stav vozidla nesplňuje pravidla pro standardní POV kontrolu."}


def lookup_vehicle(command: dict[str, Any]) -> None:
    command_id = str(command.get("id") or "").strip()
    raw_query = str(command.get("query") or command.get("vin") or "").strip().upper()
    query = "".join(ch for ch in raw_query if ch.isalnum())
    query_type = str(command.get("query_type") or ("vin" if len(query) == 17 else "spz")).lower()
    payload: dict[str, Any] = {"id": command_id, "query": query, "found": False, "vehicle": None, "error": ""}
    try:
        if not command_id or not query:
            raise ValueError("Neplatný požadavek na vyhledání.")
        vehicle = _lookup_vehicle_in_full_tirbazar(query, query_type)
        if vehicle is not None:
            vehicle["filter"] = _lookup_filter_reason(vehicle)
            vehicle["insurance"] = _lookup_insurance_context(vehicle.get("vin", ""), vehicle.get("spz", ""))

            # Ruční SQL lookup má aktuálnější stav TIRBazar než historický webový
            # snapshot. Pokud aktuální stav očekává NEPOJIŠTĚNO a starý snapshot
            # tvrdí „CHYBÍ POJIŠTĚNÍ“, jde o správně nepojištěné vozidlo, nikoli
            # o problém. Skutečné pojištění navíc zůstává problémem.
            if vehicle["filter"].get("expected") == "NEPOJIŠTĚNO":
                insurance = vehicle["insurance"]
                status_now = str(insurance.get("status") or insurance.get("status_raw") or "").strip().upper()
                if status_now in {"CHYBÍ POJIŠTĚNÍ", "CHYBÍ V UNIQA"}:
                    insurance.update({
                        "status": "V POŘÁDKU · NEPOJIŠTĚNO",
                        "status_raw": "OK_NEPOJISTENO",
                        "detail": "Vozidlo má být nepojištěné a nebylo nalezeno v Uniqa ani Allianz.",
                        "insurer": "",
                        "spz_insurance": "",
                    })
            payload["found"] = True
            payload["vehicle"] = vehicle
    except Exception as exc:
        payload["error"] = str(exc).strip() or exc.__class__.__name__
    response = requests.post(f"{CLOUD_URL}/api/agent/lookup-result", headers=_headers(), json=payload, timeout=30)
    response.raise_for_status()



def sample_tirbazar(command: dict[str, Any]) -> None:
    """Read-only diagnostika: 10 skutečných karet + všechna dbo.Vozidlo pole obsahující 'Stav'."""
    command_id = str(command.get("id") or "").strip()
    if command.get('sql_only'):
        _auto_update_from_github()
        _load_local_app()
        import tirbazar
        from config import load_config
        payload={'id':command_id,'rows':[],'error':''}
        try:
            vehicles,_=tirbazar.load_tirbazar_vehicles(load_config())
            payload.update(sql_diagnostics=dict(tirbazar.LAST_SQL_DIAGNOSTICS),
                           sql_counts=dict(tirbazar.LAST_LOAD_STATS))
        except Exception as exc:
            payload['error']=str(exc)
        requests.post(f'{CLOUD_URL}/api/agent/sql-sample-result',headers=_headers(),json=payload,timeout=45).raise_for_status()
        return
    payload: dict[str, Any] = {"id": command_id, "rows": [], "state_columns": [], "state_values": [], "error": ""}
    try:
        if not command_id:
            raise ValueError("Chybí ID diagnostického požadavku.")

        # Na Windows tím aktivujeme .NET SqlClient kompatibilitu a bezpečně
        # uložené přihlašovací údaje. Na ostatních OS je to no-op pro lokální app.
        _load_local_app()
        import tirbazar
        from config import load_config

        config = load_config()
        password = tirbazar.get_password()
        base_dir = Path(__file__).resolve().parent
        freetds_conf = base_dir / "freetds.conf"
        tsql = tirbazar.Path("/opt/homebrew/bin/tsql")
        if not freetds_conf.exists():
            raise RuntimeError(f"Chybí {freetds_conf}")
        if not tsql.exists():
            raise RuntimeError(f"Chybí {tsql}")

        sql = r"""
USE TIRBazar;
GO
SET NOCOUNT ON;
GO

SELECT '__STATECOL__|' + c.name + '|' + t.name
FROM sys.columns c
JOIN sys.types t ON c.user_type_id = t.user_type_id
WHERE c.object_id = OBJECT_ID('dbo.Vozidlo')
  AND c.name LIKE '%Stav%'
ORDER BY c.column_id;
GO

SELECT TOP 10
    '__ROW__|' +
    CAST(v.OID AS VARCHAR(30)) + '|' +
    REPLACE(REPLACE(ISNULL(v.VIN, ''), CHAR(13), ' '), CHAR(10), ' ') + '|' +
    REPLACE(REPLACE(ISNULL(CASE
        WHEN v.NovaRegistracniZnacka IS NOT NULL AND LTRIM(RTRIM(v.NovaRegistracniZnacka)) <> ''
        THEN v.NovaRegistracniZnacka ELSE v.RegistracniZnacka END, ''), CHAR(13), ' '), CHAR(10), ' ') + '|' +
    REPLACE(REPLACE(ISNULL(CONVERT(VARCHAR(100), v.Stav), ''), CHAR(13), ' '), CHAR(10), ' ') + '|' +
    ISNULL(CONVERT(VARCHAR(30), v.GCRecord), '')
FROM dbo.Vozidlo v
WHERE v.GCRecord IS NULL
  AND LTRIM(RTRIM(ISNULL(v.VIN, ''))) <> ''
ORDER BY v.OID DESC;
GO

DECLARE @col SYSNAME, @sql NVARCHAR(MAX);
DECLARE state_cursor CURSOR LOCAL FAST_FORWARD FOR
SELECT c.name
FROM sys.columns c
WHERE c.object_id = OBJECT_ID('dbo.Vozidlo')
  AND c.name LIKE '%Stav%'
ORDER BY c.column_id;

OPEN state_cursor;
FETCH NEXT FROM state_cursor INTO @col;
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @sql = N'
    SELECT TOP 10
        ''__STATEVAL__|'' + CAST(v.OID AS VARCHAR(30)) + ''|'' +
        REPLACE(REPLACE(''' + REPLACE(@col, '''', '''''') + N''', CHAR(13), '' ''), CHAR(10), '' '') + ''|'' +
        REPLACE(REPLACE(ISNULL(CONVERT(NVARCHAR(4000), v.' + QUOTENAME(@col) + N'), ''''), CHAR(13), '' ''), CHAR(10), '' '')
    FROM dbo.Vozidlo v
    WHERE v.GCRecord IS NULL
      AND LTRIM(RTRIM(ISNULL(v.VIN, ''''))) <> ''''
    ORDER BY v.OID DESC;';
    EXEC sp_executesql @sql;
    FETCH NEXT FROM state_cursor INTO @col;
END
CLOSE state_cursor;
DEALLOCATE state_cursor;
GO
"""
        tirbazar.validate_read_only(sql)
        env = os.environ.copy()
        if os.name != "nt":
            env["FREETDSCONF"] = str(freetds_conf)
            env["TDSVER"] = "7.4"
        try:
            result = tirbazar.subprocess.run(
                [str(tsql), "-S", "tirbazar", "-U", config.username, "-P", password],
                input=sql, capture_output=True, text=True, env=env, timeout=120,
            )
        finally:
            password = ""

        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "SQL diagnostika selhala.").strip())

        for original in (result.stdout or "").splitlines():
            line = original.strip()
            if "__STATECOL__|" in line:
                parts = line[line.find("__STATECOL__|"):].split("|", 2)
                if len(parts) == 3:
                    payload["state_columns"].append({"name": parts[1].strip(), "type": parts[2].strip()})
            elif "__ROW__|" in line:
                parts = line[line.find("__ROW__|"):].split("|", 5)
                if len(parts) == 6:
                    payload["rows"].append({
                        "oid": parts[1].strip(), "vin": parts[2].strip(), "spz": parts[3].strip(),
                        "legacy_stav": parts[4].strip(), "gcrecord": parts[5].strip(),
                    })
            elif "__STATEVAL__|" in line:
                parts = line[line.find("__STATEVAL__|"):].split("|", 3)
                if len(parts) == 4:
                    payload["state_values"].append({
                        "oid": parts[1].strip(), "column": parts[2].strip(), "value": parts[3].strip()
                    })
    except Exception as exc:
        payload["error"] = str(exc).strip() or exc.__class__.__name__

    response = requests.post(
        f"{CLOUD_URL}/api/agent/sql-sample-result",
        headers=_headers(), json=payload, timeout=45,
    )
    response.raise_for_status()


def diagnose_known_sold_vins() -> None:
    """TEMP read-only diagnostika dvou karet, které TIRBazar UI ukazuje jako Prodané."""
    diag_id = "known-sold-vins-20261002"
    payload: dict[str, Any] = {"id": diag_id, "lines": [], "error": ""}
    try:
        _load_local_app()
        import tirbazar
        from config import load_config
        config = load_config()
        password = tirbazar.get_password()
        base_dir = Path(__file__).resolve().parent
        freetds_conf = base_dir / "freetds.conf"
        tsql = tirbazar.Path("/opt/homebrew/bin/tsql")
        vins = ("WV1ZZZ2DZ1H035224", "WF04XXWPG4GR04000")
        vin_sql = ",".join("'" + x.replace("'", "''") + "'" for x in vins)
        sql = f"""
USE TIRBazar;
GO
SET NOCOUNT ON;
GO
SELECT '__CARD__|' + CAST(v.OID AS VARCHAR(30)) + '|' +
 REPLACE(REPLACE(ISNULL(v.VIN,''),CHAR(13),' '),CHAR(10),' ') + '|' +
 REPLACE(REPLACE(ISNULL(CONVERT(NVARCHAR(4000),v.Stav),''),CHAR(13),' '),CHAR(10),' ') + '|' +
 REPLACE(REPLACE(ISNULL(CONVERT(NVARCHAR(4000),v.StavKod),''),CHAR(13),' '),CHAR(10),' ') + '|' +
 REPLACE(REPLACE(ISNULL(CONVERT(NVARCHAR(4000),v.PuvodniStav),''),CHAR(13),' '),CHAR(10),' ') + '|' +
 REPLACE(REPLACE(ISNULL(CONVERT(NVARCHAR(4000),v.TechnickyStav),''),CHAR(13),' '),CHAR(10),' ') + '|' +
 ISNULL(CONVERT(VARCHAR(30),v.GCRecord),'')
FROM dbo.Vozidlo v
WHERE v.VIN IN ({vin_sql})
ORDER BY v.VIN,v.OID;
GO
SELECT '__SALE__|' + CAST(p.Vozidlo AS VARCHAR(30)) + '|' +
 ISNULL(CONVERT(VARCHAR(19),p.DatumProdeje,120),'') + '|' +
 ISNULL(CONVERT(VARCHAR(30),p.GCRecord),'')
FROM dbo.Prodej p JOIN dbo.Vozidlo v ON v.OID=p.Vozidlo
WHERE v.VIN IN ({vin_sql})
ORDER BY p.Vozidlo,p.DatumProdeje;
GO
SELECT '__BUY__|' + CAST(x.Vozidlo AS VARCHAR(30)) + '|' +
 ISNULL(CONVERT(VARCHAR(19),x.DatumVykupu,120),'') + '|' +
 ISNULL(CONVERT(VARCHAR(30),x.GCRecord),'')
FROM dbo.VykupVozidla x JOIN dbo.Vozidlo v ON v.OID=x.Vozidlo
WHERE v.VIN IN ({vin_sql})
ORDER BY x.Vozidlo,x.DatumVykupu;
GO
SELECT '__COMMISSION_BUY__|' + CAST(x.Vozidlo AS VARCHAR(30)) + '|' +
 ISNULL(CONVERT(VARCHAR(19),x.DatumVykupu,120),'') + '|' +
 ISNULL(CONVERT(VARCHAR(30),x.GCRecord),'')
FROM dbo.VykoupeniZKomise x JOIN dbo.Vozidlo v ON v.OID=x.Vozidlo
WHERE v.VIN IN ({vin_sql})
ORDER BY x.Vozidlo,x.DatumVykupu;
GO
"""
        tirbazar.validate_read_only(sql)
        env = os.environ.copy()
        if os.name != "nt":
            env["FREETDSCONF"] = str(freetds_conf); env["TDSVER"] = "7.4"
        try:
            result = tirbazar.subprocess.run([str(tsql), "-S", "tirbazar", "-U", config.username, "-P", password],
                input=sql, capture_output=True, text=True, env=env, timeout=120)
        finally:
            password = ""
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "SQL diagnostika selhala.").strip())
        payload["lines"] = [x.strip() for x in (result.stdout or "").splitlines()
                            if any(tag in x for tag in ("__CARD__|","__SALE__|","__BUY__|","__COMMISSION_BUY__|"))]

        # Ověření stejného objektu, který skutečně vstupuje do hromadné kontroly.
        vehicles, _ = tirbazar.load_tirbazar_vehicles(config)
        for vehicle in vehicles:
            if getattr(vehicle, "vin", "") == "WF04XXWPG4GR04000":
                payload["lines"].append(
                    "__LOADED__|"
                    + str(getattr(vehicle, "oid", "") or "") + "|"
                    + str(getattr(vehicle, "stav", "") or "") + "|"
                    + str(getattr(vehicle, "datum_vykupu", "") or "") + "|"
                    + str(getattr(vehicle, "datum_prodeje", "") or "") + "|"
                    + str(getattr(vehicle, "kupujici_ico", "") or "") + "|"
                    + str(getattr(vehicle, "kupujici_nazev", "") or "") + "|"
                    + str(tirbazar._requires_pov_check(vehicle)) + "|"
                    + str(tirbazar._is_sold_to_vans_renting(vehicle))
                )
    except Exception as exc:
        payload["error"] = str(exc).strip() or exc.__class__.__name__
    response = requests.post(f"{CLOUD_URL}/api/agent/known-sold-result", headers=_headers(), json=payload, timeout=45)
    response.raise_for_status()

def _error_snapshot(exc: Exception) -> dict[str, Any]:
    message = str(exc).strip() or exc.__class__.__name__
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    return {
        "running": False, "started_at": None, "finished_at": now, "error": message,
        "progress": {"percent": 100, "phase": "Kontrola skončila chybou", "eta_seconds": 0},
        "sources": {
            "tirbazar": {"state": "error", "status": "Kontrola se nepodařila", "detail": message},
            "uniqa": {"state": "idle", "status": "Neprovedeno", "detail": "Kontrola skončila před dokončením."},
            "allianz": {"state": "idle", "status": "Neprovedeno", "detail": "Kontrola skončila před dokončením."},
        },
        "summary": {"active": 0, "ok_total": 0, "ok_uniqa": 0, "ok_allianz": 0, "missing": 0, "deposit": 0, "sold_uniqa": 0, "extra_uniqa": 0},
        "results": [], "agent": {"id": AGENT_ID, "computer": platform.node(), "system": platform.system()},
        "check_id": _ACTIVE_CHECK_ID,
        "run_id": _ACTIVE_RUN_ID,
        "message_seq": _MESSAGE_SEQ + 1,
    }


def run_and_sync(reason: str, command_id: str = "", notify: bool = True) -> None:
    global _ACTIVE_CHECK_ID, _ACTIVE_RUN_ID, _MESSAGE_SEQ
    _ACTIVE_RUN_ID = uuid.uuid4().hex
    _MESSAGE_SEQ = 0
    _ACTIVE_CHECK_ID = str(command_id or "").strip()
    _auto_update_from_github()
    print(); print("=============================================="); print(" DENNI POV - ONLINE SYNCHRONIZACE"); print("==============================================")
    print(f"Důvod kontroly: {reason}")
    print("Načítám TIRBazar -> Uniqa -> Allianz...")
    snapshot = run_local_check(progress_callback=push_snapshot)
    if snapshot.get("error"):
        print("Kontrola skončila chybou:", snapshot.get("error"))
    else:
        print("Kontrola dokončena. Ukládám výsledky na web...")
    push_snapshot(snapshot)
    print("Online web byl aktualizován:", CLOUD_URL)
    if notify and not snapshot.get("error"):
        _send_result_email(snapshot)


def export_audit(command: dict[str, Any]) -> None:
    """Načte kompletní audit až na výslovný požadavek z webu."""
    global _ACTIVE_RUN_ID, _MESSAGE_SEQ
    _ACTIVE_RUN_ID = uuid.uuid4().hex
    _MESSAGE_SEQ = 0
    command_id = str(command.get("id") or "")
    local_app = _load_local_app()
    _reset_for_run(local_app)
    local_app._run_check_worker()
    complete_snapshot = local_app._snapshot()
    audit = dict(complete_snapshot.get("audit") or {})
    snapshot = _decorate_snapshot(complete_snapshot)
    if snapshot.get("error") or snapshot.get("running") or not snapshot.get("finished_at"):
        raise RuntimeError("Audit nemá úspěšně dokončenou kontrolu; export zastaven.")
    if not audit.get("sql") or not audit.get("results"):
        raise RuntimeError("Chybí kompletní audit SQL nebo výsledky stejného běhu.")
    response = requests.post(
        f"{CLOUD_URL}/api/agent/audit-result",
        headers=_headers(),
        json={"id": command_id, "audit": audit, "snapshot": snapshot},
        timeout=90,
    )
    response.raise_for_status()


def send_service_diagnostics(command: dict[str, Any]) -> None:
    """Read-only, bounded diagnostic from the fixed service directory."""
    import re
    command_id = str(command.get("id") or "")
    base = Path(__file__).resolve().parent
    root = base.parent
    candidates = [
        root / "logs" / "agent.log",
        root / "logs" / "service.log",
        root / "agent.log",
        root / "service.log",
        root / "stdout.log",
        root / "stderr.log",
        root / "DENNI_POV_SERVICE.log",
        Path(os.getenv("LOCALAPPDATA", str(root))) / "DENNI_POV_KONTROLA" / "online-agent.log",
        Path(os.getenv("LOCALAPPDATA", str(root))) / "DENNI_POV_KONTROLA" / "stuck-check.log",
    ]
    found = []
    for path in candidates:
        try:
            if not path.is_file() or path.stat().st_size > 50_000_000:
                continue
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 12000))
                tail = stream.read(12000).decode("utf-8", errors="replace")
            # Do not send credentials, bearer headers or connection strings.
            tail = re.sub(r"(?im)^(.*(?:password|passwd|secret|token|authorization|api.key|connection.string).*)$", "[REDACTED]", tail)
            tail = re.sub(r"(?i)Bearer\\s+[^\\s\\\"']+", "Bearer [REDACTED]", tail)
            found.append({"file": path.name, "modified_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(), "tail": tail[-8000:]})
        except (OSError, ValueError):
            continue
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=base, capture_output=True, text=True, timeout=10)
    payload = {
        "id": command_id,
        "agent": AGENT_ID,
        "commit": commit.stdout.strip() if commit.returncode == 0 else "",
        "credential_protected": __import__("agent_credentials").token_path().is_file(),
        "outbox_pending": len(agent_outbox.pending()),
        "logs": found[:6],
        "checked_at": datetime.now().isoformat(),
        "message": "" if found else "Ve známých umístěních nebyl nalezen lokální log služby.",
    }
    requests.post(f"{CLOUD_URL}/api/agent/diagnostics-result", headers=_headers(), json=payload, timeout=30).raise_for_status()


def main() -> int:
    parser = argparse.ArgumentParser(description="DENNI POV kancelářský agent pro Render")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-initial", action="store_true")
    args = parser.parse_args()
    try:
        _validate_agent_computer()
    except RuntimeError as exc:
        print(f"CHYBA: {exc}")
        return 78
    print("DENNI POV - kancelářský agent")
    print("Povolený agent:", AGENT_ID)
    print("Online web:", CLOUD_URL)
    print("Automatická kontrola: denně v 10:00 a 17:00 (Europe/Prague).")
    print("Tento proces musí běžet na počítači, který vidí TIRBazar SQL a má přístup do Uniqa.")
    try:
        if not bootstrap_credentials(CLOUD_URL, AGENT_ID):
            print('Chybí bezpečné přihlašovací údaje agenta.')
            return 78
    except Exception as exc:
        print('Bezpečné přihlášení agenta se nezdařilo:', exc.__class__.__name__)
        return 78
    if args.once:
        run_and_sync("ruční jednorázová synchronizace"); return 0
    last_command_id = ""
    next_auto = _next_scheduled_run()
    print(f"Další automatická kontrola: {next_auto:%d.%m.%Y %H:%M}")
    while True:
        try:
            try:
                agent_outbox.flush(_send_snapshot)
                command = get_command()
            except requests.RequestException as exc:
                # A temporary Render timeout is not a check result. Never
                # replace the last valid vehicle snapshot with an empty error.
                print("Web dočasně neodpovídá; poslední výsledek zůstává zachován:", exc)
                time.sleep(max(5, POLL_SECONDS))
                continue
            command_id = str((command or {}).get("id", ""))
            if command_id and command_id != last_command_id:
                last_command_id = command_id
                action = str((command or {}).get("action") or "run_check")
                if command.get('sql_only'):
                    sample_tirbazar(command)
                elif action == "service_diagnostics":
                    send_service_diagnostics(command or {})
                elif action == "lookup_vehicle":
                    lookup_vehicle(command or {})
                elif action == "export_audit":
                    export_audit(command or {})
                elif action == "sample_tirbazar":
                    sample_tirbazar(command or {})
                else:
                    run_and_sync("požadavek z online webu", command_id=command_id, notify=not command.get('audit_no_notifications'))
            elif datetime.now(PRAGUE_TZ) >= next_auto:
                run_and_sync(f"automatická kontrola {next_auto:%H:%M} Europe/Prague")
                next_auto = _next_scheduled_run(datetime.now(PRAGUE_TZ))
                print(f"Další automatická kontrola: {next_auto:%d.%m.%Y %H:%M}")
        except KeyboardInterrupt:
            print("\nAgent ukončen."); return 0
        except Exception as exc:
            print("Synchronizace se nepodařila:", exc)
            try:
                push_snapshot(_error_snapshot(exc)); print("Chyba byla odeslána na online web.")
            except Exception as report_exc:
                print("Nepodařilo se odeslat chybu na online web:", report_exc)
            if isinstance(exc, TimeoutError):
                print("Watchdog ukončuje agenta; Windows služba jej znovu spustí.")
                return 124
        time.sleep(max(5, POLL_SECONDS))


if __name__ == "__main__":
    sys.exit(main())
