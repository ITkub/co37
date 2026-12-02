# Release B, Paket 1 (Linux) — Umsetzungsplan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Alte Kernel auf Debian/Ubuntu nach einem Patchlauf aufräumen (Schalter je Host plus globaler Schalter) und fehlgeschlagene Prüfungen am Host, in der Hostliste und in Checkmk sichtbar machen.

**Architecture:** Der Agent meldet im Heartbeat, ob er aufräumen kann, und räumt nach einem erfolgreichen apt-Patchlauf auf, wenn der Auftrag `kernel_aufraeumen` trägt. Das Backend setzt diesen Parameter an genau einer Stelle, beim Ausliefern im Heartbeat. Ein globaler Schalter ist nur Anzeige und Sammelaktion über die Host-Schalter plus eine gespeicherte Vorgabe für neue Hosts. Ein fehlgeschlagener Scan-Auftrag setzt am Host `pruefung_fehlgeschlagen`, ein erfolgreicher `scan-result` löscht es; Export und Checkmk-Plugin werten es aus.

**Tech Stack:** Python 3 (Agent, FastAPI/SQLModel-Backend, SQLite), Vanilla-JS-Frontend, Prüfreihen unter `tests/` über `./run-tests.sh`.

**Spec:** `docs/superpowers/specs/2026-11-30-release-b-linux-design.md`

## Global Constraints

- Kein `apt-get autoremove`. Laufender Kernel, neuere Kernel und der nächstältere derselben Variante werden nie entfernt; andere Kernel-Varianten bleiben unangetastet.
- Aufräumen nur bei `paketmanager() == "apt"` und nicht `is_proxmox()`.
- Kein Wert aus Auftrag oder Server gelangt in einen Shell-Befehl; Paketnamen kommen aus der Paketdatenbank und passen auf ein festes Muster.
- Ein Fehler beim Aufräumen ändert den Erfolg des Patchlaufs nicht.
- `apt-get update`-Fehler lässt den Scan nicht scheitern (nur Warnung); der Exit-Code der Simulation zählt.
- Globaler Schalter: nur Administratoren; Vorgabe für neue Hosts wird nur beim ersten Übergang „unbekannt → fähig" angewendet, ab Werk aus.
- Checkmk: keine neuen Dienste; „CO-37 Updates offen" und „CO-37 Agent Updates" gehen bei fehlgeschlagener Prüfung mindestens auf WARN.
- Commits als Michael Kuban, ohne Trailer; keine internen Hostnamen in Repo-Dateien; Texte in der Oberfläche in Deutsch und Englisch (`frontend/i18n.js`).

## Review Focus

1. Kernelliste mit laufendem Kernel als ältestem, als neuestem und in der Mitte; mit einem auf den Neustart wartenden neueren Kernel; mit nur einem Kernel — nichts Falsches wird entfernt.
2. Simulation zeigt ein `Remv`/`Purg` außerhalb der Liste (z. B. ein Metapaket) — Abbruch, nichts entfernt.
3. Patch-Auftrag aus jedem Entstehungsweg (Zeitplan, Nachlauf, von Hand, „Alle prüfen und patchen", Bereich) bekommt den aktuellen Host-Schalter, weil das Ausliefern die einzige Stelle ist.
4. Host, der von fähig auf unbekannt und zurück wechselt, behält seinen Schalter; die Vorgabe greift nur beim ersten Mal.
5. Scan scheitert, danach gelingt einer — der Zustand wird gesetzt und wieder gelöscht; Export und Plugin folgen.

---

### Task 1: Agent — apt-Scan ohne Pipe, Fähigkeit, Kernel aufräumen

**Files:**
- Modify: `agent/agent.py` (`scan_linux` apt-Zweig, Heartbeat-Nutzlast an beiden Stellen mit `"os_version": platform.platform()`, Patch-Auftrag in `handle_job`, neue Funktionen)
- Test: `tests/paketmanager-test.py` (neuer Abschnitt vor `print(f"\nFehler: {fails}")`)

**Interfaces:**
- Produces: `kernel_aufraeumen_moeglich() -> bool` — `paketmanager() == "apt" and not is_proxmox()`.
- Produces: Heartbeat-Feld `"kernel_aufraeumen_moeglich": bool`.
- Produces: `kernel_aufraeum_plan(installiert: list[str], laufend: str, vergleich) -> tuple[list[str], list[str]]` — reine Funktion: aus Paketnamen `linux-image-<ver>-<variante>` und `uname -r` (`<ver>-<variante>`) die Listen (behalten, entfernen) der Kernel-**Releases** derselben Variante; `vergleich(a, b) -> int` vergleicht Debian-Versionen (im Betrieb über `dpkg --compare-versions`, im Test eine Attrappe).
- Produces: `kernel_aufraeumen(sink) -> None` — liest installierte Pakete (`dpkg-query -W -f='${Package} ${Status}\n' 'linux-image-*' 'linux-modules-*' 'linux-modules-extra-*' 'linux-headers-*'`), bildet die Entfernliste (je zu entfernendem Release `linux-image-`, `linux-modules-`, `linux-modules-extra-`, `linux-headers-` + Release, soweit installiert), simuliert `apt-get -s purge …`, bricht bei fremdem `Remv`/`Purg` ab, sonst `apt-get -y purge …`; schreibt Ergebnis in `sink`; fängt jede Ausnahme selbst.
- Produces: Patch-Auftrag ruft nach `patch_linux(sink) is True` und `params.get("kernel_aufraeumen") is True` die Funktion `kernel_aufraeumen(sink)` auf, vor Nachlauf-Scan und Neustartfreigabe.
- Produces: `scan_linux()` apt-Zweig wirft `RuntimeError("apt-Simulation fehlgeschlagen (Code N): <letzte Zeilen>")` bei Code ≠ 0; `apt-get update`-Fehler nur Warnung in `log()`.

- [ ] **Step 1: Failing tests schreiben**
  - `kernel_aufraeum_plan` mit Releases `6.12.43+deb13-amd64`, `6.12.94+deb13-amd64`, `6.12.118+deb13-amd64`:
    - laufend `6.12.118+deb13-amd64` → behalten {118, 94}, entfernen {43}
    - laufend `6.12.94+deb13-amd64` (118 wartet auf Neustart) → behalten {118, 94, 43}, entfernen {}
    - laufend `6.12.43+deb13-amd64` → behalten alle, entfernen {}
    - nur ein Kernel → entfernen {}
    - zusätzlich `6.8.0-40-lowlatency` und `6.8.0-31-lowlatency` bei laufendem `-amd64` → beide lowlatency in keiner der beiden Listen
    - Metapakete `linux-image-amd64`, `linux-image-generic` und `-dbg`-Pakete tauchen nie auf.
    Vergleichs-Attrappe: Versionen über `tuple(int(x) for x in re.findall(r"\d+", s))`.
  - `kernel_aufraeumen` mit Attrappen für `run`/`run_streaming`/`os.uname`/Vergleich:
    - Simulation liefert nur `Purg`-Zeilen der Liste → `apt-get -y purge` mit genau `linux-image-6.12.43+deb13-amd64` (+ vorhandene Begleitpakete) wird aufgerufen.
    - Simulation enthält `Remv linux-image-amd64 …` → kein `-y purge`, Protokoll nennt `linux-image-amd64`.
    - Ausnahme in `run` → keine Ausnahme nach außen, Protokollzeile.
    - Kein Aufruf enthält `sh -c`.
  - Patch-Auftrag: mit `params={"kernel_aufraeumen": True}` und `patch_linux` → True wird `kernel_aufraeumen` genau einmal aufgerufen; mit `False`, ohne Schlüssel oder mit `patch_linux` → False nie.
  - `kernel_aufraeumen_moeglich()`: apt + nicht Proxmox → True; apt + Proxmox → False; zypper → False.
  - Heartbeat-Nutzlast enthält `kernel_aufraeumen_moeglich` (beide Bau-Stellen, per Syntaxbaum oder Aufruf prüfen).
  - `scan_linux` apt: `run` für die Simulation liefert `(100, "E: Unmet dependencies…")` → `RuntimeError`; `(0, APT_UPG)` → ein Update; Aufruf der Simulation ist eine Liste ohne `sh`; `apt-get update` mit Code 100 → kein Fehler.

- [ ] **Step 2: Rot sehen**
  Run: `./run-tests.sh paketmanager 2>&1 | tail -25`
  Expected: FEHLER-Zeilen zu den neuen Prüfungen (fehlende Funktionen bzw. Pipe im Scan).

- [ ] **Step 3: Umsetzen in `agent/agent.py`** nach den Interfaces oben. Versionsvergleich im Betrieb: `run(["dpkg", "--compare-versions", a, "gt", b])` → Code 0 heißt größer. Muster für Kernel-Releases: `^linux-image-(\d[\w.+~-]*)$`, Variante = Teil nach der letzten Zahl-Gruppe wie in `uname -r` (`-amd64`, `-generic`, `-cloud-amd64`, `-lowlatency`); Pakete ohne `ii`-Status ignorieren.

- [ ] **Step 4: Grün sehen**
  Run: `./run-tests.sh paketmanager 2>&1 | tail -3` → alle bestanden.

- [ ] **Step 5: Mutationen** (je einzeln, Reihe muss rot werden): nächstälteren nicht behalten; fremdes `Remv` nicht prüfen; Aufräumen auch bei fehlgeschlagenem Patchlauf; Simulations-Code ignorieren.

- [ ] **Step 6: Commit**
```bash
git add agent/agent.py tests/paketmanager-test.py
git commit -m "Agent: alte Kernel aufraeumen (apt), apt-Scan meldet Fehler statt 0 Updates"
```

### Task 2: Backend — Schalter, Fähigkeit, Vorgabe, Auslieferung, globaler Schalter

**Files:**
- Modify: `backend/models.py` (Host), `backend/migrate.py` (`SCHEMA_VERSION = 27`, Kommentar, `EXPECTED_COLUMNS["host"]`), `backend/main.py` (`AgentHeartbeat`, `agent_heartbeat`, `HostPatch`, `HostRead`, neue Routen)
- Test: neu `tests/kernel-aufraeumen-test.py`, eingetragen in `run-tests.sh` wie `host-patch`; `tests/schema-drift-test.py` nur, falls es Spalten aufzählt.

**Interfaces:**
- Consumes: Heartbeat-Feld `kernel_aufraeumen_moeglich` (Task 1).
- Produces: `Host.kernel_aufraeumen: Optional[bool] = None` (None = nie gesetzt), `Host.kernel_aufraeumen_moeglich: Optional[bool] = None`; Spalten `BOOLEAN`.
- Produces: `AgentHeartbeat.kernel_aufraeumen_moeglich: Optional[bool] = None`.
- Produces: Einstellung `kernel_aufraeumen_vorgabe` (`"true"`/`"false"`, Vorgabe `"false"`).
- Produces: `HostPatch.kernel_aufraeumen: Optional[bool]`, `HostRead.kernel_aufraeumen: bool`, `HostRead.kernel_aufraeumen_moeglich: Optional[bool]`.
- Produces: `GET /api/v1/kernel-aufraeumen` (admin) → `{"an": bool, "faehig": int, "eingeschaltet": int, "aus": [hostname, …], "vorgabe": bool}`; `POST /api/v1/kernel-aufraeumen` (admin) mit `{"an": bool}` → schaltet alle freigegebenen Hosts mit `kernel_aufraeumen_moeglich is True`, setzt `kernel_aufraeumen_vorgabe`, `audit("kernel_aufraeumen.alle", …)` mit Anzahl; Antwort wie GET.
- Produces: im Heartbeat beim Ausliefern: für Aufträge mit `job.job_type == JobType.patch` enthalten die ausgelieferten `params` zusätzlich `"kernel_aufraeumen": bool(host.kernel_aufraeumen and host.kernel_aufraeumen_moeglich)`; `job.params` in der Datenbank bleibt unverändert.

- [ ] **Step 1: Failing tests** in `tests/kernel-aufraeumen-test.py` (Gerüst wie `host-patch-test.py`: eigenes Backend, Admin-Anmeldung, ein Host über `/agent/enroll` und Freigabe):
  - Heartbeat mit `kernel_aufraeumen_moeglich: true` bei Vorgabe false → `HostRead.kernel_aufraeumen` false, `kernel_aufraeumen_moeglich` true.
  - `POST /kernel-aufraeumen {"an": true}` → GET `an` true, `eingeschaltet == faehig`; ein zweiter neuer Host, der danach erstmals fähig meldet → an.
  - Host einzeln per `PATCH` aus → GET `an` false, `aus` enthält dessen Namen.
  - Host meldet erst `moeglich: false`/fehlt, dann wieder `true` → Schalter unverändert (Vorgabe nicht erneut angewendet).
  - Patch-Auftrag von Hand anlegen, Heartbeat → ausgelieferter Auftrag hat `params["kernel_aufraeumen"]` gleich Host-Schalter; nach Umschalten und erneuter Auslieferung (Wiederzustellung) der neue Wert; `job.params` in `/api/v1/jobs` ohne den Schlüssel.
  - Nicht-Patch-Auftrag (scan) → kein Schlüssel.
  - `POST /kernel-aufraeumen` als Benutzer ohne Adminrolle → 403.
  - Prüfprotokoll enthält `kernel_aufraeumen.alle`.

- [ ] **Step 2: Rot sehen** — Run: `./run-tests.sh kernel-aufraeumen 2>&1 | tail -20`; Expected: FEHLER (Felder/Route fehlen).
- [ ] **Step 3: Umsetzen** nach den Interfaces; Migration wie die Spalten davor (`EXPECTED_COLUMNS`, Kommentar zu Schema 27 nach dem Muster von 26).
- [ ] **Step 4: Grün** — dieselbe Reihe, dazu `./run-tests.sh schema-drift host-patch heartbeat-plan roles` → alle bestanden.
- [ ] **Step 5: Mutationen:** Vorgabe bei jedem Übergang anwenden; Schlüssel in `job.params` speichern statt nur ausliefern; `require_admin` weglassen.
- [ ] **Step 6: Commit** `git commit -m "Backend: Schalter zum Aufraeumen alter Kernel je Host und fuer alle, Schema 27"`

### Task 3: Backend — fehlgeschlagene Prüfung am Host und im Export

**Files:**
- Modify: `backend/models.py`, `backend/migrate.py` (dieselbe Schema-27-Anhebung, keine zweite), `backend/main.py` (`agent_report`, `/agent/scan-result`, `HostRead`, Statusexport bei `per_host`/Flotte)
- Test: `tests/scan-patch-test.py` (vorhanden) um einen Abschnitt erweitern; `tests/monitoring-test.py`, falls es den Export prüft.

**Interfaces:**
- Produces: `Host.pruefung_fehlgeschlagen: bool = False` (Spalte `BOOLEAN DEFAULT 0`), `HostRead.pruefung_fehlgeschlagen: bool`.
- Produces: in `agent_report`: Auftrag `scan` mit Zustand fehlgeschlagen → `host.pruefung_fehlgeschlagen = True`; in `/agent/scan-result` → `False`.
- Produces: Export `per_host[*]["pruefung_fehlgeschlagen"]: bool`, `fleet["pruefung_fehlgeschlagen"]: int`.

- [ ] **Step 1: Failing tests:** Scan-Auftrag als fehlgeschlagen melden → `HostRead.pruefung_fehlgeschlagen` true, Export je Host true, Flotte 1; danach `scan-result` → alles zurück; ein fehlgeschlagener **Patch**-Auftrag setzt nichts.
- [ ] **Step 2: Rot sehen** — `./run-tests.sh scan-patch monitoring 2>&1 | tail -20`.
- [ ] **Step 3: Umsetzen.**
- [ ] **Step 4: Grün** — dieselben Reihen plus `schema-drift`.
- [ ] **Step 5: Mutation:** Löschen in `scan-result` weglassen → rot.
- [ ] **Step 6: Commit** `git commit -m "Backend: fehlgeschlagene Pruefung am Host und im Statusexport"`

### Task 4: Checkmk-Plugin

**Files:**
- Modify: `packaging/checkmk/co37_monitoring`
- Test: `tests/monitoring-test.py`

**Interfaces:**
- Consumes: Export-Felder aus Task 3; fehlen sie (älteres Backend), Verhalten wie bisher.

- [ ] **Step 1: Failing tests:** Flotte mit `pruefung_fehlgeschlagen: 1` und 0 Updates → „CO-37 Updates offen" Status 1, Text nennt die fehlgeschlagene Prüfung; mit Sicherheitsupdates bleibt 2. Host mit Feld true und 0 Updates → „CO-37 Agent Updates" Status 1, Text nennt es. Ohne Feld → Ausgabe unverändert gegenüber heute. Keine neue Dienstzeile (Zahl der `line(`-Ausgaben je Host gleich).
- [ ] **Step 2: Rot sehen** — `./run-tests.sh monitoring 2>&1 | tail -15`.
- [ ] **Step 3: Umsetzen:** Status = `max(bisher, 1)` bei gesetztem Feld, Text ergänzt um „letzte Prüfung fehlgeschlagen" bzw. „Prüfung auf N Host(s) fehlgeschlagen".
- [ ] **Step 4: Grün.**
- [ ] **Step 5: Commit** `git commit -m "Checkmk: fehlgeschlagene Pruefung als WARN in den vorhandenen Diensten"`

### Task 5: Oberfläche

**Files:**
- Modify: `frontend/app.js` (Host-Dialog bei `upReboot` Zeile ~1719/1830, Hostliste, Einstellungen bei den Agent-/Ausroll-Schaltern), `frontend/index.html`, `frontend/i18n.js` (de und en)
- Test: `tests/frontend-test.js`, `tests/i18n-test.js`, `tests/i18n-guard-test.js`

**Interfaces:**
- Consumes: `HostRead.kernel_aufraeumen`, `kernel_aufraeumen_moeglich`, `pruefung_fehlgeschlagen`; `GET/POST /api/v1/kernel-aufraeumen`.

- [ ] **Step 1: Failing tests** nach dem Muster der vorhandenen Frontend-Prüfungen: Host-Schalter nur sichtbar bei `kernel_aufraeumen_moeglich === true` und wird beim Speichern mitgeschickt; globaler Schalter zeigt „N von M Hosts" bei teilweise an; Setzen mit ausgeschalteten Hosts zeigt den Hinweis mit deren Namen (Text de: „Wenn der Haken für alle gesetzt wird, werden auch die im Moment deaktivierten Hosts {hosts} wieder aktiviert.") und sendet erst nach Bestätigung; Entfernen sendet ohne Rückfrage; Hostzeile mit `pruefung_fehlgeschlagen` trägt eine Markierung; alle neuen Schlüssel in beiden Sprachen; Hostnamen gehen durch `esc()`.
- [ ] **Step 2: Rot sehen** — `./run-tests.sh frontend i18n i18n-guard 2>&1 | tail -20`.
- [ ] **Step 3: Umsetzen.** Bestätigung über den vorhandenen Dialogweg der Oberfläche, kein `window.confirm`, falls die Oberfläche ein eigenes Muster hat.
- [ ] **Step 4: Grün, dann ganze Suite** — `./run-tests.sh > /tmp/suite.log 2>&1; tail -5 /tmp/suite.log` → alle bestanden.
- [ ] **Step 5: Commit** `git commit -m "Oberflaeche: Kernel-Aufraeumen je Host und fuer alle, fehlgeschlagene Pruefung in der Hostliste"`

### Task 6: Messung (nach dem Release, Freigabe Mike 2026-11-30)

Kein Code. Auf OPS01 nach dem Update:
- Host-Schalter an → Patchlauf → im Protokoll: behalten 6.12.118, 6.12.94; entfernt 6.12.43; `dpkg -l` bestätigt; kein fremdes Paket entfernt.
- Kaputte Quelle kurz nachstellen (z. B. eine Zeile mit nicht auflösbarem Paket-Pin oder `dpkg`-Sperre halten) → Scan endet als fehlgeschlagen, Host markiert, Checkmk-Plugin-Ausgabe WARN; danach zurückbauen und erneut scannen → Markierung weg.
- Test-VMs Oracle Linux 10 und Leap 16 (über SSH, Befehle für Mike): `dnf config-manager --dump | grep installonly_limit` bzw. `systemctl is-enabled purge-kernels.service`; Ergebnis im Entwurf nachtragen. Stimmt die Annahme nicht → zurück zu Mike.
