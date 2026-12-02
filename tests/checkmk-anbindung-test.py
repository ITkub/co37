"""
CO-37 - Checkmk-Anbindung: Anzeige in /me und Trennen per leerer URL.

Die Oberflaeche blendet alles zu Checkmk aus, solange keins angebunden
ist. Den Zustand liest sie aus /api/v1/me, weil /api/v1/checkmk/status
nur Administratoren offensteht - ein Benutzer mit Neustart-Recht saehe
sonst einen Downtime-Haken, den es fuer ihn gar nicht gibt.

"Angebunden" heisst: URL, Site, Benutzer und Secret sind hinterlegt -
dieselbe Regel wie get_checkmk(). Ob der Server gerade erreichbar ist,
spielt keine Rolle.

Wer in den Einstellungen die URL leert und speichert, trennt Checkmk:
die fuenf cmk_*-Einstellungen verschwinden, ohne Verbindungspruefung.

Braucht ein laufendes Backend mit eigener Testdatenbank (CO37_TEST_DB).

    python3 tests/checkmk-anbindung-test.py
"""
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

B = os.getenv("CO37_TEST_URL", "http://127.0.0.1:8085")
ADM = {"X-Session": os.getenv("CO37_TEST_SESSION", "")}
DB = os.getenv("CO37_TEST_DB", "")

# Derselbe Schluessel, den run-tests.sh dem Backend mitgibt. Nur so kann
# das Backend das hier verschluesselte Secret wieder lesen.
os.environ["CO37_SECRET_KEY"] = os.getenv("CO37_TEST_SECRET_KEY", "testsecret")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from crypto import encrypt  # noqa: E402

SCHLUESSEL = ("cmk_url", "cmk_site", "cmk_user", "cmk_secret", "cmk_verify_ssl")

fails = 0


def check(label, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print(f"{'ok    ' if ok else 'FEHLER'} {label}{'  -> ' + str(extra) if extra else ''}")


def call(path, data=None, method=None, hdr=None):
    h = {"Content-Type": "application/json"}
    h.update(hdr or {})
    r = urllib.request.Request(
        B + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers=h, method=method or ("POST" if data is not None else "GET"))
    try:
        body = urllib.request.urlopen(r, timeout=30).read()
        return 200, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:  # noqa: BLE001
            return e.code, {}
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


def setze(werte):
    con = sqlite3.connect(DB)
    for k, v in werte.items():
        con.execute("INSERT OR REPLACE INTO setting (key, value) VALUES (?, ?)", (k, v))
    con.commit()
    con.close()


def vorhandene_cmk_zeilen():
    con = sqlite3.connect(DB)
    zeilen = con.execute(
        "SELECT key FROM setting WHERE key IN (%s)" % ",".join("?" * len(SCHLUESSEL)),
        SCHLUESSEL).fetchall()
    con.close()
    return [z[0] for z in zeilen]


def angebunden():
    code, me = call("/api/v1/me", hdr=ADM)
    return me.get("checkmk_angebunden") if code == 200 and isinstance(me, dict) else ("Fehler", code)


check("CO37_TEST_DB ist gesetzt", bool(DB) and os.path.exists(DB), DB)
if not DB or not os.path.exists(DB):
    print("Abbruch: ohne Testdatenbank laesst sich nichts pruefen")
    sys.exit(1)

print("--- /api/v1/me meldet die Anbindung ---")
check("frisch: nicht angebunden", angebunden() is False, angebunden())

setze({"cmk_url": "https://cmk.example", "cmk_site": "s", "cmk_user": "u"})
check("ohne Secret: nicht angebunden", angebunden() is False, angebunden())

setze({"cmk_secret": encrypt("geheim"), "cmk_verify_ssl": "true"})
check("mit allen vier Angaben: angebunden", angebunden() is True, angebunden())

# Unlesbares Secret (Schluessel gewechselt): eingerichtet bleibt
# eingerichtet - sonst verschwaende der Downtime-Haken, und Neustarts
# liefen ohne Downtime, obwohl Checkmk da ist.
setze({"cmk_secret": "enc:v1:nicht-entschluesselbar"})
check("unlesbares Secret: weiter angebunden", angebunden() is True, angebunden())
setze({"cmk_secret": encrypt("geheim")})

print("--- Leere URL trennt ---")
code, res = call("/api/v1/checkmk/config",
                 {"url": "   ", "site": "x", "user": "y", "secret": ""}, hdr=ADM)
check("URL nur aus Leerzeichen: 200", code == 200, (code, res))
check("Antwort meldet nicht konfiguriert", res == {"configured": False}, res)
check("alle fuenf cmk_*-Zeilen sind weg", vorhandene_cmk_zeilen() == [],
      vorhandene_cmk_zeilen())
check("danach: nicht angebunden", angebunden() is False, angebunden())

code, eintraege = call("/api/v1/audit?limit=20", hdr=ADM)
check("Pruefprotokoll haelt das Trennen fest",
      code == 200 and any(e.get("action") == "checkmk.getrennt" for e in eintraege),
      code)

code, res = call("/api/v1/checkmk/config",
                 {"url": "", "site": "", "user": "", "secret": ""}, hdr=ADM)
check("Trennen ohne Anbindung ist kein Fehler",
      code == 200 and res == {"configured": False}, (code, res))

check("die Datenbank bleibt ohne cmk_*-Zeilen zurueck", vorhandene_cmk_zeilen() == [])

print()
print("Alles gruen." if not fails else f"{fails} Fehler.")
print("Reihe vollstaendig")
sys.exit(1 if fails else 0)
