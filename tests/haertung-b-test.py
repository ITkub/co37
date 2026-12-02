"""
CO-37 - Release B, Paket 2: Restpunkte der Sicherheitspruefung.

- Checkmk-Filter: der Hostname geht per json.dumps in die Abfrage, ein
  Anfuehrungszeichen im Namen bleibt Teil des Werts.
- Auftragsprotokolle: die 30-Tage-Aufbewahrung greift auch im Betrieb,
  nicht nur beim Start.

Braucht kein Backend und kein Netz.

    python3 tests/haertung-b-test.py
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["CO37_DB"] = f"sqlite:///{TMP}/haertung.db"
os.environ["CO37_DATA"] = str(TMP)
os.environ["CO37_SECRET_KEY"] = "test"

WURZEL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WURZEL / "backend"))
import checkmk  # noqa: E402
import joblog  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from utctime import utcnow  # noqa: E402

main.SQLModel.metadata.create_all(main.engine)

fails = 0


def check(label, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print(f"{'ok    ' if ok else 'FEHLER'} {label}{'  -> ' + str(extra) if extra else ''}")


# ------------------------------------------------------------ Checkmk-Filter
print("--- Checkmk: Hostname im Filter ---")
client = checkmk.CheckmkClient("https://cmk.example", "s", "u", "geheim")
gesehen = {}


async def ersatz(method, path, **kw):
    gesehen.update(kw.get("params") or {})
    return {"value": []}


client._request = ersatz
name = 'a"b\\c'
asyncio.run(client.get_host_state(name))
try:
    filt = json.loads(gesehen.get("query", ""))
except ValueError as exc:
    filt = f"kein JSON: {exc}"
check("Filter ist gueltiges JSON mit genau diesem Namen",
      filt == {"op": "=", "left": "name", "right": name}, filt)


# ------------------------------------------- Checkmk: Downtime aufheben
# Gemessen am 2026-12-02 gegen Checkmk 2.3.0p52 und 2.4.0p25: das Loeschen
# einer Downtime ueber by_id verlangt site_id. Ohne antwortet Checkmk 400,
# und CO-37 schluckte den Fehler - Downtimes liefen nur noch aus.
print("--- Checkmk: Downtime aufheben ---")
dt_client = checkmk.CheckmkClient("https://cmk.example", "meinsite", "u", "geheim")
dt_koerper = []
dt_scheitert = {"an": False}


async def dt_ersatz(method, path, **kw):
    if path.startswith("/domain-types/downtime/collections/all"):
        return {"value": [{"id": "7", "extensions": {"host_name": "web1", "comment": "CO-37: Patch"}},
                          {"id": "8", "extensions": {"host_name": "web1", "comment": "fremd"}}]}
    if path == "/domain-types/downtime/actions/delete/invoke":
        dt_koerper.append(dict(kw.get("json") or {}))
        if dt_scheitert["an"]:
            raise checkmk.CheckmkError("Checkmk 400 (Test)")
        return None
    return {}


dt_client._request = dt_ersatz
weg = asyncio.run(dt_client.remove_downtime("web1"))
check("Loeschen schickt site_id der Anbindung mit",
      dt_koerper == [{"delete_type": "by_id", "downtime_id": "7", "site_id": "meinsite"}],
      dt_koerper)
check("nur die CO-37-Downtime wird geloescht, Zaehler 1", weg == 1, weg)
# Verteiltes Monitoring: steht die Downtime auf einer anderen Site, gilt
# deren site_id (Gesamtpruefung, Befund 6).
_echt_dt = dt_ersatz


async def dt_ersatz_remote(method, path, **kw):
    if path.startswith("/domain-types/downtime/collections/all"):
        return {"value": [{"id": "9", "extensions": {"host_name": "web1", "comment": "CO-37",
                                                     "site_id": "remote1"}}]}
    return await _echt_dt(method, path, **kw)


dt_koerper.clear()
dt_client._request = dt_ersatz_remote
asyncio.run(dt_client.remove_downtime("web1"))
check("Downtime auf anderer Site: deren site_id wird geschickt",
      dt_koerper and dt_koerper[0].get("site_id") == "remote1", dt_koerper)
dt_client._request = dt_ersatz
dt_koerper.clear()
dt_scheitert["an"] = True
erg = asyncio.run(dt_client.remove_downtime_multi(["web1"]))
check("scheiternes Loeschen erscheint unter failed, nicht als Erfolg",
      "web1" in erg["failed"] and "web1" not in erg["removed"], erg)


# Das Auftragsprotokoll sagt nur "aufgehoben", wenn es stimmt.
print("--- Checkmk: Protokollzeile nach dem Aufheben ---")


class _FakeCmk:
    def __init__(self, ergebnis):
        self.ergebnis = ergebnis

    async def remove_downtime_multi(self, names):
        return self.ergebnis


def _dt_auftrag(ergebnis):
    token = "agenttoken-" + os.urandom(8).hex()
    with main.Session(main.engine) as s:
        h = models.Host(hostname=f"DT-{os.urandom(3).hex()}", os_type=models.OSType.linux,
                        approval_state=models.ApprovalState.approved,
                        agent_token_hash=main.hash_token(token), reboot_required=False)
        s.add(h)
        s.commit()
        s.refresh(h)
        j = models.Job(host_id=h.id, job_type=models.JobType.patch, params={},
                       state=models.JobState.running, started_at=utcnow(),
                       downtime_ref="web1")
        s.add(j)
        s.commit()
        s.refresh(j)
        jid = j.id
    echt = main.get_checkmk
    main.get_checkmk = lambda session: _FakeCmk(ergebnis)
    try:
        payload = main.AgentJobReport(job_id=jid, report_id=os.urandom(8).hex(),
                                      state=models.JobState.done, log="fertig",
                                      error=None, result={}, reboot_required=False)
        with main.Session(main.engine) as s:
            asyncio.run(main.agent_report(payload=payload, x_agent_token=token, session=s))
    finally:
        main.get_checkmk = echt
    with main.Session(main.engine) as s:
        return s.get(models.Job, jid).log or ""


_log = _dt_auftrag({"removed": {"web1": 1}, "failed": {}})
check("Aufheben gelungen: 'Downtime aufgehoben'",
      _log.rstrip().endswith("Downtime aufgehoben"), _log[-80:])
_log = _dt_auftrag({"removed": {}, "failed": {"web1": "400"}})
check("Aufheben gescheitert: 'Downtime nicht aufgehoben: web1'",
      "Downtime nicht aufgehoben: web1" in _log
      and not _log.rstrip().endswith("Downtime aufgehoben"), _log[-80:])


# ------------------------------------------------------ Auftragsprotokolle
print("--- Auftragsprotokolle: Bereinigung im Betrieb ---")


def altes_protokoll(job_id):
    pfad = joblog.LOG_DIR / f"{job_id}.log"
    joblog.LOG_DIR.mkdir(parents=True, exist_ok=True)
    pfad.write_text("alt\n")
    alt = time.time() - 40 * 86400
    os.utime(pfad, (alt, alt))
    return pfad


eins = altes_protokoll(1)
joblog._letzte_bereinigung = None
joblog.append(2, "x")
check("erstes Schreiben raeumt ein altes Protokoll ab", not eins.exists())
check("das geschriebene Protokoll ist da", (joblog.LOG_DIR / "2.log").exists())

drei = altes_protokoll(3)
joblog.append(2, "y")
check("innerhalb von 24 Stunden kein zweiter Lauf", drei.exists())

if isinstance(getattr(joblog, "_letzte_bereinigung", None), float):
    joblog._letzte_bereinigung -= joblog.PRUNE_INTERVAL + 1
    joblog.append(2, "z")
    check("nach 24 Stunden wird wieder bereinigt", not drei.exists())
else:
    check("joblog merkt sich den Zeitpunkt der letzten Bereinigung", False)


# ------------------------------------------------------ Installations-Token
print("--- Installations-Token: atomar zaehlen ---")
import threading  # noqa: E402
from datetime import timedelta  # noqa: E402


def token_anlegen(klartext, max_uses=3, ablauf=timedelta(hours=1), uses=0):
    with main.Session(main.engine) as s:
        s.add(models.InstallToken(token_hash=main.hash_token(klartext),
                                  expires_at=utcnow() + ablauf,
                                  max_uses=max_uses, uses=uses))
        s.commit()


def token_zeile(klartext):
    with main.Session(main.engine) as s:
        return s.exec(main.select(models.InstallToken).where(
            models.InstallToken.token_hash == main.hash_token(klartext))).first()


def abruf(klartext):
    with main.Session(main.engine) as s:
        return main.consume_install_token(klartext, s, None)


token_anlegen("gleichzeitig-01", max_uses=3)
ergebnisse = []
start = threading.Barrier(20)


def laeufer():
    start.wait()
    ergebnisse.append(abruf("gleichzeitig-01"))


faeden = [threading.Thread(target=laeufer) for _ in range(20)]
for f in faeden:
    f.start()
for f in faeden:
    f.join()
check("20 gleichzeitige Abrufe, max_uses=3: genau drei gelingen",
      ergebnisse.count(True) == 3, ergebnisse.count(True))
zeile = token_zeile("gleichzeitig-01")
check("Zaehler steht nie ueber max_uses", zeile is None or zeile.uses <= 3,
      None if zeile is None else zeile.uses)

token_anlegen("einzeln-01", max_uses=2)
check("gueltiger Abruf gelingt", abruf("einzeln-01") is True)
zeile = token_zeile("einzeln-01")
check("Abruf zaehlt hoch und vermerkt die Zeit",
      zeile is not None and zeile.uses == 1 and zeile.last_used_at is not None)

token_anlegen("abgelaufen-01", ablauf=timedelta(hours=-1))
check("abgelaufenes Token wird abgelehnt", abruf("abgelaufen-01") is False)
check("und geloescht", token_zeile("abgelaufen-01") is None)

token_anlegen("verbraucht-01", max_uses=1, uses=1)
check("aufgebrauchtes Token wird abgelehnt und geloescht",
      abruf("verbraucht-01") is False and token_zeile("verbraucht-01") is None)
from sqlalchemy import event  # noqa: E402
SCHREIBEN = []


def mitschneiden(conn, cursor, statement, *a):
    if statement.lstrip().upper().startswith(("UPDATE", "DELETE", "INSERT")):
        SCHREIBEN.append(statement.split()[0])


event.listen(main.engine, "before_cursor_execute", mitschneiden)
try:
    check("unbekanntes Token: False", abruf("gibt-es-nicht") is False)
finally:
    event.remove(main.engine, "before_cursor_execute", mitschneiden)
# Die Route ist offen. Unsinn-Tokens duerfen keine Schreiblast erzeugen.
check("unbekanntes Token schreibt nichts in die Datenbank", SCHREIBEN == [], SCHREIBEN)
check("leeres Token: False", abruf("") is False)


# ------------------------------------------------------------- apt purge
print("--- deb: purge laesst backend.env stehen ---")
import subprocess  # noqa: E402
sys.path.insert(0, str(WURZEL / "packaging"))
import build_deb  # noqa: E402


def postrm(ordner, aufruf):
    skript = build_deb.POSTRM.replace("/etc/co37", str(ordner))
    return subprocess.run(["sh", "-c", skript, "postrm", aufruf],
                          capture_output=True, text=True)


geteilt = TMP / "etc-geteilt"
geteilt.mkdir()
(geteilt / "agent.conf").write_text("token=x\n")
(geteilt / "backend.env").write_text("CO37_SECRET_KEY=x\n")
r = postrm(geteilt, "purge")
check("purge laeuft durch", r.returncode == 0, r.stderr)
check("purge loescht agent.conf", not (geteilt / "agent.conf").exists())
check("purge laesst backend.env stehen", (geteilt / "backend.env").exists())

allein = TMP / "etc-allein"
allein.mkdir()
(allein / "agent.conf").write_text("token=x\n")
r = postrm(allein, "purge")
check("nur Agent: Ordner ist danach weg", r.returncode == 0 and not allein.exists(),
      r.stderr)

bleibt = TMP / "etc-remove"
bleibt.mkdir()
(bleibt / "agent.conf").write_text("token=x\n")
r = postrm(bleibt, "remove")
check("remove loescht nichts", r.returncode == 0 and (bleibt / "agent.conf").exists())


# ------------------------------------------------- Klartext in Geheimfeldern
print("--- Verschluesselte Felder: kein Klartext ---")
import crypto  # noqa: E402

check("decrypt liest keinen Klartext", crypto.decrypt("klartext") == "")
check("decrypt liest Verschluesseltes", crypto.decrypt(crypto.encrypt("x")) == "x")

ALT_CMK = "altgeheim-cmk"
ALT_TOTP = "JBSWY3DPEHPK3PXP"
with main.Session(main.engine) as s:
    s.add(models.Setting(key="cmk_secret", value=ALT_CMK))
    s.add(models.User(username="alt-mfa", password_hash="x", totp_secret=ALT_TOTP))
    s.commit()


def umstellen():
    if not hasattr(main, "klartext_verschluesseln"):
        return None
    with main.Session(main.engine) as s:
        n = main.klartext_verschluesseln(s)
        s.commit()
        return n


def werte():
    with main.Session(main.engine) as s:
        cmk = s.get(models.Setting, "cmk_secret").value
        totp = s.exec(main.select(models.User).where(
            models.User.username == "alt-mfa")).first().totp_secret
        eintraege = s.exec(main.select(models.AuditEntry).where(
            models.AuditEntry.action == "crypto.klartext_verschluesselt")).all()
        return cmk, totp, [(e.actor, e.detail or "") for e in eintraege]


# Ohne Schluessel: nichts anfassen
schluessel = os.environ.pop("CO37_SECRET_KEY")
try:
    n = umstellen()
finally:
    os.environ["CO37_SECRET_KEY"] = schluessel
cmk, totp, eintraege = werte()
check("ohne Schluessel: nichts umgestellt, Werte unveraendert",
      n == 0 and cmk == ALT_CMK and totp == ALT_TOTP, n)

n = umstellen()
cmk, totp, eintraege = werte()
check("mit Schluessel: zwei Werte umgestellt", n == 2, n)
check("beide tragen jetzt das Praefix",
      cmk.startswith("enc:v1:") and totp.startswith("enc:v1:"))
check("und entschluesseln zu den alten Werten",
      crypto.decrypt(cmk) == ALT_CMK and crypto.decrypt(totp) == ALT_TOTP)
check("je Wert ein Eintrag im Pruefprotokoll", len(eintraege) == 2, eintraege)
check("kein Eintrag enthaelt einen der Werte",
      not any(ALT_CMK in d or ALT_TOTP in d for _, d in eintraege), eintraege)
check("der Eintrag fuer TOTP nennt das Konto",
      any("alt-mfa" in d for _, d in eintraege), eintraege)

n = umstellen()
_, _, eintraege2 = werte()
check("zweiter Lauf: nichts mehr zu tun", n == 0 and len(eintraege2) == 2, n)


# ------------------------------------------------ TOTP mit leerem Geheimnis
print("--- TOTP: leeres Geheimnis passt nie ---")
import totp  # noqa: E402
# decrypt() liefert "" fuer Unlesbares. HMAC mit leerem Schluessel ergibt
# einen vorhersagbaren Code - der darf nirgends als gueltig durchgehen.
check("passt('', richtiger Code fuer '') ist None",
      totp.passt("", totp.code("")) is None)
check("passt(None, ...) ist None", totp.passt(None, "123456") is None)

# ------------------------------------------- Start setzt die Bereinigungsuhr
print("--- Start: Bereinigung zaehlt als erledigt ---")
from starlette.testclient import TestClient  # noqa: E402
joblog._letzte_bereinigung = None
with TestClient(main.app):
    pass
check("nach dem Start gilt die Bereinigung als gerade gelaufen",
      isinstance(joblog._letzte_bereinigung, float), joblog._letzte_bereinigung)

print()
print("Alles gruen." if not fails else f"{fails} Fehler.")
print("Reihe vollstaendig")
sys.exit(1 if fails else 0)
