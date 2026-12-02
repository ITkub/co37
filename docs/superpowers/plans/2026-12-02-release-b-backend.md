# Release B Paket 2 (Backend-Haertung) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fuenf Restpunkte der Sicherheitspruefung schliessen.

**Architecture:** Jeder Punkt bleibt in seinem Modul (checkmk.py, joblog.py, main.py, build_deb.py, crypto.py). Eine neue In-Prozess-Testreihe `haertung-b` (ohne laufendes Backend, wie `tests/jobstille-test.py`) prueft alle fuenf.

**Tech Stack:** Python 3, FastAPI/SQLModel, SQLite, POSIX sh.

**Spec:** `docs/superpowers/specs/2026-12-02-release-b-backend-design.md`

## Global Constraints

- Kein geheimer Wert in Log, Startprotokoll oder Pruefprotokoll.
- Audit-Aktion fuer die Umstellung: `crypto.klartext_verschluesselt`.
- Bereinigungsintervall Auftragsprotokolle: 24 Stunden (86400 s), monotone Uhr, Zeitpunkt vor dem Lauf setzen.
- `postrm` bei `purge`: nur `/etc/co37/agent.conf` loeschen, `/etc/co37` nur wenn leer.
- Keine internen Hostnamen, Commits als Michael Kuban ohne Zusatzzeilen, Kommentare deutsch.

## Review Focus

1. Checkmk-Hostname mit `"` und `\` ergibt gueltiges JSON mit genau diesem Wert.
2. Zwanzig gleichzeitige Abrufe eines Tokens mit `max_uses=3` ergeben genau drei Erfolge.
3. Ein abgelaufenes Token wird abgelehnt und geloescht, auch wenn `uses < max_uses`.
4. Start ohne `CO37_SECRET_KEY` mit Klartext in `cmk_secret`: Wert bleibt unveraendert, kein Absturz.
5. Klartext-Umstellung laeuft beim zweiten Start nicht erneut (kein doppelter Audit-Eintrag).

---

### Task 1: Checkmk-Filter und Bereinigung der Auftragsprotokolle

**Files:** Modify `backend/checkmk.py:157`, `backend/joblog.py`; Create `tests/haertung-b-test.py`; Modify `run-tests.sh` (Reihe `haertung-b`).

- [ ] **Step 1: Failing tests** (`tests/haertung-b-test.py`, Geruest wie `tests/jobstille-test.py`, eigene DB/Datenordner in tempdir)
  - Checkmk: `CheckmkClient._request` durch eine Ersatz-Koroutine ersetzen, die `params` mitschneidet; `get_host_state('a"b\\c')` aufrufen; `json.loads(params["query"])` == `{"op": "=", "left": "name", "right": 'a"b\\c'}`.
  - joblog: eine Datei `<LOG_DIR>/1.log` mit mtime 40 Tage zurueck anlegen; `joblog._letzte_bereinigung = None`; `joblog.append(2, "x")` -> `1.log` weg, `2.log` da. Danach neue alte Datei `3.log`, `append(2, "y")` -> `3.log` bleibt (Intervall). `_letzte_bereinigung` um 86401 s zurueckdrehen, `append` -> `3.log` weg.
- [ ] **Step 2: Rot** - `./run-tests.sh haertung-b`
- [ ] **Step 3: Umsetzen** - `json.dumps` in `get_host_state`; in joblog Modulvariable `_letzte_bereinigung: Optional[float] = None`, Konstante `PRUNE_INTERVAL = 86400`, Pruefung am Anfang von `append()` in try/except.
- [ ] **Step 4: Gruen** - `./run-tests.sh haertung-b`, `./run-tests.sh jobstille`
- [ ] **Step 5: Commit** `Checkmk-Filter per json.dumps, Auftragsprotokolle werden auch im Betrieb bereinigt`

### Task 2: Installations-Token atomar zaehlen

**Files:** Modify `backend/main.py` (`consume_install_token` ~1895); Test in `tests/haertung-b-test.py`.

- [ ] **Step 1: Failing tests**
  - Token mit `max_uses=3`, gueltig; 20 Threads rufen je mit eigener `Session(main.engine)` `consume_install_token` auf -> genau 3x True, `uses == 3` bzw. Zeile danach geloescht.
  - Abgelaufenes Token (`expires_at` in der Vergangenheit, `uses=0`) -> False, Zeile geloescht.
  - Unbekanntes Token und leerer String -> False.
  - Gueltiger Abruf setzt `last_used_at`.
- [ ] **Step 2: Rot** (der Gleichzeitigkeitstest muss vorher scheitern; falls er zufaellig gruen wird, die Zahl der Threads erhoehen und je Thread vor dem Schreiben kurz schlafen lassen ist NICHT erlaubt - stattdessen ruling im Ledger und Test als Regressionsschutz behalten).
- [ ] **Step 3: Umsetzen** - `update(InstallToken).where(token_hash == h, uses < max_uses, expires_at > now).values(uses=InstallToken.uses + 1, last_used_at=now, last_used_ip=...)`; `rowcount == 1` -> commit, True. Sonst Zeile suchen, falls vorhanden und abgelaufen/aufgebraucht loeschen, False.
- [ ] **Step 4: Gruen** - `./run-tests.sh haertung-b`, `./run-tests.sh installationsweg`, `./run-tests.sh roles`
- [ ] **Step 5: Commit** `Installations-Token: Abruf atomar zaehlen`

### Task 3: apt purge laesst backend.env stehen

**Files:** Modify `packaging/build_deb.py` (`POSTRM`); Test in `tests/haertung-b-test.py`.

- [ ] **Step 1: Failing test** - `POSTRM` aus `build_deb` laden, `/etc/co37` durch einen tempdir-Pfad ersetzen, `systemctl`-Zeilen bleiben (laufen nur mit `/run/systemd/system`); tempdir mit `agent.conf` und `backend.env` anlegen; `sh -c <skript> postrm purge` -> `agent.conf` weg, `backend.env` da. Zweiter Fall: nur `agent.conf` -> Ordner weg. `remove` -> nichts geloescht.
- [ ] **Step 2: Rot**
- [ ] **Step 3: Umsetzen** - `rm -f /etc/co37/agent.conf` und `rmdir /etc/co37 2>/dev/null || true`, Kommentar wie in `build_rpm.py`.
- [ ] **Step 4: Gruen** - `./run-tests.sh haertung-b`
- [ ] **Step 5: Commit** `deb: purge loescht nur agent.conf, backend.env bleibt`

### Task 4: Kein Klartext in verschluesselten Feldern

**Files:** Modify `backend/crypto.py` (`decrypt`), `backend/main.py` (Startlauf, neue Funktion `klartext_verschluesseln(session) -> int`); Test in `tests/haertung-b-test.py`.

- [ ] **Step 1: Failing tests**
  - `decrypt("klartext")` -> `""`; `decrypt(encrypt("x"))` -> `"x"`.
  - DB: Setting `cmk_secret="altgeheim"`, Benutzer mit `totp_secret="JBSWY3DPEHPK3PXP"`; `klartext_verschluesseln(session)` -> 2; beide Werte beginnen mit `enc:v1:`, `decrypt` liefert die alten Werte; zwei Audit-Eintraege `crypto.klartext_verschluesselt`, keiner enthaelt einen der Werte.
  - Zweiter Aufruf -> 0, keine neuen Audit-Eintraege.
  - Ohne `CO37_SECRET_KEY` (Umgebung voruebergehend leeren) -> 0, Werte unveraendert.
- [ ] **Step 2: Rot**
- [ ] **Step 3: Umsetzen** - `decrypt`: ohne Praefix `logger.error(...)` und `""`. `klartext_verschluesseln`: nur bei `is_configured()`; `cmk_secret` und alle `User` mit `totp_secret` ohne Praefix verschluesseln, je ein `audit(...)` mit Akteur `system`; Aufruf im Startlauf neben `joblog.prune()` in try/except mit Ausgabe der Anzahl.
- [ ] **Step 4: Gruen** - `./run-tests.sh haertung-b`, `./run-tests.sh totp`, `./run-tests.sh checkmk-anbindung`, danach Gesamtlauf `./run-tests.sh > /tmp/alle.log 2>&1`
- [ ] **Step 5: Commit** `Verschluesselte Felder: Klartext wird nicht mehr gelesen, Altbestand beim Start umgestellt`
