# Checkmk ausblenden Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ohne angebundenes Checkmk verschwinden alle Checkmk-Bedienelemente; leere URL beim Speichern trennt Checkmk.

**Architecture:** Das Backend meldet `checkmk_angebunden` in `/api/v1/me` und loescht beim Speichern mit leerer URL alle `cmk_*`-Einstellungen. Die Oberflaeche setzt danach eine Klasse `ohne-cmk` am `body`; CSS blendet alle mit `nur-cmk` markierten Stellen aus. Neustart-Auftraege schicken ohne Checkmk `set_downtime: false` (das Backend macht daraus `skip_downtime`). Geplante Patch-Neustarts ohne Checkmk-Ziel laufen kuenftig ohne Downtime (Task 3); Handauftraege bleiben wie sie sind.

**Tech Stack:** FastAPI/SQLModel (backend/main.py), Vanilla-JS (frontend/app.js, index.html, i18n.js), Tests: Python-HTTP-Reihen gegen das Testbackend, Node-Frontendtest mit DOM-Attrappe.

**Spec:** `docs/superpowers/specs/2026-12-02-checkmk-ausblenden-design.md`

## Global Constraints

- Feldname in `/api/v1/me`: `checkmk_angebunden` (bool). Wahr genau dann, wenn `get_checkmk(session) is not None`.
- Trennen: `POST /api/v1/checkmk/config` mit `payload.url.strip() == ""` loescht die Setting-Zeilen `cmk_url`, `cmk_site`, `cmk_user`, `cmk_secret`, `cmk_verify_ssl`; Audit-Aktion `checkmk.getrennt`; Antwort `{"configured": False}`. Admin-Pflicht und die Pruefung `is_configured()` (500 ohne `CO37_SECRET_KEY`) stehen weiter davor.
- `checkmk_hosts` an Hosts und Bereichen wird beim Trennen NICHT angefasst.
- Backend-Neustartfreigabe (`agent_pre_reboot`) aendert sich nur fuer Auftraege mit `params.scheduled` (Task 3); Handauftraege bleiben unveraendert.
- Der Reiter Checkmk in den Einstellungen (`tabCmk`) bleibt immer sichtbar.
- Klasse am body: `ohne-cmk`; Markierungsklasse: `nur-cmk`.
- i18n-Schluessel neu: `msg.cmk_disconnected` - en "Checkmk disconnected", de "Checkmk getrennt"; in jeder Sprache, die `I18N` fuehrt.
- Keine internen Hostnamen in Code, Tests oder Kommentaren. Commits als Michael Kuban, ohne Zusatzzeilen.
- Tests einzeln je Reihe: `./run-tests.sh <reihe>`.

## Review Focus

1. URL nur aus Leerzeichen (`"   "`) trennt wie eine leere URL.
2. Benutzer mit Neustart-Recht (kein Admin) sieht ohne Checkmk keinen Downtime-Haken - der Zustand kommt aus `/me`, nicht aus dem admin-only `CMK_STATUS`.
3. Nach dem Trennen verschwinden die Stellen ohne Neuladen der Seite; nach erneutem Verbinden erscheinen sie wieder.
4. Hostliste: Kopfzeile und Datenzeilen behalten dieselbe Spaltenzahl (getrennte Raster), sonst verrutschen die Spalten.
5. `rebootArea` schickt ohne Checkmk `set_downtime: false`, sonst blockiert eine noch hinterlegte Bereichs-Verknuepfung den Neustart.

---

### Task 1: Backend - Feld in /me und Trennen

**Files:**
- Modify: `backend/main.py` (`set_checkmk_config` ab ~5509, `whoami` ~6523)
- Create: `tests/checkmk-anbindung-test.py`
- Modify: `run-tests.sh` (Reihe `checkmk-anbindung` in die Liste, vor `roles`)

**Interfaces:**
- Produces: `GET /api/v1/me` -> `{..., "checkmk_angebunden": bool}`; `POST /api/v1/checkmk/config {"url": ""}` -> `200 {"configured": false}`.

- [ ] **Step 1: Failing test schreiben** (`tests/checkmk-anbindung-test.py`, Geruest wie `tests/kernel-aufraeumen-test.py`: `B`, `ADM`, `check`, `call`; Datenbankpfad aus `CO37_TEST_DB`, Zugriff per `sqlite3`; Secret verschluesselt ueber `backend/crypto.py` mit `os.environ["CO37_SECRET_KEY"] = "testsecret"` - derselbe Wert, den `run-tests.sh` dem Backend gibt)

Pruefungen, in dieser Reihenfolge:
- `GET /api/v1/me` -> `checkmk_angebunden is False` (frisch).
- Setting-Zeilen `cmk_url="https://cmk.example"`, `cmk_site="s"`, `cmk_user="u"` direkt schreiben, ohne Secret -> `checkmk_angebunden is False`.
- `cmk_secret = encrypt("geheim")` dazu -> `checkmk_angebunden is True`.
- `POST /api/v1/checkmk/config {"url": "   ", "site": "x", "user": "y", "secret": ""}` (Admin) -> 200, Antwort `{"configured": False}`.
- Danach: keine der fuenf Setting-Zeilen mehr in der Datenbank; `checkmk_angebunden is False`.
- `GET /api/v1/audit` enthaelt einen Eintrag mit Aktion `checkmk.getrennt`.
- Zweites Trennen ohne Konfiguration -> ebenfalls 200 `{"configured": False}` (kein Fehler).
- Ende: Datenbank ohne `cmk_*`-Zeilen hinterlassen.

- [ ] **Step 2: Reihe eintragen und rot laufen lassen**

Run: `./run-tests.sh checkmk-anbindung`
Expected: FEHLER bei `checkmk_angebunden` (Feld fehlt) und beim Trennen (400 "andere Adresse").

- [ ] **Step 3: Implementieren**
- `whoami`: `"checkmk_angebunden": get_checkmk(session) is not None` mit kurzem Kommentar (fuer jede Rolle, nur Anzeige).
- `set_checkmk_config`: direkt nach der `is_configured()`-Pruefung: ist `payload.url.strip()` leer, die fuenf Zeilen per `session.get(Setting, key)` loeschen, `audit(session, who.name, "checkmk.getrennt", "Checkmk-Anbindung entfernt", request)`, commit, `return {"configured": False}`.

- [ ] **Step 4: Gruen**

Run: `./run-tests.sh checkmk-anbindung`, danach `./run-tests.sh roles` und `./run-tests.sh eingaben`
Expected: alle ohne FEHLER.

- [ ] **Step 5: Commit** `Checkmk: Anbindung in /me melden, leere URL trennt`

### Task 2: Oberflaeche - Ausblenden, Dialoge, Trennen

**Files:**
- Modify: `frontend/index.html`, `frontend/app.js`, `frontend/i18n.js`
- Test: `tests/frontend-test.js`

**Interfaces:**
- Consumes: `ME.checkmk_angebunden` aus Task 1.
- Produces: `cmkAngebunden() -> boolean` (`!!(ME && ME.checkmk_angebunden)`), `checkmkSichtbarkeit() -> void` (setzt/entfernt `ohne-cmk` an `document.body`).

- [ ] **Step 1: Failing tests** in `tests/frontend-test.js` (neuer Block `=== Checkmk ausblenden ===`; DOM-Attrappe: `document.body` bekommt ein `classList` wie die Elemente; Exporte `cmkAngebunden`, `checkmkSichtbarkeit`, `editHost`, `rebootArea` ergaenzen, jeweils mit `typeof`-Absicherung wie bei `kernelSchalterZeigen`)

Pruefungen:
- HTML: `nur-cmk` steht am Host-Reiter `data-htab="htCmk"`, am Reiter `data-htab="htDt"`, an der Zeile des Haken `rbDowntime` (neue id `rbDtRow`), an der Beschriftung von `rbDtMin`, an `plDtRow`, am Abschnitt mit `aCmkSearch`. Der Einstellungs-Reiter Checkmk traegt KEIN `nur-cmk`.
- CSS: Regel `.ohne-cmk .nur-cmk{display:none` und eine Rasterregel fuer `.ohne-cmk .rack-head,.ohne-cmk .unit` mit sieben statt acht Spalten (die Spalte `minmax(130px,1fr)` faellt weg); `.ohne-cmk .unit>.cmk` und die Kopfzelle der Checkmk-Spalte ausgeblendet. Die Kopfzelle aus `renderRackHead()` fuer `rack.checkmk` traegt die Klasse `cmk`.
- `setMe({checkmk_angebunden:false}); checkmkSichtbarkeit()` -> body hat `ohne-cmk`; mit `true` -> nicht.
- `rebootHost` ohne Checkmk (Host mit `checkmk_hosts:["x"]`): `rbDowntime.checked === false`, `rbWarn` leer; Absenden (`rbGo`) schickt `set_downtime:false` (fetch abfangen wie im Kernel-Block).
- `rebootHost` mit Checkmk, Host ohne Verknuepfung: Zeile `rbDtRow` hat `style.display === "none"`, Haken aus, `rbWarn` enthaelt den Text von `reboot.no_link`; Absenden schickt `set_downtime:false`.
- `rebootHost` mit Checkmk und Verknuepfung: Zeile sichtbar, Haken an.
- Zeitplan (`editHost` + `plSet`): ohne Checkmk `plDowntime.checked === false`, `plHint` leer, Auftrag mit `set_downtime:false`; mit Checkmk ohne Verknuepfung `plDtRow` verborgen, Auftrag `set_downtime:false`.
- `rebootArea` ohne Checkmk schickt `set_downtime:false`, mit Checkmk `true`.
- `cSave` mit leerer URL zeigt `msg.cmk_disconnected` (nicht `msg.cmk_connected`) und liest danach `/api/v1/me` neu.
- i18n: `msg.cmk_disconnected` in jeder Sprache von `I18N`.

- [ ] **Step 2: Rot**

Run: `./run-tests.sh frontend`
Expected: FEHLER in den neuen Pruefungen.

- [ ] **Step 3: Implementieren**
- index.html: Klassen/ids wie oben, CSS-Regeln im Stylesheet neben `.rack-head,.unit`. Im schmalen Layout (`max-width:1000px`) reicht das Ausblenden der `.cmk`-Zelle.
- app.js: `cmkAngebunden()`, `checkmkSichtbarkeit()`; Aufruf nach jedem Laden von `ME` im Startlauf (`startApp`) und nach Speichern/Trennen in `cSave`. `rebootHost` und `editHost`/`plSet`: `dtMoeglich = cmkAngebunden() && hasDt(h)`; Zeile nur sichtbar, wenn `cmkAngebunden() && hasDt(h)`; Hinweis leer ohne Checkmk, `no_link`-Hinweis mit Checkmk ohne Verknuepfung; `set_downtime` = Hakenwert nur bei sichtbarer Zeile, sonst `false`. `rebootArea`: `set_downtime: cmkAngebunden()`. `cSave`: bei leerer URL Meldung `msg.cmk_disconnected`, sonst wie bisher; danach `ME = await api("GET","/api/v1/me")`, `checkmkSichtbarkeit()`, `render()`.
- i18n.js: `msg.cmk_disconnected` in allen Sprachen.

- [ ] **Step 4: Gruen**

Run: `./run-tests.sh frontend`, `./run-tests.sh i18n`, `./run-tests.sh i18n-guard`
Expected: ohne FEHLER.

- [ ] **Step 5: Gesamtlauf**

Run: `./run-tests.sh > /tmp/alle.log 2>&1; tail -20 /tmp/alle.log`
Expected: keine FEHLER, Gesamtzahl hoeher als 3170.

- [ ] **Step 6: Commit** `Oberflaeche: Checkmk-Stellen nur bei angebundenem Checkmk`

### Task 3: Automatischer Neustart nach geplantem Patch ohne Checkmk-Ziel

**Files:**
- Modify: `backend/main.py` (`agent_pre_reboot`, nach dem `skip_downtime`-Zweig ~3745)
- Modify: `frontend/app.js` (`upRebootHint` in `editHost`), `frontend/i18n.js` (`plan.reboot_no_link_hint` in allen Sprachen)
- Create: `tests/neustart-ohne-checkmk-test.py` (In-Prozess wie `tests/agent-stand-test.py`: eigene DB per `CO37_DB`, `CO37_SECRET_KEY`, `starlette.testclient.TestClient(main.app)`, Host per Enroll + Freigabe, Auftrag direkt in die DB)
- Modify: `run-tests.sh` (Reihe `neustart-ohne-checkmk`), `tests/frontend-test.js`

**Interfaces:**
- Consumes: `get_checkmk`, `has_downtime_target` (vorhanden); `cmkAngebunden()` aus Task 2.

- [ ] **Step 1: Failing tests** (`tests/neustart-ohne-checkmk-test.py`; Host mit `auto_reboot`/Wartungsfenster so, dass Richtlinie und Fenster passieren; Auftrag `JobType.patch`, `params={"scheduled": True, "reboot_if_needed": True, "downtime_minutes": 30}`; Aufruf `POST /api/v1/agent/pre-reboot?job_id=<id>` mit `X-Agent-Token`)
- ohne Checkmk-Einstellungen: `approved is True`, `downtime_set is False`, Auftragsprotokoll enthaelt "kein Checkmk angebunden".
- ohne Checkmk, Host mit `checkmk_hosts=["x"]` (Rest nach Trennen): ebenfalls freigegeben.
- Checkmk-Einstellungen vollstaendig (Secret verschluesselt), Host ohne Verknuepfung: `approved is True`, Protokoll "keine Checkmk-Verknuepfung".
- Bereichsauftrag (`source_area_id` auf Bereich ohne Verknuepfung, Checkmk angebunden): freigegeben.
- Gegenprobe Handauftrag: `params={"manual": True, "downtime_minutes": 30}` ohne `allow_without_downtime`, Checkmk angebunden, Host ohne Verknuepfung -> `approved is False` (unveraendert).
- Gegenprobe Ziel vorhanden: Checkmk angebunden, Host mit `checkmk_hosts=["x"]`, `main.downtime_targets` per Ersatzfunktion `CheckmkError` werfen lassen -> `approved is False` (unveraendert).

Frontend-Test: `editHost` ohne Checkmk -> `upRebootHint` ohne Checkmk-Text; mit Checkmk ohne Verknuepfung -> Text von `plan.reboot_no_link_hint`, der nicht mehr "unterbleibt" bzw. "does not happen" enthaelt.

- [ ] **Step 2: Rot** - `./run-tests.sh neustart-ohne-checkmk`, `./run-tests.sh frontend`; Expected: FEHLER bei den Freigaben bzw. beim Hinweis.

- [ ] **Step 3: Implementieren** - in `agent_pre_reboot` direkt nach dem `skip_downtime`-Zweig: ist `job.params.get("scheduled")` wahr und `get_checkmk(session) is None` bzw. `not has_downtime_target(dt_source)`, Protokollzeile anhaengen, commit, `{"approved": True, "downtime_set": False, "reason": ...}` zurueck. `get_checkmk` dabei nur einmal aufrufen und das Ergebnis weiterverwenden, wo der bestehende Code es danach braucht. Frontend: `upRebootHint` ohne Checkmk nur den Wartungsfenster-Teil; Texte `plan.reboot_no_link_hint` neu: de "Ohne Checkmk-Verknüpfung wird ohne Downtime neu gestartet. Das Monitoring schlägt beim Neustart Alarm.", en "Without a Checkmk link the restart happens without a downtime. The monitoring will raise an alarm during the restart."

- [ ] **Step 4: Gruen** - beide Reihen, dann `./run-tests.sh reboot-report` und der Gesamtlauf; Expected: ohne FEHLER.

- [ ] **Step 5: Commit** `Geplanter Patch: Neustart ohne Checkmk-Ziel ohne Downtime freigeben`
