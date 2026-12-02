#!/usr/bin/env python3
"""
CO-37 Agent
Laeuft als Dienst (Windows) bzw. systemd-Unit (Linux).
Kommunikation ausschliesslich ausgehend per HTTPS-Polling.

Konfiguration: agent.conf im gleichen Verzeichnis oder /etc/co37/agent.conf
    server = https://patch.example.de
    token  = <agent-token>

Protokoll: agent.log neben dieser Datei, mit einer Vorgaengerfassung
agent.log.1. Unter Windows laeuft der Agent ohne Konsole - ohne diese
Datei ist jede Fehlermeldung unsichtbar.
"""
import functools
import hashlib
import json
import ntpath
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

import urllib3
import requests
from requests.adapters import HTTPAdapter

AGENT_VERSION = "0.53.0"
IS_WINDOWS = platform.system() == "Windows"


# ======================================================================
# Protokoll
# ======================================================================
# Unter Windows laeuft der Agent als pythonw.exe - ohne Konsole. Alles,
# was auf stdout oder stderr geht, verschwindet spurlos. Ein Agent, der
# bei jedem Heartbeat scheitert, meldet das zwar brav, nur liest es
# niemand: sichtbar wurde es erst beim Start von Hand aus einer Konsole.
# Darum zusaetzlich in eine Datei neben agent.py.
LOG_FILE = Path(__file__).resolve().with_suffix(".log")
LOG_MAX_BYTES = 1_000_000


def log(message: str, err: bool = False):
    """
    Schreibt ins Protokoll und zusaetzlich auf die Konsole, falls es eine
    gibt. Darf unter keinen Umstaenden eine Ausnahme durchlassen - ein
    Agent, der am Protokollieren stirbt, waere schlimmer als einer ohne
    Protokoll.
    """
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {'FEHLER ' if err else ''}{message}"
    try:
        print(line, file=sys.stderr if err else sys.stdout, flush=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        # Umlauf ueber genau eine Vorgaengerdatei. Mehr Staende bringen
        # nichts: interessant ist immer der Zeitraum um den Fehler herum.
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.with_suffix(".log.1").unlink(missing_ok=True)
            LOG_FILE.rename(LOG_FILE.with_suffix(".log.1"))
        with open(LOG_FILE, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


# ======================================================================
# Konfiguration
# ======================================================================
def find_config() -> Path:
    for path in [
        Path(__file__).parent / "agent.conf",
        Path("/etc/co37/agent.conf"),
        Path(r"C:\ProgramData\CO37\agent.conf"),
    ]:
        if path.exists():
            return path
    log("Keine agent.conf gefunden", err=True)
    sys.exit(1)


def load_config(path: Path) -> dict:
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        cfg[key.strip()] = value.strip()
    return cfg


# ----------------------------------------------------------------------
# Rechte an der Konfiguration
# ----------------------------------------------------------------------
# Aus der Sicherheitspruefung vom 2026-08-22 (F-06).
#
# In agent.conf steht das Dauertoken des Hosts. Wer es liest, kann sich
# gegenueber dem Backend als dieser Host ausgeben: Auftraege abholen,
# Ergebnisse faelschen, den Agent-Code beziehen.
#
# Unter Linux stand die Datei schon immer auf 600 und gehoert root. Unter
# Windows lief os.chmod ins Leere - es setzt dort hoechstens das
# Schreibschutz-Attribut und hat mit der Zugriffssteuerungsliste nichts zu
# tun. C:\ProgramData vererbt an neue Dateien ein Leserecht fuer
# "Benutzer"; das Token war damit fuer jedes Konto auf dem Rechner
# lesbar, auch fuer ein unprivilegiertes.
#
# Deshalb hier ausdruecklich: Vererbung abschneiden, danach nur SYSTEM und
# die lokale Administratorengruppe.
#
# Angegeben ueber SIDs, nicht ueber Namen. Auf einem deutschen Windows
# heisst die Gruppe "Administratoren", auf einem franzoesischen anders -
# ein Befehl mit dem englischen Namen scheitert dort still, und die Datei
# bliebe offen.
SID_SYSTEM = "*S-1-5-18"
SID_ADMINS = "*S-1-5-32-544"


def sichere_rechte(pfad: Path) -> bool:
    """
    Beschraenkt den Zugriff auf eine Datei auf das System und die
    Administratoren.

    Gibt zurueck, ob es gelungen ist. Ein Fehlschlag beendet den Agent
    nicht - er wuerde sonst wegen einer Nebensache gar nicht mehr
    arbeiten -, wird aber protokolliert.
    """
    if not IS_WINDOWS:
        try:
            os.chmod(pfad, 0o600)
            return True
        except OSError as exc:
            log(f"Rechte an {pfad} nicht setzbar: {exc}", err=True)
            return False

    # Drei Schritte, nicht einer (F-49 der Pruefung vom 2026-09-01).
    #
    # '/inheritance:r' entfernt nur die VERERBTEN Rechte. Ein AUSDRUECKLICH
    # gesetzter Eintrag bleibt stehen, und '/grant:r' ersetzt nur die
    # genannten Identitaeten - fremde loescht es nicht. Auf einem
    # Windows-Testhost am 2026-09-01 nachgestellt: ein Eintrag "Jeder:
    # Vollzugriff" ueberlebt die Absicherung unveraendert.
    #
    # Das ist der Weg dorthin: C:\ProgramData laesst jeden Benutzer
    # Unterverzeichnisse anlegen (vererbt "Benutzer: Write" und
    # ERSTELLER-BESITZER, ebenfalls nachgemessen). Wer dort vor der
    # Installation eine agent.conf hinterlegt und sich selbst Vollzugriff
    # gibt, kann sie danach weiter lesen und schreiben - also das
    # Dauertoken abholen und den Server umbiegen. Damit war F-06 auf
    # einem so vorbereiteten Host nie behoben.
    #
    # setowner: der Besitzer darf die Rechte jederzeit selbst wieder
    #           aendern (WRITE_DAC). Ohne diesen Schritt naehme der
    #           Angreifer sich zurueck, was wir ihm gerade nehmen.
    # reset:    setzt die Rechte auf die vom Elternteil geerbten zurueck
    #           und raeumt dabei ALLE ausdruecklichen Eintraege weg.
    # dann erst inheritance:r und grant:r wie bisher.
    #
    # Reihenfolge Ordner vor Datei ist Sache des Aufrufers - sonst erbt
    # die Datei beim reset die alten Ordnerrechte zurueck.
    schritte = (
        [_sys32("icacls.exe"), str(pfad), "/setowner", SID_ADMINS],
        [_sys32("icacls.exe"), str(pfad), "/reset"],
        [_sys32("icacls.exe"), str(pfad), "/inheritance:r",
         "/grant:r", f"{SID_SYSTEM}:(F)", f"{SID_ADMINS}:(F)"],
    )
    for schritt in schritte:
        try:
            res = subprocess.run(schritt, capture_output=True, text=True,
                                 timeout=60)
        except Exception as exc:  # noqa: BLE001
            log(f"icacls nicht ausfuehrbar: {exc}", err=True)
            return False
        if res.returncode != 0:
            log(f"Rechte an {pfad} nicht setzbar ({schritt[2]}): "
                f"{(res.stderr or res.stdout).strip()[:200]}", err=True)
            return False
    return True


CFG_PATH = find_config()
CFG = load_config(CFG_PATH)
SERVER = CFG["server"].rstrip("/")
TOKEN = CFG.get("token", "").strip()
VERIFY = CFG.get("verify_ssl", "true").lower() != "false"
if not VERIFY:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Accept-Encoding wird ABSICHTLICH gesetzt, nicht requests ueberlassen.
#
# requests traegt sonst ein, was urllib3 zu koennen glaubt - und das ist
# auf openSUSE Leap 16.0 auch "zstd". urllib3 2.5.0 spricht dort aber ein
# anderes zstd-Modul an, als es erwartet: es greift auf .eof zu, was der
# Decompressor des Pakets python313-zstandard nicht hat. Ergebnis am
# 2026-09-09 auf LEAP gemessen:
#
#     AttributeError: 'zstd.ZstdDecompressor' object has no attribute 'eof'
#
# Der Agent stirbt damit an der ERSTEN Antwort, die der Server oder ein
# Reverse Proxy zstd-komprimiert ausliefert - nach der Anmeldung, die
# serverseitig schon durch ist. Der Host steht dann im Dashboard und
# bekommt trotzdem nie ein Token.
#
# Es ist ein Packungsfehler der Distribution, kein Fehler von CO-37. Nur
# nuetzt uns das nichts: der Agent laeuft auf fremden Anlagen mit deren
# Python, und was er dort vorfindet, koennen wir nicht aussuchen. Also
# nennen wir die Verfahren, die seit Jahrzehnten ueberall gleich
# funktionieren. Die Antworten sind JSON von wenigen Kilobyte - zstd
# spart daran nichts, was den Ausfall aufwiegt.
HEADERS = {"Content-Type": "application/json",
           "Accept-Encoding": "gzip, deflate"}


def clear_token():
    """
    Verwirft das eigene Token. Notwendig, wenn das Backend es nicht mehr
    kennt - etwa weil der Host dort entfernt oder die Datenbank ersetzt
    wurde. Der Agent meldet sich danach neu an.
    """
    global TOKEN
    TOKEN = ""
    try:
        lines = [
            line for line in CFG_PATH.read_text(encoding="utf-8").splitlines()
            if (line.split("=")[0].strip() if "=" in line else "") != "token"
        ]
        CFG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sichere_rechte(CFG_PATH)
    except OSError as exc:
        log(f"Konfiguration nicht schreibbar: {exc}", err=True)


# Was als Token durchgeht. Der Server liefert secrets.token_urlsafe(32),
# also Base64 mit URL-Alphabet - mehr braucht es hier nicht.
TOKEN_ERLAUBT = re.compile(r"^[A-Za-z0-9._-]{16,512}$")


def set_token(token: str):
    """Speichert das erhaltene Dauertoken und entfernt das Enrollment-Token."""
    global TOKEN

    # F-26: der Wert kommt aus einer Serverantwort und wird gleich
    # zeilenweise in agent.conf geschrieben. Ohne Pruefung reicht ein
    # Zeilenumbruch darin, um weitere Konfigurationszeilen einzuschleusen -
    # und load_config() nimmt bei mehrfachem Schluessel den zuletzt
    # gelesenen. Ein Token der Form
    #
    #     abc\nserver = http://angreifer\nverify_ssl = false
    #
    # haette den Agenten dauerhaft umgelenkt und die Zertifikatspruefung
    # abgeschaltet. Erreichbar war das fuer jeden, der die Verbindung
    # kontrolliert: die Anmeldung laeuft ohne Token, und eine Neuanmeldung
    # laesst sich mit zwei Antworten 401 erzwingen.
    if not TOKEN_ERLAUBT.match(token or ""):
        raise ValueError(
            "Der Server hat ein Token in unerwarteter Form geliefert - "
            "es wird nicht gespeichert.")

    TOKEN = token
    lines, seen = [], False
    for line in CFG_PATH.read_text(encoding="utf-8").splitlines():
        key = line.split("=")[0].strip() if "=" in line else ""
        if key == "token":
            lines.append(f"token = {token}")
            seen = True
        else:
            lines.append(line)
    if not seen:
        lines.append(f"token = {token}")
    CFG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    sichere_rechte(CFG_PATH)


# Hat der Rueckfall auf den Zertifikatsspeicher des Systems schon einmal
# gegriffen? Wird mitgemeldet, damit er nicht still zur Dauerloesung wird.
RUECKFALL_AKTIV = False


class _SystemspeicherAdapter(HTTPAdapter):
    """
    Verbindet ueber die Wurzelzertifikate des BETRIEBSSYSTEMS statt ueber
    das mitgelieferte Buendel.

    Der Umweg ueber einen Adapter ist nicht Geschmackssache: requests
    nimmt bei verify True, False oder einen Pfad - keinen SSLContext. Und
    ein Pfad hilft hier nicht, denn der Windows-Zertifikatsspeicher ist
    keine Datei. ssl.create_default_context() liest ihn (ROOT), und der
    Kontext kommt nur ueber den PoolManager herein.

    Geprueft wird weiter. Der Rueckfall wechselt die Vertrauensquelle, er
    schaltet nichts ab.
    """

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = ssl.create_default_context()
        return super().init_poolmanager(*args, **kwargs)

    def cert_verify(self, conn, url, verify, cert):
        # requests prueft hier sonst die Buendeldatei - auch mit eigenem
        # Kontext - und wirft dasselbe OSError wie ohne Rueckfall; dazu
        # setzte es ca_certs auf genau diese Datei. Gemessen auf dem
        # Windows-Testhost am 2026-11-29: der Rueckfall kam so nie durch.
        # Geprueft wird weiter (CERT_REQUIRED), nur gegen den Kontext.
        if url.lower().startswith("https") and verify:
            conn.cert_reqs = "CERT_REQUIRED"
            conn.ca_certs = None
            conn.ca_cert_dir = None
            return
        super().cert_verify(conn, url, verify, cert)


def _buendel_defekt(exc: BaseException) -> bool:
    """
    Liegt dieser Fehler am mitgelieferten Zertifikatsbuendel?

    Zwei Formen, und die zweite ist die, um die es ueberhaupt geht:

    FEHLT die Datei, prueft requests das in HTTPAdapter.cert_verify() -
    vor jedem Verbindungsaufbau und ausserhalb seiner
    Ausnahmeumwandlung - und wirft ein nacktes OSError
    ("Could not find a suitable TLS CA certificate bundle"). Das ist
    KEINE SSLError. Genau dieser Fall ist am 2026-11-18 eingetreten; eine
    Behandlung, die nur SSLError faengt, haette ihn verfehlt.

    IST die Datei da, aber unbrauchbar (abgeschnitten, verfaelscht),
    scheitert erst der Aufbau, und dann ist es eine SSLError.

    Der Ausschluss von RequestException ist nicht Zierde:
    requests.exceptions.RequestException erbt selbst von OSError. Ohne
    diese Zeile wuerde jeder Verbindungs- und Zeitfehler eine zweite,
    genauso aussichtslose Verbindung kosten - und jeden Host, der nur
    offline ist, als "ueber den Systemspeicher gemeldet" ausweisen.
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return True
    return (isinstance(exc, OSError)
            and not isinstance(exc, requests.exceptions.RequestException))


def _systemspeicher_session():
    """
    Eine Sitzung fuer den Rueckfall. Bewusst ohne Zwischenspeicher: der
    Fall tritt selten ein, und eine aufgehobene Sitzung waere Zustand,
    der sich in den Pruefreihen zwischen zwei Faellen mitschleppt.
    """
    sitzung = requests.Session()
    sitzung.mount("https://", _SystemspeicherAdapter())
    return sitzung


def _anfrage(method: str, url: str, **argumente):
    """
    Die eine Stelle, an der der Agent requests aufruft - mit Rueckfall auf
    den Zertifikatsspeicher des Systems. Jeder Weg zum Server geht hier
    durch: am 2026-11-29 kam der Heartbeat ueber den Rueckfall, der
    Download des MSI ging an ihm vorbei, und die Reparatur des Pakets
    scheiterte an genau dem fehlenden Buendel, das sie ersetzen sollte.
    """
    global RUECKFALL_AKTIV
    try:
        antwort = requests.request(method, url, **argumente)
        # Traegt das Buendel wieder, ist der Rueckfall vorbei (N8): sonst
        # meldete ein einzelner TLS-Fehler den Host bis zum Prozessende
        # als "Laufzeit unvollstaendig".
        RUECKFALL_AKTIV = False
        return antwort
    except OSError as exc:
        if not _buendel_defekt(exc):
            raise
        # Am 2026-11-18 fehlte auf einem Host certifi/cacert.pem. Der
        # Agent konnte damit nicht mehr melden, dass ihm etwas fehlt -
        # die Selbstpruefung waere genau im belegten Fall wirkungslos
        # gewesen. Deshalb EINMAL wiederholen, ueber die
        # Wurzelzertifikate des Betriebssystems.
        #
        # Ausgeloest wird das am gescheiterten Aufbau und nicht an der
        # Dateipruefung: eine abgeschnittene, aber lesbare PEM faellt
        # durch jede Lesbarkeitspruefung und scheitert erst hier.
        #
        # Scheitert auch die Wiederholung, fliegt die Ausnahme weiter.
        # Ein dritter Versuch waere nur eine Verzoegerung.
        if not RUECKFALL_AKTIV:
            log("TLS-Aufbau mit dem mitgelieferten Zertifikatsbuendel "
                "gescheitert - Wiederholung ueber den Zertifikatsspeicher "
                "des Systems. Die mitgelieferte Laufzeit ist vermutlich "
                "unvollstaendig.", err=True)
        RUECKFALL_AKTIV = True
        return _systemspeicher_session().request(method, url, **argumente)


def api(method: str, path: str, payload=None, params=None, timeout=120, auth=True):
    headers = dict(HEADERS)
    if auth:
        headers["X-Agent-Token"] = TOKEN
    resp = _anfrage(method, f"{SERVER}{path}", json=payload, params=params,
                    headers=headers, verify=VERIFY, timeout=timeout)
    resp.raise_for_status()
    return resp.json() if resp.content else {}


# Umgebung fuer Aufrufe, deren AUSGABE ausgewertet wird.
#
# zypper und dnf uebersetzen ihre Meldungen. Auf einem deutschen System
# heisst die Zeile, hinter der die zu aktualisierenden Pakete stehen,
# nicht "The following packages are going to be upgraded" - und ein
# Auswerter, der danach sucht, findet dort nichts und meldet null
# Updates. Kein Fehler, keine Meldung, nur eine falsche Zahl.
#
# Bewusst NICHT fuer die Patchlaeufe selbst: deren Ausgabe liest ein
# Mensch im Auftragsprotokoll, und die darf in seiner Sprache bleiben.
C_UMGEBUNG = {"LC_ALL": "C", "LANG": "C"}


def run(cmd: list[str], timeout=3600, env: dict = None) -> tuple[int, str]:
    try:
        umgebung = None
        if env:
            umgebung = dict(os.environ)
            umgebung.update(env)
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace", env=umgebung,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "Zeitueberschreitung"
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


class LogSink:
    """
    Sammelt Ausgabezeilen und schickt sie gebuendelt ans Backend.

    Nicht jede Zeile einzeln: bei 'apt upgrade' waeren das hunderte Anfragen.
    Gebuendelt alle FLUSH_SECONDS oder ab FLUSH_LINES Zeilen.
    """
    FLUSH_SECONDS = 1.5
    FLUSH_LINES = 40

    def __init__(self, job_id: int):
        self.job_id = job_id
        self.buffer: list[str] = []
        self.last_flush = time.monotonic()
        self.stopped = False        # Obergrenze erreicht
        self.local: list[str] = []  # vollstaendige Kopie fuer den Abschlussbericht

    def write(self, line: str, progress: str = None):
        line = line.rstrip("\n")
        self.local.append(line)
        if len(self.local) > 4000:
            del self.local[:1000]
        if self.stopped:
            return
        self.buffer.append(line)
        if (len(self.buffer) >= self.FLUSH_LINES
                or time.monotonic() - self.last_flush >= self.FLUSH_SECONDS
                or progress):
            self.flush(progress)

    def flush(self, progress: str = None):
        if self.stopped or (not self.buffer and not progress):
            return
        text = "\n".join(self.buffer)
        self.buffer.clear()
        self.last_flush = time.monotonic()
        try:
            res = api("POST", "/api/v1/agent/job-log", {
                "job_id": self.job_id, "text": text, "progress": progress,
            }, timeout=30)
            if res.get("truncated"):
                self.stopped = True
        except Exception:  # noqa: BLE001
            # Protokollierung darf den Auftrag nie zum Scheitern bringen
            pass

    def tail(self, limit: int = 40000) -> str:
        return "\n".join(self.local)[-limit:]


def run_streaming(cmd: list[str], sink: LogSink, timeout=7200,
                  progress_prefix: str = None) -> int:
    """
    Fuehrt einen Befehl aus und liest die Ausgabe zeilenweise mit, statt bis
    zum Ende zu sammeln. Nur so entsteht eine laufende Ausgabe.
    """
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except Exception as exc:  # noqa: BLE001
        sink.write(f"Start fehlgeschlagen: {exc}")
        return 1

    deadline = time.monotonic() + timeout
    count = 0
    try:
        for line in proc.stdout:
            count += 1
            if progress_prefix and count % 20 == 0:
                sink.write(line, progress=f"{progress_prefix} ({count} Zeilen)")
            else:
                sink.write(line)
            if time.monotonic() > deadline:
                proc.kill()
                sink.write("Zeitueberschreitung - Vorgang abgebrochen")
                return 124
    finally:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        sink.flush()
    return proc.returncode if proc.returncode is not None else 1


# powershell.exe schreibt in der Konsolen-Codepage, unter deutschem
# Windows meist cp850. Python dekodiert die Ausgabe als UTF-8, wodurch
# jeder Umlaut als Ersatzzeichen ankam. Statt beim Dekodieren zu raten,
# wird die Ausgabekodierung im Skript festgelegt.
# Windows-Hilfsprogramme mit vollem Pfad (F-47 der Pruefung vom
# 2026-08-31). Der Agent laeuft als SYSTEM. CreateProcess durchsucht bei
# einem blossen Namen unter anderem das aktuelle Verzeichnis und PATH -
# beides muss nicht dem gehoeren, dem der Prozess gehoert. Ob das auf
# einem konkreten Windows ausnutzbar ist, haengt am Arbeitsverzeichnis
# der geplanten Aufgabe und daran, ob ein PATH-Eintrag beschreibbar ist;
# das laesst sich ohne Windows nicht abschliessend klaeren. Der volle
# Pfad kostet nichts und macht die Frage gegenstandslos.
#
# Faellt auf den blossen Namen zurueck, wenn die Datei nicht dort liegt -
# ein Agent, der wegen eines ungewoehnlichen Windows gar nichts mehr tut,
# waere der schlechtere Tausch.
def _sys32(name: str) -> str:
    if not IS_WINDOWS:
        return name
    pfad = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name
    return str(pfad) if pfad.is_file() else name


POWERSHELL = _sys32("WindowsPowerShell\\v1.0\\powershell.exe")
SHUTDOWN = _sys32("shutdown.exe")

PS_UTF8 = (
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
    "$OutputEncoding = [Text.Encoding]::UTF8\n"
)


def powershell_streaming(script: str, sink: LogSink, timeout=7200,
                         progress_prefix: str = None) -> int:
    return run_streaming(
        [POWERSHELL, "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", PS_UTF8 + script],
        sink, timeout=timeout, progress_prefix=progress_prefix,
    )


def powershell(script: str, timeout=3600) -> tuple[int, str]:
    return run(
        [POWERSHELL, "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", PS_UTF8 + script],
        timeout=timeout,
    )


# ======================================================================
# Reboot-Erkennung
# ======================================================================
PS_REBOOT_CHECK = r"""
$reasons = @()
$paths = @{
  'windows_update' = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired';
  'cbs_pending'    = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending';
  'cbs_inprogress' = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootInProgress';
  'cbs_packages'   = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\PackagesPending'
}
foreach ($k in $paths.Keys) { if (Test-Path $paths[$k]) { $reasons += $k } }

$sm = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager'
$pfro = (Get-ItemProperty -Path $sm -Name PendingFileRenameOperations -ErrorAction SilentlyContinue)
if ($pfro.PendingFileRenameOperations) { $reasons += 'pending_rename' }

$cn = 'HKLM:\SYSTEM\CurrentControlSet\Services\Netlogon'
if ((Test-Path "$cn\JoinDomain") -or (Test-Path "$cn\AvoidSpnSet")) { $reasons += 'netlogon' }

# Als letzte Zeile, damit die Auswertung nicht von Warnungen gestoert wird
"REASONS=" + ($reasons -join ',')
"""

# Gruende, die einen Neustart nur anzeigen, ihn aber nicht rechtfertigen.
#
# PendingFileRenameOperations wird von allem Moeglichen gefuellt - OneDrive
# und der Edge-Updater tragen dort staendig alte DLLs zum Aufraeumen ein,
# voellig unabhaengig von Windows Update. Wer darauf automatisch neu
# startet, startet Server wegen Fremdsoftware neu, ohne dass je ein Update
# dahintersteckt. Fuer die Anzeige bleibt der Grund sichtbar.
WEAK_REBOOT_REASONS = {"pending_rename"}


def own_version() -> str:
    """
    Liest AGENT_VERSION aus der eigenen Datei.

    Notwendig, weil bei einer Aktualisierung ohne Neustart die Datei bereits
    die neue Nummer traegt, der laufende Prozess aber noch die alte Konstante
    im Speicher haelt. Ohne das meldete der Agent dauerhaft die alte Version
    und gaelte faelschlich als veraltet.
    """
    try:
        for line in Path(__file__).resolve().read_text(encoding="utf-8").splitlines():
            if line.startswith("AGENT_VERSION"):
                return line.split("=")[1].strip().strip('"\'')
    except Exception:  # noqa: BLE001
        pass
    return AGENT_VERSION


def _normname(name: str) -> str:
    """
    Paketnamen nach PEP 503 vergleichbar machen.

    Dieselben zwei Zeilen stehen als normname() in packaging/build_msi.py.
    Doppelt, und das ist hier unvermeidlich: der Agent bekommt packaging/
    nicht mitgeliefert. Wer die eine aendert, aendert die andere mit -
    sonst meldet der Server fuer gesunde Hosts Abweichungen.
    """
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def bundled_stand(site_dir: Optional[Path] = None) -> Optional[dict]:
    """
    Was dieser Agent an eigener Laufzeit mitbringt: die Python-Fassung und
    die Bibliotheken aus seinem site-packages.

    Warum das ueberhaupt gemeldet wird: self_update() tauscht nur diese
    Datei aus. Laufzeit und Raeder kommen allein ueber eine
    Neuinstallation des Pakets auf den Host - ein Agent mit aktueller
    AGENT_VERSION kann also eine veraltete Laufzeit fahren. Bis 0.50.1
    war das nirgends sichtbar: der Server zeigte die Agent-Version und
    hielt den Host fuer aktuell, waehrend dort ein Python mit offenen
    Sicherheitskorrekturen lief.

    Aufgezaehlt wird, was WIRKLICH daliegt - die .dist-info in
    site-packages -, nicht eine im Quelltext hinterlegte Namensliste.
    Eine solche Liste waere nach einer Selbstaktualisierung die Liste des
    SERVERS und nicht der eigene Stand, und eine unerwartete zusaetzliche
    Bibliothek bliebe damit unsichtbar.

    Name und Fassung kommen aus dem Verzeichnisnamen, genau wie in
    lies_installiert() in packaging/build_msi.py. Zwei verschieden
    gewonnene Angaben zu vergleichen waere die Sorte Unterschied, die
    erst beim Kunden auffaellt.

    site_dir ist nur fuer die Pruefung da. Ohne Parameter liefert die
    Funktion unter Linux None: dort kommt Python aus der Distribution und
    CO-37 liefert nichts mit, es gibt also nichts zu melden.
    """
    if site_dir is None:
        if not IS_WINDOWS:
            return None
        # Die Embeddable liegt unter <Installation>\python, die Raeder
        # darin unter Lib\site-packages (packaging/build_msi.py:683).
        site_dir = Path(sys.executable).resolve().parent / "Lib" / "site-packages"
    pakete: dict[str, str] = {}
    try:
        eintraege = sorted(Path(site_dir).glob("*.dist-info"))
    except OSError:
        eintraege = []
    for eintrag in eintraege:
        name, _, fassung = eintrag.name[: -len(".dist-info")].rpartition("-")
        # Ausgelassen statt geraten: ohne Fassungsteil im Namen liesse
        # sich nur vermuten, und eine Vermutung erzeugt beim Vergleich
        # gegen das Paket einen Hinweis, den niemand aufloesen kann.
        if name and fassung:
            pakete[_normname(name)] = fassung
    return {"python": platform.python_version(), "packages": pakete}


LAUFZEIT_LISTE = "laufzeit.json"
# Mehr Eintraege nuetzen niemandem und wuerden bei jedem Heartbeat
# mitreisen: fehlt python\ ganz, sind es mehrere hundert.
LAUFZEIT_MAX_MELDUNG = 10


def _laufzeit_vorhanden(basis: Path) -> dict:
    """
    Was wirklich unter python\\ liegt, mit denselben Schluesseln wie die
    Liste: klein geschrieben, "/" als Trenner, __pycache__ ausgelassen.

    Dieselbe Aufzaehlung steht als laufzeit_liste() in
    packaging/build_msi.py. Doppelt, und das ist hier unvermeidlich: der
    Agent bekommt packaging/ nicht mitgeliefert - dieselbe Lage wie bei
    _normname(). Wer die eine aendert, aendert die andere mit, sonst
    meldet jeder gesunde Host Abweichungen.

    Verglichen wird ueber das AUFGEZAEHLTE Verzeichnis und nicht ueber
    einen Pfadzugriff mit dem Schluessel: unter Windows findet ein
    kleingeschriebener Pfad die Datei, auf jedem anderen System nicht -
    und die Pruefreihen laufen unter Linux.
    """
    gefunden: dict[str, Path] = {}
    try:
        eintraege = sorted(basis.rglob("*"))
    except OSError:
        return gefunden
    for pfad in eintraege:
        try:
            if not pfad.is_file():
                continue
            teile = pfad.relative_to(basis).parts
        except OSError:
            continue
        if "__pycache__" in teile:
            continue
        gefunden["/".join(teile).lower()] = pfad
    return gefunden


def _cacert_brauchbar(pfad: Path) -> bool:
    """
    Fuer cacert.pem reicht Plausibilitaet, und zwar mit Absicht.

    In Anlagen mit eigener Zertifizierungsstelle wird die interne CA an
    das mitgelieferte Buendel gehaengt - der einzige Weg, dem
    mitgelieferten Python eine solche CA beizubringen, ohne verify
    abzuschalten. Auf Groesse oder Pruefsumme geprueft waere jede solche
    Anlage dauerhaft auffaellig, und ein Hinweis, der immer steht, wird
    nicht gelesen.

    (Bis zum 2026-11-19 stand hier ein Verweis auf REVERSE-PROXY.md. Dort
    ist dieser Eingriff NICHT beschrieben - der Verweis war falsch, und
    eine Begruendung, die auf eine nicht vorhandene Anleitung zeigt,
    haelt der Frage "kann das weg?" nicht stand.)
    """
    try:
        text = pfad.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "-----BEGIN CERTIFICATE-----" in text


def laufzeit_pruefen(wurzel: Optional[Path] = None) -> Optional[dict]:
    """
    Ist die mitgelieferte Laufzeit noch die, die das Paket hineingelegt
    hat? Vergleicht python\\ gegen laufzeit.json aus demselben Paket.

    Anlass war der 2026-11-18: nach einem MSI-Upgrade fehlte
    certifi/cacert.pem, der Agent lief in einen TLS-Fehler, und im
    Backend war davon nur "seit X Minuten nicht gesehen" zu sehen. Die
    Ursache ist bis heute nicht reproduziert; diese Pruefung behebt sie
    nicht, sie macht den Schaden sichtbar - egal woher er kommt.

    Die Liste ist UNSIGNIERT. Wer das Installationsverzeichnis
    beschreiben kann, kann sie auch aendern: das hier erkennt Unfaelle,
    keine Angreifer.

    zustand ist eines von:
      ok             - alles da und unveraendert
      unvollstaendig - mindestens eine Datei fehlt oder weicht ab
      unpruefbar     - keine oder keine lesbare Liste. Ausdruecklich
                       NICHT "ok": eine Pruefung, die nichts angesehen
                       hat, darf nicht gruen melden. Ausdruecklich auch
                       kein Hinweis in der Hostzeile - am Tag der
                       Veroeffentlichung hat kein Host die neue MSI.

    Ohne wurzel unter Linux None: dort kommt Python aus der Distribution,
    CO-37 liefert keine Laufzeit mit, und es gibt nichts zu melden.
    wurzel ist nur fuer die Pruefung da.
    """
    if wurzel is None:
        if not IS_WINDOWS:
            return None
        wurzel = Path(__file__).resolve().parent
    wurzel = Path(wurzel)
    leer = {"zustand": "unpruefbar", "fehlend": [], "abweichend": [],
            "mehr": 0, "liste": ""}
    try:
        roh = json.loads((wurzel / LAUFZEIT_LISTE).read_text(encoding="utf-8"))
        soll = roh["dateien"]
        if not isinstance(soll, dict):
            raise ValueError("dateien ist kein Verzeichnis")
        fassung = str(roh.get("version", ""))
    except Exception:  # noqa: BLE001
        # Der Agent darf an seiner eigenen Pruefung nicht sterben.
        return leer

    vorhanden = _laufzeit_vorhanden(wurzel / "python")
    fehlend, abweichend = [], []
    for schluessel, erwartet in sorted(soll.items()):
        name = str(schluessel).replace("\\", "/").lower()
        pfad = vorhanden.get(name)
        if pfad is None:
            fehlend.append(name)
            continue
        if name.rsplit("/", 1)[-1] == "cacert.pem":
            if not _cacert_brauchbar(pfad):
                abweichend.append(name)
            continue
        if not isinstance(erwartet, dict):
            abweichend.append(name)
            continue
        try:
            if pfad.stat().st_size != erwartet.get("groesse"):
                abweichend.append(name)
                continue
            summe = hashlib.sha256()
            with pfad.open("rb") as fh:
                for block in iter(lambda: fh.read(1024 * 1024), b""):
                    summe.update(block)
        except OSError:
            abweichend.append(name)
            continue
        if summe.hexdigest() != erwartet.get("sha256"):
            abweichend.append(name)

    mehr = max(0, len(fehlend) - LAUFZEIT_MAX_MELDUNG) \
        + max(0, len(abweichend) - LAUFZEIT_MAX_MELDUNG)
    return {
        "zustand": "unvollstaendig" if (fehlend or abweichend) else "ok",
        "fehlend": fehlend[:LAUFZEIT_MAX_MELDUNG],
        "abweichend": abweichend[:LAUFZEIT_MAX_MELDUNG],
        "mehr": mehr,
        "liste": fassung,
    }


def installierte_python(wurzel: Optional[Path] = None) -> Optional[str]:
    """
    Die Python-Fassung, die auf der PLATTE liegt - nicht die, mit der
    dieser Prozess laeuft.

    Der Unterschied ist der Anlass fuer diese Funktion. Am 2026-11-19
    meldete ein Host nach einer MSI-Installation weiter eine veraltete
    Laufzeit, obwohl alles richtig installiert war:
    platform.python_version() sagt, mit welchem Interpreter der Prozess
    GESTARTET ist, und das laesst sich durch erneutes Lesen nicht
    aktualisieren. Ein laufender Python-Prozess kann seine eigene
    Interpreter-DLL nicht tauschen.

    Deshalb wird die installierte Fassung beim Interpreter selbst
    erfragt. None heisst "nicht ermittelbar" - dann gilt weiter die
    laufende Zahl. Lieber die alte Wahrheit als eine geratene.
    """
    if wurzel is None:
        wurzel = Path(__file__).resolve().parent
    exe = Path(wurzel) / "python" / ("python.exe" if IS_WINDOWS else "python")
    if not exe.is_file():
        return None
    try:
        res = subprocess.run([str(exe), "-V"], capture_output=True, text=True,
                             timeout=30)
    except Exception:  # noqa: BLE001
        return None
    treffer = re.search(r"Python\s+([0-9][0-9.a-zA-Z+]*)",
                        (res.stdout or "") + (res.stderr or ""))
    return treffer.group(1) if treffer else None


# Die Momentaufnahme des eigenen Prozesses, EINMAL beim Laden des Moduls.
#
# Das ist die einzige Stelle, an der sie entstehen kann: die Platte laesst
# sich jederzeit erneut lesen, der Speicher des laufenden Prozesses nicht.
# Wer diese Zeile in stand_melden() verschiebt, nimmt der Funktion ihren
# Sinn - dann meldet der Agent zweimal die Platte und nie, was er fuehrt.
LAUFT = bundled_stand()

# Wie oft die Dateipruefung hoechstens laeuft. Sie liest rund 40 MB;
# das gehoert nicht in einen Minutentakt. Vor einem Selbstneustart wird
# der Takt eigens zurueckgesetzt (neustart_faellig, Grund "warten"),
# damit der zweite Blick wirklich ein zweiter ist.
LAUFZEIT_TAKT = 3600

# Solange etwas nicht stimmt, wird haeufiger nachgesehen. Zwei Gruende,
# beide aus der Pruefung vom 2026-11-19:
#
# Eine Reparatur mit "msiexec /fa" schreibt DIESELBEN Fassungen zurueck.
# Der Paketstand aendert sich dabei nicht, der Aenderungsvergleich
# schlaegt also nicht an - mit dem langen Takt stuende der Hinweis bis zu
# eine Stunde weiter, obwohl auf der Platte alles stimmt. Das waere
# genau die Beschwerde, derentwegen es diese Funktion gibt.
#
# Und ein Befund, der mitten in einer laufenden Installation entsteht -
# die .dist-info sind schon geschrieben, python\ noch nicht fertig -,
# waere ein Fehlalarm, der eine Stunde haelt. So verschwindet er von
# selbst, sobald die Installation durch ist.
LAUFZEIT_TAKT_KURZ = 120

_STAND_PAKETE = None     # der zuletzt gelesene Paketstand
_STAND_LAUFZEIT = None   # der zuletzt gebildete Laufzeitbefund
_STAND_GEPRUEFT = None   # monotone Zeit der letzten Dateipruefung
_STAND_ZUSTAND = None    # Zustand beim letzten Protokolleintrag
_STAND_PY_PLATTE = None  # die zuletzt ermittelte installierte Python-Fassung


# Wo das zuletzt versuchte Neustartziel steht. Neben agent.py, damit es
# den Neustart ueberlebt - genau dafuer ist es da.
NEUSTART_MERKER = "neustart-ziel"

# Die moeglichen Gruende. Der Server kennt dieselbe Menge; ein Grund, den
# er nicht kennt, wird dort verworfen statt angezeigt.
NEUSTART_GRUENDE = ("gleich", "aus", "auftrag", "laufzeit", "warten",
                    "zweiter", "rueckweg", "gescheitert", "ok")

_NEUSTART_GESEHEN = None   # das Ziel, das beim vorigen Heartbeat abwich
_NEUSTART_GRUND = None     # wird beim naechsten Heartbeat mitgemeldet
_NEUSTART_FEHLER = None    # das Ziel, bei dem das Handeln misslang

PS_AUFGABE_PRUEFEN = r"""
$ErrorActionPreference = 'Stop'
try { $t = Get-ScheduledTask -TaskPath '\' -TaskName 'CO37Agent' }
catch { 'FEHLT'; exit }
if ($t.State -eq 'Disabled') { 'AUS'; exit }
$a = @($t.Actions)[0]
if (-not $a) { 'OHNE_AKTION'; exit }
$exe = $a.Execute
if ($exe) { $exe = $exe.Trim('"') }
$arg = $a.Arguments
if ($arg) { $arg = $arg.Trim('"') }
if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { 'EXE_FEHLT'; exit }
if ([IO.Path]::GetFileName($exe) -ne 'pythonw.exe') { 'EXE_FREMD'; exit }
if (-not $arg -or -not (Test-Path -LiteralPath $arg)) { 'ARG_FEHLT'; exit }
if ([IO.Path]::GetFileName($arg) -ne 'agent.py') { 'ARG_FREMD'; exit }
$w = @($t.Triggers)[0].Repetition
if (-not $w -or $w.Interval -ne 'PT5M') { 'OHNE_WIEDERHOLUNG'; exit }
if ($w.StopAtDurationEnd) { 'WIEDERHOLUNG_LAEUFT_AUS'; exit }
'OK'
"""


def rueckweg_bestaetigt() -> bool:
    """
    Kommt der Agent nach dem Beenden wieder?

    Unter Linux ja: die systemd-Unit traegt Restart=always.

    Unter Windows haengt es an der geplanten Aufgabe, und hier wird
    GENAUER hingesehen als nur "ist sie da". Eine Aufgabe kann vorhanden
    und eingeschaltet sein und nach einer halb durchgelaufenen
    Installation trotzdem ins Leere zeigen. Weil der Schalter ab Werk an
    ist, wird deshalb auch geprueft, ob ihr Aufruf auf eine pythonw.exe
    und eine agent.py zeigt, die es in diesem Moment gibt.

    Und die WIEDERHOLUNG, denn die ist der Rueckweg: der Ausloeser der
    Aufgabe ist ein Once, verbraucht nach der Installation. Erst die
    Fuenfminutenwiederholung holt den Agenten zurueck. Der Installer
    setzt sie nach und WARNT nur, wenn das misslingt ("Warnung:
    5-Minuten-Wiederholung nicht gesetzt", packaging/build_msi.py) - auf
    so einem Host waere ohne diese Pruefung alles in Ordnung gemeldet
    und der Agent nach dem Beenden bis zum Systemstart weg.

    Jede Ausnahme ergibt False. Nicht bestaetigt heisst nicht beenden -
    ein Agent, der sich beendet und nicht wiederkommt, ist schlimmer als
    ein falscher Hinweis.
    """
    if not IS_WINDOWS:
        return True
    try:
        code, out = powershell(PS_AUFGABE_PRUEFEN, timeout=60)
    except Exception:  # noqa: BLE001
        return False
    if code != 0:
        return False
    return any(zeile.strip() == "OK" for zeile in out.splitlines())


def _neustart_ziel(stand: dict) -> str:
    """
    Kennung des Stands, der nach dem Neustart laufen soll.

    Nicht die Fassungsnummer allein: es geht um Python UND die acht
    Bibliotheken. Hebt ein Release nur eine Bibliothek an, bleibt die
    Python-Zahl gleich - ein Vergleich nur darueber haette 0.48.0 nicht
    gesehen und den Host stillschweigend mit altem certifi im Speicher
    weiterlaufen lassen.
    """
    rohdaten = json.dumps({"python": stand.get("python"),
                           "packages": stand.get("packages") or {}},
                          sort_keys=True)
    return hashlib.sha256(rohdaten.encode("utf-8")).hexdigest()[:16]


def _merkerdatei(wurzel: Optional[Path] = None) -> Path:
    """
    Wo der Merker liegt. Das Verzeichnis ist ein Parameter, damit der
    Rundlauf schreiben-lesen-loeschen pruefbar ist; ohne Angabe neben
    agent.py, damit er den Neustart ueberlebt.
    """
    return (wurzel or Path(__file__).resolve().parent) / NEUSTART_MERKER


def versuchtes_ziel(wurzel: Optional[Path] = None) -> Optional[str]:
    """Das Ziel, fuer das schon einmal neu gestartet wurde."""
    try:
        with _merkerdatei(wurzel).open("rb") as datei:
            # Das Ziel ist 16 Hexzeichen. Mehr wird nicht gelesen: wer ins
            # Installationsverzeichnis schreiben kann, soll den Agenten
            # nicht mit einer riesigen Datei in einen MemoryError treiben.
            # Danach braeche jeder Heartbeat an derselben Stelle ab, und
            # der Host wuerde im Backend still, waehrend er noch laeuft.
            rohdaten = datei.read(64)
    except OSError:
        return None
    try:
        return rohdaten.decode("utf-8").strip() or None
    except ValueError:
        # UnicodeDecodeError ist eine Unterklasse davon: ungueltiges
        # UTF-8. Nullbytes dagegen decodieren anstandslos - die fuehren
        # nur dazu, dass der Vergleich nie anschlaegt.
        return None


def ziel_vermerken(ziel: str, wurzel: Optional[Path] = None) -> bool:
    """
    Vor dem Beenden festhalten, wofuer neu gestartet wurde. Gibt zurueck,
    ob es geklappt hat.

    Dieser Merker ist die EINZIGE Sicherung gegen eine Neustartschleife,
    die den Neustart selbst ueberlebt - der Speicher tut es nicht. Laesst
    er sich nicht schreiben, wird deshalb nicht beendet; das entscheidet
    neustart_ausfuehren().

    Geschrieben wird daneben und dann umbenannt. Ein halb geschriebener
    Merker waere ein Ziel, das zu keinem Stand passt - die Sicherung
    waere lautlos unwirksam, und genau das faellt niemandem auf.
    """
    datei = _merkerdatei(wurzel)
    neben = datei.with_name(NEUSTART_MERKER + ".neu")
    try:
        neben.write_text(ziel, encoding="utf-8")
        neben.replace(datei)
        return True
    except OSError as exc:
        log(f"Neustartziel nicht vermerkbar, daher kein Neustart: {exc}",
            err=True)
        try:
            neben.unlink()
        except OSError:
            pass
        return False


def ziel_vergessen(wurzel: Optional[Path] = None) -> None:
    """
    Den Merker loeschen, sobald gelaufener und liegender Stand gleich sind.

    Der Neustart hat gewirkt. Bliebe das Ziel liegen, waere ein spaeteres
    Release, das wieder genau auf diesen Stand fuehrt, als "schon
    erfolglos versucht" abgetan - der Neustart wuerde dann ausbleiben.
    """
    try:
        # missing_ok: im Normalfall gibt es keinen Merker, und das ist
        # kein Fehler - sonst entstuende bei jedem gesunden Heartbeat
        # eine verworfene Ausnahme.
        _merkerdatei(wurzel).unlink(missing_ok=True)
    except OSError:
        pass


def neustart_faellig(stand: Optional[dict], antwort: dict,
                     versucht: Optional[str] = None) -> tuple[bool, str]:
    """
    Darf dieser Agent sich beenden, damit er mit der neuen Laufzeit
    wiederkommt? Gibt (beenden, grund) zurueck.

    Die Reihenfolge ist Absicht: der GENAUESTE Grund gewinnt, und die
    teuerste Pruefung (der Rueckweg, ein PowerShell-Aufruf) kommt
    zuletzt.

    Die sechs Sicherungen in dieser Reihenfolge:
      5  Schalter aus            -> "aus"
      1  Auftrag in der Antwort  -> "auftrag"   (sonst verbrennt job.delivered)
      6a Laufzeit nicht ok       -> "laufzeit"  (Installation laeuft noch)
      6b erst einmal gesehen     -> "warten"
      2  Ziel schon versucht     -> "zweiter"
      3  Rueckweg unbestaetigt   -> "rueckweg"
    """
    global _NEUSTART_GESEHEN, _NEUSTART_GRUND, _STAND_GEPRUEFT
    grund = "gleich"
    beenden = False
    laeuft = (stand or {}).get("laeuft")
    if isinstance(laeuft, dict) and stand:
        platte = {"python": stand.get("python"),
                  "packages": stand.get("packages") or {}}
        gleich = (laeuft.get("python") == platte["python"]
                  and (laeuft.get("packages") or {}) == platte["packages"])
        if gleich:
            _NEUSTART_GESEHEN = None
            # Nur auf BELASTBAREN Befund vergessen. Ist die Laufzeit
            # nicht als "ok" vermessen, kann "gleich" auch daher kommen,
            # dass die Messung ausgefallen ist - und dann wuerde die
            # einzige Sicherung gegen eine Neustartschleife ausgerechnet
            # auf fehlende Belege geloescht.
            if ((stand.get("laufzeit") or {}).get("zustand")) == "ok":
                ziel_vergessen()
        else:
            ziel = _neustart_ziel(stand)
            if not antwort.get("agent_laufzeit_neustart"):
                # Nicht "is False": ein aelteres Backend kennt den
                # Schluessel nicht und schickt ihn nicht mit. Dort gibt es
                # auch keinen Schalter, mit dem ein Administrator das
                # verhindern koennte - also gilt Schweigen als Nein.
                grund = "aus"
            elif antwort.get("jobs"):
                grund = "auftrag"
            elif ((stand.get("laufzeit") or {}).get("zustand")) != "ok":
                # Der Installer tauscht noch Dateien: python.exe -V sagt
                # schon die neue Zahl, der Baum ist aber unvollstaendig.
                # Ein Beenden hier ist der teuerste Fehlschlag.
                grund = "laufzeit"
            elif _NEUSTART_GESEHEN != ziel:
                _NEUSTART_GESEHEN = ziel
                # Der zweite Blick soll zweimal MESSEN, nicht zweimal
                # dieselbe Messung auswerten: ohne das hier haette
                # stand_melden() den Befund aus dem Takt wiederverwendet,
                # und die Sicherung waere nur eine Verzoegerung.
                _STAND_GEPRUEFT = None
                grund = "warten"
            elif versucht == ziel:
                grund = "zweiter"
            elif _NEUSTART_FEHLER == ziel:
                # Das Handeln selbst ist schon einmal misslungen - etwa
                # weil der Merker nicht schreibbar war. Ohne diesen Zweig
                # stuende weiter "ok" im Stand, das Backend blendet
                # genau das aus, und der Operator saehe "prozess_alt"
                # ohne Grund. Dazu rief der Agent in JEDEM Heartbeat
                # wieder PowerShell fuer den Rueckweg.
                grund = "gescheitert"
            elif not rueckweg_bestaetigt():
                grund = "rueckweg"
            else:
                grund = "ok"
                beenden = True
    _NEUSTART_GRUND = grund
    return beenden, grund


def neustart_ausfuehren(stand: dict) -> bool:
    """
    Der handelnde Teil: Ziel vermerken, dann neu starten. Gibt zurueck,
    ob sich dieser Prozess jetzt beenden darf.

    Die Reihenfolge ist selbst eine Sicherung. Erst der Merker, dann der
    Neustart - andersherum koennte der neue Prozess dieselbe Abweichung
    schon sehen, bevor der alte das Ziel geschrieben hat, und beide
    starten sich im Fuenfminutentakt gegenseitig neu.

    Beendet wird nur, wenn beides gelang. Scheitert der Merker, fehlt die
    Schleifensicherung; scheitert der Neustart, kommt niemand wieder. In
    beiden Faellen laeuft der Agent lieber mit alter Laufzeit weiter und
    meldet den Befund - sichtbar ist er dann immer noch.
    """
    global _NEUSTART_FEHLER
    ziel = _neustart_ziel(stand)
    if not ziel_vermerken(ziel):
        _NEUSTART_FEHLER = ziel
        return False
    if not restart_self_detached():
        log("Neustart nicht angestossen - der Agent laeuft weiter.",
            err=True)
        _NEUSTART_FEHLER = ziel
        return False
    return True


def stand_melden(jetzt: Optional[float] = None) -> Optional[dict]:
    """
    Der gemeldete Stand, bei JEDEM Heartbeat gebildet.

    Bis 0.51.3 stand hier eine Modulkonstante, gesetzt beim Start, mit
    der Begruendung, eine Neuinstallation starte den Agenten ohnehin neu.
    Am 2026-11-19 im Feld widerlegt: ein Agent, der sich selbst
    aktualisiert hat, haengt nicht mehr am Aufgabenplaner, und
    claim_single_instance() haelt jeden geplanten Start fern. Der Prozess
    laeuft damit bis zum naechsten Systemneustart durch - und meldete den
    Stand, den er irgendwann einmal gelesen hatte. Nach einer
    MSI-Installation blieb "Agent muss neu installiert werden" deshalb
    dauerhaft stehen, obwohl auf der Platte alles stimmte. Dieselbe
    Falle, derentwegen es own_version() gibt.

    Der Paketstand wird jedes Mal neu gelesen - das sind acht
    Ordnernamen. Die Dateipruefung laeuft nur getaktet, ABER sofort,
    sobald sich der Paketstand geaendert hat: eine Installation aendert
    ihn immer, und damit ist der Befund binnen eines Heartbeats aktuell,
    statt bis zu einer Stunde alt.

    jetzt ist eine monotone Zeit in Sekunden und nur fuer die Pruefung
    da. Monoton und nicht time.time(): eine NTP-Korrektur verschoebe den
    Takt sonst beliebig weit, in beide Richtungen.
    """
    global _STAND_PAKETE, _STAND_LAUFZEIT, _STAND_GEPRUEFT, _STAND_ZUSTAND
    global _STAND_PY_PLATTE
    if jetzt is None:
        jetzt = time.monotonic()
    try:
        pakete = bundled_stand()
    except Exception:  # noqa: BLE001
        # Ein Agent, der an seiner eigenen Standmeldung stirbt, meldet
        # auch keine Updates mehr.
        return None
    if pakete is None:
        return None

    # Nach einem Befund - und auch, wenn die Pruefung gar nicht erst
    # zustande kam - gilt der kurze Takt, sonst der lange.
    takt = (LAUFZEIT_TAKT
            if isinstance(_STAND_LAUFZEIT, dict)
            and _STAND_LAUFZEIT.get("zustand") == "ok"
            else LAUFZEIT_TAKT_KURZ)
    faellig = (_STAND_GEPRUEFT is None
               or pakete != _STAND_PAKETE
               or jetzt - _STAND_GEPRUEFT >= takt)
    if faellig:
        try:
            _STAND_LAUFZEIT = laufzeit_pruefen()
        except Exception:  # noqa: BLE001
            _STAND_LAUFZEIT = None
        # Im selben Takt: ein Unterprozess, rund 50 ms. Nicht bei jedem
        # Heartbeat, aber bei jedem, der ohnehin die Dateien liest.
        try:
            gemessen = installierte_python()
        except Exception:  # noqa: BLE001
            gemessen = None
        # Nur ueberschreiben, wenn wirklich gemessen wurde. Sonst fiel
        # stand["python"] auf platform.python_version() zurueck - die
        # Fassung des LAUFENDEN Prozesses. Damit sah die Abweichung
        # ausgerechnet dann wie "alles gleich" aus, wenn python.exe
        # gesperrt ist oder in den Zeitablauf laeuft, und
        # ziel_vergessen() nahm das als "der Neustart hat gewirkt".
        if gemessen:
            _STAND_PY_PLATTE = gemessen
        _STAND_GEPRUEFT = jetzt
    _STAND_PAKETE = pakete

    stand = dict(pakete)
    # Die Bibliotheken kommen schon von der Platte; die Python-Fassung
    # muss ausdruecklich von dort geholt werden, sonst stuende hier die
    # des laufenden Prozesses.
    if _STAND_PY_PLATTE:
        stand["python"] = _STAND_PY_PLATTE
    if LAUFT:
        stand["laeuft"] = dict(LAUFT)
    # Der Grund aus dem VORIGEN Heartbeat. Die Entscheidung braucht die
    # Antwort des Servers, diese Nutzlast ist dann schon unterwegs - der
    # Grund reist also eine Runde spaeter. Fuer den Fall "ok" gibt es
    # keine naechste Runde; dort erklaert der Zustand selbst, warum der
    # Host kurz schweigt.
    if _NEUSTART_GRUND and _NEUSTART_GRUND != "gleich":
        stand["neustart"] = _NEUSTART_GRUND
    if _STAND_LAUFZEIT is not None:
        stand["laufzeit"] = dict(_STAND_LAUFZEIT)
        zustand = _STAND_LAUFZEIT["zustand"]
        if zustand == "unvollstaendig" and zustand != _STAND_ZUSTAND:
            # Im Klartext und ins Protokoll, nicht nur an den Server: am
            # 2026-11-18 stand an dieser Stelle ein TLS-Fehler, und bis
            # jemand ihn als fehlende Datei gelesen hatte, war eine
            # Stunde vergangen. Nur beim WECHSEL, sonst stuende die
            # Zeile im Minutentakt und erschluege alles andere.
            log("Die mitgelieferte Laufzeit ist unvollstaendig. Fehlend: "
                + (", ".join(_STAND_LAUFZEIT["fehlend"]) or "-")
                + "; abweichend: "
                + (", ".join(_STAND_LAUFZEIT["abweichend"]) or "-")
                + (f"; weitere {_STAND_LAUFZEIT['mehr']}"
                   if _STAND_LAUFZEIT["mehr"] else "")
                + ". Das Paket muss repariert werden - in CO-37 mit "
                  "\"Paket installieren\", von Hand mit msiexec /i "
                  "<Paket mit Originalnamen> REINSTALL=ALL REINSTALLMODE=a "
                  "/qn REBOOT=ReallySuppress (nicht /fa: dabei geht "
                  "REBOOT verloren, und der Host startet neu)", err=True)
        _STAND_ZUSTAND = zustand
    return stand


def _which(tool: str) -> bool:
    return shutil.which(tool) is not None


def _werkzeug_da(name: str) -> bool:
    """
    Liegt dieses Werkzeug auf dem System?

    Erst der feste Pfad, dann PATH. Beides, weil keins allein reicht: der
    Dienst startet mit eingeschraenktem PATH, und umgekehrt liegt nicht
    jedes Werkzeug unter /usr/bin - 'needs-restarting' kommt auf manchen
    Anlagen aus /usr/libexec.
    """
    if Path(f"/usr/bin/{name}").exists():
        return True
    return _which(name)


def _os_release() -> dict:
    """
    /etc/os-release als Woerterbuch, oder leer.

    Die Datei ist der einzige Weg, eine Linux-Anlage verlaesslich zu
    benennen: sie ist genormt (freedesktop.org), liegt auf jeder
    systemd-Anlage und nennt sich selbst - im Gegensatz zu Rateschluessen
    ueber Dateinamen oder den Hostnamen.
    """
    werte = {}
    try:
        for zeile in Path("/etc/os-release").read_text(
                encoding="utf-8", errors="replace").splitlines():
            zeile = zeile.strip()
            if not zeile or zeile.startswith("#") or "=" not in zeile:
                continue
            schluessel, wert = zeile.split("=", 1)
            werte[schluessel.strip()] = wert.strip().strip('"\'')
    except Exception:  # noqa: BLE001
        return {}
    return werte


def is_tumbleweed() -> bool:
    """
    openSUSE Tumbleweed - eine rollende Anlage.

    Wichtig, weil dort 'zypper update' der FALSCHE Befehl ist: Tumbleweed
    wird mit 'zypper dup' aktualisiert, und ein 'update' laesst Pakete
    zurueck, deren Abhaengigkeiten sich geaendert haben. Dasselbe
    Verhaeltnis wie apt-get upgrade zu dist-upgrade auf Proxmox.
    """
    return _os_release().get("ID", "") == "opensuse-tumbleweed"


def paketmanager() -> str:
    """
    Welcher Paketmanager auf dieser Anlage gilt: apt, zypper, dnf, yum
    oder '' (keiner erkannt).

    An einer Stelle statt an fuenfen. Vorher stand die Erkennung dreimal
    im Quelltext - im Scan, im Patchlauf und bei der Neustartpruefung -,
    jedes Mal etwas anders geschrieben, und die zypper-Haelfte fehlte in
    zweien davon.

    Die Reihenfolge ist nicht beliebig. apt zuerst, weil ein Debian mit
    nachtraeglich installiertem dnf sonst als RPM-Anlage gaelte. yum
    zuletzt, weil es auf RHEL seit Jahren nur noch eine Verknuepfung auf
    dnf ist - wer beides findet, will dnf.
    """
    if IS_WINDOWS:
        return ""
    for name in ("apt-get", "zypper", "dnf", "yum"):
        if _werkzeug_da(name):
            return "apt" if name == "apt-get" else name
    return ""


def is_proxmox() -> bool:
    """
    Erkennt Proxmox VE eindeutig - keine Heuristik ueber Hostnamen o.ae.

    pveversion liegt auf jedem PVE-Knoten. Der dpkg-Test faengt den Fall ab,
    dass PATH beim Dienststart eingeschraenkt ist.
    """
    if IS_WINDOWS:
        return False
    if Path("/usr/bin/pveversion").exists():
        return True
    if not _which("dpkg-query"):
        return False
    code, out = run(
        ["dpkg-query", "-W", "-f=${db:Status-Status}", "proxmox-ve"], timeout=60
    )
    # Exakter Vergleich: 'not-installed' enthaelt 'installed' als Teilkette.
    return code == 0 and out.strip() == "installed"


def apt_upgrade_verb() -> str:
    """
    'upgrade --with-new-pkgs' fuer Debian und Ubuntu, 'dist-upgrade' fuer
    Proxmox VE. Scan und Patchlauf lesen es beide von hier, damit der Scan
    genau das zeigt, was der Patchlauf anfasst.

    Proxmox verlangt dist-upgrade. Auf Debian und Ubuntu nicht:
    dist-upgrade darf Pakete entfernen, und mit -y geschieht das ohne
    Rueckfrage.

    Ein blankes 'upgrade' reicht dort aber auch nicht. Es haelt jedes
    Paket zurueck, das ein NEUES Paket nachzieht - und genau so kommt ein
    Kernel-Update: das Metapaket linux-image-amd64 braucht dafuer
    linux-image-<version>-amd64. Am 2026-11-30 auf einem Debian-13-Server
    gemessen: Sicherheitsupdate 6.12.94 -> 6.12.118 vorhanden, 'upgrade'
    meldete "1 nicht aktualisiert", CO-37 zeigte nichts. --with-new-pkgs
    nimmt neue Abhaengigkeiten mit und entfernt weiterhin nichts (seit
    apt 1.1).
    """
    return "dist-upgrade" if is_proxmox() else "upgrade --with-new-pkgs"


# 'Inst name [alte Version] (neue Version Quelle [arch])' bei einem
# Upgrade, 'Inst name (neue Version Quelle [arch])' bei einer
# Neuinstallation. Die eckige Klammer fehlt also manchmal.
_APT_INST = re.compile(r"^Inst (\S+)(?: \[[^\]]*\])? \(([^\s)]+)")


def apt_inst_zeile(line: str):
    """
    (name, neue Version) aus einer Zeile von 'apt-get -s', sonst None.

    Bis 0.52.2 nahm der Scan das dritte Feld der Zeile - bei einem Upgrade
    ist das die ALTE Version in eckigen Klammern. Gemeldet wurde damit bei
    jedem apt-Update die installierte Fassung als neue.
    """
    m = _APT_INST.match(line)
    return (m.group(1), m.group(2)) if m else None


def kernel_aufraeumen_moeglich() -> bool:
    """
    Kann dieser Host alte Kernel aufraeumen? Wahr genau dann, wenn apt und
    nicht Proxmox VE (dort heissen die Pakete proxmox-kernel/pve-kernel
    und haengen an Metapaketen, die hier nicht angefasst werden).

    Das Backend erkennt Debian/Ubuntu nicht an os_version, deshalb meldet
    der Agent es im Heartbeat selbst.
    """
    mgr = paketmanager()
    # SUSE seit 0.54.0: dort raeumt 'zypper purge-kernels' nach der
    # eigenen Regel (multiversion.kernels in zypp.conf) auf. Gemessen auf
    # openSUSE Leap 16.0: der Dienst, der das sonst beim Start tut, fehlt,
    # und es lagen sechs Kernelversionen mit rund 700 MB. Auf dnf-Systemen
    # begrenzt installonly_limit selbst (gemessen: Oracle Linux 10, 3).
    if mgr == "zypper":
        return True
    return mgr == "apt" and not is_proxmox()


# Fuer den Heartbeat je Prozess einmal ermittelt: is_proxmox() startet auf
# jedem Debian ohne PVE ein dpkg-query, und der Heartbeat laeuft alle paar
# Sekunden. Ob ein Host Proxmox ist, aendert sich nicht im laufenden
# Prozess. Das Aufraeumen selbst fragt weiter frisch.
_KERNEL_FAEHIG: Optional[bool] = None


def kernel_faehigkeit_gemerkt() -> bool:
    global _KERNEL_FAEHIG
    if _KERNEL_FAEHIG is None:
        _KERNEL_FAEHIG = kernel_aufraeumen_moeglich()
    return _KERNEL_FAEHIG


_KERNEL_IMAGE = re.compile(r"^linux-image-(\d[\w.+~-]*)$")
# Das Paket muss aus der Datenbank stammen UND diesem Muster genuegen,
# bevor sein Name in einen Befehl gelangt.
_KERNEL_PAKET = re.compile(
    r"^linux-(?:image|modules|modules-extra|headers)-\d[\w.+~-]*$")
_KERNEL_BEGLEITER = ("linux-image-", "linux-modules-", "linux-modules-extra-",
                     "linux-headers-")


def kernel_variante(release: str) -> str:
    """
    Der Teil nach der Versionsnummer: '6.12.118+deb13-amd64' -> 'amd64',
    '6.8.0-40-generic' -> 'generic', '6.1.0-30-cloud-amd64' ->
    'cloud-amd64'. Erstes '-', dem ein Buchstabe folgt; '' wenn keins.
    """
    m = re.search(r"-(?=[A-Za-z])", release)
    return release[m.end():] if m else ""


def kernel_vergleich(a: str, b: str) -> int:
    """
    Vergleicht zwei Kernel-Releases derselben Variante mit
    'dpkg --compare-versions' (Debian-Versionsregeln, nicht Textvergleich:
    6.12.94 ist kleiner als 6.12.118). Positiv wenn a > b, negativ wenn
    a < b, 0 wenn gleich. Beide Werte stammen aus der Paketdatenbank und
    sind gegen _KERNEL_IMAGE geprueft; sie stehen als eigene Argumente.
    """
    if a == b:
        return 0
    code, out = run(["dpkg", "--compare-versions", a, "gt", b], timeout=60)
    if code == 0:
        return 1
    if code == 1 and not out.strip():
        # "nicht groesser": dpkg schweigt. Code 1 MIT Text kommt von
        # run() bei einem Startfehler und ist kein Vergleichsergebnis.
        return -1
    # Zeitueberschreitung (124), Startfehler oder anderer Fehler:
    # nicht raten, sonst ordnet die Sortierung beliebig und ein neuerer
    # Kernel koennte auf der Entfernliste landen.
    raise RuntimeError(
        f"dpkg --compare-versions fehlgeschlagen (Code {code}): "
        f"{out.strip()[:200]}")


def kernel_aufraeum_plan(installiert: list, laufend: str, vergleich):
    """
    (behalten, entfernen) als Listen von Kernel-Releases. Reine Funktion.

    Betrachtet werden nur Pakete 'linux-image-<release>' der Variante des
    laufenden Kernels; Metapakete (linux-image-amd64), -dbg und fremde
    Varianten (lowlatency, rt, ...) tauchen in keiner Liste auf.
    Behalten: der laufende, jeder neuere, und der naechstaeltere. Ist der
    laufende Kernel nicht unter den installierten, wird nichts entfernt.
    """
    variante = kernel_variante(laufend)
    releases = []
    for name in installiert:
        m = _KERNEL_IMAGE.match(name)
        if not m:
            continue
        rel = m.group(1)
        if rel.endswith(("-dbg", "-dbgsym")):
            continue
        if variante and kernel_variante(rel) == variante and rel not in releases:
            releases.append(rel)
    releases.sort(key=functools.cmp_to_key(vergleich), reverse=True)
    if laufend not in releases:
        return releases, []
    grenze = releases.index(laufend) + 2   # laufende + neuere + ein aelterer
    return releases[:grenze], releases[grenze:]


def _zypper_kernel_aufraeumen(sink: LogSink) -> None:
    """
    SUSE: 'zypper purge-kernels' nach der Regel aus zypp.conf
    (multiversion.kernels, ab Werk latest,latest-1,running).

    Wie bei apt erst ein Trockenlauf. Abgebrochen wird, wenn er ein Paket
    entfernen wuerde, das nicht mit 'kernel' beginnt, oder irgendetwas
    installieren oder aktualisieren wuerde. Fehler landen nur im
    Protokoll; der Patchlauf bleibt erfolgreich.
    """
    code, out = run(["zypper", "--non-interactive", "purge-kernels",
                     "--dry-run"], timeout=600, env=C_UMGEBUNG)
    if not _zypper_ok(code):
        letzte = " / ".join(out.strip().splitlines()[-3:])
        sink.write(f"Kernel aufraeumen abgebrochen: Trockenlauf "
                   f"fehlgeschlagen (Code {code}): {letzte}")
        return
    # ("package", "REMOVED") deckt Einzahl und Mehrzahl der Kopfzeile ab.
    weg = sorted(_zypper_block(out, ("package", "REMOVED")))
    dazu = sorted(_zypper_block(out, ("installed",))
                  | _zypper_block(out, ("upgraded",)))
    fremd = [n for n in weg if not n.startswith("kernel")] + dazu
    if fremd:
        sink.write("Kernel aufraeumen abgebrochen: der Trockenlauf wuerde "
                   f"auch andere Pakete anfassen: {', '.join(fremd)}.")
        return
    if not weg:
        sink.write("Kernel aufraeumen: nichts zu entfernen.")
        return
    # Der laufende Kernel ist nach dem Patchen nicht mehr der neueste.
    # Geschuetzt waere er nur durch 'running' in multiversion.kernels -
    # fehlt das in zypp.conf, entfernte purge-kernels Kernel und Module des
    # laufenden Systems. Deshalb selbst pruefen (Gesamtpruefung, Befund 3).
    # 'uname -r' 6.12.0-160000.41-default -> Paketversion 6.12.0-160000.41.<n>;
    # der Punkt dahinter verhindert, dass ...000.4 auf ...000.41 passt.
    laufend = os.uname().release
    basis = laufend.rsplit("-", 1)[0] if "-" in laufend else laufend
    treffer = [n for n in weg if f"-{basis}." in n or n.endswith(f"-{basis}")]
    if treffer:
        sink.write(f"Kernel aufraeumen abgebrochen: der laufende Kernel "
                   f"{laufend} stuende auf der Liste ({', '.join(treffer)}). "
                   f"multiversion.kernels in /etc/zypp/zypp.conf pruefen.")
        return
    sink.write(f"Kernel aufraeumen: entferne {', '.join(weg)}.")
    pcode = run_streaming(["zypper", "--non-interactive", "purge-kernels"],
                          sink, timeout=1800)
    if _zypper_ok(pcode):
        sink.write("Kernel aufraeumen: alte Kernel entfernt.")
    else:
        sink.write(f"Kernel aufraeumen fehlgeschlagen (Code {pcode}).")


def kernel_aufraeumen(sink: LogSink) -> None:
    """
    Entfernt alte Kernel nach dem Patchlauf (Regel: kernel_aufraeum_plan).

    Erst 'apt-get -s purge' simulieren; steht dort ein Remv/Purg fuer ein
    Paket ausserhalb der Liste, wird abgebrochen. Der Patchlauf bleibt in
    jedem Fall erfolgreich: jeder Fehler hier kommt nur ins Protokoll.
    """
    try:
        if not kernel_aufraeumen_moeglich():
            sink.write("Kernel aufraeumen: auf diesem Host nicht moeglich.")
            return
        if paketmanager() == "zypper":
            _zypper_kernel_aufraeumen(sink)
            return
        code, out = run(
            ["dpkg-query", "-W", "-f=${Package} ${Status}\n",
             "linux-image-*", "linux-modules-*", "linux-modules-extra-*",
             "linux-headers-*"], timeout=120)
        installiert = []
        for zeile in out.splitlines():
            teile = zeile.split(None, 1)
            if len(teile) == 2 and teile[1].strip() == "install ok installed":
                installiert.append(teile[0])
        laufend = os.uname().release
        behalten, entfernen = kernel_aufraeum_plan(
            installiert, laufend, kernel_vergleich)
        if laufend not in behalten:
            sink.write(f"Kernel aufraeumen: laufender Kernel {laufend} ist "
                       f"nicht unter den installierten Kerneln der eigenen "
                       f"Variante - es wird nichts entfernt.")
            return
        sink.write(f"Kernel aufraeumen, Variante "
                   f"{kernel_variante(laufend)}: behalten "
                   f"{', '.join(behalten)}.")
        sink.write("Kernel anderer Varianten bleiben unangetastet.")
        if not entfernen:
            sink.write("Kernel aufraeumen: nichts zu entfernen.")
            return
        menge = set(installiert)
        pakete = []
        for rel in entfernen:
            # Begleitpakete ohne Variante derselben Version: Debian
            # 'linux-headers-<ver>-common', Ubuntu 'linux-headers-<ver>'.
            # Haengt noch ein behaltener Kernel daran, faellt das in der
            # Simulation als fremdes Entfernen auf, und es wird abgebrochen.
            basis = rel[:-(len(kernel_variante(rel)) + 1)] if kernel_variante(rel) else ""
            namen = [vorsilbe + rel for vorsilbe in _KERNEL_BEGLEITER]
            if basis:
                namen += [f"linux-headers-{basis}-common", f"linux-headers-{basis}"]
            for name in namen:
                if name in menge and _KERNEL_PAKET.match(name) and name not in pakete:
                    pakete.append(name)
        if not pakete:
            sink.write("Kernel aufraeumen: keine passenden Pakete gefunden.")
            return
        sink.write(f"Kernel aufraeumen: pruefe Entfernen von "
                   f"{', '.join(entfernen)}.")
        scode, sout = run(
            ["apt-get", "-s", "-o", "Debug::NoLocking=true", "purge"] + pakete,
            timeout=600)
        if scode != 0:
            letzte = " / ".join(sout.strip().splitlines()[-3:])
            sink.write(f"Kernel aufraeumen abgebrochen: Simulation "
                       f"fehlgeschlagen (Code {scode}): {letzte}")
            return
        # Fremd ist jedes Paket ausserhalb der Liste, das entfernt, aber
        # auch eines, das installiert oder konfiguriert wuerde: ein purge,
        # der etwas nachzieht, ist kein reines Entfernen alter Kernel mehr.
        fremd = []
        for zeile in sout.splitlines():
            teile = zeile.split()
            if len(teile) >= 2 and teile[0] in ("Remv", "Purg", "Inst", "Conf") \
                    and teile[1] not in pakete:
                fremd.append(teile[1])
        if fremd:
            sink.write("Kernel aufraeumen abgebrochen: die Simulation wuerde "
                       f"auch andere Pakete anfassen: {', '.join(fremd)}.")
            return
        sink.write(f"Kernel aufraeumen: entferne {', '.join(entfernen)}.")
        # 'env' statt Shell, damit DEBIAN_FRONTEND ohne sh -c gesetzt wird.
        pcode = run_streaming(
            ["env", "DEBIAN_FRONTEND=noninteractive",
             "apt-get", "-y", "purge"] + pakete,
            sink, timeout=1800)
        if pcode == 0:
            sink.write(f"Kernel aufraeumen: entfernt {', '.join(entfernen)}.")
        else:
            sink.write(f"Kernel aufraeumen fehlgeschlagen (Code {pcode}).")
    except Exception as exc:  # noqa: BLE001
        sink.write(f"Kernel aufraeumen fehlgeschlagen: {exc}")


# Klartext fuer die Oberflaeche und die Auftragsausgabe
REBOOT_REASON_TEXT = {
    "windows_update": "Windows Update",
    "cbs_pending": "Komponentenspeicher (Paket ausstehend)",
    "cbs_inprogress": "Komponentenspeicher (Neustart laeuft)",
    "cbs_packages": "Komponentenspeicher (Pakete vorgemerkt)",
    "pending_rename": "Dateien zum Aufraeumen vorgemerkt",
    "netlogon": "Domaenenbeitritt",
    "package_manager": "Paketverwaltung",
    "kernel": "neuer Kernel installiert",
}


def reason_text(reasons) -> str:
    if not reasons:
        return "kein Grund"
    return ", ".join(REBOOT_REASON_TEXT.get(r, r) for r in reasons)


def reboot_reasons() -> list[str]:
    """
    Ermittelt, ob ein Neustart aussteht - und warum.

    Der Grund ist wichtiger, als es zuerst aussieht: nicht jeder Treffer
    ist gleich viel wert. Ein Eintrag im CBS-Zweig heisst, dass Windows
    selbst einen Neustart braucht. PendingFileRenameOperations heisst oft
    nur, dass OneDrive eine DLL zum Aufraeumen vorgemerkt hat.

    Kein Rateschluss: fehlt ein Pruefwerkzeug, wird es uebersprungen statt
    als Treffer gewertet.
    """
    if IS_WINDOWS:
        code, out = powershell(PS_REBOOT_CHECK, timeout=120)
        if code != 0:
            return []
        # Gezielt die Marke suchen statt die letzte Zeile zu nehmen:
        # run() haengt stderr an stdout, eine Warnung koennte hinten stehen.
        gruende = []
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("REASONS="):
                raw = line.split("=", 1)[1].strip()
                gruende = [r for r in raw.split(",") if r]
                break
        # Ein install mit 3010: die Dateien werden erst beim Neustart
        # ersetzt. Das steht sonst nur in PendingFileRenameOperations, und
        # das gilt bewusst als schwach.
        grund = install_neustart_grund()
        if grund:
            gruende.append(grund)
        return gruende

    # Debian / Ubuntu
    if Path("/var/run/reboot-required").exists():
        return ["package_manager"]

    # Debian-Familie OHNE update-notifier-common (das ist Proxmox VE, und
    # ein knappes Debian ohne dieses Paket): die Markierung oben wird dort
    # nie geschrieben - nur deren apt-Hook legt sie an -, und kein
    # zypper/dnf antwortet weiter unten. Ein frisch installierter Kernel
    # bliebe damit unerkannt, bis der laufende aus /boot verschwindet
    # (siehe _laufender_kernel_weg). Deshalb hier fuer die Debian-Familie:
    # liegt in /boot ein neuerer Kernel als der laufende, steht ein
    # Neustart aus. Am 2026-09-10 auf PVE01 gemessen: lief 7.0.14-15,
    # installiert 7.0.14-16, /run/reboot-required fehlte, kein
    # needs-restarting - "Neustart steht aus: nein" trotz Kernelwechsel.
    if Path("/etc/debian_version").exists():
        kernel_grund = _debian_neuerer_kernel_reason()
        if kernel_grund:
            return kernel_grund

    # SUSE - 'zypper needs-rebooting' gibt es seit zypper 1.14.28
    # (SLES 15 SP2, Leap 15.2). Rueckgabe 102 = Neustart noetig, 0 =
    # nicht noetig; alles andere heisst "kennt den Unterbefehl nicht",
    # und dann faellt es auf den Kernelvergleich zurueck.
    #
    # NICHT 'zypper ps -s'. Das beantwortet eine andere Frage - welche
    # PROZESSE laufende Dateien benutzen, die ersetzt wurden - und ist
    # keine Aussage ueber einen Neustart. Es stand hier bis 0.37.25 als
    # Aufruf, dessen Ergebnis verworfen wurde: bis zu drei Minuten
    # Laufzeit bei jedem Heartbeat, ohne dass er etwas entschied.
    if _werkzeug_da("zypper"):
        code, _ = run(["zypper", "--non-interactive", "needs-rebooting"],
                      timeout=180, env=C_UMGEBUNG)
        if code == 102:
            return ["package_manager"]
        if code == 0:
            return []

    # RHEL / Oracle / Rocky / Alma - nur wenn das Werkzeug wirklich da
    # ist. Exit 1 = Neustart noetig, 0 = nicht noetig.
    #
    # Zwei Aufrufformen, weil es zwei gibt: das eigenstaendige
    # 'needs-restarting' aus dnf-utils und, seit dnf5, der Unterbefehl
    # 'dnf needs-restarting'. Auf RHEL 10 liegt nur noch der Unterbefehl
    # bei. Wer nur die alte Form kennt, faellt dort still auf den
    # Kernelvergleich zurueck und meldet einen ausstehenden Neustart bei
    # jedem Paket, das gar keinen braucht.
    if _werkzeug_da("needs-restarting"):
        code, _ = run(["needs-restarting", "-r"], timeout=180, env=C_UMGEBUNG)
        if code in (0, 1):
            return ["package_manager"] if code == 1 else []
    if _werkzeug_da("dnf"):
        code, _ = run(["dnf", "needs-restarting", "-r"], timeout=180,
                      env=C_UMGEBUNG)
        if code in (0, 1):
            return ["package_manager"] if code == 1 else []

    return _kernel_verschwunden_reason()


def reboot_required_strong() -> bool:
    """
    Wahr nur bei Gruenden, die einen Neustart tatsaechlich rechtfertigen.
    Massgeblich fuer automatische Neustarts und fuer alles, was
    host.reboot_required im Backend schreibt.

    Es gab hier einmal ein Gegenstueck reboot_required(), das jeden Grund
    zaehlte - auch einen schwachen. Es ist entfernt worden, nachdem die
    Job-Rueckmeldung versehentlich danach gegriffen hatte: der
    naheliegendere Name war der falsche. Wer einen Neustartbedarf ohne
    diese Filterung braucht, soll reboot_reasons() nehmen und sichtbar
    selbst entscheiden, was er damit tut.
    """
    return bool(set(reboot_reasons()) - WEAK_REBOOT_REASONS)


def _kernel_namen(boot: Path) -> set:
    """
    Die Kernelversionen, die in /boot liegen - aus den Dateinamen.

    Der Dateiname traegt genau das, was 'uname -r' spaeter meldet; das
    gilt auf Debian, RHEL und SUSE gleichermassen. Aus den Paketdaten
    liesse es sich nicht ablesen: SUSE haengt die Kernelvariante an
    ('6.12.0-160000.35-default'), waehrend das RPM anders heisst.
    """
    namen = set()
    try:
        eintraege = list(boot.glob("vmlinuz-*"))
    except OSError:
        return namen
    for eintrag in eintraege:
        namen.add(eintrag.name[len("vmlinuz-"):])
    return namen


def _laufender_kernel_weg(namen: set, laufend: str) -> bool:
    """
    Laeuft ein Kernel, den es in /boot gar nicht mehr gibt?

    Das ist die einzige Aussage, die dieser Rueckfall sicher treffen
    kann - und der Weg dorthin ist zweimal falsch abgebogen. Beide Male
    haetten die Testreihen es nicht gemerkt; gefunden hat es erst eine
    Messung auf einer echten Anlage:

    ERSTER VERSUCH, "neuestes Abbild gegen laufenden Kernel". Auf
    Oracle Linux 10.2 gemessen:

        uname -r   6.12.0-204.92.4.2.el10uek.x86_64
        /boot      vmlinuz-0-rescue-05ac793a...        <- die juengste Datei
                   vmlinuz-6.12.0-204...el10uek        <- laeuft
                   vmlinuz-6.12.0-211.7.3.el10_2       <- andere Variante

    Das Rettungsabbild traegt gar keine Kernelversion, und Oracle haelt
    zwei Kernelvarianten nebeneinander. "Neuestes ist nicht das
    laufende" ist dort der Normalzustand.

    ZWEITER VERSUCH, "ist seit dem Start ein Kernel dazugekommen". Auf
    openSUSE Leap 16.0 gemessen:

        Start                                   07:51:37
        vmlinuz-6.12.0-160000.35-default        07:51:41

    Die Kerneldateien werden dort waehrend des Bootens angefasst,
    Sekunden NACH dem Start. Auch das haette dauerhaft einen Neustart
    gemeldet, den es nicht gibt.

    WAS BLEIBT: nur der Fall, in dem der laufende Kernel aus /boot
    verschwunden ist. Dann ist ein Neustart zweifelsfrei faellig.

    Was dieser Rueckfall NICHT sieht: einen neu installierten Kernel,
    der neben dem laufenden liegt. Das ist bewusst so. Auf allen drei
    unterstuetzten Familien beantwortet diese Frage das jeweilige
    Werkzeug - /var/run/reboot-required, 'dnf needs-restarting -r',
    'zypper needs-rebooting' -, und die stehen alle vor diesem
    Rueckfall. Er greift nur, wenn keins davon geantwortet hat. Ein
    Melder, der dauerhaft "Neustart noetig" sagt, ist dort schlechter
    als einer, der schweigt: nach der dritten falschen Meldung sieht
    niemand mehr hin.
    """
    if not namen or not laufend:
        return False
    return laufend not in namen


def _kernel_verschwunden_reason() -> list[str]:
    """Der Rueckfall, wenn kein Werkzeug der Anlage geantwortet hat."""
    boot = Path("/boot")
    if not boot.is_dir():
        return []
    code, laufend = run(["uname", "-r"], timeout=30)
    if code != 0:
        return []
    if _laufender_kernel_weg(_kernel_namen(boot), laufend.strip()):
        return ["kernel"]
    return []


def _kernel_version_tupel(name: str) -> tuple:
    """
    Die fuehrenden Zahlenfelder eines Kernelnamens als Tupel, fuer den
    Groessenvergleich. '7.0.14-16-pve' -> (7, 0, 14, 16), '6.17.13-21-pve'
    -> (6, 17, 13, 21). Das Flavor-Suffix (-pve, -default) traegt keine
    Zahl und faellt von selbst weg. Ein Name ohne erkennbare Version
    liefert ein kurzes Tupel und gilt damit nie als 'neuer' - ein
    Rettungsabbild '0-rescue-<hex>' kann so keinen Neustart ausloesen.
    """
    return tuple(int(f) for f in re.findall(r"\d+", name))


def _neuerer_kernel_installiert(namen: set, laufend: str) -> bool:
    """
    Liegt in /boot ein Kernel mit HOEHERER Version als der laufende?

    Reiner Vergleich, ohne Dateizugriff - so mit einer festen Liste
    pruefbar. Nur fuer die Debian-Familie gedacht, wo die Kernelnamen
    sauber '<version>-<abi>-<flavor>' sind. Die Ausnahmen, an denen
    'neuestes gegen laufendes' auf Oracle (Rescue-Abbild ohne Version) und
    SUSE (zwei Varianten nebeneinander) scheiterte, gehoeren bewusst nicht
    dazu - siehe _laufender_kernel_weg.
    """
    lauf = _kernel_version_tupel(laufend)
    if len(lauf) < 2:
        return False
    return any(_kernel_version_tupel(n) > lauf for n in namen)


def _debian_neuerer_kernel_reason() -> list[str]:
    """['kernel'], wenn in /boot ein neuerer Kernel als der laufende liegt."""
    boot = Path("/boot")
    if not boot.is_dir():
        return []
    code, laufend = run(["uname", "-r"], timeout=30)
    if code != 0:
        return []
    if _neuerer_kernel_installiert(_kernel_namen(boot), laufend.strip()):
        return ["kernel"]
    return []

# ======================================================================
# Update-Scan
# ======================================================================
PS_SCAN = r"""
$ErrorActionPreference = 'Stop'
$session  = New-Object -ComObject Microsoft.Update.Session
$searcher = $session.CreateUpdateSearcher()
$result   = $searcher.Search("IsInstalled=0 and IsHidden=0")
$list = @()
foreach ($u in $result.Updates) {
  $kb = ($u.KBArticleIDs | Select-Object -First 1)
  $sec = $false
  foreach ($c in $u.Categories) { if ($c.Name -match 'Security') { $sec = $true } }
  $list += [pscustomobject]@{
    id             = if ($kb) { "KB$kb" } else { $u.Identity.UpdateID }
    title          = $u.Title
    new_version    = $null
    is_security    = $sec
    requires_reboot= [bool]$u.RebootRequired
    size_bytes     = [int64]$u.MaxDownloadSize
  }
}
$list | ConvertTo-Json -Depth 4 -Compress
"""


def scan_windows() -> list[dict]:
    code, out = powershell(PS_SCAN, timeout=1800)
    out = out.strip()
    if code != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else [data]


def _dnf_zeilen(out: str) -> list[tuple]:
    """
    Die Paketzeilen aus 'dnf check-update', als (Name, neue Version).

    Zwei Dinge, die eine einfache Zerlegung uebersieht:

    1. dnf BRICHT UM. Ist der Name lang, steht 'name.arch' allein auf
       einer Zeile und Version und Quelle eingerueckt darunter:

           NetworkManager-config-server.noarch
                                   1:1.46.0-1.el9    baseos

       Eine Zerlegung, die drei Felder je Zeile verlangt, verwirft beide
       Haelften - das Paket fehlt im Scan, ohne dass irgendwo etwas
       schiefgeht. Ausgerechnet die langen Namen fallen weg.

    2. Der Name traegt die Architektur. 'bash.x86_64' ist kein
       Paketname; angezeigt und mit der Sicherheitsliste verglichen
       gehoert 'bash'.

       Abgeschnitten wird der letzte Punktabschnitt, ohne Liste
       bekannter Architekturen. Das sieht zuerst zu grob aus - aus
       'python3.11' wuerde 'python3' -, ist es aber nicht: in der ersten
       Spalte von check-update steht IMMER 'name.arch', also
       'python3.11.x86_64'. Eine Liste haette nur den Fall geaendert, in
       dem die Architektur nicht darauf steht, und dort das Falsche
       getan: 'foo.loongarch64' bliebe mit Architektur stehen.
    """
    def ohne_arch(name: str) -> str:
        stamm, punkt, _ = name.rpartition(".")
        return stamm if punkt and stamm else name

    # Kopfzeilen und der Abschnitt 'Obsoleting Packages' am Ende gehoeren
    # nicht dazu. Der Abschnitt hat eine eigene Ueberschrift und danach
    # Zeilen derselben Form - ohne die Abbruchbedingung landeten sie als
    # Aktualisierungen im Bericht.
    zeilen = []
    offen = ""
    for zeile in out.splitlines():
        if not zeile.strip():
            offen = ""
            continue
        if zeile.startswith(("Last metadata", "Obsoleting", "Security:",
                             "Updating", "Available Upgrades")):
            if zeile.startswith("Obsoleting"):
                break
            offen = ""
            continue
        teile = zeile.split()
        if offen:
            if len(teile) >= 2:
                zeilen.append((ohne_arch(offen), teile[0]))
            offen = ""
            continue
        if len(teile) == 1:
            offen = teile[0]
            continue
        if len(teile) >= 3:
            zeilen.append((ohne_arch(teile[0]), teile[1]))
    return zeilen


# Die Kopfzeile, hinter der die zu aktualisierenden Pakete stehen -
# beide Woerter muessen darin vorkommen. Als Konstante und nicht als
# Literal im Aufruf, damit die Pruefreihe genau diese Wahl pruefen kann
# und nicht ihre eigene.
#
# "packages" allein traefe auch "The following 26 NEW packages are going
# to be installed:", "upgraded" allein nichts Zusaetzliches - aber beides
# ist gemessen und nicht geraten: openSUSE Leap 16.0 gibt in einem
# einzigen Trockenlauf vier solche Bloecke aus, drei davon sind nicht
# gemeint.
ZYPPER_KOPF = ("packages", "upgraded")


def _zypper_block(out: str, kopfzeile_enthaelt: tuple) -> set[str]:
    """
    Die Namen aus einem Aufzaehlungsblock von zypper.

    zypper schreibt eine Kopfzeile, die mit einem Doppelpunkt endet, und
    darunter die Namen eingerueckt und umgebrochen:

        The following 5 packages are going to be upgraded:
          bash  glibc  libxml2  systemd  zlib

    Der Block endet an der ersten Zeile, die nicht eingerueckt ist.
    """
    namen = set()
    im_block = False
    for zeile in out.splitlines():
        if not zeile.strip():
            im_block = False
            continue
        if not zeile[0].isspace():
            im_block = (zeile.rstrip().endswith(":")
                        and all(w in zeile for w in kopfzeile_enthaelt))
            continue
        if im_block:
            namen.update(zeile.split())
    return namen


def _scan_fehler(werkzeug: str, code: int, out: str) -> RuntimeError:
    """Einheitliche Meldung fuer einen gescheiterten Scan, wie bei apt."""
    letzte = " / ".join(out.strip().splitlines()[-5:])
    return RuntimeError(f"{werkzeug}-Scan fehlgeschlagen (Code {code}): {letzte}")


# zypper-Hinweise (Handbuch, EXIT CODES): 100 Updates, 101 Sicherheits-
# updates, 102 Neustart noetig, 103 zypper neu starten, 104 Faehigkeit
# nicht gefunden, 105 Signal, 106 Quelle uebersprungen, 107 rpm-Skript.
# Alles andere ausser 0 ist ein Fehler - auch 124, so meldet run() eine
# Zeitueberschreitung (Gesamtpruefung 0.54.0, Befund 2).
ZYPPER_HINWEISE = range(100, 108)


def _zypper_ok(code: int) -> bool:
    return code == 0 or code in ZYPPER_HINWEISE


def _zypper_code_pruefen(code: int, out: str) -> None:
    if not _zypper_ok(code):
        raise _scan_fehler("zypper", code, out)


def _zypper_sicherheitspakete() -> set[str]:
    """
    Welche Pakete ein reiner Sicherheitslauf anfassen wuerde.

    Auf SUSE haengt die Einstufung "Sicherheit" an PATCHES, nicht an
    Paketen - 'zypper list-updates' weiss davon nichts, und ueber
    'list-patches' kaeme man nur an Patchnamen wie
    'openSUSE-SLE-15.6-2026-1234'. Den Weg von dort zu den Paketen
    muesste man je Patch einzeln gehen.

    Der Trockenlauf nennt sie dagegen direkt. Dasselbe Vorgehen wie auf
    der Debian-Seite, wo der Scan 'apt-get -s' simuliert - und aus
    demselben Grund: gefragt ist, was der Patchlauf tatsaechlich taete.

    --with-interactive ist nicht optional, sondern der Kern der Sache.
    zypper haelt einen Patch fuer "interaktiv", wenn er einen Neustart
    verlangt oder eine Lizenz bestaetigt werden will, und ueberspringt
    ihn ohne diesen Schalter still ("is interactive, skipping").
    Gemessen am 2026-09-09 auf openSUSE Leap 16.0:

        --category security                      114 Pakete
        --category security --with-interactive   119 Pakete,
                                                 darunter kernel-default

    Ohne den Schalter faellt also ausgerechnet der Kernel aus der
    Sicherheitseinstufung - der Patch, auf den es am meisten ankommt.
    """
    code, out = run(["zypper", "--non-interactive", "patch", "--dry-run",
                     "--category", "security", "--with-interactive"],
                    timeout=900, env=C_UMGEBUNG)
    # zypper meldet mit 100 bis 107 lauter Hinweise, die keine Fehler sind
    # ("Updates verfuegbar", "Neustart noetig", "Quelle uebersprungen").
    # Unter 100 ist es ein Fehler - etwa 7, wenn zypper gesperrt ist; dann
    # fehlt die Einstufung, und der Scan meldete Sicherheitsupdates als
    # gewoehnliche.
    _zypper_code_pruefen(code, out)
    return _zypper_block(out, ZYPPER_KOPF)


def scan_zypper() -> list[dict]:
    """
    Die Aktualisierungen einer SUSE-Anlage.

    'list-updates' liefert eine Tabelle mit sechs Spalten, durch '|'
    getrennt; die Zustandsspalte 'v' heisst "es gibt eine neuere
    Fassung". Ausgewertet wird sie mit LC_ALL=C, sonst stehen dort
    uebersetzte Ueberschriften und der Auswerter faende nichts.
    """
    rcode, rout = run(["zypper", "--non-interactive", "refresh"],
                      timeout=900, env=C_UMGEBUNG)
    if rcode != 0:
        # Nur eine Warnung, wie 'apt-get update': eine unerreichbare Quelle
        # (gemessen: Code 4) darf nicht jeden Scan zum Fehler machen.
        # Massgeblich ist der Code von list-updates.
        log(f"zypper refresh meldet Code {rcode}: "
            f"{' / '.join(rout.strip().splitlines()[-3:])}", err=True)
    code, out = run(["zypper", "--non-interactive", "--quiet",
                     "list-updates"], timeout=900, env=C_UMGEBUNG)
    _zypper_code_pruefen(code, out)
    if code == 106:
        # Gemessen auf openSUSE Leap 16.0: eine kaputte Quelle wird
        # uebersprungen, die uebrigen werden gelesen.
        log("zypper list-updates meldet Code 106: mindestens eine Quelle "
            "wurde uebersprungen.", err=True)
    sicher = _zypper_sicherheitspakete()

    updates = []
    for zeile in out.splitlines():
        teile = [t.strip() for t in zeile.split("|")]
        if len(teile) != 6 or teile[0] != "v":
            continue
        name = teile[2]
        updates.append({
            "id": name,
            "title": name,
            "new_version": teile[4],
            "is_security": name in sicher,
            # kernel-default, kernel-firmware, kernel-default-base - auf
            # SUSE heisst das Kernelpaket nicht 'linux-image'.
            "requires_reboot": name.startswith("kernel"),
        })
    return updates


def scan_linux() -> list[dict]:
    updates = []
    mgr = paketmanager()

    if mgr == "zypper":
        return scan_zypper()

    if mgr == "apt":
        ucode, uout = run(["apt-get", "update", "-qq"], timeout=600)
        if ucode != 0:
            # Nur eine Warnung: eine einzelne unerreichbare Quelle (etwa
            # die Proxmox-Enterprise-Quelle ohne Abo, 401) macht sonst
            # jeden Scan zum Fehler, obwohl die uebrigen Quellen gelesen
            # wurden. Massgeblich ist der Code der Simulation unten.
            log(f"apt-get update meldet Code {ucode}: "
                f"{' / '.join(uout.strip().splitlines()[-3:])}", err=True)
        # Muss denselben Modus simulieren, den patch_linux spaeter ausfuehrt.
        # Sonst zeigt der Scan Pakete an, die der Patchlauf nicht anfasst.
        # Ohne Shell und ohne Pipe: mit 'grep' am Ende ging der Code von
        # apt-get verloren, und ein Fehler sah aus wie "0 Updates".
        verb = apt_upgrade_verb()
        code, out = run(
            ["apt-get", "-s", "-o", "Debug::NoLocking=true"] + verb.split(),
            timeout=600,
        )
        if code != 0:
            letzte = " / ".join(out.strip().splitlines()[-5:])
            raise RuntimeError(
                f"apt-Simulation fehlgeschlagen (Code {code}): {letzte}")
        for line in out.splitlines():
            treffer = apt_inst_zeile(line)
            if not treffer:
                continue
            name, new_version = treffer
            is_sec = "security" in line.lower()
            updates.append({
                "id": name,
                "title": name,
                "new_version": new_version,
                "is_security": is_sec,
                "requires_reboot": name.startswith((
                    "linux-image", "linux-generic",
                    "proxmox-kernel", "pve-kernel",
                )),
            })
        return updates

    if mgr in ("dnf", "yum"):
        # check-update: 0 heisst "nichts offen", 100 "Updates da", alles
        # andere ist ein Fehler. Gemessen auf Oracle Linux 10 mit einer
        # unerreichbaren Quelle: Code 1 und "Error: Failed to download
        # metadata ..." - vorher wurde diese Zeile als Paket "Error:"
        # gemeldet.
        code, out = run([mgr, "-q", "check-update"], timeout=900,
                        env=C_UMGEBUNG)
        if code not in (0, 100):
            raise _scan_fehler(mgr, code, out)
        sec_code, sec_out = run(
            [mgr, "-q", "check-update", "--security"], timeout=900,
            env=C_UMGEBUNG
        )
        if sec_code not in (0, 100):
            raise _scan_fehler(mgr, sec_code, sec_out)
        sicher = {name for name, _ in _dnf_zeilen(sec_out)}
        for name, version in _dnf_zeilen(out):
            updates.append({
                "id": name,
                "title": name,
                "new_version": version,
                "is_security": name in sicher,
                "requires_reboot": name.startswith("kernel"),
            })
        return updates

    return updates


def do_scan(job_id=None) -> dict:
    updates = scan_windows() if IS_WINDOWS else scan_linux()
    reasons = reboot_reasons()
    # Nur belastbare Gruende zaehlen als Neustartbedarf. Dateireste, die
    # OneDrive oder der Edge-Updater vormerken, sind kein Grund, einen
    # Server neu zu starten - sie wuerden den Host sonst dauerhaft als
    # neustartbeduerftig anzeigen, ohne dass es je etwas zu tun gibt.
    needs_reboot = bool(set(reasons) - WEAK_REBOOT_REASONS)
    api("POST", "/api/v1/agent/scan-result", {
        "job_id": job_id,
        "reboot_required": needs_reboot,
        "reboot_reasons": reasons,
        "updates": updates,
    })
    return {"found": len(updates), "reboot_required": needs_reboot}


# ======================================================================
# Patch-Installation
# ======================================================================
# Die Windows Update COM API kennt keinen Datenstrom - Download und
# Installation sind blockierende Aufrufe. Deshalb werden die Updates einzeln
# durchlaufen, damit zwischen den Schritten berichtet werden kann. Das ergibt
# "Installiere 3 von 12" statt laufender Prozentwerte.
PS_INSTALL = r"""
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$session  = New-Object -ComObject Microsoft.Update.Session
$searcher = $session.CreateUpdateSearcher()

Write-Output "Suche verfuegbare Updates..."
$result = $searcher.Search("IsInstalled=0 and IsHidden=0")
$total = $result.Updates.Count
Write-Output "$total Update(s) gefunden"
if ($total -eq 0) { Write-Output 'KEINE_UPDATES'; exit 0 }

$toInstall = New-Object -ComObject Microsoft.Update.UpdateColl
foreach ($u in $result.Updates) {
  if (-not $u.EulaAccepted) { $u.AcceptEula() | Out-Null }
  $toInstall.Add($u) | Out-Null
  Write-Output "  - $($u.Title)"
}

Write-Output ""
Write-Output "Lade $total Update(s) herunter..."
$downloader = $session.CreateUpdateDownloader()
$downloader.Updates = $toInstall
$dl = $downloader.Download()
Write-Output "DOWNLOAD_RESULT=$($dl.ResultCode)"

Write-Output ""
$rebootNeeded = $false
$failed = 0
for ($i = 0; $i -lt $toInstall.Count; $i++) {
  $u = $toInstall.Item($i)
  $n = $i + 1
  Write-Output "FORTSCHRITT|Installiere $n von $total"
  Write-Output "[$n/$total] $($u.Title)"

  $single = New-Object -ComObject Microsoft.Update.UpdateColl
  $single.Add($u) | Out-Null
  $installer = $session.CreateUpdateInstaller()
  $installer.Updates = $single
  try {
    $r = $installer.Install()
    Write-Output "      Ergebnis: $($r.ResultCode)  (2 = erfolgreich)"
    if ($r.RebootRequired) { $rebootNeeded = $true }
    if ($r.ResultCode -ne 2) { $failed++ }
  } catch {
    Write-Output "      FEHLER: $($_.Exception.Message)"
    $failed++
  }
}

Write-Output ""
Write-Output "INSTALL_RESULT=$(if ($failed -eq 0) { 2 } else { 4 })"
Write-Output "FEHLGESCHLAGEN=$failed von $total"
Write-Output "REBOOT_REQUIRED=$rebootNeeded"
"""


def patch_windows(sink: LogSink) -> bool:
    code = powershell_streaming(PS_INSTALL, sink, timeout=7200,
                                progress_prefix="Windows-Updates")
    # Fortschrittsmarken auswerten und als Kurztext weitergeben
    for line in sink.local[-200:]:
        if line.startswith("FORTSCHRITT|"):
            sink.flush(progress=line.split("|", 1)[1])
    tail = "\n".join(sink.local[-60:])
    if code != 0:
        return False
    # Nichts zu tun ist kein Fehlschlag. Das Skript steigt bei leerer
    # Trefferliste vorzeitig aus und schreibt daher kein INSTALL_RESULT.
    # Ohne diesen Zweig galt der Lauf als fehlgeschlagen, der Nachlauf-Scan
    # unterblieb und die Oberflaeche zeigte weiter die alten Zahlen.
    if "KEINE_UPDATES" in tail:
        return True
    return "INSTALL_RESULT=2" in tail


# zypper meldet mit Rueckgabewerten ab 100 Hinweise, keine Fehler:
# 100 Updates verfuegbar, 101 Sicherheitsupdates verfuegbar,
# 102 NEUSTART NOETIG, 103 zypper selbst wurde erneuert.
#
# Die 102 ist die wichtige: sie kommt bei jedem Kernelupdate. Wer nur
# auf 0 prueft, meldet ausgerechnet den folgenreichsten Patchlauf als
# fehlgeschlagen - und CO-37 wuerde ihn wiederholen, statt neu zu starten.
ZYPPER_OK = (0, 100, 101, 102, 103)


def patch_linux(sink: LogSink) -> bool:
    mgr = paketmanager()

    if mgr == "zypper":
        if is_tumbleweed():
            # Lieber gar nichts als das Falsche. Auf einer rollenden
            # Anlage ist 'zypper update' der falsche Befehl - richtig
            # waere 'zypper dup', und das ist ein anderer Vorgang mit
            # anderen Folgen. CO-37 hat ihn nie auf einer Tumbleweed-
            # Anlage gemessen; bis dahin wird hier nicht geraten.
            sink.write("openSUSE Tumbleweed erkannt. CO-37 patcht rollende "
                       "Anlagen nicht - dort gilt 'zypper dup', und das ist "
                       "ein anderer Vorgang. Der Scan laeuft weiter.")
            return False
        sink.write("Aktualisiere Paketlisten...", progress="Paketlisten")
        run_streaming(["zypper", "--non-interactive", "refresh"],
                      sink, timeout=900)
        sink.write("")
        sink.write("Installiere Aktualisierungen (zypper)...",
                   progress="Installiere Pakete")
        # --auto-agree-with-licenses: ohne das bricht zypper bei jedem
        # Paket mit eigener Lizenz ab und meldet einen Fehler, den
        # niemand beantworten kann - der Agent laeuft ohne Konsole.
        #
        # Die REIHENFOLGE ist keine Geschmackssache. zypper trennt
        # globale Optionen von denen des Befehls: --non-interactive gilt
        # global und darf davor, --auto-agree-with-licenses gehoert dem
        # Befehl 'update' und muss dahinter. Stand es davor, brach der
        # Lauf sofort ab:
        #
        #     Flag --auto-agree-with-licenses ist unbekannt.
        #     Installation fehlgeschlagen.
        #
        # Am 2026-09-09 auf LEAP so gemessen; 'zypper update --help'
        # fuehrt den Schalter unter den Optionen des Befehls.
        code = run_streaming(
            ["zypper", "--non-interactive", "update",
             "--auto-agree-with-licenses"],
            sink, timeout=7200, progress_prefix="Installiere Pakete",
        )
        if code == 102:
            sink.write("zypper meldet: Neustart erforderlich.")
        return code in ZYPPER_OK

    if mgr == "apt":
        sink.write("Aktualisiere Paketlisten...", progress="Paketlisten")
        run_streaming(["sh", "-c", "DEBIAN_FRONTEND=noninteractive apt-get update"],
                      sink, timeout=900)
        sink.write("")
        verb = apt_upgrade_verb()
        if verb == "dist-upgrade":
            sink.write("Proxmox VE erkannt - verwende apt-get dist-upgrade")
        sink.write("Installiere Aktualisierungen...", progress="Installiere Pakete")
        code = run_streaming(
            ["sh", "-c",
             "DEBIAN_FRONTEND=noninteractive apt-get -y "
             "-o Dpkg::Options::=--force-confdef "
             f"-o Dpkg::Options::=--force-confold {verb}"],
            sink, timeout=7200, progress_prefix="Installiere Pakete",
        )
        return code == 0

    if mgr == "dnf":
        sink.write("Installiere Aktualisierungen (dnf)...", progress="Installiere Pakete")
        return run_streaming(["dnf", "-y", "upgrade"], sink, timeout=7200,
                             progress_prefix="Installiere Pakete") == 0

    if mgr == "yum":
        sink.write("Installiere Aktualisierungen (yum)...", progress="Installiere Pakete")
        return run_streaming(["yum", "-y", "update"], sink, timeout=7200,
                             progress_prefix="Installiere Pakete") == 0

    sink.write("Kein unterstuetzter Paketmanager gefunden")
    return False


# Sobald ein Neustart angestossen ist, werden keine Auftraege mehr
# angenommen. Zwischen dem Absetzen von shutdown und dem tatsaechlichen
# Herunterfahren liegen je nach Verzoegerung Sekunden bis Minuten - in
# denen der Agent weiter fragt und einen Auftrag annehmen wuerde, den er
# nicht zu Ende bringen kann. Genau so ist ein Patch-Lauf mitten in der
# Installation abgeschnitten worden und blieb auf 'laeuft' stehen.
REBOOT_PENDING = False


def trigger_reboot(delay_seconds: int = 30):
    global REBOOT_PENDING
    REBOOT_PENDING = True
    if IS_WINDOWS:
        run([SHUTDOWN, "/r", "/t", str(delay_seconds),
             "/c", "CO-37: Neustart nach Update", "/d", "p:2:17"])
    else:
        minutes = max(1, delay_seconds // 60)
        run(["shutdown", "-r", f"+{minutes}", "CO-37: Neustart nach Update"])


_BOOT_TIME = None


def boot_time() -> float:
    """
    Zeitpunkt des letzten Systemstarts als Unix-Zeit.

    Einmal ermittelt und gemerkt. Der Wert aendert sich waehrend der
    Laufzeit des Prozesses nicht, und auf Windows kostet die Abfrage einen
    PowerShell-Start - bei einem Heartbeat alle fuenf bis fuenfzehn
    Sekunden waere das jedes Mal ein eigener Prozess.

    Das Backend verwirft damit Auftraege, die vor dem letzten Start
    begonnen haben - der Agent selbst hat kein Gedaechtnis ueber einen
    Neustart hinweg. Ohne diese Angabe bleibt ein abgeschnittener Auftrag
    bis zum Ablauf der Hoechstlaufzeit stehen, bei einem Patch-Auftrag
    also vier Stunden, und blockiert solange jeden weiteren.

    Liefert 0.0, wenn sich der Wert nicht ermitteln laesst. Das Backend
    wertet 0.0 als 'unbekannt' und laesst den Auftrag in Ruhe - lieber
    keine Aufraeumung als eine auf falscher Grundlage.
    """
    global _BOOT_TIME
    if _BOOT_TIME is not None:
        return _BOOT_TIME

    _BOOT_TIME = 0.0
    if not IS_WINDOWS:
        try:
            # /proc/uptime ist auf Linux immer da und braucht kein Zusatzpaket.
            with open("/proc/uptime", encoding="ascii") as fh:
                _BOOT_TIME = time.time() - float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            pass
        return _BOOT_TIME

    # Ein einziger Ausdruck ohne Variablen. Mit $-Variablen haengt der
    # Befehl davon ab, wer ihn uebergibt: wird er aus einer PowerShell
    # heraus in doppelten Anfuehrungszeichen weitergereicht, ersetzt die
    # aeussere Shell sie vorher durch Leerzeichenketten.
    #
    # Kein Cast ueber [datetimeoffset](...): der wuerde sich auf das
    # CimInstance-Objekt beziehen statt auf die Eigenschaft. Der
    # Epoch-Zeitpunkt wird konstruiert statt aus einer Zeichenkette
    # gelesen, damit die Landeseinstellung keine Rolle spielt.
    code, out = run([
        POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
        "[int64]((((Get-CimInstance Win32_OperatingSystem)"
        ".LastBootUpTime.ToUniversalTime()) - "
        "(New-Object DateTime 1970,1,1,0,0,0,([DateTimeKind]::Utc)))"
        ".TotalSeconds)",
    ], timeout=120)
    if code == 0:
        try:
            _BOOT_TIME = float(out.strip())
        except ValueError:
            pass
    return _BOOT_TIME


# ======================================================================
# Gepufferte Rueckmeldungen
# ======================================================================
# Am 2026-10-21 lief auf einem Proxmox-Host ein Patchlauf sauber durch,
# und das Ergebnis ging trotzdem verloren: das Backend war in genau der
# Sekunde der Schlussmeldung nicht erreichbar, weil es sich selbst
# patchte.
# api() wiederholt nichts, die Ausnahme lief bis in die Hauptschleife,
# und dort steht nur "Verbindungsfehler" im Journal. Serverseitig blieb
# der Auftrag auf "laeuft" stehen.
#
# Deshalb wird jede Meldung VOR dem Senden auf die Platte geschrieben
# und erst nach einer Antwort geloescht. Liegt sie noch da, reicht der
# naechste Durchlauf sie nach - das uebersteht auch einen Neustart des
# Agenten oder des ganzen Hosts.
#
# Neben agent.py, wie die Vermerke zur Selbstheilung: self_update()
# ersetzt nur die eigene Datei, alles daneben bleibt liegen.
PENDING_DIR = Path(__file__).resolve().parent / "pending-reports"

# Grenzen, damit ein Host, der seinen Server nie erreicht, nicht sein
# eigenes Dateisystem fuellt. Sieben Tage, weil eine Meldung, die so
# lange niemand abgeholt hat, ohnehin keinen Auftrag mehr trifft - der
# Server hat ihn langst ueber die Hoechstlaufzeit verworfen.
PENDING_MAX_AGE = 7 * 86400
PENDING_MAX_FILES = 50


def pending_dateien() -> list:
    """Gepufferte Meldungen, aelteste zuerst."""
    try:
        return sorted(PENDING_DIR.glob("*.json"),
                      key=lambda p: p.stat().st_mtime)
    except OSError:
        return []


def pending_ablegen(bericht: dict) -> Optional[Path]:
    """Legt eine Meldung ab, bevor sie gesendet wird."""
    try:
        PENDING_DIR.mkdir(parents=True, exist_ok=True)
        pfad = PENDING_DIR / f"{bericht['report_id']}.json"
        pfad.write_text(json.dumps(bericht), encoding="utf-8")
        return pfad
    except Exception as exc:  # noqa: BLE001
        # Kein Grund, den Auftrag scheitern zu lassen: ohne Puffer ist
        # die Lage genau die von vorher.
        log(f"Rueckmeldung laesst sich nicht puffern: {exc}", err=True)
        return None


def pending_verwerfen(pfad: Path):
    try:
        pfad.unlink(missing_ok=True)
    except OSError:
        pass


def pending_aufraeumen():
    """Zu alte und zu viele gepufferte Meldungen wegraeumen."""
    jetzt = time.time()
    dateien = []
    for pfad in pending_dateien():
        try:
            zu_alt = jetzt - pfad.stat().st_mtime > PENDING_MAX_AGE
        except OSError:
            continue
        if zu_alt:
            pending_verwerfen(pfad)
        else:
            dateien.append(pfad)

    # Bleibt zu viel uebrig, faellt das Aelteste zuerst: die juengste
    # Meldung hat die besten Aussichten, noch einen Auftrag zu treffen,
    # den es auf dem Server gibt.
    while len(dateien) > PENDING_MAX_FILES:
        pending_verwerfen(dateien.pop(0))


def pending_senden() -> int:
    """
    Reicht offene Meldungen nach. Gibt zurueck, wie viele ankamen.

    Aufgerufen nach einem gelungenen Heartbeat - dann steht fest, dass
    der Server ueberhaupt redet.
    """
    pending_aufraeumen()
    zugestellt = 0
    for pfad in pending_dateien():
        try:
            bericht = json.loads(pfad.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            # Unlesbar bleibt unlesbar; liegenlassen hiesse, es bei
            # jedem Durchlauf erneut zu versuchen.
            log(f"Gepufferte Rueckmeldung {pfad.name} ist unlesbar und "
                f"wird verworfen.", err=True)
            pending_verwerfen(pfad)
            continue

        try:
            api("POST", "/api/v1/agent/report", bericht)
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if code in (400, 404, 422):
                # Den Auftrag gibt es nicht mehr, oder die Meldung passt
                # nicht zu dem, was der Server erwartet. Wiederholen
                # aendert daran nichts.
                log(f"Gepufferte Rueckmeldung zu Auftrag "
                    f"{bericht.get('job_id')} wird vom Server mit {code} "
                    f"abgewiesen und verworfen.", err=True)
                pending_verwerfen(pfad)
                continue
            # Alles andere ist eine Lage des Servers, keine der Meldung.
            break
        except requests.RequestException:
            break

        pending_verwerfen(pfad)
        zugestellt += 1

    return zugestellt


def bericht_abliefern(bericht: dict) -> bool:
    """
    Meldet einen Auftragszustand - gepuffert, damit er nicht verloren
    geht, wenn der Server gerade nicht da ist.

    Wirft nicht: ein nicht erreichbarer Server ist kein Fehler des
    Auftrags, und die Meldung liegt ja vor.
    """
    pfad = pending_ablegen(bericht)
    try:
        api("POST", "/api/v1/agent/report", bericht)
    except Exception as exc:  # noqa: BLE001
        log(f"Rueckmeldung zu Auftrag {bericht.get('job_id')} kam nicht an "
            f"({exc}). Sie ist gepuffert und wird nachgereicht.", err=True)
        return False
    if pfad:
        pending_verwerfen(pfad)
    return True


# ======================================================================
# Job-Verarbeitung
# ======================================================================
def handle_job(job: dict):
    job_id = job["id"]
    job_type = job["type"]
    params = job.get("params", {})
    sink = LogSink(job_id)

    def report(state, error=None, result=None, reboot=None):
        """
        Meldet den Auftragszustand zurueck.

        reboot: bereits ermittelter Neustartbedarf nach der strengen Regel.
        None heisst: selbst ermitteln.

        Die strenge Regel ist Pflicht, nicht Geschmack. Heartbeat,
        Scan-Ergebnis und diese Rueckmeldung schreiben im Backend
        dasselbe Feld host.reboot_required, und es gewinnt der letzte
        Schreiber. Solange hier die laxe Regel stand, ueberschrieb die
        Schlussmeldung eines Patchlaufs den soeben korrekt gemeldeten
        Zustand mit einem schwachen Grund: die Oberflaeche sprang auf
        "Neustart noetig", bis der naechste Heartbeat es zuruecknahm.
        Sichtbar als kurzes Rotwerden nach jedem Update ohne
        Neustartbedarf, weil Windows Update praktisch immer Dateien zum
        Aufraeumen vormerkt.

        Wo der Wert im Auftrag schon feststeht, wird er durchgereicht
        statt neu erhoben. Ein zweiter Registry-Lauf kostet nicht nur
        Zeit, sein Ergebnis koennte auch von dem abweichen, was der
        Auftrag eine Zeile darueber ins Protokoll geschrieben hat.
        """
        sink.flush()
        bericht_abliefern({
            "job_id": job_id,
            # Eigene Kennung je Meldung. Kommt dieselbe Meldung zweimal
            # an - gesendet, aber die Antwort ging verloren -, erkennt
            # der Server das daran und loest die Nebenwirkungen nicht
            # erneut aus.
            "report_id": uuid.uuid4().hex,
            "state": state,
            "log": sink.tail(),
            "error": error,
            "result": result or {},
            "reboot_required": (
                reboot_required_strong() if reboot is None else bool(reboot)),
        })

    try:
        sink.write(f"=== {job_type} auf {socket.gethostname()} ===",
                   progress="Startet")

        # ------------------------------------------------------------------
        if job_type == "scan":
            sink.write("Suche nach verfuegbaren Updates...", progress="Suche Updates")
            updates = scan_windows() if IS_WINDOWS else scan_linux()
            scan_reasons = reboot_reasons()
            needs_reboot = bool(set(scan_reasons) - WEAK_REBOOT_REASONS)

            sink.write(f"{len(updates)} Update(s) gefunden")
            sec = sum(1 for u in updates if u.get("is_security"))
            if sec:
                sink.write(f"davon {sec} sicherheitsrelevant")
            for u in updates[:200]:
                mark = "[SIC]" if u.get("is_security") else "     "
                sink.write(f"  {mark} {u.get('id')}  {u.get('new_version') or ''}")
            if len(updates) > 200:
                sink.write(f"  ... und {len(updates)-200} weitere")
            strong_scan = [r for r in scan_reasons if r not in WEAK_REBOOT_REASONS]
            # Zwei verschiedene Aussagen, frueher in einer Zeile vermengt:
            # ob gerade ein Neustart aussteht, und ob die gefundenen
            # Updates einen nach sich ziehen. Bei Kernel-Paketen stand
            # dort "Neustart erforderlich: nein", weil vor der
            # Installation tatsaechlich noch keiner ausstand.
            sink.write(f"Neustart steht aus: {'ja' if needs_reboot else 'nein'}"
                       + (f" ({reason_text(strong_scan)})" if strong_scan else ""))

            reboot_pkgs = [u for u in updates if u.get("requires_reboot")]
            if reboot_pkgs:
                names = ", ".join(str(u.get("id")) for u in reboot_pkgs[:5])
                if len(reboot_pkgs) > 5:
                    names += f" und {len(reboot_pkgs) - 5} weitere"
                sink.write(f"Anstehende Updates erfordern Neustart: ja "
                           f"({len(reboot_pkgs)}: {names})")
            else:
                sink.write("Anstehende Updates erfordern Neustart: nein")

            api("POST", "/api/v1/agent/scan-result", {
                "job_id": job_id, "reboot_required": needs_reboot,
                "reboot_reasons": scan_reasons, "updates": updates,
            })
            report("done", result={"found": len(updates), "reboot_required": needs_reboot},
                   reboot=needs_reboot)
            return

        # ------------------------------------------------------------------
        if job_type == "patch":
            ok = patch_windows(sink) if IS_WINDOWS else patch_linux(sink)
            # Scheitert der Nachlauf-Scan, steht das in jedem folgenden
            # Bericht dieses Auftrags. Das Backend markiert den Host dann
            # wie bei einem gescheiterten Scan-Auftrag (0.54.0).
            nachlauf = {}

            def rescan():
                """
                Nachlauf-Scan, damit das Portal aktuelle Zahlen zeigt.
                Laeuft auch nach einem Fehlschlag: sonst bleiben dort
                Zahlen stehen, die nichts mehr mit der Lage zu tun haben.
                """
                sink.write("Ermittle verbleibende Updates...",
                           progress="Nachlauf-Suche")
                try:
                    res = do_scan(job_id)
                    sink.write(f"noch offen: {res['found']}")
                except Exception as exc:  # noqa: BLE001
                    sink.write(f"Nachlauf-Suche fehlgeschlagen: {exc}")
                    nachlauf["nachlauf_fehlgeschlagen"] = True

            if not ok:
                sink.write("", progress="Fehlgeschlagen")
                sink.write("Installation fehlgeschlagen.")
                rescan()
                report("failed", error="Installation fehlgeschlagen",
                       result=dict(nachlauf) or None)
                return

            sink.write("")
            sink.write("Installation abgeschlossen.", progress="Pruefe Neustartbedarf")

            if (not IS_WINDOWS and ok is True
                    and params.get("kernel_aufraeumen") is True):
                kernel_aufraeumen(sink)

            reasons = reboot_reasons()
            strong = [r for r in reasons if r not in WEAK_REBOOT_REASONS]
            needs_reboot = bool(strong)
            if strong:
                sink.write(f"Neustart angezeigt durch: {reason_text(strong)}")
            weak = [r for r in reasons if r in WEAK_REBOOT_REASONS]
            if weak and not strong:
                # Kein Grund, dafuer einen Server neu zu starten. Tritt
                # regelmaessig auf, weil OneDrive und der Edge-Updater
                # staendig Dateien zum Aufraeumen vormerken.
                sink.write(f"Nachrangig, kein Neustartbedarf: {reason_text(weak)}")
            # Gleiche Formulierung wie im Scan-Bericht. Nach der
            # Installation beantwortet reboot_reasons() genau diese Frage.
            sink.write(f"Neustart steht aus: {'ja' if needs_reboot else 'nein'}")

            rescan()

            if not needs_reboot:
                sink.write("Fertig.", progress="Fertig")
                report("done", result={"rebooting": False, "reboot_required": False,
                                        **nachlauf},
                       reboot=False)
                return

            sink.write("", progress="Fordere Freigabe an")
            sink.write("Neustart steht an, fordere Freigabe beim Server an...")
            decision = api("POST", "/api/v1/agent/pre-reboot",
                           params={"job_id": job_id}, timeout=90)

            if not decision.get("approved"):
                sink.write(f"Keine Freigabe: {decision.get('reason')}",
                           progress="Neustart nicht freigegeben")
                sink.write("Host bleibt als neustartbeduerftig markiert.")
                report("done", result={
                    "rebooting": False, "reboot_required": True,
                    "blocked_reason": decision.get("reason"),
                    **nachlauf,
                }, reboot=True)
                return

            if decision.get("downtime_set"):
                hosts = ", ".join(decision.get("hosts", []))
                sink.write(f"Checkmk-Downtime gesetzt ({decision.get('minutes')} min)"
                           + (f" auf: {hosts}" if hosts else ""))
            else:
                sink.write(f"Ohne Downtime freigegeben: {decision.get('reason')}")

            delay = params.get("reboot_delay", 30)
            sink.write(f"Neustart in {delay} Sekunden.", progress="Startet neu")
            report("done", result={"rebooting": True, "reboot_required": True,
                                   **nachlauf},
                   reboot=True)
            time.sleep(3)
            trigger_reboot(delay)
            return

        # ------------------------------------------------------------------
        if job_type == "reboot":
            sink.write("Neustart angefordert.", progress="Fordere Freigabe an")
            decision = api("POST", "/api/v1/agent/pre-reboot",
                           params={"job_id": job_id}, timeout=90)

            if not decision.get("approved"):
                sink.write(f"Keine Freigabe: {decision.get('reason')}",
                           progress="Nicht freigegeben")
                report("failed", error=decision.get("reason"))
                return

            if decision.get("downtime_set"):
                hosts = ", ".join(decision.get("hosts", []))
                sink.write(f"Checkmk-Downtime gesetzt ({decision.get('minutes')} min)"
                           + (f" auf: {hosts}" if hosts else ""))
            else:
                sink.write(f"Ohne Downtime: {decision.get('reason')}")

            delay = params.get("reboot_delay", 30)
            sink.write(f"Neustart in {delay} Sekunden.", progress="Startet neu")
            report("done", result={"rebooting": True})
            time.sleep(3)
            trigger_reboot(delay)
            return

        # ------------------------------------------------------------------
        if job_type == "selfupdate":
            sink.write("Hole aktuellen Agent-Code vom Server...",
                       progress="Lade Agent")
            ok, msg, needs_restart = self_update()
            sink.write(msg)
            if not ok:
                report("failed", error=msg)
                return

            report("done", result={"message": msg, "restarted": needs_restart})

            if needs_restart:
                sink.write("Agent startet neu.", progress="Startet neu")
                sink.flush()
                # Markierung setzen: meldet sich der Agent danach nicht
                # zurueck, wird beim naechsten Start die Sicherung eingespielt.
                mark_update_attempt(own_version())
                restart_self_detached()
                time.sleep(2)
                sys.exit(0)
            return

        # ------------------------------------------------------------------
        if job_type == "install":
            if not IS_WINDOWS:
                report("failed", error="Den Installationsweg gibt es nur fuer Windows.")
                return
            sink.write("Hole das signierte Paket vom Server...", progress="Lade Paket")
            try:
                daten, msi = install_holen()
                art = install_art(daten, installierte_paketversion(),
                                  bundled_stand(), laufzeit_pruefen())
            except (ValueError, OSError, requests.RequestException) as exc:
                sink.write(f"Abgelehnt: {exc}")
                report("failed", error=str(exc))
                return
            if art == "aktuell":
                sink.write("Der Stand stimmt schon - nichts zu tun.")
                report("done", result={"message": "bereits aktuell",
                                       "version": daten["version"]})
                return
            sink.write(f"{art} auf {daten['version']} wird gestartet.",
                       progress="Installiert")
            report("running", result={"art": art, "version": daten["version"]})
            try:
                installation_starten(job_id, art, msi, daten)
            except (ValueError, OSError) as exc:
                sink.write(f"Abgebrochen: {exc}")
                report("failed", error=str(exc))
                return
            # Sofort beenden: msiexec tauscht gleich die Laufzeit, die
            # dieser Prozess geladen hat. Den Auftrag schliesst der naechste
            # Agent ab (installation_abschliessen beim Start).
            log("Installation gestartet - der Agent beendet sich.")
            sys.exit(0)

        # ------------------------------------------------------------------
        sink.write(f"Unbekannter Auftragstyp: {job_type}")
        report("failed", error=f"Unbekannter Auftragstyp: {job_type}")

    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        sink.write(f"Ausnahme: {exc}", progress="Fehler")
        try:
            report("failed", error=str(exc))
        except Exception:  # noqa: BLE001
            pass


# ======================================================================
# Hauptschleife
# ======================================================================
def local_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("1.1.1.1", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:  # noqa: BLE001
        return ""


def enroll() -> bool:
    """
    Freie Anmeldung beim Backend. Es wird kein Enrollment-Token verlangt -
    der Host landet im Zustand 'pending' und bekommt erst nach Freigabe im
    Dashboard Auftraege.
    """
    payload = {
        "hostname": socket.gethostname(),
        "os_type": "windows" if IS_WINDOWS else "linux",
        "os_version": platform.platform(),
        "ip_address": local_ip(),
        "agent_version": own_version(),
    }
    try:
        res = api("POST", "/api/v1/agent/enroll", payload, timeout=60, auth=False)
    except requests.HTTPError as exc:
        body = exc.response.text[:250] if exc.response is not None else ""
        log(f"Anmeldung abgelehnt: {body}", err=True)
        return False

    set_token(res["agent_token"])
    log("Angemeldet. Wartet auf Freigabe im Dashboard.")
    return True


# ======================================================================
# Selbstaktualisierung
# ======================================================================
UPDATE_MARKER = Path(__file__).resolve().with_suffix(".update-pending")


def mark_update_attempt(old_version: str):
    """Vermerkt einen Aktualisierungsversuch, bevor neu gestartet wird."""
    try:
        UPDATE_MARKER.write_text(json.dumps({
            "old_version": old_version, "at": time.time(), "starts": 0,
        }))
    except OSError:
        pass


def clear_update_marker():
    UPDATE_MARKER.unlink(missing_ok=True)


def update_marker_info() -> Optional[dict]:
    """Vermerk der letzten Aktualisierung, oder None wenn keiner liegt."""
    if not UPDATE_MARKER.exists():
        return None
    try:
        return json.loads(UPDATE_MARKER.read_text())
    except Exception:  # noqa: BLE001
        return {}


# Erst nach so vielen Starts ohne erfolgreichen Heartbeat wird
# zurueckgerollt. Der Start unmittelbar nach der Aktualisierung ist der
# Normalfall und darf nicht zaehlen.
MAX_STARTS_BEFORE_ROLLBACK = 3

# Zweiter Weg zur Selbstheilung, fuer den Fall, dass der Prozess gar nicht
# neu startet: er laeuft durch, scheitert aber bei jedem Heartbeat. Der
# Zaehler oben bleibt dann stehen, und der Agent waere unbegrenzt tot,
# ohne dass etwas anschlaegt - genau so ist eine fehlerhafte Fassung
# unbemerkt liegen geblieben.
#
# Gezaehlt werden nur *beantwortete* Fehlschlaege: der Server hat geredet
# und uns abgelehnt, das liegt also an uns. Ein nicht erreichbarer Server
# zaehlt nicht, sonst wuerde jeder Agent zurueckrollen, sobald das Backend
# fuer ein Update kurz steht.
MAX_HTTP_FAILS_BEFORE_ROLLBACK = 5
# Zusaetzlich eine Mindestdauer seit der Aktualisierung. Fuenf Fehlschlaege
# im Abstand von Sekunden koennen auch ein anlaufendes Backend sein.
MIN_SECONDS_BEFORE_HTTP_ROLLBACK = 120


def recover_failed_update():
    """
    Prueft beim Start, ob die letzte Aktualisierung durchgelaufen ist.

    Die Markierung wird vor dem Neustart gesetzt und erst nach einem
    erfolgreichen Heartbeat geloescht. Der Start unmittelbar danach findet
    sie also immer vor - das ist der Normalfall und darf nicht zum
    Rueckrollen fuehren. Frueher wurde genau hier bedingungslos die .bak
    eingespielt, wodurch sich jedes Update selbst zurueckgenommen hat:
    hochheben, neu starten, zurueckfallen, von vorn. Nach aussen sah das
    aus wie ein erfolgreicher Auftrag bei unveraenderter Version.

    Stattdessen wird bei jedem Start ohne zwischenzeitlichen Heartbeat
    hochgezaehlt. Erst ab MAX_STARTS_BEFORE_ROLLBACK greift die
    Selbstheilung - dann laeuft der neue Code tatsaechlich nicht.
    """
    if not UPDATE_MARKER.exists():
        return

    try:
        info = json.loads(UPDATE_MARKER.read_text())
    except Exception:  # noqa: BLE001
        info = {}

    starts = int(info.get("starts", 0)) + 1
    if starts < MAX_STARTS_BEFORE_ROLLBACK:
        info["starts"] = starts
        try:
            UPDATE_MARKER.write_text(json.dumps(info))
        except OSError:
            pass
        log(f"Start {starts} nach der Aktualisierung, noch keine "
              f"Rueckmeldung. Rueckrollen ab Start "
              f"{MAX_STARTS_BEFORE_ROLLBACK}.", err=True)
        return

    roll_back_update(f"nach {starts} Starts keine Rueckmeldung", info)


# Merkt sich die Fassung, die gerade zurueckgenommen wurde. Ohne das holt
# der Agent sie beim naechsten Selbstaktualisierungs-Auftrag sofort wieder
# und scheitert erneut - hoch, zurueck, hoch, endlos.
REJECTED_MARKER = Path(__file__).resolve().with_suffix(".rejected-version")


def rejected_version() -> Optional[str]:
    try:
        return json.loads(REJECTED_MARKER.read_text()).get("version") or None
    except Exception:  # noqa: BLE001
        return None


def roll_back_update(reason: str, info: dict) -> bool:
    """
    Spielt die Sicherung zurueck und startet neu. Liefert False, wenn
    nichts zurueckgenommen werden konnte - dann laeuft der Agent weiter,
    das ist besser als gar keiner.
    """
    clear_update_marker()

    own = Path(__file__).resolve()
    backup = own.with_suffix(".py.bak")
    if not backup.is_file():
        log(f"Aktualisierung fehlerhaft ({reason}), aber keine Sicherung "
            f"vorhanden. Laufe mit der aktuellen Fassung weiter.", err=True)
        return False

    old = info.get("old_version", "?")
    broken = own_version()
    log(f"Aktualisierung fehlerhaft ({reason}, vorher {old}, jetzt "
        f"{broken}). Spiele die Sicherung zurueck.", err=True)
    try:
        shutil.copy2(backup, own)
    except OSError as exc:
        log(f"Ruecknahme fehlgeschlagen: {exc}", err=True)
        return False

    # Die verworfene Fassung vormerken, damit sie nicht sofort wieder
    # eingespielt wird.
    try:
        REJECTED_MARKER.write_text(json.dumps(
            {"version": broken, "at": time.time(), "reason": reason}))
    except OSError:
        pass

    # Ins Portal melden, sonst steht der Rueckfall nur auf dem Zielsystem
    # und die Oberflaeche zeigt weiter erfolgreiche Auftraege bei
    # unveraenderter Version. Der Versuch darf scheitern - gerade wenn der
    # Heartbeat der Grund war, ist auch das hier nicht verlaesslich.
    try:
        api("POST", "/api/v1/agent/notice", {
            "message": (f"Agent-Update auf {broken} zurueckgerollt auf {old}: "
                        f"{reason}. Diese Fassung wird auf diesem Host nicht "
                        f"erneut eingespielt."),
            "result": {"rolled_back_to": old, "rejected": broken,
                       "reason": reason},
        }, timeout=30)
    except Exception as exc:  # noqa: BLE001
        log(f"Rueckfall konnte nicht gemeldet werden: {exc}", err=True)

    restart_self_detached()
    time.sleep(2)
    sys.exit(0)


def restart_self_detached():
    """
    Startet den Agent neu, ohne dass der eigene Prozess dafuer leben muss.
    Linux: systemd startet nach dem Beenden von selbst neu.
    Windows: die geplante Aufgabe muss angestossen werden, das uebernimmt
    ein abgekoppelter Helfer.

    Gibt zurueck, ob der Neustart angestossen wurde. Wer sich danach
    beendet, muss das wissen: ohne angestossenen Neustart ist der Host
    dunkel, bis der Aufgabenplaner oder ein Systemneustart ihn holt.
    """
    if IS_WINDOWS:
        # Kein 'schtasks /End': der Agent beendet sich gleich selbst, und
        # /End reisst den Prozessbaum der Aufgabe ab - der Helfer haette
        # sich damit selbst umgebracht, bevor er zum /Run kommt.
        helper = (
            'Start-Sleep -Seconds 5; '
            'schtasks /Run /TN CO37Agent'
        )
        # DETACHED reicht nicht: der Aufgabenplaner raeumt beim Ende der
        # Aufgabe das gesamte Job-Objekt ab, samt schlafendem Helfer.
        # BREAKAWAY loest ihn daraus. Erlaubt das Job-Objekt kein
        # Ausbrechen, scheitert CreateProcess - dann ohne den Zusatz.
        DETACHED, NEW_GROUP, BREAKAWAY = 0x00000008, 0x00000200, 0x01000000
        cmd = [POWERSHELL, "-NoProfile", "-WindowStyle", "Hidden",
               "-Command", helper]
        try:
            subprocess.Popen(cmd,
                             creationflags=DETACHED | NEW_GROUP | BREAKAWAY)
            return True
        except Exception as exc:  # noqa: BLE001
            # Ohne BREAKAWAY zu starten hat keinen Sinn: CreateProcess
            # verweigert die Flagge nur, wenn dieser Prozess in einem
            # Job-Objekt steckt, das Ausbrechen verbietet - und dann
            # raeumt der Aufgabenplaner den schlafenden Helfer mit ab.
            # Bis 0.51.5 stand hier ein zweiter Versuch ohne die Flagge,
            # der "gelungen" meldete und sicher nichts bewirkte.
            log(f"Neustart des Agents fehlgeschlagen: {exc}", err=True)
            return False
    else:
        try:
            subprocess.Popen(
                ["sh", "-c",
                 "sleep 3; systemctl restart co37-agent.service"],
                start_new_session=True,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"Neustart des Agents fehlgeschlagen: {exc}", err=True)
            return False


def _strip_version(code: str) -> str:
    """Blendet die AGENT_VERSION-Zeile aus, damit nur echte Codeaenderungen zaehlen."""
    return "\n".join(
        line for line in code.splitlines()
        if not line.startswith("AGENT_VERSION")
    )


# ----------------------------------------------------------------------
# Signatur des Agent-Codes
# ----------------------------------------------------------------------
# Aus der Sicherheitspruefung vom 2026-08-22 (F-07).
#
# Der Agent holt seinen eigenen Code vom Backend und ersetzt damit die
# Datei, die er als root beziehungsweise als SYSTEM ausfuehrt. Geprueft
# wurde bisher nur eine SHA-256, die in derselben Antwort steht wie der
# Code. Wer die Antwort faelschen kann, faelscht beide. Sie schuetzt
# gegen einen abgebrochenen Download, nicht gegen Manipulation.
#
# Dasselbe Verfahren wie beim Update-Paket: Ed25519 ueber die
# SHA-256-Hexzeichenkette. Der oeffentliche Schluessel wird mit dem
# Agentenpaket ausgeliefert und liegt neben dieser Datei.
#
# Der Zwang haengt am ausgelieferten Schluessel, genau wie im Backend:
#
#   Liegt er vor, ist die Signatur Pflicht. Sonst koennte ein Angreifer
#   sie einfach weglassen.
#
#   Liegt er nicht vor, wird nicht geprueft. Das ist der Zustand eines
#   Quelltextes, aus dem sich jemand selbst baut - er signiert nichts und
#   hat auch nichts davon.
#
# WICHTIG fuer den Uebergang: ein Agent, der sich selbst aktualisiert,
# tauscht nur agent.py aus. Er bekommt den Schluessel dabei NIE. Die
# Pruefung beginnt auf einem Host also erst, wenn dort das .deb oder .msi
# neu installiert wurde. Bis dahin laeuft er wie bisher weiter.
PUB_DATEI = Path(__file__).resolve().parent / "release_key.pub"


def signaturzwang() -> bool:
    return PUB_DATEI.is_file()


def pruefe_code_signatur(code: str, signatur: str) -> tuple[bool, str]:
    """
    Prueft die Signatur des vom Backend gelieferten Agent-Codes.

    Rueckgabe: (angenommen, Begruendung bei Ablehnung).
    """
    if not signaturzwang():
        return True, ""

    try:
        import base64
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )
    except ImportError:
        # Bewusst ablehnen statt durchlassen. Der Schluessel liegt vor,
        # also ist auf diesem Host gepruefte Aktualisierung vereinbart.
        # Eine fehlende Bibliothek darf diese Vereinbarung nicht
        # stillschweigend aufheben - sonst genuegt es, sie zu entfernen.
        return False, ("Die Bibliothek 'cryptography' fehlt, der Code laesst "
                       "sich nicht pruefen. Unter Linux nachinstallieren: "
                       "apt install python3-cryptography")

    def unb64(text: str) -> bytes:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    try:
        pub = Ed25519PublicKey.from_public_bytes(
            unb64(PUB_DATEI.read_text(encoding="ascii").strip()))
    except Exception as exc:  # noqa: BLE001
        return False, f"Ausgelieferter Signaturschluessel unlesbar: {exc}"

    signatur = (signatur or "").strip()
    if not signatur:
        return False, ("Der Server liefert keine Signatur zum Agent-Code. "
                       "Das Update-Paket auf dem Server ist aelter als die "
                       "Signaturpflicht - dort erst aktualisieren.")

    try:
        roh = unb64(signatur)
    except Exception:  # noqa: BLE001
        return False, "Die Signatur des Agent-Codes ist beschaedigt."

    inhalt = hashlib.sha256(code.encode("utf-8")).hexdigest().encode("ascii")
    try:
        pub.verify(roh, inhalt)
    except InvalidSignature:
        return False, ("Die Signatur passt nicht zum gelieferten Agent-Code. "
                       "Er wurde veraendert oder stammt nicht vom "
                       "Herausgeber. Es wird nichts eingespielt.")
    except Exception:  # noqa: BLE001
        return False, "Die Signatur des Agent-Codes laesst sich nicht pruefen."
    return True, ""



# ======================================================================
# Installationsweg: signiertes Windows-MSI (B-2026-11-17-01)
# ======================================================================
# Ein Installer, den SYSTEM ausfuehrt, ist beliebiger Code. Er kommt nur
# mit der Signatur des Herausgebers auf den Host, und geprueft wird HIER,
# nicht auf dem Server: ein kompromittierter Server kann zur Installation
# auffordern, aber kein Paket unterschieben und keine aeltere Fassung
# einspielen.
#
# Format der Erklaerung und der Signatur: backend/installpaket.py. Diese
# Datei ist ein Nachbau, weil agent.py allein laufen muss; die Pruefreihe
# installationsweg verlangt, dass beide dieselben Faelle gleich
# entscheiden.
INSTALL_FORMAT = "co37-install-v1"
INSTALL_ERKLAERUNG_MAX = 4096
# Das MSI misst rund 18 MB. Die Grenze laesst Platz fuer eine groessere
# Laufzeit und bleibt unter der ZIP-Grenze des Servers (50 MB).
INSTALL_MAX_BYTES = 40 * 1024 * 1024
INSTALL_TIMEOUT = 300
_IW_VERSION = re.compile(r"\d+\.\d+\.\d+")
_IW_SHA256 = re.compile(r"[0-9a-f]{64}")
_IW_PAKET = re.compile(r"([a-z0-9][a-z0-9._-]*)==([0-9A-Za-z.+!-]+)")
_IW_SCHLUESSEL = ("format", "datei", "version", "sha256", "python")


def lies_erklaerung_agent(roh: bytes) -> dict:
    """Wie installpaket.lies_erklaerung(): streng, jede Abweichung ValueError."""
    if not isinstance(roh, (bytes, bytearray)) or not roh:
        raise ValueError("Erklaerung ist leer")
    if len(roh) > INSTALL_ERKLAERUNG_MAX:
        raise ValueError("Erklaerung ist zu gross")
    if b"\r" in roh or not roh.endswith(b"\n"):
        raise ValueError("Erklaerung hat kein reines LF-Format")
    try:
        text = bytes(roh).decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Erklaerung ist kein UTF-8") from None
    zeilen = text[:-1].split("\n")
    if len(zeilen) < len(_IW_SCHLUESSEL) + 1:
        raise ValueError("Erklaerung ist unvollstaendig")
    werte = {}
    for erwartet, zeile in zip(_IW_SCHLUESSEL, zeilen):
        schluessel, _, wert = zeile.partition("=")
        if schluessel != erwartet:
            raise ValueError(f"erwartet {erwartet}=")
        werte[schluessel] = wert
    if werte["format"] != INSTALL_FORMAT:
        raise ValueError("unbekanntes Format")
    pakete = {}
    for zeile in zeilen[len(_IW_SCHLUESSEL):]:
        schluessel, _, wert = zeile.partition("=")
        treffer = _IW_PAKET.fullmatch(wert) if schluessel == "paket" else None
        if not treffer:
            raise ValueError("unerwartete Zeile")
        name, fassung = treffer.groups()
        if name in pakete:
            raise ValueError(f"Bibliothek doppelt: {name}")
        pakete[name] = fassung
    if not pakete or list(pakete) != sorted(pakete):
        raise ValueError("Bibliotheken fehlen oder sind nicht sortiert")
    if not _IW_VERSION.fullmatch(werte["version"]) \
            or werte["datei"] != f"co37-agent-{werte['version']}.msi" \
            or not _IW_SHA256.fullmatch(werte["sha256"]) \
            or not _IW_VERSION.fullmatch(werte["python"]):
        raise ValueError("Feld ausserhalb des Musters")
    return {"datei": werte["datei"], "version": werte["version"],
            "sha256": werte["sha256"], "python": werte["python"],
            "pakete": pakete}


def pruefe_erklaerung_signatur(roh: bytes, sig_zeile: str) -> None:
    """
    Signatur "v1 ed25519 <base64url>" ueber die Bytes der Erklaerung,
    gegen den ausgelieferten release_key.pub.

    Ohne Schluessel wird ABGELEHNT - anders als bei self_update(), wo ein
    Host ohne Schluessel ungeprueft annimmt. Dort ist das ein
    Uebergangsfall aus der Zeit vor der Signaturpflicht; hier gibt es
    keinen Uebergang, der Weg setzt die Pruefung voraus.
    """
    if not signaturzwang():
        raise ValueError("Kein release_key.pub - ohne Signaturpruefung wird "
                         "nichts installiert.")
    import base64
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not isinstance(sig_zeile, str) or not sig_zeile.endswith("\n") \
            or sig_zeile.count("\n") != 1 or "\r" in sig_zeile:
        raise ValueError("Signaturdatei ist nicht genau eine Zeile")
    teile = sig_zeile[:-1].split(" ")
    if len(teile) != 3 or teile[0] != "v1" or teile[1] != "ed25519" \
            or not re.fullmatch(r"[A-Za-z0-9_-]+", teile[2]):
        raise ValueError("Signaturzeile hat nicht die Form v1 ed25519 <wert>")

    def unb64(text: str) -> bytes:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    try:
        pub = Ed25519PublicKey.from_public_bytes(
            unb64(PUB_DATEI.read_text(encoding="ascii").strip()))
        pub.verify(unb64(teile[2]), bytes(roh))
    except InvalidSignature:
        raise ValueError("Signatur passt nicht zur Erklaerung") from None
    except (ValueError, OSError):
        raise ValueError("Signatur oder Schluessel nicht lesbar") from None


def _herunterladen(path: str, max_bytes: int, timeout: int) -> bytes:
    """Holt eine Datei vom eigenen Server, mit Groessen- und Zeitgrenze."""
    headers = dict(HEADERS)
    headers["X-Agent-Token"] = TOKEN
    ende = time.monotonic() + timeout
    teile, laenge = [], 0
    with _anfrage("GET", f"{SERVER}{path}", headers=headers, verify=VERIFY,
                  timeout=60, stream=True) as resp:
        resp.raise_for_status()
        for block in resp.iter_content(1024 * 1024):
            laenge += len(block)
            if laenge > max_bytes:
                raise ValueError(f"Paket groesser als {max_bytes} Byte")
            if time.monotonic() > ende:
                raise ValueError("Zeitgrenze fuer den Abruf ueberschritten")
            teile.append(block)
    return b"".join(teile)


def install_holen() -> tuple[dict, bytes]:
    """
    Erklaerung, Signatur und MSI vom eigenen Server. Die Signatur wird
    geprueft, BEVOR das MSI geholt wird; danach dessen SHA-256 gegen die
    Erklaerung. Rueckgabe: (Erklaerung, MSI-Bytes). Jede Ablehnung ValueError.
    """
    antwort = api("GET", "/api/v1/agent/install-package", timeout=60)
    if not isinstance(antwort, dict):
        raise ValueError("Unerwartete Antwort des Servers")
    erk = str(antwort.get("erklaerung", "")).encode("utf-8")
    pruefe_erklaerung_signatur(erk, str(antwort.get("signatur", "")))
    daten = lies_erklaerung_agent(erk)
    msi = _herunterladen("/api/v1/agent/install-package/msi",
                         INSTALL_MAX_BYTES, INSTALL_TIMEOUT)
    if hashlib.sha256(msi).hexdigest() != daten["sha256"]:
        raise ValueError("SHA-256 des MSI passt nicht zur Erklaerung")
    return daten, msi


# Uninstall-Eintraege des Agenten. Das MSI heisst "CO-37 Agent"
# (packaging/build_msi.py, Product Name); gesucht wird in beiden Zweigen,
# damit auch ein 32-Bit-Eintrag gefunden wird.
_MSI_FASSUNGEN_PS = (
    "$z = @('HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',\n"
    "       'HKLM:\\SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*')\n"
    "$v = @(Get-ItemProperty -Path $z -ErrorAction SilentlyContinue |\n"
    "  Where-Object { $_.DisplayName -eq 'CO-37 Agent' } |\n"
    "  ForEach-Object { [string]$_.DisplayVersion })\n"
    "ConvertTo-Json -Compress -InputObject $v\n")


def installierte_msi_fassungen() -> Optional[list]:
    """
    Fassungen aller installierten CO-37-Agent-Produkte laut Registry,
    aufsteigend sortiert. None heisst: nicht lesbar oder Unfug - dann
    entscheidet der Rueckfall. Mehr als ein Eintrag bedeutet zwei Produkte
    (gleiche Fassung mit anderem ProductCode, K1).
    """
    code, out = powershell(_MSI_FASSUNGEN_PS, timeout=60)
    zeile = next((z.strip() for z in reversed(out.splitlines())
                  if z.strip().startswith("[")), "")
    if code != 0 or not zeile:
        return None
    try:
        werte = json.loads(zeile)
    except ValueError:
        return None
    if not isinstance(werte, list) \
            or not all(isinstance(w, str) and _IW_VERSION.fullmatch(w) for w in werte):
        return None
    return sorted(werte, key=_fassung)


def installierte_paketversion(wurzel: Optional[Path] = None) -> Optional[str]:
    """
    Die Fassung des installierten MSI - aus der Registry (Uninstall-Eintrag,
    K1), sonst aus laufzeit.json; NICHT aus
    AGENT_VERSION. Nach einer Selbstaktualisierung traegt agent.py schon
    die neue Nummer, das MSI darunter noch die alte (am 2026-11-28 auf dem
    Testhost: agent.py 0.51.7, MSI 0.51.2). Ein Vergleich gegen
    AGENT_VERSION wuerde dort "gleich" sagen und eine Reparatur mit einem
    Paket fremder ProductVersion versuchen.

    None heisst unbekannt (laufzeit.json gibt es erst seit 0.51.3).
    Bei zwei Eintraegen gilt die hoehere Fassung.
    """
    fassungen = installierte_msi_fassungen()
    if fassungen:
        return fassungen[-1]
    wurzel = Path(wurzel) if wurzel else Path(__file__).resolve().parent
    try:
        roh = json.loads((wurzel / LAUFZEIT_LISTE).read_text(encoding="utf-8"))
        fassung = str(roh.get("version", ""))
    except Exception:  # noqa: BLE001
        return None
    return fassung if _IW_VERSION.fullmatch(fassung) else None


def _fassung(text: str) -> tuple:
    return tuple(int(x) for x in text.split("."))


def install_art(erklaerung: dict, installiert: Optional[str],
                stand: Optional[dict], laufzeit: Optional[dict],
                agent_version: str = AGENT_VERSION) -> str:
    """
    upgrade (hoehere Version), reparatur (gleiche Version, Stand weicht ab)
    oder aktuell (nichts zu tun - Schutz gegen Schleifen). Eine niedrigere
    Version als die installierte ist ValueError: auch ein echt signiertes
    altes Paket wird nicht eingespielt.

    Ebenso ein Paket, das aelter ist als der laufende Agent (K4): das MSI
    bringt agent.py in seiner eigenen Fassung mit, und nach einer
    Selbstaktualisierung ist agent.py weiter als das MSI darunter.
    """
    neu = erklaerung["version"]
    if _IW_VERSION.fullmatch(agent_version or "") \
            and _fassung(neu) < _fassung(agent_version):
        raise ValueError(f"Paket {neu} ist aelter als der laufende Agent "
                         f"{agent_version}")
    if installiert is None or _fassung(neu) > _fassung(installiert):
        return "upgrade"
    if _fassung(neu) < _fassung(installiert):
        raise ValueError(f"niedriger: Paket {neu}, installiert {installiert}")
    stimmt = (isinstance(stand, dict)
              and stand.get("python") == erklaerung["python"]
              and stand.get("packages") == erklaerung["pakete"]
              and isinstance(laufzeit, dict) and laufzeit.get("zustand") == "ok")
    return "aktuell" if stimmt else "reparatur"


# Ablage auf dem Host. Unter C:\Program Files\CO37 und nicht unter
# ProgramData: dort darf jeder lokale Benutzer Unterordner anlegen und
# bleibt deren Besitzer (F-06/F-46) - er koennte das MSI zwischen Pruefung
# und Start austauschen. Gemessen am 2026-11-28 (M2): ein von SYSTEM
# angelegter Ordner hier gehoert den Administratoren, schreiben duerfen
# nur TrustedInstaller, SYSTEM und Administratoren.
def install_ordner() -> str:
    """
    Der Ablageordner, abgeleitet aus %ProgramFiles% - nicht fest auf C:.
    Liegt das System anders, scheiterte sonst schon das Anlegen (N5,
    Durchsicht 2026-12-02). Als Windows-Pfad gebaut, auch beim Testen
    unter Linux.
    """
    return ntpath.join(os.environ.get("ProgramFiles") or r"C:\Program Files",
                       "CO37", "installation")

AUFGABE_INSTALL = "CO37Installation"
# Laeuft die Aufgabe laenger, haengt msiexec: sie wird beendet, der Auftrag
# scheitert. Gemessen dauert eine Reparatur unter einer Minute; die Frist
# liegt unter JOB_MAX_RUNTIME (30 min) des Servers.
INSTALL_FRIST = 20 * 60
# Neustartmarke nach 3010 bei unlesbarer Startzeit: nach 7 Tagen verfallen.
NEUSTARTMARKE_FRIST = 7 * 86400
def msiexec_programm() -> str:
    """
    msiexec aus dem Systemverzeichnis, wie die uebrigen Werkzeuge (N5).
    Findet _sys32 die Datei nicht, liefert es den nackten Namen - die
    SYSTEM-Aufgabe loeste ihn dann ueber PATH auf. Auf Windows wird das
    abgelehnt (Review M2).
    """
    programm = _sys32("msiexec.exe")
    if IS_WINDOWS and not ntpath.isabs(programm):
        raise ValueError("msiexec.exe nicht im Systemverzeichnis gefunden")
    return programm
_SID_DARF_SCHREIBEN = {
    "S-1-5-18",                                                        # SYSTEM
    "S-1-5-32-544",                                                    # Administratoren
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
}
_SID_ERSTELLER = "S-1-3-0"   # ERSTELLER-BESITZER: wirkt als SYSTEM, das anlegt
# Schreibende Rechte, auch die generischen (GENERIC_WRITE, GENERIC_ALL).
_SCHREIBBITS = (0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000
                | 0x40000000 | 0x10000000)


def msiexec_befehl(art: str, version: str) -> str:
    """
    Die feste Befehlszeile fuer die einmalige Aufgabe. Nichts darin kommt
    aus Server- oder Auftragsdaten; die Version ist geprueft (x.y.z) und
    bildet nur den Dateinamen, weil Windows Installer im Wartungsmodus die
    Quelle unter dem urspruenglichen Paketnamen sucht (M3, Fehler 1316).

    Reparatur ueber /i mit REINSTALL=ALL, NIE ueber /fa: bei /f uebernimmt
    msiexec keine Eigenschaften, REBOOT=ReallySuppress kommt nicht an, und
    der Host startet neu - am 2026-11-28 auf dem Testhost passiert.
    """
    return f'"{msiexec_programm()}" {msiexec_argumente(art, version)}'


def msiexec_argumente(art: str, version: str) -> str:
    """Die Argumente zu msiexec_befehl(), fuer die Aktion der Aufgabe."""
    if not _IW_VERSION.fullmatch(version or ""):
        raise ValueError("Version hat nicht die Form x.y.z")
    ordner = install_ordner()
    paket = f'"{ntpath.join(ordner, f"co37-agent-{version}.msi")}"'
    protokoll = f'/L*v "{ntpath.join(ordner, "msiexec.log")}"'
    if art == "upgrade":
        return f'/i {paket} /qn REBOOT=ReallySuppress {protokoll}'
    if art == "reparatur":
        return (f'/i {paket} REINSTALL=ALL REINSTALLMODE=a '
                f'/qn REBOOT=ReallySuppress {protokoll}')
    raise ValueError(f"Unbekannte Art: {art}")


# PowerShell nimmt neben ' auch die typografischen Hochkommata als
# Begrenzer einer Zeichenkette (Review M1).
_PS_HOCHKOMMATA = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def powershell_text(wert: str) -> str:
    """Ein Wert als PowerShell-Zeichenkette in Hochkommata, jedes Hochkomma verdoppelt."""
    text = str(wert)
    for zeichen in _PS_HOCHKOMMATA:
        text = text.replace(zeichen, zeichen * 2)
    return "'" + text + "'"


def acl_auswerten(daten) -> tuple[bool, str]:
    """Besitzer und Zugriffsregeln (SIDs) eines Ordners bewerten."""
    try:
        besitzer = daten["o"]
        regeln = list(daten["r"])
    except (KeyError, TypeError):
        return False, "Rechte des Zielordners nicht lesbar"
    if besitzer not in _SID_DARF_SCHREIBEN:
        return False, f"Zielordner gehoert {besitzer}"
    for regel in regeln:
        try:
            sid, art, recht = regel["s"], int(regel["t"]), int(regel["f"])
        except (KeyError, TypeError, ValueError):
            return False, "Zugriffsregel nicht lesbar"
        if art != 0:
            continue            # Verweigern-Eintraege engen nur ein
        if sid in _SID_DARF_SCHREIBEN or sid == _SID_ERSTELLER:
            continue
        if (recht & 0xFFFFFFFF) & _SCHREIBBITS:
            return False, f"{sid} darf in den Zielordner schreiben"
    return True, ""


def ziel_sicher(pfad: Path) -> tuple[bool, str]:
    """
    Darf das MSI hier liegen? Keine Verknuepfung, Besitzer SYSTEM,
    Administratoren oder TrustedInstaller, und niemand sonst mit
    Schreibrecht. Gelesen ueber SIDs, nicht Namen - die sind lokalisiert.
    """
    pfad = Path(pfad)
    if pfad.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(str(pfad)):
        return False, "Zielordner ist eine Verknuepfung"
    if not pfad.is_dir():
        return False, "Zielordner fehlt"
    literal = str(pfad).replace("'", "''")
    skript = (f"$a = Get-Acl -LiteralPath '{literal}'\n"
              "$sid = [System.Security.Principal.SecurityIdentifier]\n"
              "$r = @($a.GetAccessRules($true, $true, $sid) | ForEach-Object "
              "{ @{ s = $_.IdentityReference.Value; t = [int]$_.AccessControlType; "
              "f = [int]$_.FileSystemRights } })\n"
              "@{ o = $a.GetOwner($sid).Value; r = $r } | ConvertTo-Json -Compress -Depth 4\n")
    code, out = powershell(skript, timeout=60)
    zeile = next((z for z in reversed(out.splitlines()) if z.strip().startswith("{")), "")
    if code != 0 or not zeile:
        return False, "Rechte des Zielordners nicht lesbar"
    try:
        return acl_auswerten(json.loads(zeile))
    except ValueError:
        return False, "Rechte des Zielordners nicht lesbar"


def _schreibe_ersetzend(ziel: Path, daten: bytes):
    tmp = ziel.with_name(ziel.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with open(tmp, "xb") as fh:
        fh.write(daten)
    os.replace(tmp, ziel)


def installation_starten(job_id: int, art: str, msi: bytes, erklaerung: dict,
                         ziel: Optional[Path] = None) -> None:
    """
    Legt das gepruefte MSI ab, schreibt die Markierung und startet die
    einmalige SYSTEM-Aufgabe. Danach muss sich der Agent SOFORT beenden:
    der Restart Manager kann ihn als SYSTEM nicht beenden (M3, Fehler
    351), und seine Dateien waeren sonst bis zum Neustart in Benutzung.
    Wirft ValueError, ohne etwas zurueckzulassen, wenn ein Schritt scheitert.
    """
    version = erklaerung["version"]
    argumente = msiexec_argumente(art, version)
    # Vor dem ersten Schreiben: scheitert es hier, bleibt nichts zurueck.
    programm = msiexec_programm()
    ziel = Path(ziel) if ziel else Path(install_ordner())
    if not ziel.is_symlink():
        ziel.mkdir(exist_ok=True)
    ok, grund = ziel_sicher(ziel)
    if not ok:
        raise ValueError(grund)
    name = f"co37-agent-{version}.msi"
    for alt in ziel.glob("co37-agent-*.msi"):
        if alt.name != name:
            # Ein gesperrtes Altpaket (Virenscanner, Installer-Dienst) stoert
            # msiexec nicht - es hat einen anderen Namen. Es darf die neue
            # Installation nicht aufhalten (Review I1). Ein gesperrtes Paket
            # GLEICHEN Namens laesst dagegen das Ersetzen unten scheitern,
            # und der Auftrag bricht zu Recht ab.
            try:
                alt.unlink()
            except OSError as exc:
                log(f"{alt.name} nicht entfernt: {exc}", err=True)
    _schreibe_ersetzend(ziel / name, msi)
    _schreibe_ersetzend(ziel / "auftrag.json", json.dumps({
        "job_id": int(job_id), "art": art, "version": version,
        "python": erklaerung["python"], "pakete": erklaerung["pakete"],
        "angelegt": time.time(), "boot": boot_time()}).encode("utf-8"))
    (ziel / "msiexec.log").unlink(missing_ok=True)
    # Register-ScheduledTask statt schtasks (N1, Durchsicht 2026-12-02):
    # schtasks setzt "nur bei Netzbetrieb starten" und "bei Akku beenden",
    # ohne Schalter dagegen - auf dem Testhost gemessen. Ein Laptop auf
    # Akku haette nie installiert, und ein gezogener Stecker haette msiexec
    # mittendrin beendet. Alles im Skript ist fest oder ueber
    # powershell_text() gequotet; Programm und Argumente haengen nur an
    # der geprueften Version.
    skript = (
        f"$a = New-ScheduledTaskAction -Execute {powershell_text(programm)} "
        f"-Argument {powershell_text(argumente)}\n"
        "$p = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount "
        "-RunLevel Highest\n"
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries\n"
        f"Register-ScheduledTask -TaskName '{AUFGABE_INSTALL}' -TaskPath '\\' "
        "-Action $a -Principal $p -Settings $s -Force -ErrorAction Stop | Out-Null\n"
        f"Start-ScheduledTask -TaskName '{AUFGABE_INSTALL}' -TaskPath '\\' "
        "-ErrorAction Stop\n"
        "'CO37-AUFGABE-OK'\n")
    code, out = powershell(skript, timeout=60)
    if code != 0 or "CO37-AUFGABE-OK" not in out:
        _install_aufraeumen(ziel)
        raise ValueError(f"Aufgabe nicht angelegt oder gestartet: {out.strip()[-200:]}")


def _install_aufraeumen(ziel: Path, aufgabe: bool = True):
    """
    Aufgabe und Dateien einer Installation entfernen.

    Die Markierung zuerst: sie entscheidet beim naechsten Start, ob noch
    ein Abschluss aussteht. Ein gesperrtes MSI (Virenscanner, der
    Installer-Dienst haelt es noch) darf weder den Bericht verhindern noch
    die Markierung liegen lassen (N2, Durchsicht 2026-12-02) - es bleibt
    liegen und wird beim naechsten Start ersetzt.
    """
    if aufgabe:
        run([_sys32("schtasks.exe"), "/Delete", "/TN", AUFGABE_INSTALL, "/F"], timeout=60)
    for pfad in [ziel / "auftrag.json"] + list(ziel.glob("co37-agent-*.msi")):
        try:
            pfad.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(f"{pfad.name} nicht entfernt: {exc}", err=True)


def aufgabe_zustand() -> tuple[str, Optional[int]]:
    """
    (Zustand, LastTaskResult) der einmaligen Aufgabe im Wurzelordner.
      ("fehlt", None)      die Aufgabe gibt es ausdruecklich nicht;
      ("unbekannt", None)  Abfrage gescheitert - dann geschieht NICHTS,
                           ein Lesefehler darf keinen Auftrag scheitern lassen;
      ("fremd", e)         gleichnamige Aufgabe, die nicht als SYSTEM laeuft.
    """
    skript = ("$t = Get-ScheduledTask -TaskPath '\\' "
              f"-TaskName '{AUFGABE_INSTALL}' -ErrorAction SilentlyContinue\n"
              "if (-not $t) { '{\"z\":\"fehlt\"}' } else {\n"
              "  $i = $t | Get-ScheduledTaskInfo\n"
              "  $u = [string]$t.Principal.UserId\n"
              "  try { $s = (New-Object System.Security.Principal.NTAccount($u))"
              ".Translate([System.Security.Principal.SecurityIdentifier]).Value }"
              " catch { $s = $u }\n"
              "  @{ z = [string]$t.State; e = [long]$i.LastTaskResult; s = $s }"
              " | ConvertTo-Json -Compress }\n")
    code, out = powershell(skript, timeout=60)
    zeile = next((z for z in reversed(out.splitlines()) if z.strip().startswith("{")), "")
    if code != 0 or not zeile:
        return "unbekannt", None
    try:
        daten = json.loads(zeile)
        zustand = str(daten["z"])
        if zustand == "fehlt":
            return "fehlt", None
        ergebnis = int(daten["e"])
    except (ValueError, TypeError, KeyError):
        return "unbekannt", None
    if daten.get("s") != "S-1-5-18":
        return "fremd", ergebnis
    return zustand, ergebnis


def _protokoll_ende(pfad: Path, zeichen: int = 1500) -> str:
    try:
        roh = pfad.read_bytes()
    except OSError:
        return ""
    text = roh.decode("utf-16", "replace") if roh[:2] in (b"\xff\xfe", b"\xfe\xff") \
        else roh.decode("utf-8", "replace")
    return text[-zeichen:]


def installation_abschliessen(ziel: Optional[Path] = None) -> Optional[dict]:
    """
    Beim Start: gibt es eine Markierung, wird der Auftrag abgeschlossen -
    vom NEUEN Agenten nach msiexec, oder vom alten, wenn er im
    Fuenfminutentakt zurueckkommt, weil msiexec gescheitert ist.

    Ergebnis aus LastTaskResult der Aufgabe (M3):
      0     Stand gegen die Markierung pruefen, done oder failed;
      3010  done, "Neustart ausstehend": Dateien in Benutzung werden erst
            beim Neustart ersetzt, eine Pruefung jetzt waere falsch
            negativ. Bis dahin meldet der Host einen starken Neustartgrund;
      sonst failed mit dem Wert und dem Ende des msiexec-Protokolls.
    Laeuft die Aufgabe noch, beendet sich der Agent (sys.exit); nach
    INSTALL_FRIST wird sie beendet und der Auftrag scheitert. Ist der
    Zustand nicht lesbar, geschieht nichts.
    """
    ziel = Path(ziel) if ziel else Path(install_ordner())
    marke = ziel / "auftrag.json"
    if marke.is_symlink() or not marke.is_file():
        return None
    zustand, ergebnis = aufgabe_zustand()
    if zustand == "unbekannt":
        log("Zustand der Aufgabe CO37Installation nicht lesbar - "
            "Abschluss beim naechsten Start.", err=True)
        return None
    try:
        auftrag = json.loads(marke.read_text(encoding="utf-8"))
        job_id = int(auftrag["job_id"])
    except (ValueError, KeyError, TypeError, OSError):
        log("Markierung einer Installation unlesbar - verworfen.", err=True)
        _install_aufraeumen(ziel, aufgabe=zustand not in ("fremd", "Running"))
        return None
    if zustand == "Running":
        try:
            alter = time.time() - float(auftrag.get("angelegt", 0))
        except (TypeError, ValueError):
            alter = INSTALL_FRIST
        if alter < INSTALL_FRIST:
            # msiexec ersetzt gerade die Dateien dieses Agenten. Weiterlaufen
            # hielte sie offen (M3) - beenden, der Dienst startet neu.
            log("Installation laeuft noch - Agent beendet sich.")
            sys.exit(0)
        run([_sys32("schtasks.exe"), "/End", "/TN", AUFGABE_INSTALL], timeout=60)
    ende = _protokoll_ende(ziel / "msiexec.log")
    status, fehler, ergebnis_daten, neustart = "failed", None, {}, False
    try:
        damals = float(auftrag.get("boot") or 0)
    except (TypeError, ValueError):
        damals = 0.0
    jetzt = boot_time()
    neu_gestartet = bool(jetzt and damals and abs(jetzt - damals) > 120)
    if zustand == "Running":
        fehler = (f"Die Installation lief laenger als {INSTALL_FRIST // 60} Minuten "
                  f"und wurde beendet. Ende des Protokolls:\n{ende}")
    elif zustand == "fremd":
        fehler = ("Eine Aufgabe CO37Installation laeuft nicht als SYSTEM - "
                  "sie wurde nicht ausgefuehrt und bleibt unangetastet.")
    elif zustand == "fehlt":
        fehler = "Die Aufgabe CO37Installation fehlt."
    elif ergebnis == 3010 and not neu_gestartet:
        status, neustart = "done", True
        ergebnis_daten = {"art": auftrag.get("art"), "version": auftrag.get("version"),
                          "hinweis": "Neustart ausstehend"}
        try:
            _schreibe_ersetzend(ziel / "neustart-ausstehend.json",
                                json.dumps({"boot": boot_time()}).encode("utf-8"))
        except OSError as exc:
            # Ohne Marke fehlt nur der Neustartgrund co37_install; der
            # Bericht selbst ist richtig und geht raus.
            log(f"Neustartmarke nicht geschrieben: {exc}", err=True)
    elif ergebnis in (0, 3010):
        # 3010 nach einem Neustart: die Dateien sind ersetzt, der Stand
        # ist pruefbar, eine Neustartmarke waere falsch.
        stand = bundled_stand() or {}
        laufzeit = laufzeit_pruefen() or {}
        fassungen = installierte_msi_fassungen()
        if fassungen is not None and fassungen != [auftrag.get("version")]:
            # Registry lesbar, aber nicht genau ein Produkt in der Fassung
            # des Auftrags: alte Fassung geblieben oder zwei Produkte (K1).
            fehler = (f"Registry meldet {', '.join(fassungen) or 'kein Produkt'} "
                      f"statt {auftrag.get('version')}. Ende des Protokolls:\n{ende}")
        elif (stand.get("python") == auftrag.get("python")
                and stand.get("packages") == auftrag.get("pakete")
                and laufzeit.get("zustand") == "ok"):
            status = "done"
            ergebnis_daten = {"art": auftrag.get("art"), "version": auftrag.get("version")}
        else:
            fehler = (f"Stand nach der Installation weicht ab (Python "
                      f"{stand.get('python')}, Laufzeit {laufzeit.get('zustand')}). "
                      f"Ende des Protokolls:\n{ende}")
    else:
        fehler = f"msiexec endete mit {ergebnis}. Ende des Protokolls:\n{ende}"
    _install_aufraeumen(ziel, aufgabe=zustand != "fremd")
    return {"job_id": job_id, "report_id": uuid.uuid4().hex, "state": status,
            "log": "", "error": fehler, "result": ergebnis_daten,
            "reboot_required": neustart}


def install_neustart_grund(ziel: Optional[Path] = None) -> Optional[str]:
    """
    "co37_install", solange ein install mit 3010 auf den Neustart wartet.
    Die Marke traegt den Systemstart, bei dem sie entstand; nach einem
    Neustart wird sie entfernt. Ist eine der Startzeiten unbekannt, verfaellt
    sie nach NEUSTARTMARKE_FRIST ueber ihre Aenderungszeit (K2) - sonst
    bliebe der Grund bei einer dauerhaft unlesbaren Startzeit fuer immer.
    """
    ziel = Path(ziel) if ziel else Path(install_ordner())
    marke = ziel / "neustart-ausstehend.json"
    if marke.is_symlink() or not marke.is_file():
        return None
    try:
        damals = float(json.loads(marke.read_text(encoding="utf-8"))["boot"])
    except (ValueError, KeyError, TypeError, OSError):
        damals = 0.0
    jetzt = boot_time()
    if jetzt and damals and abs(jetzt - damals) > 120:
        marke.unlink(missing_ok=True)
        return None
    if not (jetzt and damals):
        try:
            alt = time.time() - marke.stat().st_mtime > NEUSTARTMARKE_FRIST
        except OSError:
            alt = False
        if alt:
            marke.unlink(missing_ok=True)
            return None
    return "co37_install"

def self_update() -> tuple[bool, str, bool]:
    """
    Holt den aktuellen Agent-Code und ersetzt die eigene Datei.

    Rueckgabe: (erfolgreich, Meldung, Neustart noetig)

    Hat sich ausser der Versionsnummer nichts geaendert, wird die Datei zwar
    geschrieben, aber NICHT neu gestartet. Sonst loeste jedes Systemupdate auf
    jedem Host einen Dienstneustart aus, obwohl sich am Agent nichts getan hat.
    """
    res = api("GET", "/api/v1/agent/code", timeout=120)
    new_version = res.get("version", "?")
    code = res.get("code", "")
    expected = res.get("sha256", "")

    if not code:
        return False, "Leere Antwort vom Server", False

    # Vor allem anderen: stammt dieser Code vom Herausgeber? Alles, was
    # danach kommt - Syntaxpruefung, Vergleich mit der eigenen Datei -
    # setzt voraus, dass ueberhaupt der richtige Code vorliegt.
    echt, grund = pruefe_code_signatur(code, res.get("signature", ""))
    if not echt:
        return False, grund, False

    # Genau die Fassung, die hier zuletzt zurueckgenommen wurde, nicht
    # erneut einspielen. Sonst holt der naechste Auftrag sie sofort wieder
    # und der Host pendelt zwischen kaputt und zurueckgerollt. Der
    # Vergleich ist exakt: eine neuere Fassung wird normal angenommen.
    blocked = rejected_version()
    if blocked and blocked == new_version:
        return False, (
            f"Version {new_version} wurde auf diesem Host bereits "
            f"zurueckgerollt und wird nicht erneut eingespielt. Eine neuere "
            f"Fassung veroeffentlichen, oder auf dem Host "
            f"{REJECTED_MARKER.name} entfernen."
        ), False

    actual = hashlib.sha256(code.encode("utf-8")).hexdigest()
    if expected and actual != expected:
        return False, "Pruefsumme stimmt nicht - Aktualisierung abgebrochen", False

    own = Path(__file__).resolve()
    try:
        current = own.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"Eigene Datei nicht lesbar: {exc}", False

    if current == code:
        return True, f"Bereits auf Version {new_version}", False

    # Syntaxpruefung, damit sich der Agent nicht selbst lahmlegt
    try:
        compile(code, "agent.py", "exec")
    except SyntaxError as exc:
        return False, f"Neuer Code ist fehlerhaft: {exc}", False

    only_version = _strip_version(current) == _strip_version(code)
    old_version = own_version()

    try:
        shutil.copy2(own, own.with_suffix(".py.bak"))
        tmp = own.with_suffix(".py.new")
        tmp.write_text(code, encoding="utf-8")
        tmp.replace(own)
    except OSError as exc:
        return False, f"Datei konnte nicht ersetzt werden: {exc}", False

    # Eine andere Fassung ist durchgelaufen - die alte Sperre ist damit
    # gegenstandslos.
    REJECTED_MARKER.unlink(missing_ok=True)

    if only_version:
        return (True,
                f"Auf {new_version} gehoben. Am Agent-Code hat sich nichts "
                f"geaendert, daher kein Neustart.",
                False)

    return (True,
            f"Aktualisiert von {old_version} auf {new_version}. "
            f"Der Agent-Code hat sich geaendert, Neustart folgt.",
            True)


def claim_single_instance() -> bool:
    """
    Stellt sicher, dass nur ein Agent laeuft.

    Notwendig, weil die geplante Aufgabe unter Windows alle paar Minuten
    ausgeloest wird. Das ist die Absicherung dafuer, dass der Agent nach
    einem misslungenen Selbstneustart ueberhaupt wiederkommt - ohne sie
    bliebe er bis zum naechsten Systemstart tot. Ob der Aufgabenplaner
    zusaetzliche Starts von sich aus unterdrueckt, haengt von der
    Mehrfachinstanz-Richtlinie ab; darauf wird sich hier nicht verlassen.

    Die Sperre wird beim Beenden des Prozesses vom Betriebssystem
    freigegeben, ueberlebt also auch einen Absturz.
    """
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        ERROR_ALREADY_EXISTS = 183
        handle = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Global\\CO37Agent")
        if not handle:
            return True   # Sperre nicht moeglich - lieber laufen als gar nicht
        if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            return False
        # Handle absichtlich offen halten, sonst faellt die Sperre sofort weg
        globals()["_INSTANCE_MUTEX"] = handle
        return True
    except Exception:  # noqa: BLE001
        return True


def main():
    if not claim_single_instance():
        log("Es laeuft bereits ein Agent. Dieser Start wird beendet.")
        return
    interval = 60
    letzter_neustart_grund = None
    recover_failed_update()
    log(f"CO-37 Agent {own_version()} - Server {SERVER}")

    # Bei jedem Start, nicht nur beim Schreiben: eine Konfiguration aus
    # einer aelteren Fassung, aus einer Sicherung oder von Hand angelegt
    # kommt sonst nie in Ordnung. Kostet einen Aufruf alle paar Minuten.
    sichere_rechte(CFG_PATH)

    # Solange kein eigenes Token vorliegt, Erstanmeldung versuchen
    while not TOKEN:
        if enroll():
            break
        log("Neuer Versuch in 60 Sekunden", err=True)
        time.sleep(60)

    # Eine Installation, die vor diesem Start lief, abschliessen - vor dem
    # ersten Heartbeat, damit der gemeldete Stand und der Auftrag passen.
    if IS_WINDOWS:
        try:
            bericht = installation_abschliessen()
            if bericht:
                bericht_abliefern(bericht)
        except Exception as exc:  # noqa: BLE001
            log(f"Abschluss einer Installation fehlgeschlagen: {exc}", err=True)

    announced = False
    version_notice_shown = False
    unauthorized = 0
    http_fails = 0

    while True:
        try:
            payload = {
                "hostname": socket.gethostname(),
                "os_type": "windows" if IS_WINDOWS else "linux",
                "os_version": platform.platform(),
                "ip_address": local_ip(),
                "agent_version": own_version(),
                "kernel_aufraeumen_moeglich": kernel_faehigkeit_gemerkt(),
                "reboot_required": bool(
                    set(_hb_reasons := reboot_reasons()) - WEAK_REBOOT_REASONS),
                "reboot_reasons": _hb_reasons,
                "boot_time": boot_time(),
                "reboot_pending": REBOOT_PENDING,
            }
            # Nur mitsenden, wenn es etwas zu melden gibt. Ein leeres
            # Feld waere fuer den Server nicht von "alter Agent, meldet
            # noch nichts" zu unterscheiden, und der Unterschied
            # entscheidet, ob ein Host als unbekannt oder als abweichend
            # gilt.
            stand = stand_melden()
            if stand:
                # Der Rueckfall greift erst beim Senden, diese Nutzlast ist
                # also schon unterwegs, wenn er zuschlaegt. Vermerkt wird er
                # beim naechsten Heartbeat - und bis dahin steht die Ursache
                # im lokalen Protokoll.
                if RUECKFALL_AKTIV and isinstance(stand.get("laufzeit"), dict):
                    stand["laufzeit"]["rueckfall"] = True
                payload["bundled"] = stand
            resp = api("POST", "/api/v1/agent/heartbeat", payload, timeout=60)
            interval = resp.get("poll_interval", interval)

            server_agent = resp.get("agent_version")
            if (server_agent and server_agent not in ("unbekannt", AGENT_VERSION)
                    and not version_notice_shown):
                log(f"Hinweis: Server liefert Agent {server_agent}, "
                      f"lokal laeuft {AGENT_VERSION}. "
                      f"Aktualisierung im Dashboard ausloesbar.")
                version_notice_shown = True

            state = resp.get("approval_state")
            if state and state != "approved":
                if not announced:
                    log(f"Host ist noch nicht freigegeben (Zustand: {state}). "
                          f"Es werden keine Auftraege ausgefuehrt.")
                    announced = True
                time.sleep(interval)
                continue
            announced = False

            unauthorized = 0
            http_fails = 0
            clear_update_marker()   # Aktualisierung hat sich zurueckgemeldet

            # Der Server redet wieder - also zuerst nachreichen, was beim
            # letzten Mal nicht ankam, und erst danach neue Auftraege
            # annehmen. Sonst stuende ein erledigter Auftrag noch auf
            # "laeuft", waehrend der naechste schon beginnt.
            nachgereicht = pending_senden()
            if nachgereicht:
                log(f"{nachgereicht} gepufferte Rueckmeldung(en) "
                    f"nachgereicht")

            # Nach angestossenem Neustart nur noch melden, nicht arbeiten.
            # Der Auftrag bleibt beim Backend liegen und wird nach dem
            # Start erneut ausgeliefert.
            if REBOOT_PENDING:
                if resp.get("jobs"):
                    log(f"{len(resp['jobs'])} Auftrag/Auftraege zurueckgestellt: "
                          f"Neustart steht unmittelbar bevor")
                time.sleep(interval)
                continue

            for job in resp.get("jobs", []):
                log(f"Job {job['id']} ({job['type']}) wird ausgefuehrt")
                handle_job(job)

            # Hat sich die mitgelieferte Laufzeit unter diesem Prozess
            # geaendert? Dann beenden, damit der naechste sie wirklich
            # benutzt - ein laufender Python-Prozess kann seine eigene
            # Interpreter-DLL nicht tauschen. Die sechs Sicherungen
            # stehen in neustart_faellig(), das Handeln in
            # neustart_ausfuehren() - hier wird nur beides verbunden.
            beenden, neustart_grund = neustart_faellig(
                stand, resp, versuchtes_ziel())
            if neustart_grund != letzter_neustart_grund:
                letzter_neustart_grund = neustart_grund
                if neustart_grund not in ("gleich", "warten"):
                    log("Die mitgelieferte Laufzeit wurde ausgetauscht. "
                        + ("Neustart des Agents." if neustart_grund == "ok"
                           else f"Kein Neustart: {neustart_grund}."),
                        err=(neustart_grund != "ok"))
            if beenden and neustart_ausfuehren(stand):
                return

        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0

            # 401 zaehlt nicht: das heisst, der Host wurde entfernt oder die
            # Datenbank ersetzt - kein Grund, den Agent-Code zu verdaechtigen.
            # Dafuer gibt es weiter unten die Neuanmeldung.
            marker = update_marker_info() if code != 401 else None
            if marker is not None:
                http_fails += 1
                since = time.time() - float(marker.get("at") or 0)
                log(f"Heartbeat vom Server mit {code} abgelehnt "
                    f"({http_fails}. Mal seit der Aktualisierung).", err=True)
                if (http_fails >= MAX_HTTP_FAILS_BEFORE_ROLLBACK
                        and since >= MIN_SECONDS_BEFORE_HTTP_ROLLBACK):
                    roll_back_update(
                        f"{http_fails} mal mit HTTP {code} abgelehnt, ohne "
                        f"dass der Agent je durchkam", marker)

            if code == 401:
                # Das Backend kennt unser Token nicht mehr - etwa weil der
                # Host entfernt oder die Datenbank ersetzt wurde. Ein 401 ist
                # eindeutig, daher nur ein zweiter Versuch nach kurzer Pause,
                # um einen Neustart des Backends auszuschliessen.
                unauthorized += 1
                if unauthorized >= 2:
                    log("Token wird vom Server abgelehnt. Melde neu an.", err=True)
                    clear_token()
                    unauthorized = 0
                    announced = False
                    if not enroll():
                        time.sleep(60)
                    continue
                log("Nicht autorisiert - pruefe erneut in 15 Sekunden", err=True)
                time.sleep(15)
                continue

            elif code == 409:
                # Hostname bereits vergeben, aber unser Token passt nicht.
                # Ohne Eingriff im Dashboard nicht loesbar.
                log("Hostname ist im Dashboard mit einem anderen Token "
                      "belegt. Host dort entfernen, damit sich der Agent "
                      "neu anmelden kann.", err=True)
                time.sleep(300)
                continue

            elif code in (500, 502, 503, 504):
                log(f"Server meldet {code} - vermutlich Wartung oder ein "
                      f"Fehler auf dem Server. Neuer Versuch spaeter.", err=True)
            else:
                log(f"Verbindungsfehler: {exc}", err=True)

        except requests.RequestException as exc:
            log(f"Verbindungsfehler: {exc}", err=True)
        except Exception as exc:  # noqa: BLE001
            log(f"Fehler: {exc}", err=True)

        time.sleep(interval)


if __name__ == "__main__":
    main()
