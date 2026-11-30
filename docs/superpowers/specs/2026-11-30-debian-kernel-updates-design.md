# Debian: Kernel-Updates anzeigen und installieren — Entwurf

Stand 2026-11-30, freigegeben von Mike. Kleine Änderung, kurzer Entwurf.

## Anlass

Auf einem Debian-13-Server zeigt `apt list --upgradable` ein
Sicherheitsupdate für `linux-image-amd64` (6.12.94-1 → 6.12.118-1), die
Oberfläche zeigt nichts. Der Agent simuliert auf Debian und Ubuntu
`apt-get -s upgrade`. `upgrade` hält Pakete zurück, die ein **neues** Paket
nachziehen — das neue Kernel-Metapaket braucht
`linux-image-6.12.118+deb13-amd64`. Folge: CO-37 zeigt und installiert
Kernel-Updates auf Debian und Ubuntu nie.

Nebenbefund in derselben Funktion: `scan_linux()` liest bei einem Upgrade
das dritte Feld der Zeile `Inst name [alt] (neu …)` und meldet damit die
**alte** Version als neue. Betrifft jedes apt-Update.

## Ziele

- Scan und Patchlauf auf Debian und Ubuntu nehmen Updates mit, die neue
  Pakete nachziehen (Kernel und alles andere dieser Art).
- Der Scan meldet die tatsächlich neue Version.

## Nicht-Ziele

- Kein `dist-upgrade` auf Debian und Ubuntu: es darf Pakete entfernen,
  mit `-y` ohne Rückfrage.
- Kein `autoremove`. Alte Kernel bleiben liegen wie bisher.
- Proxmox VE bleibt bei `dist-upgrade`.
- Keine Änderung an dnf, yum, zypper.

## Ansätze

1. **`upgrade --with-new-pkgs`** (gewählt). Neue Abhängigkeiten ja,
   Entfernen nein. Gibt es seit apt 1.1; auf Debian 13 (apt 3.0.4) mit
   Simulation gemessen: genau die zwei Kernelpakete, kein `Remv`.
2. `dist-upgrade` wie auf Proxmox. Verworfen: entfernt im Zweifel Pakete.
3. Kernel-Metapakete gezielt mit `apt-get install` nachziehen. Verworfen:
   deckt nur den Kernel ab und braucht eine Namensliste je Distribution.

## Festgelegt

- Das Verb kommt weiter aus **einer** Stelle, `apt_upgrade_verb()`, damit
  Scan und Patchlauf gleich bleiben.
- Die Neustarterkennung bleibt unverändert; sie erkennt auf Debian einen
  neueren Kernel in `/boot` (`_debian_neuerer_kernel_reason`). Nach dem
  Patchlauf auf dem Testhost wird gemessen, dass sie greift.
- Version 0.52.3.

## Dem Umsetzer überlassen

- Form der Rückgabe von `apt_upgrade_verb()` (Zeichenkette mit Option oder
  Liste), solange beide Aufrufer dieselbe Quelle nutzen und keine Eingabe
  von außen in den Shell-Befehl gelangt.
- Wie die Versionsauswertung die beiden Zeilenformen (`Inst name (neu …)`
  und `Inst name [alt] (neu …)`) unterscheidet.
