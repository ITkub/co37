# Release B, Paket 3 - Windows-Installationsweg nachziehen

Kurzentwurf. Grundlage: die sieben zurueckgestellten Kleinigkeiten aus den
Gesamtpruefungen des signierten Installationswegs (K1-K7) und eine neue
Durchsicht des Zweigs vom 2026-12-02 (N1-N8). Freigegeben von Mike am
2026-12-02 mit den Werten 24 Stunden (N7) und 7 Tage (K2).

## Ziele

- **N1** Die Aufgabe `CO37Installation` laeuft auch im Akkubetrieb und
  bricht beim Umschalten auf Akku nicht ab. Anlegen per
  `Register-ScheduledTask` mit `New-ScheduledTaskSettingsSet
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries`, Ausfuehrung als
  SYSTEM, hoechste Rechte. Gemessen am 2026-12-02: per `schtasks` angelegt
  gilt `DisallowStartIfOnBatteries=True`, `StopIfGoingOnBatteries=True`.
- **N2** Abschluss einer Installation: das Aufraeumen kann den Bericht
  nicht mehr verhindern. `_install_aufraeumen` loescht `auftrag.json`
  zuerst und faengt `OSError` (protokolliert). Ein Fehler beim Schreiben
  der Neustartmarke verhindert den Bericht nicht. Ein liegengebliebenes,
  gesperrtes Altpaket haelt die naechste Installation nicht auf.
- **N3** `build_msi.py --nur-nutzlast VERZ` nimmt nur ein leeres oder nicht
  vorhandenes Verzeichnis an, sonst Abbruch ohne Loeschen.
- **N4** `tools/msi-inhalt.py` raeumt sein Arbeitsverzeichnis immer auf.
- **N5** Kein fester `C:\`-Pfad: msiexec ueber `_sys32()`, der
  Installationsordner aus `%ProgramFiles%`.
- **N6** Watcher ohne `release_key.pub` uebernimmt kein signiertes Paket
  (Ablehnung mit Grund im Protokoll).
- **N7** Staffelung: ein abgebrochener (`cancelled`) Pilotauftrag zaehlt
  wie ein gescheiterter; ein Host, der 24 Stunden lang immer wieder
  abgewiesen wird, faellt aus "offen" heraus, damit die Staffelung endet.
- **N8** Der Merker fuer den TLS-Rueckfall wird zurueckgesetzt, sobald eine
  Anfrage wieder ueber das Buendel durchgeht.
- **K1** Die installierte MSI-Fassung kommt aus der Registry
  (Uninstall-Eintrag des Produkts), `laufzeit.json` nur noch als Rueckfall.
  Nach 0/3010 wird die installierte Fassung zusaetzlich gegen die Fassung
  des Auftrags geprueft.
- **K2** Die Neustartmarke nach 3010 verfaellt bei unlesbarer Startzeit
  nach 7 Tagen (Aenderungszeit der Marke).
- **K4** Ein MSI, dessen `agent.py` aelter ist als der laufende Agent, wird
  nicht installiert.
- **K5** Ein unerwarteter Fehler bei der Uebernahme des signierten Pakets
  bricht nur die Uebernahme ab, nicht das Update.
- **K3, K6** README: TLS-Rueckfall (greift bei jedem TLS-Fehler, vertraut
  Buendel oder Systemspeicher, ersetzt `REQUESTS_CA_BUNDLE`) und
  Abschluss bei unlesbarem Aufgabenzustand (beim naechsten Start).
- **K7** Jede Pruefreihe schreibt als letzte Zeile `Reihe vollstaendig`.
  `run-tests.sh` wertet eine Reihe ohne diese Zeile als rot, auch bei
  Exitcode 0.

## Nicht-Ziele

- Keine automatische Ruecknahme einer gescheiterten Installation.
- Kein Umbau der Signaturkette.

## Messung

Auf dem Windows-Testhost (freigegeben): Aufgabe mit Akku-Einstellungen, Upgrade und
Reparatur mit einem Teststand ueber OPS01 (Versionsnummer ueber 0.52.3,
nicht veroeffentlicht), gesperrtes MSI beim Aufraeumen, Ablehnung eines
aelteren MSI.

## Ansaetze

- N1: `Register-ScheduledTask` (gewaehlt) statt `schtasks /XML` - kein
  XML-Bau, die Einstellungen sind benannt.
- K7: feste Schlusszeile je Reihe (gewaehlt) statt Zaehlen von
  Pruefzeilen - erkennt auch einen Abbruch nach einigen Pruefungen.
