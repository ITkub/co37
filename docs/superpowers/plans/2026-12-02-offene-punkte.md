# Offene Punkte nach 0.53.0 — Plan

**Goal:** Die nach 0.53.0 offenen Punkte als Release 0.54.0 abarbeiten.

**Architecture:** Agent wertet Codes von dnf und zypper aus und meldet
einen gescheiterten Nachlauf-Scan. Das Backend markiert den Host in zwei
weiteren Fällen, der Nachschlag nimmt in Bereichsketten die Werte des
Bereichs, und die Rückfrage „alle an“ nennt wartende Hosts.

**Tech Stack:** Python 3.13 (Backend FastAPI/SQLModel, Agent), Vanilla JS,
Prüfreihen `tests/*-test.py|js` über `./run-tests.sh`.

**Spec:** `docs/superpowers/specs/2026-12-02-offene-punkte-design.md`

## Global Constraints

- Commits als Michael Kuban <michael.kuban@itkub.de>, ohne Hinweis auf
  Werkzeuge; keine internen Hostnamen mit Präfix in Repo-Dateien.
- Jede Prüfreihe endet mit `print("Reihe vollstaendig")`.
- Schema bleibt 27 (keine neue Spalte).
- Fehlertexte im Agenten auf Deutsch, Format wie apt:
  `"<werkzeug>-Scan fehlgeschlagen (Code N): <letzte Zeilen>"`.

## Review Focus

1. dnf `check-update` mit Code 100 und leerer Sicherheitsliste ist kein
   Fehler.
2. zypper `list-updates` mit 106 (Quelle übersprungen) liefert die übrigen
   Updates und warnt nur.
3. Ein gepufferter Patchbericht mit `nachlauf_fehlgeschlagen` nach einem
   neueren erfolgreichen Scan markiert nicht.
4. Ein Bereich, der nach Eröffnung der Kette gelöscht wurde: Nachschlag
   nimmt die Hostwerte, kein Absturz.
5. Ein wartender Scan, der verfällt, markiert nicht.

---

### Task 1: dnf- und zypper-Scan melden Fehler

**Files:** Modify `agent/agent.py` (`scan_linux`, `scan_zypper`,
`_zypper_sicherheitspakete`); Test `tests/paketmanager-test.py`.

- [ ] Prüfungen (neben `_scan_mit`, Attrappe für `paketmanager()` = dnf/zypper):
  - dnf Haupt 100 + Sicherheit 0 → Liste; Haupt 0 → leere Liste;
    Haupt 1 → `RuntimeError` mit „dnf-Scan fehlgeschlagen (Code 1)“;
    Sicherheit 1 → `RuntimeError`.
  - zypper list-updates 0 und 100 → Liste; 106 → Liste + Warnung;
    4 → `RuntimeError` „zypper-Scan fehlgeschlagen (Code 4)“; refresh 4 →
    nur Warnung; Trockenlauf 7 → `RuntimeError`; Trockenlauf 102 → kein Fehler.
- [ ] Rot sehen. Umsetzen. Grün. `./run-tests.sh paketmanager`.

### Task 2: Kernel aufräumen — Inst/Conf und Protokollzeile

**Files:** `agent/agent.py` (`kernel_aufraeumen`); Test `tests/paketmanager-test.py`.

- [ ] Prüfungen: Simulation mit `Inst foo` → Abbruch, kein purge; mit
  `Conf bar` (nicht in Liste) → Abbruch; vor bestandener Simulation keine
  Zeile mit „entferne “; danach genau eine.
- [ ] Rot, umsetzen, grün.

### Task 3: Nachlauf-Scan gescheitert → Vermerk im Patchbericht

**Files:** `agent/agent.py` (`handle_job`, Zweig patch); `backend/main.py`
(Auftragsbericht, neben der Scan-Markierung); Tests
`tests/paketmanager-test.py` (`_job`), `tests/heartbeat-plan-test.py` oder
neue Reihe `tests/offene-punkte-test.py`.

- [ ] Agent: wirft `do_scan` im Nachlauf, tragen alle folgenden
  Patchberichte `result["nachlauf_fehlgeschlagen"] = True`; sonst fehlt der
  Schlüssel.
- [ ] Backend: Patchbericht mit `nachlauf_fehlgeschlagen is True` setzt
  `pruefung_fehlgeschlagen`, wenn `job.started_at or job.created_at` nach
  `host.last_scan` liegt (gleiche Regel wie beim Scan).
- [ ] Prüfungen für beide Seiten inkl. Review Focus 3.

### Task 4: Serverseitig abgebrochener Scan markiert den Host

**Files:** `backend/scheduling.py` (`auftraege_aufraeumen`, Schleife über
laufende Aufträge); Test in `tests/offene-punkte-test.py`.

- [ ] Laufender Scan, vom Server abgebrochen (Neustart / verstummt /
  Höchstlaufzeit) → `host.pruefung_fehlgeschlagen = True`. Wartender Scan,
  verfallen → nicht (Review Focus 5). Laufender Patch abgebrochen → nicht.

### Task 5: Nachschlag nimmt in Bereichsketten die Werte des Bereichs

**Files:** `backend/scheduling.py` (Nachschlag-Zweig); Test
`tests/offene-punkte-test.py`.

- [ ] `_ketten_bereich` liefert Bereich und `session.get(Area, id)` existiert
  → `reboot_if_needed = area.patch_auto_reboot`,
  `downtime_minutes = area.downtime_minutes`; sonst Hostwerte. Prüfung mit
  Host auto_reboot False / Bereich True und umgekehrt, plus gelöschter
  Bereich (Review Focus 4).

### Task 6: Rückfrage „alle an“ nennt wartende Hosts

**Files:** `backend/main.py` (`kernel_aufraeumen_stand`), `frontend/app.js`
(`kernelAufraeumenKlick`), `frontend/i18n.js` (falls Text angepasst);
Tests `tests/kernel-aufraeumen-test.py`, `tests/frontend-test.js`.

- [ ] Stand liefert `aus_wartend` (Liste, nach Hostname). Rückfrage nennt
  `aus` + `aus_wartend`; ohne beide keine Rückfrage.

### Task 7: Schwache Prüfungen härten

**Files:** `tests/kernel-aufraeumen-test.py`, `tests/frontend-test.js`.

- [ ] Je Prüfung aus Release B Paket 1 (Wechsel an/aus im Frontend,
  Audit-Text an/aus, Wiederherstellen, Zurücksetzen) eine Mutation
  benennen, anwenden, rot sehen; wo grün bleibt, Prüfung schärfen.
  Mutationen im Ledger festhalten.

### Task 8: CI-Actions, Doku, Version

**Files:** `.github/workflows/tests.yml`, `README.md`,
`packaging/checkmk/CHECKMK-MONITORING.md` (falls 2.3-Befund).

- [ ] `actions/checkout@v6`, `actions/setup-python@v6` (Release-Seiten
  vorher lesen).
- [ ] README: Scanfehler auch bei dnf/zypper; Kernel unter dnf/zypper
  (Messwert eintragen, sobald gemessen).

### Task 9: Messungen

- [ ] Checkmk Raw 2.3 im Wegwerf-Container auf PVE02: Site anlegen,
  Automationsbenutzer, CO-37-Anbindung gegen eine Kopie des Backends
  (nicht OPS01-Produktion umstellen), Hostliste, Downtime setzen/löschen.
  Container löschen.
- [ ] Nach dem Release: dnf/zypper-Scanfehler mit kaputter Quelle auf den
  RPM-VMs, Kernelzahl dort.

### Task 10: Gesamtprüfung und Übergabe

- [ ] Ganze Suite grün, Gesamtprüfung über den Zweig, Diff auf Secrets,
  Injection, Validierung. Patches an Mike.
