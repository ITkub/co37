# Release B, Paket 1 (Linux): alte Kernel aufräumen und apt-Scanfehler — Entwurf

Stand 2026-11-30. Teil von Release B; die übrigen Pakete (Backend,
Windows, Doku) bekommen eigene Entwürfe.

## Anlass

Seit 0.52.3 installiert CO-37 auf Debian und Ubuntu Kernel-Updates. Alte
Kernel bleiben liegen. Auf Systemen mit eigener kleiner `/boot`-Partition
(bei Ubuntu-Installationen häufig) läuft sie damit über die Zeit voll, und
dann scheitert ein Patchlauf. Mike will das Aufräumen als Funktion, ein-
und ausschaltbar.

Zweitens, aus der Gesamtprüfung von 0.52.3: der apt-Scan wertet den
Exit-Code von `apt-get` nicht aus, und `| grep '^Inst '` verdeckt jeden
Fehler. Bei kaputten Abhängigkeiten, gesperrter Paketdatenbank oder
Fehlern in den Quellen meldet der Scan still „0 Updates" — dasselbe
Fehlerbild „Update vorhanden, CO-37 zeigt nichts" wie der Kernel-Befund.

## Ziele

1. Nach einem erfolgreichen Patchlauf entfernt der Agent auf Debian und
   Ubuntu alte Kernel, wenn das für den Host eingeschaltet ist.
2. Schalter je Host, dazu ein globaler Schalter in den Einstellungen,
   der den Zustand aller Hosts zeigt und alle auf einmal umschaltet.
3. Ein fehlgeschlagener apt-Scan erscheint als Fehler, nicht als
   „0 Updates" — am Auftrag, am Host, in der Hostliste und in Checkmk.

## Nicht-Ziele

- Kein `apt-get autoremove` (entfernt alles, was apt für verwaist hält).
- Kein Aufräumen auf Red Hat, Oracle, SUSE: dort behält dnf ab Werk
  drei Kernel (`installonly_limit`), SUSE räumt über `purge-kernels`
  selbst auf. Beim Bauen auf den Test-VMs nachprüfen; stimmt es nicht,
  zurück zu Mike, nicht still erweitern.
- Kein Aufräumen auf Proxmox VE (eigene Kernelverwaltung).
- Kein Schalter je Bereich.
- Scanfehler bei dnf und zypper (dort wird der Exit-Code ebenfalls
  nicht ausgewertet) sind nicht Teil dieses Pakets; sie kommen als
  eigener Punkt in `offene-punkte.md`.

## Anti-Ziele

- Der laufende Kernel wird nie entfernt.
- Ein Kernel, der installiert ist und auf den Neustart wartet, wird nie
  entfernt.
- Es wird nie ein Paket entfernt, das nicht zu einem alten Kernel gehört.
- Ein Fehler beim Aufräumen macht einen erfolgreichen Patchlauf nicht
  rückwirkend zum Fehlschlag.

## Festgelegt (mit Mike)

**Schalter je Host** „Alte Kernel aufräumen", ab Werk aus, sichtbar nur
an Hosts, die es können (siehe Fähigkeit unten).

**Globaler Schalter** in den Einstellungen, ohne eigenen Wert für die
Ausführung — maßgeblich ist immer der Schalter am Host:
- Anzeige: an, wenn alle fähigen Hosts an sind; sonst aus, mit dem Zusatz
  „N von M Hosts".
- Haken setzen: sind Hosts aus, erst der Hinweis „Wenn der Haken für alle
  gesetzt wird, werden auch die im Moment deaktivierten Hosts [Namen]
  wieder aktiviert." mit Bestätigen/Abbrechen; dann alle fähigen Hosts an.
- Haken entfernen: alle fähigen Hosts aus, ohne Rückfrage.
- Gespeichert wird der Zustand des **letzten globalen Klicks** als
  Vorgabe für neue Hosts (Mike: Variante b). Ein Host, der neu fähig
  wird, übernimmt diese Vorgabe; ab Werk „aus".
  *Entscheidung beim Entwurf:* die Vorgabe wird nur **einmal**
  angewendet, beim ersten Übergang von „unbekannt" zu „fähig". Ein Host,
  dessen Schalter einmal gesetzt war, behält ihn, auch wenn er
  zwischendurch unfähig oder unbekannt war — ein bewusst ausgeschalteter
  Host darf nicht still wieder angehen.

**Übertragung zum Agenten (Ansatz A):** beim Ausliefern eines
Patch-Auftrags im Heartbeat (`agent_heartbeat`, die Schleife über die
abholbereiten Aufträge) setzt das Backend den aktuellen Wert des
Host-Schalters in die ausgelieferten Parameter. Eine Stelle für alle
Wege, auf denen Patch-Aufträge entstehen; gilt der Stand bei Abholung.

## Ansätze (Übertragung)

- **A, gewählt:** beim Ausliefern ergänzen — eine Stelle, deckt auch
  künftige Auftragswege.
- B: Wert im Heartbeat mitschicken, Agent merkt ihn sich — zentral, aber
  eigener Zustand im Agenten, der nach einem Neustart erst wieder
  ankommen muss.
- C: Parameter an jeder der fünf Entstehungsstellen — verworfen, eine
  vergessene Stelle wiederholt den `reboot_after`-Fehler (F-30).

## Fähigkeit

Das Backend kann Debian/Ubuntu nicht aus `os_version` erkennen (dort
steht `platform.platform()`, ohne Distribution). Der Agent meldet im
Heartbeat, ob er aufräumen kann: wahr genau dann, wenn
`paketmanager() == "apt"` und nicht `is_proxmox()`. Agenten vor dieser
Fassung melden nichts — dann gilt „unbekannt", der Schalter erscheint
nicht, und der Host zählt beim globalen Schalter nicht mit.

## Aufräumregel (Agent)

Nach einem Patchlauf mit Rückgabe „erfolgreich", nur wenn der Auftrag
das Aufräumen verlangt:

1. Installierte Kernel aus der Paketdatenbank: Pakete
   `linux-image-<version>-<variante>` (keine Metapakete wie
   `linux-image-amd64`, `linux-image-generic`, keine `-dbg`).
   *Entscheidung beim Entwurf:* betrachtet wird nur die
   **Variante des laufenden Kernels** (`-amd64`, `-generic`,
   `-cloud-amd64` …). Kernel anderer Varianten (Ubuntu lowlatency,
   Debian rt, Raspberry Pi) bleiben unangetastet; das steht im
   Protokoll. Sonst landeten bewusst installierte Zweitkernel auf der
   Löschliste.
2. Behalten: den laufenden (`uname -r`), jeden neueren als den laufenden,
   und den nächstälteren unter dem laufenden.
3. Zu entfernen: alle übrigen, je Version zusammen mit den installierten
   Paketen derselben Version aus `linux-modules-`, `linux-modules-extra-`,
   `linux-headers-` (Ubuntu).
4. Erst `apt-get -s purge <liste>` simulieren. Steht dort ein `Remv` oder
   `Purg` für ein Paket außerhalb der Liste, wird abgebrochen und das
   Paket genannt.
5. Dann `apt-get -y purge <liste>`; die Liste besteht nur aus Namen, die
   aus der Paketdatenbank gelesen und gegen ein festes Muster geprüft
   sind — nichts aus dem Auftrag gelangt in den Befehl.
6. Ins Auftragsprotokoll: welche Kernel bleiben, welche entfernt wurden,
   oder warum nichts geschah. Ein Fehler hier wird protokolliert, der
   Patchlauf bleibt erfolgreich.

## apt-Scan

`apt-get -s -o Debug::NoLocking=true <verb>` läuft ohne Shell und ohne
Pipe über `run()`; die `Inst`-Zeilen filtert Python (`apt_inst_zeile`).
Exit-Code ≠ 0 → der Scan wirft einen Fehler mit den letzten Zeilen der
Ausgabe; der Auftrag endet als fehlgeschlagen, statt „0 Updates" zu
melden.

*Entscheidung beim Entwurf:* ein Fehler bei `apt-get update`
lässt den Scan **nicht** scheitern, er wird als Warnung ins Protokoll
geschrieben. Sonst endete jeder Scan auf einem Proxmox-Knoten mit
Enterprise-Quelle ohne Subscription (401) als Fehler, obwohl die übrigen
Quellen gelesen wurden. Maßgeblich ist der Exit-Code der Simulation.

## Fehlgeschlagene Prüfung am Host sichtbar machen (Mike: a und b)

Bisher schreibt nur `/agent/scan-result` die Updatezahl; scheitert ein
Scan, bleibt die alte Zahl stehen, oft „0", auch im Checkmk-Export.

- (a) bleibt: der Hinweis „Letzte Prüfung am … ist fehlgeschlagen" am
  Host (`note.last_scan_failed`).
- (b) neu: ein Zustand „Prüfung fehlgeschlagen" am Host. Gesetzt, wenn
  ein Scan-Auftrag als fehlgeschlagen gemeldet wird, gelöscht beim
  nächsten erfolgreichen `scan-result`. Gilt für jedes Betriebssystem,
  nicht nur apt.
- Hostliste: sichtbare Markierung an der Zeile, dazu die Zahl der
  Updates als „Stand der letzten erfolgreichen Prüfung" erkennbar.
- Statusexport (`/api/v1/status` bzw. die Route, die das Checkmk-Plugin
  liest): je Host ein Feld für den Zustand, in der Flottenübersicht die
  Zahl solcher Hosts.
- Checkmk-Plugin `packaging/checkmk/co37_monitoring`:
  *Entscheidung beim Entwurf:* **keine neuen Dienste**, sondern
  die vorhandenen „CO-37 Updates offen" (Flotte) und „CO-37 Agent
  Updates" (Host, Piggyback) gehen bei einer fehlgeschlagenen Prüfung
  mindestens auf WARN und sagen das im Text. Neue Dienste müsste man in
  Checkmk erst erkennen lassen; bis dahin bliebe der Fall unsichtbar.

## Rechte und Protokoll

- Host-Schalter: dieselben Rechte wie die übrigen Patch-Einstellungen am
  Host (`PATCH /api/v1/hosts/{id}`).
- Globaler Schalter: nur Administratoren.
- Beide Änderungen ins Prüfprotokoll (`audit()`), der globale mit Zahl
  der umgeschalteten Hosts.

## Messen

- OPS01 (Debian 13): mit Schalter an einen Patchlauf, danach ist 6.12.43
  entfernt, 6.12.94 und 6.12.118 bleiben. Mit Schalter aus: nichts
  entfernt. Freigegeben von Mike am 2026-11-30, ebenso das kurze
  Nachstellen einer kaputten Quelle.
- Scanfehler: auf OPS01 eine absichtlich kaputte Quelle oder gesperrte
  Paketdatenbank nachstellen, Scan muss als Fehler enden; danach
  zurückbauen.
- Test-VMs Oracle und Leap: prüfen, dass dort ohnehin aufgeräumt wird
  (Nicht-Ziel oben).

## Dem Umsetzer überlassen

- Name und Form der neuen Spalte, des Heartbeat-Feldes, der
  Einstellung und der Route für den globalen Schalter; Schemaanhebung
  über `migrate.py` wie üblich.
- Versionsvergleich der Kernel (Debian-Versionsordnung, z. B. über
  `dpkg --compare-versions`).
- Wie der Scanfehler genau formuliert ist.
- Gestaltung in der Oberfläche, solange sie den Patch-Einstellungen am
  Host und den übrigen Schaltern in den Einstellungen folgt.
