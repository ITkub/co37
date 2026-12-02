"""
CO-37 - Checkmk-Plugin: fehlgeschlagene Pruefung als WARN.

Das Plugin packaging/checkmk/co37_monitoring hat keine Endung .py und wird
hier per SourceFileLoader geladen; hole() wird durch eine Funktion mit
festem Fixture ersetzt, die Ausgabe wird abgefangen. Geprueft wird:

  * Flotte mit pruefung_fehlgeschlagen > 0: "CO-37 Updates offen" mindestens
    WARN (1), bei Sicherheitsupdates weiter CRIT (2), Text nennt die Pruefung
  * Host mit pruefung_fehlgeschlagen: "CO-37 Agent Updates" ebenso
  * Felder fehlen oder sind leer: Ausgabe byte-identisch zu heute
  * Keine neue Dienstzeile (Zahl der Zeilen unveraendert)
"""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "packaging", "checkmk", "co37_monitoring")

fails = 0


def check(name, cond, detail=""):
    global fails
    if cond:
        print(f"ok     {name}")
    else:
        fails += 1
        print(f"FEHLER {name}  -> {detail}")


def lade():
    loader = importlib.machinery.SourceFileLoader("co37_monitoring_plugin",
                                                  PLUGIN)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def lauf(fixture):
    mod = lade()
    mod.hole = lambda: copy.deepcopy(fixture)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.main()
    return buf.getvalue()


def zeile(ausgabe, name):
    treffer = [z for z in ausgabe.splitlines() if f'"{name}"' in z]
    return treffer[0] if len(treffer) == 1 else None


def basis(**fleet):
    fl = {"approved": 2, "online": 2, "offline": 0, "pending_approval": 0,
          "updates_total": 0, "security_total": 0, "updates_hosts": 0,
          "reboot_required": 0, "agents_outdated": 0}
    fl.update(fleet)
    return fl


def host(**kw):
    h = {"hostname": "web1", "checkmk_hosts": ["web1"], "online": True,
         "last_seen_age": 5, "updates_available": 0, "security_updates": 0,
         "reboot_required": False, "outdated": False,
         "agent_version": "0.52.2"}
    h.update(kw)
    return h


def fixture(fleet, hosts):
    return {"co37": {"backend_ok": True, "version": "0.52.2",
                     "schema_version": 27},
            "fleet": fleet, "license": {"used": 2, "allowed": None},
            "hosts": hosts}


print("Flotte: Updates offen")
a = lauf(fixture(basis(pruefung_fehlgeschlagen=2), [host()]))
z = zeile(a, "CO-37 Updates offen")
check("0 Updates + fehlgeschlagen -> Status 1", z and z.startswith("1 "), z)
check("Text nennt Pruefung auf 2 Host(s)",
      z and "Pruefung auf 2 Host(s) fehlgeschlagen" in z, z)

a = lauf(fixture(basis(updates_total=3, security_total=1, updates_hosts=1,
                       pruefung_fehlgeschlagen=1), [host()]))
z = zeile(a, "CO-37 Updates offen")
check("Sicherheitsupdates + fehlgeschlagen bleibt Status 2",
      z and z.startswith("2 "), z)
check("Text nennt Pruefung auch bei CRIT",
      z and "Pruefung auf 1 Host(s) fehlgeschlagen" in z, z)

a = lauf(fixture(basis(updates_total=3, updates_hosts=1,
                       pruefung_fehlgeschlagen=1), [host()]))
z = zeile(a, "CO-37 Updates offen")
check("normale Updates + fehlgeschlagen -> Status 1",
      z and z.startswith("1 "), z)

print("Host: Agent Updates")
a = lauf(fixture(basis(), [host(pruefung_fehlgeschlagen=True)]))
z = zeile(a, "CO-37 Agent Updates")
check("0 Updates + Feld true -> Status 1", z and z.startswith("1 "), z)
check("Text nennt letzte Pruefung fehlgeschlagen",
      z and "letzte Pruefung fehlgeschlagen" in z, z)

a = lauf(fixture(basis(), [host(pruefung_fehlgeschlagen=True,
                                updates_available=4, security_updates=2)]))
z = zeile(a, "CO-37 Agent Updates")
check("Sicherheitsupdates + Feld true bleibt Status 2",
      z and z.startswith("2 "), z)
check("Text nennt Pruefung auch bei CRIT",
      z and "letzte Pruefung fehlgeschlagen" in z, z)

print("Abwaertskompatibel")
fl_alt = basis(updates_total=3, security_total=1, updates_hosts=1)
h_alt = host(updates_available=3, security_updates=1)
alt = lauf(fixture(fl_alt, [h_alt]))
fl_neu = dict(fl_alt, pruefung_fehlgeschlagen=0)
h_neu = dict(h_alt, pruefung_fehlgeschlagen=False)
neu = lauf(fixture(fl_neu, [h_neu]))
check("Felder 0/false: Ausgabe byte-identisch zu fehlend", alt == neu)
check("ohne Felder kein Hinweistext", "fehlgeschlagen" not in alt, alt)

print("Keine neue Dienstzeile")
fehl = lauf(fixture(basis(pruefung_fehlgeschlagen=1),
                    [host(pruefung_fehlgeschlagen=True)]))
ohne = lauf(fixture(basis(), [host()]))
check("Zeilenzahl gleich mit/ohne Felder",
      len(fehl.splitlines()) == len(ohne.splitlines()),
      f"{len(fehl.splitlines())} vs {len(ohne.splitlines())}")
check("Zeilenzahl je Host gleich (Piggyback-Block)",
      fehl.split("<<<local>>>")[1].count("\n")
      == ohne.split("<<<local>>>")[1].count("\n"))

print(f"\nFehler: {fails}")
print("Reihe vollstaendig")
sys.exit(1 if fails else 0)
