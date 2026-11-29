# CO-37 auf den eigenen Rechner holen

Anleitung für Windows mit Git Bash. Ziel: der Quellstand liegt bei dir
statt nur als fertiges ZIP, und du kannst ihn zu GitHub hochladen.

---

## 1. Entpacken

Ordner anlegen und das aktuelle ZIP dort hinein entpacken — mit dem
Explorer oder einem Packprogramm. Beispiel:

```
C:\Projekte\co37\
```

Darin müssen anschließend `backend`, `frontend`, `agent`, `tests`,
`packaging` und die Dateien `setup.sh`, `run-tests.sh`, `README.md`
liegen. **Nicht** ein einzelner Unterordner mit allem darin — dann eine
Ebene hochziehen.

In Git Bash dorthin wechseln:

```bash
cd /c/Projekte/co37
ls
```

Git Bash schreibt Pfade mit Schrägstrichen und `/c/` statt `C:\`.

---

## 2. Prüfen, was hochgehen würde

**Vor** dem ersten Hochladen. Später ist das Zurücknehmen aufwendig.

```bash
git init
git add -A
git status --short
```

Die Liste durchsehen. Es dürfen **nicht** auftauchen:

- `*.db` — Datenbanken
- `admin.token`, `secret.key` — Zugangsdaten
- `*.pem` — private Schlüssel
- `co37_v*.zip` — gebaute Pakete
- `__pycache__` — Zwischenstände von Python

Erscheint eines davon, stimmt etwas mit `.gitignore` nicht. Dann:

```bash
git rm -r --cached .
git add -A
git status --short
```

Erst weitermachen, wenn die Liste sauber ist.

---

## 3. Ersten Stand festhalten

```bash
git commit -m "CO-37 0.28.0"
```

Beim ersten Mal fragt Git nach Name und Mailadresse, falls noch nicht
gesetzt:

```bash
git config --global user.name "Michael Kuban"
git config --global user.email "…@users.noreply.github.com"
```

Die Adresse steht dauerhaft in der Historie und ist bei einem
öffentlichen Repository einsehbar. GitHub bietet unter *Settings →
Emails* eine Weiterleitungsadresse an — die ist hier die bessere Wahl.

---

## 4. Repository auf GitHub anlegen

Auf github.com: **New repository**.

- Name: `co37`
- **Private** auswählen
- **Keine** Häkchen bei README, .gitignore oder License — die Dateien
  gibt es schon, sonst gibt es beim ersten Hochladen einen Konflikt

Danach die angezeigten Befehle verwenden, oder:

```bash
git remote add origin https://github.com/<dein-konto>/co37.git
git branch -M main
git push -u origin main
```

Beim ersten Hochladen fragt Git nach Zugangsdaten. Statt des Passworts
einen **Personal Access Token** verwenden (*Settings → Developer settings
→ Personal access tokens*), Bereich `repo`. Das Passwort selbst
funktioniert seit Jahren nicht mehr.

---

## 5. Warum zuerst privat

- Der Lizenztext fehlt noch. Ohne ihn gilt das strengste Urheberrecht —
  unklar für dich wie für Interessenten.
- Die Lizenztechnik ist noch nicht gebaut. Eine jetzt veröffentlichte
  Fassung hätte kein Host-Limit — und bliebe in der Historie dauerhaft
  abrufbar.

Auf öffentlich umstellen geht jederzeit unter *Settings → General →
Change repository visibility*. Umgekehrt bekommt man nichts mehr
eingefangen.

---

## 6. Ab jetzt

Nach jeder Änderung:

```bash
git add -A
git commit -m "kurze Beschreibung"
git push
```

`git status` zeigt jederzeit, was sich geändert hat. `git diff`, was
genau.

---

## Noch offen: Pakete verteilen

`co37_v*.zip`, `.sig` und `.sha256` sind bewusst in `.gitignore` — sie
blähen das Repository sonst auf und werfen die Frage auf, welche Fassung
gerade gilt (siehe Kommentar dort). `git push` überträgt daher nie die
gebauten Pakete, nur den Quellstand.

Sobald das Repository öffentlich ist, brauchen Nutzer trotzdem einen Weg an
die Pakete. Vorgesehen: **GitHub Releases** — zu jedem Tag (z. B.
`v0.36.2`) zip, `.sig` und `.sha256` als Release-Assets hochladen. Damit
bleibt der Quellcode schlank und jede Version bekommt ihre eigenen,
eindeutig zugeordneten Pakete. Noch nicht umgesetzt, muss vor der
Veröffentlichung geklärt sein.

## Erledigt: Pakete bauen

`build_release.sh` brauchte `zip` und `unzip`, die Git Bash nicht
mitbringt — unter Windows lief das Bauen damit gar nicht.

**Abgelöst durch `build_release.py`**: Python kann ZIP-Dateien von Haus
aus, signiert das Paket und `agent/agent.py` gleich mit und setzt die
Ausführungsrechte der Shell-Skripte ausdrücklich (Pythons ZIP-Werkzeug
überträgt sie sonst nicht). Aufruf:

```
python build_release.py 0.37.31
```

Das alte Skript liegt noch daneben, wird aber nicht mehr verwendet.

## Release mit signiertem Windows-Agentenpaket

Seit dem Installationsweg (B-2026-11-17-01) baut der Herausgeber das
Windows-MSI selbst und legt es signiert ins Release-ZIP
(`packaging/agent-pakete/`). Server holen es mit dem Update, Agenten installieren es
über CO-37, und jeder Agent prüft die Signatur selbst. Auf GitHub bleibt
es bei einem `.zip` und einem `.zip.sig`.

Das MSI entsteht unter Linux (`wixl`), signiert wird nur auf dem Rechner
mit dem privaten Schlüssel. Deshalb in zwei Teilen:

1. Signierrechner: `python build_release.py --nur-stempeln <version>`
   setzt die vier Versionsstempel und baut noch nichts.
2. Stempel committen und pushen.
3. Linux-Baurechner: frischer Klon des Stempel-Commits in ein leeres
   Verzeichnis, nicht die installierte Anlage und nicht ihr venv. Darin
   `python3 packaging/build_msi.py --out <verzeichnis>`.
4. Das MSI zum Signierrechner kopieren und den SHA-256 auf beiden Seiten
   vergleichen.
5. Signierrechner: `python build_release.py --msi <datei>`. Das packt das
   MSI aus (`msiexec /a`, ohne Administratorrechte) und baut die
   Laufzeit nach (`packaging/build_msi.py --nur-nutzlast`). Dann
   vergleicht es jede Datei (`tools/msi-inhalt.py`); erst danach signiert
   es die Erklärung und packt das ZIP. Weicht etwas ab, wird nichts
   signiert. Abweichen darf nur `RECORD` in den `*.dist-info`-Ordnern.
6. Hochladen, Digest abgleichen und taggen wie bei jedem Release.

Das Paket liegt unter `packaging/`, weil auch ein Watcher bis 0.51.x
dieses Verzeichnis beim Update mitkopiert. Führt noch der alte Watcher das
Update aus, baut er zwar ein eigenes MSI; der neue Watcher ersetzt es
gleich nach seinem Start durch das signierte, mit derselben Prüfung.

Ohne `--msi` entsteht das ZIP wie bisher, ohne `packaging/agent-pakete/`. Dann baut
jeder Server sein MSI selbst.
