# Debian: Kernel-Updates anzeigen und installieren — Umsetzungsplan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Scan und Patchlauf auf Debian und Ubuntu nehmen Updates mit, die neue Pakete nachziehen, und der Scan meldet die tatsächlich neue Version.

**Architecture:** `apt_upgrade_verb()` liefert auf Debian/Ubuntu `upgrade --with-new-pkgs`, auf Proxmox weiter `dist-upgrade`; Scan und Patchlauf lesen es von dort. Die Auswertung der `Inst`-Zeilen wird eine eigene Funktion, die beide Zeilenformen kennt.

**Tech Stack:** Python 3 (Agent), Prüfreihe `tests/paketmanager-test.py` ohne Backend und Netz.

**Spec:** `docs/superpowers/specs/2026-11-30-debian-kernel-updates-design.md`

## Global Constraints

- Kein `dist-upgrade` und kein `autoremove` auf Debian/Ubuntu.
- Proxmox VE bleibt bei `dist-upgrade`; dnf, yum, zypper unverändert.
- Das Verb hat genau eine Quelle: `apt_upgrade_verb()`.
- In den `sh -c`-Befehl gelangen nur feste Zeichenketten, keine Eingabe von außen.
- Commits als Michael Kuban, ohne Trailer; keine internen Hostnamen mit Präfix in Repo-Dateien.

## Review Focus

1. Upgrade-Zeile `Inst name [alt] (neu Quelle [arch])` — neue Version ist die in runden Klammern.
2. Neuinstallation `Inst name (neu Quelle [arch])` ohne eckige Klammer — dieselbe Version wird gemeldet.
3. Zeile mit Zusatz am Ende (`… []`, wie apt sie bei zurückgestellten Abhängigkeiten schreibt) — kein Absturz, Version richtig.
4. Proxmox bekommt nie `--with-new-pkgs`, Debian nie `dist-upgrade` — im Scan **und** im Patchlauf.
5. Sicherheitskennung und `requires_reboot` für den neuen Kernel bleiben erhalten.

---

### Task 1: Verb, Versionsauswertung, Scan und Patchlauf

**Files:**
- Modify: `agent/agent.py` (`apt_upgrade_verb`, `scan_linux` apt-Zweig, neue Funktion `apt_inst_zeile`)
- Test: `tests/paketmanager-test.py` (neuer Abschnitt vor der Schlusszeile `print(f"\nFehler: {fails}")`)

**Interfaces:**
- Produces: `apt_upgrade_verb() -> str` — `"upgrade --with-new-pkgs"` oder `"dist-upgrade"`.
- Produces: `apt_inst_zeile(line: str) -> tuple[str, str] | None` — `(name, neue_version)` oder `None`, wenn die Zeile keine `Inst`-Zeile ist.

- [ ] **Step 1: Failing tests schreiben** (Abschnitt `--- apt: neue Pakete und Versionen ---`)

```python
# Echte Ausgabe vom Debian-13-Testhost, 2026-11-30
APT_NEU = ("Inst linux-image-6.12.118+deb13-amd64 (6.12.118-1 "
           "Debian-Security:13/stable-security [amd64])")
APT_UPG = ("Inst linux-image-amd64 [6.12.94-1] (6.12.118-1 "
           "Debian-Security:13/stable-security [amd64])")
check("Upgrade-Zeile: neue Version aus runden Klammern",
      agent.apt_inst_zeile(APT_UPG) == ("linux-image-amd64", "6.12.118-1"))
check("Neuinstallation: Version ohne eckige Klammer",
      agent.apt_inst_zeile(APT_NEU) == ("linux-image-6.12.118+deb13-amd64", "6.12.118-1"))
check("Zusatz am Ende stoert nicht",
      agent.apt_inst_zeile(APT_UPG + " []") == ("linux-image-amd64", "6.12.118-1"))
check("Conf-Zeile ist keine Inst-Zeile",
      agent.apt_inst_zeile(APT_UPG.replace("Inst", "Conf", 1)) is None)
```

Dazu, mit `agent.is_proxmox` auf `False` bzw. `True` gesetzt (wie die zypper-Prüfungen, mit `try/finally` zurück):
- `apt_upgrade_verb()` == `"upgrade --with-new-pkgs"` bzw. `"dist-upgrade"`.
- `scan_linux()` mit `agent.paketmanager = lambda: "apt"` und einem `agent.run`, das Aufrufe mitschreibt und für den `sh -c`-Aufruf `(0, APT_NEU + "\n" + APT_UPG)` liefert: der Befehl enthält `upgrade --with-new-pkgs` (Debian) bzw. `dist-upgrade` und nicht `--with-new-pkgs` (Proxmox); Ergebnis zwei Einträge, beide `new_version == "6.12.118-1"`, `is_security` und `requires_reboot` wahr.
- `patch_linux(_Sink())` mit mitschreibendem `run_streaming`: der Installationsbefehl endet auf `-y … upgrade --with-new-pkgs` (Debian, kein `dist-upgrade` darin) bzw. `dist-upgrade` (Proxmox).

- [ ] **Step 2: Rot sehen**

Run: `python3 tests/paketmanager-test.py 2>&1 | tail -15`
Expected: Abbruch mit `AttributeError: … apt_inst_zeile` oder FEHLER-Zeilen zu Verb und Version; danach `Fehler: N` mit N > 0.

- [ ] **Step 3: Umsetzen in `agent/agent.py`**

- `apt_upgrade_verb()` gibt `"upgrade --with-new-pkgs"` statt `"upgrade"`; Docstring nennt Grund (neue Abhängigkeiten ja, Entfernen nein) und den Befund vom 2026-11-30.
- `apt_inst_zeile()` über einen Ausdruck `^Inst (\S+)(?: \[[^\]]*\])? \(([^\s)]+)`.
- `scan_linux()` nutzt `apt_inst_zeile()`; übrige Felder unverändert (`is_security` aus `"security" in line.lower()`, `requires_reboot` über die Präfixliste).
- `patch_linux()` braucht nur die bestehende `verb`-Nutzung; die Meldung „Proxmox VE erkannt" bleibt an `verb == "dist-upgrade"`.

- [ ] **Step 4: Grün sehen, ganze Reihe und ganze Suite**

Run: `python3 tests/paketmanager-test.py 2>&1 | tail -3`
Expected: `Fehler: 0`
Run: `./run-tests.sh > /tmp/suite.log 2>&1; tail -5 /tmp/suite.log`
Expected: alle Reihen bestanden.

- [ ] **Step 5: Mutationen**

Je einzeln zurückdrehen, Reihe muss rot werden: (a) Verb wieder `"upgrade"`; (b) `apt_inst_zeile` nimmt wieder das dritte Feld; (c) Proxmox-Zweig liefert `"upgrade --with-new-pkgs"`.

- [ ] **Step 6: Commit**

```bash
git add agent/agent.py tests/paketmanager-test.py docs/superpowers/specs/2026-11-30-debian-kernel-updates-design.md docs/superpowers/plans/2026-11-30-debian-kernel-updates.md
git commit -m "Agent: apt nimmt neue Abhaengigkeiten mit (Kernel-Updates), Scan meldet die neue Version"
```

### Task 2: Messung auf dem Debian-Testhost (nach dem Release)

Kein Code. Nach dem Einspielen von 0.52.3: Scan auf dem Server zeigt beide Kernelpakete mit 6.12.118-1; Patchlauf (nur mit Mikes Ja) installiert sie ohne `Remv`; danach meldet der Host „Neustart steht aus"; Mike startet neu; der folgende Scan ist leer. Ergebnis in `offene-punkte.md`.
