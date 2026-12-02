# Release B, Paket 2 - Backend-Haertung

Kurzentwurf. Fuenf Restpunkte aus der Sicherheitspruefung
(`sicherheitspruefung-0.36.3`, nachgesehen gegen den Code am 2026-12-02).

## Absicht

Kleine Luecken schliessen, die einzeln keine Rechtegrenze ueberschreiten,
zusammen aber genau die Stellen sind, an denen ein Fehler unbemerkt bliebe.

## Ziele

1. **Checkmk-Filter:** `CheckmkClient.get_host_state()` baut den Filter mit
   `json.dumps({"op": "=", "left": "name", "right": host_name})` statt per
   f-String. Ein Anfuehrungszeichen im Namen bleibt Teil des Werts.
2. **Auftragsprotokolle aufraeumen:** `joblog.prune()` laeuft nicht nur beim
   Start, sondern auch im Betrieb: `joblog.append()` prueft, ob die letzte
   Bereinigung mindestens 24 Stunden her ist (monotone Uhr, Zeitpunkt VOR
   dem Lauf setzen wie bei `audit()`), und bereinigt dann. Ein Fehler beim
   Bereinigen bricht das Schreiben nicht ab.
3. **Installations-Token:** `consume_install_token()` zaehlt atomar: ein
   einziges `UPDATE ... SET uses = uses + 1, last_used_at, last_used_ip
   WHERE token_hash = ? AND uses < max_uses AND expires_at > jetzt`.
   Getroffene Zeile = gueltig. Sonst: abgelaufene oder aufgebrauchte Zeile
   loeschen (wie bisher), False. Gleichzeitige Abrufe ueberschreiten
   `max_uses` nie.
4. **`apt purge co37-agent`:** `postrm` loescht bei `purge` nur
   `/etc/co37/agent.conf` und danach `/etc/co37` nur, wenn der Ordner leer
   ist (`rmdir` ohne Fehlerabbruch). `backend.env` und alles andere bleibt.
5. **Klartext in verschluesselten Feldern:**
   - `decrypt()` behandelt einen Wert ohne Praefix `enc:v1:` wie einen
     unlesbaren: Rueckgabe `""`, Fehler im Log (ohne den Wert).
   - Beim Start verschluesselt eine einmalige Umstellung Altbestaende im
     Klartext: Setting `cmk_secret` und `user.totp_secret`. Nur wenn
     `CO37_SECRET_KEY` gesetzt ist; je umgestelltem Wert ein Eintrag im
     Pruefprotokoll (`crypto.klartext_verschluesselt`, Feld und ggf.
     Benutzername, nie der Wert). Ohne Schluessel: nichts aendern, Hinweis
     im Startprotokoll.

## Nicht-Ziele

- Schluesselableitung (`sha256` ohne Salt) bleibt. Der Schluessel entsteht
  per `openssl rand -base64 48`, ist also zufaellig und lang; Salt und
  langsame Ableitung schuetzen nur schwache Passwoerter. Eine Umstellung
  muesste alle gespeicherten Werte neu verschluesseln.
- `encrypt()` mit bereits praefigiertem Wert bleibt unveraendert (gibt ihn
  zurueck); ein solcher Wert ist danach unlesbar, nicht Klartext.
- Kein Hintergrunddienst fuer die Bereinigung.

## Anti-Ziele

- Ein bestehendes Checkmk-Secret oder MFA-Geheimnis aus der Zeit vor der
  Verschluesselung darf beim Update nicht verloren gehen.
- Das Startprotokoll und das Pruefprotokoll enthalten nie einen geheimen
  Wert.

## Ansaetze

- Punkt 5: (a, gewaehlt) `decrypt()` streng plus Umstellung beim Start;
  (b) nur `decrypt()` streng - verworfen, Altbestaende gingen verloren.
- Punkt 2: Pruefung beim Schreiben (gewaehlt, Muster wie Pruefprotokoll)
  statt eigenem Faden.
- Punkt 3: bedingtes `UPDATE` (gewaehlt) statt Python-Sperre - wirkt auch
  ueber mehrere Arbeitsprozesse.
