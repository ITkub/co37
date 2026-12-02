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

print()
print("Alles gruen." if not fails else f"{fails} Fehler.")
sys.exit(1 if fails else 0)
