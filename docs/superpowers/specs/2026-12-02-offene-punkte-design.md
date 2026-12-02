# Offene Punkte nach 0.53.0 — Entwurf

Stand 2026-12-02, freigegeben am selben Tag. Ziel ist ein Release 0.54.0,
das die nach Release B offenen Punkte abarbeitet.

## Warum

Nach 0.53.0 blieben Punkte offen, die einzeln klein sind, zusammen aber
Lücken der Art „ein Fehler sieht aus wie kein Befund“ lassen: der Scan auf
RPM-Systemen wertet Fehler nicht aus, und gescheiterte Prüfungen markieren
den Host nicht in jedem Fall. Dazu kommen Feinheiten aus Release B.

## Ziele

1. **dnf/yum-Scan meldet Fehler.**
   - `check-update` liefert 0 für „nichts offen“ und 100 für „Updates da“.
     Jeder andere Code beim Hauptaufruf ist ein Scanfehler (`RuntimeError`
     mit Code und den letzten Ausgabezeilen), wie bei apt.
   - Beim Aufruf mit `--security` gilt dieselbe Regel.
2. **zypper-Scan meldet Fehler.**
   - zypper: Codes 1–99 sind Fehler, ab 100 sind es Hinweise.
   - `list-updates` mit einem Code von 1 bis 99 → Scanfehler. Ebenso der
     Sicherheits-Trockenlauf (`patch --dry-run`).
   - `refresh` mit einem Fehlercode oder 106 (Quelle übersprungen) → nur
     eine Warnung im Protokoll, wie `apt-get update`. Maßgeblich bleibt
     `list-updates`.
3. **Alte Kernel aufräumen:**
   - Die Simulation bricht ab, sobald sie etwas installieren
     (`Inst`) oder konfigurieren würde (`Conf` für ein Paket außerhalb der
     Liste).
   - Die Zeile „entferne …“ erscheint erst nach bestandener Simulation.
     Vorher heißt sie „prüfe Entfernen von …“.
3a. **Alte Kernel aufräumen auch auf SUSE** (entschieden von Mike nach der
   Messung am 2026-12-02: auf openSUSE Leap 16.0 lagen sechs
   Kernelversionen, ~700 MB, `purge-kernels.service` fehlt).
   `kernel_aufraeumen_moeglich` ist auf zypper-Hosts wahr. Der Agent führt
   `zypper -n purge-kernels --dry-run` aus, bricht ab, wenn der Trockenlauf
   ein Nicht-`kernel*`-Paket entfernen oder irgendetwas installieren oder
   aktualisieren würde, und führt sonst `zypper -n purge-kernels` aus. Die
   Regel kommt aus `zypp.conf` (`multiversion.kernels`). Auf dnf begrenzt
   `installonly_limit` (gemessen Oracle Linux 10: 3) — dort nichts zu tun.
4. **Nachschlag in Bereichsketten.** Hat ein Bereichslauf die Kette
   eröffnet (`_ketten_bereich` liefert einen Bereich), nimmt der Nachschlag
   `reboot_if_needed` und `downtime_minutes` vom Bereich. Gibt es den
   Bereich nicht mehr, bleiben die Werte des Hosts.
5. **Host markieren, wenn die Prüfung scheitert:**
   - **Nachlauf-Scan:** scheitert er nach einem Patchlauf, meldet der Agent
     im Ergebnis des Patch-Auftrags `nachlauf_fehlgeschlagen: true`. Das
     Backend setzt dann `pruefung_fehlgeschlagen`, unter derselben
     Zeitbedingung wie beim Scan-Auftrag.
   - **Serverseitig verfallener Scan:** bricht der Server einen *laufenden*
     Scan-Auftrag ab (Neustart, verstummt, Höchstlaufzeit), wird der Host
     ebenfalls markiert.
   - Ein *wartender* Scan, der verfällt, markiert nicht: der Host war
     offline, und das zeigt schon der Offline-Zustand.
6. **Rückfrage bei „alle an“ nennt wartende Hosts.** `kernel_aufraeumen_stand`
   liefert zusätzlich `aus_wartend`: nicht freigegebene, fähige Hosts, die
   aus sind. Die Rückfrage nennt beide Listen. `an`, `faehig` und
   `eingeschaltet` zählen weiter nur freigegebene Hosts.
7. **Schwache Prüfungen aus Release B Paket 1** (Wechsel an/aus im
   Frontend, Audit-Text an/aus, Wiederherstellen, Zurücksetzen nur per
   Funktionsaufruf) werden so gebaut, dass eine benannte Mutation sie rot
   macht.
8. **CI-Actions** auf `actions/checkout@v6` und `actions/setup-python@v6`.
9. **Doku und Messungen:**
   - Gemessen wird, ob sich unter dnf (`installonly_limit`) und zypper
     (`purge-kernels`) alte Kernel ansammeln. Das Ergebnis kommt in die
     README. CO-37 räumt dort nicht selbst auf.
   - Die Kernpunkte von 0.54.0 kommen ins Projektdokument.
10. **Checkmk 2.3:** CO-37 wird einmal gegen eine Checkmk-Raw-2.3-Site
    gemessen: Anbindung, Hostliste, Downtime setzen und löschen. Die Site
    läuft in einem Wegwerf-Container auf PVE02, der danach gelöscht wird.
    Abweichungen gegenüber 2.4 werden behoben.
    *Ergebnis 2026-12-02:* 2.3.0p52 verhält sich wie 2.4. Gefunden wurde
    dabei ein Fehler in beiden Fassungen: `remove_downtime` schickte beim
    Löschen kein `site_id`, Checkmk antwortete 400, und der Fehler wurde
    geschluckt. Behoben: `site_id` wird mitgeschickt, ein gescheitertes
    Löschen erscheint unter `failed`, und das Auftragsprotokoll schreibt
    „Downtime aufgehoben“ nur noch, wenn es stimmt.

## Nicht-Ziele

- Keine eigene Kernel-Bereinigung für dnf (dort genügt `installonly_limit`).
- Die Schlüsselableitung in `crypto.py` (`sha256` über `CO37_SECRET_KEY`)
  bleibt. Der Schlüssel besteht aus 48 Zufallsbytes; eine aufwendige
  Ableitung schützt nur schwache Passwörter, und eine Umstellung bräuchte
  eine Migration aller gespeicherten Werte. Entschieden, keine Aufgabe.

## Anti-Ziele

- Ein Scan, der wegen einer einzelnen unerreichbaren Quelle jedes Mal
  rot wird, obwohl die übrigen Quellen gelesen wurden.
- Eine Markierung „Prüfung fehlgeschlagen“ für Hosts, die nur offline
  waren.

## Ansätze

- **Codes auswerten** (gewählt): je Paketmanager die dokumentierten
  Erfolgscodes, alles andere ist ein Fehler. Gleiches Vorgehen wie bei apt
  in 0.53.0.
- **Ausgabe nach Fehlertexten durchsuchen**: verworfen, weil die Texte
  übersetzt und je Version anders sind.
- **XML-Ausgabe von zypper (`-x`)**: verworfen, weil das die Auswertung
  der Tabelle neu baut, ohne dass ein Fehlerbild es verlangt.

## Dem Umsetzenden überlassen

Die Formulierung der Protokollzeilen, die Benennung der Hilfsfunktion für
die Prüfung der Codes und die Reihenfolge der Aufgaben im Plan.
