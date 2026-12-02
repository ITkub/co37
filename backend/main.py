"""
CO-37 - Backend

Betriebsart: lokales Netz. Agents melden sich frei an und werden im
Dashboard freigegeben. Es gibt keine Enrollment-Tokens und kein manuelles
Anlegen von Hosts - Hosts entstehen ausschliesslich durch Anmeldung.

Start:
    uvicorn main:app --host 0.0.0.0 --port 8080
"""
import hashlib
import json
import os
import importlib.util
import re
import shutil
import secrets
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, get_args

from fastapi import (
    Depends, FastAPI, File, Form, Header, HTTPException,
    Path as PfadParam, Query, Request, UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field as PydField, PlainSerializer, field_validator
from typing_extensions import Annotated
from sqlalchemy import delete, event, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, create_engine, select

import joblog
import qrsvg
import syslogfwd
import totp
import license
import migrate
import installpaket
import release_sig
import update_manager
import github_update
from checkmk import CheckmkClient, CheckmkError
from crypto import CryptoNotConfigured, decrypt, encrypt, hash_token, is_configured
from utctime import (
    UTC, as_local, ensure_utc, from_timestamp, local_wall_to_utc, localnow, utcnow,
)
from models import (
    Area, ApprovalState, AuditEntry, Host, HostStatus, InstallToken, Job,
    JobState, JobType, LoginSession, OSType, PendingLogin, Role, Setting,
    UpdatePackage, User,
)

# ======================================================================
# Scheduling - herausgeloest am 2026-11-10
# ======================================================================
# Wann ein Auftrag faellig ist und wann einer tot ist, steht seit 0.49.0
# in backend/scheduling.py. Hier zurueckgeholt, damit die sechs
# Pruefreihen, die diese Namen unter main. ansprechen, unveraendert
# weiterlaufen - sie sind das Sicherungsnetz des Umbaus.
#
# BACKEND_START steht ABSICHTLICH nicht in dieser Liste.
# tests/jobstille-test.py SETZT den Wert, um die Zeit vorzuspulen; gaebe
# es ihn hier ebenfalls, traefe die Zuweisung die eine Bindung und die
# Abfrage die andere. Das ist F-12/F-14. tests/scheduling-export-test.py
# haelt beides fest: dass die uebrigen Namen auf DASSELBE Objekt zeigen,
# und dass BACKEND_START hier fehlt.
import scheduling
from scheduling import (
    DAYS, JOB_LOG_SILENCE, JOB_MAX_RUNTIME, JOB_MAX_WAIT,
    MAX_JOB_DELIVERIES, PATCH_MAX_RUNS_PER_SLOT, REDELIVER_AFTER,
    _followup_due, _schedule_due, area_patch_due, job_verstummt,
    job_vom_server_abbrechen, patch_due, verfallsgrund,
)

DB_URL = os.getenv("CO37_DB", "sqlite:///./co37.db")
AGENT_OFFLINE_AFTER = int(os.getenv("CO37_OFFLINE_SECONDS", "180"))
DATA_DIR = Path(os.getenv("CO37_DATA", "/opt/co37/data"))

# state/ ist die Gegenrichtung zu data/: dorthin schreibt der als root
# laufende Watcher, und das Backend liest nur. Siehe setup.sh.
STATE_DIR = Path(__file__).resolve().parent.parent / "state"

# Die fertigen Agent-Pakete (F-29 der Pruefung vom 2026-08-31).
#
# Bis 0.37.9 lag das Verzeichnis unter data/ und gehoerte damit co37 -
# waehrend build_packages.sh als root laeuft und mit open(ziel, "wb")
# hineinschreibt. Das folgt einer Verknuepfung. co37 konnte also unter
# dem erwarteten Paketnamen einen Link auf eine beliebige Datei legen und
# den Bau mit einer einzigen Datei im Eingang (build_request.json)
# ausloesen - root schrieb dann dorthin. Dasselbe Muster wie F-18 und
# F-20, nur eine Ebene weiter: nicht was der Watcher schreibt, sondern
# was das Bauskript schreibt.
#
# Gleiche Antwort wie damals, und aus demselben Grund strukturell statt
# per O_NOFOLLOW an der einzelnen Schreibstelle: solange das
# ELTERNverzeichnis co37 gehoert, laesst sich der ganze Eintrag umhaengen.
PKG_DIR = STATE_DIR / "packages"

# Wo die Pakete bis 0.37.9 lagen. Nur noch zum Lesen, fuer die eine
# Runde zwischen Einspielen und dem ersten Neubau.
PKG_DIR_ALT = DATA_DIR / "packages"

AGENT_SRC = Path(__file__).resolve().parent.parent / "agent" / "agent.py"

# Lokales Geheimnis fuer den Ueberwachungs-Endpunkt (/api/v1/monitoring,
# seit 0.40.0). Liegt unter data/, gehoert damit co37 und ist mit 0600
# nur fuer diesen Benutzer lesbar - der als root laufende Checkmk-Agent
# liest es ebenfalls, root umgeht die Rechte.
#
# WARUM ein Token UND Loopback (siehe monitoring()): "loopback" bestimmt
# CO-37 ueber die echte TCP-Gegenstelle (peer_ip, uvicorn laeuft mit
# --no-proxy-headers). Steht der Reverse Proxy auf DEMSELBEN Host
# (proxy_pass 127.0.0.1:8080), ist die Gegenstelle 127.0.0.1 - eine reine
# Loopback-Schranke waere ueber so einen Proxy von aussen erreichbar. Das
# Token schliesst das: von aussen kommt keiner an die lokale Datei.
MONITOR_TOKEN_FILE = DATA_DIR / "monitor.token"


def monitor_token() -> str:
    """
    Gibt das lokale Ueberwachungs-Token zurueck und legt es beim ersten
    Aufruf an. O_NOFOLLOW und O_EXCL an der Schreibstelle: ein
    untergeschobener Symlink oder eine bereits bestehende Datei bricht das
    Anlegen ab, statt woandershin zu schreiben.
    """
    try:
        roh = MONITOR_TOKEN_FILE.read_text(encoding="ascii").strip()
        if roh:
            return roh
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        return ""
    token = secrets.token_urlsafe(32)
    try:
        MONITOR_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        # O_NOFOLLOW gibt es nur unter Unix. Unter Windows wirft schon
        # der Attributzugriff, das except unten faengt es ab, und
        # monitor_token() gibt dann dauerhaft einen leeren String
        # zurueck - die Ueberwachung ist damit auf einer
        # Windows-Installation tot, ohne dass irgendwo etwas steht.
        # Aufgefallen am 2026-10-21, weil tests/monitoring-test.py auf
        # dem Entwicklungsrechner nach der ersten Pruefung abbrach.
        # Der Symlink-Schutz entfaellt dort; Windows kennt die
        # Angriffsart in dieser Form nicht, und der Betrieb laeuft
        # ohnehin unter Linux, wo das Flag gesetzt bleibt.
        fd = os.open(
            MONITOR_TOKEN_FILE,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(token + "\n")
        return token
    except FileExistsError:
        # Ein zweiter Prozess war schneller - dessen Wert gilt.
        try:
            return MONITOR_TOKEN_FILE.read_text(encoding="ascii").strip()
        except Exception:  # noqa: BLE001
            return ""
    except Exception:  # noqa: BLE001
        return ""


def paketverzeichnis() -> Path:
    """
    Das Verzeichnis, aus dem Pakete ausgeliefert werden.

    Nach dem Einspielen von 0.37.10 ist state/packages noch leer, bis der
    Watcher einmal gebaut hat. Solange dort nichts liegt, wird der alte
    Ort gelesen - sonst zeigte die Oberflaeche fuer eine Runde gar keine
    Pakete an.
    """
    if PKG_DIR.is_dir() and any(PKG_DIR.glob("co37-agent*")):
        return PKG_DIR
    if PKG_DIR_ALT.is_dir() and any(PKG_DIR_ALT.glob("co37-agent*")):
        return PKG_DIR_ALT
    return PKG_DIR

# ======================================================================
# Zwei PRAGMAs, die SQLite nicht von sich aus setzt
# ======================================================================
# WAL: ab Werk laeuft SQLite im Rollback-Journal, und dort sperrt ein
# Schreiber die ganze Datei - auch gegen Leser. Das Backend bedient die
# Heartbeats im Threadpool; zwei Hosts, die sich im selben Augenblick
# melden, waehrend nebenher ein Auftrag geschrieben wird, bekommen dann
# eine 500 statt einer kurzen Wartezeit.
#
# busy_timeout: ohne ihn wartet ein blockierter Schreiber GAR NICHT,
# sondern scheitert sofort mit "database is locked". WAL allein genuegt
# also nicht - Schreiber serialisieren auch dort, WAL nimmt nur die
# Leser aus dem Weg. Fuenf Sekunden sind reichlich fuer Schreibvorgaenge,
# die hier Millisekunden dauern, und weit unter jedem HTTP-Timeout.
#
# synchronous bleibt bewusst auf FULL. NORMAL ist der uebliche Begleiter
# von WAL und schneller; er kann bei Stromausfall die letzten
# Transaktionen verlieren, ohne die Datei zu beschaedigen. Fuer das
# Pruefprotokoll nach OPS.1.1.5 ist das der falsche Tausch.
#
# Der WAL-Modus steht im Dateikopf und BLEIBT - wer die Zeile hier
# wieder entfernt, bekommt das Rollback-Journal nicht zurueck. Dazu
# braucht es ein ausdrueckliches 'PRAGMA journal_mode=DELETE'.
BUSY_TIMEOUT_MS = 5000


def sqlite_pragmas_anhaengen(motor):
    """
    Haengt die PRAGMAs an EINEN Motor - nicht global an Engine.

    Global waere kuerzer und falsch: die Pruefreihen bringen eigene
    Motoren mit, und schema-drift-test.py misst an seinem gezielt das
    Sperrverhalten. Ein globaler Listener wuerde genau das verstellen,
    und der Fehlschlag haette mit der Reihe nichts zu tun.
    """
    @event.listens_for(motor, "connect")
    def _setzen(verbindung, _verbindungsdaten):
        zeiger = verbindung.cursor()
        try:
            zeiger.execute("PRAGMA journal_mode=WAL")
            zeiger.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS:d}")
        finally:
            zeiger.close()
    return motor


engine = create_engine(DB_URL, connect_args={"check_same_thread": False})
sqlite_pragmas_anhaengen(engine)


def get_session():
    with Session(engine) as session:
        yield session


SCHEMA_REPORT: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    SQLModel.metadata.create_all(engine)

    # Schema abgleichen, bevor irgendetwas darauf zugreift. Ohne diesen
    # Schritt liefert eine Datenbank aus einer aelteren Fassung 500er
    # bei jeder Host-Abfrage.
    global SCHEMA_REPORT
    try:
        SCHEMA_REPORT = migrate.migrate(engine)
        if SCHEMA_REPORT.get("added") or SCHEMA_REPORT.get("migrated"):
            print(f"Schema angepasst: {SCHEMA_REPORT}", flush=True)
        # Getrennt und ohne Bedingung: ein misslungener Abgleich ergaenzt
        # nichts und baut nichts um, faellt also durch die Zeile darueber.
        # Auf OPS01 stand der Grund deshalb am 2026-09-08 nur im
        # Bericht, den niemand abruft - die Anlage schwieg, und der
        # Umbau war trotzdem nicht passiert.
        for satz in SCHEMA_REPORT.get("problems", []):
            print(f"Schema-Abgleich unvollstaendig: {satz}", flush=True)
    except Exception as exc:  # noqa: BLE001
        SCHEMA_REPORT = {"error": str(exc)}
        print(f"Schema-Migration fehlgeschlagen: {exc}", flush=True)

    # Ohne mindestens einen Benutzer kaeme niemand mehr hinein. Legt beim
    # allerersten Start admin/admin an, danach passiert hier nichts mehr.
    try:
        with Session(engine) as session:
            bootstrap_admin(session)
            # Proxy-Einstellungen in den Zwischenspeicher: sie werden bei
            # jeder einzelnen Anfrage gebraucht.
            load_proxy_config(session)
            load_syslog_config(session)
            load_license(session)
        # Ueberwachungs-Token beim Start anlegen, damit die Datei mit den
        # richtigen Rechten (0600, co37) existiert, bevor der erste
        # Checkmk-Lauf sie liest.
        monitor_token()
    except Exception as exc:  # noqa: BLE001
        print(f"Startbenutzer konnte nicht angelegt werden: {exc}", flush=True)

    # Nach einem Systemupdate steht eine neue agent.py bereit. Ist das
    # automatische Ausrollen eingeschaltet, wird es hier angestossen.
    try:
        with Session(engine) as session:
            version = agent_source_version()
            last = _setting(session, "agent_roll_version")
            if version != "unbekannt" and version != last:
                res = start_agent_rollout(session)
                print(f"Agent-Ausrollen nach Update: {res}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"Agent-Ausrollen konnte nicht gestartet werden: {exc}", flush=True)

    try:
        with Session(engine) as session:
            umgestellt = klartext_verschluesseln(session)
            session.commit()
        if umgestellt:
            print(f"{umgestellt} Geheimfeld(er) von Klartext auf "
                  f"verschluesselt umgestellt", flush=True)
        elif not is_configured():
            print("CO37_SECRET_KEY fehlt - Geheimfelder nicht geprueft",
                  flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"Geheimfelder konnten nicht umgestellt werden: {exc}",
              flush=True)

    try:
        removed = joblog.prune()
        # Gerade bereinigt - das erste Schreiben danach muss es nicht
        # gleich noch einmal tun.
        joblog._letzte_bereinigung = time.monotonic()
        if removed:
            print(f"{removed} alte Auftragsprotokolle entfernt", flush=True)
    except Exception:  # noqa: BLE001
        pass

    # Das Pruefprotokoll waechst nur ueber audit(), und dort wird die
    # Frist auch geprueft - fuer den laufenden Betrieb genuegt das. Hier
    # steht es trotzdem, fuer den Fall, dass ueber Monate niemand etwas
    # tut: dann kaeme sonst nie ein Aufruf, der nachsieht, und Eintraege
    # blieben ueber die Frist hinaus liegen.
    global _letzte_bereinigung
    try:
        with Session(engine) as session:
            entfernt = pruefprotokoll_bereinigen(session)
            if entfernt:
                session.commit()
                print(f"{entfernt} alte Protokolleintraege entfernt",
                      flush=True)
        # Den Zaehler mitsetzen, sonst haengt der naechste Lauf davon ab,
        # wie lange die Maschine schon laeuft: time.monotonic() ist unter
        # Linux die Betriebsdauer, und auf einem Server mit Wochen Uptime
        # waere die Frist beim allerersten audit() sofort abgelaufen.
        _letzte_bereinigung = time.monotonic()
    except Exception as exc:  # noqa: BLE001
        print(f"Pruefprotokoll konnte nicht bereinigt werden: {exc}",
              flush=True)

    yield


# Die eingebaute API-Beschreibung ist AB WERK AUS.
#
# /docs, /redoc und /openapi.json haengen an keiner Anmeldung; der
# HTTPS-Zwang prueft nur das Schema. Wer den Server erreicht, bekaeme
# sonst unangemeldet die vollstaendige Routenkarte samt interaktivem
# Tester - fuer ein Werkzeug, dessen Administrator auf jedem Host
# Auftraege als SYSTEM anlegen kann, senkt das einem Angreifer die
# Einarbeitung auf null (Blackbox-Lauf 2026-09-09, B-01). Die Oberflaeche
# braucht die Beschreibung nicht.
#
# Wer sie doch will - etwa eigene Entwickler -, setzt CO37_API_DOCS in
# backend.env auf einen Wert; dann ist sie wie zuvor unangemeldet offen,
# eine bewusste Entscheidung des Betreibers. Gleiche Bauform wie
# CO37_AUDIT_ARCHIVE.
#
# Der Fuzzing-Lauf (Runde 6) braucht die openapi.json NICHT ueber diese
# Route: sie laesst sich mit app.openapi() aus dem App-Objekt erzeugen -
# siehe den Kommentar oben in tests/eingaben-test.py.
API_DOCS = os.getenv("CO37_API_DOCS", "").strip()

app = FastAPI(
    title="CO-37",
    version=update_manager.get_current_version(),
    lifespan=lifespan,
    docs_url="/docs" if API_DOCS else None,
    redoc_url="/redoc" if API_DOCS else None,
    openapi_url="/openapi.json" if API_DOCS else None,
)

# CORS: standardmaessig gar keine fremde Herkunft.
#
# Vorher stand hier allow_origins=["*"]. Die Anmeldung laeuft ueber eine
# eigene Kopfzeile und nicht ueber Cookies - echtes CSRF war damit
# weitgehend ausgeschlossen. Erreichbar waren aber die offenen Routen von
# jeder beliebigen Webseite aus: eine Seite im Browser eines Mitarbeiters
# konnte Anmeldeversuche gegen den internen Server fahren oder Hosts
# anmelden.
#
# Die Oberflaeche wird vom selben Ursprung ausgeliefert wie die API und
# braucht CORS nicht. Wer eine eigene Anwendung dagegen baut, traegt ihre
# Adresse in CO37_CORS_ORIGINS ein, mehrere mit Komma getrennt.
_cors_origins = [
    o.strip() for o in os.getenv("CO37_CORS_ORIGINS", "").split(",") if o.strip()
]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-Session",
                       "X-Agent-Token", "X-Install-Token"],
    )


# Regeln fuer den Browser. Zusammengesetzt einmal beim Start, damit nicht
# bei jeder Antwort neu gebaut wird.
#
# script-src kommt ohne 'unsafe-inline' aus: das Skript liegt in app.js,
# und die Klicks laufen ueber data-Attribute statt ueber onclick. Damit
# wird eingeschleustes Skript gar nicht erst ausgefuehrt - vorher war
# genau das nicht der Fall, und die Regel schuetzte nur gegen das
# Nachladen fremder Dateien.
#
# Bei style-src bleibt 'unsafe-inline' stehen: das Markup ist voller
# style-Attribute. Eingeschleustes CSS richtet mit den uebrigen Regeln
# wenig an, und ein Umbau waere umfangreich ohne echten Gewinn.
#
# Weiter von Bedeutung:
#   connect-src 'self'   - eingeschleustes Skript koennte das
#                          Sitzungstoken nirgendwohin senden
#   frame-ancestors none - die Oberflaeche laesst sich nicht in eine
#                          fremde Seite einbetten (Clickjacking)
#
# Keine fremden Adressen mehr: die Schriften liegen unter frontend/fonts
# und werden von hier ausgeliefert.
CSP = "; ".join([
    "default-src 'self'",
    # Ohne 'unsafe-inline': das Skript liegt in einer eigenen Datei, und
    # es gibt keine onclick-Attribute mehr im Markup. Damit greift der
    # Schutz wirklich - eingeschleustes Skript wird nicht ausgefuehrt.
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "font-src 'self'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "form-action 'self'",
    "base-uri 'none'",
    "object-src 'none'",
    "frame-ancestors 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    # frame-ancestors deckt das ab; die aeltere Kopfzeile bleibt fuer
    # Browser, die sie noch brauchen.
    "X-Frame-Options": "DENY",
    # Verhindert, dass der Browser den Inhaltstyp erraet - eine
    # hochgeladene Datei soll nicht als Skript ausgefuehrt werden.
    "X-Content-Type-Options": "nosniff",
    # Die Adresse enthaelt zwar keine Geheimnisse, aber es gibt keinen
    # Grund, den internen Namen des Servers nach aussen zu tragen.
    "Referrer-Policy": "no-referrer",
}


def disable_https_only(reason: str):
    """Schaltet den Zwang ab und vermerkt es im Pruefprotokoll."""
    with Session(engine) as session:
        set_setting(session, SET_HTTPS_ONLY, "false")
        set_setting(session, SET_HTTPS_DEADLINE, "")
        audit(session, "system", "https-only.auto-off", reason, None)
        session.commit()
        load_proxy_config(session)


def claims_https(request: Optional[Request]) -> bool:
    """
    Behauptet die Anfrage, verschluesselt hereingekommen zu sein?

    Ohne Ruecksicht darauf, ob das belegt ist - genau diese Unterscheidung
    braucht die Pruefung unten.
    """
    if not request:
        return False
    proto = request.headers.get("x-forwarded-proto", "")
    if proto.split(",")[0].strip().lower() == "https":
        return True
    return request.url.scheme == "https"


def https_only_check(request: Request):
    """
    Prueft, ob eine Anfrage hereindarf. Gibt eine fertige Antwort zurueck,
    wenn abgewiesen wird, sonst None.

    Zwei Regeln, die unabhaengig voneinander gelten:

    1. Verschluesselt nur ueber den eingetragenen Proxy. Eine Anfrage, die
       'https' behauptet, aber woanders herkommt, ist eine unbelegte
       Behauptung - CO-37 selbst nimmt kein TLS entgegen. Sie wird
       abgewiesen statt stillschweigend als unverschluesselt behandelt.
       Gilt immer, auch ohne den Schalter.

    2. Ist der Schalter an, wird alles Unverschluesselte abgewiesen.

    Unverschluesselt bleibt also erreichbar, bis der Schalter gesetzt
    wird - sonst waere das System nach einem Update fuer jeden
    unerreichbar, der noch keinen Proxy eingetragen hat.
    """
    # Rueckfall zuerst, vor jeder Abweisung: ist die Frist verstrichen,
    # ohne dass sich jemand ueber HTTPS angemeldet hat, schaltet sich der
    # Zwang selbst ab. Ohne das sperrt ein falsch eingetragener Proxy
    # dauerhaft aus.
    deadline = _PROXY_CFG["deadline"]
    if _PROXY_CFG["https_only"] and deadline and utcnow() >= deadline:
        disable_https_only(
            f"binnen {HTTPS_CONFIRM_MINUTES} Minuten keine Anmeldung ueber "
            f"HTTPS - zurueck auf unverschluesselten Zugang"
        )

    # Zwei rein lokale Routen bleiben ueber Loopback frei:
    #
    #   /api/health      - der Watcher ruft sie nach einem Update ueber
    #                      127.0.0.1 auf; bekaeme er hier 403, hielte er
    #                      das Update fuer fehlgeschlagen und spielte die
    #                      Sicherung zurueck.
    #   /api/v1/monitoring - der Checkmk-Local-Check spricht das Backend
    #                      ueber 127.0.0.1 an. CO-37 nimmt selbst kein TLS
    #                      entgegen, der Check kann also nur unverschluesselt
    #                      auf Loopback zugreifen. Ohne die Ausnahme lieferte
    #                      der Check unter HTTPS-Zwang dauerhaft 403.
    #
    # Bewusst nur diese beiden Routen und nicht Loopback insgesamt: sonst
    # stuende die gesamte Schnittstelle jedem offen, der auf dem Rechner
    # eine Shell hat. Beide sind fuer sich abgesichert - /api/v1/monitoring
    # verlangt zusaetzlich das lokale Token, sonst 404.
    if request.url.path in ("/api/health", "/api/v1/monitoring") \
            and is_loopback(request):
        return None

    # Regel 1
    if claims_https(request) and not via_trusted_proxy(request):
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Verschluesselte Anfragen werden nur vom "
                          "eingetragenen Proxy angenommen. Dessen Adresse "
                          "unter Einstellungen / Zugang eintragen - "
                          "erreichbar ueber den unverschluesselten Port."
            },
        )

    # Regel 2
    if not _PROXY_CFG["https_only"]:
        return None

    if request_is_https(request):
        return None

    return JSONResponse(
        status_code=403,
        content={
            "detail": "Dieser Zugang ist auf HTTPS beschraenkt. Bitte den "
                      "eingerichteten Namen mit https:// verwenden."
        },
    )


# ======================================================================
# Obergrenze fuer den Anfragekoerper (F-56 der Pruefung vom 2026-09-03)
# ======================================================================
# Es gab keine. Weder uvicorn noch Starlette noch FastAPI setzen von sich
# aus eine, und in setup.sh und REVERSE-PROXY.md stand dazu nichts.
#
# Nachgemessen am 2026-09-03 gegen ein Testbackend:
#
#   400 MB an PATCH /api/v1/hosts/1   -> 200 nach 19 s, Prozess bei 1,0 GB
#   200 MB an POST /api/v1/agent/enroll -> 400 nach 4 s, Prozess bei 1,1 GB
#
# Die zweite Zeile ist die schlimmere: /agent/enroll ist ABSICHTLICH offen
# (F-08 - der Schutz dort ist die Freigabe durch einen Menschen, nicht die
# Anmeldung). Der Koerper wird vollstaendig in den Speicher gelesen, bevor
# irgendeine Pruefung greift; die 400 kommt erst danach. Wer den Port
# erreicht, kann den Dienst also ohne Zugangsdaten in den Speicher treiben
# - und das Backend laeuft als einziger Prozess fuer alles.
#
# Die Drosselung aus F-08 hilft nicht: sie zaehlt Anmeldungen, nicht
# Bytes, und 50 Versuche in 15 Minuten reichen bei dieser Groesse.
#
# Gezaehlt wird in beiden Formen: Content-Length vorab, weil das den Fall
# ohne einen einzigen gelesenen Byte erledigt, UND beim Lesen mit, weil
# eine Anfrage mit "Transfer-Encoding: chunked" gar keine Content-Length
# hat. Nur das erste zu pruefen waere eine Schranke, die sich durch
# Weglassen einer Kopfzeile umgehen laesst.
#
# 32 MiB: das groesste, was hier je legitim hereinkommt, ist das
# Update-Paket ueber /api/v1/update/upload - zurzeit 573 KB. Die Grenze
# ist bewusst grosszuegig; sie soll den Missbrauch abschneiden, nicht den
# Betrieb.
# ----------------------------------------------------------------------
# Eine Grenze je Route, nicht eine fuer alle (F-62, Pruefung 2026-09-04)
# ----------------------------------------------------------------------
# 32 MiB fuer ALLES war zu grosszuegig. Der Koerper wird vollstaendig
# gelesen und ausgewertet, BEVOR irgendeine Route etwas prueft - vor der
# Anmeldung, vor dem Agent-Token, sogar vor der Drosselung. Nachgemessen
# am 2026-09-04 gegen ein Testbackend:
#
#   POST /login, 32 MiB Passwort, unangemeldet     -> 401 nach 1588 ms
#   POST /login, 16 Zeichen                        -> 401 nach  324 ms
#   POST /login, 32 MiB, Adresse bereits GESPERRT  -> 429 nach  323 ms
#   POST /login, kurz,   Adresse bereits gesperrt  -> 429 nach    3 ms
#
# Die dritte Zeile ist die wichtige: eine gesperrte Adresse kostet den
# Server weiterhin 320 ms je Anfrage, beliebig oft. Die Drosselung aus
# F-21/F-36 begrenzt Anmeldeversuche, nicht Arbeit - sie kann es gar
# nicht, weil sie erst laeuft, wenn der Koerper schon gelesen ist.
#
# Die Verstaerkung bei scrypt verschwindet mit der kleineren Grenze von
# selbst: gemessen 236 ms bei 16 Zeichen, 232 ms bei 1 MiB, 1109 ms bei
# 32 MiB. Deshalb steht hier KEINE Laengengrenze auf dem Passwortfeld -
# sie braechte nichts Messbares und koennte jemanden mit einem sehr
# langen Passwort aussperren. Bei einer Haertung, die den Betriebspfad
# treffen kann, ist das die falsche Reihenfolge (F-46 -> F-48).
#
# Die Vorgabe gilt fuer jede Route. Groesser ist die Ausnahme, und jede
# Ausnahme steht hier mit ihrem Grund:
KOERPER_MAX = int(os.getenv("CO37_MAX_BODY", str(1 * 1024 * 1024)))

KOERPER_AUSNAHMEN = {
    # Das Systemupdate als ZIP. Zurzeit rund 600 KB; die Grenze ist
    # bewusst weit, damit sie nicht beim naechsten Wachstum im Weg steht.
    "/api/v1/update/upload": 64 * 1024 * 1024,
    # Ein Scan meldet bis zu SCAN_MAX_UPDATES Pakete (5000). Mit Namen,
    # zwei Versionsangaben und der Groesse sind das ueberschlaegig 750 KB.
    "/api/v1/agent/scan-result": 8 * 1024 * 1024,
}


class KoerperGrenze:
    """Reines ASGI, damit abgewiesen wird, bevor jemand puffert."""

    def __init__(self, app, grenze: int, ausnahmen: dict):
        self.app = app
        self.grenze = grenze
        self.ausnahmen = ausnahmen

    def _grenze(self, scope) -> int:
        # Ueber scope["path"], nicht ueber request.url.path - genau der
        # Unterschied, den CVE-2026-48710 bestraft hat und der seit Runde 5
        # ueberall im Backend gilt.
        return self.ausnahmen.get(scope.get("path", ""), self.grenze)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        grenze = self._grenze(scope)

        for name, wert in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(wert) > grenze:
                        return await self._zu_gross(send)
                except ValueError:
                    pass

        gelesen = 0
        ueberschritten = False
        beantwortet = False

        async def zaehlend():
            nonlocal gelesen, ueberschritten
            nachricht = await receive()
            if nachricht["type"] == "http.request":
                gelesen += len(nachricht.get("body", b""))
                if gelesen > grenze:
                    ueberschritten = True
                    # Abbrechen statt weiterlesen - sonst puffert die
                    # Anwendung genau das, was hier verhindert werden soll.
                    return {"type": "http.disconnect"}
            return nachricht

        async def sendend(nachricht):
            # Die Anwendung sieht nur ein abgebrochenes JSON und antwortet
            # mit 400 "error parsing the body". Das ist der falsche Grund -
            # der Aufrufer soll erfahren, dass seine Anfrage zu gross war,
            # nicht dass sie kaputt war. Also die Antwort ersetzen.
            nonlocal beantwortet
            if not ueberschritten:
                return await send(nachricht)
            if beantwortet:
                return
            if nachricht["type"] == "http.response.start":
                beantwortet = True
                await self._zu_gross(send)

        await self.app(scope, zaehlend, sendend)

    async def _zu_gross(self, send):
        koerper = (b'{"detail":"Die Anfrage ist zu gross."}')
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length",
                                 str(len(koerper)).encode())]})
        await send({"type": "http.response.body", "body": koerper})


app.add_middleware(KoerperGrenze, grenze=KOERPER_MAX,
                   ausnahmen=KOERPER_AUSNAHMEN)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    denied = https_only_check(request)
    if denied is not None:
        response = denied
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


# ======================================================================
# Auth
# ======================================================================
SESSION_HOURS = int(os.getenv("CO37_SESSION_HOURS", "12"))

# scrypt aus der Standardbibliothek. Kein argon2, kein bcrypt - das waeren
# zusaetzliche Abhaengigkeiten fuer keinen Gewinn, den man hier merkt.
#
# WARUM NICHT N=2^17 (Pruefung vom 2026-09-03)
#
# Im Pruefdokument stand seit Runde 4: "scrypt mit N=2^14 entspricht dem
# Stand von etwa 2010; heutige Empfehlungen liegen bei N=2^17. Das ist
# eine Zahl, keine Umstellung." Die zweite Haelfte war falsch.
#
# scrypt braucht 128 * N * r Bytes. Nachgemessen in diesem Container:
#
#     N=2^14 r=8 p=1     58 ms     16 MB      (bisher)
#     N=2^14 r=8 p=5    232 ms     16 MB      <- gewaehlt
#     N=2^15 r=8 p=3    289 ms     32 MB
#     N=2^16 r=8 p=2    575 ms     64 MB
#     N=2^17 r=8 p=1    864 ms    128 MB
#
# Die Anmelderoute laeuft synchron im Threadpool - bei N=2^17 haelt jeder
# gleichzeitige Anmeldeversuch 128 MB. Die Drosselung aus F-21/F-36 zaehlt
# je Absenderadresse; genug verschiedene Adressen, und die Haertung des
# Passworts waere ein Hebel, den Dienst in den Speicher zu treiben. Genau
# das Muster, das im Pruefdokument unter "eine Sicherheitsmassnahme kann
# eine andere unbrauchbar machen" steht (F-11).
#
# Die OWASP-Empfehlung nennt neben 2^17/8/1 ausdruecklich gleichwertige
# Varianten mit kleinerem N und groesserem p, unter anderem 2^14/8/5. Die
# ist hier die richtige: gleicher Speicherbedarf wie bisher, viermal so
# viel Rechenzeit. Der Angreifer, gegen den scrypt schuetzt, hat die
# Datenbank in der Hand und rechnet offline - fuer den zaehlt der Faktor.
#
# maxmem muss mitgegeben werden: OpenSSL deckelt sonst bei 32 MB, und
# alles ueber N=2^15 scheitert mit "memory limit exceeded" statt zu
# rechnen. Bei den bisherigen Werten fiel das nicht auf.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 5
# Grosszuegig, damit auch ein alter Hash mit anderen Werten nachgerechnet
# werden kann - sonst liesse sich niemand mehr anmelden, dessen Passwort
# unter anderen Vorgaben gesetzt wurde.
SCRYPT_MAXMEM = 256 * 1024 * 1024


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt,
                        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
                        maxmem=SCRYPT_MAXMEM)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt_hex, hash_hex = stored.split("$")
        if kind != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=32,
                            maxmem=SCRYPT_MAXMEM)
    except Exception:  # noqa: BLE001
        return False
    return secrets.compare_digest(dk.hex(), hash_hex)


def veraltet(stored: str) -> bool:
    """
    Wurde dieser Hash mit schwaecheren Vorgaben gebildet als heute gelten?

    Ohne diese Frage haetten Bestandskonten fuer immer den Stand von
    0.37.14 - die Werte stehen im Hash und werden beim Pruefen von dort
    gelesen, eine Anhebung der Konstanten erreicht sie also nie. Genau
    dieselbe Falle wie bei F-14: ein Wert, den niemand liest.

    Verglichen wird der Aufwand, nicht die einzelnen Zahlen: N*r*p ist
    das, was der Angreifer offline bezahlen muss.
    """
    try:
        kind, n, r, p, _, _ = stored.split("$")
        if kind != "scrypt":
            return True
        return int(n) * int(r) * int(p) < SCRYPT_N * SCRYPT_R * SCRYPT_P
    except Exception:  # noqa: BLE001
        return True


# Vergleichs-Hash fuer unbekannte Benutzernamen (F-37 der Pruefung vom
# 2026-08-31).
#
# Bis 0.37.9 stand in login() 'hash_password("x")' - der Hash wurde bei
# JEDEM Versuch mit unbekanntem Namen neu gebildet. Damit lief scrypt
# zweimal statt einmal, und die Maszahme tat das Gegenteil dessen, was ihr
# Kommentar versprach:
#
#     bekanntes Konto  : 41.5 ms  (1x scrypt)
#     unbekanntes Konto: 83.0 ms  (2x scrypt)
#
# Gemessen am 2026-08-31. 41 ms Unterschied sind aus dem Netz ablesbar -
# die Antwortzeit verriet also genau die Kontonamen, die sie verbergen
# sollte. In der Pruefung davor stand diese Stelle unter "geprueft und in
# Ordnung": gelesen wurde die Absicht, nicht gezaehlt wurde, wie oft
# scrypt laeuft.
#
# Einmal beim Start gebildet, danach nur noch verglichen. Der Wert ist
# kein Geheimnis - er gehoert zu keinem Konto.
BLIND_HASH = hash_password(secrets.token_urlsafe(32))


def _setting(session: Session, key: str, default: str = "") -> str:
    row = session.get(Setting, key)
    return row.value if row else default


# ======================================================================
# Reverse Proxy und HTTPS-Zwang
# ======================================================================
# Bewusst hier ausgewertet und nicht ueber uvicorns --proxy-headers: die
# Option liest ihre Einstellung beim Prozessstart. Ein Wert, den man in
# der Oberflaeche aendert, kaeme dort nie an, ohne den Dienst neu zu
# starten - und das Backend laeuft unprivilegiert und kann sich nicht
# selbst neu starten. So gibt es nur eine Stelle, und eine Aenderung
# greift sofort.
SET_TRUSTED_PROXY = "trusted_proxy"
SET_HTTPS_ONLY = "https_only"
SET_HTTPS_DEADLINE = "https_only_deadline"

# Adresse, unter der CO-37 von den Zielsystemen aus erreichbar ist.
#
# Ohne sie richtet sich der Installationsbefehl danach, wie das Dashboard
# gerade aufgerufen wurde. Das geht so lange gut, bis jemand nach der
# Umstellung auf HTTPS einen neuen Host ueber den internen Port
# einrichtet - der Agent spraeche dann dauerhaft unverschluesselt, und
# auffallen wuerde es erst im Zaehler der Bereitschaftsanzeige.
#
# Bewusst nicht aus dem ersten Aufruf gelernt: ein einziger Aufruf ueber
# eine falsche Adresse wuerde sie dauerhaft setzen.
SET_PUBLIC_URL = "public_url"

# Lizenzschluessel. Steht im Klartext in der Datenbank - er ist kein
# Geheimnis, sondern ein signierter Nachweis. Wer ihn liest, kann damit
# nichts anfangen, was er nicht ohnehin duerfte.
SET_LICENSE = "license_key"

# Vorgabesprache der Installation. Gilt fuer Benutzer, die selbst nichts
# gewaehlt haben, und fuer die Anmeldeseite - dort ist noch kein Benutzer
# bekannt. Englisch ist die Vorgabe der Vorgabe.
SET_LANGUAGE = "default_language"

# Weiterleitung an eine zentrale Protokollierung (OPS.1.1.5.A6,
# OPS.1.1.7.A15). Ab Werk aus - eine Anlage ohne Logserver soll nicht
# gegen eine Adresse laufen, die es nicht gibt.
SET_SYSLOG_ON = "syslog_enabled"
SET_SYSLOG_HOST = "syslog_host"
SET_SYSLOG_PORT = "syslog_port"
SET_SYSLOG_TRANSPORT = "syslog_transport"
SET_SYSLOG_FACILITY = "syslog_facility"
SET_SYSLOG_VERIFY = "syslog_verify"

# Anmeldung in zwei Schritten. Ab Werk freiwillig je Konto; dieser
# Schalter macht sie fuer Administratoren zur Pflicht.
#
# Aus, und das ist eine bewusste Entscheidung des Betreibers, keine
# Empfehlung: BSI OPS.1.2.5.A17 und OPS.1.1.7.A6 verlangen ein
# Mehr-Faktor-Verfahren, und eine Moeglichkeit, die niemand einschaltet,
# erfuellt das nicht. Der Schalter ist da, damit aus "nicht vorhanden"
# ein "vorhanden und abgeschaltet" wird - das laesst sich begruenden.
SET_MFA_ADMIN = "mfa_required_admin"

# Update-Bezug aus GitHub Releases. Key-Value, kein Schemaschritt.
#   _AUTO       "1"/"" - taeglich automatisch suchen (Haken in der Oberflaeche)
#   _LAST_CHECK ISO-Zeit des letzten Suchlaufs - die 24-Stunden-Sperre
#   _AVAILABLE  gefundene Version, oder leer. /api/health meldet sie nur,
#               solange sie wirklich neuer ist als die installierte.
SET_UPDATE_AUTO = "update_auto_check"
SET_UPDATE_LAST_CHECK = "update_last_check"
SET_UPDATE_AVAILABLE = "update_available"
# Nicht oefter als einmal am Tag von selbst nach draussen - fuenf offene
# Browser sollen nicht fuenf Abrufe ausloesen. Der Knopf umgeht das (force).
UPDATE_CHECK_SPERRE_STUNDEN = 24

# Wie lange der Zwischenschritt gilt. Fuenf Minuten sind reichlich, um
# ein Telefon aus der Tasche zu holen, und kurz genug, dass ein
# abgefangener Zwischentoken wenig wert ist.
MFA_PENDING_MINUTES = 5

# Fehlversuche je Zwischenschritt. Danach ist er verbraucht und die
# Anmeldung faengt beim Passwort an.
MFA_MAX_TRIES = 5
SPRACHEN = ("en", "de")


def pruefe_sprache(code) -> Optional[str]:
    """
    Gibt die Sprachkennung zurueck, wenn sie bekannt ist, sonst None.

    Genauer Vergleich gegen die Liste, keine Teilzeichenkette und kein
    Praefix: 'de-DE' ist nicht 'de', und was hier durchrutscht, landet
    unuebersetzt in der Oberflaeche.
    """
    return code if code in SPRACHEN else None

# Im Arbeitsspeicher gehalten: die Pruefung laeuft bei jeder Freigabe und
# bei jedem Abruf der Hostliste.
_LIZENZ = license.Lizenz()


def load_license(session: Session):
    """Liest den gespeicherten Schluessel in den Zwischenspeicher."""
    global _LIZENZ
    roh = _setting(session, SET_LICENSE, "")
    if not roh:
        _LIZENZ = license.Lizenz()
        return
    try:
        _LIZENZ = license.pruefen(roh)
    except license.LizenzFehler:
        # Ein gespeicherter Schluessel, der nicht mehr prueft - etwa weil
        # der oeffentliche Teil ausgetauscht wurde. Nicht loeschen, nur
        # nicht anwenden: der Betreiber soll in der Oberflaeche sehen,
        # dass etwas nicht stimmt.
        _LIZENZ = license.Lizenz()


def approved_hosts(session: Session) -> int:
    """
    Gezaehlt werden freigegebene Hosts - so steht es in der Lizenz.

    COUNT in der Datenbank statt len() ueber geladene Zeilen. Bis
    2026-11-08 holte diese Funktion VOLLSTAENDIGE Host-Objekte, nur um
    sie danach zu zaehlen - und sie laeuft bei jeder Freigabe und bei
    jedem Abruf der Hostliste. Bei zehn Hosts faellt das nicht auf, bei
    zweihundert schon.
    """
    return session.exec(
        select(func.count(Host.id))
        .where(Host.approval_state == ApprovalState.approved)
    ).one()


def check_host_limit(session: Session):
    """
    Wirft, wenn kein Platz mehr frei ist.

    Aufgerufen ausschliesslich bei der Freigabe. Alles andere laeuft
    unveraendert weiter - auch bei abgelaufenem Schluessel. Ein
    Patch-Management-Werkzeug, das wegen einer Lizenzfrage Systeme
    ungepatcht laesst, schafft genau die Luecke, gegen die es angeschafft
    wurde.
    """
    grenze = _LIZENZ.erlaubte_hosts
    if grenze is None:
        return
    belegt = approved_hosts(session)
    if belegt < grenze:
        return

    if _LIZENZ.vorhanden and not _LIZENZ.abgelaufen:
        text = (f"Der Lizenzschluessel umfasst {grenze} Hosts, es sind "
                f"bereits {belegt} freigegeben. Fuer weitere Hosts wird ein "
                f"groesserer Schluessel benoetigt: michael.kuban@itkub.de")
    elif _LIZENZ.abgelaufen:
        text = (f"Der Lizenzschluessel ist abgelaufen. Ohne gueltigen "
                f"Schluessel sind {grenze} Hosts moeglich, es sind bereits "
                f"{belegt} freigegeben. Bereits freigegebene Hosts werden "
                f"weiter gepatcht. Verlaengerung: michael.kuban@itkub.de")
    else:
        text = (f"Ohne Lizenzschluessel sind {grenze} Hosts moeglich, es "
                f"sind bereits {belegt} freigegeben. Fuer mehr Hosts: "
                f"michael.kuban@itkub.de")
    raise HTTPException(403, text)

# Frist, innerhalb derer nach dem Einschalten eine Anmeldung ueber HTTPS
# erfolgen muss. Sonst schaltet sich der Zwang von selbst wieder ab.
#
# Fuenfzehn Minuten und nicht fuenf: der Schalter trifft nicht nur den
# eigenen Browser, sondern alle Agents. Ob die noch durchkommen, sieht man
# erst nach ein, zwei Heartbeat-Runden, und dazwischen kann ein Patch-Lauf
# liegen.
HTTPS_CONFIRM_MINUTES = 15

# Im Arbeitsspeicher gehalten, weil bei jeder einzelnen Anfrage gebraucht.
# Wird beim Start geladen und bei jeder Aenderung neu gesetzt.
_PROXY_CFG: dict = {"trusted": [], "https_only": False, "deadline": None}


def public_base_url(request: Request, session: Session) -> str:
    """
    Adresse fuer erzeugte Befehle.

    Ist die oeffentliche Adresse eingetragen, gilt sie - unabhaengig
    davon, wie das Dashboard gerade aufgerufen wurde. Sonst wird sie aus
    der Anfrage abgeleitet, wobei das Schema vom eingetragenen Proxy
    kommt: die Host-Kopfzeile traegt den richtigen Namen, aber die
    Verbindung zum Backend ist unverschluesselt.
    """
    configured = _setting(session, SET_PUBLIC_URL, "").strip().rstrip("/")
    if configured:
        return configured

    base = str(request.base_url).rstrip("/")
    if request_is_https(request) and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


def load_proxy_config(session: Session):
    """Liest die Einstellungen in den Zwischenspeicher."""
    raw = _setting(session, SET_TRUSTED_PROXY, "")
    _PROXY_CFG["trusted"] = [p.strip() for p in raw.split(",") if p.strip()]
    _PROXY_CFG["https_only"] = _setting(session, SET_HTTPS_ONLY, "false") == "true"
    deadline = _setting(session, SET_HTTPS_DEADLINE, "")
    try:
        _PROXY_CFG["deadline"] = ensure_utc(datetime.fromisoformat(deadline)) \
            if deadline else None
    except ValueError:
        _PROXY_CFG["deadline"] = None


def set_setting(session: Session, key: str, value: str):
    session.merge(Setting(key=key, value=value))


def peer_ip(request: Optional[Request]) -> Optional[str]:
    """Die Adresse, von der die Verbindung tatsaechlich kommt."""
    return request.client.host if request and request.client else None


def via_trusted_proxy(request: Optional[Request]) -> bool:
    ip = peer_ip(request)
    return bool(ip) and ip in _PROXY_CFG["trusted"]


def client_ip(request: Optional[Request]) -> Optional[str]:
    """
    Adresse des urspruenglichen Aufrufers.

    Der Kopfzeile X-Forwarded-For wird nur geglaubt, wenn die Verbindung
    vom eingetragenen Proxy kommt. Ohne diese Einschraenkung koennte jeder
    sie selbst setzen und damit die Drosselung der Anmeldung mit
    erfundenen Absendern umgehen.
    """
    if not request:
        return None
    if via_trusted_proxy(request):
        fwd = request.headers.get("x-forwarded-for", "")
        # VON RECHTS lesen, nicht von links.
        #
        # Bis 0.37.6 stand hier fwd.split(",")[0] - der erste Eintrag. Das
        # ist nur richtig, wenn der Proxy die Kopfzeile ERSETZT. Die
        # verbreitete nginx-Vorgabe $proxy_add_x_forwarded_for haengt an,
        # Traefik ebenso. Der Aufrufer schickt dann selbst
        # "X-Forwarded-For: 1.2.3.4", der Proxy macht daraus
        # "1.2.3.4, <echte Adresse>" - und der erste Eintrag war der frei
        # erfundene. Damit liess sich die Anmeldedrosselung vollstaendig
        # umgehen: je Versuch eine neue Fantasieadresse, und der Zaehler
        # fing immer wieder bei null an (F-22 der Pruefung vom
        # 2026-08-31). Im Pruefprotokoll stand dieselbe Erfindung.
        #
        # Rechts steht, was der letzte Proxy selbst gesehen hat, und das
        # ist die einzige Angabe, die nicht vom Aufrufer stammt. Bei einer
        # Kette werden die eingetragenen Proxys von rechts uebersprungen,
        # bis der erste Eintrag kommt, der keiner ist - das ist der
        # Aufrufer.
        eintraege = [e.strip() for e in fwd.split(",") if e.strip()]
        for kandidat in reversed(eintraege):
            if kandidat not in _PROXY_CFG["trusted"]:
                return kandidat
        # Nur eingetragene Proxys in der Kopfzeile (oder sie ist leer):
        # dann ist die Gegenstelle selbst die beste Auskunft.
    return peer_ip(request)


def request_is_https(request: Optional[Request]) -> bool:
    """
    Kam die Anfrage verschluesselt an?

    Auch hier zaehlt die Kopfzeile nur vom eingetragenen Proxy. Direkt
    ueber TLS betreibt CO-37 nichts - das uebernimmt der Proxy.
    """
    if not request:
        return False
    if via_trusted_proxy(request):
        proto = request.headers.get("x-forwarded-proto", "")
        # VON RECHTS, aus demselben Grund wie bei client_ip() (F-32 der
        # Pruefung vom 2026-08-31). Bis 0.37.9 stand hier
        # proto.split(",")[0] - der erste Eintrag. Die Korrektur aus F-21
        # wurde in dieser Schwesterfunktion nicht mitgezogen, obwohl sie
        # zwanzig Zeilen darueber steht und ausfuehrlich begruendet ist.
        #
        # Haengt der Proxy an, gewinnt sonst der vom Aufrufer geschickte
        # Wert, und request_is_https() meldet "verschluesselt" fuer eine
        # unverschluesselte Anfrage. Daran haengen der HTTPS-Zwang, das
        # Loeschen der Bestaetigungsfrist beim Anmelden und
        # last_seen_secure - die Fehlrichtung ist also die falsche.
        #
        # Rechts steht, was der letzte Proxy selbst gesehen hat. Ersetzt
        # er die Kopfzeile (der dokumentierte Normalfall), ist es der
        # einzige Eintrag und die Antwort dieselbe.
        #
        # Was sich hier NICHT loesen laesst: ein Proxy, der die Kopfzeile
        # gar nicht setzt. Dann steht dort unveraendert, was der Aufrufer
        # geschickt hat, und keine Leserichtung hilft. Deshalb steht die
        # Anforderung in REVERSE-PROXY.md ausdruecklich fuer beide
        # Kopfzeilen.
        eintraege = [e.strip() for e in proto.split(",") if e.strip()]
        if eintraege:
            return eintraege[-1].lower() == "https"
        return False
    return request.url.scheme == "https"


def is_loopback(request: Optional[Request]) -> bool:
    return peer_ip(request) in ("127.0.0.1", "::1", "localhost")


# ======================================================================
# Drosselung der Anmeldung
# ======================================================================
# Gezaehlt wird pro Absender-IP, nicht pro Konto.
#
# Eine Kontosperre koennte jeder ausloesen, der weiss, dass das Konto
# 'admin' heisst - dafuer braucht es keinen Angreifer, ein Skript mit
# altem Passwort in einer Schleife genuegt. Der einzige Administrator
# staende dann vor seinem eigenen System, moeglicherweise mitten in einem
# Wartungsfenster. Die Sperre waere das groessere Risiko als das, wovor
# sie schuetzt.
#
# Pro Quelle bleibt der Schaden begrenzt: wer von einem anderen Rechner
# kommt, ist nicht betroffen, und nach Ablauf des Fensters loest es sich
# von selbst.
#
# Nicht abgedeckt: wer viele Adressen hat, umgeht das. Dagegen hilft nur
# eine Kontosperre, und die will ich aus dem obigen Grund nicht.
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW = timedelta(minutes=15)

# Obergrenze fuer die Zahl gemerkter Quellen. Ohne sie koennte jemand mit
# gefaelschten Absendern den Speicher volllaufen lassen.
LOGIN_MAX_SOURCES = 5000

# Im Arbeitsspeicher, nicht in der Datenbank: sonst schreibt jeder
# Fehlversuch in die SQLite-Datei - genau das, was ein Angreifer gern
# ausloest. Preis dafuer ist, dass ein Neustart des Dienstes die Zaehler
# zuruecksetzt. Vertretbar, denn einen Neustart kann niemand von aussen
# erzwingen.
_LOGIN_FAILS: dict[str, list[datetime]] = {}


def _recent_fails(ip: str, now: datetime) -> list[datetime]:
    """Fehlversuche im laufenden Fenster; raeumt dabei auf."""
    tries = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW]
    if tries:
        _LOGIN_FAILS[ip] = tries
    else:
        _LOGIN_FAILS.pop(ip, None)
    return tries


def login_retry_after(ip: Optional[str]) -> Optional[int]:
    """
    Wartezeit in Sekunden, wenn diese Quelle gerade gesperrt ist, sonst
    None.
    """
    if not ip:
        return None
    now = utcnow()
    tries = _recent_fails(ip, now)
    if len(tries) < LOGIN_MAX_FAILS:
        return None
    # Frei wird es, sobald der aelteste Versuch aus dem Fenster laeuft.
    return max(1, int((tries[0] + LOGIN_WINDOW - now).total_seconds()))


def note_login_failure(ip: Optional[str]) -> int:
    """Zaehlt einen Fehlversuch und gibt die Zahl im Fenster zurueck."""
    if not ip:
        return 0
    now = utcnow()
    tries = _recent_fails(ip, now)

    if ip not in _LOGIN_FAILS and len(_LOGIN_FAILS) >= LOGIN_MAX_SOURCES:
        # Voll: die Quelle mit dem aeltesten Versuch weicht. Sie ist am
        # ehesten ohnehin gleich aus dem Fenster gelaufen.
        oldest = min(_LOGIN_FAILS, key=lambda k: _LOGIN_FAILS[k][0])
        _LOGIN_FAILS.pop(oldest, None)

    tries.append(now)
    _LOGIN_FAILS[ip] = tries
    return len(tries)


def note_login_success(ip: Optional[str]):
    """Ein erfolgreicher Anmeldevorgang loescht den Zaehler der Quelle."""
    if ip:
        _LOGIN_FAILS.pop(ip, None)


# ======================================================================
# Drosselung der Agent-Anmeldung
# ======================================================================
# Aus der Sicherheitspruefung vom 2026-08-22 (F-08).
#
# /api/v1/agent/enroll ist bewusst ohne Enrollment-Token - der Schutz
# liegt in der Freigabe durch einen Menschen. Das bleibt so. Ungeschuetzt
# war aber die MENGE: wer die Route erreicht, konnte in einer Schleife
# beliebig viele Hostzeilen anlegen. Jede davon kostet Speicherplatz,
# jede erscheint im Dashboard, und in genuegender Zahl macht sie die
# Freigabeliste unbenutzbar - der eine echte neue Host geht darin unter.
#
# Zwei Schranken, weil sie Unterschiedliches abdecken:
#
#   Die Drosselung pro Quelle begrenzt das Tempo. Sie ist grosszuegig
#   bemessen: ein Rollout, das dreissig Hosts gleichzeitig ausbringt,
#   kommt aus einem NAT-Netz mit einer einzigen Adresse an, und ein
#   Anmeldevorgang, der daran scheitert, ist ein Betriebsvorfall - genau
#   die Sorte Schaden, die eine Sicherheitsmassnahme nicht anrichten darf.
#
#   Die Obergrenze wartender Hosts ist die eigentliche Schranke. Sie
#   greift unabhaengig davon, aus wie vielen Quellen die Anmeldungen
#   kommen, und sie loest sich von selbst: wer freigibt oder entfernt,
#   macht wieder Platz. Ein zweiter Absender hilft dem Angreifer hier
#   nichts.
#
# Nicht abgedeckt: wer bereits freigegebene Hosts hat, kann sie nicht auf
# diesem Weg vermehren - dafuer braucht es ein gueltiges Agent-Token.
ENROLL_MAX_PER_SOURCE = 50
ENROLL_WINDOW = timedelta(minutes=15)
ENROLL_MAX_SOURCES = 5000

# Wie viele Hosts gleichzeitig auf Freigabe warten duerfen. Wer so viele
# auf einmal ausbringt, gibt zwischendurch frei.
PENDING_MAX = 100

_ENROLLS: dict[str, list[datetime]] = {}


def _recent_enrolls(ip: str, now: datetime) -> list[datetime]:
    """Anmeldungen im laufenden Fenster; raeumt dabei auf."""
    tries = [t for t in _ENROLLS.get(ip, []) if now - t < ENROLL_WINDOW]
    if tries:
        _ENROLLS[ip] = tries
    else:
        _ENROLLS.pop(ip, None)
    return tries


def enroll_retry_after(ip: Optional[str]) -> Optional[int]:
    """Wartezeit in Sekunden, wenn diese Quelle gerade gesperrt ist."""
    if not ip:
        return None
    now = utcnow()
    tries = _recent_enrolls(ip, now)
    if len(tries) < ENROLL_MAX_PER_SOURCE:
        return None
    return max(1, int((tries[0] + ENROLL_WINDOW - now).total_seconds()))


def note_enroll(ip: Optional[str]):
    """
    Zaehlt eine Anmeldung.

    Gezaehlt wird die gelungene, nicht die abgewiesene: anders als bei der
    Anmeldung eines Benutzers gibt es hier keinen Fehlversuch, den man
    zaehlen koennte - jede Anfrage, die durchkommt, legt eine Zeile an.
    """
    if not ip:
        return
    now = utcnow()
    tries = _recent_enrolls(ip, now)
    if ip not in _ENROLLS and len(_ENROLLS) >= ENROLL_MAX_SOURCES:
        oldest = min(_ENROLLS, key=lambda k: _ENROLLS[k][0])
        _ENROLLS.pop(oldest, None)
    tries.append(now)
    _ENROLLS[ip] = tries


def pending_count(session: Session) -> int:
    """Wie viele Hosts warten auf Freigabe. COUNT, siehe approved_hosts()."""
    return session.exec(
        select(func.count(Host.id))
        .where(Host.approval_state == ApprovalState.pending)
    ).one()


# Obergrenzen fuer das Pruefprotokoll (F-63 der Pruefung vom 2026-09-04).
#
# Gemessen, nicht vermutet: fuenf fehlgeschlagene Anmeldungen mit einem
# Benutzernamen von knapp 1 MiB - so viel laesst die Koerpergrenze durch -
# haben die Datenbank von 144 KiB auf 11,6 MiB wachsen lassen. Der Faktor
# ueber zwei kommt vom Index auf 'actor'.
#
# Das ging OHNE Zugangsdaten. /api/v1/login schreibt den vom Aufrufer
# gelieferten Namen als 'actor' ins Protokoll, BEVOR feststeht, dass es
# ihn gibt - genau so gehoert es sich, ein fehlgeschlagener Versuch ist
# der aufschlussreichere Eintrag. Nur stand da keine Laengengrenze.
#
# Zwei Schaeden, der zweite ist der schwerere:
#   - Platz. Die Drosselung laesst fuenf Versuche je Adresse und
#     Viertelstunde durch, macht rund 12 MiB je Adresse und Viertelstunde.
#   - Das Protokoll selbst. Es wird bewusst nur angehaengt, es gibt keine
#     Route zum Loeschen (siehe AuditEntry). Was hier hineingeschrieben
#     wurde, bleibt - unlesbar und unentfernbar.
#
# Deshalb die Grenze HIER und nicht am Anmeldeschema: sie gilt damit fuer
# jede der 42 Aufrufstellen und fuer jede, die noch dazukommt. Eine
# max_length am Benutzernamen haette nur diesen einen Weg geschlossen.
AUDIT_ACTOR_MAX = 120
AUDIT_ACTION_MAX = 80
AUDIT_DETAIL_MAX = 1000

# ----------------------------------------------------------------------
# Aufbewahrungsfrist fuer das Pruefprotokoll (F-64, Pruefung 2026-09-05)
# ----------------------------------------------------------------------
# Bis 0.37.19 wurde nie etwas geloescht. Das war kein Versehen, sondern
# eine Entscheidung - siehe AuditEntry: wer sich selbst herausschreiben
# kann, macht das Protokoll wertlos. Nur ist "nie loeschen" keine Loesung,
# sondern die Abwesenheit einer.
#
# BSI OPS.1.1.5.A5 (Basis-Anforderung, MUSS), am Primaertext der Edition
# 2023 gelesen:
#
#     "Protokollierungsdaten MUESSEN nach einem festgelegten Prozess
#      geloescht werden. Es MUSS technisch unterbunden werden, dass
#      Protokollierungsdaten unkontrolliert geloescht oder veraendert
#      werden."
#
# Beide Haelften, und die zweite ist der Grund fuer die Bauform hier. Das
# BSI nennt KEINE Zahl - gefordert ist ein festgelegter Prozess, nicht
# eine bestimmte Frist. 365 Tage sind die Festlegung dieser Anlage.
#
# WARUM DIE FRIST NUR IN DER UMGEBUNG STEHT UND NICHT IN DER OBERFLAECHE:
# OPS.1.1.5.A10 verlangt, dass die ausfuehrenden Administrierenden selbst
# keine Berechtigung haben, Protokolldaten zu veraendern oder zu loeschen.
# Eine Frist, die ein Administrator im Dashboard auf einen Tag stellen
# kann, waere genau diese Berechtigung durch die Hintertuer: Frist runter,
# warten, Frist zurueck. Deshalb CO37_AUDIT_DAYS in
# /etc/co37/backend.env - dafuer braucht es root, und root ist in dieser
# Anlage bewusst jemand anderes als die Administratorenrolle.
#
# 0 schaltet die Bereinigung ab. Ausdruecklich, nicht als Vorgabe.
AUDIT_DAYS = int(os.getenv("CO37_AUDIT_DAYS", "365"))

# WOHIN DIE ENTFERNTEN EINTRAEGE VORHER GESCHRIEBEN WERDEN (OPS.1.1.5.A8)
#
# A5 verlangt einen festgelegten Loeschprozess, A8 die Archivierung. Die
# beiden ziehen in verschiedene Richtungen, und das aufzuloesen ist eine
# Entscheidung des Betreibers, nicht des Produkts. Was das Produkt
# schuldet, ist die Moeglichkeit.
#
# Leer heisst: wie bisher, geloescht ist geloescht. Ist ein Verzeichnis
# eingetragen, schreibt die Bereinigung die faelligen Eintraege vorher
# als JSON-Lines dorthin, eine Datei je Jahr. Die Sicherung des Servers
# nimmt sie dann mit.
#
# Steht wie AUDIT_DAYS in der Umgebung und nicht in der Oberflaeche -
# derselbe Grund, OPS.1.1.5.A10: ein Administrator, der das Ziel im
# Dashboard umbiegen koennte, koennte damit auch die Archivierung
# abschalten und danach loeschen lassen.
#
# CO-37 wird damit KEIN Archivierungsprodukt. Es legt die Daten hin und
# verwaltet sie nicht weiter; und das Archiv ist so vertrauenswuerdig wie
# das Konto, das es schreibt. Wer mehr braucht, nimmt den Weg ueber
# syslog auf eine andere Maschine (F-69).
AUDIT_ARCHIVE = os.getenv("CO37_AUDIT_ARCHIVE", "").strip()

# Nachgesehen wird hoechstens einmal am Tag, und zwar in audit() selbst.
# Das ist kein Zufall: das Protokoll kann NUR ueber audit() wachsen. Wer
# dort nachsieht, sieht genau dann nach, wenn etwas dazugekommen ist, und
# braucht weder einen Zeitgeber noch einen Faden noch eine Route.
AUDIT_PRUNE_INTERVAL = 24 * 3600

# None heisst "noch nie gelaufen", nicht 0.0. Der Unterschied ist nicht
# kosmetisch: time.monotonic() ist unter Linux die Betriebsdauer der
# Maschine. Mit 0.0 als Anfangswert haengt es davon ab, wie lange der
# Rechner schon laeuft, ob der allererste Aufruf aufraeumt - auf einem
# frisch gestarteten Server jahrelang nicht, auf einem seit Wochen
# laufenden sofort. Die Pruefreihe ist genau darueber gestolpert.
_letzte_bereinigung: Optional[float] = None


def _archiv_zeile(eintrag: AuditEntry) -> str:
    """
    Ein Protokolleintrag als eine Zeile JSON.

    JSON-Lines, nicht CSV: die Eintraege tragen freien Text, und ein
    Zeilenumbruch oder ein Semikolon darin macht aus einer CSV-Datei
    stillschweigend etwas anderes. json.dumps maskiert beides. Eine Zeile
    je Eintrag heisst ausserdem, dass eine abgebrochene Datei bis zur
    letzten vollstaendigen Zeile lesbar bleibt.
    """
    return json.dumps({
        "id": eintrag.id,
        "at": ensure_utc(eintrag.at).isoformat() if eintrag.at else None,
        "actor": eintrag.actor,
        "action": eintrag.action,
        "detail": eintrag.detail,
        "from_ip": eintrag.from_ip,
    }, ensure_ascii=False, sort_keys=True)


def _protokoll_archivieren(session: Session, grenze: datetime) -> tuple[bool, str]:
    """
    Schreibt die faelligen Eintraege nach AUDIT_ARCHIVE, bevor sie
    geloescht werden. Gibt (geglueckt, Grund) zurueck.

    Eine Datei je Jahr, benannt nach dem Zeitpunkt des EINTRAGS, nicht
    nach dem der Bereinigung - sonst landete beim ersten Lauf auf einer
    lange laufenden Anlage der gesamte Ueberhang in einer Datei des
    laufenden Jahres.

    Angehaengt, nie ueberschrieben. Laeuft die Bereinigung zweimal, sind
    die Eintraege beim zweiten Mal schon geloescht - es kann also nichts
    doppelt hineinlaufen.

    Fehler werden GEMELDET, nicht geworfen: der Aufrufer entscheidet
    daraufhin, nicht zu loeschen. Eine Ausnahme, die aus audit()
    herausfliegt, naehme dagegen den Eintrag mit, um den es gerade ging.
    """
    # Breit gefangen, nicht nur OSError: der Pfad kommt aus der Umgebung
    # und ist damit Eingabe. Ein eingebettetes Nullbyte etwa laesst
    # mkdir() mit ValueError abbrechen - beim Schreiben der Pruefreihe
    # aufgefallen. Was hier fliegt, naehme den Protokolleintrag mit, um
    # den es gerade geht.
    try:
        ziel = Path(AUDIT_ARCHIVE)
        ziel.mkdir(parents=True, exist_ok=True, mode=0o700)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)

    faellig = session.exec(
        select(AuditEntry).where(AuditEntry.at < grenze)
        .order_by(AuditEntry.at)
    ).all()
    if not faellig:
        return True, ""

    # Nach Jahr buendeln und je Datei EINMAL oeffnen. Bei zweihundert-
    # tausend Eintraegen waere ein open() je Zeile der teure Teil, nicht
    # das Schreiben.
    nach_jahr: dict[int, list[str]] = {}
    for e in faellig:
        jahr = ensure_utc(e.at).year if e.at else 0
        nach_jahr.setdefault(jahr, []).append(_archiv_zeile(e))

    try:
        for jahr, zeilen in sorted(nach_jahr.items()):
            pfad = ziel / f"audit-{jahr}.jsonl"
            with open(pfad, "a", encoding="utf-8") as fh:
                fh.write("\n".join(zeilen) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    return True, ""


def pruefprotokoll_bereinigen(session: Session) -> int:
    """
    Entfernt Eintraege, die aelter als AUDIT_DAYS sind, und vermerkt das
    im Protokoll.

    Der Vermerk ist keine Zierde. Eine Loeschung, die man dem Protokoll
    nicht ansieht, ist selbst eine unbemerkte Aenderung am Protokoll -
    also das, wogegen es da ist. Wer spaeter eine Luecke sieht, soll
    daneben stehen haben, wer sie wann gerissen hat und warum.

    Ohne commit, wie audit() auch: der Aufrufer schliesst die Transaktion.

    EIN Loeschbefehl, nicht einer je Zeile (F-67, Pruefung vom
    2026-09-05). Die erste Fassung holte alle faelligen Zeilen als Objekte
    und rief session.delete() darauf auf. Nachgemessen, dieselbe Maschine,
    dieselbe Datenbank:

        Eintraege   Zeile fuer Zeile   ein Befehl
             5 000        0,12 s          0,02 s
            20 000        0,68 s          0,05 s
            50 000        1,89 s          0,17 s
           200 000        6,62 s          0,49 s

    Das laeuft nicht im Hintergrund, sondern INNERHALB der Anfrage, die
    zufaellig die erste nach Ablauf des Tages ist - und haelt so lange die
    Schreibsperre von SQLite. Sechseinhalb Sekunden, in denen keine andere
    Anfrage schreiben kann, ist ein Ausfall, auch wenn er nur einmal
    vorkommt. Und einmal vorkommen wird er: beim allerersten Lauf auf
    einer Anlage, die laenger als die Frist in Betrieb ist, faellt der
    gesamte Ueberhang auf einmal an.

    Der Speicher war nie das Problem (gemessen: unter 1 MiB, SQLAlchemy
    liefert die Zeilen stueckweise). Es war die Zahl der Befehle.

    synchronize_session=False, weil die Sitzung des Aufrufers zu diesem
    Zeitpunkt eigene Objekte offen hat: SQLAlchemy soll die geloeschten
    Zeilen nicht in seinem Gedaechtnis nachfuehren, sondern die Datenbank
    entscheiden lassen. Gelesen wird hier ohnehin nichts davon.
    """
    if AUDIT_DAYS <= 0:
        return 0
    grenze = utcnow() - timedelta(days=AUDIT_DAYS)

    # Archivieren, BEVOR geloescht wird - und nur loeschen, wenn das
    # geklappt hat. Wer ein Archivziel eintraegt, sagt damit "nichts geht
    # verloren"; ein Loeschen, das trotz misslungener Archivierung
    # weiterlaeuft, waere genau die Zusage gebrochen. Der Preis ist, dass
    # ein unbeschreibbares Ziel die Bereinigung anhaelt - das faellt auf
    # (das Protokoll waechst weiter und der Grund steht darin), waehrend
    # stiller Verlust nicht auffiele.
    if AUDIT_ARCHIVE:
        ok, grund = _protokoll_archivieren(session, grenze)
        if not ok:
            session.add(AuditEntry(
                actor="system", action="audit.archive_failed",
                detail=kurz(f"Archivierung nach {AUDIT_ARCHIVE} misslungen, "
                            f"es wird nichts geloescht: {grund}",
                            AUDIT_DETAIL_MAX),
                from_ip=None))
            return 0

    ergebnis = session.exec(
        delete(AuditEntry).where(AuditEntry.at < grenze)
        .execution_options(synchronize_session=False))
    anzahl = ergebnis.rowcount or 0
    if not anzahl:
        return 0
    session.add(AuditEntry(
        actor="system", action="audit.pruned",
        detail=f"{anzahl} Eintraege aelter als {AUDIT_DAYS} Tage entfernt",
        from_ip=None))
    return anzahl


def load_syslog_config(session: Session):
    """
    Einstellungen aus der Datenbank in den Dienst uebernehmen.

    Wird beim Start und nach jeder Aenderung aufgerufen - wie
    load_proxy_config(). Der Faden laeuft weiter, er liest die Werte bei
    jedem Durchlauf frisch.
    """
    try:
        syslogfwd.DIENST.einstellen(
            aktiv=_setting(session, SET_SYSLOG_ON, "false") == "true",
            ziel=_setting(session, SET_SYSLOG_HOST, "") or "",
            port=int(_setting(session, SET_SYSLOG_PORT, "514") or 514),
            transport=_setting(session, SET_SYSLOG_TRANSPORT, "udp"),
            facility=_setting(session, SET_SYSLOG_FACILITY, "local0"),
            pruefe_zertifikat=_setting(session, SET_SYSLOG_VERIFY, "true") != "false")
    except Exception as exc:  # noqa: BLE001
        print(f"syslog-Einstellungen nicht uebernommen: {exc}", flush=True)


# Welche Vorgaenge wie schwer wiegen. Alles, was nicht hier steht, geht
# als 'notice' hinaus. Die Einstufung folgt der Frage "will das jemand
# um drei Uhr nachts sehen?", nicht der Frage "ist das interessant".
SYSLOG_SEVERITY = {
    "login.failed": "error",
    "login.locked": "error",
    "user.role-set": "critical",
    "user.created": "critical",
    "user.deleted": "critical",
    "token.revoked": "critical",
    "proxy.trusted-set": "critical",
    "update.trigger": "critical",
    "audit.pruned": "warning",
    "audit.archive_failed": "error",
    "job.failed": "error",
    "host.unreachable": "error",
}


def audit(session: Session, actor: str, action: str,
          detail: str = None, request: Request = None):
    """
    Schreibt einen Eintrag ins Pruefprotokoll.

    Absichtlich ohne commit: der Eintrag gehoert in dieselbe Transaktion
    wie die Aenderung, die er beschreibt. Sonst kann das eine ohne das
    andere ueberleben.

    Alle drei Textfelder werden gekuerzt - siehe die Begruendung ueber den
    Konstanten. kurz() wirft dabei auch Steuerzeichen raus; ein Protokoll,
    das man mit einem Zeilenumbruch im Benutzernamen faelschen kann, ist
    keins.
    """
    global _letzte_bereinigung
    jetzt = time.monotonic()
    if AUDIT_DAYS > 0 and (_letzte_bereinigung is None
                           or jetzt - _letzte_bereinigung
                           >= AUDIT_PRUNE_INTERVAL):
        # Den Zeitpunkt VOR dem Lauf setzen. Sonst versucht es eine
        # scheiternde Bereinigung bei jedem einzelnen Eintrag erneut.
        _letzte_bereinigung = jetzt
        try:
            pruefprotokoll_bereinigen(session)
        except Exception as exc:  # noqa: BLE001
            # Eine misslungene Bereinigung darf den Vorgang nicht
            # mitreissen, zu dem dieser Eintrag gehoert. Der Eintrag ist
            # wichtiger als das Aufraeumen.
            print(f"Pruefprotokoll konnte nicht bereinigt werden: {exc}",
                  flush=True)

    ip = client_ip(request)
    session.add(AuditEntry(
        actor=kurz(actor, AUDIT_ACTOR_MAX),
        action=kurz(action, AUDIT_ACTION_MAX),
        detail=None if detail is None else kurz(detail, AUDIT_DETAIL_MAX),
        from_ip=ip))

    # Und hinaus an die zentrale Protokollierung. Steht ABSICHTLICH nach
    # dem session.add: der Eintrag in der eigenen Datenbank ist die
    # Wahrheit, die Weiterleitung ist die Kopie. Geht die Kopie schief,
    # darf das an der Wahrheit nichts aendern - melden() wirft deshalb
    # nie und legt nur in eine Warteschlange ab.
    syslogfwd.DIENST.melden(
        action, detail or action,
        severity=SYSLOG_SEVERITY.get(action, "notice"),
        zeitpunkt=utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        actor=actor, src=ip)


class Principal:
    """Wer gerade handelt - ein angemeldeter Benutzer oder der API-Key."""

    def __init__(self, name: str, role: Role, user: Optional[User] = None):
        self.name = name
        self.role = role
        self.user = user

    @property
    def is_admin(self) -> bool:
        return self.role == Role.admin

    @property
    def may_reboot(self) -> bool:
        """
        Darf dieser Aufrufer Neustarts anlegen und einplanen?

        Administratoren immer, sonst nur mit dem Recht am Konto. Die
        Entscheidung steht hier und nicht an der Route, damit es genau
        EINE Stelle gibt, die sie faellt - die Oberflaeche fragt dasselbe
        ueber /api/v1/me ab, darf aber nie die massgebliche sein.
        """
        if self.is_admin:
            return True
        return bool(self.user and self.user.may_reboot)


def _session_by_token(token: str, session: Session) -> Optional[LoginSession]:
    if not token:
        return None
    row = session.exec(
        select(LoginSession).where(LoginSession.token_hash == hash_token(token))
    ).first()
    if not row:
        return None
    if ensure_utc(row.expires_at) <= utcnow():
        session.delete(row)
        session.commit()
        return None
    return row


# Name des Sitzungscookies.
#
# Das Token lag frueher im localStorage und war damit fuer jedes Skript in
# der Seite lesbar. Als Cookie mit HttpOnly kommt kein JavaScript mehr
# heran - auch eingeschleustes nicht.
#
# Was das NICHT verhindert: eingeschleustes Skript kann die
# Schnittstelle weiterhin in der Seite aufrufen, das Cookie geht dabei
# automatisch mit. Der Gewinn ist, dass das Token nicht mehr gestohlen
# und spaeter von woanders verwendet werden kann. Die eigentliche
# Schranke bleibt die Regel script-src.
SESSION_COOKIE = "co37_session"


def session_token(request: Optional[Request], x_session: str = "") -> str:
    """
    Sitzungstoken aus dem Cookie, ersatzweise aus der Kopfzeile.

    Die Kopfzeile bleibt zugelassen: sie kostet nichts, seit an das Token
    niemand mehr herankommt, und sie ist der Rueckweg, falls mit dem
    Cookie etwas klemmt - etwa hinter einem Proxy, der es abschneidet.
    """
    if request is not None:
        aus_cookie = request.cookies.get(SESSION_COOKIE, "")
        if aus_cookie:
            return aus_cookie
    return x_session


def authenticate(x_session: str, session: Session,
                 request: Optional[Request] = None) -> Principal:
    """
    Stellt fest, WER da ist. Ein Weg: die Anmeldesitzung.

    Als eigene Funktion und nicht nur als Abhaengigkeit, damit sie auch
    dort aufgerufen werden kann, wo die Pruefung von einer Bedingung
    abhaengt - beim Paketdownload etwa, der alternativ das
    Installations-Token akzeptiert.

    Frueher gab es hier einen zweiten Weg: einen globalen Admin-Token als
    Kopfzeile X-API-Key. Er ist entfallen. Warum:

    Er stammte aus der Zeit vor den Benutzerkonten, als er der einzige Weg
    hinein war. Danach war er dauerhaft gueltig, lief nie ab, galt auf
    jeder Route und liess sich - anders als das Passwort - unbegrenzt oft
    durchprobieren; die Drosselung sitzt nur an der Anmelderoute. Ab
    0.36.10 galt er nur noch ueber Loopback, und damit war er auf einer
    Installation mit HTTPS-Zwang ohnehin unbenutzbar: der Zwang laesst
    ueber Loopback nur /api/health durch.

    Uebrig blieb eine Berechtigung ohne Nutzen, aber mit Angriffsflaeche.
    Der Weg zurueck nach einem Aussperren fuehrt jetzt ausdruecklich ueber
    die Datenbank - siehe README, "Wenn du dich aussperrst". Das braucht
    root auf dem Server, und genau das ist angemessen.

    Wer die Schnittstelle aus einem Skript anspricht, meldet sich an und
    haelt die Sitzung. Sollte einmal eine nicht-interaktive Berechtigung
    gebraucht werden, gehoert sie je Konto und widerruflich - nicht als
    ein globaler Schluessel zurueck.
    """
    row = _session_by_token(session_token(request, x_session), session)
    if not row:
        raise HTTPException(401, "Nicht angemeldet")

    user = session.get(User, row.user_id)
    if not user or user.disabled:
        raise HTTPException(401, "Benutzer nicht mehr gueltig")

    row.last_seen = utcnow()
    session.add(row)
    session.commit()
    return Principal(user.username, user.role, user)


# Routen, die auch mit ausstehendem Passwortwechsel erreichbar bleiben.
# Genau die, die man braucht, um ihn zu erledigen - und die Abmeldung.
# Alles andere waere ein Zwang mit Hintertuer.
PW_FREI = {
    "/api/v1/me",
    "/api/v1/me/password",
    "/api/v1/logout",
    "/api/health",
}

# Dasselbe fuer die Anmeldung in zwei Schritten, wenn sie fuer
# Administratoren Pflicht ist: genau die Routen, die man braucht, um sie
# einzurichten.
#
# Ohne diese Durchsetzung waere der Pflichtschalter fast nur Zierde
# gewesen. Er haette bewirkt, dass niemand seinen zweiten Faktor mehr
# abschalten kann - und ein Administrator, der ihn nie eingerichtet hat,
# waere davon gar nicht betroffen gewesen. Die Pflicht muss den treffen,
# der sie noch nicht erfuellt, sonst heisst sie nur so.
MFA_FREI = {
    "/api/v1/me",
    "/api/v1/me/totp/start",
    "/api/v1/me/totp/confirm",
    "/api/v1/me/language",
    "/api/v1/me/password",
    "/api/v1/logout",
    "/api/health",
}


def require_login(
    request: Request,
    x_session: str = Header(default=""),
    session: Session = Depends(get_session),
) -> Principal:
    """
    Prueft nur, DASS jemand angemeldet ist - nicht, als was.

    Hiess frueher require_admin und war damit irrefuehrend benannt: an ueber
    dreissig Routen las sich das wie eine Rechtepruefung, obwohl jeder
    angemeldete Benutzer durchkam. Ein Konto mit der Rolle 'user' konnte
    dadurch Hosts freigeben, die Checkmk-Zugangsdaten aendern und - ueber
    das Hochladen eines Systemupdates, das der Watcher als root auspackt -
    Code als root ausfuehren.

    Seit 0.37.8 setzt sie ausserdem den Passwortwechsel durch: solange
    must_change_password steht, kommt das Konto nur an die Routen aus
    PW_FREI. Vorher war das Feld reine Zierde - es wurde nur in /me
    ausgeliefert, keine Route hat es geprueft, und die Oberflaeche hat es
    nicht einmal ausgewertet. Ein Zwang, den man umgeht, indem man die
    Oberflaeche weglaesst, ist keiner.
    """
    who = authenticate(x_session, session, request)
    pw_zwang_pruefen(who, request)
    mfa_zwang_pruefen(who, request, session)
    return who


def mfa_pflicht_offen(who: "Principal", session: Session) -> bool:
    """
    Ist fuer dieses Konto die Anmeldung in zwei Schritten Pflicht und
    noch nicht eingerichtet?

    Der Setting-Zugriff kostet nur etwas, wenn ueberhaupt ein
    Administrator ohne zweiten Faktor anfragt - fuer alle anderen ist
    die Frage vorher entschieden. Ein API-Schluessel hat kein Konto und
    faellt hier heraus: fuer ihn gibt es keinen zweiten Faktor, und ihn
    auszusperren wuerde nur die Agents anhalten.
    """
    if not who.user or who.user.role is not Role.admin:
        return False
    if who.user.totp_confirmed_at:
        return False
    return _setting(session, SET_MFA_ADMIN, "false") == "true"


def mfa_zwang_pruefen(who: "Principal", request: Request, session: Session):
    """
    Setzt die Pflicht durch - genauso wie pw_zwang_pruefen() den
    Passwortwechsel.

    Der Weg hinaus fuehrt ueber MFA_FREI und nur dort hindurch. Wer die
    Oberflaeche weglaesst und die Schnittstelle direkt anspricht, kommt
    nicht weiter als ein Browser.
    """
    if request.scope.get("path", request.url.path) in MFA_FREI:
        return
    if mfa_pflicht_offen(who, session):
        raise HTTPException(
            403,
            "In dieser Anlage ist die Anmeldung in zwei Schritten fuer "
            "Administratoren verpflichtend. Sie muss zuerst am eigenen "
            "Konto eingerichtet werden.",
            headers={"X-CO37-MFA-Setup": "required"},
        )


def pw_zwang_pruefen(who: "Principal", request: Request):
    """
    Setzt den erzwungenen Passwortwechsel durch.

    Steht als eigene Funktion da, weil require_login() nicht der einzige
    Weg in die Anwendung ist: die Paketroute stellt die Anmeldung mit
    authenticate() selbst fest und lief damit an der Durchsetzung vorbei
    (F-39 der Pruefung vom 2026-08-31). Wirkung dort war gering - die
    Agent-Pakete enthalten kein Geheimnis -, aber die Aussage "jede Route"
    stimmte nicht, und das ist der Teil, der zaehlt.

    Verglichen wird scope["path"] und nicht url.path: das ist der Wert,
    auf dem der Router selbst arbeitet. url.path wird aus der
    Host-Kopfzeile mit aufgebaut, und genau daraus entstand
    CVE-2026-48710 in Starlette - Middleware sah einen anderen Pfad als
    der Router. Unser Pin (1.6.0) liegt ueber der behobenen Fassung und
    haelt, nachgestellt am 2026-08-31; scope["path"] kostet nichts und
    macht die Frage gegenstandslos.
    """
    if who.user and who.user.must_change_password \
            and request.scope.get("path", request.url.path) not in PW_FREI:
        raise HTTPException(
            403,
            "Das Anfangspasswort muss zuerst geaendert werden.",
            headers={"X-CO37-Password-Change": "required"},
        )


# Laengste Downtime, die ueber die Schnittstelle gesetzt werden kann.
# Eine Woche - siehe die Begruendung in set_downtime().
DOWNTIME_MAX_MINUTES = 7 * 24 * 60

# Gueltigkeitsdauer eines Installations-Tokens. Kurz genug, dass der Wert
# in der Verlaufsdatei des Zielsystems von vornherein wertlos ist.
INSTALL_TOKEN_MINUTES = 15

# Nicht streng einmalig: der haeufigste Fall ist, dass der Download klappt
# und erst 'apt install' scheitert - dann fuehrt man den ganzen Einzeiler
# erneut aus. Bei genau einem Abruf staende man ohne Paket da. Der Schutz
# liegt in der Frist, die Zahl der Abrufe ist die zusaetzliche Schranke.
INSTALL_TOKEN_MAX_USES = 3


def new_install_token(session: Session, created_by: str) -> tuple[str, InstallToken]:
    """
    Erzeugt ein neues Installations-Token und raeumt abgelaufene weg.

    Aufgeraeumt wird hier statt in einem Hintergrunddienst - dieselbe
    Entscheidung wie ueberall sonst im System.
    """
    now = utcnow()
    for old in session.exec(
        select(InstallToken).where(InstallToken.expires_at <= now)
    ).all():
        session.delete(old)

    plain = secrets.token_urlsafe(32)
    row = InstallToken(
        token_hash=hash_token(plain),
        expires_at=now + timedelta(minutes=INSTALL_TOKEN_MINUTES),
        max_uses=INSTALL_TOKEN_MAX_USES,
        created_by=created_by,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return plain, row


def consume_install_token(candidate: str, session: Session,
                          request: Optional[Request] = None) -> bool:
    """
    Prueft ein Installations-Token und zaehlt einen Abruf hoch.

    Gibt False zurueck, wenn es unbekannt, abgelaufen oder aufgebraucht
    ist. Aufgebrauchte werden geloescht, damit die Tabelle nicht waechst.
    """
    if not candidate:
        return False
    h = hash_token(candidate)
    now = utcnow()

    # Erst lesen, ob es das Token ueberhaupt gibt. Die Route ist offen -
    # ohne diese Abfrage erzeugte jedes erfundene Token ein UPDATE samt
    # commit, also Schreiblast auf die Datenbank. Fuer die Zaehlung selbst
    # zaehlt dieser Blick nicht; die Bedingung steht im UPDATE.
    if not session.exec(select(InstallToken.id)
                        .where(InstallToken.token_hash == h)).first():
        return False

    # Pruefen und Zaehlen in EINER Anweisung. Vorher wurde erst gelesen,
    # dann hochgezaehlt - gleichzeitige Abrufe sahen alle denselben alten
    # Stand, und ein Token fuer drei Abrufe liess sich zwanzigmal nutzen.
    # Die Bedingung im UPDATE wirkt in der Datenbank, also auch ueber
    # mehrere Arbeitsprozesse hinweg.
    getroffen = session.exec(
        update(InstallToken)
        .where(InstallToken.token_hash == h,
               InstallToken.uses < InstallToken.max_uses,
               InstallToken.expires_at > now)
        .values(uses=InstallToken.uses + 1, last_used_at=now,
                last_used_ip=client_ip(request))
        .execution_options(synchronize_session=False)
    ).rowcount
    session.commit()
    if getroffen == 1:
        return True

    # Nicht gezaehlt: unbekannt, abgelaufen oder aufgebraucht. Die beiden
    # letzten werden geloescht, damit die Tabelle nicht waechst.
    row = session.exec(
        select(InstallToken).where(InstallToken.token_hash == h)).first()
    if row and (ensure_utc(row.expires_at) <= now or row.uses >= row.max_uses):
        session.delete(row)
        session.commit()
    return False


def require_admin(who: Principal = Depends(require_login)) -> Principal:
    if not who.is_admin:
        raise HTTPException(403, "Nur fuer Administratoren")
    return who


def bootstrap_admin(session: Session):
    """
    Legt beim ersten Start den Benutzer admin/admin an.

    Bewusst ohne erzwungene Aenderung: im lokalen Testbetrieb steht dem
    nichts entgegen. Das Feld must_change_password ist vorhanden und wird
    hier nur nicht gesetzt - die Erzwingung laesst sich spaeter ohne
    Schemaaenderung nachruesten. Ohne TLS ist ein bekanntes Passwort im
    Netz mitlesbar - deshalb ist der Zwang seit 0.37.8 eingeschaltet.
    """
    if session.exec(select(User)).first():
        return
    session.add(User(
        username="admin",
        role=Role.admin,
        password_hash=hash_password("admin"),
        # Der eigentliche Punkt. Bis 0.37.7 stand hier False, mit dem
        # Kommentar, im lokalen Testbetrieb spreche nichts dagegen - und
        # damit lief jede Installation dauerhaft auf admin/admin, wenn es
        # niemand von sich aus aenderte. Fuer ein Werkzeug, dessen
        # Administrator auf jedem verwalteten Host Auftraege als SYSTEM
        # anlegen kann, ist ein bekanntes Vorgabepasswort die Uebernahme
        # der ganzen Flotte (Sicherheitspruefung 2026-08-31, F-16;
        # BSI IT-Grundschutz ORP.4).
        #
        # Der Zwang kostet einen Dialog bei der ersten Anmeldung und
        # funktioniert auch ueber HTTP - er hat mit dem HTTPS-Schalter
        # nichts zu tun.
        must_change_password=True,
    ))
    session.commit()


def host_by_token(token: str, session: Session) -> Host:
    # Ein leeres Token darf niemals passen. Bei einem zurueckgezogenen
    # Token steht in der Datenbank NULL - ohne diese Pruefung koennte eine
    # leere Kopfzeile darauf treffen und den Host uebernehmen.
    if not token:
        raise HTTPException(401, "Unbekannter Agent-Token")
    host = session.exec(
        select(Host).where(Host.agent_token_hash == hash_token(token))
    ).first()
    if not host:
        raise HTTPException(401, "Unbekannter Agent-Token")
    return host


def require_approved(host: Host) -> Host:
    if host.approval_state != ApprovalState.approved:
        raise HTTPException(403, "Host ist nicht freigegeben")
    return host


# ======================================================================
# Checkmk-Zugang
# ======================================================================
def checkmk_eingerichtet(session: Session) -> bool:
    """
    Ob Checkmk eingerichtet ist: URL, Site, Benutzer und Secret liegen vor.

    Bewusst ohne Entschluesseln. get_checkmk() liefert auch dann None, wenn
    das Secret nicht lesbar ist - das ist eine Stoerung, kein "ohne
    Checkmk". Wer beides verwechselt, blendet die Downtime aus oder startet
    ohne sie neu, obwohl Checkmk eingerichtet ist.
    """
    return all(_setting(session, k) for k in
               ("cmk_url", "cmk_site", "cmk_user", "cmk_secret"))


def klartext_verschluesseln(session: Session) -> int:
    """
    Stellt Klartext-Altbestaende in Geheimfeldern auf verschluesselt um.

    decrypt() liest seit Release B keinen Klartext mehr. Damit ein Secret
    aus der Zeit vor der Verschluesselung dabei nicht verloren geht, laeuft
    das hier einmal beim Start: Checkmk-Secret und TOTP-Geheimnisse der
    Konten. Ohne CO37_SECRET_KEY bleibt alles, wie es ist.

    Je umgestelltem Wert ein Eintrag im Pruefprotokoll - mit Feld und
    Konto, nie mit dem Wert. Kein commit; das macht der Aufrufer.
    Gibt die Zahl der umgestellten Werte zurueck.
    """
    if not is_configured():
        return 0
    anzahl = 0
    row = session.get(Setting, "cmk_secret")
    if row and row.value and not row.value.startswith("enc:v1:"):
        row.value = encrypt(row.value)
        session.add(row)
        audit(session, "system", "crypto.klartext_verschluesselt",
              "Checkmk-Secret")
        anzahl += 1
    for user in session.exec(
            select(User).where(User.totp_secret.is_not(None))).all():
        if user.totp_secret and not user.totp_secret.startswith("enc:v1:"):
            user.totp_secret = encrypt(user.totp_secret)
            session.add(user)
            audit(session, "system", "crypto.klartext_verschluesselt",
                  f"TOTP-Geheimnis von {user.username}")
            anzahl += 1
    return anzahl


def get_checkmk(session: Session) -> Optional[CheckmkClient]:
    url = _setting(session, "cmk_url")
    site = _setting(session, "cmk_site")
    user = _setting(session, "cmk_user")
    secret = decrypt(_setting(session, "cmk_secret"))
    if not all([url, site, user, secret]):
        return None
    try:
        return CheckmkClient(
            server_url=url, site=site, username=user, secret=secret,
            verify_ssl=_setting(session, "cmk_verify_ssl", "true") == "true",
        )
    except CheckmkError as exc:
        # Seit F-54 kann schon der Aufbau scheitern. Sieben Aufrufer haengen
        # an dieser Funktion, die wenigsten in einem try - und "None" heisst
        # hier ueberall "nicht konfiguriert". Das ist der sichere Ausgang:
        # agent_pre_reboot verweigert bei fehlendem Checkmk den Neustart,
        # statt ihn ohne Downtime durchzulassen.
        #
        # Ueber set_checkmk_config kommt so ein Wert nicht mehr herein - die
        # Route prueft ihn jetzt. Bleibt der Fall, dass sich das Secret nicht
        # mehr entschluesseln laesst, weil der Schluessel gewechselt hat.
        print(f"Checkmk-Zugang unbrauchbar, wird als nicht eingerichtet "
              f"behandelt: {exc}", file=sys.stderr, flush=True)
        return None


async def downtime_targets(quelle: "Host | Area", cmk: CheckmkClient) -> list[str]:
    """
    Welche Checkmk-Hosts eine Downtime bekommen.

    quelle ist meist der betroffene Host, bei einem aus dem Zeitplan eines
    Bereichs ausgeloesten Neustart dessen Bereich - beide tragen dieselben
    Feldnamen (checkmk_hosts, checkmk_downtime_all), gelesen wird hier nur
    das.

    Normalfall sind die verknuepften Namen. Ist checkmk_downtime_all
    gesetzt, sind es alle in Checkmk konfigurierten Hosts: die Quelle
    traegt dann das Monitoring selbst, und ein Neustart nimmt jedem
    anderen Host die Ueberwachung, ohne dass diesen etwas fehlt.

    Die verknuepften Namen bleiben in jedem Fall enthalten. Ein Name kann
    in der Auflistung fehlen, etwa weil er als Cluster oder in einem nicht
    lesbaren Ordner liegt - er waere dann trotz gesetztem Flag ohne
    Downtime, was das Gegenteil der Absicht ist.
    """
    linked = list(quelle.checkmk_hosts or [])
    if not quelle.checkmk_downtime_all:
        return linked

    names = [h["name"] for h in await cmk.list_hosts() if h.get("name")]
    for name in linked:
        if name not in names:
            names.append(name)
    return names


def has_downtime_target(quelle: "Host | Area") -> bool:
    """
    Ob ueberhaupt eine Downtime gesetzt werden kann. Bei gesetztem Flag
    reicht die Checkmk-Verbindung, eine Verknuepfung ist nicht noetig.

    quelle: siehe downtime_targets().
    """
    return bool(quelle.checkmk_hosts) or bool(quelle.checkmk_downtime_all)


# ======================================================================
# Schemas
# ======================================================================
# Zeitstempel werden immer mit Zeitzone ausgeliefert. Ohne das liest der
# Browser einen UTC-Wert als Ortszeit.
UtcDT = Annotated[
    datetime,
    PlainSerializer(
        lambda d: (d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d).isoformat(),
        return_type=str,
    ),
]


# ======================================================================
# Kennungen aus dem Pfad (F-52 der Pruefung vom 2026-09-03)
# ======================================================================
# Python kennt keine Obergrenze fuer int. Pydantic nimmt deshalb auch
# host_id=5446878413911239950336 an, die Route sucht damit brav in der
# Datenbank - und SQLite bricht im Treiber ab:
#
#     OverflowError: Python int too large to convert to SQLite INTEGER
#
# Der Aufrufer bekommt 500 statt 404. Beim Fuzzing am 2026-09-03 mit
# schemathesis 212-mal ausgeloest, ueber acht Routen. Keine Rechtegrenze
# (alle liegen hinter der Anmeldung), aber ein 500 mit Rueckverfolgung im
# Protokoll, wo ein 404 hingehoert - und jeder 500 sieht im Betrieb aus
# wie ein Fehler des Servers, nicht wie eine unsinnige Anfrage.
#
# 2**63-1 ist die Grenze, die SQLite selbst zieht. Kleiner anzusetzen
# waere geraten; das hier ist die tatsaechliche Schranke.
ID_MAX = 2 ** 63 - 1
Kennung = Annotated[int, PfadParam(ge=1, le=ID_MAX)]
# Dieselbe Grenze fuer Kennungen, die als Abfrageparameter kommen -
# /agent/pre-reboot?job_id=… und /jobs?host_id=… gehen denselben Weg in
# dieselbe Datenbank.
KennungAbfrage = Annotated[int, Query(ge=1, le=ID_MAX)]
# Und dieselbe fuer Kennungen im Anfragekoerper. Die braucht es getrennt:
# beim Fuzzing der Agent-Routen kam der Ueberlauf ueber
# POST /api/v1/agent/report {"job_id": 3915028807853261463748608} herein -
# also aus einer Route, die JEDER verwaltete Host mit seinem eigenen Token
# erreicht, nicht nur ein angemeldeter Administrator. Damit ist F-52 kein
# reines Innenverhaeltnis mehr: ein uebernommener Agent konnte jeden
# Aufruf zu einem 500 machen.
KennungFeld = Annotated[int, PydField(ge=1, le=ID_MAX)]
# Mengenangaben aus dem Koerper gehen denselben Weg in dieselben Abfragen.
MengeFeld = Annotated[int, PydField(ge=0, le=ID_MAX)]


# ======================================================================
# Laengen der Zeichenketten aus der Oberflaeche (F-57 derselben Pruefung)
# ======================================================================
# Der Heartbeat des Agents hat seit 0.36.7 kurz() und FELD_MAX, der Scan
# seit 0.37.10 eigene Grenzen (F-34) - die Wege, auf denen ein
# Administrator schreibt, hatten gar keine. Am 2026-09-03 nachgemessen:
#
#   PATCH /api/v1/hosts/1  {"display_name": <400 MB>}   -> 200
#   Datenbank danach: 500 MB
#
# Danach traegt jede Host-Liste diesen Wert mit. Die Koerpergrenze
# (F-56) deckelt das inzwischen bei 32 MiB - aber 32 MiB Anzeigename
# sind immer noch keiner. Es braucht Administratorrechte und ist damit
# keine Rechtegrenze; es ist dieselbe Groessenschranke, die der Agent
# schon hat, an der Stelle, an der sie fehlte.
#
# Abgewiesen statt gekuerzt, anders als beim Heartbeat: hier sitzt ein
# Mensch an einem Formular, der eine Rueckmeldung bekommen soll. Beim
# Heartbeat wuerde ein 422 den Host aus dem Betrieb nehmen.
TEXT_MAX = 120           # dieselbe Groesse wie FELD_MAX weiter unten
LISTE_MAX = 500          # Checkmk-Hostnamen, Merkmale: so viele sieht niemand mehr an
Text = Annotated[str, PydField(max_length=TEXT_MAX)]
Textliste = Annotated[list[Text], PydField(max_length=LISTE_MAX)]


# ======================================================================
# Ein ausdrueckliches null in einem PATCH (F-51 derselben Pruefung)
# ======================================================================
# Die Patch-Modelle haben ueberall Optional[...] = None. Das heisst
# "darf fehlen" - gelesen wurde es aber auch als "darf null sein". Beides
# ist nicht dasselbe: model_dump(exclude_unset=True) laesst ein
# weggelassenes Feld weg, ein ausdrueckliches null steht drin und wird
# gesetzt.
#
# Was daraus wurde, am 2026-09-03 nachgestellt:
#
#     PATCH /api/v1/hosts/1  {"patch_days": null}
#     -> 500, ABER die Zeile ist geschrieben (JSON-Spalte nimmt null)
#     -> GET /api/v1/hosts liefert ab jetzt dauerhaft 500
#
# Der 500 kommt erst beim Bauen der Antwort, da ist das commit() schon
# durch. Danach faellt jede Liste ueber diese eine Zeile - und die
# Oberflaeche, die den Schaden beheben koennte, ist selbst tot. Nur noch
# von Hand in der Datenbank zu reparieren.
#
# Es braucht Administratorrechte, ist also keine Rechteausweitung. Es
# braucht aber auch keinen Angreifer: ein Client, der ungesetzte Felder
# als null schickt statt sie wegzulassen, ist ein verbreitetes Muster.
#
# WER ENTSCHEIDET, ob null erlaubt ist: die ANTWORTFORM, nicht die
# Datenbank. Die JSON-Spalten (patch_days, tags, checkmk_hosts) sind in
# SQLite nullable - genau deshalb ist der Wert ja durchgerutscht -, aber
# HostRead sagt list[str], nicht Optional[list[str]]. Die Antwortform ist
# die Zusage an den Aufrufer, und sie waechst automatisch mit: wird ein
# Feld dort spaeter optional, ist null hier ohne weiteres Zutun erlaubt.
def _nimmt_none(annotation) -> bool:
    return annotation is type(None) or type(None) in get_args(annotation)


def null_felder(modell: type[BaseModel]) -> set[str]:
    """Felder der Antwortform, die None tragen duerfen."""
    return {name for name, feld in modell.model_fields.items()
            if _nimmt_none(feld.annotation)}


def patch_anwenden(objekt, payload: BaseModel, erlaubt: set[str],
                   straffen: tuple = ()):
    """
    Uebertraegt die gesetzten Felder und weist null ab, wo keins hingehoert.

    'straffen' nennt die Felder, deren Zeichenkette vorn und hinten
    beschnitten wird.
    """
    for feld, wert in payload.model_dump(exclude_unset=True).items():
        if wert is None and feld not in erlaubt:
            raise HTTPException(
                422, f"Fuer '{feld}' ist null kein gueltiger Wert. "
                     f"Zum Nichtaendern das Feld weglassen.")
        if feld in straffen and isinstance(wert, str):
            wert = wert.strip()
        setattr(objekt, feld, wert)


class HostPatch(BaseModel):
    display_name: Optional[Text] = None
    tags: Optional[Textliste] = None
    checkmk_hosts: Optional[Textliste] = None
    checkmk_downtime_all: Optional[bool] = None
    downtime_minutes: Optional[MengeFeld] = None
    auto_reboot: Optional[bool] = None
    maintenance_window: Optional[Text] = None
    patch_enabled: Optional[bool] = None
    patch_days: Optional[Textliste] = None
    patch_time: Optional[Text] = None
    patch_auto_reboot: Optional[bool] = None
    patch_grace_hours: Optional[MengeFeld] = None
    kernel_aufraeumen: Optional[bool] = None


class HostOrder(BaseModel):
    ids: list[KennungFeld]


class HostArea(BaseModel):
    area_id: Optional[KennungFeld] = None


class AreaCreate(BaseModel):
    name: Text
    # Leer = oberster Bereich; gesetzt = Unterbereich unter diesem Elter.
    # Der Elter muss selbst ein oberster Bereich sein (nur eine Ebene tief) -
    # das prueft create_area(), nicht das Schema.
    parent_id: Optional[KennungFeld] = None


class AreaPatch(BaseModel):
    name: Optional[Text] = None
    checkmk_hosts: Optional[Textliste] = None
    checkmk_downtime_all: Optional[bool] = None
    downtime_minutes: Optional[MengeFeld] = None
    patch_enabled: Optional[bool] = None
    patch_days: Optional[Textliste] = None
    patch_time: Optional[Text] = None
    patch_auto_reboot: Optional[bool] = None
    patch_grace_hours: Optional[MengeFeld] = None


class AreaOrder(BaseModel):
    ids: list[KennungFeld]


class AreaRead(BaseModel):
    id: int
    name: str
    parent_id: Optional[int] = None
    sort_order: int = 0
    checkmk_hosts: list[str] = []
    checkmk_downtime_all: bool = False
    downtime_minutes: int = 30
    patch_enabled: bool = False
    patch_days: list[str] = []
    patch_time: Optional[str] = None
    patch_auto_reboot: bool = False
    patch_grace_hours: int = 4
    host_count: int = 0
    # Hostnamen, die beim Speichern schon einen eigenen Zeitplan hatten -
    # nicht blockierend, nur ein Hinweis, dass sich beide Zeitplaene fuer
    # denselben Host in die Quere kommen koennen.
    patch_conflicts: list[str] = []

    model_config = {"from_attributes": True}


class HostRead(BaseModel):
    """Ausgabeschema. Enthaelt bewusst kein Token."""
    id: int
    hostname: str
    display_name: Optional[str] = None
    tags: list[str] = []
    approval_state: ApprovalState
    enrolled_at: Optional[UtcDT] = None
    enrolled_from_ip: Optional[str] = None
    os_type: Optional[OSType] = None
    os_version: Optional[str] = None
    ip_address: Optional[str] = None
    agent_version: Optional[str] = None
    status: HostStatus
    last_seen: Optional[UtcDT] = None
    last_scan: Optional[UtcDT] = None
    updates_available: int = 0
    security_updates: int = 0
    reboot_required: bool = False
    reboot_reasons: list = []
    updates_require_reboot: bool = False
    checkmk_hosts: list[str] = []
    checkmk_downtime_all: bool = False
    downtime_minutes: int = 30
    auto_reboot: bool = False
    maintenance_window: Optional[str] = None
    patch_enabled: bool = False
    patch_days: list[str] = []
    patch_time: Optional[str] = None
    patch_auto_reboot: bool = False
    patch_grace_hours: int = 4
    # None in der Datenbank ("nie gesetzt") wird hier als aus ausgegeben.
    kernel_aufraeumen: bool = False
    kernel_aufraeumen_moeglich: Optional[bool] = None
    pruefung_fehlgeschlagen: bool = False

    @field_validator("kernel_aufraeumen", mode="before")
    @classmethod
    def _kernel_nie_gesetzt_ist_aus(cls, wert):
        return bool(wert)

    last_patch_run: Optional[UtcDT] = None
    next_patch_run: Optional[UtcDT] = None
    patch_followup_left: int = 0
    sort_order: int = 0
    area_id: Optional[int] = None
    # Der gemeldete Stand der Agent-Laufzeit, als Urteil statt als
    # Rohdaten: gleich, abweichend oder unbekannt. Die Oberflaeche soll
    # nicht selbst vergleichen muessen - und sie soll vor allem nicht
    # unbekannt mit abweichend verwechseln.
    bundled_state: str = "unbekannt"
    # Strukturiert, nicht als Satz - die Oberflaeche formatiert und
    # uebersetzt. Je Eintrag: art, name, ist, soll.
    bundled_diff: list[dict] = []
    # Der Laufzeitbefund, und zwar als EIGENES Feld. Ein Host kann
    # gleichzeitig eine veraltete Paketfassung und eine unvollstaendige
    # Laufzeit haben; ein gemeinsames Feld haette den einen Hinweis den
    # anderen verdecken lassen.
    laufzeit_state: str = "unbekannt"
    # Je Eintrag: art (fehlt, anders, mehr), name.
    laufzeit_diff: list[dict] = []

    model_config = {"from_attributes": True}


# Aus der Antwortform abgeleitet, nicht von Hand aufgezaehlt - siehe die
# Begruendung bei patch_anwenden(). Einmal beim Start, nicht je Anfrage.
NULL_HOST = null_felder(HostRead)
NULL_AREA = null_felder(AreaRead)


class JobRead(BaseModel):
    id: int
    host_id: int
    job_type: JobType
    state: JobState
    params: dict = {}
    result: Optional[dict] = None
    log: Optional[str] = None
    error: Optional[str] = None
    scheduled_at: Optional[UtcDT] = None
    expires_at: Optional[UtcDT] = None
    delivered: int = 0
    last_delivered_at: Optional[UtcDT] = None
    created_at: UtcDT
    started_at: Optional[UtcDT] = None
    finished_at: Optional[UtcDT] = None

    model_config = {"from_attributes": True}


class UpdateRead(BaseModel):
    id: int
    package_id: str
    title: str
    new_version: Optional[str] = None
    is_security: bool
    requires_reboot: bool

    model_config = {"from_attributes": True}


class JobCreate(BaseModel):
    job_type: JobType
    params: dict = {}
    # Zeitpunkt in lokaler Zeit des Browsers, als ISO mit Zeitzone gesendet
    scheduled_at: Optional[datetime] = None
    # Downtime vorher setzen. Vorgabe ja.
    set_downtime: bool = True
    # Nur fuer Patch-Auftraege: anschliessend neu starten, falls noetig.
    reboot_after: bool = False
    # Nur fuer Scan-Auftraege: findet die Pruefung Updates, wird im
    # Anschluss gepatcht - ohne Neustart, egal was am Host eingestellt
    # ist. Eigenes Feld und kein Eintrag in params, weil der Aufrufer in
    # den Steuerkanal des Auftrags nicht hineinschreiben darf (F-22,
    # siehe ERLAUBTE_PARAMS in create_job).
    patch_after: bool = False
    # Nachlauf in Minuten. Meldet sich der Host erst danach, wird der Auftrag
    # verworfen. Vorgabe: 120 bei geplanten, 10 bei sofortigen Neustarts.
    grace_minutes: Optional[MengeFeld] = None
    # Downtime-Dauer abweichend vom Vorgabewert des Hosts
    downtime_minutes: Optional[MengeFeld] = None


class CheckmkConfig(BaseModel):
    url: Text
    site: Text
    user: Text
    # Leer lassen, um das hinterlegte Secret unveraendert zu uebernehmen.
    # So kann man die URL aendern, ohne das Secret erneut eintippen zu muessen.
    secret: Annotated[str, PydField(max_length=TEXT_MAX)] = ""
    verify_ssl: bool = True


class DowntimeRequest(BaseModel):
    """Entweder minutes ab jetzt, oder start/end als ISO-Zeitstempel."""
    minutes: Optional[MengeFeld] = None
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    comment: str = "CO-37: Manuelle Wartung"


# Zweite Verteidigungslinie neben der Maskierung in der Oberflaeche. Die
# Anmeldung ist offen - jedes Geraet im Netz waehlt seinen Namen selbst.
# Erlaubt sind Buchstaben, Ziffern, Punkt, Bindestrich und Unterstrich;
# das deckt gueltige Namen unter Linux wie Windows ab und schliesst
# Anfuehrungszeichen, spitze Klammern und Steuerzeichen aus.
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


def check_hostname(name: str) -> str:
    name = (name or "").strip()
    if not HOSTNAME_RE.match(name):
        raise HTTPException(
            400,
            "Ungueltiger Hostname. Erlaubt sind Buchstaben, Ziffern, Punkt, "
            "Bindestrich und Unterstrich, hoechstens 63 Zeichen.",
        )
    # Abschliessender Punkt: HOSTNAME_RE laesst ihn durch, weil der Punkt
    # in der Zeichenklasse steht. 'dc01.' ist damit eine andere
    # Zeichenkette als 'dc01', bezeichnet aber denselben Host - in der
    # Freigabeliste standen dann zwei Eintraege, die sich nur um ein
    # kaum sichtbares Zeichen unterscheiden (F-33 der Pruefung vom
    # 2026-08-31).
    if name.endswith("."):
        raise HTTPException(
            400, "Ungueltiger Hostname: er darf nicht auf einen Punkt enden.")
    return name


def hostname_belegt(session: Session, name: str, ausser_id: Optional[int] = None):
    """
    Gibt es diesen Hostnamen schon - unabhaengig von Gross- und
    Kleinschreibung?

    Bis 0.37.9 war der Vergleich ein blankes SQL-'=' auf einer Spalte
    ohne COLLATE NOCASE. 'DC01' und 'dc01' galten damit als zwei
    verschiedene Hosts, obwohl DNS und Windows sie nicht unterscheiden -
    die Pruefung aus F-23 griff also nur bei bytegleichen Namen, und in
    der Freigabeliste standen wieder zwei nicht unterscheidbare Eintraege
    (F-33 der Pruefung vom 2026-08-31).

    Die Schreibweise selbst bleibt erhalten: wer seinen Host 'DC01'
    nennt, sieht ihn so. Verglichen wird kleingeschrieben.
    """
    query = select(Host).where(func.lower(Host.hostname) == name.lower())
    if ausser_id is not None:
        query = query.where(Host.id != ausser_id)
    return session.exec(query).first()


# ----------------------------------------------------------------------
# Auskunftsfelder des Agents
# ----------------------------------------------------------------------
# os_version, agent_version, ip_address und reboot_reasons sind reine
# Auskunft: sie werden angezeigt, es haengt keine Entscheidung an ihrem
# genauen Wert. Der Agent bestimmt sie frei, und bei der Anmeldung tut
# das JEDER im Netz - dieser Endpunkt ist bewusst offen.
#
# Gekuerzt statt abgewiesen. Ein Heartbeat, der mit 422 scheitert, nimmt
# einen Host dauerhaft aus dem Betrieb, und platform.platform() kann auf
# einem System, das ich nicht kenne, mehr liefern als hier angesetzt.
# Kuerzen kann das nicht passieren.
#
# Das ist eine Groessenschranke, keine Sicherheitsschranke: die liegt im
# Frontend, das diese Werte escaped ausgibt. Hier geht es darum, dass
# niemand die Datenbank und jede Host-Abfrage mit Megabyte volllaufen
# laesst.
FELD_MAX = 120           # os_version: "Windows-10-10.0.19045-SP0" u.ae.
VERSION_MAX = 40         # agent_version: "0.36.6"
IP_MAX = 45              # laenger wird auch eine IPv6-Adresse nicht
GRUENDE_MAX = 20         # so viele Neustartgruende zeigt niemand mehr an
GRUND_MAX = 80


def kurz(wert, grenze: int) -> str:
    """
    Auskunftstext auf ein anzeigbares Mass bringen.

    Steuerzeichen fliegen raus - sie wuerden das Protokoll und die Liste
    zerschiessen, ohne je etwas zu bedeuten. Ein Zeichensatzfilter
    darueber hinaus waere falsch: die Versionszeichenkette eines fremden
    Systems darf aussehen, wie sie will.
    """
    text = "" if wert is None else str(wert)
    text = "".join(c for c in text if c == " " or c.isprintable())
    return text.strip()[:grenze]


# Paketversionen sind laenger als Agent-Versionen: Debian kennt
# "1:2.4.52-1ubuntu4.6", Windows haengt Build-Nummern an. 120 Zeichen
# schneiden nichts Echtes ab und begrenzen trotzdem.
PKG_VERSION_MAX = 120


def _groesse(wert):
    """
    Paketgroesse aus einer Agent-Meldung: eine nicht-negative Ganzzahl
    oder nichts.

    Bis 0.37.9 ging der Wert ungeprueft in die Spalte - der Agent
    bestimmt ihn frei, und ein dict oder eine 200 KB lange Zeichenkette
    landete genauso darin (F-34).
    """
    try:
        zahl = int(wert)
    except (TypeError, ValueError):
        return None
    # Ueber ein Petabyte ist kein Paket. Nach unten gibt es keine
    # negativen Groessen.
    return zahl if 0 <= zahl <= 10 ** 15 else None


def kurze_gruende(werte) -> list:
    """Neustartgruende: Anzahl und Laenge je Eintrag begrenzt."""
    if not isinstance(werte, list):
        return []
    return [kurz(w, GRUND_MAX) for w in werte[:GRUENDE_MAX] if kurz(w, GRUND_MAX)]


class AgentEnroll(BaseModel):
    hostname: str
    os_type: OSType
    os_version: str = ""
    ip_address: Optional[str] = None
    agent_version: str = ""


class AgentHeartbeat(BaseModel):
    hostname: str
    os_type: OSType
    os_version: str
    ip_address: Optional[str] = None
    agent_version: str
    reboot_required: bool = False
    reboot_reasons: list = []
    # Unix-Zeit des letzten Systemstarts. 0.0 heisst 'nicht ermittelbar' -
    # dann wird nichts aufgeraeumt. Aeltere Agents senden das Feld nicht.
    boot_time: float = 0.0
    # Der Agent hat bereits shutdown abgesetzt und wartet auf das
    # Herunterfahren. Es werden keine Auftraege mehr ausgeliefert.
    reboot_pending: bool = False
    # Die eigene Laufzeit des Windows-Agents: Python-Fassung und die
    # Bibliotheken aus seinem site-packages. Aeltere Agents und der
    # Linux-Agent senden das Feld nicht; ein leeres Feld heisst deshalb
    # "nichts gemeldet", nicht "nichts installiert".
    #
    # ABSICHTLICH Any und nicht dict: ein dict hier liesse Pydantic mit
    # 422 antworten, BEVOR bundled_sauber() ueberhaupt laeuft - und ein
    # Agent, der an seinem eigenen Heartbeat scheitert, meldet auch keine
    # Updates und keinen ausstehenden Neustart mehr. Der Typ wird deshalb
    # erst in bundled_sauber() geprueft, zusammen mit allem anderen.
    bundled: Any = None
    # Kann der Agent auf diesem Host alte Kernel aufraeumen? Aeltere
    # Agents und Windows senden das Feld nicht.
    kernel_aufraeumen_moeglich: Optional[bool] = None


# ----------------------------------------------------------------------
# Der gemeldete Stand der Agent-Laufzeit
# ----------------------------------------------------------------------
# Eine freie Angabe aus dem Heartbeat, also angreifbare Eingabe. F-23 und
# F-33 haben gezeigt, wie weit das reicht: ein beliebiges Geraet im Netz
# kann sich anmelden (die Route ist absichtlich offen) und danach im
# Heartbeat hostname, os_type, os_version, ip_address und agent_version
# frei setzen. Fuer dieses Feld gilt dasselbe, und es landet zusaetzlich
# in der Oberflaeche.
#
# Grenzen bewusst eng: mehr als 20 Eintraege kann ein CO-37-Paket nicht
# mitbringen (es sind acht), Paketnamen folgen PEP 508, Fassungen PEP 440.
# Ein Verstoss verwirft das GANZE Feld, statt einzelne Eintraege
# wegzulassen: ein halb uebernommener Stand erzeugte eine Abweichung, die
# niemand aufloesen kann.
#
# Und er verwirft nur das Feld, nicht den Heartbeat. Ein Agent, der an
# seinem eigenen Heartbeat stirbt, meldet auch keine Updates mehr - der
# Preis fuer eine 422 waere hier hoeher als der Nutzen.
BUNDLED_MAX = 20
BUNDLED_NAME = re.compile(r"^[A-Za-z0-9._-]{1,50}$")
BUNDLED_FASSUNG = re.compile(r"^[A-Za-z0-9.+_-]{1,30}$")

# Grenzen fuer den Laufzeitbefund. Der Agent kappt seine Listen selbst auf
# zehn Eintraege je Richtung; hier steht dieselbe Zahl, weil ein
# uebernommener Host den Heartbeat frei bestimmt und die Grenze nicht beim
# Absender liegen darf.
LAUFZEIT_ZUSTAENDE = {"ok", "unvollstaendig", "unpruefbar"}
# Die Gruende, die der Agent fuer einen ausgebliebenen Selbstneustart
# nennen kann. Dieselbe Menge steht als NEUSTART_GRUENDE im Agenten; ein
# Grund, den der Server nicht kennt, wird verworfen statt angezeigt.
NEUSTART_GRUENDE = {"gleich", "aus", "auftrag", "laufzeit", "warten",
                    "zweiter", "rueckweg", "gescheitert", "ok"}
LAUFZEIT_MAX = 10
LAUFZEIT_PFAD = re.compile(r"^[A-Za-z0-9 ._/\\+-]{1,200}$")
LAUFZEIT_MEHR_MAX = 100000


def laufzeit_sauber(raw) -> dict:
    """
    Prueft den gemeldeten Laufzeitbefund. Gibt ihn zurueck oder {}.

    Das Backend urteilt NICHT selbst: ob die Laufzeit vollstaendig ist,
    kann nur der Host wissen, der seine Dateien sieht. Hier werden
    ausschliesslich Grenzen geprueft.

    {} verwirft genau dieses Feld und nicht die ganze Meldung - ein Host
    mit krummem Befund soll nicht auch seine Paketliste verlieren.
    """
    if not isinstance(raw, dict):
        return {}
    zustand = raw.get("zustand")
    if zustand not in LAUFZEIT_ZUSTAENDE:
        return {}
    listen = {}
    for schluessel in ("fehlend", "abweichend"):
        werte = raw.get(schluessel, [])
        if not isinstance(werte, list) or len(werte) > LAUFZEIT_MAX:
            return {}
        for wert in werte:
            if not isinstance(wert, str) or not LAUFZEIT_PFAD.match(wert):
                return {}
        listen[schluessel] = list(werte)
    mehr = raw.get("mehr", 0)
    # bool ist in Python ein int - ohne diese Zeile kaeme True als 1 durch.
    if isinstance(mehr, bool) or not isinstance(mehr, int) \
            or not 0 <= mehr <= LAUFZEIT_MEHR_MAX:
        return {}
    liste = raw.get("liste", "")
    if not isinstance(liste, str) or (liste and not BUNDLED_FASSUNG.match(liste)):
        return {}
    rueckfall = raw.get("rueckfall", False)
    if not isinstance(rueckfall, bool):
        return {}
    return {"zustand": zustand, "fehlend": listen["fehlend"],
            "abweichend": listen["abweichend"], "mehr": mehr,
            "liste": liste, "rueckfall": rueckfall}


def _stand_sauber(raw) -> dict:
    """
    Prueft EINEN Stand (Python-Fassung plus Paketliste) und gibt ihn
    zurueck oder {}.

    Steht als eigene Funktion da, weil es seit 0.51.5 zwei davon gibt:
    was auf der Platte liegt und was der Prozess fuehrt. Zwei Pruefer
    waeren zwei Wahrheiten - dieselbe Objektion wie bei normname().
    """
    if not isinstance(raw, dict):
        return {}
    python = raw.get("python")
    pakete = raw.get("packages")
    if not isinstance(python, str) or not BUNDLED_FASSUNG.match(python):
        return {}
    if not isinstance(pakete, dict) or len(pakete) > BUNDLED_MAX:
        return {}
    for name, fassung in pakete.items():
        if not isinstance(name, str) or not BUNDLED_NAME.match(name):
            return {}
        if not isinstance(fassung, str) or not BUNDLED_FASSUNG.match(fassung):
            return {}
    return {"python": python, "packages": dict(pakete)}


def bundled_sauber(raw) -> dict:
    """
    Prueft den gemeldeten Stand. Gibt ihn zurueck oder {} - nie eine Ausnahme.

    {} heisst immer "nichts Verwertbares gemeldet" und wird vom Vergleich
    als unbekannt behandelt, nicht als Abweichung.

    Der Stand auf der Platte wird mit demselben Pruefer geholt wie der
    des Prozesses: zwei Pruefer waeren zwei Wahrheiten, und sie laufen
    unbemerkt auseinander.
    """
    ergebnis = _stand_sauber(raw)
    if not ergebnis:
        return {}
    # Was der PROZESS des Hosts fuehrt - die Momentaufnahme von seinem
    # Start.
    laeuft = _stand_sauber(raw.get("laeuft"))
    if laeuft:
        ergebnis["laeuft"] = laeuft
    grund = raw.get("neustart")
    if isinstance(grund, str) and grund in NEUSTART_GRUENDE:
        ergebnis["neustart"] = grund
    # Nur wenn etwas Verwertbares gemeldet wurde. Ein leeres Feld waere
    # von "alter Agent, meldet noch nichts" nicht zu unterscheiden.
    laufzeit = laufzeit_sauber(raw.get("laufzeit"))
    if laufzeit:
        ergebnis["laufzeit"] = laufzeit
    return ergebnis


# ----------------------------------------------------------------------
# Vergleich: was der Host meldet gegen das, was das Paket mitbringt
# ----------------------------------------------------------------------
# Die Vergleichsgrundlage kommt aus packaging/build_msi.py und
# agent/requirements.txt - denselben zwei Dateien, aus denen der Paketbau
# selbst liest. Deshalb wird build_msi.py geladen statt nachgebaut: eine
# zweite Auswertung derselben Dateien waere eine zweite Wahrheit, und
# auseinandergelaufen faellt sie erst beim Kunden auf.
#
# Gueltig ist der Vergleich nur, wenn die gebaute MSI zum laufenden Stand
# gehoert. Sonst zeigte der Hinweis in die falsche Richtung: die
# Quelldateien sagten die neue Fassung, installierbar waere nur die alte,
# und jeder Host bekaeme "Paket neu installieren" - eine Handlung, die
# nichts aendert. Der Watcher baut nach jedem Update neu, laesst es aber
# ausdruecklich aus, wenn wixl fehlt oder das Embeddable nicht ladbar ist.
# Genau dann greift diese Sperre.
BUILD_MSI_SRC = Path(__file__).resolve().parent.parent / "packaging" / "build_msi.py"
AGENT_REQ_SRC = Path(__file__).resolve().parent.parent / "agent" / "requirements.txt"

_paket_soll_cache: dict = {}


def signiertes_paket(pkg_dir: Optional[Path] = None,
                     version: Optional[str] = None) -> Optional[dict]:
    """
    Die Erklaerung zum signierten Windows-Agentenpaket der aktuellen
    Agent-Version, wenn sie im Paketordner liegt und ihre Signatur passt.
    None heisst: kein signiertes Paket (dann gilt der alte Weg).

    Den SHA-256 des MSI prueft der Watcher beim Uebernehmen und der Agent
    vor der Installation; hier nicht, weil die Frage bei jedem Abruf der
    Hostliste gestellt wird und das MSI 18 MB misst.
    """
    pkg_dir = pkg_dir or PKG_DIR
    version = version or _agent_version_gemerkt()
    name = f"co37-agent-{version}.msi"
    erk, sig = pkg_dir / (name + ".erklaerung"), pkg_dir / (name + ".erklaerung.sig")
    # Zwischengespeichert ueber die Aenderungszeiten - die Frage kommt bei
    # jedem Abruf der Hostliste, je Host (agent-stand misst das).
    try:
        schluessel = (str(erk), erk.stat().st_mtime_ns, sig.stat().st_mtime_ns)
    except OSError:
        return None
    gemerkt = _signiert_cache.get(schluessel)
    if gemerkt is not None:
        return gemerkt[0]
    ergebnis = _signiertes_paket_lesen(erk, sig, name, version)
    _signiert_cache.clear()
    _signiert_cache[schluessel] = (ergebnis,)
    return ergebnis


_signiert_cache: dict = {}
_agent_version_cache: dict = {}


def _agent_version_gemerkt() -> str:
    """agent_source_version(), gemerkt ueber die Aenderungszeit von agent.py."""
    try:
        stempel = AGENT_SRC.stat().st_mtime_ns
    except OSError:
        return agent_source_version()
    if _agent_version_cache.get("stempel") != stempel:
        _agent_version_cache.update(stempel=stempel, wert=agent_source_version())
    return _agent_version_cache["wert"]


def _signiertes_paket_lesen(erk: Path, sig: Path, name: str,
                            version: str) -> Optional[dict]:
    try:
        if erk.is_symlink() or sig.is_symlink() or not erk.is_file():
            return None
        if erk.stat().st_size > installpaket.MAX_BYTES:
            return None
        roh = erk.read_bytes()
        daten = installpaket.lies_erklaerung(roh)
        if daten["version"] != version or daten["datei"] != name:
            return None
        if release_sig.zwang():
            pub = release_sig._oeffentlich()
            if pub is None:
                return None
            installpaket.pruefe_signatur(roh, sig.read_text(encoding="ascii"), pub)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return daten


def paket_soll(wurzel: Optional[Path] = None,
               pkg_dir: Optional[Path] = None) -> Optional[dict]:
    """
    Was das aktuelle Paket mitbringen wuerde: Python-Fassung und Pins.

    Liegt ein signiertes Paket vor (Installationsweg), gilt dessen
    Erklaerung - sie beschreibt das MSI, das wirklich verteilt wird. Nur
    ohne sie wird wie bisher aus build_msi.py und requirements.txt
    abgeleitet. wurzel ist nur fuer die Pruefung da und schaltet die
    Erklaerung ab, solange pkg_dir nicht ausdruecklich gesetzt ist.

    None heisst "nicht feststellbar" - fehlende Datei, nicht auswertbarer
    Inhalt. Dann bleibt jeder Host unbekannt, statt dass eine Vermutung
    zur Abweichung wird.

    Zwischengespeichert ueber die Aenderungszeit beider Dateien: der
    Inhalt aendert sich nur mit einem Update, die Frage stellt sich aber
    bei jedem Abruf der Hostliste.

    """
    if wurzel is None or pkg_dir is not None:
        erklaerung = signiertes_paket(pkg_dir)
        if erklaerung:
            return {"python": erklaerung["python"],
                    "packages": dict(erklaerung["pakete"])}
    bm = (wurzel / "packaging" / "build_msi.py") if wurzel else BUILD_MSI_SRC
    req = (wurzel / "agent" / "requirements.txt") if wurzel else AGENT_REQ_SRC
    try:
        stempel = (bm.stat().st_mtime_ns, req.stat().st_mtime_ns)
    except OSError:
        return None
    schluessel = (str(bm), str(req))
    gemerkt = _paket_soll_cache.get(schluessel)
    if gemerkt and gemerkt[0] == stempel:
        return gemerkt[1]
    try:
        spec = importlib.util.spec_from_file_location("co37_build_msi", bm)
        modul = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(modul)
        pins = modul.lies_pins(req.read_text(encoding="utf-8"))
        soll = {
            "python": modul.PY_VERSION,
            "packages": {modul.normname(n): v for n, v in pins.items()},
        }
    except (Exception, SystemExit):  # noqa: BLE001
        # SystemExit ausdruecklich mit: build_msi.py ist ein
        # Kommandozeilenskript und meldet Fehler mit 'raise SystemExit',
        # unter anderem lies_pins() bei einer Zeile ohne feste Fassung.
        # Das ist kein Exception, kaeme also hier vorbei - und riss in
        # Starlette die ganze Hostliste mit. Eine schief geschriebene
        # Zeile in agent/requirements.txt soll den Paketbau laut
        # scheitern lassen, nicht den Hauptbildschirm.
        soll = None
    _paket_soll_cache[schluessel] = (stempel, soll)
    return soll


_paket_gebaut_cache: dict = {}


def paket_gebaut_aktuell(verzeichnis: Optional[Path] = None,
                         version: str = "") -> bool:
    """
    Gehoert die gebaute MSI zum laufenden Stand?

    Dieselbe Frage, die die Selbstpruefung unter "Windows-Paket" stellt,
    und dieselbe Antwort: der Dateiname traegt die Agent-Version. Stimmt
    sie, wurde das Paket aus diesem Quellstand gebaut.

    Gemerkt ueber die Aenderungszeiten von agent/agent.py und des
    Paketverzeichnisses - zwei stat()-Aufrufe statt agent.py ganz zu
    lesen. Das ist kein Feinschliff: agent_source_version() liest die
    Datei vollstaendig (rund 97 KB), und die Hostliste fragt je Host.
    Bei 300 Hosts und einem Abruf alle 15 Sekunden je offenem Browser
    waeren das rund 29 MB Dateilesen pro Abruf.

    Mit ausdruecklichen Argumenten (Pruefung) wird nicht gemerkt.
    """
    if verzeichnis is not None or version:
        pfad = verzeichnis or paketverzeichnis()
        want = version or agent_source_version()
        return _paket_passt(pfad, want)
    pfad = paketverzeichnis()
    try:
        stempel = (AGENT_SRC.stat().st_mtime_ns,
                   pfad.stat().st_mtime_ns if pfad.is_dir() else 0)
    except OSError:
        stempel = None
    gemerkt = _paket_gebaut_cache.get("stand")
    if stempel is not None and gemerkt and gemerkt[0] == stempel:
        return gemerkt[1]
    antwort = _paket_passt(pfad, _agent_version_gemerkt())
    if stempel is not None:
        _paket_gebaut_cache["stand"] = (stempel, antwort)
    return antwort


def _paket_passt(pfad: Path, want: str) -> bool:
    if not want or want == "unbekannt" or not pfad.is_dir():
        return False
    return any(p.name.endswith(".msi") and want in p.name
               for p in pfad.glob("co37-agent*"))


def bundled_abweichungen(ist: dict, soll: dict) -> list[dict]:
    """
    Beide Richtungen, wie in pruefe_vendorstand() im Paketbau.

    Fehlt etwas, ist der Host nicht nachgezogen; liegt etwas zusaetzlich
    da, gehoert es nicht zum Paket - der Fall, der ohne diese Richtung
    gar nicht auffiele.

    Strukturiert und NICHT als fertiger Satz: die Oberflaeche ist
    vollstaendig zweisprachig, und deutsche Prosa aus dem Backend stuende
    im englischen Dialog mitten im uebersetzten Text. Dasselbe Muster wie
    bei reboot_reasons - der Agent schickt 'kernel', rebootNote()
    uebersetzt es.

    art ist eines von: anders, fehlt, zusaetzlich, python.
    """
    eintraege = []
    for name in sorted(set(ist) | set(soll)):
        hat, will = ist.get(name), soll.get(name)
        if hat is None:
            art = "fehlt"
        elif will is None:
            art = "zusaetzlich"
        elif hat != will:
            art = "anders"
        else:
            continue
        eintraege.append({"art": art, "name": name, "ist": hat, "soll": will})
    return eintraege


def bundled_vergleich(host) -> tuple[str, list[str]]:
    """
    Zustand des gemeldeten Stands: gleich, abweichend oder unbekannt.

    unbekannt ist ausdruecklich NICHT abweichend. Ein Host, von dem man es
    nicht weiss, darf keinen Hinweis erzeugen - sonst stuende er bei jedem
    Linux-Agenten und jedem aelteren Windows-Agenten da, und ein Hinweis,
    der ueberall steht, wird nirgends gelesen.
    """
    if getattr(host, "os_type", None) != OSType.windows:
        return "unbekannt", []
    ist = host.bundled if isinstance(host.bundled, dict) else {}
    ist_pakete = ist.get("packages")
    if not isinstance(ist_pakete, dict) or not ist_pakete:
        return "unbekannt", []
    soll = paket_soll()
    if not soll or not paket_gebaut_aktuell():
        return "unbekannt", []
    eintraege = bundled_abweichungen(ist_pakete, soll.get("packages", {}))
    ist_python, soll_python = ist.get("python"), soll.get("python")
    if ist_python and soll_python and ist_python != soll_python:
        # Die Laufzeit zuerst: sie ist der Grund, aus dem es dieses Feld
        # ueberhaupt gibt.
        eintraege.insert(0, {"art": "python", "name": "python",
                             "ist": ist_python, "soll": soll_python})
    return ("abweichend" if eintraege else "gleich"), eintraege


def laufzeit_zustand(host) -> tuple[str, list[dict]]:
    """
    Der Laufzeitbefund des Hosts, fuer die Oberflaeche aufbereitet.

    Anders als bundled_vergleich() wird hier NICHT verglichen: der Host
    hat schon geurteilt, und dieses Urteil braucht keine
    Vergleichsgrundlage auf dem Server. Die Sperre aus bundled_vergleich()
    ("unbekannt, solange paket_soll() nichts hergibt") gehoert deshalb
    ausdruecklich NICHT hierher - sie wuerde den Befund auf jedem Server
    ohne frisch gebaute MSI verschlucken, und das sind genau die Server,
    auf denen etwas im Argen ist. Wer hier aus Symmetrie eine Sperre
    nachzieht, nimmt die Funktion zurueck.

    Eintraege strukturiert, nicht als Satz - die Oberflaeche uebersetzt.
    art ist eines von: fehlt, anders, mehr.
    """
    if getattr(host, "os_type", None) != OSType.windows:
        return "unbekannt", []
    bundled = host.bundled if isinstance(host.bundled, dict) else {}
    befund = bundled.get("laufzeit")
    if not isinstance(befund, dict) or befund.get("zustand") not in LAUFZEIT_ZUSTAENDE:
        return "unbekannt", []
    zustand = befund["zustand"]
    eintraege = []
    # Ein Prozess, der eine andere Laufzeit fuehrt als die auf der
    # Platte, ist nicht "unvollstaendig" - er ist ALT. Das sind zwei
    # verschiedene Handlungen: reparieren gegen neu starten. Der
    # dringendere Befund gewinnt, deshalb erst nach unvollstaendig.
    if zustand == "ok":
        laeuft = bundled.get("laeuft")
        platte = {"python": bundled.get("python"),
                  "packages": bundled.get("packages") or {}}
        if isinstance(laeuft, dict) and (
                laeuft.get("python") != platte["python"]
                or (laeuft.get("packages") or {}) != platte["packages"]):
            zustand = "prozess_alt"
            if laeuft.get("python") != platte["python"]:
                eintraege.append({"art": "prozess_python",
                                  "name": str(laeuft.get("python") or "?")})
            for name in sorted(set(laeuft.get("packages") or {})
                               | set(platte["packages"])):
                if (laeuft.get("packages") or {}).get(name) != \
                        platte["packages"].get(name):
                    eintraege.append({"art": "prozess_paket", "name": name})
            grund = bundled.get("neustart")
            if isinstance(grund, str) and grund in NEUSTART_GRUENDE \
                    and grund not in ("gleich", "ok", "warten"):
                # Warum der Agent sich NICHT selbst neu gestartet hat.
                # Ohne das stuende "Agent startet neu" auch dann, wenn
                # nichts mehr passiert.
                eintraege.append({"art": "neustart", "name": grund})
    if zustand == "unvollstaendig":
        eintraege = [{"art": "fehlt", "name": name}
                     for name in befund.get("fehlend", []) if isinstance(name, str)]
        eintraege += [{"art": "anders", "name": name}
                      for name in befund.get("abweichend", []) if isinstance(name, str)]
        mehr = befund.get("mehr") or 0
        if isinstance(mehr, int) and not isinstance(mehr, bool) and mehr > 0:
            # Die gekappten Treffer gehen nicht verloren, sie werden gezaehlt.
            eintraege.append({"art": "mehr", "name": str(mehr)})
    # Der Rueckfall auf den Zertifikatsspeicher des Systems gehoert in die
    # Einzelheiten, und zwar unabhaengig vom Zustand: er sagt, dass die
    # Meldung nur auf Umwegen hereinkam. Ein BEFUND ist er nicht - sonst
    # stuende in jeder Anlage mit eigener CA ein Dauerhinweis.
    if befund.get("rueckfall") is True:
        eintraege.append({"art": "rueckfall", "name": ""})
    return zustand, eintraege


# ----------------------------------------------------------------------
# Grenzen fuer die Meldungen des Agents an einen Auftrag
# ----------------------------------------------------------------------
# /agent/scan-result hat seit 0.37.10 Grenzen (F-34), /agent/job-log seit
# jeher 2 MiB je Auftrag (joblog.MAX_BYTES) - /agent/report und
# /agent/notice hatten gar keine: log, error und result gingen ungekuerzt
# in die Datenbank. Der Agent bestimmt alle drei frei, und wer einen Host
# uebernommen hat, bestimmt sie ebenfalls.
#
# Die Koerpergrenze aus F-56 deckelt das inzwischen bei 32 MiB je
# Anfrage. Das ist die Schranke gegen den Speicher, nicht gegen die
# Datenbank: 32 MiB je Auftragsmeldung, beliebig oft wiederholt, laesst
# die gemeinsame SQLite-Datei genauso volllaufen - und die trifft die
# ganze Anlage, nicht nur den meldenden Host. Genau die Ueberlegung, die
# bei F-34 zu Grenzen gefuehrt hat.
#
# Gekuerzt statt abgewiesen, wie beim Heartbeat: ein 422 auf eine
# Auftragsmeldung liesse den Auftrag fuer immer auf "laeuft" stehen.
#
# 256 KiB fuer den Text: das ausfuehrliche Protokoll laeuft ohnehin ueber
# /agent/job-log und wird dort bei 2 MiB gekappt; was hier ankommt, ist
# die Zusammenfassung am Ende.
BERICHT_TEXT_MAX = 256 * 1024
BERICHT_RESULT_MAX = 64 * 1024      # result ist ein paar Kennzahlen


def _bericht_text(wert: Optional[str]) -> Optional[str]:
    if wert is None:
        return None
    text = str(wert)
    if len(text) <= BERICHT_TEXT_MAX:
        return text
    return text[:BERICHT_TEXT_MAX] + "\n[gekuerzt]"


def _bericht_result(wert) -> dict:
    """
    Das Ergebnis-Wörterbuch auf ein vertretbares Mass bringen.

    Gemessen wird an der JSON-Darstellung, weil genau die in der Spalte
    landet. Ist sie zu gross, wird der Inhalt NICHT halbiert - ein halbes
    Woerterbuch waere schlimmer als keins, weil es aussieht wie ein
    ganzes. Stattdessen bleibt ein Vermerk stehen.
    """
    if not isinstance(wert, dict):
        return {}
    try:
        gross = len(json.dumps(wert)) > BERICHT_RESULT_MAX
    except (TypeError, ValueError):
        return {"gekuerzt": True, "grund": "nicht darstellbar"}
    if not gross:
        return wert
    return {"gekuerzt": True, "grund": "zu gross", "schluessel": len(wert)}


class AgentNotice(BaseModel):
    message: str
    result: dict = {}


class AgentJobReport(BaseModel):
    job_id: KennungFeld
    # Kennung dieser einen Meldung, vom Agenten vergeben. Er puffert sie
    # und reicht sie nach, wenn der Server gerade nicht erreichbar war -
    # dabei kann dieselbe Meldung zweimal ankommen, etwa wenn nur die
    # Antwort verloren ging. Daran erkennt der Server die Wiederholung
    # und loest die Nebenwirkungen kein zweites Mal aus: Syslog, der
    # Nachschlag-Zaehler und das Aufheben der Downtime haengen daran.
    #
    # Optional, damit ein aelterer Agent weiter melden kann; ohne
    # Kennung gibt es den Schutz eben nicht.
    report_id: Optional[str] = None
    state: JobState
    log: Optional[str] = None
    error: Optional[str] = None
    result: dict = {}
    reboot_required: Optional[bool] = None


# Wieviele Pakete ein Scan hoechstens melden darf (F-34 der Pruefung vom
# 2026-08-31).
#
# Die Liste war unbegrenzt, und anders als beim Heartbeat - der mit
# kurz() und FELD_MAX sorgfaeltige Schranken hat - griff hier keine
# einzige. Ein uebernommener Agent konnte damit die gemeinsame
# SQLite-Datei volllaufen lassen; die Wirkung traf die ganze Anlage, nicht
# nur seinen eigenen Host, und das ist die Grenze, um die es geht.
#
# 5000 ist reichlich: ein frisch aufgesetztes Debian meldet einige
# hundert, ein lange nicht gepflegter Windows-Server einige Dutzend.
SCAN_MAX_UPDATES = 5000


class AgentScanResult(BaseModel):
    job_id: Optional[KennungFeld] = None
    reboot_required: bool = False
    reboot_reasons: list = []
    updates: list[dict] = []


# ======================================================================
# Wartungsfenster
# ======================================================================


def in_maintenance_window(
    window: Optional[str], now: Optional[datetime] = None
) -> tuple[bool, str]:
    """
    Format: "SA,SO 02:00-05:00" oder "MO-FR 22:00-06:00" (ueber Mitternacht).
    Leer = jederzeit erlaubt.
    """
    if not window or not window.strip():
        return True, "Kein Fenster gesetzt"

    now = now or localnow()
    try:
        day_part, time_part = window.strip().split(None, 1)
        start_s, end_s = time_part.split("-")
        sh, sm = (int(x) for x in start_s.strip().split(":"))
        eh, em = (int(x) for x in end_s.strip().split(":"))
    except (ValueError, KeyError):
        return False, f"Wartungsfenster nicht lesbar: {window}"

    allowed = set()
    for token in day_part.upper().split(","):
        if "-" in token:
            a, b = token.split("-")
            if a not in DAYS or b not in DAYS:
                return False, f"Unbekannter Wochentag in {window}"
            i, j = DAYS[a], DAYS[b]
            allowed.update(
                range(i, j + 1) if i <= j
                else list(range(i, 7)) + list(range(0, j + 1))
            )
        else:
            if token not in DAYS:
                return False, f"Unbekannter Wochentag: {token}"
            allowed.add(DAYS[token])

    start_min, end_min = sh * 60 + sm, eh * 60 + em
    now_min = now.hour * 60 + now.minute

    if start_min <= end_min:
        if now.weekday() in allowed and start_min <= now_min < end_min:
            return True, "Im Wartungsfenster"
    else:
        if now.weekday() in allowed and now_min >= start_min:
            return True, "Im Wartungsfenster"
        if (now.weekday() - 1) % 7 in allowed and now_min < end_min:
            return True, "Im Wartungsfenster"

    return False, f"Ausserhalb des Wartungsfensters ({window})"


def next_patch_run(host: Host, now: Optional[datetime] = None) -> Optional[datetime]:
    """Naechster geplanter Patch-Zeitpunkt, oder None wenn nicht eingeplant."""
    if not host.patch_enabled or not host.patch_days or not host.patch_time:
        return None
    try:
        hh, mm = (int(x) for x in host.patch_time.split(":"))
    except ValueError:
        return None
    wanted = {DAYS[d] for d in host.patch_days if d in DAYS}
    if not wanted:
        return None

    # Termine sind Ortszeit. Zurueckgegeben wird UTC, damit die Oberflaeche
    # sie wie alle anderen Zeitstempel behandeln kann.
    now = now or localnow()
    for offset in range(8):
        day = now + timedelta(days=offset)
        if day.weekday() not in wanted:
            continue
        cand = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now:
            return cand.astimezone(UTC)
    return None


# Hoechstzahl der Nachschlaege, die eine Patch-Kette ueber Neustarts hinweg
# erzeugen darf. Windows braucht kumulativ selten mehr als zwei Runden.
# Die Schranke verhindert, dass ein Update, das sich nicht installieren
# laesst, aber weiter als verfuegbar gemeldet wird, endlos Neustarts
# ausloest.
PATCH_MAX_FOLLOWUPS = 3


# In diesem Takt wird das Lebenszeichen eines laufenden Auftrags
# fortgeschrieben - nicht bei jeder Meldung des Agenten. Siehe
# agent_job_log().
JOB_PROGRESS_TAKT = timedelta(minutes=1)

# ======================================================================
# Agent-API
# ======================================================================
@app.post("/api/v1/agent/enroll")
def agent_enroll(
    payload: AgentEnroll, request: Request, session: Session = Depends(get_session)
):
    """
    Freie Anmeldung. Der Agent erhaelt ein Dauertoken, bekommt aber erst
    Auftraege, wenn der Host im Dashboard freigegeben wurde.

    Bewusst ohne Enrollment-Token: das System ist fuer den Betrieb im
    lokalen Netz gedacht. Der Schutz liegt allein in der Freigabe.

    Begrenzt ist dagegen die Menge - siehe "Drosselung der
    Agent-Anmeldung" weiter oben.
    """
    quelle = client_ip(request)
    warte = enroll_retry_after(quelle)
    if warte:
        raise HTTPException(
            429,
            "Zu viele Anmeldungen von dieser Adresse. Bitte spaeter erneut "
            "versuchen.",
            headers={"Retry-After": str(warte)},
        )

    hostname = check_hostname(payload.hostname)
    existing = hostname_belegt(session, hostname)
    if existing and existing.agent_token_hash:
        raise HTTPException(
            409,
            # Der mildere der beiden Wege gehoert in die Meldung. Bis
            # 0.37.29 stand hier "den Host zuerst im Dashboard
            # entfernen" - das verwirft Zeitplan, Checkmk-Verknuepfung
            # und Verlauf, obwohl "Token zurueckziehen" an der Hostzeile
            # dasselbe Ziel erreicht und all das behaelt. Am 2026-09-09
            # auf LEAP gesehen: der Agent gibt diese Zeile woertlich
            # ins Journal, und wer sie liest, tut was dort steht.
            f"'{hostname}' ist bereits angemeldet. Fuer eine "
            f"Neuanmeldung im Dashboard das Token dieses Hosts "
            f"zurueckziehen - Zeitplan, Checkmk-Verknuepfung und "
            f"Verlauf bleiben dabei erhalten.",
        )

    if existing:
        # Das Token wurde im Dashboard zurueckgezogen - der Host meldet
        # sich neu an und behaelt dabei Zeitplan, Checkmk-Verknuepfung und
        # seinen Verlauf. Ein Loeschen und Neuanlegen wuerde all das
        # verwerfen.
        #
        # Die Freigabe wird zurueckgesetzt: waehrend das Token
        # zurueckgezogen ist, kann sich jedes Geraet im Netz unter diesem
        # Namen melden. Wer es tatsaechlich war, entscheidet ein Mensch.
        token = secrets.token_urlsafe(32)
        existing.agent_token_hash = hash_token(token)
        existing.approval_state = ApprovalState.pending
        existing.os_type = payload.os_type
        existing.os_version = kurz(payload.os_version, FELD_MAX)
        existing.ip_address = kurz(payload.ip_address, IP_MAX)
        existing.agent_version = kurz(payload.agent_version, VERSION_MAX)
        existing.enrolled_at = utcnow()
        existing.enrolled_from_ip = quelle
        existing.last_seen = None
        session.add(existing)
        audit(session, f"agent:{hostname}", "agent.reenroll",
              "nach zurueckgezogenem Token", request)
        session.commit()
        note_enroll(quelle)
        # Gleiche Form wie bei der Erstanmeldung - der Agent wertet nur
        # agent_token aus, aber abweichende Antworten auf denselben
        # Endpunkt sind eine Falle fuer spaeter.
        return {
            "agent_token": token,
            "approval_state": "pending",
            "message": "Neu angemeldet. Wartet auf Freigabe im Dashboard.",
        }

    # Die Obergrenze gilt nur fuer NEUE Zeilen. Die Neuanmeldung oben
    # betrifft einen Host, den es schon gibt - sie legt nichts an, und sie
    # abzuweisen wuerde einen bekannten Host aussperren, weil andere
    # warten.
    if pending_count(session) >= PENDING_MAX:
        raise HTTPException(
            429,
            f"Es warten bereits {PENDING_MAX} Hosts auf Freigabe. Erst im "
            f"Dashboard freigeben oder entfernen, dann meldet sich dieser "
            f"Host beim naechsten Versuch an.",
        )

    token = secrets.token_urlsafe(32)
    # Neuer Host ans Ende. Mit dem Vorgabewert 0 stuende er sonst vor
    # allen bereits einsortierten.
    last = session.exec(
        select(Host.sort_order).order_by(Host.sort_order.desc()).limit(1)
    ).first()
    host = Host(
        sort_order=(last or 0) + 1,
        hostname=hostname,
        agent_token_hash=hash_token(token),
        os_type=payload.os_type,
        os_version=kurz(payload.os_version, FELD_MAX),
        ip_address=kurz(payload.ip_address, IP_MAX),
        agent_version=kurz(payload.agent_version, VERSION_MAX),
        approval_state=ApprovalState.pending,
        enrolled_at=utcnow(),
        # Dieselbe Ermittlung wie in der Neuanmeldung oben und wie im
        # Pruefprotokoll (F-10). Vorher stand hier die Adresse der
        # Verbindung: hinter einem Reverse Proxy war das immer die des
        # Proxys, und im Dashboard sah dann jeder Host so aus, als kaeme er
        # vom selben Rechner.
        enrolled_from_ip=quelle,
    )
    session.add(host)
    try:
        session.commit()
    except IntegrityError:
        # Zwei Anmeldungen desselben Namens zur selben Zeit. Die Pruefung
        # oben sah beide Male nichts, der eindeutige Index (Schemaversion
        # 19) laesst nur eine durch. Dieselbe Antwort geben wie die
        # Pruefung oben - ein 500 waere hier nur die Innensicht.
        session.rollback()
        raise HTTPException(
            409,
            # Der mildere der beiden Wege gehoert in die Meldung. Bis
            # 0.37.29 stand hier "den Host zuerst im Dashboard
            # entfernen" - das verwirft Zeitplan, Checkmk-Verknuepfung
            # und Verlauf, obwohl "Token zurueckziehen" an der Hostzeile
            # dasselbe Ziel erreicht und all das behaelt. Am 2026-09-09
            # auf LEAP gesehen: der Agent gibt diese Zeile woertlich
            # ins Journal, und wer sie liest, tut was dort steht.
            f"'{hostname}' ist bereits angemeldet. Fuer eine "
            f"Neuanmeldung im Dashboard das Token dieses Hosts "
            f"zurueckziehen - Zeitplan, Checkmk-Verknuepfung und "
            f"Verlauf bleiben dabei erhalten.",
        )
    note_enroll(quelle)

    return {
        "agent_token": token,
        "approval_state": "pending",
        "message": "Angemeldet. Wartet auf Freigabe im Dashboard.",
    }


@app.post("/api/v1/agent/heartbeat")
def agent_heartbeat(
    payload: AgentHeartbeat,
    request: Request,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    host = host_by_token(x_agent_token, session)

    # Fuer die Bereitschaftsanzeige: welche Agents sprechen schon
    # verschluesselt? Wer beim Umschalten noch auf HTTP steht, faellt
    # sofort aus - und still, weil der Agent den Fehler nur in seine
    # eigene Protokolldatei schreibt.
    host.last_seen_secure = request_is_https(request)

    # Der gemeldete Stand der Agent-Laufzeit. Zwei Dinge daran:
    #
    # Nur bei Aenderung schreiben. Der Inhalt bleibt wochenlang gleich -
    # bei jedem Heartbeat eine Schreiboperation anzustossen waere ein
    # Schreibvorgang je Host und Minute fuer nichts.
    #
    # Und ein leeres Ergebnis schreibt NICHTS. Ein aelterer Agent sendet
    # das Feld nicht, der Linux-Agent auch nicht; wuerde das den schon
    # gemeldeten Stand loeschen, wechselte ein Host bei jedem Wechsel der
    # Agent-Fassung zwischen bekannt und unbekannt.
    gemeldet = bundled_sauber(payload.bundled)
    if gemeldet and gemeldet != host.bundled:
        host.bundled = gemeldet

    # Auch hier pruefen: der Heartbeat darf den Namen aendern, und ohne
    # diese Zeile liesse sich die Pruefung bei der Anmeldung umgehen -
    # erst sauber anmelden, dann im naechsten Heartbeat umbenennen.
    # F-23: der Heartbeat darf umbenennen, aber nicht auf einen Namen, den
    # es schon gibt.
    #
    # enroll() weist einen belegten Namen mit 409 ab; hier wurde bis 0.37.7
    # nur das FORMAT geprueft. Ein beliebiges Geraet im Netz konnte sich
    # also als 'tmp-1' anmelden (die Route ist absichtlich offen) und sich
    # im naechsten Heartbeat in 'dc01' umbenennen - samt frei gesetztem
    # os_type, os_version, ip_address und agent_version. In der
    # Freigabeliste standen dann zwei nicht unterscheidbare 'dc01', und die
    # Freigabe durch einen Menschen - nach F-08 der GESAMTE Schutz der
    # offenen Anmelderoute - wurde zur Muenzwurf-Frage.
    #
    # Seit 0.37.10 vergleicht hostname_belegt() ohne Ruecksicht auf Gross-
    # und Kleinschreibung (F-33) - 'DC01' neben 'dc01' war bis dahin
    # erlaubt und in der Liste genauso wenig zu unterscheiden.
    neuer_name = check_hostname(payload.hostname)
    if neuer_name != host.hostname:
        belegt = hostname_belegt(session, neuer_name, ausser_id=host.id)
        if belegt:
            # Kein 4xx: ein Heartbeat, der scheitert, nimmt den Host aus dem
            # Betrieb. Der alte Name bleibt einfach stehen, und im Protokoll
            # steht, warum.
            audit(session, f"agent:{host.hostname}", "host.rename.denied",
                  f"nach {kurz(neuer_name, FELD_MAX)} - Name ist vergeben",
                  request)
        else:
            # Der eindeutige Index (Schemaversion 19) kann hier zuschlagen,
            # wenn zwei Agenten gleichzeitig auf denselben Namen wechseln -
            # die Pruefung oben und das Schreiben sind nicht dasselbe
            # Ereignis. Ohne Sicherungspunkt kaeme der Fehler erst beim
            # commit() weit unten an und der ganze Heartbeat endete in
            # einem 500.
            #
            # Mit begin_nested() faellt nur die Umbenennung zurueck. Der
            # Host behaelt seinen alten Namen, der Heartbeat laeuft
            # normal weiter, und im Protokoll steht der Grund - genau wie
            # im Fall oben, nur dass der Name erst im Rennen belegt wurde.
            alt = host.hostname
            try:
                with session.begin_nested():
                    host.hostname = neuer_name
                    session.flush()
            except IntegrityError:
                host.hostname = alt
                audit(session, f"agent:{alt}", "host.rename.denied",
                      f"nach {kurz(neuer_name, FELD_MAX)} - Name wurde "
                      f"zeitgleich vergeben", request)
            else:
                audit(session, f"agent:{alt}", "host.rename",
                      f"nach {neuer_name}", request)
    host.os_type = payload.os_type
    host.os_version = kurz(payload.os_version, FELD_MAX)
    host.ip_address = kurz(payload.ip_address, IP_MAX)
    host.agent_version = kurz(payload.agent_version, VERSION_MAX)
    host.reboot_required = payload.reboot_required
    host.reboot_reasons = kurze_gruende(payload.reboot_reasons)
    host.status = HostStatus.online
    host.last_seen = utcnow()

    # Faehigkeit zum Kernel-Aufraeumen. Fehlt das Feld (aelterer Agent),
    # bleibt der gespeicherte Wert stehen - ein Agent, der nichts meldet,
    # widerruft nichts. Die Vorgabe gilt nur, solange der Schalter nie
    # gesetzt wurde (None): ein Host, den jemand bewusst ausgeschaltet
    # hat, wird beim Wiederkehren der Faehigkeit nicht wieder eingeschaltet.
    if payload.kernel_aufraeumen_moeglich is not None:
        host.kernel_aufraeumen_moeglich = payload.kernel_aufraeumen_moeglich
        if payload.kernel_aufraeumen_moeglich and host.kernel_aufraeumen is None:
            host.kernel_aufraeumen = (
                _setting(session, "kernel_aufraeumen_vorgabe", "false") == "true")
    session.add(host)

    if host.approval_state == ApprovalState.approved:
        try:
            advance_agent_rollout(session)
        except Exception:  # noqa: BLE001
            pass
        try:
            _install_roll_weiter(session, host)
        except Exception:  # noqa: BLE001
            pass

    if host.approval_state != ApprovalState.approved:
        session.commit()
        return {
            "poll_interval": 300,
            "jobs": [],
            "approval_state": host.approval_state.value,
            "agent_version": agent_source_version(),
        }

    # Faellige Patch-Auftraege anlegen: Nachschlag, eigener Zeitplan,
    # Bereichsplan. Die Regeln dazu stehen in scheduling.py - die Route
    # entscheidet nichts davon selbst.
    scheduling.patch_auftraege_planen(session, host, payload)

    now = utcnow()

    # Auftraege aufraeumen, BEVOR etwas ausgeliefert wird: verfallene
    # wartende und laufende ohne Abschluss. Die Reihenfolge ist der
    # Punkt - ein verfallener Auftrag darf nicht noch einmal hinausgehen.
    scheduling.auftraege_aufraeumen(session, host, payload, now)

    # Hat der Host neu gestartet, einmal scannen lassen.
    #
    # NACH dem Aufraeumen: dort werden Auftraege verworfen, die den
    # Neustart nicht ueberlebt haben, und der neue Scan soll nicht in
    # dieselbe Schleife geraten.
    #
    # VOR dem Ausliefern: so geht der Scan in derselben Antwort mit
    # hinaus und nicht erst beim naechsten Heartbeat.
    scheduling.scan_nach_neustart(
        session, host, scheduling.boot_zeit(payload, now))

    # Waehrend eines angestossenen Neustarts nichts ausliefern. Der Agent
    # lehnt Auftraege in diesem Zustand ohnehin ab - wuerden sie trotzdem
    # zugestellt, liefe der Zaehler MAX_JOB_DELIVERIES hoch und der Auftrag
    # waere nach zwei Runden verworfen, obwohl ihn nie jemand begonnen hat.
    if payload.reboot_pending:
        session.commit()
        return {
            "poll_interval": int(os.getenv("CO37_POLL_INTERVAL", "15")),
            "jobs": [],
            "approval_state": host.approval_state.value,
            "agent_version": agent_source_version(),
        }

    # Geplante Auftraege erst herausgeben, wenn der Zeitpunkt erreicht ist
    jobs = session.exec(
        select(Job)
        .where(
            Job.host_id == host.id,
            Job.state == JobState.pending,
            or_(Job.scheduled_at == None, Job.scheduled_at <= now),  # noqa: E711
            or_(Job.last_delivered_at == None,                       # noqa: E711
                Job.last_delivered_at <= now - REDELIVER_AFTER),
        )
        .order_by(Job.created_at)
    ).all()

    out = []
    for job in jobs:
        # Nicht mehr sofort auf running setzen. Startet der Agent zwischen
        # Abholen und Ausfuehren neu - beim Selfupdate der Normalfall -,
        # blieb der Auftrag sonst als Leiche auf running stehen, bis die
        # Hoechstlaufzeit ihn verwarf. Bei einem Patch-Auftrag blockiert
        # das jeden weiteren Auftrag desselben Typs.
        if job.delivered >= MAX_JOB_DELIVERIES:
            job.state = JobState.cancelled
            job.finished_at = now
            job.error = (
                f"Abgebrochen: {job.delivered} mal an den Agent ausgeliefert, "
                f"ohne dass er ihn begonnen hat."
            )
            session.add(job)
            continue

        job.delivered += 1
        job.last_delivered_at = now
        session.add(job)
        # Eine KOPIE: der Schalter gilt zum Zeitpunkt der Auslieferung und
        # darf nicht in job.params landen, sonst bliebe der Wert von damals
        # bei einer Wiederzustellung stehen.
        params = dict(job.params or {})
        if job.job_type == JobType.patch:
            params["kernel_aufraeumen"] = bool(
                host.kernel_aufraeumen and host.kernel_aufraeumen_moeglich)
        out.append({"id": job.id, "type": job.job_type.value, "params": params})

    # Solange Auftraege anstehen, haeufiger nachfragen. Ein Auftrag zieht
    # meist weitere nach (Patch -> Nachlauf-Scan -> Neustart).
    base = int(os.getenv("CO37_POLL_INTERVAL", "15"))
    busy = int(os.getenv("CO37_POLL_BUSY", "5"))

    session.commit()
    return {
        "poll_interval": busy if out else base,
        "jobs": out,
        "approval_state": "approved",
        "agent_version": agent_source_version(),
        # Darf der Agent sich selbst neu starten, wenn seine Laufzeit
        # ausgetauscht wurde? Reist hier mit, damit der Schalter zentral
        # bleibt und kein Host dafuer angefasst werden muss.
        "agent_laufzeit_neustart":
            _setting(session, "agent_laufzeit_neustart", "true") == "true",
    }


@app.post("/api/v1/agent/scan-result")
def agent_scan_result(
    payload: AgentScanResult,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    host = require_approved(host_by_token(x_agent_token, session))

    for row in session.exec(
        select(UpdatePackage).where(UpdatePackage.host_id == host.id)
    ).all():
        session.delete(row)

    security = 0
    will_need_reboot = False

    # Kuerzen statt abweisen, wie beim Heartbeat: ein 422 liesse den
    # Auftrag scheitern, und der Scan waere fuer diesen Host dauerhaft
    # kaputt, sobald einmal zu viel gemeldet wird. updates_available
    # zaehlt danach das Gekuerzte - sonst zeigte die Uebersicht eine Zahl,
    # zu der die Liste darunter nicht passt.
    gemeldet = payload.updates[:SCAN_MAX_UPDATES]

    for upd in gemeldet:
        pkg = UpdatePackage(
            host_id=host.id,
            package_id=str(upd.get("id", ""))[:255],
            title=str(upd.get("title", ""))[:500],
            # Bis 0.37.9 ungekuerzt und ungeprueft uebernommen (F-34).
            current_version=kurz(upd.get("current_version"),
                                 PKG_VERSION_MAX) or None,
            new_version=kurz(upd.get("new_version"),
                             PKG_VERSION_MAX) or None,
            is_security=bool(upd.get("is_security", False)),
            requires_reboot=bool(upd.get("requires_reboot", False)),
            size_bytes=_groesse(upd.get("size_bytes")),
        )
        security += int(pkg.is_security)
        will_need_reboot = will_need_reboot or pkg.requires_reboot
        session.add(pkg)

    host.updates_available = len(gemeldet)
    host.security_updates = security
    host.reboot_required = payload.reboot_required
    host.reboot_reasons = kurze_gruende(payload.reboot_reasons)
    # Aus den gemeldeten Paketen abgeleitet, nicht als eigenes Feld
    # uebertragen: so gibt es nur eine Quelle. Verschwindet ein
    # Kernel-Update aus der Liste, faellt die Vorschau von selbst weg -
    # ein separat uebertragener Wert koennte hier stehenbleiben.
    host.updates_require_reboot = will_need_reboot
    host.last_scan = utcnow()
    # Ein Ergebnis liegt vor: eine fruehere Fehlmeldung ist erledigt.
    host.pruefung_fehlgeschlagen = False
    session.add(host)
    session.commit()
    # 'truncated' sagt dem Agenten, dass nicht alles angekommen ist -
    # sonst sieht er nur eine Zahl, die nicht zu seiner passt.
    return {"ok": True, "stored": len(gemeldet),
            "truncated": len(payload.updates) > len(gemeldet)}


class AgentJobLog(BaseModel):
    job_id: KennungFeld
    text: str
    # Kurzer Fortschrittstext fuer die Uebersicht, z.B. "Installiere 3 von 12"
    progress: Optional[str] = None


@app.post("/api/v1/agent/job-log")
def agent_job_log(
    payload: AgentJobLog,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    """
    Nimmt laufende Ausgabe eines Auftrags an. Der Agent schickt alle ein bis
    zwei Sekunden die neu angefallenen Zeilen.
    """
    host = require_approved(host_by_token(x_agent_token, session))
    job = session.get(Job, payload.job_id)
    if not job or job.host_id != host.id:
        raise HTTPException(404, "Auftrag nicht gefunden")

    # Erste Rueckmeldung des Agenten: jetzt laeuft der Auftrag wirklich.
    # Vorher stand er nur als ausgeliefert vermerkt.
    if job.state == JobState.pending:
        job.state = JobState.running
        job.started_at = utcnow()
        session.add(job)
        session.commit()

    res = joblog.append(payload.job_id, payload.text)

    # Lebenszeichen zu diesem Auftrag. Daran erkennt der Heartbeat einen
    # Auftrag, den der Agent nicht mehr ausfuehrt, obwohl der Host meldet.
    #
    # Bewusst grob: der Agent meldet sich alle ein bis zwei Sekunden, und
    # jeder Schreibvorgang waere ein eigener commit auf die gemeinsame
    # SQLite-Datei - bei mehreren gleichzeitigen Patchlaeufen dauernd.
    # Gegen eine Schranke von 30 Minuten genuegt ein Takt von einer
    # Minute bei weitem.
    jetzt = utcnow()
    geaendert = False
    if (job.last_progress_at is None
            or jetzt - job.last_progress_at >= JOB_PROGRESS_TAKT):
        job.last_progress_at = jetzt
        geaendert = True

    # Ist die Obergrenze erreicht, stellt der Agent das Senden fuer diesen
    # Auftrag GANZ ein (LogSink.stopped) - auch den Fortschritt. Das
    # Lebenszeichen friert damit ein, obwohl der Lauf weitergeht. Der
    # Vermerk nimmt solche Auftraege von der Stilleregel aus; fuer sie
    # bleibt die Hoechstlaufzeit die einzige Schranke.
    params = dict(job.params or {})
    params_neu = False
    if res["truncated"] and not params.get("log_truncated"):
        params["log_truncated"] = True
        params_neu = True
    if payload.progress:
        params["progress"] = payload.progress[:200]
        params_neu = True
    if params_neu:
        job.params = params
        geaendert = True

    if geaendert:
        session.add(job)
        session.commit()

    # Bei erreichter Obergrenze hoert der Agent auf zu senden
    return {"ok": True, "truncated": res["truncated"]}


@app.post("/api/v1/agent/pre-reboot")
async def agent_pre_reboot(
    job_id: KennungAbfrage,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    """
    Freigabestelle fuer Neustarts.

    Der Agent hat selbst festgestellt, DASS ein Neustart aussteht. Hier wird
    entschieden, OB er jetzt erfolgen darf, und erst bei Freigabe wird die
    Checkmk-Downtime gesetzt - auf allen verknuepften Hosts.
    """
    host = require_approved(host_by_token(x_agent_token, session))
    job = session.get(Job, job_id)
    if not job or job.host_id != host.id:
        raise HTTPException(404, "Job nicht gefunden")

    # Kam der Patch-Lauf aus dem Zeitplan eines Bereichs, gilt fuer die
    # Downtime dessen Checkmk-Verknuepfung statt der des Hosts - deshalb
    # hat der Bereich seine eigene. Area und Host tragen dieselben
    # Feldnamen (checkmk_hosts, checkmk_downtime_all), has_downtime_target()
    # und downtime_targets() lesen nur diese, unabhaengig vom Typ.
    #
    # Hat der Bereich kein Ziel, springt beim Bereichslauf der Host selbst
    # ein - sonst liefe ein Neustart ohne Downtime, obwohl eine Verknuepfung
    # da ist. Ein Nachschlag aus einer Kette, die ein Bereichslauf eroeffnet
    # hat, traegt dessen source_area_id (scheduling.patch_auftraege_planen).
    dt_source = host
    ersatz = None
    area_id = job.params.get("source_area_id")
    if area_id:
        area = session.get(Area, area_id)
        if area:
            dt_source = area
            ersatz = host
    if (ersatz is not None and not has_downtime_target(dt_source)
            and has_downtime_target(ersatz)):
        dt_source = ersatz

    def deny(reason: str):
        job.log = (job.log or "") + f"\nNeustart nicht freigegeben: {reason}"
        session.add(job)
        session.commit()
        return {"approved": False, "downtime_set": False, "reason": reason}

    # Manuell ausgeloester Neustart umgeht Richtlinie und Fenster,
    # nicht aber die Downtime.
    manual = bool(job.params.get("manual", False))

    if not manual:
        if not job.params.get("reboot_if_needed", host.auto_reboot):
            return deny("Eigenstaendiger Neustart fuer diesen Host nicht freigegeben")
        ok, reason = in_maintenance_window(host.maintenance_window)
        if not ok:
            return deny(reason)

    if job.params.get("skip_downtime"):
        job.log = (job.log or "") + "\nNeustart ohne Downtime (so geplant)"
        session.add(job)
        session.commit()
        return {"approved": True, "downtime_set": False,
                "reason": "Downtime wurde bewusst uebersprungen"}

    minutes = int(job.params.get("downtime_minutes", host.downtime_minutes))
    cmk = get_checkmk(session)

    # Neustart nach Richtlinie (Patch aus dem Zeitplan von Host oder
    # Bereich, Nachschlag, "Jetzt patchen"): gibt es kein Checkmk oder kein
    # Ziel fuer die Downtime, wird ohne Downtime neu gestartet. Sonst
    # startete ein Host ohne Checkmk nach einem Patch nie neu - und Hosts
    # einer Testumgebung stehen oft gar nicht in Checkmk. Neustarts von
    # Hand ('manual') bleiben aussen vor: dort entscheidet der Haken im
    # Dialog. 'manual' setzt nur das Backend (ERLAUBTE_PARAMS), ein
    # Aufrufer kommt hier also nicht hinein.
    # Ist ein Ziel verknuepft, gilt weiter: scheitert die Downtime,
    # unterbleibt der Neustart.
    #
    # "Nicht angebunden" heisst: nicht eingerichtet. Ist Checkmk
    # eingerichtet, der Zugang aber unlesbar (Schluessel gewechselt,
    # Klartext-Rest), liefert get_checkmk() ebenfalls None - dann wird
    # nicht still ohne Downtime neu gestartet, sondern abgelehnt.
    if not manual and cmk is None and checkmk_eingerichtet(session):
        return deny("Checkmk eingerichtet, Zugang nicht nutzbar - "
                    "Neustart unterbunden")
    if not manual and (cmk is None or not has_downtime_target(dt_source)):
        grund = ("kein Checkmk angebunden" if cmk is None
                 else "keine Checkmk-Verknuepfung")
        job.log = (job.log or "") + f"\nNeustart ohne Downtime ({grund})"
        session.add(job)
        session.commit()
        return {"approved": True, "downtime_set": False,
                "reason": f"Neustart nach Richtlinie: {grund}"}

    if not has_downtime_target(dt_source):
        if not job.params.get("allow_without_downtime", False):
            return deny("Keine Checkmk-Hosts verknuepft - Neustart unterbunden")
        job.log = (job.log or "") + "\nNeustart ohne Downtime (ausdruecklich erlaubt)"
        session.add(job)
        session.commit()
        return {"approved": True, "downtime_set": False,
                "reason": "Keine Checkmk-Verknuepfung"}

    if not cmk:
        if not job.params.get("allow_without_downtime", False):
            return deny("Checkmk nicht konfiguriert - Neustart unterbunden")
        return {"approved": True, "downtime_set": False,
                "reason": "Checkmk nicht konfiguriert"}

    # Die Auflistung kann scheitern - dann steht keine Zielliste fest und
    # es wird nicht neu gestartet. Ohne diesen Zweig endet der Aufruf in
    # einem 500, und der Agent bekaeme gar keine Antwort.
    try:
        targets = await downtime_targets(dt_source, cmk)
    except CheckmkError as exc:
        if not job.params.get("allow_without_downtime", False):
            return deny(f"Checkmk-Hosts nicht abrufbar - Neustart unterbunden: {exc}")
        return {"approved": True, "downtime_set": False,
                "reason": "Checkmk-Hosts nicht abrufbar"}

    if not targets:
        if not job.params.get("allow_without_downtime", False):
            return deny("Kein Checkmk-Host ermittelt - Neustart unterbunden")
        return {"approved": True, "downtime_set": False,
                "reason": "Kein Checkmk-Host ermittelt"}

    res = await cmk.set_downtime_multi(
        targets, minutes=minutes,
        comment=f"CO-37: Neustart {host.hostname} (Job {job.id})",
    )

    # Schlaegt eine Downtime fehl, wird nicht neu gestartet - sonst schlaegt
    # das Monitoring beim Kunden Alarm.
    if res["failed"] and not job.params.get("allow_partial_downtime", False):
        return deny(f"Downtime fehlgeschlagen fuer: {', '.join(res['failed'])}")

    job.downtime_ref = ",".join(res["ok"])
    # Bei gesetztem Flag koennen das hunderte Namen sein - die wuerden das
    # Auftragsprotokoll unlesbar machen.
    if len(res["ok"]) > 8:
        names_text = f"{', '.join(res['ok'][:8])} und {len(res['ok']) - 8} weitere"
    else:
        names_text = ", ".join(res["ok"])
    job.log = (job.log or "") + (
        f"\n[{localnow():%H:%M:%S}] Downtime gesetzt ({minutes} min) auf: "
        f"{names_text} - Neustart freigegeben"
    )
    session.add(job)
    session.commit()
    return {"approved": True, "downtime_set": True,
            "minutes": minutes, "hosts": res["ok"]}


@app.post("/api/v1/agent/report")
async def agent_report(
    payload: AgentJobReport,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    host = require_approved(host_by_token(x_agent_token, session))
    job = session.get(Job, payload.job_id)
    if not job or job.host_id != host.id:
        raise HTTPException(404, "Job nicht gefunden")

    bericht_id = (payload.report_id or "")[:64]
    vermerk = dict(job.params or {})

    # Dieselbe Meldung ein zweites Mal: quittieren und sonst nichts. Der
    # Agent loescht seine gepufferte Datei erst nach einer Antwort - geht
    # nur die Antwort verloren, schickt er sie beim naechsten Durchlauf
    # erneut. Ohne diese Stelle liefe darauf alles noch einmal: ein
    # zweiter Syslog-Eintrag, eine zweite aufgehobene Downtime und vor
    # allem ein neu gefuellter Nachschlag-Zaehler, der die Patchkette von
    # vorn beginnen laesst.
    if bericht_id and vermerk.get("last_report_id") == bericht_id:
        return {"ok": True, "duplicate": True}

    # Ein Endzustand, den der AGENT gemeldet hat, steht. Eine spaete
    # Meldung darf ihn nicht umschreiben - sie kann nur aelter sein als
    # das, was schon dasteht.
    #
    # Hat dagegen der Server den Auftrag aufgegeben (job_vom_server_-
    # abbrechen), ist die nachgereichte Meldung die bessere Auskunft:
    # sie kommt von dem, der den Auftrag wirklich ausgefuehrt hat. Genau
    # dieser Fall trat am 2026-10-21 auf einem verwalteten Host auf - der
    # Patchlauf war erfolgreich, der Server haette ihn als abgebrochen
    # stehenlassen.
    if (job.state in (JobState.done, JobState.failed, JobState.cancelled)
            and not vermerk.get("server_cancelled")):
        return {"ok": True, "ignored": "bereits abgeschlossen"}

    # Auch hier den Startzeitpunkt nachtragen. Gesetzt wird er sonst nur
    # bei der ersten Protokollzeile - meldet ein Auftrag ohne Ausgabe, ist
    # started_at leer, und beide Aufraeumwege uebergehen ihn, weil sie
    # 'started_at != NULL' voraussetzen. Ein solcher Auftrag bliebe fuer
    # immer auf running stehen.
    if payload.state == JobState.running and job.started_at is None:
        job.started_at = utcnow()

    # Der Vermerk ueber den Serverabbruch hat seinen Zweck erfuellt,
    # sobald die Meldung da ist; die Kennung tritt an seine Stelle.
    vermerk.pop("server_cancelled", None)
    if bericht_id:
        vermerk["last_report_id"] = bericht_id
    job.params = vermerk

    job.state = payload.state
    job.log = _bericht_text(payload.log)
    job.error = _bericht_text(payload.error)
    job.result = _bericht_result(payload.result)
    if payload.state in (JobState.done, JobState.failed, JobState.cancelled):
        job.finished_at = utcnow()
    session.add(job)

    # An die zentrale Protokollierung (OPS.1.1.7.A15 nennt "Ausfall sowie
    # Nichterreichbarkeit von zu verwaltenden Systemen" ausdruecklich).
    #
    # Auftragsereignisse laufen NICHT ueber audit(): das Pruefprotokoll
    # haelt fest, was ein Mensch veranlasst hat, nicht was eine Maschine
    # gemeldet hat. Wuerde jeder Auftragsabschluss dort landen, saehe man
    # vor lauter Betrieb die Rechteaenderungen nicht mehr. Der Logserver
    # will beides - deshalb hier ein eigener Weg.
    if payload.state in (JobState.done, JobState.failed, JobState.cancelled):
        syslogfwd.DIENST.melden(
            f"job.{payload.state.value}",
            f"Auftrag {job.job_type.value} auf {host.hostname}: "
            f"{payload.state.value}",
            severity="error" if payload.state is JobState.failed else "notice",
            zeitpunkt=utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            host=host.hostname, job=job.id, type=job.job_type.value,
            error=(job.error or "")[:200] or None)

    if payload.reboot_required is not None:
        host.reboot_required = payload.reboot_required
        session.add(host)

    # Eine fehlgeschlagene Pruefung am Host vermerken. Nur Scan-Auftraege:
    # ein gescheiterter Patch sagt nichts darueber, ob der Bestand stimmt.
    # Zurueck setzt nur /agent/scan-result. Eine doppelte Meldung kommt
    # nicht bis hierher (Dublettenpruefung oben), und das Setzen waere
    # ohnehin idempotent.
    #
    # Nur wenn der Scan NACH dem letzten Pruefergebnis lief. Der Agent
    # puffert Berichte; die Fehlmeldung eines aelteren Scans kann nach
    # einem neueren, erfolgreichen Ergebnis eintreffen und die Markierung
    # bis zum naechsten Scan stehen lassen. Massgeblich ist der Beginn des
    # Laufs (started_at, sonst created_at) und nicht der Zeitpunkt dieser
    # Meldung - der ist bei einem gepufferten Bericht gerade der falsche.
    #
    # Seit 0.54.0 auch ein Patch-Auftrag, dessen Nachlauf-Scan scheiterte:
    # der Agent vermerkt das im Ergebnis. Nur der Wahrheitswert true zaehlt.
    nachlauf_kaputt = (job.job_type == JobType.patch
                       and (payload.result or {}).get("nachlauf_fehlgeschlagen") is True)
    if ((job.job_type == JobType.scan and payload.state == JobState.failed)
            or nachlauf_kaputt):
        lief_ab = job.started_at or job.created_at
        if host.last_scan is None or lief_ab is None or lief_ab > host.last_scan:
            host.pruefung_fehlgeschlagen = True
            session.add(host)

    # Patch-Lauf, der in einen Neustart muendet: Nachschlag vormerken.
    # Erst nach dem Start liegen die kumulativ nachgelegten Updates
    # installierbar bereit - vorher weist Windows sie ab.
    #
    # Nur ein Lauf, der die Kette eroeffnet, setzt den Zaehler. Ein
    # Nachschlag selbst darf ihn nicht wieder auffuellen - sonst startet
    # die Kette bei jedem Erreichen von null von vorn und laeuft endlos.
    # Erkennbar am Parameter 'followup', den nur der Heartbeat setzt.
    if (
        job.job_type == JobType.patch
        and (payload.result or {}).get("rebooting")
        and not (job.params or {}).get("followup")
    ):
        host.patch_followup_left = PATCH_MAX_FOLLOWUPS
        session.add(host)

    # "Alle pruefen und patchen": die Pruefung ist durch, jetzt steht
    # fest, ob es etwas zu tun gibt. Vorher laesst sich das nicht sagen -
    # deshalb entsteht der Patch-Auftrag hier und nicht schon beim Klick.
    #
    # Der Scan meldet sein Ergebnis ueber /agent/scan-result, bevor er
    # sich hier als fertig meldet; updates_available ist also aktuell.
    #
    # reboot_if_needed steht fest auf False und kommt nicht vom
    # Aufrufer: gepatcht wird, neu gestartet nicht - auch dann nicht,
    # wenn am Host auto_reboot gesetzt ist. Wer neu starten will, nimmt
    # den Weg ueber einen Neustart-Auftrag, und der verlangt ein Recht,
    # das nicht jeder hat.
    if (
        job.job_type == JobType.scan
        and payload.state == JobState.done
        and (job.params or {}).get("patch_after")
        and host.updates_available > 0
    ):
        offen = session.exec(
            select(Job).where(
                Job.host_id == host.id,
                Job.job_type == JobType.patch,
                Job.state.in_([JobState.pending, JobState.running]),
            )
        ).first()
        # Laeuft schon einer - aus dem Zeitplan, einem Bereich oder von
        # Hand -, bleibt es dabei. Zwei Patch-Auftraege nebeneinander auf
        # demselben Host sind nirgends vorgesehen.
        if not offen:
            session.add(Job(
                host_id=host.id,
                job_type=JobType.patch,
                params={
                    "reboot_if_needed": False,
                    "from_scan_job_id": job.id,
                },
                expires_at=utcnow() + JOB_MAX_WAIT,
            ))
            host.last_patch_run = utcnow()
            session.add(host)

    session.commit()

    # Downtime aufheben - greift NUR, wenn kein Neustart im Spiel war.
    #
    # Im Neustart-Ablauf meldet der Agent den Auftrag als fertig, bevor er
    # herunterfaehrt; reboot_required steht zu diesem Zeitpunkt noch. Die
    # Bedingung trifft also nicht zu, und nach dem Neustart kommt fuer
    # diesen Auftrag keine Meldung mehr. Die Downtime laeuft dann bis zum
    # Ende ihrer Dauer.
    #
    # Das ist eine bewusste Festlegung, kein Versehen: frueh aufzuheben
    # hiesse, sich auf den Agent als Zeugen zu verlassen. Der meldet sich
    # Sekunden nach dem Start, waehrend Checkmk den Host noch nicht neu
    # geprueft hat und Dienste erst hochlaufen - die Benachrichtigungen
    # gingen dann trotzdem raus. Gesteuert wird ueber downtime_minutes.
    if (
        job.state == JobState.done
        and job.downtime_ref
        and not host.reboot_required
    ):
        cmk = get_checkmk(session)
        if cmk:
            names = [n for n in job.downtime_ref.split(",") if n]
            try:
                erg = await cmk.remove_downtime_multi(names)
                # Nur melden, was stimmt: bis 0.53.0 stand hier immer
                # "aufgehoben", auch wenn Checkmk das Loeschen abwies.
                if erg.get("failed"):
                    zeile = ("\nDowntime nicht aufgehoben: "
                             + ", ".join(sorted(erg["failed"])))
                else:
                    zeile = "\nDowntime aufgehoben"
                job.log = (job.log or "") + zeile
                session.add(job)
                session.commit()
            except CheckmkError:
                pass

    return {"ok": True}


@app.post("/api/v1/agent/notice")
def agent_notice(
    payload: AgentNotice,
    x_agent_token: str = Header(...),
    session: Session = Depends(get_session),
):
    """
    Meldung ausserhalb eines laufenden Auftrags.

    Gebraucht wird das beim Rueckrollen einer fehlgeschlagenen
    Selbstaktualisierung: der Agent stellt das beim Start fest, also lange
    nachdem der zugehoerige Auftrag als erledigt gemeldet wurde. Ohne diesen
    Weg stuende der Rueckfall nur im Journal des Zielsystems, waehrend die
    Oberflaeche weiter erfolgreiche Auftraege bei unveraenderter Version
    zeigt - genau die Kombination, die das Aufspueren so lange gekostet hat.

    Angehaengt wird an den juengsten Selfupdate-Auftrag des Hosts, damit die
    Meldung im Verlauf an der Stelle auftaucht, an der man sie sucht.
    """
    host = require_approved(host_by_token(x_agent_token, session))

    job = session.exec(
        select(Job).where(
            Job.host_id == host.id,
            Job.job_type == JobType.selfupdate,
        ).order_by(Job.created_at.desc())
    ).first()
    if not job:
        return {"ok": True, "attached": False}

    job.state = JobState.failed
    job.error = _bericht_text(payload.message)
    job.log = _bericht_text((job.log or "") + "\n" + payload.message)
    job.result = _bericht_result({**(job.result or {}), **payload.result})
    session.add(job)
    syslogfwd.DIENST.melden(
        "job.failed",
        f"Selbstaktualisierung auf {host.hostname} fehlgeschlagen",
        severity="error",
        zeitpunkt=utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        host=host.hostname, job=job.id, type="selfupdate",
        error=_bericht_text(payload.message)[:200] or None)
    session.commit()
    return {"ok": True, "attached": True, "job_id": job.id}


# ----------------------------------------------------------------------
# Agent-Selbstaktualisierung
# ----------------------------------------------------------------------
def agent_source_version() -> str:
    """Liest AGENT_VERSION aus der ausgelieferten agent.py."""
    try:
        for line in AGENT_SRC.read_text(encoding="utf-8").splitlines():
            if line.startswith("AGENT_VERSION"):
                return line.split("=")[1].strip().strip('"\'')
    except Exception:  # noqa: BLE001
        pass
    return "unbekannt"


@app.get("/api/v1/agent/code")
def agent_code(x_agent_token: str = Header(...), session: Session = Depends(get_session)):
    """
    Liefert den aktuellen Agent-Quellcode samt Pruefsumme und Signatur.
    Nur fuer freigegebene Hosts.

    Zur Signatur (F-07 der Sicherheitspruefung vom 2026-08-22): die
    Pruefsumme kommt aus derselben Antwort wie der Code. Wer die Antwort
    faelschen kann, faelscht beide - sie schuetzt gegen einen
    abgebrochenen Download, nicht gegen Manipulation. Genau die
    Ueberlegung, die beim Update-Paket zur Signatur gefuehrt hat, gilt
    hier: der Agent laeuft als root beziehungsweise als SYSTEM.

    Die .sig-Datei entsteht beim Bauen des Pakets (build_release.py) und
    liegt neben agent.py. Fehlt sie, wird die Antwort trotzdem
    ausgeliefert - was daraus folgt, entscheidet der Agent: er kennt
    seinen eigenen ausgelieferten Schluessel und weiss, ob er pruefen
    muss.
    """
    require_approved(host_by_token(x_agent_token, session))
    if not AGENT_SRC.is_file():
        raise HTTPException(404, "agent.py nicht vorhanden")
    code = AGENT_SRC.read_bytes()
    sig_datei = AGENT_SRC.parent / (AGENT_SRC.name + ".sig")
    signatur = ""
    if sig_datei.is_file():
        try:
            signatur = sig_datei.read_text(encoding="ascii").strip()
        except OSError:
            signatur = ""
    return {
        "version": agent_source_version(),
        "sha256": hashlib.sha256(code).hexdigest(),
        "signature": signatur,
        "code": code.decode("utf-8"),
    }


# ======================================================================
# Automatisches Ausrollen des Agents
# ======================================================================
#
# Nach einem Systemupdate koennen die Agents selbsttaetig nachgezogen werden.
# Abschaltbar, weil es bedeutet, dass Code ohne weiteres Zutun auf fremde
# Server geschoben wird - das will man auf Kundensystemen vielleicht bewusst
# entscheiden.
#
# Gestaffelt beginnt mit einem waehlbaren Pilot-Host. Erst wenn der sich mit
# der neuen Version zurueckgemeldet hat, folgen die uebrigen. Damit trifft
# ein fehlerhaftes Rollout zunaechst nur ein System.

ROLL_DEFAULTS = {
    "agent_autoroll": "true",
    # Darf ein Agent sich selbst neu starten, wenn seine mitgelieferte
    # Laufzeit unter ihm ausgetauscht wurde? Ab Werk an - Entscheidung
    # des Besitzers am 2026-11-19. Die sechs Sicherungen stehen im
    # Agenten, nicht hier.
    "agent_laufzeit_neustart": "true",
    "agent_roll_mode": "staged",     # "staged" oder "all"
    "agent_pilot_host": "",
    "agent_roll_state": "idle",      # idle | pilot | rest | done | failed
    "agent_roll_version": "",
    "agent_roll_started": "",
    "agent_roll_note": "",
    # Wann der Pilot ZUERST als erfolgreich galt. Siehe
    # PILOT_BESTAETIGUNG_MINUTEN.
    "agent_roll_pilot_ok": "",
}

PILOT_TIMEOUT_MINUTES = 30

# Wie lange der Pilot die neue Fassung gemeldet haben muss, bevor die
# uebrigen Hosts folgen.
#
# Bis 0.37.31 gab der Pilot die Flotte beim ERSTEN Heartbeat frei, bei
# dem beide Bedingungen zutrafen. Ein Host, der die neue Fassung meldet
# und zwei Minuten spaeter stirbt, hatte damit alle anderen schon
# losgeschickt. Die Staffelung soll beweisen, dass der neue Agent
# LAEUFT - bewiesen war, dass er einmal gestartet ist.
#
# Der Heartbeat kommt alle paar Minuten; eine Viertelstunde heisst also
# mehrere unabhaengige Meldungen ueber einen Zeitraum, in dem ein
# kaputter Agent auffaellt. Es ist bewusst dieselbe Groessenordnung wie
# PILOT_TIMEOUT_MINUTES (30) - die Bestaetigung muss deutlich darunter
# liegen, sonst liefe jedes Ausrollen in den Zeitablauf.
#
# Was das NICHT leistet: gegen einen uebernommenen Piloten hilft es
# nicht. Der bestimmt beide Angaben und kann sie beliebig lange
# wiederholen. Siehe F-43 im Pruefdokument - ausgerollt wird ohnehin nur
# signierter Servercode, es geht um Verfuegbarkeit.
PILOT_BESTAETIGUNG_MINUTEN = 15


def _set(session: Session, key: str, value: str):
    row = session.get(Setting, key)
    if row:
        row.value = value
    else:
        row = Setting(key=key, value=value)
    session.add(row)


def roll_settings(session: Session) -> dict:
    return {k: _setting(session, k, v) for k, v in ROLL_DEFAULTS.items()}


def stale_agents(session: Session, version: str) -> list[Host]:
    """Freigegebene Hosts, deren Agent nicht auf der gewuenschten Version ist."""
    return [
        h for h in session.exec(
            select(Host).where(Host.approval_state == ApprovalState.approved)
        ).all()
        if h.agent_version and h.agent_version != version
    ]


def _queue_selfupdate(session: Session, host: Host) -> bool:
    """Legt einen Aktualisierungsauftrag an, falls nicht schon einer offen ist."""
    existing = session.exec(
        select(Job).where(
            Job.host_id == host.id,
            Job.job_type == JobType.selfupdate,
            Job.state.in_([JobState.pending, JobState.running]),
        )
    ).first()
    if existing:
        return False
    session.add(Job(host_id=host.id, job_type=JobType.selfupdate,
                    params={"auto": True}))
    return True


def start_agent_rollout(session: Session, manual: bool = False) -> dict:
    """Startet das Ausrollen, sofern noetig."""
    cfg = roll_settings(session)
    version = agent_source_version()

    if not manual and cfg["agent_autoroll"] != "true":
        return {"started": False, "reason": "Automatisches Ausrollen ist abgeschaltet"}

    targets = stale_agents(session, version)
    if not targets:
        _set(session, "agent_roll_state", "done")
        _set(session, "agent_roll_version", version)
        _set(session, "agent_roll_note", "Alle Agents sind aktuell")
        session.commit()
        return {"started": False, "reason": "Alle Agents sind bereits aktuell"}

    _set(session, "agent_roll_version", version)
    _set(session, "agent_roll_started", utcnow().isoformat())
    # Ein Merker aus einem frueheren Durchlauf wuerde die Flotte sofort
    # freigeben - der neue Durchlauf hat seine Bestaetigung noch vor sich.
    _set(session, "agent_roll_pilot_ok", "")

    pilot_id = cfg["agent_pilot_host"]
    pilot = None
    if cfg["agent_roll_mode"] == "staged" and pilot_id:
        pilot = next((h for h in targets if str(h.id) == str(pilot_id)), None)

    if cfg["agent_roll_mode"] == "staged" and pilot:
        _queue_selfupdate(session, pilot)
        _set(session, "agent_roll_state", "pilot")
        _set(session, "agent_roll_note",
             f"Pilot {pilot.hostname} wird aktualisiert, danach folgen "
             f"{len(targets) - 1} weitere")
        session.commit()
        return {"started": True, "mode": "staged", "pilot": pilot.hostname,
                "remaining": len(targets) - 1}

    count = sum(_queue_selfupdate(session, h) for h in targets)
    _set(session, "agent_roll_state", "rest")
    note = f"{count} Agents werden aktualisiert"
    if cfg["agent_roll_mode"] == "staged" and not pilot:
        note += " (kein Pilot-Host gesetzt oder bereits aktuell)"
    _set(session, "agent_roll_note", note)
    session.commit()
    return {"started": True, "mode": "all", "count": count}


def advance_agent_rollout(session: Session):
    """
    Bringt ein laufendes Ausrollen weiter. Wird beim Heartbeat aufgerufen,
    es laeuft also kein Hintergrunddienst.
    """
    state = _setting(session, "agent_roll_state", "idle")
    if state not in ("pilot", "rest"):
        return

    version = _setting(session, "agent_roll_version") or agent_source_version()

    if state == "pilot":
        pilot_id = _setting(session, "agent_pilot_host")
        pilot = session.get(Host, int(pilot_id)) if pilot_id.isdigit() else None
        if not pilot:
            _set(session, "agent_roll_state", "failed")
            _set(session, "agent_roll_note", "Pilot-Host nicht mehr vorhanden")
            session.commit()
            return

        started = _setting(session, "agent_roll_started")
        begin = utcnow()
        if started:
            try:
                begin = datetime.fromisoformat(started)
            except ValueError:
                pass

        # Der Pilot gilt erst als erfolgreich, wenn ZWEI Dinge stimmen:
        # er meldet die neue Fassung, UND es gibt einen in diesem
        # Durchlauf abgeschlossenen selfupdate-Auftrag (F-43 der Pruefung
        # vom 2026-08-31).
        #
        # Bis 0.37.9 genuegte die gemeldete Fassung. Die setzt der Agent
        # im Heartbeat frei - ein Host, dessen Aktualisierung schief ging
        # und der danach Unsinn meldet, gab damit die ganze Flotte frei.
        # Genau das soll die Staffelung verhindern: "damit trifft ein
        # fehlerhaftes Rollout zunaechst nur ein System".
        #
        # Was das NICHT leistet: gegen einen uebernommenen Piloten hilft
        # es nicht. Der bestimmt beide Angaben - die gemeldete Fassung
        # und den Bericht, aus dem der Auftragszustand entsteht.
        # Ausgerollt wird ohnehin nur signierter Servercode, es geht also
        # um Verfuegbarkeit, nicht um Codeeinschleusung.
        fertig = session.exec(
            select(Job).where(
                Job.host_id == pilot.id,
                Job.job_type == JobType.selfupdate,
                Job.state == JobState.done,
                Job.created_at >= begin,
            ).order_by(Job.created_at.desc())
        ).first()

        if pilot.agent_version == version and fertig:
            # Nicht sofort freigeben, sondern die Meldung stehen lassen.
            # Erst wenn sie PILOT_BESTAETIGUNG_MINUTEN spaeter immer noch
            # stimmt - also ueber mehrere Heartbeats hinweg -, folgen die
            # uebrigen Hosts.
            seit = _setting(session, "agent_roll_pilot_ok")
            jetzt = utcnow()
            erstmals = None
            if seit:
                try:
                    erstmals = ensure_utc(datetime.fromisoformat(seit))
                except ValueError:
                    erstmals = None
            if erstmals is None:
                _set(session, "agent_roll_pilot_ok", jetzt.isoformat())
                _set(session, "agent_roll_note",
                     f"Pilot {pilot.hostname} meldet die neue Fassung, "
                     f"Bestaetigung laeuft ({PILOT_BESTAETIGUNG_MINUTEN} Minuten)")
                session.commit()
                return
            wartet = (jetzt - erstmals).total_seconds() / 60
            if wartet < PILOT_BESTAETIGUNG_MINUTEN:
                return

            targets = [h for h in stale_agents(session, version) if h.id != pilot.id]
            count = sum(_queue_selfupdate(session, h) for h in targets)
            _set(session, "agent_roll_state", "rest" if count else "done")
            _set(session, "agent_roll_pilot_ok", "")
            _set(session, "agent_roll_note",
                 f"Pilot {pilot.hostname} erfolgreich, {count} weitere folgen"
                 if count else
                 f"Pilot {pilot.hostname} erfolgreich, keine weiteren offen")
            session.commit()
            return

        # Der Pilot hat die neue Fassung schon einmal gemeldet, jetzt
        # nicht mehr - genau der Fall, den die Bestaetigungszeit finden
        # soll. Der Zaehler faengt von vorn an; bleibt es dabei, laeuft
        # das Ausrollen in PILOT_TIMEOUT_MINUTES in den Zeitablauf.
        if _setting(session, "agent_roll_pilot_ok"):
            _set(session, "agent_roll_pilot_ok", "")
            _set(session, "agent_roll_note",
                 f"Pilot {pilot.hostname} meldete die neue Fassung, "
                 f"jetzt nicht mehr - Bestaetigung beginnt von vorn")
            session.commit()

        # Nur Fehlschlaege aus DIESEM Durchlauf zaehlen. Ohne den Zeitbezug
        # wuerde ein alter fehlgeschlagener Auftrag jedes spaetere Ausrollen
        # sofort als gescheitert abstempeln.
        failed = session.exec(
            select(Job).where(
                Job.host_id == pilot.id,
                Job.job_type == JobType.selfupdate,
                Job.state == JobState.failed,
                Job.created_at >= begin,
            ).order_by(Job.created_at.desc())
        ).first()
        if failed:
            _set(session, "agent_roll_state", "failed")
            _set(session, "agent_roll_note",
                 f"Pilot {pilot.hostname} fehlgeschlagen: {failed.error or 'unbekannt'}. "
                 f"Es wurde nicht weiter ausgerollt.")
            session.commit()
            return

        if utcnow() - begin > timedelta(minutes=PILOT_TIMEOUT_MINUTES):
            _set(session, "agent_roll_state", "failed")
            _set(session, "agent_roll_note",
                 f"Pilot {pilot.hostname} hat sich seit "
                 f"{PILOT_TIMEOUT_MINUTES} Minuten nicht zurueckgemeldet. "
                 f"Es wurde nicht weiter ausgerollt.")
            session.commit()
        return

    if state == "rest" and not stale_agents(session, version):
        _set(session, "agent_roll_state", "done")
        _set(session, "agent_roll_note", "Alle Agents sind aktuell")
        session.commit()


class RollConfig(BaseModel):
    autoroll: Optional[bool] = None
    laufzeit_neustart: Optional[bool] = None
    mode: Optional[str] = None          # "staged" oder "all"
    pilot_host_id: Optional[KennungFeld] = None


@app.get("/api/v1/agent-rollout", dependencies=[Depends(require_admin)])
def get_rollout(session: Session = Depends(get_session)):
    cfg = roll_settings(session)
    version = agent_source_version()
    stale = stale_agents(session, version)
    pilot_id = cfg["agent_pilot_host"]
    pilot = session.get(Host, int(pilot_id)) if pilot_id.isdigit() else None

    # 'Abgeschlossen' neben '3 veraltet' widerspricht sich. Kommen nach einem
    # abgeschlossenen Durchlauf neue oder aeltere Hosts dazu, ist der Zustand
    # wieder 'bereit'.
    state = cfg["agent_roll_state"]
    note = cfg["agent_roll_note"]
    if state == "done" and stale:
        state = "idle"
        note = f"{len(stale)} Host(s) sind nicht auf {version}"

    return {
        "autoroll": cfg["agent_autoroll"] == "true",
        "laufzeit_neustart": cfg["agent_laufzeit_neustart"] == "true",
        "mode": cfg["agent_roll_mode"],
        "pilot_host_id": pilot.id if pilot else None,
        "pilot_hostname": pilot.hostname if pilot else None,
        "state": state,
        "note": note,
        "version": version,
        "stale_count": len(stale),
        "stale": [{"id": h.id, "hostname": h.hostname,
                   "agent_version": h.agent_version} for h in stale],
        "candidates": [
            {"id": h.id, "hostname": h.hostname, "agent_version": h.agent_version}
            for h in session.exec(
                select(Host).where(Host.approval_state == ApprovalState.approved)
                .order_by(Host.hostname)
            ).all()
        ],
    }


@app.post("/api/v1/agent-rollout", dependencies=[Depends(require_admin)])
def set_rollout(payload: RollConfig, session: Session = Depends(get_session)):
    if payload.autoroll is not None:
        _set(session, "agent_autoroll", "true" if payload.autoroll else "false")
    if payload.laufzeit_neustart is not None:
        _set(session, "agent_laufzeit_neustart",
             "true" if payload.laufzeit_neustart else "false")
    if payload.mode in ("staged", "all"):
        _set(session, "agent_roll_mode", payload.mode)
    if payload.pilot_host_id is not None:
        _set(session, "agent_pilot_host", str(payload.pilot_host_id or ""))
    session.commit()
    return get_rollout(session)


class KernelAufraeumenSchalter(BaseModel):
    an: bool


def kernel_aufraeumen_stand(session: Session) -> dict:
    # "faehig" sind freigegebene Hosts, deren Agent gemeldet hat, dass er
    # aufraeumen kann. Ohne faehigen Host ist "an" false, nicht true.
    faehige = [
        h for h in session.exec(
            select(Host).where(Host.approval_state == ApprovalState.approved)
            .order_by(Host.hostname)
        ).all() if h.kernel_aufraeumen_moeglich is True
    ]
    aus = [h.hostname for h in faehige if h.kernel_aufraeumen is not True]
    # Wartende Hosts schaltet der Sammelschalter mit (siehe unten). Die
    # Rueckfrage bei "alle an" nennt deshalb auch sie, gezaehlt werden sie
    # aber nicht (0.54.0).
    aus_wartend = [
        h.hostname for h in session.exec(
            select(Host).where(Host.approval_state == ApprovalState.pending)
            .order_by(Host.hostname)
        ).all() if h.kernel_aufraeumen_moeglich is True and h.kernel_aufraeumen is not True
    ]
    return {
        "an": bool(faehige) and not aus,
        "faehig": len(faehige),
        "eingeschaltet": len(faehige) - len(aus),
        "aus": aus,
        "aus_wartend": aus_wartend,
        "vorgabe": _setting(session, "kernel_aufraeumen_vorgabe", "false") == "true",
    }


@app.get("/api/v1/kernel-aufraeumen", dependencies=[Depends(require_admin)])
def get_kernel_aufraeumen(session: Session = Depends(get_session)):
    return kernel_aufraeumen_stand(session)


@app.post("/api/v1/kernel-aufraeumen")
def set_kernel_aufraeumen(payload: KernelAufraeumenSchalter, request: Request,
                          who: Principal = Depends(require_admin),
                          session: Session = Depends(get_session)):
    # Schaltet alle faehigen Hosts und merkt sich den Wert als Vorgabe fuer
    # Hosts, die erst spaeter faehig melden. Auch Hosts ohne Freigabe: die
    # Vorgabe erreicht sie schon mit dem ersten Heartbeat, ein wartender
    # Host stuende sonst nach "alle aus" auf an und raeumte nach der
    # Freigabe doch auf. Nur die Anzeige zaehlt freigegebene Hosts.
    anzahl = 0
    for h in session.exec(select(Host)).all():
        if h.kernel_aufraeumen_moeglich is True:
            h.kernel_aufraeumen = payload.an
            session.add(h)
            anzahl += 1
    _set(session, "kernel_aufraeumen_vorgabe", "true" if payload.an else "false")
    audit(session, who.name, "kernel_aufraeumen.alle",
          f"{'an' if payload.an else 'aus'} fuer {anzahl} Host(s)", request)
    session.commit()
    return kernel_aufraeumen_stand(session)


@app.post("/api/v1/agent-rollout/start", dependencies=[Depends(require_admin)])
def start_rollout(session: Session = Depends(get_session)):
    return start_agent_rollout(session, manual=True)


# ======================================================================
# Hosts
# ======================================================================
@app.get("/api/v1/hosts", response_model=list[HostRead],
         dependencies=[Depends(require_login)])
def list_hosts(session: Session = Depends(get_session)):
    # Zweites Kriterium noetig: ohne es stehen alle Hosts mit gleichem
    # sort_order - im Neuzustand also saemtliche - in beliebiger Folge,
    # die sich bei jeder Abfrage aendern kann.
    hosts = session.exec(
        select(Host).order_by(Host.sort_order, Host.hostname)
    ).all()
    cutoff = utcnow() - timedelta(seconds=AGENT_OFFLINE_AFTER)
    for h in hosts:
        if h.last_seen and h.last_seen < cutoff and h.status == HostStatus.online:
            h.status = HostStatus.offline
            session.add(h)
    session.commit()

    out = []
    for h in hosts:
        data = HostRead.model_validate(h)
        data.next_patch_run = next_patch_run(h)
        data.bundled_state, data.bundled_diff = bundled_vergleich(h)
        data.laufzeit_state, data.laufzeit_diff = laufzeit_zustand(h)
        out.append(data)
    return out


@app.post("/api/v1/hosts/order", dependencies=[Depends(require_login)])
def set_host_order(payload: HostOrder, session: Session = Depends(get_session)):
    """
    Setzt die Anzeigereihenfolge. Erwartet die vollstaendige Liste der IDs
    in der gewuenschten Folge.

    Die Zaehlung beginnt bei 1: 0 ist der Vorgabewert eines noch nie
    einsortierten Hosts, und der soll nicht zufaellig auf dem ersten
    Platz landen.

    Unbekannte IDs werden uebergangen statt abgelehnt - die Liste im
    Browser kann aelter sein als der Bestand, etwa wenn nebenher ein Host
    entfernt wurde. Ein Fehlschlag wuerde die gesamte Sortierung
    verwerfen, obwohl der Rest gueltig ist.
    """
    known = {h.id: h for h in session.exec(select(Host)).all()}
    pos = 0
    for host_id in payload.ids:
        host = known.pop(host_id, None)
        if not host:
            continue
        pos += 1
        host.sort_order = pos
        session.add(host)

    # Nicht mitgeschickte Hosts hinten anhaengen, in stabiler Folge.
    # Sonst behalten sie ihren alten Wert und mischen sich unter die neu
    # vergebenen Plaetze.
    for host in sorted(known.values(), key=lambda h: (h.sort_order, h.hostname)):
        pos += 1
        host.sort_order = pos
        session.add(host)

    session.commit()
    return {"ok": True, "count": pos}


@app.patch("/api/v1/hosts/{host_id}", response_model=HostRead)
def update_host(
    host_id: Kennung, payload: HostPatch, request: Request,
    who: Principal = Depends(require_admin),
    session: Session = Depends(get_session),
):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    kernel_vorher = host.kernel_aufraeumen
    patch_anwenden(host, payload, NULL_HOST, straffen=("display_name",))
    if host.downtime_minutes < 1:
        host.downtime_minutes = 30
    # "and" statt "is not None" wertete bei genau 0 nicht aus - 0 ist in
    # Python selbst schon falsch, der Vergleich "< 1" kam nie zum Zug. Eine
    # Kulanzzeit von 0 Stunden blieb dadurch stehen, statt auf die Vorgabe
    # zurueckgesetzt zu werden. Gefunden bei derselben Zeile im Bereichs-Code.
    if host.patch_grace_hours is not None and host.patch_grace_hours < 1:
        host.patch_grace_hours = 4
    # Nur der Kernel-Schalter wird protokolliert (Spec "Rechte und
    # Protokoll"), die uebrigen Hostfelder wie bisher nicht.
    # Nur eine tatsaechliche Aenderung - die Oberflaeche schickt das Feld
    # bei jedem Speichern mit.
    if ("kernel_aufraeumen" in payload.model_fields_set
            and bool(host.kernel_aufraeumen) != bool(kernel_vorher)):
        audit(session, who.name, "host.kernel_aufraeumen",
              f"{host.hostname}: {'an' if host.kernel_aufraeumen else 'aus'}",
              request)
    session.add(host)
    session.commit()
    session.refresh(host)
    data = HostRead.model_validate(host)
    data.next_patch_run = next_patch_run(host)
    return data


@app.delete("/api/v1/hosts/{host_id}")
def delete_host(host_id: Kennung, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    for job in session.exec(select(Job).where(Job.host_id == host_id)).all():
        joblog.delete(job.id)
        session.delete(job)
    for pkg in session.exec(
        select(UpdatePackage).where(UpdatePackage.host_id == host_id)
    ).all():
        session.delete(pkg)
    name = host.hostname
    session.delete(host)
    audit(session, who.name, "host.delete", name, request)
    session.commit()
    return {"ok": True}


@app.post("/api/v1/hosts/{host_id}/reset-token",
          dependencies=[Depends(require_admin)])
def reset_agent_token(host_id: Kennung, request: Request,
                      who: Principal = Depends(require_admin),
                      session: Session = Depends(get_session)):
    """
    Zieht das Agent-Token eines Hosts zurueck.

    Agent-Token gelten sonst unbegrenzt und lassen sich nicht erneuern -
    einmal abgeflossen, bleiben sie gueltig. Hier wird das Token verworfen;
    der Agent bekommt beim naechsten Kontakt 401 und meldet sich von selbst
    neu an. Zeitplan, Checkmk-Verknuepfung und Verlauf des Hosts bleiben
    dabei erhalten, das Loeschen und Neuanlegen wuerde sie verwerfen.

    Bis zur erneuten Anmeldung steht der Host offen: jedes Geraet im Netz
    kann sich unter diesem Namen melden. Deshalb landet er wieder in der
    Freigabe - wer es tatsaechlich war, entscheidet ein Mensch.
    """
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")

    host.agent_token_hash = None
    host.approval_state = ApprovalState.pending
    session.add(host)
    audit(session, who.name, "host.reset-token", host.hostname, request)
    session.commit()
    return {"ok": True, "hostname": host.hostname}


@app.post("/api/v1/hosts/{host_id}/approve", response_model=HostRead)
def approve_host(host_id: Kennung, request: Request,
                 who: Principal = Depends(require_admin),
                 session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")

    # Nur beim Wechsel nach freigegeben pruefen. Ein bereits freigegebener
    # Host, der erneut freigegeben wird, darf nicht am Limit scheitern.
    if host.approval_state != ApprovalState.approved:
        check_host_limit(session)

    host.approval_state = ApprovalState.approved
    session.add(host)
    audit(session, who.name, "host.approve", host.hostname, request)
    session.commit()
    session.refresh(host)
    return host


@app.post("/api/v1/hosts/{host_id}/reject", response_model=HostRead)
def reject_host(host_id: Kennung, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    host.approval_state = ApprovalState.rejected
    session.add(host)
    audit(session, who.name, "host.reject", host.hostname, request)
    session.commit()
    session.refresh(host)
    return host


def _area_conflicts(session: Session, area_id: int) -> list[str]:
    """
    Hostnamen im Bereich, die schon einen eigenen Update-Zeitplan haben.

    Nur ein Hinweis fuer die Anzeige beim Speichern - der Bereichs-Zeitplan
    laeuft unabhaengig neben einem etwaigen eigenen Zeitplan des Hosts her,
    beide koennen sich also ueberschneiden. Verhindert wird das bewusst
    nicht, nur sichtbar gemacht.
    """
    hosts = session.exec(
        select(Host).where(Host.area_id == area_id, Host.patch_enabled == True)  # noqa: E712
    ).all()
    return [h.display_name or h.hostname for h in hosts]


@app.get("/api/v1/areas", response_model=list[AreaRead],
         dependencies=[Depends(require_login)])
def list_areas(session: Session = Depends(get_session)):
    areas = session.exec(select(Area).order_by(Area.sort_order, Area.name)).all()
    # Eine Abfrage mit GROUP BY statt aller area_id-Werte und einer
    # Schleife darueber. IS NOT NULL bleibt noetig: Hosts ohne Bereich
    # bilden sonst eine eigene Gruppe, und die gehoert in keine Zahl -
    # genau das tat die Bedingung in der alten Schleife.
    counts: dict[int, int] = {
        area_id: anzahl
        for area_id, anzahl in session.exec(
            select(Host.area_id, func.count(Host.id))
            .where(Host.area_id.is_not(None))
            .group_by(Host.area_id)
        ).all()
    }
    out = []
    for a in areas:
        data = AreaRead.model_validate(a)
        data.host_count = counts.get(a.id, 0)
        out.append(data)
    return out


@app.post("/api/v1/areas", response_model=AreaRead)
def create_area(payload: AreaCreate, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name fehlt")
    parent_id = payload.parent_id
    if parent_id is not None:
        parent = session.get(Area, parent_id)
        if not parent:
            raise HTTPException(404, "Uebergeordneter Bereich nicht gefunden")
        # Nur eine Ebene: ein Unterbereich kann nicht selbst Elter sein.
        if parent.parent_id is not None:
            raise HTTPException(
                409, "Ein Unterbereich kann keine weiteren Unterbereiche haben")
    # Neuer Bereich ans Ende. sort_order ist global fortlaufend; fuer die
    # Anzeige zaehlt nur die Reihenfolge INNERHALB der Gruppe, und ein global
    # groesster Wert landet dort hinten - genau wie ein neu angemeldeter Host.
    last = session.exec(
        select(Area.sort_order).order_by(Area.sort_order.desc()).limit(1)
    ).first()
    area = Area(name=name, parent_id=parent_id, sort_order=(last or 0) + 1)
    session.add(area)
    audit(session, who.name, "area.create",
          f"{name}{f' (unter #{parent_id})' if parent_id else ''}", request)
    session.commit()
    session.refresh(area)
    data = AreaRead.model_validate(area)
    data.host_count = 0
    return data


@app.patch("/api/v1/areas/{area_id}", response_model=AreaRead)
def update_area(area_id: Kennung, payload: AreaPatch, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    area = session.get(Area, area_id)
    if not area:
        raise HTTPException(404, "Bereich nicht gefunden")
    if payload.name is not None and not payload.name.strip():
        raise HTTPException(400, "Name fehlt")

    patch_anwenden(area, payload, NULL_AREA, straffen=("name",))
    if area.downtime_minutes < 1:
        area.downtime_minutes = 30
    if area.patch_grace_hours is not None and area.patch_grace_hours < 1:
        area.patch_grace_hours = 4
    session.add(area)
    audit(session, who.name, "area.update", area.name, request)
    session.commit()
    session.refresh(area)

    data = AreaRead.model_validate(area)
    data.host_count = session.exec(
        select(func.count(Host.id)).where(Host.area_id == area.id)
    ).one()
    # Nur pruefen, wenn der Bereich selbst gerade einen Zeitplan hat -
    # sonst gibt es nichts, das sich mit dem Host-eigenen ueberschneiden
    # koennte.
    if area.patch_enabled:
        data.patch_conflicts = _area_conflicts(session, area.id)
    return data


@app.delete("/api/v1/areas/{area_id}")
def delete_area(area_id: Kennung, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    area = session.get(Area, area_id)
    if not area:
        raise HTTPException(404, "Bereich nicht gefunden")
    # Unterbereiche zuerst: sonst haengt ein Kind an einem verschwundenen
    # Elter. Loeschen erst, wenn der Bereich keine Unterbereiche mehr hat.
    child = session.exec(
        select(Area.id).where(Area.parent_id == area_id)
    ).first()
    if child:
        raise HTTPException(
            409, "Bereich enthaelt noch Unterbereiche - diese zuerst loeschen")
    in_use = session.exec(
        select(Host.id).where(Host.area_id == area_id)
    ).first()
    if in_use:
        raise HTTPException(409, "Bereich enthaelt noch Hosts - erst herausziehen")
    name = area.name
    session.delete(area)
    audit(session, who.name, "area.delete", name, request)
    session.commit()
    return {"ok": True}


@app.post("/api/v1/areas/order", dependencies=[Depends(require_admin)])
def set_area_order(payload: AreaOrder, session: Session = Depends(get_session)):
    known = {a.id: a for a in session.exec(select(Area)).all()}
    pos = 0
    for area_id in payload.ids:
        area = known.pop(area_id, None)
        if not area:
            continue
        pos += 1
        area.sort_order = pos
        session.add(area)
    for area in sorted(known.values(), key=lambda a: (a.sort_order, a.name)):
        pos += 1
        area.sort_order = pos
        session.add(area)
    session.commit()
    return {"ok": True, "count": pos}


@app.post("/api/v1/hosts/{host_id}/area", response_model=HostRead)
def set_host_area(host_id: Kennung, payload: HostArea, request: Request,
                  who: Principal = Depends(require_admin),
                  session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    if payload.area_id is not None and not session.get(Area, payload.area_id):
        raise HTTPException(404, "Bereich nicht gefunden")
    host.area_id = payload.area_id
    session.add(host)
    audit(session, who.name, "host.area",
          f"{host.hostname} -> {payload.area_id if payload.area_id else 'ohne Bereich'}",
          request)
    session.commit()
    session.refresh(host)
    data = HostRead.model_validate(host)
    data.next_patch_run = next_patch_run(host)
    return data


@app.get("/api/v1/hosts/{host_id}/updates", response_model=list[UpdateRead],
         dependencies=[Depends(require_login)])
def host_updates(host_id: Kennung, session: Session = Depends(get_session)):
    return session.exec(
        select(UpdatePackage).where(UpdatePackage.host_id == host_id)
    ).all()


# ======================================================================
# Jobs
# ======================================================================
def host_ist_online(host, now) -> bool:
    """
    Freigegeben und innerhalb von AGENT_OFFLINE_AFTER gemeldet.

    Eine Definition fuer den Statusbericht und fuer die Auftragsanlage.
    Ein Host, der sich nie gemeldet hat (last_seen leer), ist offline.
    """
    if host.approval_state != ApprovalState.approved or not host.last_seen:
        return False
    return (now - ensure_utc(host.last_seen)).total_seconds() <= AGENT_OFFLINE_AFTER


# Erste Agent-Version, die den Auftrag install kennt. Die Reihenfolge auf
# einem Host ist damit: erst selfupdate (bringt den Code), dann install.
# Die Pruefreihe installationsweg verlangt, dass die Konstante zur
# ausgelieferten agent.py passt.
INSTALL_MIN_AGENT = "0.52.0"


def install_ablehnung(host, who, session) -> Optional[tuple]:
    """(HTTP-Code, Text) wenn ein install-Auftrag nicht angelegt wird."""
    if not who.is_admin:
        return 403, "Nur fuer Administratoren"
    if getattr(host, "os_type", None) != OSType.windows:
        return 422, "Der Installationsweg gibt es nur fuer Windows-Hosts."
    if not host_ist_online(host, utcnow()):
        return 409, "Host ist offline. Auftrag nicht angelegt."
    ver = host.agent_version or ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver) \
            or update_manager.ist_neuer(INSTALL_MIN_AGENT, ver):
        return 409, (f"Der Agent meldet {ver or 'keine Version'}; der "
                     f"Installationsweg braucht mindestens {INSTALL_MIN_AGENT}. "
                     f"Erst den Agenten aktualisieren.")
    if signiertes_paket() is None:
        return 409, ("Kein signiertes Windows-Paket im Release. Der "
                     "Installationsweg braucht ein Release mit packaging/agent-pakete/.")
    offen = session.exec(select(Job).where(
        Job.host_id == host.id, Job.job_type == JobType.install,
        Job.state.in_([JobState.pending, JobState.running]))).first()
    if offen:
        return 409, f"Fuer diesen Host laeuft schon ein install (Auftrag {offen.id})."
    return None


def _install_dateien(host) -> tuple:
    """(Erklaerung, Signaturtext, MSI-Pfad) oder 404/403."""
    require_approved(host)
    if getattr(host, "os_type", None) != OSType.windows:
        raise HTTPException(403, "Nur fuer Windows-Hosts")
    daten = signiertes_paket()
    if daten is None:
        raise HTTPException(404, "Kein signiertes Windows-Paket im Release")
    name = daten["datei"]
    erk = PKG_DIR / (name + ".erklaerung")
    sig = PKG_DIR / (name + ".erklaerung.sig")
    msi = PKG_DIR / name
    if msi.is_symlink() or not msi.is_file():
        raise HTTPException(404, "Kein signiertes Windows-Paket im Release")
    return erk, sig, msi


class InstallRollout(BaseModel):
    host_ids: list[KennungFeld] = PydField(default_factory=list, max_length=5000)


INSTALL_ROLL = "install_roll"
_INSTALL_SYSTEM = None


def _install_system():
    """Wer im Protokoll steht, wenn die Staffelung selbst Auftraege anlegt."""
    global _INSTALL_SYSTEM
    if _INSTALL_SYSTEM is None:
        _INSTALL_SYSTEM = Principal("install-staffelung", Role.admin)
    return _INSTALL_SYSTEM


def _install_auftrag(session: Session, host, wer: str, request=None) -> Job:
    job = Job(host_id=host.id, job_type=JobType.install, params={},
              expires_at=utcnow() + timedelta(hours=1))
    session.add(job)
    audit(session, wer, "job.install", host.hostname, request)
    return job


def _install_roll_lesen(session: Session) -> Optional[dict]:
    roh = _setting(session, INSTALL_ROLL)
    if not roh:
        return None
    try:
        stand = json.loads(roh)
    except ValueError:
        return None
    return stand if isinstance(stand, dict) else None


def _install_roll_schreiben(session: Session, stand: Optional[dict]):
    set_setting(session, INSTALL_ROLL, json.dumps(stand) if stand else "")


@app.post("/api/v1/install-rollout", dependencies=[Depends(require_login)])
def install_rollout(payload: InstallRollout, request: Request,
                    who: Principal = Depends(require_login),
                    session: Session = Depends(get_session)):
    """
    Sammelaktion "Pakete installieren": zuerst ein Pilot, die uebrigen erst,
    wenn der Pilot den erwarteten Stand PILOT_BESTAETIGUNG_MINUTEN lang
    meldet (Muster A6). Weiter geht es im Heartbeat, ohne Hintergrunddienst
    (_install_roll_weiter).
    """
    if not who.is_admin:
        raise HTTPException(403, "Nur fuer Administratoren")
    ids = list(dict.fromkeys(payload.host_ids))
    if not ids:
        raise HTTPException(422, "Keine Hosts ausgewaehlt.")
    daten = signiertes_paket()
    if daten is None:
        raise HTTPException(409, "Kein signiertes Windows-Paket im Release.")
    hosts = [h for h in (session.get(Host, i) for i in ids) if h is not None]
    berechtigt = [h for h in hosts if install_ablehnung(h, who, session) is None]
    if not berechtigt:
        raise HTTPException(409, "Kein Host in der Auswahl kann das Paket jetzt "
                                 "bekommen (Windows, online, Agent aktuell, "
                                 "kein offener Auftrag).")
    wunsch = roll_settings(session).get("agent_pilot_host", "")
    pilot = next((h for h in berechtigt if str(h.id) == str(wunsch)), berechtigt[0])
    # Vor dem Anlegen festhalten: der Auftrag des Piloten muss "seit Beginn"
    # zaehlen, und sein created_at liegt sonst knapp davor.
    begin = utcnow()
    _install_auftrag(session, pilot, who.name, request)
    offen = [h.id for h in hosts if h.id != pilot.id]
    _install_roll_schreiben(session, {
        "version": daten["version"], "pilot": pilot.id, "offen": offen,
        "zustand": "pilot", "pilot_seit": "", "begin": begin.isoformat()})
    audit(session, who.name, "install.rollout",
          f"Pilot {pilot.hostname}, danach {len(offen)} weitere", request)
    session.commit()
    return {"pilot": pilot.hostname, "offen": len(offen)}


# Wie lange der Rest einer Staffelung auf Hosts wartet, die nicht
# erreichbar sind oder abgewiesen werden (N7, Mike 2026-12-02: 24 Stunden).
INSTALL_REST_FRIST = 24 * 3600


def _install_roll_weiter(session: Session, host) -> None:
    """
    Fuehrt die Staffelung des Installationswegs fort - je Heartbeat fuer
    genau den Host, der sich gerade meldet. Ohne Hintergrunddienst
    (Architekturentscheidung "keine Scheduler-Daemons").
    """
    stand = _install_roll_lesen(session)
    if not stand:
        return
    daten = signiertes_paket()
    if daten is None or daten["version"] != stand.get("version"):
        # Eine neue Paketversion verwirft die alte Staffelung: ihr Pilot
        # hat ein anderes Paket bestaetigt.
        _install_roll_schreiben(session, None)
        return
    zustand = stand.get("zustand")
    jetzt = utcnow()

    if zustand == "pilot" and host.id == stand.get("pilot"):
        try:
            begin = ensure_utc(datetime.fromisoformat(stand.get("begin") or ""))
        except (TypeError, ValueError):
            begin = jetzt
        letzter = session.exec(select(Job).where(
            Job.host_id == host.id, Job.job_type == JobType.install,
            Job.created_at >= begin).order_by(Job.created_at.desc())).first()
        # Abgebrochen (z. B. verfallen) zaehlt wie gescheitert (N7) - sonst
        # blieb die Staffelung fuer immer im Zustand "pilot".
        if letzter is not None and letzter.state in (JobState.failed,
                                                     JobState.cancelled):
            stand["zustand"] = "failed"
            _install_roll_schreiben(session, stand)
            return
        if letzter is not None and letzter.state == JobState.done \
                and bundled_vergleich(host)[0] == "gleich":
            seit = stand.get("pilot_seit")
            if not seit:
                stand["pilot_seit"] = jetzt.isoformat()
                _install_roll_schreiben(session, stand)
                return
            try:
                erstmals = ensure_utc(datetime.fromisoformat(seit))
            except (TypeError, ValueError):
                erstmals = jetzt
            if (jetzt - erstmals).total_seconds() / 60 >= PILOT_BESTAETIGUNG_MINUTEN:
                stand["zustand"] = "rest" if stand.get("offen") else "done"
                stand["pilot_seit"] = ""
                stand["rest_seit"] = jetzt.isoformat()
                _install_roll_schreiben(session, stand)
            return
        if stand.get("pilot_seit"):
            stand["pilot_seit"] = ""
            _install_roll_schreiben(session, stand)
        return

    # Ein Host, der 24 Stunden nach dem Beginn des Rests noch offen ist
    # (offline, immer wieder abgewiesen), faellt heraus (N7). Geprueft bei
    # jedem Heartbeat irgendeines Hosts - ein Host, der nie wiederkommt,
    # meldet sich ja gerade nicht selbst.
    if zustand == "rest":
        try:
            rest_seit = ensure_utc(datetime.fromisoformat(stand.get("rest_seit") or ""))
        except (TypeError, ValueError):
            stand["rest_seit"] = jetzt.isoformat()
            _install_roll_schreiben(session, stand)
            rest_seit = jetzt
        if (jetzt - rest_seit).total_seconds() >= INSTALL_REST_FRIST and stand.get("offen"):
            stand["ausgelassen"] = sorted(set(stand.get("ausgelassen") or [])
                                          | set(stand["offen"]))
            stand["offen"] = []
            stand["zustand"] = "done"
            _install_roll_schreiben(session, stand)
            # Sichtbar machen, wer ohne Installation geblieben ist - mit
            # Namen, eine Nummer sagt im Betrieb niemandem etwas (Review M6).
            namen = []
            for hid in stand["ausgelassen"]:
                h = session.get(Host, hid)
                namen.append(h.hostname if h else f"#{hid}")
            audit(session, "system", "install.rollout_ausgelassen",
                  kurz(", ".join(namen) + " nach 24 Stunden ohne Installation "
                       "aus der Staffelung genommen", AUDIT_DETAIL_MAX))
            return

    # Ein Pilot, der sich nie wieder meldet, haelt die Staffelung sonst fuer
    # immer in der Pilotphase - sein eigener Zweig laeuft nur bei seinem
    # eigenen Heartbeat (Review M5). Nach derselben Frist wie beim Rest
    # endet sie als gescheitert.
    if zustand == "pilot" and host.id != stand.get("pilot"):
        try:
            begin = ensure_utc(datetime.fromisoformat(stand.get("begin") or ""))
        except (TypeError, ValueError):
            stand["begin"] = jetzt.isoformat()
            _install_roll_schreiben(session, stand)
            begin = jetzt
        if (jetzt - begin).total_seconds() >= INSTALL_REST_FRIST:
            stand["zustand"] = "failed"
            _install_roll_schreiben(session, stand)
            pilot = session.get(Host, stand.get("pilot"))
            audit(session, "system", "install.rollout_pilot_stumm",
                  f"Pilot {pilot.hostname if pilot else stand.get('pilot')} hat "
                  "sich 24 Stunden nicht gemeldet - Staffelung beendet")
            return

    if zustand == "rest" and host.id in (stand.get("offen") or []):
        grund = install_ablehnung(host, _install_system(), session)
        if grund is None:
            _install_auftrag(session, host, _install_system().name)
            stand["offen"].remove(host.id)
        elif grund[0] == 422:
            stand["offen"].remove(host.id)  # kein Windows-Host, wird es nie
        if not stand["offen"]:
            stand["zustand"] = "done"
        _install_roll_schreiben(session, stand)


@app.get("/api/v1/agent/install-package")
def agent_install_package(x_agent_token: str = Header(...),
                          session: Session = Depends(get_session)):
    """
    Erklaerung und Signatur zum signierten Windows-MSI (Installationsweg).

    Getrennt vom MSI selbst: der Agent prueft zuerst die Signatur und
    holt die 18 MB erst danach. Pruefen tut ausschliesslich der Agent -
    der Server kann ihm kein Paket unterschieben, das der Herausgeber
    nicht signiert hat.
    """
    erk, sig, _ = _install_dateien(host_by_token(x_agent_token, session))
    try:
        return {"erklaerung": erk.read_text(encoding="utf-8"),
                "signatur": sig.read_text(encoding="ascii")}
    except (OSError, UnicodeDecodeError):
        raise HTTPException(404, "Kein signiertes Windows-Paket im Release")


@app.get("/api/v1/agent/install-package/msi")
def agent_install_package_msi(x_agent_token: str = Header(...),
                              session: Session = Depends(get_session)):
    _, _, msi = _install_dateien(host_by_token(x_agent_token, session))
    return FileResponse(msi, media_type="application/octet-stream",
                        filename=msi.name)


@app.post("/api/v1/hosts/{host_id}/jobs", response_model=JobRead,
          dependencies=[Depends(require_login)])
def create_job(
    host_id: Kennung, payload: JobCreate, request: Request,
    who: Principal = Depends(require_login),
    session: Session = Depends(get_session),
):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    if host.approval_state != ApprovalState.approved:
        raise HTTPException(400, "Host ist nicht freigegeben")

    # Wer darf was ausloesen (F-22)
    #
    # Bis 0.37.6 hing die Route nur an require_login: jedes angemeldete
    # Konto konnte auf jedem Host jede Auftragsart anlegen. Beim Neustart
    # war das besonders bitter, weil die Route unten selbst manual=True
    # setzt und damit Wartungsfenster UND Neustartrichtlinie uebergeht.
    #
    # Scan und Patch bleiben fuer jeden Angemeldeten - das ist der Alltag.
    #
    # Geprueft wird die WIRKUNG, nicht die Bezeichnung (F-30 der Pruefung
    # vom 2026-08-31). Bis 0.37.9 hing die Pruefung an job_type == reboot.
    # Ein Patch-Auftrag mit reboot_after setzt weiter unten aber genau
    # dieselben Flaggen - reboot_if_needed und manual - und startet den
    # Host damit ebenso neu, an Wartungsfenster und Richtlinie vorbei.
    # Die Rechteschranke aus 0.37.7 stand also nur vor einer von zwei
    # Tueren. Gefunden wurde es nicht, weil reboot_after weder in der
    # Oberflaeche noch in einer Testreihe vorkam.
    #
    # Wer hier eine dritte Tuer einbaut, gehoert in diese Liste. Der Test
    # dazu steht in roles-test.py und zaehlt die Wege ab, nicht die
    # Auftragsarten.
    will_neustarten = (
        payload.job_type == JobType.reboot
        or (payload.job_type == JobType.patch and payload.reboot_after)
    )
    if will_neustarten and not who.may_reboot:
        raise HTTPException(
            403,
            "Dieses Konto darf keine Neustarts ausloesen. Ein Administrator "
            "kann das Recht in der Benutzerverwaltung vergeben.",
        )
    # Die Selbstaktualisierung ist keine Bedienhandlung. Sie laeuft
    # automatisch beim Heartbeat und von Hand ueber die Einstellungen -
    # beide Wege gehen ueber _queue_selfupdate() und achten dabei auf
    # Staffelung und schon offene Auftraege. Ueber diese Route umgeht man
    # beides, deshalb hier nur fuer Administratoren.
    if payload.job_type == JobType.selfupdate and not who.is_admin:
        raise HTTPException(403, "Nur fuer Administratoren")

    # Installationsweg: ein MSI, das SYSTEM ausfuehrt. Jede Ablehnung steht
    # im Pruefprotokoll, nicht nur die Anlage - wer es versucht hat, soll
    # nachlesbar sein.
    if payload.job_type == JobType.install:
        grund = install_ablehnung(host, who, session)
        if grund:
            audit(session, who.name, "job.install.abgelehnt",
                  f"{host.hostname}: {grund[1]}", request)
            session.commit()
            raise HTTPException(grund[0], grund[1])

    # Sofort-Auftraege nur fuer Hosts, die gerade erreichbar sind.
    #
    # Ein von Hand angelegter Scan oder Patch blieb bei einem Host, der
    # offline war, bis zu JOB_MAX_WAIT (sieben Tage) auf "pending" und lief
    # beim Wiederkommen nachtraeglich - mehrere Klicks stauten sich, und
    # ein alter Patch-Auftrag installierte veraltete Updates. Jetzt wird er
    # gar nicht erst angelegt.
    #
    # Eingeplante Auftraege (scheduled_at) bleiben erlaubt: dort ist das
    # Warten gewollt, und expires_at begrenzt es. Neustart hat seine eigene
    # kurze Frist und bleibt unberuehrt.
    #
    # Ein Termin, der schon vorbei ist, ist keiner: der Auftrag waere sofort
    # faellig und wuerde ebenso warten. Er zaehlt als Sofort-Auftrag.
    #
    # Die Pruefung steht NACH der Rechtepruefung: ob ein Konto ohne
    # Neustart-Recht abgewiesen wird, darf nicht davon abhaengen, ob der
    # Host gerade online ist.
    if (payload.job_type in (JobType.scan, JobType.patch)
            and (payload.scheduled_at is None
                 or ensure_utc(payload.scheduled_at) <= utcnow())
            and not host_ist_online(host, utcnow())):
        raise HTTPException(
            409,
            "Host ist offline"
            + (f" (letzte Meldung {host.last_seen:%d.%m. %H:%M} UTC)"
               if host.last_seen else " (noch nie gemeldet)")
            + ". Auftrag nicht angelegt.")

    # Was der Aufrufer an params mitschicken darf - und sonst nichts.
    #
    # 'params' war ein freies dict, aus dem das Backend anschliessend
    # seine EIGENEN Steuerflaggen liest: manual, skip_downtime,
    # allow_without_downtime, allow_partial_downtime, reboot_if_needed,
    # source_area_id, followup. Jede dieser Bremsen liess sich damit vom
    # Aufrufer abschalten - Massenzuweisung in den Steuerkanal des
    # Auftrags (F-22). Sie werden weiter unten gesetzt, aber vom Backend,
    # nicht vom Aufrufer.
    #
    # Weisse Liste statt schwarzer: eine neue Flagge im Backend ist damit
    # von sich aus zu, und nicht erst, wenn jemand daran denkt.
    #
    # Uebrig bleibt genau ein Wert, den die Oberflaeche wirklich schickt:
    # source_area_id bei Sammelauftraegen ueber einen Bereich. Er
    # entscheidet in agent_pre_reboot(), wessen Checkmk-Verknuepfung die
    # Downtime bekommt - deshalb wird er unten gegen den Host geprueft
    # und nicht einfach uebernommen.
    ERLAUBTE_PARAMS = {"source_area_id"}
    params = {k: v for k, v in (payload.params or {}).items()
              if k in ERLAUBTE_PARAMS}

    # Ein Bereich, dem dieser Host gar nicht angehoert, waere das Ausleihen
    # einer fremden Downtime-Einstellung - bis hin zu einem Bereich mit
    # checkmk_downtime_all. Der Sammelauftrag der Oberflaeche schickt immer
    # den eigenen Bereich des Hosts; alles andere ist keine Bedienung.
    if "source_area_id" in params:
        try:
            gewaehlt = int(params["source_area_id"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Ungueltiger Bereich")
        if gewaehlt != (host.area_id or 0):
            raise HTTPException(
                400, "Der Host gehoert nicht zu diesem Bereich")
        params["source_area_id"] = gewaehlt

    # Manueller oder geplanter Neustart: Richtlinie und Wartungsfenster
    # werden umgangen, die Downtime nur auf ausdruecklichen Wunsch.
    if payload.job_type == JobType.reboot:
        params.setdefault("manual", True)
        params.setdefault("downtime_minutes", host.downtime_minutes)
        if not payload.set_downtime:
            params["skip_downtime"] = True
        if not has_downtime_target(host):
            params.setdefault("allow_without_downtime", True)

    # Pruefen und, wenn etwas gefunden wird, gleich patchen. Der Vermerk
    # haengt am Scan-Auftrag; den Patch-Auftrag legt agent_report() an,
    # sobald das Ergebnis da ist - vorher weiss niemand, ob es ueberhaupt
    # etwas zu patchen gibt.
    #
    # Keine neue Tuer zum Neustart: der daraus entstehende Patch-Auftrag
    # bekommt reboot_if_needed=False fest verdrahtet. Deshalb reicht hier
    # das Patch-Recht, das jeder Angemeldete hat.
    if payload.job_type == JobType.scan and payload.patch_after:
        params["patch_after"] = True

    # Patch-Auftrag mit ausdruecklichem Neustartwunsch. 'manual' uebergeht
    # Richtlinie und Wartungsfenster - beides waere hier falsch, weil der
    # Zeitpunkt bewusst gewaehlt wurde.
    if payload.job_type == JobType.patch and payload.reboot_after:
        params["reboot_if_needed"] = True
        params.setdefault("manual", True)
        params.setdefault("downtime_minutes", host.downtime_minutes)
        if not payload.set_downtime:
            params["skip_downtime"] = True
        if not has_downtime_target(host):
            params.setdefault("allow_without_downtime", True)

    scheduled = payload.scheduled_at
    if scheduled is not None:
        # Mit Zeitzone weiterrechnen, wie ueberall sonst. Frueher wurde sie
        # hier abgestreift; der Vergleich mit utcnow() warf dann einen
        # TypeError und jeder eingeplante Neustart endete in einem 500.
        # Das Frontend sendet toISOString(), also immer mit Zeitzone -
        # der Fehler trat damit bei jedem Versuch auf.
        scheduled = ensure_utc(scheduled)
        if scheduled <= utcnow() - timedelta(minutes=1):
            raise HTTPException(400, "Der Zeitpunkt liegt in der Vergangenheit")

    # Dieselbe Obergrenze wie in set_downtime (F-31 der Pruefung vom
    # 2026-08-31). Sie stand bis 0.37.9 nur dort, und agent_pre_reboot
    # reicht den Wert von hier unveraendert an Checkmk weiter - ueber
    # diesen Weg liessen sich die neun Jahre also doch setzen, und noch
    # dazu ohne Eintrag 'downtime.set' im Pruefprotokoll.
    #
    # Abweisen und nicht stillschweigend kappen: ein gekappter Wert sieht
    # aus wie ein angenommener.
    if payload.downtime_minutes is not None:
        if payload.downtime_minutes > DOWNTIME_MAX_MINUTES:
            raise HTTPException(
                400,
                f"Downtime ist auf {DOWNTIME_MAX_MINUTES // (24 * 60)} Tage "
                f"begrenzt.")
        params["downtime_minutes"] = max(1, payload.downtime_minutes)

    # Verfallszeitpunkt. Beim Neustart ist er kurz und heisst Nachlauf:
    # ein Neustart, der Tage spaeter im laufenden Betrieb nachgeholt
    # wird, ist genau das, was niemand will. Scan und Patch bekommen die
    # weite Frist aus JOB_MAX_WAIT - sie schaden spaeter nicht, aber
    # endlos warten sollen sie auch nicht.
    expires = None
    if payload.job_type == JobType.reboot:
        grace = payload.grace_minutes
        if grace is None:
            grace = 120 if scheduled else 10
        grace = max(1, min(grace, 7 * 24 * 60))
        base = scheduled or utcnow()
        expires = base + timedelta(minutes=grace)
        params["grace_minutes"] = grace
    elif payload.job_type in (JobType.scan, JobType.patch):
        expires = (scheduled or utcnow()) + JOB_MAX_WAIT
    elif payload.job_type == JobType.install:
        # Angelegt wird nur fuer Hosts, die gerade melden; abgeholt wird
        # beim naechsten Heartbeat. Eine Stunde genuegt - ein install, der
        # Tage spaeter beim Wiederkommen anliefe, ist genau der Fall, den
        # die Offline-Sperre ausschliesst.
        expires = utcnow() + timedelta(hours=1)

    job = Job(
        host_id=host_id,
        job_type=payload.job_type,
        params=params,
        scheduled_at=scheduled,
        expires_at=expires,
    )
    session.add(job)

    # Ins Pruefprotokoll. Es gab bisher keinen Eintrag dazu und im Job
    # steht kein Urheber - wer ein Produktivsystem zur Unzeit neu
    # gestartet hat, liess sich hinterher nicht feststellen (F-24).
    # BSI IT-Grundschutz OPS.1.1.3.A11 verlangt genau das: Aenderungen
    # durchgehend dokumentieren.
    audit(session, who.name, f"job.{payload.job_type.value}",
          host.hostname + (f" (geplant {scheduled:%d.%m. %H:%M})"
                           if scheduled else ""),
          request)
    session.commit()
    session.refresh(job)
    return job


@app.get("/api/v1/jobs/{job_id}/log", dependencies=[Depends(require_login)])
def job_log(
    job_id: Kennung,
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    """
    Liest das Auftragsprotokoll ab 'offset'. Die Oberflaeche fragt im
    Sekundentakt und haengt nur das Neue an.
    """
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Auftrag nicht gefunden")
    data = joblog.read(job_id, offset)
    return {
        **data,
        "state": job.state.value,
        "job_type": job.job_type.value,
        "progress": (job.params or {}).get("progress"),
        "running": job.state == JobState.running,
        "error": job.error,
        "started_at": ensure_utc(job.started_at),
        "finished_at": ensure_utc(job.finished_at),
    }


@app.get("/api/v1/jobs/active", dependencies=[Depends(require_login)])
def active_jobs(session: Session = Depends(get_session)):
    """Laufende Auftraege, damit die Uebersicht sie kennzeichnen kann."""
    jobs = session.exec(
        select(Job).where(Job.state == JobState.running).order_by(Job.started_at)
    ).all()
    return [
        {
            "id": j.id,
            "host_id": j.host_id,
            "job_type": j.job_type.value,
            "progress": (j.params or {}).get("progress"),
            "started_at": ensure_utc(j.started_at),
        }
        for j in jobs
    ]


@app.get("/api/v1/jobs/last", dependencies=[Depends(require_login)])
def last_jobs(session: Session = Depends(get_session)):
    """
    Der zuletzt abgeschlossene Auftrag je Host, fuer die dritte Zeile in der
    Uebersicht ("Letzte Pruefung/Letztes Update/Letzter Neustart um ...").

    Nur done/failed zaehlen als tatsaechliche Aktion - ein abgebrochener
    (cancelled) Auftrag ist keine. finished_at fehlt in einem seltenen Pfad
    (eine Selbstaktualisierung, die per Notiz nachtraeglich als
    fehlgeschlagen markiert wird, ohne den Zeitstempel zu setzen) - dann
    created_at als Behelf, sonst faellt der Auftrag beim Sortieren ans Ende
    und wuerde nie als der juengste erkannt.

    Sortiert wird in SQL und nur so weit gelesen, bis jeder Host einmal
    vorkommt (F-38 der Pruefung vom 2026-08-31). Bis 0.37.9 stand hier
    ein select(Job) OHNE limit: jeder Aufruf las die vollstaendige
    Auftragstabelle samt der Spalten log und result in den Speicher und
    sortierte in Python. Die Oberflaeche fragt diese Route laufend ab,
    und die Tabelle waechst mit der Laufzeit - list_jobs (le=500) und
    list_audit (le=1000) machen es richtig, hier fehlte es.
    """
    # Naive UTC-Zeitstempel in fester Breite: die Sortierung in SQLite
    # stimmt mit der zeitlichen ueberein (siehe UTCDateTime).
    zeitpunkt = func.coalesce(Job.finished_at, Job.created_at)

    # Grosszuegig, aber endlich. Es geht um den juengsten Auftrag je Host;
    # 50 je Host reichen auch dann, wenn ein einzelner Host viel Betrieb
    # hatte, und die Schleife bricht ohnehin ab, sobald alle Hosts drin
    # sind.
    hosts = session.exec(select(func.count(Host.id))).one()
    grenze = max(500, (hosts or 0) * 50)

    zeilen = session.exec(
        select(Job.host_id, Job.job_type, Job.state, zeitpunkt)
        .where(Job.state.in_([JobState.done, JobState.failed]))
        .order_by(zeitpunkt.desc())
        .limit(grenze)
    ).all()

    gesehen = set()
    ergebnis = []
    for host_id, job_type, state, wann in zeilen:
        if host_id in gesehen:
            continue
        gesehen.add(host_id)
        ergebnis.append({
            "host_id": host_id,
            "job_type": job_type.value,
            "state": state.value,
            "finished_at": ensure_utc(wann),
        })
        if hosts and len(gesehen) >= hosts:
            break
    return ergebnis


@app.delete("/api/v1/jobs/{job_id}", dependencies=[Depends(require_login)])
def cancel_job(job_id: Kennung, request: Request,
               who: Principal = Depends(require_login),
               session: Session = Depends(get_session)):
    """Bricht einen wartenden Auftrag ab. Laufende bleiben unberuehrt."""
    job = session.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Auftrag nicht gefunden")
    if job.state != JobState.pending:
        raise HTTPException(
            400,
            f"Auftrag ist im Zustand '{job.state.value}' und laesst sich nicht "
            f"mehr abbrechen.",
        )
    job.state = JobState.cancelled
    job.finished_at = utcnow()
    session.add(job)
    # F-24: bis 0.37.7 stand hier kein Eintrag. Wer einen geplanten
    # Sicherheitspatch oder Neustart abgebrochen hat, war hinterher nicht
    # feststellbar - im Job steht kein Urheber.
    host = session.get(Host, job.host_id)
    audit(session, who.name, "job.cancel",
          f"{job.job_type.value} auf {host.hostname if host else job.host_id}",
          request)
    session.commit()
    return {"ok": True}


@app.get("/api/v1/jobs", response_model=list[JobRead],
         dependencies=[Depends(require_login)])
def list_jobs(
    host_id: Optional[KennungAbfrage] = None,
    # ge=1 stand hier nicht (F-53 der Pruefung vom 2026-09-03). SQLite
    # behandelt ein negatives LIMIT als "keine Grenze" - limit=-1 lieferte
    # also ALLE Auftraege und hob genau die Schranke auf, die F-38
    # eingezogen hat. Nachgemessen: limit=5 gab 5 Zeilen, limit=-1 gab
    # alle. Kein Fehler, keine Meldung, nur eine wirkungslose Obergrenze.
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
):
    # Abgelaufene Auftraege auch dann kennzeichnen, wenn sich der Host gar
    # nicht mehr meldet - sonst stuenden sie ewig als "wartet" in der Liste.
    now = utcnow()
    stale = session.exec(
        select(Job).where(
            Job.state == JobState.pending,
            Job.expires_at != None,          # noqa: E711
            Job.expires_at <= now,
        )
    ).all()
    for job in stale:
        job.state = JobState.cancelled
        job.finished_at = now
        # Denselben Grund wie der Heartbeat, aus derselben Funktion.
        #
        # Hier stand bis 0.49.0 eine zweite, selbst gebaute Fassung des
        # Textes - und zwar nur mit dem Nachlauf-Zweig. Ein verfallener
        # Patch- oder Scan-Auftrag hat kein grace_minutes und bekam
        # dadurch "Nachlauf None Minuten", waehrend der Heartbeat fuer
        # denselben Auftrag die Frist nannte. Welcher der beiden Texte in
        # der Oberflaeche stand, entschied allein, wer zuerst dran war:
        # die Auftragsliste oder der naechste Heartbeat des Hosts.
        #
        # Genau dafuer hat verfallsgrund() seine zwei Zweige. Ein Wert an
        # zwei Stellen, von denen nur eine die Korrektur hat - F-12/F-14
        # in Reinform. Deshalb steht der Text nur noch dort.
        job.error = verfallsgrund(job)
        session.add(job)
    if stale:
        session.commit()

    stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
    if host_id:
        stmt = stmt.where(Job.host_id == host_id)
    return session.exec(stmt).all()


# ======================================================================
# Checkmk
# ======================================================================
@app.post("/api/v1/checkmk/config")
async def set_checkmk_config(
    payload: CheckmkConfig, request: Request,
    who: Principal = Depends(require_admin),
    session: Session = Depends(get_session),
):
    if not is_configured():
        raise HTTPException(
            500,
            "CO37_SECRET_KEY ist nicht gesetzt. Das Automation-Secret "
            "wird nicht im Klartext gespeichert.",
        )

    # Leere URL heisst: Checkmk trennen. Es gibt keinen eigenen Knopf
    # dafuer - wer die Adresse leert und speichert, will keins mehr.
    # Keine Verbindungspruefung, Site/Benutzer/Secret der Anfrage werden
    # nicht beachtet. Die Verknuepfungen an Hosts und Bereichen bleiben
    # stehen; sie sind ohne Anbindung nur unsichtbar und nach erneutem
    # Verbinden wieder da.
    if not payload.url.strip():
        for key in ("cmk_url", "cmk_site", "cmk_user", "cmk_secret",
                    "cmk_verify_ssl"):
            row = session.get(Setting, key)
            if row:
                session.delete(row)
        audit(session, who.name, "checkmk.getrennt",
              "Checkmk-Anbindung entfernt", request)
        session.commit()
        return {"configured": False}

    secret = payload.secret
    if not secret:
        # F-25: das gespeicherte Secret wird NUR gegen die gespeicherte
        # Adresse geschickt.
        #
        # Vorher nahm die Route jede Adresse entgegen und haengte das
        # Secret als "Authorization: Bearer <user> <secret>" daran. Die
        # Schnittstelle gibt das Secret bewusst nie zurueck (checkmk_status
        # liefert nur secret_set) - ueber diesen Weg liess es sich im
        # Klartext an eine selbst gewaehlte Adresse zustellen. Nebenbei war
        # es ein Portscanner mit angehaengtem Geheimnis gegen alles, was
        # der Server erreicht.
        #
        # Eine neue Adresse zu pruefen bleibt moeglich - dann gehoert das
        # Secret mitgeschickt.
        gespeichert = _setting(session, "cmk_url", "")
        if payload.url.rstrip("/") != gespeichert.rstrip("/"):
            raise HTTPException(
                400,
                "Fuer eine andere Adresse muss das Automation-Secret "
                "mitgegeben werden. Das gespeicherte wird nur an die "
                "hinterlegte Adresse geschickt.",
            )
        secret = decrypt(_setting(session, "cmk_secret"))
        if not secret:
            raise HTTPException(400, "Kein Automation-Secret hinterlegt")

    # Der Aufbau steht MIT im try: seit F-54 kann schon er scheitern, wenn
    # Benutzer oder Secret nicht in eine HTTP-Kopfzeile passen. Ausserhalb
    # waere das wieder ein 500.
    try:
        probe = CheckmkClient(
            payload.url, payload.site, payload.user, secret, payload.verify_ssl
        )
        info = await probe.test_connection()
    except CheckmkError as exc:
        raise HTTPException(400, f"Verbindung fehlgeschlagen: {exc}")

    try:
        stored = encrypt(secret)
    except CryptoNotConfigured as exc:
        raise HTTPException(500, str(exc))

    for key, value in {
        "cmk_url": payload.url,
        "cmk_site": payload.site,
        "cmk_user": payload.user,
        "cmk_secret": stored,
        "cmk_verify_ssl": "true" if payload.verify_ssl else "false",
    }.items():
        row = session.get(Setting, key)
        if row:
            row.value = value
        else:
            row = Setting(key=key, value=value)
        session.add(row)
    audit(session, who.name, "checkmk.config",
          f"{payload.url} Site {payload.site} als {payload.user}", request)
    session.commit()
    return info


@app.get("/api/v1/checkmk/status", dependencies=[Depends(require_admin)])
async def checkmk_status(session: Session = Depends(get_session)):
    """
    Zustand und gespeicherte Zugangsdaten - ohne das Secret. Damit kann die
    Oberflaeche die Felder vorbelegen, statt leer zu erscheinen.
    """
    stored = {
        "url": _setting(session, "cmk_url"),
        "site": _setting(session, "cmk_site"),
        "user": _setting(session, "cmk_user"),
        "verify_ssl": _setting(session, "cmk_verify_ssl", "true") == "true",
        # Nur ob eines hinterlegt ist, nie der Wert selbst
        "secret_set": bool(_setting(session, "cmk_secret")),
    }

    if not is_configured():
        return {"configured": False, "key_missing": True, "stored": stored}
    cmk = get_checkmk(session)
    if not cmk:
        return {"configured": False, "stored": stored}
    try:
        return {"configured": True, "stored": stored, **await cmk.test_connection()}
    except CheckmkError as exc:
        return {"configured": True, "ok": False, "error": str(exc), "stored": stored}


@app.get("/api/v1/checkmk/hosts", dependencies=[Depends(require_admin)])
async def checkmk_hosts(session: Session = Depends(get_session)):
    cmk = get_checkmk(session)
    if not cmk:
        raise HTTPException(400, "Checkmk nicht konfiguriert")
    try:
        return await cmk.list_hosts()
    except CheckmkError as exc:
        raise HTTPException(502, str(exc))


# ----------------------------------------------------------------------
# Downtime von Hand
# ----------------------------------------------------------------------
@app.get("/api/v1/hosts/{host_id}/downtime", dependencies=[Depends(require_login)])
async def get_downtimes(host_id: Kennung, session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    if not has_downtime_target(host):
        return {"downtimes": [], "reason": "Keine Checkmk-Hosts verknuepft"}
    cmk = get_checkmk(session)
    if not cmk:
        return {"downtimes": [], "reason": "Checkmk nicht konfiguriert"}
    # Bewusst nur die verknuepften Hosts abfragen, auch bei gesetztem Flag:
    # eine Abfrage pro Host waere sonst ein Aufruf je Checkmk-Host, nur um
    # eine Anzeige zu fuellen.
    out = []
    for name in (host.checkmk_hosts or []):
        try:
            out.extend(await cmk.list_downtimes(host_name=name))
        except CheckmkError:
            continue
    return {"downtimes": out}


@app.post("/api/v1/hosts/{host_id}/downtime", dependencies=[Depends(require_login)])
async def set_downtime(
    host_id: Kennung, payload: DowntimeRequest, request: Request,
    who: Principal = Depends(require_login),
    session: Session = Depends(get_session),
):
    """
    Setzt eine Downtime auf allen verknuepften Checkmk-Hosts.
    Entweder 'minutes' ab jetzt oder 'start'/'end' als Zeitspanne.
    """
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    if not has_downtime_target(host):
        raise HTTPException(400, "Keine Checkmk-Hosts verknuepft")
    cmk = get_checkmk(session)
    if not cmk:
        raise HTTPException(400, "Checkmk nicht konfiguriert")

    if payload.start and payload.end:
        if payload.end <= payload.start:
            raise HTTPException(400, "Ende liegt vor dem Beginn")
        minutes = int((payload.end - payload.start).total_seconds() // 60)
        if minutes < 1:
            raise HTTPException(400, "Zeitspanne ist kuerzer als eine Minute")
    else:
        minutes = payload.minutes or host.downtime_minutes
        if minutes < 1:
            raise HTTPException(400, "Dauer muss mindestens eine Minute betragen")

    # Nach oben war die Dauer unbegrenzt - "minutes": 5000000 sind rund
    # neun Jahre, und das Monitoring waere fuer diesen Host so lange blind.
    # Eine Woche ist grosszuegig fuer jedes Wartungsfenster und begrenzt
    # den Schaden eines Vertippers wie eines Missbrauchs.
    if minutes > DOWNTIME_MAX_MINUTES:
        raise HTTPException(
            400,
            f"Downtime ist auf {DOWNTIME_MAX_MINUTES // (24 * 60)} Tage "
            f"begrenzt.")

    try:
        targets = await downtime_targets(host, cmk)
    except CheckmkError as exc:
        raise HTTPException(502, f"Checkmk-Hosts nicht abrufbar: {exc}")
    if not targets:
        raise HTTPException(400, "Kein Checkmk-Host ermittelt")

    res = await cmk.set_downtime_multi(
        targets, minutes=minutes, comment=payload.comment
    )
    if res["failed"] and not res["ok"]:
        raise HTTPException(502, f"Downtime fehlgeschlagen: {res['failed']}")
    # F-24: das Stummschalten des Monitorings gehoert protokolliert.
    audit(session, who.name, "downtime.set",
          f"{host.hostname}: {minutes} min auf {len(res['ok'])} Checkmk-Hosts",
          request)
    session.commit()
    return res


@app.delete("/api/v1/hosts/{host_id}/downtime", dependencies=[Depends(require_login)])
async def clear_downtime(host_id: Kennung, request: Request,
                         who: Principal = Depends(require_login),
                         session: Session = Depends(get_session)):
    host = session.get(Host, host_id)
    if not host:
        raise HTTPException(404, "Host nicht gefunden")
    if not has_downtime_target(host):
        raise HTTPException(400, "Keine Checkmk-Hosts verknuepft")
    cmk = get_checkmk(session)
    if not cmk:
        raise HTTPException(400, "Checkmk nicht konfiguriert")
    try:
        targets = await downtime_targets(host, cmk)
    except CheckmkError as exc:
        raise HTTPException(502, f"Checkmk-Hosts nicht abrufbar: {exc}")
    res = await cmk.remove_downtime_multi(targets)
    # F-24: das Aufheben ebenso. Waehrend eines geplanten Wartungslaufs
    # loest es Alarme aus - auch das gehoert zuordenbar.
    audit(session, who.name, "downtime.clear", host.hostname, request)
    session.commit()
    return res


# ======================================================================
# Agent-Pakete
# ======================================================================
def paket_version(dateiname: str) -> str:
    """
    Zieht die Agent-Version aus einem Paketdateinamen.

    Die drei Formate benennen dieselbe Version unterschiedlich:

        co37-agent_0.37.27_all.deb          -> 0.37.27
        co37-agent-0.37.27-1.noarch.rpm     -> 0.37.27
        co37-agent-0.37.27.msi              -> 0.37.27

    Beim RPM folgen hinter der Version noch Release und Architektur,
    beide mit Bindestrich abgetrennt. Ohne diese Zerlegung meldete die
    Oberflaeche "0.37.27-1.noarch", verglich das mit der Version der
    ausgelieferten agent.py und zeigte bei jedem Bau eine Abweichung an,
    die keine ist.

    Eigene Funktion, damit sie ohne laufendes Backend geprueft werden
    kann - eine Zeichenkettensuche im Quelltext beweist hier nichts.
    """
    stamm = Path(dateiname).stem.replace("_all", "")
    ver = stamm.replace("co37-agent", "").strip("-_")
    if dateiname.endswith(".rpm"):
        ver = ver.split("-")[0]
    return ver


@app.get("/api/v1/packages", dependencies=[Depends(require_admin)])
def list_packages():
    """
    Zeigt je ein .deb, ein .rpm und ein .msi: das jeweils zuletzt gebaute.

    Das .rpm ist EIN Paket fuer beide RPM-Familien - Red Hat, Oracle,
    Rocky, AlmaLinux und SUSE. Es ist noarch und haengt nur an python3,
    python3-requests und python3-cryptography; diese drei Namen loesen
    auf beiden Familien auf. Ein getrenntes Paket je Familie waere ein
    zweites Produkt ohne Gegenwert.

    Es wird bewusst nichts geloescht. Eine frueherer Entwurf entfernte alle
    Pakete, deren Version nicht zur ausgelieferten agent.py passte. Weichen
    Benennung und erwartete Version aus irgendeinem Grund voneinander ab -
    etwa weil build_packages.sh aus einer aelteren Fassung stammt -, wurden
    damit frisch gebaute Pakete geloescht. Aufraeumen ist Sache von
    build_packages.sh, das seine eigenen Altbestaende entfernt.

    Passt die Version eines Pakets nicht zur agent.py, wird das gemeldet
    statt stillschweigend behoben.
    """
    want = agent_source_version()
    result = {"agent_version": want, "linux": None, "rpm": None,
              "windows": None, "mismatch": []}

    pkg_dir = paketverzeichnis()
    if not pkg_dir.is_dir():
        return result

    def info(f):
        ver = paket_version(f.name)
        return {
            "name": f.name,
            "version": ver,
            "matches": ver == want,
            "size": f.stat().st_size,
            "built_at": ensure_utc(from_timestamp(f.stat().st_mtime)),
        }

    for suffix, key in ((".deb", "linux"), (".rpm", "rpm"), (".msi", "windows")):
        found = [f for f in pkg_dir.glob(f"co37-agent*{suffix}") if f.is_file()]
        if not found:
            continue
        # Das zuletzt gebaute gewinnt - unabhaengig von der Benennung
        newest = max(found, key=lambda f: f.stat().st_mtime)
        data = info(newest)
        result[key] = data
        if not data["matches"]:
            result["mismatch"].append(
                f"{data['name']} traegt Version {data['version']}, "
                f"die ausgelieferte agent.py meldet {want}. "
                f"Vermutlich stammt build_packages.sh aus einer aelteren Fassung."
            )
        # Aeltere Dateien nur melden, nicht anfassen
        older = [f.name for f in found if f != newest]
        if older:
            result.setdefault("older", []).extend(older)

    return result


# Die Anforderung schreibt das Backend (Eingang), den Stand der Watcher
# (Ausgang, nur fuer root beschreibbar). Siehe den Kopf von
# update_watcher.py - bis 0.37.5 lag beides in einem Verzeichnis, das co37
# gehoert, und war damit eine Rechteausweitung nach root (F-18).
BUILD_REQUEST = DATA_DIR / "update" / "build_request.json"
# STATE_DIR steht ganz oben, bei DATA_DIR.
BUILD_STATUS = STATE_DIR / "build_status.json"
# Wo der Stand bis 0.37.5 lag. Nur noch zum Lesen, fuer die eine Runde,
# in der ein alter Watcher noch dorthin geschrieben hat.
BUILD_STATUS_ALT = DATA_DIR / "update" / "build_status.json"
WATCHER_INFO = STATE_DIR / "watcher.json"
WATCHER_INFO_ALT = DATA_DIR / "update" / "watcher.json"


def _lies_zustand(neu: Path, alt: Path) -> Optional[dict]:
    """Liest die juengere der beiden Dateien, oder None."""
    import json as _json
    kandidaten = []
    for pfad in (neu, alt):
        try:
            kandidaten.append((pfad.stat().st_mtime_ns, pfad))
        except OSError:
            continue
    if not kandidaten:
        return None
    try:
        return _json.loads(max(kandidaten)[1].read_text())
    except Exception:  # noqa: BLE001
        return None


# Muss VOR der Route /api/v1/packages/{name} stehen. Sonst faengt deren
# Pfadmuster diesen Aufruf ab und liefert 405, weil sie nur GET erlaubt.
@app.post("/api/v1/packages/build", dependencies=[Depends(require_admin)])
def request_package_build():
    """
    Fordert einen Neubau der Agent-Pakete an.

    Ausgefuehrt wird er vom Watcher als root - das Backend laeuft
    unprivilegiert und darf weder in sein Programmverzeichnis schreiben noch
    Fremdprogramme starten. Gleiche Trennung wie beim Systemupdate.
    """
    import json as _json

    if BUILD_REQUEST.exists():
        raise HTTPException(409, "Es laeuft bereits ein Paketbau.")

    BUILD_REQUEST.parent.mkdir(parents=True, exist_ok=True)
    BUILD_REQUEST.write_text(_json.dumps({
        "requested_at": utcnow().isoformat(),
    }))
    # Den Stand schreibt hier bewusst niemand mehr: das Verzeichnis, in das
    # der Watcher meldet, ist fuer diesen Prozess nicht beschreibbar - und
    # genau das ist der Zweck. 'requested' leitet package_build_status()
    # unten aus der Anforderung ab.
    return {"ok": True, "state": "requested"}


@app.get("/api/v1/packages/build-status", dependencies=[Depends(require_admin)])
def package_build_status():
    stand = _lies_zustand(BUILD_STATUS, BUILD_STATUS_ALT)

    # Solange die Anforderung liegt und der Watcher sie noch nicht
    # angenommen hat, ist der gemeldete Stand der des VORIGEN Baus. Ohne
    # diese Ableitung stuende in der Oberflaeche das alte Ergebnis, waehrend
    # der neue Bau schon angefordert ist - genau die irrefuehrende Anzeige,
    # die in 0.37.5 behoben wurde, nur andersherum.
    if BUILD_REQUEST.exists() and (stand or {}).get("state") != "running":
        return {"state": "requested",
                "log": [{"k": "pkg.log.running"}]}

    if stand is None:
        return {"state": "idle", "log": []}
    return stand


@app.get("/api/v1/packages/{name}")
def download_package(name: str, request: Request,
                     x_install_token: str = Header(default=""),
                     x_session: str = Header(default=""),
                     session: Session = Depends(get_session)):
    """
    Einzige Route, die ein Installations-Token akzeptiert.

    Ein frisch aufgesetzter Host kann sich nicht anmelden - er holt sein
    Paket mit einem Token ab, das ein Administrator kurz vorher erzeugt
    hat. Das Token laeuft nach Minuten ab und gilt fuer wenige Abrufe.

    Angemeldete Administratoren kommen weiterhin ohne Token durch, damit
    die Oberflaeche die Pakete anzeigen kann.
    """
    if not consume_install_token(x_install_token, session, request):
        # Kein gueltiges Token: dann muss es eine Anmeldung sein.
        #
        # Der Passwortzwang gilt hier genauso (F-39). Diese Route stellt
        # die Anmeldung selbst fest, statt an require_login zu haengen -
        # sie war deshalb die einzige, die daran vorbeilief.
        wer = authenticate(x_session, session, request)
        pw_zwang_pruefen(wer, request)
        mfa_zwang_pruefen(wer, request, session)
        require_admin(wer)

    if "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "Ungueltiger Name")
    path = paketverzeichnis() / name
    if not path.is_file():
        raise HTTPException(404, "Paket nicht vorhanden. Mit build_packages.sh erzeugen.")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@app.get("/api/v1/install-script", response_class=PlainTextResponse)
def install_script(request: Request, who: Principal = Depends(require_admin),
                   session: Session = Depends(get_session)):
    """
    Ein Shell-Skript, das den Agent auf einem Linux-Host einrichtet.

    Jeder Abruf erzeugt ein eigenes, kurzlebiges Installations-Token. Das
    Skript wird auf einem fremden Rechner ausgefuehrt und bleibt dort in
    der Verlaufsdatei stehen - was zurueckbleibt, soll nach Minuten
    wertlos sein.
    """
    base = public_base_url(request, session)
    key, _row = new_install_token(session, who.name)
    audit(session, who.name, "install-token.create", "ueber install-script", request)
    session.commit()
    return f"""#!/bin/sh
# CO-37 Agent - Einrichtung
set -e

if [ "$(id -u)" -ne 0 ]; then echo "Bitte als root ausfuehren."; exit 1; fi

SERVER="{base}"
TMP=$(mktemp -d)
cd "$TMP"

echo ">>> Lade Paket"
curl -fsSL "$SERVER/api/v1/packages/co37-agent_{update_manager.get_current_version()}_all.deb" \\
     -o agent.deb -H "X-Install-Token: {key}" || {{
  echo "Download fehlgeschlagen. Ist das Paket gebaut? (bash build_packages.sh)"
  exit 1
}}

echo ">>> Installiere"
CO37_SERVER="$SERVER" apt-get install -y ./agent.deb

cd / && rm -rf "$TMP"
echo
echo "Fertig. Der Host erscheint im Dashboard und wartet auf Freigabe."
"""


# ======================================================================
# Selbstpruefung
# ======================================================================
BASE_DIR = Path(__file__).resolve().parent.parent


def _read(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except Exception:  # noqa: BLE001
        return ""


@app.get("/api/v1/diagnostics", dependencies=[Depends(require_admin)])
def diagnostics():
    """
    Prueft, ob die Teile zusammenpassen.

    Hintergrund: Backend, Oberflaeche, Watcher, Bauskript und die
    Agent-Pakete werden zu unterschiedlichen Zeitpunkten ausgetauscht.
    Laufen sie auseinander, aeussert sich das in verwirrenden Symptomen -
    veraltete Pakete, alte Oberflaeche, ausbleibende Neubauten. Diese
    Pruefung nennt die Ursache statt der Wirkung.
    """
    version = update_manager.get_current_version()
    checks = []

    def add(name, ok, detail, fix=None):
        checks.append({"name": name, "ok": ok, "detail": detail, "fix": fix})

    # Oberflaeche
    fe = _read(BASE_DIR / "frontend" / "index.html", 2000)
    m = re.search(r"CO37_FRONTEND_VERSION:\s*([\w.]+)", fe)
    fe_ver = m.group(1) if m else None
    add("Oberflaeche", fe_ver == version,
        f"Oberflaeche {fe_ver or 'ohne Kennung'}, Backend {version}",
        None if fe_ver == version else
        "Die Oberflaeche wurde nicht mit ausgetauscht. Watcher-Protokoll pruefen: "
        "journalctl -u co37-watcher -n 40")

    # Watcher
    wt = _read(BASE_DIR / "update_watcher.py", 6000)
    wt_ok = "MANAGED_FILES" in wt
    add("Update-Watcher", wt_ok,
        "tauscht auch Dateien auf oberster Ebene aus" if wt_ok
        else "alte Fassung - tauscht nur backend/, frontend/ und agent/ aus",
        None if wt_ok else
        "Einmalig von Hand ersetzen: systemctl stop co37-watcher && "
        "unzip -o -j <paket>.zip update_watcher.py build_packages.sh "
        "build_release.sh setup.sh -d /opt/co37 && "
        "systemctl start co37-watcher")

    # Bauskript
    bp = _read(BASE_DIR / "build_packages.sh", 3000)
    bp_ok = "AGENT_VERSION" in bp
    add("Paket-Bauskript", bp_ok,
        "benennt Pakete nach der Agent-Version" if bp_ok
        else "alte Fassung - benennt Pakete nach backend/VERSION",
        None if bp_ok else "Wird mit dem Watcher zusammen ersetzt, siehe oben.")

    # wixl
    wixl = shutil.which("wixl") is not None
    add("wixl (Windows-Pakete)", wixl,
        "vorhanden" if wixl else "nicht installiert - es entsteht kein .msi",
        None if wixl else "apt install -y wixl")

    # Pakete
    want = agent_source_version()
    _pd = paketverzeichnis()
    pkgs = sorted(_pd.glob("co37-agent*")) if _pd.is_dir() else []
    names = [p.name for p in pkgs]
    has_deb = any(f"_{want}_" in n for n in names)
    has_msi = any(n.endswith(".msi") and want in n for n in names)
    stale = [n for n in names if want not in n]
    add("Linux-Paket", has_deb,
        f"vorhanden fuer {want}" if has_deb else f"kein Paket fuer Agent {want}",
        None if has_deb else "cd /opt/co37 && bash build_packages.sh")
    add("Windows-Paket", has_msi,
        f"vorhanden fuer {want}" if has_msi
        else ("kein Paket - wixl fehlt" if not wixl else f"kein Paket fuer Agent {want}"),
        None if has_msi else
        ("apt install -y wixl, danach: bash build_packages.sh" if not wixl
         else "cd /opt/co37 && bash build_packages.sh"))
    # Die Grundlage, gegen die der gemeldete Stand der Agent-Laufzeit
    # verglichen wird. Ohne sie steht jeder Host auf "unbekannt", und
    # unbekannt erzeugt an der Hostzeile planmaessig keinen Hinweis -
    # "alle aktuell" waere dann von "Vergleich nicht moeglich" nicht zu
    # unterscheiden. Deshalb hier, und nicht neben "Windows-Paket": das
    # ist eine andere Frage, auch wenn beide das Paket betreffen.
    _soll = paket_soll()
    add("Vergleichsgrundlage der Agent-Laufzeit", _soll is not None,
        f"Paket bringt Python {_soll['python']} und "
        f"{len(_soll['packages'])} Bibliotheken" if _soll
        else "packaging/build_msi.py oder agent/requirements.txt nicht "
             "auswertbar - der gemeldete Stand der Hosts wird nicht "
             "verglichen",
        None if _soll else
        "Beide Dateien pruefen: python3 tools/pin-hashes.py zeigt, ob "
        "sie lesbar sind.")
    # Der Laufzeitbefund der Hosts, und zwar getrennt von der Zeile
    # darueber: diese Pruefung braucht keine Vergleichsgrundlage, sie
    # gibt nur weiter, was die Hosts selbst gemeldet haben. Stehen hier
    # Hosts, fehlen dort Dateien aus dem Paket - der Fall vom
    # 2026-11-18, bei dem certifi/cacert.pem nach einem Upgrade weg war.
    try:
        with Session(engine) as _s:
            _hosts = _s.exec(select(Host)).all()
        _kaputt = [h.hostname for h in _hosts
                   if laufzeit_zustand(h)[0] == "unvollstaendig"]
        _lesbar = True
    except Exception:  # noqa: BLE001
        _kaputt, _lesbar = [], False
    add("Laufzeit der Windows-Agenten", _lesbar and not _kaputt,
        "kein Host meldet eine unvollstaendige Laufzeit" if _lesbar and not _kaputt
        else ("Datenbank nicht lesbar" if not _lesbar
              else "unvollstaendig bei: " + ", ".join(_kaputt[:10])),
        None if _lesbar and not _kaputt else
        "Auf dem Host reparieren: msiexec /fa <ProductCode> /qn "
        "REBOOT=ReallySuppress - den ProductCode aus der Registry lesen.")
    add("Keine veralteten Pakete", not stale,
        "aufgeraeumt" if not stale else f"veraltet: {', '.join(stale)}",
        None if not stale else "cd /opt/co37 && bash build_packages.sh")

    # Schluessel
    add("Verschluesselungsschluessel", is_configured(),
        "gesetzt" if is_configured() else "CO37_SECRET_KEY fehlt",
        None if is_configured() else
        "openssl rand -base64 48, in die systemd-Unit eintragen")

    return {
        "version": version,
        "agent_version": want,
        "frontend_version": fe_ver,
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
    }


# ======================================================================
# Health
# ======================================================================
def watcher_info() -> dict:
    """
    Liest die vom Watcher hinterlegte Kennung.

    Fehlt die Datei, laeuft eine Fassung vor 0.8.4 - oder gar keiner. Das ist
    kein Randfall: ein Watcher vor 0.4.3 tauscht nur backend/, frontend/ und
    agent/ aus. Er erneuert weder die Hilfsskripte noch sich selbst und kann
    daher aus eigener Kraft nie aktuell werden. Ohne diese Anzeige bleibt das
    unbemerkt, waehrend Korrekturen scheinbar wirkungslos verpuffen.
    """
    data = _lies_zustand(WATCHER_INFO, WATCHER_INFO_ALT)
    if data is None:
        return {
            "version": None,
            "ok": False,
            "hint": "Der Watcher meldet sich nicht. Entweder laeuft er nicht, "
                    "oder er stammt aus einer Fassung vor 0.8.4. Ein Watcher "
                    "vor 0.4.3 kann sich nicht selbst erneuern und muss "
                    "einmalig von Hand ersetzt werden.",
        }

    expected = update_manager.get_current_version()
    data["ok"] = True
    data["current"] = data.get("version") == expected
    if not data["current"]:
        data["hint"] = (
            f"Der Watcher meldet {data.get('version')}, das System steht auf "
            f"{expected}. Beim naechsten Update wird er mit erneuert."
        )
    return data


@app.get("/api/v1/watcher", dependencies=[Depends(require_admin)])
def watcher_status():
    return watcher_info()


# ======================================================================
# Anmeldung
# ======================================================================
class LoginIn(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    old_password: str
    new_password: str


class UserCreate(BaseModel):
    username: str
    password: str
    role: Role = Role.user
    # Vorgabe nein - wer das Recht will, hakt es ausdruecklich an.
    may_reboot: bool = False


class UserRechte(BaseModel):
    may_reboot: bool


class PasswordReset(BaseModel):
    new_password: str


# Mindestlaenge. Zwoelf statt der frueheren sechs.
#
# Sechs Zeichen sind fuer ein Konto, das auf der ganzen Flotte Auftraege
# als SYSTEM anlegen darf, zu wenig. Laenge wirkt dabei staerker als
# erzwungene Sonderzeichen - deshalb bewusst KEINE Komplexitaetsregeln,
# die treiben Menschen erfahrungsgemaess zu "Passwort1!".
#
# Gilt nur fuer NEUE Passwoerter. Bestehende bleiben gueltig, sonst
# sperrte ein Update jeden aus, dessen Passwort kuerzer ist.
MIN_PASSWORD_LEN = 12


def _check_password(pw: str):
    if len(pw) < MIN_PASSWORD_LEN:
        raise HTTPException(400, f"Passwort muss mindestens "
                                 f"{MIN_PASSWORD_LEN} Zeichen haben")


@app.post("/api/v1/login")
def login(payload: LoginIn, request: Request,
          session: Session = Depends(get_session)):
    ip = client_ip(request)

    # Ablehnen statt hinhalten. Naheliegend waere, eine fehlgeschlagene
    # Anmeldung ein paar Sekunden zu verzoegern - das ist hier schaedlich:
    # diese Route ist synchron, ein sleep blockiert einen Arbeiter aus dem
    # Threadpool. Mit ein paar Dutzend offenen Anfragen laege das Backend
    # lahm.
    wait = login_retry_after(ip)
    if wait is not None:
        raise HTTPException(
            429,
            f"Zu viele Fehlversuche von dieser Adresse. Erneut moeglich in "
            f"{wait // 60 + 1} Minuten.",
            headers={"Retry-After": str(wait)},
        )

    # Den Versuch zaehlen, BEVOR geprueft wird (F-36 der Pruefung vom
    # 2026-08-31).
    #
    # Bis 0.37.9 stand note_login_failure() erst hinter der
    # Passwortpruefung. Der Zaehler kannte damit nur ABGESCHLOSSENE
    # Versuche: gleichzeitig eintreffende Anfragen passierten die Schranke
    # oben alle, bevor eine von ihnen gezaehlt war. Fuenf gleichzeitige
    # Versuche kosteten also keinen einzigen Zaehlschritt, und dazwischen
    # liegen zwei scrypt-Aufrufe zu je 16 MiB in einer synchronen Route -
    # die belegt einen Arbeiter aus dem Threadpool, aus dem auch die
    # Agent-Routen bedient werden. Der Kommentar oben begruendet
    # ausfuehrlich, warum hier nicht verzoegert wird; derselbe Gedanke
    # gilt fuer den unbegrenzten Andrang vor dem Zaehler.
    #
    # Eine gelungene Anmeldung loescht den Zaehler unten wieder, wer sein
    # Passwort kennt merkt also nichts davon.
    versuche = note_login_failure(ip)

    user = session.exec(
        select(User).where(User.username == payload.username)
    ).first()

    # Auch bei unbekanntem Benutzer das Passwort pruefen, damit sich aus
    # der Antwortzeit nicht ablesen laesst, welche Namen es gibt. Der
    # Vergleichs-Hash steht fest und wird NICHT hier gebildet - sonst
    # laeuft scrypt zweimal und die Antwortzeit verraet gerade das, was
    # sie verbergen soll (F-37, siehe BLIND_HASH).
    stored = user.password_hash if user else BLIND_HASH
    ok = verify_password(payload.password, stored)

    if not user or not ok or user.disabled:
        fails = versuche
        audit(session, payload.username or "?", "login.failed",
              "Benutzer unbekannt, gesperrt oder Passwort falsch", request)
        # Nur beim Ueberschreiten einmal vermerken, nicht bei jedem
        # weiteren abgewiesenen Versuch - sonst schreibt genau der Vorgang
        # ins Protokoll, den die Drosselung eindaemmen soll.
        if fails == LOGIN_MAX_FAILS:
            audit(session, payload.username or "?", "login.throttled",
                  f"{fails} Fehlversuche - Adresse fuer "
                  f"{int(LOGIN_WINDOW.total_seconds() // 60)} Minuten gesperrt",
                  request)
        session.commit()
        raise HTTPException(401, "Benutzername oder Passwort falsch")

    note_login_success(ip)

    # Der einzige Zeitpunkt, an dem das Klartextpasswort vorliegt und
    # geprueft ist: hier gehoert ein Hash aus einer schwaecheren Fassung
    # erneuert. Sonst bleibt jedes Bestandskonto fuer immer auf dem Stand,
    # unter dem es angelegt wurde - die Vorgaben stehen im Hash und werden
    # beim Pruefen von dort gelesen.
    #
    # Kostet den zweiten scrypt-Lauf, aber nur einmal je Konto. Die
    # Zeitmessung aus F-37 beruehrt das nicht: sie vergleicht bekannte
    # gegen unbekannte NAMEN, und ein unbekannter Name kommt hier gar
    # nicht an.
    if veraltet(user.password_hash):
        user.password_hash = hash_password(payload.password)
        session.add(user)

    # Der Zwang gilt als bestaetigt, sobald sich jemand ueber HTTPS
    # angemeldet hat. Damit entfaellt der Rueckfall.
    if _PROXY_CFG["https_only"] and _PROXY_CFG["deadline"] \
            and request_is_https(request):
        set_setting(session, SET_HTTPS_DEADLINE, "")
        audit(session, user.username, "https-only.confirmed", None, request)
        session.commit()
        load_proxy_config(session)

    # ------------------------------------------------------------------
    # Zweiter Schritt, wenn das Konto ihn eingerichtet hat
    # ------------------------------------------------------------------
    # Abgefragt wird totp_confirmed_at, NICHT totp_secret. Wer die
    # Einrichtung anfaengt und abbricht, hat ein Geheimnis in der
    # Datenbank, aber keine App, die Codes liefert - der wuerde sich mit
    # der falschen Bedingung selbst aussperren.
    if user.totp_confirmed_at:
        zwischen = secrets.token_urlsafe(32)
        session.add(PendingLogin(
            user_id=user.id,
            token_hash=hash_token(zwischen),
            expires_at=utcnow() + timedelta(minutes=MFA_PENDING_MINUTES),
            from_ip=ip))
        audit(session, user.username, "login.mfa-pending", None, request)
        session.commit()
        # KEIN Cookie, KEINE Sitzung. Nur die Auskunft, dass es
        # weitergeht, und woran.
        return JSONResponse(content={
            "mfa_required": True,
            "mfa_token": zwischen,
            "expires_in": MFA_PENDING_MINUTES * 60,
        })

    return sitzung_anlegen(session, user, request)


class TotpLoginIn(BaseModel):
    mfa_token: Text
    code: Text


@app.post("/api/v1/login/totp")
def login_totp(payload: TotpLoginIn, request: Request,
               session: Session = Depends(get_session)):
    """
    Zweiter Schritt: Code oder Wiederherstellungscode.

    Die Drosselung je Adresse gilt hier genauso wie beim Passwort -
    sonst waere der zweite Faktor der ungeschuetzte von beiden.
    """
    # ------------------------------------------------------------------
    # KEINE Drosselung je Adresse in diesem Schritt - mit Absicht
    # ------------------------------------------------------------------
    # Der naheliegende Weg waere, falsche Codes wie falsche Passwoerter
    # zu zaehlen. Beim Bauen hat die Pruefreihe gezeigt, warum das falsch
    # ist: die Drosselung gilt fuer die ganze ABSENDER-ADRESSE, und
    # hinter einem Reverse Proxy haben alle Benutzer dieselbe. Wer ein
    # einziges Passwort kennt, koennte damit fuenfmal einen falschen Code
    # eintippen und die Anmeldung fuer die gesamte Anlage eine
    # Viertelstunde lahmlegen. Der zweite Faktor waere dann ein Hebel
    # gegen die Verfuegbarkeit statt ein Schutz.
    #
    # Gebremst wird stattdessen je Vorgang (MFA_MAX_TRIES) - und der
    # Vorgang selbst entsteht nur nach einer erfolgreichen
    # Passwortpruefung, die ihrerseits gedrosselt ist. Rechnung: fuenf
    # Passwortversuche je Viertelstunde, je Vorgang fuenf Codes, macht
    # 25 Rateversuche je Viertelstunde auf eine Million Moeglichkeiten.
    ip = client_ip(request)

    offen = session.exec(
        select(PendingLogin).where(
            PendingLogin.token_hash == hash_token(payload.mfa_token))
    ).first()
    # Abgelaufene Zwischenschritte gleich mit aufraeumen - sie haeufen
    # sich sonst bei jedem abgebrochenen Anmeldeversuch an.
    for tot in session.exec(
            select(PendingLogin).where(PendingLogin.expires_at < utcnow())).all():
        session.delete(tot)

    # Die Kopfzeile X-CO37-MFA: restart sagt der Oberflaeche, dass dieser
    # Vorgang endgueltig weg ist und die Maske zurueck auf Benutzer und
    # Passwort muss. Frueher stand hier nichts, und die Oberflaeche haette
    # den Meldungstext auswerten muessen - der ist uebersetzt und aendert
    # sich, die Kopfzeile nicht.
    NEU = {"X-CO37-MFA": "restart"}

    if not offen or offen.expires_at < utcnow():
        session.commit()
        raise HTTPException(401, "Der Anmeldevorgang ist abgelaufen. "
                                 "Bitte von vorn anmelden.", headers=NEU)

    user = session.get(User, offen.user_id)
    if not user or user.disabled or not user.totp_confirmed_at:
        session.delete(offen)
        session.commit()
        raise HTTPException(401, "Anmeldung nicht moeglich.", headers=NEU)

    offen.tries += 1
    if offen.tries > MFA_MAX_TRIES:
        session.delete(offen)
        audit(session, user.username, "login.mfa-failed",
              f"{MFA_MAX_TRIES} Fehlversuche - Vorgang verworfen", request)
        session.commit()
        raise HTTPException(401, "Zu viele falsche Codes. "
                                 "Bitte von vorn anmelden.", headers=NEU)
    session.add(offen)

    geheim = decrypt(user.totp_secret) if user.totp_secret else None
    schritt = totp.passt(geheim, payload.code) if geheim else None

    # Wiederverwendung ausschliessen. Ohne diese Pruefung laesst sich ein
    # mitgelesener Code innerhalb seiner Gueltigkeit erneut einsetzen -
    # bei 30 Sekunden Schritt und einem Schritt Toleranz bis zu 90
    # Sekunden lang.
    if schritt is not None and user.totp_last_step is not None \
            and schritt <= user.totp_last_step:
        schritt = None
        verbraucht = True
    else:
        verbraucht = False

    rettung = None
    if schritt is None and not verbraucht:
        hashes = [z for z in (user.totp_recovery or "").splitlines() if z]
        rettung = totp.rettung_passt(payload.code, hashes)

    if schritt is None and rettung is None:
        audit(session, user.username, "login.mfa-failed",
              "Code bereits verwendet" if verbraucht else "Code falsch",
              request)
        session.commit()
        # Der Unterschied gehoert dem Benutzer gesagt: "bereits
        # verwendet" heisst, dass er den richtigen Code hatte und nur zu
        # frueh dran war - typisch direkt nach der Einrichtung oder bei
        # einer zweiten Anmeldung innerhalb derselben halben Minute. Ohne
        # den Hinweis tippt er denselben Code immer wieder ein.
        #
        # Verraten wird damit nichts: wer einen Code wiederholt, weiss
        # selbst, dass er ihn wiederholt.
        if verbraucht:
            raise HTTPException(
                401, "Dieser Code wurde bereits verwendet. Warte auf den "
                     "naechsten in der App.")
        raise HTTPException(401, "Code falsch.")

    if rettung is not None:
        # Ein Wiederherstellungscode gilt genau einmal.
        rest = [z for z in (user.totp_recovery or "").splitlines()
                if z and z != rettung]
        user.totp_recovery = "\n".join(rest)
        audit(session, user.username, "login.mfa-recovery",
              f"Wiederherstellungscode eingeloest, {len(rest)} uebrig", request)
        wie = "Wiederherstellungscode"
    else:
        user.totp_last_step = schritt
        wie = None

    session.add(user)
    session.delete(offen)
    note_login_success(ip)
    return sitzung_anlegen(session, user, request, wie)


def sitzung_anlegen(session: Session, user: User, request: Request,
                    wie: str = None) -> JSONResponse:
    """
    Sitzung erzeugen und als Cookie ausliefern.

    Eigene Funktion seit 0.37.23, weil es jetzt ZWEI Wege hierher gibt:
    die einstufige Anmeldung und den zweiten Schritt mit dem Code. Die
    Cookie-Merkmale (httponly, samesite, secure) muessen auf beiden Wegen
    dieselben sein - stuende der Block zweimal da, waere es eine Frage
    der Zeit, bis einer der beiden nachgezogen wird und der andere nicht.
    """
    token = secrets.token_urlsafe(32)
    session.add(LoginSession(
        user_id=user.id,
        token_hash=hash_token(token),
        expires_at=utcnow() + timedelta(hours=SESSION_HOURS),
        from_ip=client_ip(request),
    ))
    user.last_login = utcnow()
    session.add(user)
    audit(session, user.username, "login.ok", wie, request)
    session.commit()

    body = {
        # Weiterhin mitgeliefert: aeltere Oberflaechen und Skripte nutzen
        # die Kopfzeile. Die aktuelle Oberflaeche braucht den Wert nicht
        # mehr - sie verlaesst sich auf das Cookie.
        "session": token,
        "username": user.username,
        "role": user.role.value,
        "must_change_password": user.must_change_password,
        "expires_in_hours": SESSION_HOURS,
    }
    resp = JSONResponse(content=jsonable_encoder(body))
    resp.set_cookie(
        SESSION_COOKIE, token,
        max_age=SESSION_HOURS * 3600,
        httponly=True,
        # Strict statt Lax: der Browser schickt das Cookie bei Aufrufen von
        # fremden Seiten gar nicht erst mit. Damit ist CSRF erledigt, ohne
        # dass es dafuer ein eigenes Verfahren braucht.
        samesite="strict",
        # Secure, sobald diese Anmeldung TATSAECHLICH verschluesselt
        # ankommt - nicht erst, wenn der Schalter "nur HTTPS" gesetzt ist.
        #
        # Vorher hing es allein am Schalter. Wer einen TLS-Proxy betreibt,
        # den Schalter aber (wie ab Werk) aus laesst, bekam ein Cookie
        # ohne Secure: der Browser haette es auch ueber http:// wieder
        # mitgeschickt, etwa wenn jemand die Adresse ohne "s" aufruft oder
        # umgeleitet wird. Stand seit der vierten Pruefungsrunde als
        # "nett, kostet nichts" liegen.
        #
        # Das oder verhindert genau den Fall, gegen den der alte Kommentar
        # sich richtete: ohne Proxy und ohne Schalter kommt die Anmeldung
        # ueber http an, request_is_https() sagt Nein, und der Browser
        # bekommt ein Cookie, das er auch annimmt.
        secure=_PROXY_CFG["https_only"] or request_is_https(request),
        path="/",
    )
    return resp


@app.post("/api/v1/logout")
def logout(request: Request, x_session: str = Header(default=""),
           session: Session = Depends(get_session)):
    row = _session_by_token(session_token(request, x_session), session)
    if row:
        user = session.get(User, row.user_id)
        session.delete(row)
        audit(session, user.username if user else "?", "logout", None, request)
        session.commit()
    resp = JSONResponse(content={"ok": True})
    # Auch loeschen, wenn die Sitzung schon abgelaufen war - sonst bleibt
    # ein totes Cookie im Browser stehen.
    # Gleiche Merkmale wie beim Setzen. Browser vergleichen zwar nur Name,
    # Domain und Pfad, aber zwei Stellen mit unterschiedlichen Angaben sind
    # eine Einladung fuer spaetere Verwirrung.
    resp.delete_cookie(
        SESSION_COOKIE, path="/", httponly=True, samesite="strict",
        secure=_PROXY_CFG["https_only"],
    )
    return resp


@app.get("/api/v1/me")
def whoami(who: Principal = Depends(require_login),
           session: Session = Depends(get_session)):
    return {
        "username": who.name,
        "role": who.role.value,
        "is_admin": who.is_admin,
        # Damit die Oberflaeche den Neustart-Knopf gar nicht erst anbietet.
        # Massgeblich ist trotzdem die Pruefung in create_job() - hier geht
        # es nur darum, niemandem einen Knopf hinzustellen, der dann 403
        # liefert.
        "may_reboot": who.may_reboot,
        # Ob ein Checkmk angebunden ist (URL, Site, Benutzer, Secret
        # hinterlegt) - fuer jede Rolle, weil auch ein Benutzer mit
        # Neustart-Recht den Downtime-Haken sieht. Nur fuer die Anzeige;
        # /checkmk/status bleibt den Administratoren vorbehalten.
        # Eingerichtet, nicht "gerade nutzbar": bei unlesbarem Secret
        # bleibt der Downtime-Haken sichtbar, der Server lehnt dann ab.
        "checkmk_angebunden": checkmk_eingerichtet(session),
        "must_change_password": bool(
            who.user.must_change_password if who.user else False),
        # Damit die Oberflaeche im Reiter Konto den richtigen Block zeigt:
        # einrichten oder abschalten. Massgeblich ist auch hier das
        # Backend - hier geht es nur um die Anzeige. Ein API-Schluessel
        # hat kein Konto und damit keinen zweiten Faktor.
        "mfa_enabled": bool(
            who.user.totp_confirmed_at if who.user else False),
        # Steht die Pflicht und ist sie noch nicht erfuellt, kommt dieses
        # Konto ausser an MFA_FREI an keine Route. Die Oberflaeche muss
        # das wissen, sonst zeigt sie ein Dashboard voller 403.
        "mfa_setup_required": mfa_pflicht_offen(who, session),
        # None heisst "nicht gewaehlt". Die Oberflaeche faellt dann auf die
        # Vorgabe der Installation zurueck, nicht auf einen Wert von hier -
        # sonst waere die Vorgabe fuer bestehende Konten wirkungslos.
        "language": (who.user.language if who.user else None),
    }


class SpracheWahl(BaseModel):
    language: str


@app.post("/api/v1/me/language")
def set_own_language(payload: SpracheWahl,
                     who: Principal = Depends(require_login),
                     session: Session = Depends(get_session)):
    """
    Speichert die Sprache am eigenen Konto. Keine Rolle noetig - das ist
    eine Anzeigeeinstellung, kein Eingriff.

    Der API-Key hat kein Konto und damit nichts zu speichern. Das ist kein
    Fehlerfall, den jemand beheben muesste: die Oberflaeche merkt sich die
    Wahl dann nur im Cookie.
    """
    code = pruefe_sprache(payload.language)
    if not code:
        raise HTTPException(400, f"Unbekannte Sprache: {payload.language}")
    if not who.user:
        return {"language": code, "gespeichert": False}
    who.user.language = code
    session.add(who.user)
    session.commit()
    return {"language": code, "gespeichert": True}


@app.post("/api/v1/settings/language", dependencies=[Depends(require_admin)])
def set_default_language(payload: SpracheWahl,
                         session: Session = Depends(get_session)):
    """Vorgabesprache der Installation. Nur Administratoren."""
    code = pruefe_sprache(payload.language)
    if not code:
        raise HTTPException(400, f"Unbekannte Sprache: {payload.language}")
    set_setting(session, SET_LANGUAGE, code)
    session.commit()
    return {"language": code}


@app.post("/api/v1/me/password")
def change_own_password(payload: PasswordChange, request: Request,
                        who: Principal = Depends(require_login),
                        session: Session = Depends(get_session)):
    """Jeder aendert sein eigenes Passwort - dafuer braucht es keine Rolle."""
    if not who.user:
        raise HTTPException(400, "Der API-Key hat kein Passwort")

    user = session.get(User, who.user.id)
    if not verify_password(payload.old_password, user.password_hash):
        audit(session, user.username, "password.change.failed",
              "altes Passwort falsch", request)
        session.commit()
        # 403, nicht 401 - siehe die Begruendung in totp_off(). Diese
        # Stelle hatte denselben Fehler und wesentlich laenger: ein
        # vertipptes altes Passwort meldete "Sitzung abgelaufen" und
        # warf den Benutzer hinaus, mitten im erzwungenen Wechsel.
        raise HTTPException(403, "Altes Passwort falsch")

    _check_password(payload.new_password)
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    session.add(user)

    # Alle anderen Sitzungen dieses Benutzers verwerfen. Wer das Passwort
    # aendert, will in der Regel genau das erreichen.
    for row in session.exec(
        select(LoginSession).where(LoginSession.user_id == user.id)
    ).all():
        session.delete(row)

    audit(session, user.username, "password.change", None, request)
    session.commit()
    return {"ok": True, "relogin": True}


# ======================================================================
# Benutzerverwaltung - nur fuer Administratoren
# ======================================================================
@app.get("/api/v1/users")
def list_users(who: Principal = Depends(require_admin),
               session: Session = Depends(get_session)):
    return [
        {
            "id": u.id,
            "username": u.username,
            "role": u.role.value,
            "disabled": u.disabled,
            # Administratoren duerfen es ueber ihre Rolle; das Feld selbst
            # steht bei ihnen auf False und waere in der Liste irrefuehrend.
            "may_reboot": u.role == Role.admin or u.may_reboot,
            "created_at": u.created_at,
            "last_login": u.last_login,
        }
        for u in session.exec(select(User).order_by(User.username)).all()
    ]


@app.post("/api/v1/users")
def create_user(payload: UserCreate, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    name = payload.username.strip()
    if not name:
        raise HTTPException(400, "Benutzername fehlt")
    if session.exec(select(User).where(User.username == name)).first():
        raise HTTPException(409, "Benutzername ist bereits vergeben")
    _check_password(payload.password)

    user = User(username=name, role=payload.role,
                may_reboot=payload.may_reboot,
                password_hash=hash_password(payload.password))
    session.add(user)
    audit(session, who.name, "user.create",
          f"{name} als {payload.role.value}"
          + (", darf Neustarts" if payload.may_reboot else ""), request)
    session.commit()
    session.refresh(user)
    return {"id": user.id, "username": user.username, "role": user.role.value,
            "may_reboot": user.role == Role.admin or user.may_reboot}


@app.patch("/api/v1/users/{user_id}/rechte")
def set_user_rechte(user_id: Kennung, payload: UserRechte, request: Request,
                    who: Principal = Depends(require_admin),
                    session: Session = Depends(get_session)):
    """
    Setzt das Neustart-Recht eines Kontos nachtraeglich.

    Eigene Route statt eines allgemeinen Benutzer-PATCH: was hier
    einstellbar ist, soll an der Route abzulesen sein. Ein Sammelendpunkt
    waere die Einladung, spaeter role oder disabled mit hineinzureichen -
    und genau solche Massenzuweisung ist der Befund, der zu dieser
    Aenderung gefuehrt hat.
    """
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, "Benutzer nicht gefunden")
    if user.role == Role.admin:
        raise HTTPException(
            400, "Administratoren duerfen Neustarts ueber ihre Rolle")

    user.may_reboot = payload.may_reboot
    session.add(user)

    # Alle Sitzungen dieses Kontos verwerfen. Sonst behielte die
    # Oberflaeche eines gerade angemeldeten Benutzers ihren Knopf, bis er
    # sich neu anmeldet - und ein entzogenes Recht, das erst spaeter
    # greift, ist kein entzogenes Recht.
    for row in session.exec(
        select(LoginSession).where(LoginSession.user_id == user.id)
    ).all():
        session.delete(row)

    audit(session, who.name, "user.rechte",
          f"{user.username}: Neustarts "
          + ("erlaubt" if payload.may_reboot else "entzogen"), request)
    session.commit()
    return {"ok": True, "may_reboot": user.may_reboot}


@app.post("/api/v1/users/{user_id}/password")
def reset_password(user_id: Kennung, payload: PasswordReset, request: Request,
                   who: Principal = Depends(require_admin),
                   session: Session = Depends(get_session)):
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, "Benutzer nicht gefunden")
    _check_password(payload.new_password)

    user.password_hash = hash_password(payload.new_password)
    # Ein vom Administrator gesetztes Passwort ist ein Uebergangspasswort:
    # er kennt es, und irgendwo ist es hingeschrieben worden, um es
    # weiterzugeben. Der Benutzer aendert es bei der naechsten Anmeldung -
    # dieselbe Regel wie fuer das Anfangspasswort der Installation (F-16,
    # BSI IT-Grundschutz ORP.4).
    user.must_change_password = True
    session.add(user)
    # Laufende Sitzungen beenden - sonst bleibt der alte Zugang bestehen
    for row in session.exec(
        select(LoginSession).where(LoginSession.user_id == user.id)
    ).all():
        session.delete(row)

    audit(session, who.name, "user.password.reset", user.username, request)
    session.commit()
    return {"ok": True}


@app.delete("/api/v1/users/{user_id}")
def delete_user(user_id: Kennung, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, "Benutzer nicht gefunden")
    if who.user and who.user.id == user.id:
        raise HTTPException(400, "Der eigene Zugang kann nicht entfernt werden")

    admins = session.exec(select(User).where(User.role == Role.admin)).all()
    if user.role == Role.admin and len(admins) <= 1:
        raise HTTPException(400, "Der letzte Administrator kann nicht "
                                 "entfernt werden")

    for row in session.exec(
        select(LoginSession).where(LoginSession.user_id == user.id)
    ).all():
        session.delete(row)
    name = user.username
    session.delete(user)
    audit(session, who.name, "user.delete", name, request)
    session.commit()
    return {"ok": True}


@app.get("/api/v1/audit")
def list_audit(limit: int = Query(200, ge=1, le=1000),
               who: Principal = Depends(require_admin),
               session: Session = Depends(get_session)):
    """
    Nur lesen. Es gibt bewusst keine Route zum Aendern oder Loeschen -
    wer sich selbst herausschreiben kann, macht das Protokoll wertlos.
    """
    return [
        {"id": e.id, "at": e.at, "actor": e.actor, "action": e.action,
         "detail": e.detail, "from_ip": e.from_ip}
        for e in session.exec(
            select(AuditEntry).order_by(AuditEntry.at.desc()).limit(limit)
        ).all()
    ]


@app.post("/api/v1/install-token")
def create_install_token(request: Request,
                         who: Principal = Depends(require_admin),
                         session: Session = Depends(get_session)):
    """
    Erzeugt ein Installations-Token fuer genau einen Einrichtungsvorgang.

    Der Klartext wird nur hier einmal herausgegeben - danach steht in der
    Datenbank nur der Hash. Die Erzeugung steht im Pruefprotokoll.
    """
    plain, row = new_install_token(session, who.name)
    audit(session, who.name, "install-token.create",
          f"gueltig bis {row.expires_at:%H:%M:%S}, {row.max_uses} Abrufe", request)
    session.commit()
    return {
        # Kennung mitgeben, damit sich genau dieses Token wieder
        # zuruecknehmen laesst. Ueber die Liste zu gehen und das erste zu
        # nehmen waere nicht eindeutig - es koennen mehrere offen sein.
        "id": row.id,
        "token": plain,
        "expires_at": row.expires_at,
        "valid_minutes": INSTALL_TOKEN_MINUTES,
        "max_uses": row.max_uses,
    }


class LicenseIn(BaseModel):
    key: str


@app.get("/api/v1/license", dependencies=[Depends(require_login)])
def get_license(session: Session = Depends(get_session)):
    """
    Stand der Lizenz samt Belegung.

    Fuer jeden angemeldeten Benutzer lesbar, nicht nur fuer
    Administratoren: wer eine Freigabe versucht und am Limit scheitert,
    soll den Grund nachvollziehen koennen.
    """
    d = _LIZENZ.als_dict()
    d["belegt"] = approved_hosts(session)
    d["frei_ohne_schluessel"] = license.FREIE_HOSTS
    return d


@app.post("/api/v1/license", dependencies=[Depends(require_admin)])
def set_license(payload: LicenseIn, request: Request,
                who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    """
    Traegt einen Schluessel ein oder entfernt ihn.

    Ein ungueltiger Schluessel wird abgewiesen, ohne den bisherigen
    Zustand anzutasten - sonst kostet ein Tippfehler beim Einfuegen die
    halbe Installation.
    """
    roh = (payload.key or "").strip()

    if not roh:
        set_setting(session, SET_LICENSE, "")
        audit(session, who.name, "license.remove", None, request)
        session.commit()
        load_license(session)
        return get_license(session)

    try:
        geprueft = license.pruefen(roh)
    except license.LizenzFehler as exc:
        # Bewusst kein Speichern und kein Zuruecksetzen.
        raise HTTPException(400, str(exc))

    set_setting(session, SET_LICENSE, roh)
    audit(session, who.name, "license.set",
          f"Nr. {geprueft.nummer}, {geprueft.kunde}, "
          f"{'unbegrenzt' if geprueft.unbegrenzt else geprueft.daten.get('h')} Hosts, "
          f"bis {geprueft.daten.get('exp') or 'unbefristet'}", request)
    session.commit()
    load_license(session)
    return get_license(session)


class ProxySettings(BaseModel):
    trusted_proxy: Optional[str] = None
    https_only: Optional[bool] = None
    public_url: Optional[str] = None


@app.get("/api/v1/proxy-settings", dependencies=[Depends(require_admin)])
def get_proxy_settings(request: Request,
                       session: Session = Depends(get_session)):
    """
    Aktuelle Einstellung samt Bereitschaftsanzeige.

    Die Zahlen sind der Grund, warum es diese Route gibt: der Zwang trifft
    nicht nur den eigenen Browser, sondern jeden Agent. Vor dem Umschalten
    soll sichtbar sein, wer noch unverschluesselt spricht.
    """
    hosts = session.exec(
        select(Host).where(Host.approval_state == ApprovalState.approved)
    ).all()
    secure = [h.hostname for h in hosts if h.last_seen_secure]
    insecure = [h.hostname for h in hosts if not h.last_seen_secure]

    deadline = _PROXY_CFG["deadline"]
    return {
        "trusted_proxy": _setting(session, SET_TRUSTED_PROXY, ""),
        "public_url": _setting(session, SET_PUBLIC_URL, ""),
        # Die Adresse, die ein jetzt erzeugter Installationsbefehl trueg.
        "effective_url": public_base_url(request, session),
        "https_only": _PROXY_CFG["https_only"],
        # Steht ein Zeitpunkt, ist der Zwang noch nicht bestaetigt und
        # faellt bis dahin von selbst zurueck.
        "confirm_deadline": deadline,
        "confirm_minutes": HTTPS_CONFIRM_MINUTES,
        "agents_secure": len(secure),
        "agents_total": len(hosts),
        "agents_insecure": insecure,
        # Womit die aufrufende Anfrage selbst hereinkam - damit die
        # Oberflaeche sagen kann, ob der Proxy richtig eingetragen ist.
        "this_request_https": request_is_https(request),
        "this_request_from": peer_ip(request),
    }


@app.post("/api/v1/proxy-settings", dependencies=[Depends(require_admin)])
def set_proxy_settings(payload: ProxySettings, request: Request,
                       who: Principal = Depends(require_admin),
                       session: Session = Depends(get_session)):
    if payload.trusted_proxy is not None:
        value = ",".join(
            p.strip() for p in payload.trusted_proxy.split(",") if p.strip()
        )
        set_setting(session, SET_TRUSTED_PROXY, value)
        # Sicherheitsrelevant: wer hier eine breite Adresse eintraegt, kann
        # danach X-Forwarded-For faelschen und die Drosselung der Anmeldung
        # umgehen. Gehoert deshalb ins Pruefprotokoll.
        audit(session, who.name, "proxy.trusted-set", value or "(leer)", request)

    if payload.public_url is not None:
        value = payload.public_url.strip().rstrip("/")
        if value and not value.startswith(("http://", "https://")):
            raise HTTPException(
                400, "Die Adresse muss mit http:// oder https:// beginnen.")
        set_setting(session, SET_PUBLIC_URL, value)
        audit(session, who.name, "public-url.set", value or "(leer)", request)

    if payload.https_only is not None:
        if payload.https_only:
            set_setting(session, SET_HTTPS_ONLY, "true")
            deadline = utcnow() + timedelta(minutes=HTTPS_CONFIRM_MINUTES)
            set_setting(session, SET_HTTPS_DEADLINE, deadline.isoformat())
            audit(session, who.name, "https-only.on",
                  f"Bestaetigung bis {deadline:%H:%M:%S} noetig", request)
        else:
            set_setting(session, SET_HTTPS_ONLY, "false")
            set_setting(session, SET_HTTPS_DEADLINE, "")
            audit(session, who.name, "https-only.off", None, request)

    session.commit()
    load_proxy_config(session)
    return get_proxy_settings(request, session)


# ======================================================================
# Anmeldung in zwei Schritten - Einrichtung am eigenen Konto
# ======================================================================
class TotpConfirmIn(BaseModel):
    code: Text


class TotpOffIn(BaseModel):
    password: Text
    code: Text


def _konto(session: Session, who: Principal) -> User:
    """
    Das Benutzerkonto hinter der Anmeldung.

    Ein API-Schluessel hat keins. Fuer den zweiten Faktor ist das kein
    Mangel, sondern der Normalfall: ein Schluessel fuer Maschinen kann
    kein Telefon in der Hand halten. Er bekommt hier eine klare Absage
    statt eines Absturzes.
    """
    if not who.user:
        raise HTTPException(
            400, "Dieser Zugang ist kein Benutzerkonto - fuer einen "
                 "API-Schluessel gibt es keinen zweiten Faktor.")
    return session.get(User, who.user.id)


def _anlagenname(session: Session) -> str:
    """Was in der Authenticator-App als Aussteller steht."""
    url = _setting(session, SET_PUBLIC_URL, "") or ""
    if url:
        return f"CO-37 {url.split('//')[-1].split('/')[0]}"
    return "CO-37"


@app.post("/api/v1/me/totp/start")
def totp_start(who: Principal = Depends(require_login),
               session: Session = Depends(get_session)):
    """
    Geheimnis erzeugen und die Einrichtungsadresse zurueckgeben.

    Noch NICHT scharf: totp_confirmed_at bleibt leer, bis ein Code
    bestaetigt wurde. Wer hier abbricht, meldet sich weiter mit dem
    Passwort allein an.
    """
    user = _konto(session, who)
    if user.totp_confirmed_at:
        raise HTTPException(
            400, "Die Anmeldung in zwei Schritten ist bereits eingerichtet. "
                 "Erst abschalten, dann neu einrichten.")
    geheim = totp.geheimnis_erzeugen()
    user.totp_secret = encrypt(geheim)
    user.totp_last_step = None
    session.add(user)
    session.commit()
    adresse = totp.einrichtungs_adresse(
        geheim, user.username, _anlagenname(session))
    return {
        "secret": geheim,
        "otpauth": adresse,
        # Das Bild kommt fertig aus dem Backend und steht IM ANTWORTKOERPER,
        # nicht hinter einer eigenen Adresse. Eine Route /totp/qr?secret=...
        # waere bequemer gewesen und haette das Geheimnis in jede
        # Zugriffsliste geschrieben, die zwischen Browser und Server liegt -
        # Proxy, Verlauf, Fehlerseite. Der Antwortkoerper landet nirgends
        # davon.
        #
        # Erzeugt wird es von backend/qrsvg.py, selbst geschrieben, damit
        # keine weitere Abhaengigkeit dazukommt (F-14). Ein falscher
        # QR-Code faellt im Betrieb nicht auf - er wird nur nicht gelesen -,
        # deshalb prueft tests/qr-test.py ihn gegen zwei fremde
        # Umsetzungen.
        "qr_svg": qrsvg.svg(adresse, modul=5, rand=4),
        "digits": totp.STELLEN,
        "period": totp.SCHRITT,
    }


@app.post("/api/v1/me/totp/confirm")
def totp_confirm(payload: TotpConfirmIn, request: Request,
                 who: Principal = Depends(require_login),
                 session: Session = Depends(get_session)):
    """
    Einen Code bestaetigen und die Wiederherstellungscodes ausgeben.

    Die Codes werden GENAU HIER einmal im Klartext zurueckgegeben und
    danach nie wieder - gespeichert ist nur ihr SHA-256. Wer sie nicht
    aufschreibt, hat sie verloren; das ist gewollt und steht so in der
    Oberflaeche.
    """
    user = _konto(session, who)
    if not user.totp_secret:
        raise HTTPException(400, "Erst die Einrichtung starten.")
    if user.totp_confirmed_at:
        raise HTTPException(400, "Bereits eingerichtet.")

    schritt = totp.passt(decrypt(user.totp_secret), payload.code)
    if schritt is None:
        audit(session, user.username, "totp.confirm-failed", None, request)
        session.commit()
        raise HTTPException(400, "Code falsch. Stimmt die Uhrzeit des "
                                 "Geraets?")

    codes = totp.rettungscodes()
    user.totp_recovery = "\n".join(totp.rettung_hash(c) for c in codes)
    user.totp_confirmed_at = utcnow()
    user.totp_last_step = schritt
    session.add(user)
    audit(session, user.username, "totp.enabled", None, request)
    session.commit()
    return {"ok": True, "recovery_codes": codes}


@app.post("/api/v1/me/totp/off")
def totp_off(payload: TotpOffIn, request: Request,
             who: Principal = Depends(require_login),
             session: Session = Depends(get_session)):
    """
    Abschalten - verlangt Passwort UND einen gueltigen Code.

    Beides, weil sonst eine uebernommene Sitzung genuegte, um den zweiten
    Faktor loszuwerden. Genau davor soll er schuetzen.
    """
    user = _konto(session, who)
    if not user.totp_confirmed_at:
        raise HTTPException(400, "Nicht eingerichtet.")
    # 403 und NICHT 401, und das ist keine Formsache.
    #
    # 401 heisst "du bist nicht angemeldet". Hier IST der Aufrufer
    # angemeldet - falsch war ein Feld in einem Formular. Die Oberflaeche
    # wertet 401 global als "Sitzung abgelaufen", wirft die Sitzung weg
    # und zeigt die Anmeldemaske. Am 2026-09-07 auf LENOVO im
    # Handtest gesehen: wer hier etwas vertippt, wird abgemeldet und
    # bekommt als Begruendung eine Unwahrheit zu lesen.
    #
    # 403 sagt, was zutrifft: verstanden, aber nicht erlaubt. Die
    # Meldung landet dann dort, wo sie hingehoert - am Formular.
    if not verify_password(payload.password, user.password_hash):
        audit(session, user.username, "totp.disable-failed",
              "Passwort falsch", request)
        session.commit()
        raise HTTPException(403, "Passwort falsch.")
    geheim = decrypt(user.totp_secret) if user.totp_secret else None
    # "" heisst unlesbar - genauso abweisen wie gar keins.
    if not geheim or totp.passt(geheim, payload.code) is None:
        audit(session, user.username, "totp.disable-failed",
              "Code falsch", request)
        session.commit()
        raise HTTPException(403, "Code falsch.")

    if user.role is Role.admin and \
            _setting(session, SET_MFA_ADMIN, "false") == "true":
        raise HTTPException(
            400, "Fuer Administratoren ist die Anmeldung in zwei Schritten "
                 "in dieser Anlage verpflichtend.")

    user.totp_secret = None
    user.totp_confirmed_at = None
    user.totp_last_step = None
    user.totp_recovery = None
    session.add(user)
    audit(session, user.username, "totp.disabled", None, request)
    session.commit()
    return {"ok": True}


class MfaPolicyIn(BaseModel):
    required_for_admins: bool


@app.get("/api/v1/mfa-policy", dependencies=[Depends(require_admin)])
def get_mfa_policy(session: Session = Depends(get_session)):
    return {"required_for_admins":
            _setting(session, SET_MFA_ADMIN, "false") == "true"}


@app.post("/api/v1/mfa-policy", dependencies=[Depends(require_admin)])
def set_mfa_policy(payload: MfaPolicyIn, request: Request,
                   who: Principal = Depends(require_admin),
                   session: Session = Depends(get_session)):
    """
    Pflicht fuer Administratoren ein- oder ausschalten.

    Beim Einschalten wird geprueft, dass das eigene Konto sie bereits
    hat. Sonst schaltet sich jemand scharf, meldet sich ab und kommt
    nicht mehr hinein - und der Weg zurueck ginge nur ueber root.
    """
    if payload.required_for_admins:
        ich = _konto(session, who)
        if not ich.totp_confirmed_at:
            raise HTTPException(
                400, "Erst am eigenen Konto einrichten, dann zur Pflicht "
                     "machen - sonst sperrst du dich aus.")
    set_setting(session, SET_MFA_ADMIN,
                "true" if payload.required_for_admins else "false")
    audit(session, who.name,
          "mfa.required-on" if payload.required_for_admins else "mfa.required-off",
          None, request)
    session.commit()
    return get_mfa_policy(session)


class SyslogSettings(BaseModel):
    enabled: Optional[bool] = None
    # 253 ist die Obergrenze fuer einen DNS-Namen. Begrenzt wie jedes
    # andere Textfeld auch (F-63) - der Wert landet in der Datenbank und
    # in Protokolleintraegen.
    host: Optional[Annotated[str, PydField(max_length=253)]] = None
    port: Optional[Annotated[int, PydField(ge=1, le=65535)]] = None
    transport: Optional[Text] = None
    facility: Optional[Text] = None
    verify_tls: Optional[bool] = None


@app.get("/api/v1/syslog-settings", dependencies=[Depends(require_admin)])
def get_syslog_settings(session: Session = Depends(get_session)):
    return {
        "enabled": _setting(session, SET_SYSLOG_ON, "false") == "true",
        "host": _setting(session, SET_SYSLOG_HOST, "") or "",
        "port": int(_setting(session, SET_SYSLOG_PORT, "514") or 514),
        "transport": _setting(session, SET_SYSLOG_TRANSPORT, "udp"),
        "facility": _setting(session, SET_SYSLOG_FACILITY, "local0"),
        "verify_tls": _setting(session, SET_SYSLOG_VERIFY, "true") != "false",
        # Zaehler aus dem laufenden Dienst, nicht aus der Datenbank:
        # verworfene Meldungen sind ein Betriebszustand, kein Zustand der
        # Anlage. Nach einem Neustart faengt er bei null an, und das ist
        # richtig so.
        "dropped": syslogfwd.DIENST.verworfen,
        "queue": syslogfwd.DIENST.warteschlange.qsize(),
    }


@app.post("/api/v1/syslog-settings", dependencies=[Depends(require_admin)])
def set_syslog_settings(payload: SyslogSettings, request: Request,
                        who: Principal = Depends(require_admin),
                        session: Session = Depends(get_session)):
    if payload.transport is not None and payload.transport not in ("udp", "tcp", "tls"):
        raise HTTPException(400, "transport muss udp, tcp oder tls sein.")
    if payload.facility is not None and payload.facility not in syslogfwd.FACILITIES:
        raise HTTPException(
            400, "Unbekannte facility: " + ", ".join(syslogfwd.FACILITIES))

    if payload.host is not None:
        set_setting(session, SET_SYSLOG_HOST, payload.host.strip())
    if payload.port is not None:
        set_setting(session, SET_SYSLOG_PORT, str(payload.port))
    if payload.transport is not None:
        set_setting(session, SET_SYSLOG_TRANSPORT, payload.transport)
    if payload.facility is not None:
        set_setting(session, SET_SYSLOG_FACILITY, payload.facility)
    if payload.verify_tls is not None:
        set_setting(session, SET_SYSLOG_VERIFY,
                    "true" if payload.verify_tls else "false")

    if payload.enabled is not None:
        ziel = _setting(session, SET_SYSLOG_HOST, "") or ""
        if payload.enabled and not ziel:
            raise HTTPException(400, "Ohne Zieladresse laesst sich die "
                                     "Weiterleitung nicht einschalten.")
        set_setting(session, SET_SYSLOG_ON, "true" if payload.enabled else "false")
        # Wer die Weiterleitung abschaltet, nimmt die Aufsicht weg. Das
        # gehoert ins Pruefprotokoll, und zwar schwer gewichtet.
        audit(session, who.name,
              "syslog.on" if payload.enabled else "syslog.off",
              f"{_setting(session, SET_SYSLOG_TRANSPORT, 'udp')}://{ziel}:"
              f"{_setting(session, SET_SYSLOG_PORT, '514')}", request)

    session.commit()
    load_syslog_config(session)
    return get_syslog_settings(session)


@app.post("/api/v1/syslog-settings/test", dependencies=[Depends(require_admin)])
def test_syslog(request: Request, who: Principal = Depends(require_admin),
                session: Session = Depends(get_session)):
    """
    Eine Testmeldung schicken und sagen, ob sie durchging.

    Anders als melden() wird hier SYNCHRON zugestellt und der Fehler
    zurueckgegeben. Das ist der einzige Ort, an dem das richtig ist: wer
    auf "Testen" drueckt, wartet auf genau diese Antwort. Ueberall sonst
    waere Warten ein Fehler.
    """
    d = syslogfwd.DIENST
    ziel = _setting(session, SET_SYSLOG_HOST, "") or ""
    if not ziel:
        raise HTTPException(400, "Keine Zieladresse eingetragen.")
    # Einstellungen uebernehmen, auch wenn noch nicht eingeschaltet -
    # sonst kann man nicht testen, bevor man scharf schaltet.
    d.einstellen(
        aktiv=True, ziel=ziel,
        port=int(_setting(session, SET_SYSLOG_PORT, "514") or 514),
        transport=_setting(session, SET_SYSLOG_TRANSPORT, "udp"),
        facility=_setting(session, SET_SYSLOG_FACILITY, "local0"),
        pruefe_zertifikat=_setting(session, SET_SYSLOG_VERIFY, "true") != "false")
    roh = syslogfwd.bauen(
        d.facility, "notice", utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        d.quelle, "syslog.test", {"actor": who.name},
        f"CO-37 Testmeldung von {who.name}")
    d._schliessen()
    d._letzter_fehlversuch = 0.0
    ok = d._senden(roh)
    load_syslog_config(session)
    if not ok:
        raise HTTPException(
            502, f"Die Testmeldung ging nicht durch. {d.transport}://"
                 f"{d.ziel}:{d.port} nicht erreichbar oder abgewiesen.")
    return {"ok": True, "sent": f"{d.transport}://{d.ziel}:{d.port}"}


@app.get("/api/v1/install-token")
def list_install_tokens(who: Principal = Depends(require_admin),
                        session: Session = Depends(get_session)):
    """
    Zeigt die noch gueltigen Token - ohne Klartext. Dient dazu, ein
    versehentlich erzeugtes Token wieder zurueckzunehmen.
    """
    now = utcnow()
    rows = session.exec(
        select(InstallToken).where(InstallToken.expires_at > now)
        .order_by(InstallToken.expires_at)
    ).all()
    return [
        {"id": r.id, "created_at": r.created_at, "expires_at": r.expires_at,
         "uses": r.uses, "max_uses": r.max_uses, "created_by": r.created_by,
         "last_used_at": r.last_used_at, "last_used_ip": r.last_used_ip}
        for r in rows if r.uses < r.max_uses
    ]


@app.delete("/api/v1/install-token/{token_id}")
def revoke_install_token(token_id: Kennung, request: Request,
                         who: Principal = Depends(require_admin),
                         session: Session = Depends(get_session)):
    row = session.get(InstallToken, token_id)
    if not row:
        raise HTTPException(404, "Token nicht gefunden")
    session.delete(row)
    audit(session, who.name, "install-token.revoke", str(token_id), request)
    session.commit()
    return {"ok": True}


def _darf_versionen_sehen(request: Optional[Request], x_session: str,
                          session: Session) -> bool:
    """
    Darf dieser Aufrufer die Versionsnummern in /api/health sehen?

    Aus der Sicherheitspruefung vom 2026-08-22 (F-09). Die Route muss
    offen bleiben - der Watcher fragt sie nach jedem Update ab, und die
    Anmeldeseite braucht die Vorgabesprache, bevor ein Benutzer bekannt
    ist. Was sie NICHT muss, ist jedem Unangemeldeten sagen, welche
    Fassung hier laeuft. Diese Auskunft ist fuer den Betrieb nutzlos und
    fuer die Auswahl eines passenden Angriffs nuetzlich.

    Zwei Aufrufer bekommen sie weiterhin:

      Loopback - das ist der Watcher. Er laeuft auf demselben Rechner und
      vergleicht die Version, um ein misslungenes Update zu erkennen.

      Angemeldete Benutzer - die Oberflaeche zeigt die Version in der
      Fusszeile und vergleicht sie, um ein veraltetes JavaScript zu
      bemerken. Der Cookie geht bei fetch von selbst mit.

    Das ist kein starker Schutz und soll keiner sein: wer sich anmelden
    kann, sieht die Version ohnehin. Es nimmt nur die Auskunft aus der
    offenen Antwort heraus.
    """
    if is_loopback(request):
        return True
    try:
        return _session_by_token(session_token(request, x_session),
                                 session) is not None
    except Exception:  # noqa: BLE001
        return False


@app.get("/api/health")
def health(request: Request, x_session: str = Header(default=""),
           session: Session = Depends(get_session)):
    """
    Wird nach jedem Update vom Watcher abgefragt. Prueft ausdruecklich das
    Schema - ein Bruch muss hier auffallen und zum Rueckrollen fuehren,
    nicht erst beim ersten Nutzerzugriff.
    """
    ok, missing = migrate.verify(engine)
    if not ok:
        # Die Liste der fehlenden Tabellen und Spalten ist eine
        # Beschreibung des Datenmodells und ging bis 0.37.9 an jeden
        # Unangemeldeten (F-42 der Pruefung vom 2026-08-31). Der
        # Fehlerpfad lief an der Schranke vorbei, die _darf_versionen_-
        # sehen() fuer den Normalfall zieht.
        #
        # Der Watcher fragt ueber Loopback und bekommt sie weiterhin - er
        # braucht sie, um einen Schemabruch im Protokoll zu benennen.
        inhalt = {"status": "schema_mismatch",
                  "hint": "Datenbank passt nicht zum Programmstand."}
        try:
            # Die Sitzungspruefung liest die Datenbank, und die ist hier
            # gerade das Problem. Scheitert sie, bleibt die Liste weg -
            # das ist die sichere Richtung.
            darf = _darf_versionen_sehen(request, x_session, session)
        except Exception:  # noqa: BLE001
            darf = is_loopback(request)
        if darf:
            inhalt["missing"] = missing
        raise HTTPException(503, inhalt)
    # Echte Abfrage, damit auch Lesefehler auffallen
    session.exec(select(Host).limit(1)).first()
    antwort = {
        "status": "ok",
        # Bewusst hier und nicht in einem eigenen Endpunkt: die Anmeldeseite
        # braucht die Vorgabesprache, bevor irgendein Benutzer bekannt ist,
        # und /api/health fragt die Oberflaeche ohnehin bei jedem Durchlauf
        # ab. Ein zweiter offener Endpunkt waere zusaetzliche Angriffsflaeche
        # fuer eine Auskunft, die kein Geheimnis ist.
        "default_language": _setting(session, SET_LANGUAGE, "en"),
    }
    if _darf_versionen_sehen(request, x_session, session):
        antwort["version"] = update_manager.get_current_version()
        antwort["agent_version"] = agent_source_version()
        antwort["schema_version"] = migrate.get_version(engine)
        # Laeuft gerade ein Systemupdate?
        #
        # Die Oberflaeche braucht das, um einen erwarteten Ausfall von
        # einem echten zu unterscheiden: waehrend eines Updates startet
        # das Backend neu, der Proxy antwortet mit 502, und die
        # Offline-Leiste soll dann nicht nach zwanzig Sekunden Alarm
        # schlagen. Bis 0.37.31 wusste sie es nur, wenn der Updatereiter
        # vorher geladen war - wer die Oberflaeche geoeffnet hatte, ohne
        # dort gewesen zu sein, oder wessen Kollege das Update in einem
        # anderen Browser angestossen hatte, sah die Meldung trotzdem.
        #
        # Hier und nicht in einem eigenen Endpunkt, weil checkVersion()
        # diese Route ohnehin bei jedem Durchlauf abfragt. Hinter
        # derselben Schranke wie die Versionen (F-09): ein
        # Unangemeldeter braucht die Auskunft nicht.
        try:
            antwort["update_running"] = update_manager.get_status().get(
                "state") in ("triggered", "running")
        except Exception:  # noqa: BLE001
            # Eine Auskunft, die den Gesundheitscheck scheitern liesse,
            # waere schlechter als keine - der Watcher entscheidet an
            # dieser Route ueber Erfolg oder Ruecklauf eines Updates.
            antwort["update_running"] = False
        # Steht auf GitHub eine neuere Fassung bereit? Der Wert stammt aus
        # dem letzten Suchlauf (SET_UPDATE_AVAILABLE); hier wird NICHT ins
        # Netz gegriffen - /api/health laeuft bei jedem Durchlauf und muss
        # schnell bleiben. Gemeldet wird er nur, solange er wirklich neuer
        # ist als die installierte Fassung: nach einem Update verschwindet
        # das Band so von selbst, noch vor dem naechsten Suchlauf. Dieselbe
        # F-09-Schranke wie die Versionen; das Band ist ausserdem in der
        # Oberflaeche auf Administratoren beschraenkt.
        try:
            av = _setting(session, SET_UPDATE_AVAILABLE, "").strip()
            if av and update_manager.ist_neuer(
                    av, update_manager.get_current_version()):
                antwort["update_available"] = av
        except Exception:  # noqa: BLE001
            pass
    return antwort


@app.get("/api/v1/monitoring")
def monitoring(request: Request, x_monitor_token: str = Header(default="")):
    """
    Read-only-Auskunft fuer die Ueberwachung (Checkmk), seit 0.40.0.

    NUR LOKAL: verlangt beides - die TCP-Gegenstelle ist loopback UND das
    lokale Token (X-Monitor-Token) stimmt. Damit ist der Endpunkt auch
    hinter einem Reverse Proxy auf DEMSELBEN Host nicht von aussen
    erreichbar: von dort fehlt das Token, und ueber einen Proxy auf einem
    anderen Host ist die Gegenstelle ohnehin nicht loopback.

    Ein Fehlschlag antwortet mit 404, nicht 401/403: nach aussen soll die
    Route nicht einmal existieren.

    In der Antwort steht KEIN Geheimnis - keine Agent-Tokens, kein
    Lizenzschluessel, kein Kundenname. Nur Zaehler, Hostnamen, die
    Checkmk-Zuordnung, Versionen und die Lizenz-Eckdaten.
    """
    erwartet = monitor_token()
    if (not is_loopback(request) or not erwartet
            or not secrets.compare_digest(x_monitor_token, erwartet)):
        raise HTTPException(404)

    now = utcnow()
    cur_agent = agent_source_version()
    with Session(engine) as session:
        ok, _ = migrate.verify(engine)
        hosts = session.exec(select(Host)).all()

        def _online(h) -> bool:
            return host_ist_online(h, now)

        def _age(h):
            return int((now - ensure_utc(h.last_seen)).total_seconds()) if h.last_seen else None

        approved = [h for h in hosts if h.approval_state == ApprovalState.approved]
        pending = [h for h in hosts if h.approval_state == ApprovalState.pending]
        online = [h for h in approved if _online(h)]
        outdated = [h for h in approved
                    if h.agent_version and cur_agent and h.agent_version != cur_agent]
        updates_hosts = [h for h in approved if (h.updates_available or 0) > 0]
        reboot_hosts = [h for h in approved if h.reboot_required]

        lic = _LIZENZ.als_dict()
        try:
            av = _setting(session, SET_UPDATE_AVAILABLE, "").strip()
            update_available = av if (av and update_manager.ist_neuer(
                av, update_manager.get_current_version())) else None
        except Exception:  # noqa: BLE001
            update_available = None

        per_host = [{
            "hostname": h.hostname,
            "checkmk_hosts": list(h.checkmk_hosts or []),
            "checkmk_downtime_all": bool(h.checkmk_downtime_all),
            "online": _online(h),
            "last_seen_age": _age(h),
            "updates_available": h.updates_available or 0,
            "security_updates": h.security_updates or 0,
            "reboot_required": bool(h.reboot_required),
            "pruefung_fehlgeschlagen": bool(h.pruefung_fehlgeschlagen),
            "agent_version": h.agent_version or "",
            "outdated": bool(h.agent_version and cur_agent
                             and h.agent_version != cur_agent),
        } for h in approved]

        return {
            "co37": {
                "backend_ok": ok,
                "version": update_manager.get_current_version(),
                "agent_version": cur_agent,
                "schema_version": migrate.get_version(engine),
                "update_available": update_available,
            },
            "fleet": {
                "hosts_total": len(hosts),
                "approved": len(approved),
                "pending_approval": len(pending),
                "online": len(online),
                "offline": len(approved) - len(online),
                "updates_hosts": len(updates_hosts),
                "updates_total": sum(h.updates_available or 0 for h in approved),
                "security_total": sum(h.security_updates or 0 for h in approved),
                "reboot_required": len(reboot_hosts),
                "pruefung_fehlgeschlagen": sum(
                    1 for h in approved if h.pruefung_fehlgeschlagen),
                "agents_outdated": len(outdated),
            },
            "license": {
                "present": lic["vorhanden"],
                "allowed": lic["erlaubte_hosts"],
                "used": len(approved),
                "days_left": lic["tage_uebrig"],
                "expired": lic["abgelaufen"],
            },
            "hosts": per_host,
        }


@app.get("/api/v1/schema", dependencies=[Depends(require_admin)])
def schema_info():
    """Zeigt, was die Migration beim letzten Start getan hat."""
    ok, missing = migrate.verify(engine)
    return {
        "ok": ok,
        "missing": missing,
        "version": migrate.get_version(engine),
        "last_run": SCHEMA_REPORT,
    }


# ======================================================================
# Updates des Systems selbst
# ======================================================================
@app.get("/api/v1/update/status", dependencies=[Depends(require_admin)])
def update_status():
    return update_manager.get_status()


@app.post("/api/v1/update/upload")
async def update_upload(request: Request, file: UploadFile = File(...),
                        signature: str = Form(default=""),
                        sigfile: Optional[UploadFile] = File(default=None),
                        who: Principal = Depends(require_admin),
                        session: Session = Depends(get_session)):
    """
    Nimmt ein Update-Paket entgegen.

    Die Signatur kann als Text mitgeschickt oder als .sig-Datei angehaengt
    werden - je nachdem, was der Oberflaeche gerade vorliegt.
    """
    name = file.filename or "update.zip"
    sig = signature.strip()
    if not sig and sigfile is not None:
        sig = (await sigfile.read()).decode("ascii", "replace").strip()
    try:
        res = update_manager.validate_and_store_update(
            await file.read(), name, sig)
    except ValueError as exc:
        audit(session, who.name, "update.upload.failed", f"{name}: {exc}", request)
        session.commit()
        raise HTTPException(400, str(exc))
    audit(session, who.name, "update.upload", name, request)
    session.commit()
    return res


@app.post("/api/v1/update/trigger")
def update_trigger(request: Request, who: Principal = Depends(require_admin),
                   session: Session = Depends(get_session)):
    try:
        res = update_manager.trigger_update()
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit(session, who.name, "update.trigger", None, request)
    session.commit()
    return res


@app.post("/api/v1/update/cancel", dependencies=[Depends(require_admin)])
def update_cancel():
    try:
        return update_manager.cancel_update()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/v1/update/acknowledge", dependencies=[Depends(require_admin)])
def update_acknowledge():
    try:
        return update_manager.acknowledge()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ----------------------------------------------------------------------
# Update-Bezug aus GitHub Releases
# ----------------------------------------------------------------------
# Kein zweiter Update-Weg: 'check' sieht nur nach, 'fetch' holt die Bytes
# und uebergibt sie derselben Pruefkette wie ein Upload
# (validate_and_store_update). Nach dem Holen steht der Zustand auf
# 'uploaded' - das Ausloesen bleibt der zweite, ausdrueckliche Schritt.
class RemoteConfig(BaseModel):
    auto: bool


def _remote_config(session: Session) -> dict:
    return {
        "auto": _setting(session, SET_UPDATE_AUTO, "") == "1",
        "available": _setting(session, SET_UPDATE_AVAILABLE, "") or None,
        "last_check": _setting(session, SET_UPDATE_LAST_CHECK, "") or None,
    }


@app.get("/api/v1/update/remote-config",
         dependencies=[Depends(require_admin)])
def update_remote_config(session: Session = Depends(get_session)):
    return _remote_config(session)


@app.put("/api/v1/update/remote-config")
def update_remote_config_set(payload: RemoteConfig, request: Request,
                             who: Principal = Depends(require_admin),
                             session: Session = Depends(get_session)):
    set_setting(session, SET_UPDATE_AUTO, "1" if payload.auto else "")
    audit(session, who.name, "update.remote.auto",
          "an" if payload.auto else "aus", request)
    session.commit()
    return _remote_config(session)


def _update_available_speichern(session: Session, version: str):
    """Den gefundenen Stand und den Zeitpunkt festhalten. Eine Stelle."""
    set_setting(session, SET_UPDATE_AVAILABLE, version or "")
    set_setting(session, SET_UPDATE_LAST_CHECK, utcnow().isoformat())


@app.post("/api/v1/update/check")
def update_check(request: Request,
                 force: bool = Query(default=False),
                 who: Principal = Depends(require_admin),
                 session: Session = Depends(get_session)):
    """
    Sieht auf GitHub nach, ob eine neuere Fassung bereitliegt.

    Ohne 'force' greift die 24-Stunden-Sperre: der automatische Lauf beim
    Oeffnen der Oberflaeche soll nicht bei jedem Aufruf ins Netz. Der Knopf
    schickt force=true und sucht immer.
    """
    if not force:
        letzte = _setting(session, SET_UPDATE_LAST_CHECK, "")
        if letzte:
            try:
                alter = utcnow() - ensure_utc(datetime.fromisoformat(letzte))
                if alter.total_seconds() < UPDATE_CHECK_SPERRE_STUNDEN * 3600:
                    cfg = _remote_config(session)
                    cfg["checked"] = False
                    return cfg
            except Exception:  # noqa: BLE001
                pass

    aktuell = update_manager.get_current_version()
    try:
        rel = github_update.neuestes_release()
    except github_update.GithubUpdateError as exc:
        raise HTTPException(502, str(exc))

    neuer = update_manager.ist_neuer(rel["version"], aktuell)
    _update_available_speichern(session, rel["version"] if neuer else "")
    audit(session, who.name, "update.remote.check",
          f"{rel['version']} ({'neuer' if neuer else 'aktuell'})", request)
    session.commit()
    return {
        "checked": True,
        "current": aktuell,
        "latest": rel["version"],
        "available": rel["version"] if neuer else None,
    }


@app.post("/api/v1/update/fetch")
def update_fetch(request: Request,
                 who: Principal = Depends(require_admin),
                 session: Session = Depends(get_session)):
    """
    Holt das signierte Paket von GitHub und uebergibt es der Pruefkette.

    Danach steht der Zustand auf 'uploaded' wie nach einem Upload - das
    Einspielen loest der Administrator getrennt aus.
    """
    if update_manager.get_status().get("state") in ("triggered", "running"):
        raise HTTPException(400, "Es laeuft bereits ein Update. Bitte abwarten.")
    try:
        rel = github_update.neuestes_release()
        zip_bytes, name, sig = github_update.paket_holen(rel)
    except github_update.GithubUpdateError as exc:
        audit(session, who.name, "update.remote.fetch.failed", str(exc), request)
        session.commit()
        raise HTTPException(502, str(exc))
    try:
        res = update_manager.validate_and_store_update(zip_bytes, name, sig)
    except ValueError as exc:
        audit(session, who.name, "update.remote.fetch.failed",
              f"{name}: {exc}", request)
        session.commit()
        raise HTTPException(400, str(exc))
    # Der Fund ist eingespielt worden - das Band darf weg.
    _update_available_speichern(session, "")
    audit(session, who.name, "update.remote.fetch", name, request)
    session.commit()
    return res


# ======================================================================
# Frontend
# ======================================================================
FRONTEND_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "frontend"
)


class NoCacheStatic(StaticFiles):
    """
    Liefert die Oberflaeche ohne Zwischenspeicherung aus.

    Grund: index.html und app.js tragen keine Versionskennung im Namen.
    Ohne diese Kopfzeilen zeigt der Browser nach einem Update weiterhin die
    alte Fassung, bis der Nutzer von Hand neu laedt - und die Fehlersuche
    geht dann in die falsche Richtung.

    Seit das Skript in einer eigenen Datei liegt, ist das gefaehrlicher als
    zuvor: der Browser koennte ein frisches index.html mit einem alten
    app.js mischen. Beide muessen deshalb ungespeichert bleiben.
    """

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith((".html", ".js", "/")) or path in ("", "."):
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp


if os.path.isdir(FRONTEND_DIR):
    app.mount("/", NoCacheStatic(directory=FRONTEND_DIR, html=True), name="frontend")
