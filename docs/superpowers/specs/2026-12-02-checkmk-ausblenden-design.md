# Checkmk ausblenden, wenn keins angebunden ist

Teil von Release B. Kleine Aenderung, Kurzentwurf.

## Absicht

Wer CO-37 ohne Checkmk betreibt, soll keine Checkmk-Bedienelemente sehen.
Sie erscheinen erst, wenn in den Einstellungen ein Checkmk-Server
angebunden ist. Ausserdem soll man Checkmk wieder abhaengen koennen:
URL in den Einstellungen leeren und speichern.

## Ziele

- `/api/v1/me` liefert `checkmk_angebunden` (bool), lesbar fuer jede
  angemeldete Rolle. Wahr, wenn `cmk_url`, `cmk_site`, `cmk_user` und
  `cmk_secret` hinterlegt sind - dieselbe Regel wie `get_checkmk()`.
  Erreichbarkeit spielt keine Rolle.
- `POST /api/v1/checkmk/config` mit leerer URL (nach `strip()`) trennt:
  loescht `cmk_url`, `cmk_site`, `cmk_user`, `cmk_secret`,
  `cmk_verify_ssl`; keine Verbindungspruefung; Site, Benutzer, Secret der
  Anfrage werden ignoriert; Audit `checkmk.getrennt`; Antwort
  `{"configured": false}`. Admin-Pflicht und die Pruefung auf
  `CO37_SECRET_KEY` bleiben wie bisher vor dem Trennen stehen.
- Ist `checkmk_angebunden` falsch, blendet die Oberflaeche aus:
  - Reiter Checkmk im Host-Dialog (`data-htab="htCmk"` mit Pane)
  - Downtime-Haken im Neustart-Dialog (`rbDowntime`)
  - Downtime-Zeile im Zeitplan-Dialog (`plDtRow`)
  - Knopf/Dialog fuer manuelle Downtime
  - Checkmk-Verknuepfung im Bereich-Dialog
  - `.cmk`-Zeile in der Hostliste
- Ohne Checkmk schicken Neustart und Zeitplan `skip_downtime: true`.
- Host ohne Checkmk-Verknuepfung (Checkmk angebunden): Downtime-Haken im
  Neustart- und Zeitplan-Dialog entfaellt, Auftrag mit `skip_downtime`.
- Nach Speichern/Trennen liest die Oberflaeche `/api/v1/me` neu; die
  Stellen erscheinen/verschwinden ohne Neuladen. Meldung nach dem Trennen
  "Checkmk getrennt", nicht "verbunden".

### Neustart nach Richtlinie ohne Checkmk-Ziel (Nachtrag)

Bisher lehnt `agent_pre_reboot` den Neustart eines Patch-Auftrags ab, wenn
kein Downtime-Ziel besteht - ohne Checkmk startet also nie ein Host nach
einem Patch neu. Neu fuer jeden Neustart, der nicht von Hand ausgeloest
wurde (`manual` nicht gesetzt): Patch aus dem Zeitplan von Host oder
Bereich, Nachschlag, "Jetzt patchen" bei gesetzter Richtlinie:

- Kein Checkmk angebunden (`get_checkmk() is None`) -> Freigabe ohne
  Downtime, Protokoll "Neustart ohne Downtime (kein Checkmk angebunden)".
- Checkmk angebunden, aber Host bzw. Bereich ohne Downtime-Ziel
  (`has_downtime_target()` falsch) -> Freigabe ohne Downtime, Protokoll
  "Neustart ohne Downtime (keine Checkmk-Verknuepfung)". Begruendung:
  Hosts einer Testumgebung stehen oft nicht in Checkmk.
- Checkmk angebunden UND Ziel vorhanden: wie bisher. Schlaegt das Abrufen
  oder Setzen der Downtime fehl, wird nicht neu gestartet.
- Richtlinie und Wartungsfenster greifen unveraendert vor dieser Stelle.
- Ersatzquelle fuer die Downtime: beim Bereichslauf ohne Bereichsziel die
  Verknuepfung des Hosts; beim Nachschlag (`followup`, ohne
  `source_area_id`) die Verknuepfung des Bereichs des Hosts.
- "Kein Checkmk angebunden" heisst: nicht eingerichtet (URL, Site,
  Benutzer, Secret fehlen). Ist Checkmk eingerichtet, der Zugang aber
  unlesbar (Schluessel gewechselt), wird abgelehnt statt ohne Downtime neu
  gestartet. `checkmk_angebunden` in `/api/v1/me` folgt derselben Regel.
- `manual` setzt nur das Backend (Weisse Liste `ERLAUBTE_PARAMS`), ein
  Aufrufer kann die Regel nicht selbst ausloesen.
- Die Hinweise `plan.reboot_no_link_hint` (Reiter "Update planen") sagen
  bisher "der Neustart unterbleibt". Ohne Checkmk entfaellt der Hinweis,
  mit Checkmk ohne Verknuepfung lautet er: Neustart ohne Downtime, das
  Monitoring schlaegt Alarm.

## Nicht-Ziele

- Kein eigener Trennen-Knopf.
- Keine Aenderung an der Freigabe fuer Neustarts von Hand (`manual`).
- Der Reiter Checkmk in den Einstellungen bleibt immer sichtbar.

## Anti-Ziele

- Ein Neustart von Hand, der beim Planen mit Downtime gedacht war, darf nach
  dem Trennen nicht still ohne Downtime laufen. (Neustarts nach Richtlinie
  laufen ohne Checkmk dagegen bewusst ohne Downtime, siehe Nachtrag.)
- Kein Benutzer mit Neustart-Recht darf einen Haken sehen, der beim
  Absenden abgelehnt wird.

## Ansaetze

- **A (gewaehlt):** Feld in `/api/v1/me`, Ausblenden in der Oberflaeche,
  Dialoge schicken `skip_downtime`. Freigabe fuer Neustarts von Hand
  unveraendert.
- B: Backend wertet "kein Checkmk" fuer ALLE Neustarts selbst als "ohne
  Downtime". Fuer Neustarts von Hand verworfen (der Dialog entscheidet);
  fuer Neustarts nach Richtlinie per Nachtrag uebernommen.
- C: Vorhandenen `CMK_STATUS` nutzen. Verworfen: nur fuer Admins geladen.

## Entscheidungen beim Entwurf

- `checkmk_hosts` an den Hosts bleibt beim Trennen erhalten (unsichtbar,
  nach erneutem Verbinden wieder da).
- Bereits geplante Neustarts mit Downtime lehnt der Server nach dem
  Trennen weiter ab ("Checkmk nicht konfiguriert").
- Eingetragen, aber nicht erreichbar: alles bleibt sichtbar.

## Dem Umsetzer ueberlassen

- Mechanik des Ausblendens (Klasse am `body` plus CSS oder `hidden` je
  Element), solange ein Frontend-Test jede genannte Stelle prueft.
- i18n-Schluessel fuer "Checkmk getrennt" in allen vorhandenen Sprachen.
