"""
CO-37 - Schalter zum Aufraeumen alter Kernel (Schema 27).

Geprueft wird die Backend-Seite: die Faehigkeit, die der Agent im
Heartbeat meldet, der Schalter je Host und fuer alle, die Vorgabe fuer
neu faehige Hosts und die Auslieferung in den Patch-Auftrag.

Die Punkte, an denen es kippen koennte:
- Die Vorgabe gilt nur beim ERSTEN Melden der Faehigkeit. Wer sie bei
  jedem Uebergang anwendet, schaltet einen Host wieder ein, den jemand
  bewusst ausgeschaltet hat.
- Der Schalter wird beim Ausliefern in eine KOPIE der Auftragsparameter
  gelegt. In der Datenbank darf er nicht stehen - sonst bliebe der Wert
  von damals haengen, auch wenn der Schalter inzwischen anders steht.
- Die Sammelroute ist nur fuer Administratoren.

Braucht ein laufendes Backend mit eigener Testdatenbank.

    python3 tests/kernel-aufraeumen-test.py
"""
import json
import os
import urllib.error
import urllib.request

B = os.getenv("CO37_TEST_URL", "http://127.0.0.1:8085")
ADM = {"X-Session": os.getenv("CO37_TEST_SESSION", "")}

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


def neuer_host(name):
    code, res = call("/api/v1/agent/enroll", {
        "hostname": name, "os_type": "linux",
        "os_version": "Debian 13", "agent_version": "0.52.2",
    })
    assert code == 200, (code, res)
    hosts = call("/api/v1/hosts", hdr=ADM)[1]
    hid = next(h["id"] for h in hosts if h["hostname"] == name)
    call(f"/api/v1/hosts/{hid}/approve", {}, hdr=ADM)
    return hid, {"X-Agent-Token": res["agent_token"]}


def heartbeat(name, kopf, **extra):
    nutzlast = {
        "hostname": name, "os_type": "linux", "os_version": "Debian 13",
        "ip_address": "192.0.2.88", "agent_version": "0.52.2",
        "reboot_required": False, "reboot_reasons": [],
    }
    nutzlast.update(extra)
    return call("/api/v1/agent/heartbeat", nutzlast, hdr=kopf)


def host(hid):
    return next(h for h in call("/api/v1/hosts", hdr=ADM)[1] if h["id"] == hid)


def stand():
    return call("/api/v1/kernel-aufraeumen", hdr=ADM)[1]


def patch_auftrag(hid):
    """Legt einen Patch-Auftrag an, liefert ihn per Heartbeat aus und
    gibt (ausgeliefert, in der Datenbank gespeicherte params) zurueck."""
    return call(f"/api/v1/hosts/{hid}/jobs", {"job_type": "patch"}, hdr=ADM)


def auftraege_aus(antwort, typ):
    return [j for j in antwort.get("jobs", []) if j.get("type") == typ]


NAMEN = ["KERNEL-A-01", "KERNEL-B-01"]
a_id, a_kopf = neuer_host(NAMEN[0])

# ------------------------------------------------ Vorgabe beim ersten Melden
code, _ = heartbeat(NAMEN[0], a_kopf, kernel_aufraeumen_moeglich=True)
check("Heartbeat mit Faehigkeit wird angenommen", code == 200, code)
h = host(a_id)
check("Faehigkeit gespeichert", h.get("kernel_aufraeumen_moeglich") is True,
      h.get("kernel_aufraeumen_moeglich"))
check("Vorgabe aus: Schalter steht auf aus", h.get("kernel_aufraeumen") is False,
      h.get("kernel_aufraeumen"))
s = stand()
check("Stand: ein faehiger Host, keiner eingeschaltet",
      s.get("faehig") == 1 and s.get("eingeschaltet") == 0 and s.get("an") is False
      and s.get("vorgabe") is False, s)

# ------------------------------------------------ alle einschalten
code, s = call("/api/v1/kernel-aufraeumen", {"an": True}, hdr=ADM)
check("Alle einschalten: 200", code == 200, (code, s))
check("an, eingeschaltet == faehig", s.get("an") is True
      and s.get("eingeschaltet") == s.get("faehig") == 1 and s.get("aus") == []
      and s.get("vorgabe") is True, s)
check("Host steht auf an", host(a_id).get("kernel_aufraeumen") is True)

# Ein neuer Host, der danach erstmals faehig meldet, bekommt die Vorgabe.
b_id, b_kopf = neuer_host(NAMEN[1])
check("Unfaehiger Host steht auf aus",
      host(b_id).get("kernel_aufraeumen") is False)
heartbeat(NAMEN[1], b_kopf, kernel_aufraeumen_moeglich=True)
check("Neuer faehiger Host uebernimmt die Vorgabe (an)",
      host(b_id).get("kernel_aufraeumen") is True, host(b_id).get("kernel_aufraeumen"))
s = stand()
check("Stand: zwei faehig, beide an", s.get("faehig") == 2
      and s.get("eingeschaltet") == 2 and s.get("an") is True, s)

# ------------------------------------------------ einzeln aus
code, res = call(f"/api/v1/hosts/{b_id}", {"kernel_aufraeumen": False},
                 method="PATCH", hdr=ADM)
check("Einzeln ausschalten: 200, Feld im Ergebnis",
      code == 200 and res.get("kernel_aufraeumen") is False, (code, res))
s = stand()
check("an false, aus nennt den Host",
      s.get("an") is False and s.get("aus") == [NAMEN[1]]
      and s.get("eingeschaltet") == 1, s)

# ------------------------------------------------ Vorgabe nicht erneut anwenden
heartbeat(NAMEN[1], b_kopf, kernel_aufraeumen_moeglich=False)
heartbeat(NAMEN[1], b_kopf)
heartbeat(NAMEN[1], b_kopf, kernel_aufraeumen_moeglich=True)
check("Faehigkeit weg und wieder da: Schalter bleibt aus",
      host(b_id).get("kernel_aufraeumen") is False, host(b_id).get("kernel_aufraeumen"))
# Feld fehlt (alter Agent): gespeicherte Faehigkeit bleibt stehen.
heartbeat(NAMEN[1], b_kopf)
check("Fehlendes Feld laesst die Faehigkeit unveraendert",
      host(b_id).get("kernel_aufraeumen_moeglich") is True,
      host(b_id).get("kernel_aufraeumen_moeglich"))

# ------------------------------------------------ Auslieferung
code, job = patch_auftrag(a_id)
check("Patch-Auftrag angelegt", code == 200, (code, job))
ant = heartbeat(NAMEN[0], a_kopf, kernel_aufraeumen_moeglich=True)[1]
pj = auftraege_aus(ant, "patch")
check("Ausgeliefert mit kernel_aufraeumen true",
      len(pj) == 1 and pj[0]["params"].get("kernel_aufraeumen") is True, pj)
liste = call(f"/api/v1/jobs?host_id={a_id}", hdr=ADM)[1]
check("params in der Datenbank ohne den Schluessel",
      liste and all("kernel_aufraeumen" not in (j.get("params") or {}) for j in liste),
      [j.get("params") for j in liste])
for j in liste:
    call(f"/api/v1/jobs/{j['id']}", method="DELETE", hdr=ADM)

# Schalter umlegen, neuer Auftrag: der neue Wert wird ausgeliefert.
call(f"/api/v1/hosts/{a_id}", {"kernel_aufraeumen": False}, method="PATCH", hdr=ADM)
patch_auftrag(a_id)
pj = auftraege_aus(heartbeat(NAMEN[0], a_kopf, kernel_aufraeumen_moeglich=True)[1], "patch")
check("Nach Umschalten wird false ausgeliefert",
      len(pj) == 1 and pj[0]["params"].get("kernel_aufraeumen") is False, pj)
for j in call(f"/api/v1/jobs?host_id={a_id}", hdr=ADM)[1]:
    call(f"/api/v1/jobs/{j['id']}", method="DELETE", hdr=ADM)

# Schalter an, aber Host (laut letzter Meldung) nicht faehig: false.
call(f"/api/v1/hosts/{a_id}", {"kernel_aufraeumen": True}, method="PATCH", hdr=ADM)
patch_auftrag(a_id)
pj = auftraege_aus(heartbeat(NAMEN[0], a_kopf, kernel_aufraeumen_moeglich=False)[1], "patch")
check("Schalter an, aber nicht faehig: false ausgeliefert",
      len(pj) == 1 and pj[0]["params"].get("kernel_aufraeumen") is False, pj)
for j in call(f"/api/v1/jobs?host_id={a_id}", hdr=ADM)[1]:
    call(f"/api/v1/jobs/{j['id']}", method="DELETE", hdr=ADM)

# Kein Patch-Auftrag: kein Schluessel.
call(f"/api/v1/hosts/{a_id}/jobs", {"job_type": "scan"}, hdr=ADM)
sj = auftraege_aus(heartbeat(NAMEN[0], a_kopf, kernel_aufraeumen_moeglich=True)[1], "scan")
check("Scan-Auftrag ohne kernel_aufraeumen",
      len(sj) == 1 and "kernel_aufraeumen" not in sj[0]["params"], sj)
for j in call(f"/api/v1/jobs?host_id={a_id}", hdr=ADM)[1]:
    call(f"/api/v1/jobs/{j['id']}", method="DELETE", hdr=ADM)

# ------------------------------------------------ Rechte und Protokoll
code, _ = call("/api/v1/users", {"username": "kernelnutzer",
                                 "password": "kernelnutzer-pw", "role": "user"},
               hdr=ADM)
code, res = call("/api/v1/login", {"username": "kernelnutzer",
                                   "password": "kernelnutzer-pw"})
usr = {"X-Session": res.get("session", "")}
code, _ = call("/api/v1/kernel-aufraeumen", {"an": True}, hdr=usr)
check("Sammelschalter als Benutzer: 403", code == 403, code)
code, _ = call("/api/v1/kernel-aufraeumen", hdr=usr)
check("Stand lesen als Benutzer: 403", code == 403, code)
code, _ = call("/api/v1/kernel-aufraeumen", {"an": "vielleicht"}, hdr=ADM)
check("Ungueltiger Wert: 422", code == 422, code)

protokoll = call("/api/v1/audit?limit=500", hdr=ADM)[1]
check("Pruefprotokoll enthaelt kernel_aufraeumen.alle",
      any(e.get("action") == "kernel_aufraeumen.alle" for e in protokoll))
check("Pruefprotokoll enthaelt die Aenderung am einzelnen Host",
      any(e.get("action") == "host.kernel_aufraeumen"
          and NAMEN[1] in (e.get("detail") or "") for e in protokoll),
      [e for e in protokoll if "kernel" in e.get("action", "")])

# ------------------------------------------------ wartender Host und Sammelschalter
# Die Vorgabe erreicht auch einen Host ohne Freigabe (der erste Heartbeat
# genuegt). Der Sammelschalter muss ihn deshalb mitschalten - sonst bliebe
# er nach "alle aus" an und raeumte nach der Freigabe doch auf.
def wartender_host(name):
    code, res = call("/api/v1/agent/enroll", {
        "hostname": name, "os_type": "linux",
        "os_version": "Debian 13", "agent_version": "0.52.2"})
    assert code == 200, (code, res)
    hid = next(h["id"] for h in call("/api/v1/hosts", hdr=ADM)[1]
               if h["hostname"] == name)
    return hid, {"X-Agent-Token": res["agent_token"]}


call("/api/v1/kernel-aufraeumen", {"an": True}, hdr=ADM)
c_id, c_kopf = wartender_host("KERNEL-C-01")
heartbeat("KERNEL-C-01", c_kopf, kernel_aufraeumen_moeglich=True)
check("Wartender Host uebernimmt die Vorgabe (an)",
      host(c_id).get("kernel_aufraeumen") is True, host(c_id).get("kernel_aufraeumen"))
call("/api/v1/kernel-aufraeumen", {"an": False}, hdr=ADM)
call(f"/api/v1/hosts/{c_id}/approve", {}, hdr=ADM)
check("Globales Aus erreicht den wartenden Host (nach Freigabe aus)",
      host(c_id).get("kernel_aufraeumen") is False, host(c_id).get("kernel_aufraeumen"))
d_id, d_kopf = wartender_host("KERNEL-D-01")
heartbeat("KERNEL-D-01", d_kopf, kernel_aufraeumen_moeglich=True)
check("Wartender Host uebernimmt die Vorgabe (aus)",
      host(d_id).get("kernel_aufraeumen") is False, host(d_id).get("kernel_aufraeumen"))
call("/api/v1/kernel-aufraeumen", {"an": True}, hdr=ADM)
call(f"/api/v1/hosts/{d_id}/approve", {}, hdr=ADM)
check("Globales An erreicht den wartenden Host (nach Freigabe an)",
      host(d_id).get("kernel_aufraeumen") is True, host(d_id).get("kernel_aufraeumen"))

# 0.54.0: die Rueckfrage bei "alle an" nennt auch wartende Hosts, die
# einzeln aus sind - der Sammelschalter schaltet sie mit.
e_id, e_kopf = wartender_host("KERNEL-E-01")
heartbeat("KERNEL-E-01", e_kopf, kernel_aufraeumen_moeglich=True)
code, _ = call(f"/api/v1/hosts/{e_id}", {"kernel_aufraeumen": False}, method="PATCH", hdr=ADM)
code, s_e = call("/api/v1/kernel-aufraeumen", hdr=ADM)
check("Stand nennt den wartenden, ausgeschalteten Host unter aus_wartend",
      code == 200 and s_e.get("aus_wartend") == ["KERNEL-E-01"], (code, s_e))
check("aus nennt ihn nicht (zaehlt nur freigegebene)",
      "KERNEL-E-01" not in (s_e.get("aus") or []), s_e)
call(f"/api/v1/hosts/{e_id}", {"kernel_aufraeumen": True}, method="PATCH", hdr=ADM)
code, s_e = call("/api/v1/kernel-aufraeumen", hdr=ADM)
check("wieder an: aus_wartend leer", s_e.get("aus_wartend") == [], s_e)

# ------------------------------------------------ Protokoll nur bei Aenderung
def kernel_eintraege(name):
    return [e for e in call("/api/v1/audit?limit=500", hdr=ADM)[1]
            if e.get("action") == "host.kernel_aufraeumen"
            and name in (e.get("detail") or "")]


aktuell = host(a_id).get("kernel_aufraeumen")
vorher = len(kernel_eintraege(NAMEN[0]))
call(f"/api/v1/hosts/{a_id}", {"kernel_aufraeumen": aktuell}, method="PATCH", hdr=ADM)
check("Unveraenderter Wert: kein neuer Protokolleintrag",
      len(kernel_eintraege(NAMEN[0])) == vorher,
      (vorher, len(kernel_eintraege(NAMEN[0]))))
call(f"/api/v1/hosts/{a_id}", {"kernel_aufraeumen": not aktuell}, method="PATCH", hdr=ADM)
nachher = kernel_eintraege(NAMEN[0])
# Das Protokoll kommt neueste zuerst. Gemessen wird der NEUESTE Eintrag -
# "irgendeiner sagt an" waere auch mit vertauschtem Text gruen, weil
# frueheres Umschalten beide Woerter schon hinterlassen hat (Mutation M3).
check("Geaenderter Wert: genau ein neuer Eintrag mit an/aus",
      len(nachher) == vorher + 1
      and (nachher[0].get("detail") or "").endswith(": an" if not aktuell else ": aus"),
      [e.get("detail") for e in nachher])

# Sammelschalter: der neueste Eintrag nennt den geschalteten Wert (M4).
for _wert in (False, True):
    call("/api/v1/kernel-aufraeumen", {"an": _wert}, hdr=ADM)
    _alle = [e for e in call("/api/v1/audit?limit=500", hdr=ADM)[1]
             if e.get("action") == "kernel_aufraeumen.alle"]
    check(f"Sammelschalter {'an' if _wert else 'aus'}: neuester Eintrag sagt es",
          bool(_alle) and (_alle[0].get("detail") or "").startswith("an " if _wert else "aus "),
          _alle[0].get("detail") if _alle else None)

# ------------------------------------------------ aufraeumen
for hid in (a_id, b_id, c_id, d_id):
    call(f"/api/v1/hosts/{hid}", method="DELETE", hdr=ADM)
users = call("/api/v1/users", hdr=ADM)[1]
for u in users if isinstance(users, list) else []:
    if u.get("username") == "kernelnutzer":
        call(f"/api/v1/users/{u['id']}", method="DELETE", hdr=ADM)

print(f"\nFehler: {fails}")
print("Reihe vollstaendig")
raise SystemExit(1 if fails else 0)
