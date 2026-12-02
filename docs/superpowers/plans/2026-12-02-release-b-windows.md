# Release B Paket 3 (Windows-Installationsweg) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Die 15 Punkte K1-K7 und N1-N8 aus dem Entwurf umsetzen und auf dem Windows-Testhost messen.

**Architecture:** Aenderungen bleiben in ihren Modulen (agent/agent.py, update_watcher.py, backend/main.py, packaging/build_msi.py, tools/msi-inhalt.py, run-tests.sh, README.md). Tests erweitern die vorhandenen Reihen `installationsweg` und `agent-stand`; K7 fasst jede Reihe einmal an.

**Tech Stack:** Python 3, PowerShell (ScheduledTasks-Modul), Bash.

**Spec:** `docs/superpowers/specs/2026-12-02-release-b-windows-design.md`

## Global Constraints

- Aufgabenname bleibt `CO37Installation`, Ausfuehrung als SYSTEM (`S-1-5-18`), hoechste Rechte, Einstellungen `-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries`.
- K2: Verfall der Neustartmarke nach 7 Tagen (604800 s) Aenderungszeit, nur wenn die Startzeit unlesbar ist.
- N7: Abweisung "offen" seit 24 Stunden (86400 s) -> Host faellt aus der Staffelung.
- K7: Schlusszeile exakt `Reihe vollstaendig`.
- Keine internen Hostnamen in Repo-Dateien, Commits als Michael Kuban ohne Zusatzzeilen, Kommentare deutsch.
- Was in PowerShell-Skripte eingesetzt wird, ist entweder fest oder vorher geprueft (keine freien Zeichenketten aus Erklaerung oder Netz).

## Review Focus

1. Pfade mit Leerzeichen (`C:\Program Files\...`) in der Aufgabe und im msiexec-Aufruf.
2. Registry ohne Uninstall-Eintrag (alte Installation) - Rueckfall auf `laufzeit.json`, kein Absturz.
3. Watcher: Uebernahme scheitert -> Update laeuft trotzdem durch, Agenten bauen dann wie frueher ein eigenes MSI.
4. Staffelung: Pilot `cancelled`, Rest-Host dauerhaft offline.
5. Eine Pruefreihe, die mitten drin mit `sys.exit(0)` endet, wird rot.

---

### Task 1: Aufgabe akkufest, keine festen Pfade (N1, N5)
Files: `agent/agent.py` (`INSTALL_ORDNER`, `_MSIEXEC`, `installation_starten`), Test `tests/installationsweg-test.py`.
- [ ] Failing tests: das PowerShell-Skript fuer das Anlegen enthaelt `-AllowStartIfOnBatteries`, `-DontStopIfGoingOnBatteries`, `S-1-5-18` bzw. `SYSTEM`, `-RunLevel Highest`, `CO37Installation`; msiexec-Pfad kommt aus `_sys32`; Installationsordner aus `%ProgramFiles%` (Umgebungsvariable gesetzt auf einen Testpfad wird uebernommen); kein `schtasks /Create` mehr. Pfade gehen nicht als freier Text ins Skript, sondern ueber eine geprueft gequotete Form (einfache Hochkommata verdoppelt).
- [ ] Rot, umsetzen, gruen (`./run-tests.sh installationsweg`), commit `Installationsaufgabe laeuft auch im Akkubetrieb, Pfade aus dem System`.

### Task 2: Abschluss robust (N2, K2)
Files: `agent/agent.py` (`_install_aufraeumen`, `installation_abschliessen`, `install_neustart_grund`).
- [ ] Failing tests: Loeschen des MSI wirft `PermissionError` -> `installation_abschliessen` liefert trotzdem den Bericht, `auftrag.json` ist weg; Schreiben der Neustartmarke wirft `OSError` -> Bericht `done` trotzdem; Marke mit unlesbarer Startzeit und mtime 8 Tage alt -> entfernt, `None`; 6 Tage -> bleibt.
- [ ] Rot, umsetzen, gruen, commit `Installationsabschluss: Aufraeumen verhindert den Bericht nicht mehr, Neustartmarke verfaellt`.

### Task 3: Fassungen (K1, K4)
Files: `agent/agent.py` (`installierte_paketversion`, `install_art` bzw. Pruefung vor dem Start, Pruefung nach 0/3010).
- [ ] Failing tests: Registry-Abfrage (ueber `powershell`-Ersatz) liefert `0.52.5` -> diese Fassung, auch wenn `laufzeit.json` anderes sagt; leere Antwort -> Rueckfall `laufzeit.json`; nach 0 mit installierter Fassung != Auftragsfassung -> failed; Erklaerung mit `agent`-Fassung kleiner als `AGENT_VERSION` -> abgelehnt mit Grund.
- [ ] Rot, umsetzen, gruen, commit `Installation: Fassung aus der Registry, aelteres agent.py wird abgelehnt`.

### Task 4: TLS-Rueckfall-Merker (N8)
Files: `agent/agent.py` (`RUECKFALL_AKTIV` und Anfrageweg), Test `tests/agent-stand-test.py`.
- [ ] Failing test: Merker gesetzt, folgende Anfrage ueber das Buendel gelingt -> Merker False.
- [ ] Rot, umsetzen, gruen, commit `TLS-Rueckfall: Merker faellt zurueck, sobald das Buendel wieder traegt`.

### Task 5: Watcher (N6, K5)
Files: `update_watcher.py` (Uebernahme ~760-800, Aufruf in `do_update` ~1116), Test `tests/installationsweg-test.py` (`watcher_umgebung`).
- [ ] Failing tests: ohne `release_key.pub` -> keine Uebernahme, Grund im Protokoll; Ausnahme in der Uebernahme (z. B. `read_bytes` wirft) -> Update laeuft weiter, Paket nicht uebernommen.
- [ ] Rot, umsetzen, gruen, commit `Watcher: Paket nur mit Schluessel, Fehler bei der Uebernahme brechen das Update nicht ab`.

### Task 6: Staffelung (N7)
Files: `backend/main.py` (`_install_roll_weiter` ~5128).
- [ ] Failing tests: Pilotauftrag `cancelled` -> wie `failed`; Rest-Host, dessen Auftrag seit mehr als 24 h abgewiesen wird -> faellt heraus, Zustand erreicht `done`.
- [ ] Rot, umsetzen, gruen, commit `Staffelung: abgebrochener Pilot und dauerhaft abgewiesene Hosts beenden sie`.

### Task 7: Werkzeuge (N3, N4)
Files: `packaging/build_msi.py` (`--nur-nutzlast`), `tools/msi-inhalt.py` (`pruefe_msi`).
- [ ] Failing tests: `--nur-nutzlast` auf nicht leeres Verzeichnis -> Abbruch, Datei darin noch da; `pruefe_msi` hinterlaesst kein Arbeitsverzeichnis (auch im Fehlerfall).
- [ ] Rot, umsetzen, gruen, commit `Werkzeuge: kein Loeschen fremder Ordner, Temp wird aufgeraeumt`.

### Task 8: Pruefreihen belegen ihr Ende (K7)
Files: `run-tests.sh`, alle Reihen unter `tests/`, `tests/harness-test.py`.
- [ ] Failing test in `harness-test.py`: eine Reihe, die nach einer Pruefung `sys.exit(0)` ruft, wird von `run-tests.sh` rot gemeldet.
- [ ] Umsetzen: `run-tests.sh` verlangt die Schlusszeile; jede Reihe gibt sie als letzte Zeile aus (Python vor dem `sys.exit`, Node vor `process.exit`).
- [ ] Gesamtlauf gruen, commit `Pruefreihen belegen ihr Ende`.

### Task 9: Doku (K3, K6)
Files: `README.md`.
- [ ] Absatz TLS-Rueckfall und Abschluss bei unlesbarem Aufgabenzustand. Commit `README: TLS-Rueckfall und Abschluss der Installation`.

### Task 10: Messung auf dem Windows-Testhost
- [x] Teststand 0.52.4 (Zweig `teststand-0.52.4`, Stempel `3b9bc17`, nicht veroeffentlicht), MSI auf OPS01 gebaut (`2a90c963...`), signiert und per Upload eingespielt; der Watcher hat das signierte MSI uebernommen (SHA-256 gleich dem Bau). Gemessen am 2026-12-02:
  - Upgrade 0.52.1 -> 0.52.4 bei fehlender `cacert.pem` und gesperrtem Altpaket im Ordner (Auftrag 5512): `done`, `upgrade`; Registry `["0.52.4"]`; `cacert.pem` zurueck; Laufzeit "ok", `rueckfall: false` (N8).
  - Aufgabe waehrend der Installation: SYSTEM, `RunLevel=Highest`, `DisallowStartIfOnBatteries=False`, `StopIfGoingOnBatteries=False`, msiexec aus `C:\WINDOWS\System32`, Pfad mit Leerzeichen vollstaendig (N1, N5).
  - Gesperrtes Altpaket: beim Start und beim Aufraeumen nur protokolliert (WinError 32), Installation und Bericht liefen (I1, N2).
  - Agent 0.52.9, MSI 0.52.4 (Auftrag 5513): `failed` mit "Paket 0.52.4 ist aelter als der laufende Agent 0.52.9", nichts angelegt (K4).
  - Reparatur bei gleicher Fassung (Auftrag 5514): `done`, `reparatur`, `cacert.pem` gleich der Sicherung, kein Systemneustart.
  - Nicht live gemessen, durch Pruefreihen belegt: K2, K5, N3, N4, N6, N7, Review M1-M6.
- [x] Nebenbei auf OPS01 die Messung aus Paket 1 (Linux): Schalter an, Patchlauf 5515 entfernt genau `linux-image-6.12.43`, behaelt 6.12.118 (laufend) und 6.12.94; fehlerhafte Quellzeile -> Scan 5516 `failed`, Host markiert, neues Checkmk-Plugin WARN bei "CO-37 Agent Updates" und in der Sammelsicht; nach Entfernen der Zeile Scan 5517 `done`, Markierung weg. Die unter `/usr/lib/check_mk_agent/local/` installierte Kopie des Plugins ist alt und muss nach dem Release neu installiert werden.
