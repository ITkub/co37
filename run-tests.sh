#!/bin/bash
#
# CO-37 - alle Tests
#
# Startet ein eigenes Backend auf einem freien Port mit eigener Datenbank,
# laesst alle Reihen durchlaufen und raeumt danach auf. Die Produktivdaten
# werden nie angefasst.
#
#   ./run-tests.sh              alles
#   ./run-tests.sh roles        nur diese Reihe
#   ./run-tests.sh -v           volle Ausgabe statt nur der Zusammenfassung
#
set -u

PORT="${CO37_TEST_PORT:-8099}"
TMP=$(mktemp -d)

# Derselbe Ordner, wie ihn ein NATIVES Windows-Python sieht.
#
# Unter Git Bash liefert mktemp einen MSYS-Pfad wie /tmp/tmp.ab12cd. Die
# Shell weiss, wo das liegt; ein Python aus C:\ nicht - es liest
# /tmp/... als laufwerksrelativ, landet bei C:\tmp\... und meldet
# "unable to open database file". Die Umwandlung greift nur, wo es
# cygpath ueberhaupt gibt; unter Linux bleibt der Wert unveraendert.
#
# Gebraucht wird das ausschliesslich fuer die Werte, die an Python
# gehen (CO37_DB, CO37_DATA). Alles, was die Shell selbst anfasst -
# Umleitung des Protokolls, tail, rm - bleibt beim MSYS-Pfad, sonst
# faende die Shell ihre eigene Datei nicht mehr.
if command -v cygpath >/dev/null 2>&1; then
  TMP_NATIV=$(cygpath -m "$TMP")
else
  TMP_NATIV="$TMP"
fi
AUSFUEHRLICH=0
NUR=""

for arg in "$@"; do
  case "$arg" in
    -v|--verbose) AUSFUEHRLICH=1 ;;
    -*) echo "Unbekannte Option: $arg"; exit 2 ;;
    *)  NUR="$arg" ;;
  esac
done

HIER=$(cd "$(dirname "$0")" && pwd)
cd "$HIER" || exit 1

# ---------------------------------------------------------------------
# Werkzeuge suchen
# ---------------------------------------------------------------------
# Nicht fest 'python3' aufrufen. Unter Windows gibt es das nicht - dort
# faengt ein Platzhalter des Microsoft Store den Aufruf ab, schreibt einen
# Hinweis und scheitert. Frueher lief das in den Portcheck weiter unten
# und wurde dort zu "Port belegt" - eine Meldung, die mit dem wahren Grund
# nichts zu tun hat. Der Port war frei. Daraufhin wurde einmal ungetestet
# gebaut, eingecheckt und ausgeliefert.
#
# Darum die Kandidaten wirklich ausfuehren statt nur im Pfad zu suchen:
# 'command -v' sagt, dass etwas dort liegt, nicht dass es taugt. Nur was
# sich als Python 3 meldet, zaehlt - der Store-Platzhalter faellt damit
# von selbst durch, ein altes Python 2 ebenfalls.
werkzeug_fehlt() {
  rm -rf "$TMP"
  exit 1
}


# "Ist Python 3" reicht nicht.
#
# Gemessen am 2026-09-08 auf LENOVO: ein frisch installiertes
# Python 3.14 lag im Pfad vor der Arbeitsumgebung des Projekts. Es
# bestand die Pruefung "ist Python 3" muehelos - und scheiterte dreissig
# Zeilen spaeter beim Start des Backends mit
# "ModuleNotFoundError: No module named 'fastapi'", gemeldet als
# "Backend nicht erreichbar". Wieder eine Meldung mit dem falschen
# Grund, wie sie die Kommentare hier schon zweimal beschreiben.
#
# Darum wird gefragt, was gebraucht wird: ein Python, das die Pakete des
# Backends laden kann. Alles andere zaehlt nicht als Fund.
taugt() {
  [ -n "$1" ] || return 1
  "$1" -c "import sys, fastapi, uvicorn, sqlmodel
sys.exit(0 if sys.version_info[0] == 3 else 1)" >/dev/null 2>&1
}

# Die Arbeitsumgebung des Projekts vor dem, was im Pfad liegt: sie
# gehoert zu diesem Verzeichnis, ein Python aus dem Pfad zu irgendetwas.
VENV_L="$HIER/.venv/bin/python"
VENV_W="$HIER/.venv/Scripts/python.exe"
# Auf einem installierten System: setup.sh legt das venv unter $BASE/venv an,
# ohne Punkt, und diese Datei liegt dort daneben. Ohne diesen Kandidaten
# fand die Suche nur einen Python ohne die Backend-Pakete.
VENV_I="$HIER/venv/bin/python"

# Ein ausdruecklich gesetztes CO37_PYTHON wird nicht stillschweigend
# uebergangen. Taugt es nicht, ist das eine Meldung wert - sonst liefe
# die Reihe mit einem anderen Python durch, und wer sie eigens auf ein
# bestimmtes gerichtet hat, erfuehre es nicht.
if [ -n "${CO37_PYTHON:-}" ] && ! taugt "${CO37_PYTHON:-}"; then
  echo "CO37_PYTHON zeigt auf $CO37_PYTHON - das ist entweder kein"
  echo "Python 3 oder es fehlen fastapi, uvicorn oder sqlmodel."
  echo "Entweder dort nachinstallieren oder CO37_PYTHON weglassen; dann"
  echo "sucht $(basename "$0") die Arbeitsumgebung des Projekts selbst."
  werkzeug_fehlt
fi

PY=""
for kandidat in "${CO37_PYTHON:-}" "$VENV_L" "$VENV_W" "$VENV_I" python3 python py; do
  if taugt "$kandidat"; then
    PY="$kandidat"; break
  fi
done

if [ -z "$PY" ]; then
  # Getrennt melden: "gar kein Python" und "Python ohne die Pakete" sind
  # zwei verschiedene Lagen mit zwei verschiedenen Handgriffen.
  ROH=""
  for kandidat in "${CO37_PYTHON:-}" python3 python py; do
    [ -z "$kandidat" ] && continue
    if "$kandidat" -c "import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)" \
         >/dev/null 2>&1; then
      ROH="$kandidat"; break
    fi
  done
  if [ -z "$ROH" ]; then
    echo "Kein Python 3 gefunden. Versucht wurden: python3, python, py."
    echo "Unter Windows meldet sich hier oft nur der Platzhalter des"
    echo "Microsoft Store. Eigener Pfad: CO37_PYTHON=/pfad/zu/python $0"
  else
    echo "Python 3 gefunden ($ROH), aber ohne die Pakete des Backends"
    echo "(fastapi, uvicorn, sqlmodel). Die Pruefreihe startet damit kein"
    echo "Backend."
    echo
    echo "Arbeitsumgebung des Projekts anlegen und fuellen:"
    echo "  $ROH -m venv .venv"
    echo "  .venv/Scripts/python.exe -m pip install -r backend/requirements.txt"
    echo "    (unter Linux: .venv/bin/python)"
    echo
    echo "Danach findet $(basename "$0") sie von selbst."
    echo "Oder einen eigenen Pfad angeben: CO37_PYTHON=/pfad/zu/python $0"
  fi
  werkzeug_fehlt
fi

# Einen Pfad hier absolut machen, solange wir noch im Projektverzeichnis
# stehen.
#
# Der Backendstart weiter unten laeuft nach einem 'cd backend'. Ein
# relativer CO37_PYTHON (etwa '.venv/Scripts/python.exe', der naechstliegende
# Wert unter Windows) besteht deshalb die Pruefung oben und scheitert
# zwanzig Zeilen spaeter mit "No such file or directory" - gemeldet als
# "Backend nicht erreichbar", also mit dem falschen Grund. Genau die Sorte
# Meldung, die der Kommentar zum Portcheck schon einmal beschreibt.
#
# Nur was einen Schraegstrich enthaelt, ist ein Pfad; 'python3' bleibt ein
# Name, den PATH aufloest, und darf nicht angefasst werden.
case "$PY" in
  */*)
    PY_VERZ=$(cd "$(dirname "$PY")" 2>/dev/null && pwd) || {
      echo "CO37_PYTHON zeigt auf ein Verzeichnis, das es nicht gibt: $PY"
      werkzeug_fehlt
    }
    PY="$PY_VERZ/$(basename "$PY")"
    ;;
esac

# node braucht nur die Frontend-Reihe. Ohne diese Pruefung faellt sie
# spaeter mit null Pruefungen durch, und der Grund steht klein am Ende
# ihrer Ausgabe. Lieber gleich hier und deutlich.
#
# Nur verlangen, wenn diese Reihe ueberhaupt drankommt: wer gezielt
# 'run-tests.sh agent-api' aufruft, braucht kein node und soll deswegen
# nicht abgewiesen werden.
if [ -z "$NUR" ] || [ "$NUR" = "frontend" ]; then
  if ! node --version >/dev/null 2>&1; then
    echo "node nicht gefunden. Die Frontend-Reihe braucht es."
    echo "Entweder node installieren oder eine einzelne Reihe waehlen,"
    echo "etwa: $0 agent-api"
    werkzeug_fehlt
  fi
fi

# ---------------------------------------------------------------------
# Reihenfolge
# ---------------------------------------------------------------------
# roles MUSS zuletzt laufen. Am Ende loest die Reihe die Drosselung der
# Anmeldung aus; die gilt fuer die gesamte Absender-Adresse und bleibt
# eine Viertelstunde bestehen. Jede danach gestartete Reihe, die sich
# anmeldet, liefe in die Sperre und meldete Fehler, die nichts mit ihr zu
# tun haben - genau so ist der Frontend-Test schon einmal stumm
# ausgestiegen.
#
# $PY steht hier direkt drin, nicht als Platzhalter wie PORT und SESSION.
# Eine Ersetzung waere wieder ein Treffer auf eine Teilzeichenkette -
# das Muster, an dem hier schon mehrfach etwas gescheitert ist.
#
# Die Reihen enroll, health-info und agent-haertung starten ein eigenes
# Backend im eigenen Prozess mit eigener Datenbank. Das ist Absicht und
# kein Versehen: sie muessen Grenzen tatsaechlich erreichen (fuenfzig
# Anmeldungen) oder von einer Adresse ausserhalb von Loopback aufrufen -
# beides ginge gegen das gemeinsame Backend nicht, ohne die nachfolgenden
# Reihen zu beschaedigen. Die Begruendung steht ausfuehrlich im Kopf der
# jeweiligen Datei.
REIHEN=(
  "deps            $PY tests/deps-test.py"
  "setup           $PY tests/setup-test.py"
  "apikey          $PY tests/apikey-test.py"
  "enroll          $PY tests/enroll-test.py"
  "health-info     $PY tests/health-info-test.py"
  "monitoring      $PY tests/monitoring-test.py"
  "agent-haertung  $PY tests/agent-haertung-test.py"
  "agent-stand     $PY tests/agent-stand-test.py"
  "proxy-fallback  $PY tests/proxy-fallback-test.py"
  "license        $PY tests/license-test.py"
  "release-sig    $PY tests/release-sig-test.py"
  "installationsweg $PY tests/installationsweg-test.py"
  "release-github  $PY tests/release-github-test.py"
  "watcher-sig    $PY tests/watcher-sig-test.py"
  "github-update   $PY tests/github-update-test.py"
  "keyguard       $PY tests/keyguard-test.py"
  "schluessel     $PY tests/schluessel-test.py"
  "patchdue        $PY tests/patchdue-test.py"
  "sqlite-pragma   $PY tests/sqlite-pragma-test.py"
  "hostnamen       $PY tests/hostnamen-test.py"
  "ki-hinweise     $PY tests/ki-hinweise-test.py"
  "scheduling      $PY tests/scheduling-export-test.py"
  "area-migrate    $PY tests/area-migrate-test.py"
  "area-schedule   $PY tests/area-schedule-test.py"
  "login-throttle  $PY tests/login-throttle-test.py"
  "protokoll       $PY tests/protokoll-test.py"
  "syslog          $PY tests/syslog-test.py"
  "totp            $PY tests/totp-test.py"
  "qr              $PY tests/qr-test.py"
  "schema-drift    $PY tests/schema-drift-test.py"
  "paketmanager    $PY tests/paketmanager-test.py"
  "checkmk-plugin  $PY tests/checkmk-plugin-test.py"
  "agent-selfheal  $PY tests/agent-selfheal-test.py"
  "reboot-report   $PY tests/reboot-report-test.py"
  "rollout         $PY tests/rollout-test.py"
  "harness         $PY tests/harness-test.py"
  "archiv          $PY tests/archiv-test.py"
  "i18n            node tests/i18n-test.js frontend/index.html"
  "i18n-api        $PY tests/i18n-api-test.py"
  "i18n-guard      node tests/i18n-guard-test.js frontend/app.js"
  "proxy-https     $PY tests/proxy-https-test.py"
  "agent-api       $PY tests/agent-api-test.py"
  "heartbeat-plan  $PY tests/heartbeat-plan-test.py"
  "offline-auftraege $PY tests/offline-auftraege-test.py"
  "area            $PY tests/area-test.py"
  "host-patch      $PY tests/host-patch-test.py"
  "kernel-aufraeumen $PY tests/kernel-aufraeumen-test.py"
  "checkmk-anbindung $PY tests/checkmk-anbindung-test.py"
  "neustart-ohne-checkmk $PY tests/neustart-ohne-checkmk-test.py"
  "haertung-b      $PY tests/haertung-b-test.py"
  "eingaben        $PY tests/eingaben-test.py"
  "frontend        node tests/frontend-test.js PORT SESSION frontend/index.html"
  "jobstille       $PY tests/jobstille-test.py"
  "auftragspflege  $PY tests/auftragspflege-test.py"
  "nachreichung    $PY tests/nachreichung-test.py"
  "scan-patch      $PY tests/scan-patch-test.py"
  "roles           $PY tests/roles-test.py"
)

# ---------------------------------------------------------------------
# Einen genannten Reihennamen gegen die Liste halten
# ---------------------------------------------------------------------
# Bis 0.49.0 lief ein vertippter Name einfach durch: jede Reihe wurde
# uebersprungen, und am Ende stand
#
#     43 Reihe(n) uebersprungen
#     0 Pruefungen, alle bestanden
#
# mit Rueckgabe 0. Ein Tippfehler sah damit aus wie ein bestandener
# Lauf - bei dem Werkzeug, mit dem alles andere geprueft wird.
# Aufgefallen am 2026-11-08 beim ersten Lauf der Reihe 'sqlite-pragma',
# bevor sie hier eingetragen war.
#
# Die Pruefung steht VOR dem Portcheck und vor dem Backendstart: ein
# Name, den es nicht gibt, soll nichts anfassen. Der Trap ist an dieser
# Stelle noch nicht gesetzt, deshalb wird $TMP von Hand geraeumt.
if [ -n "$NUR" ]; then
  bekannt=0
  for eintrag in "${REIHEN[@]}"; do
    if [ "${eintrag%% *}" = "$NUR" ]; then
      bekannt=1
      break
    fi
  done
  if [ "$bekannt" -ne 1 ]; then
    echo "Unbekannte Reihe: $NUR"
    echo
    echo "Vorhanden sind:"
    for eintrag in "${REIHEN[@]}"; do
      printf '  %s\n' "${eintrag%% *}"
    done
    rm -rf "$TMP"
    exit 2
  fi
fi

aufraeumen() {
  [ -n "${BACKEND_PID:-}" ] && kill "$BACKEND_PID" 2>/dev/null
  wait "${BACKEND_PID:-}" 2>/dev/null

  # Nachsehen, ob der Port wirklich frei geworden ist.
  #
  # Unter Git Bash war er es lange nicht: der Backendstart lief in einer
  # Subshell, die ihrerseits python startete. 'kill' traf die Subshell,
  # das native python.exe lief weiter - und der naechste Lauf brach mit
  # "Port belegt" ab, was wie ein fremder Dienst aussieht und keiner
  # war. Behoben ist das mit 'exec' beim Start: es gibt nur noch einen
  # Prozess, und der bekommt das Signal.
  #
  # Diese Schleife ist die Gegenprobe dazu. Bleibt der Port belegt, muss
  # das DASTEHEN - eine stille Leiche haelt den naechsten Lauf auf und
  # verraet nicht, warum.
  if [ -n "${BACKEND_PID:-}" ] && [ -n "${PY:-}" ]; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      "$PY" tests/port-frei.py "$PORT" >/dev/null 2>&1 && break
      sleep 0.3
    done
    if ! "$PY" tests/port-frei.py "$PORT" >/dev/null 2>&1; then
      echo "Hinweis: Port $PORT ist noch belegt - da laeuft ein Backend"
      echo "         weiter. Unter Windows aufraeumen mit:"
      echo "           netstat -ano | grep -a $PORT"
      echo "           taskkill //F //PID <die letzte Zahl der Zeile>"
    fi
  fi
  # Unter Windows haelt der beendete Prozess die Datenbankdatei noch
  # einen Moment; 'rm' meldet dann "Device or resource busy" und laesst
  # den Ordner stehen. Ein paar Anlaeufe kosten nichts, unter Linux
  # gelingt der erste.
  for _ in 1 2 3 4 5; do
    rm -rf "$TMP" 2>/dev/null && break
    sleep 0.4
  done
  [ -d "$TMP" ] && rm -rf "$TMP" 2>/dev/null
  [ -d "$TMP" ] && echo "Hinweis: $TMP liess sich nicht raeumen (noch belegt)."
  return 0
}
trap aufraeumen EXIT INT TERM

# ---------------------------------------------------------------------
# Backend starten
# ---------------------------------------------------------------------
# Ab hier ist die Meldung ehrlich: dass Python laeuft, steht oben schon
# fest. Frueher landete jeder Grund, aus dem dieser Aufruf scheiterte,
# hier als "Port belegt" - auch ein fehlendes Python.
if ! "$PY" tests/port-frei.py "$PORT"; then
  echo "Port $PORT ist belegt. Anderen waehlen: CO37_TEST_PORT=8100 $0"
  exit 1
fi

echo "Backend auf Port $PORT, Daten in $TMP"
# --no-proxy-headers wie im Betrieb (F-58 der Pruefung vom 2026-09-03).
# Ohne das misst die Testreihe etwas anderes als die Anlage tut - die
# Pruefung, dass ein erfundenes X-Forwarded-For die Drosselung nicht
# umgeht, waere hier gruen und im Betrieb rot.
#
# Der Kommentar steht VOR dem Block, nicht darin: eine Kommentarzeile
# zwischen zwei mit "\" fortgesetzten Zeilen beendet den Befehl still,
# und die Umgebungsvariablen kaemen nicht mehr an.
(
  cd backend || exit 1
  CO37_SECRET_KEY="testsecret" \
  CO37_DB="sqlite:///$TMP_NATIV/co37.db" \
  CO37_DATA="$TMP_NATIV" \
  exec "$PY" -m uvicorn main:app --port "$PORT" --no-proxy-headers \
      > "$TMP/backend.log" 2>&1
) &
BACKEND_PID=$!

bereit=0
for _ in $(seq 1 40); do
  sleep 0.5
  if curl -sf --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    bereit=1; break
  fi
  # Frueh abbrechen, wenn der Prozess gar nicht mehr laeuft - sonst wartet
  # man zwanzig Sekunden auf etwas, das schon gestorben ist.
  kill -0 "$BACKEND_PID" 2>/dev/null || break
done

if [ "$bereit" -ne 1 ]; then
  echo "Backend nicht erreichbar. Letzte Zeilen:"
  tail -20 "$TMP/backend.log"
  exit 1
fi

# ---------------------------------------------------------------------
# Reihen durchlaufen
# ---------------------------------------------------------------------
export CO37_TEST_URL="http://127.0.0.1:$PORT"
# Fuer Reihen, die den Zeitpunkt der letzten Meldung eines Hosts verschieben
# muessen (offline-auftraege).
export CO37_TEST_DB="$TMP_NATIV/co37.db"

# ---------------------------------------------------------------------
# Eine Sitzung fuer alle Reihen
# ---------------------------------------------------------------------
# Frueher sprachen die Reihen das Backend mit dem globalen Admin-Token an
# (X-API-Key). Den gibt es nicht mehr - er lief nie ab, galt auf jeder
# Route und war die einzige Berechtigung, die keine Drosselung bremste.
#
# Stattdessen EINE Anmeldung hier, das Sitzungstoken geht als
# CO37_TEST_SESSION an alle Reihen. Bewusst nur einmal und bewusst hier:
# roles-test.py loest am Ende absichtlich die Anmeldedrosselung aus. Wuerde
# sich jede Reihe selbst anmelden, liefe alles danach in die Sperre. Eine
# bereits bestehende Sitzung beruehrt das nicht - gedrosselt wird nur die
# Anmelderoute.
SESSION=$(curl -s --max-time 10 -X POST \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"admin"}' \
  "http://127.0.0.1:$PORT/api/v1/login" \
  | "$PY" -c 'import sys,json; print(json.load(sys.stdin).get("session",""))' 2>/dev/null)

if [ -z "$SESSION" ]; then
  echo "Anmeldung am Testbackend fehlgeschlagen - ohne Sitzung laeuft keine Reihe."
  echo "Letzte Zeilen des Backends:"
  tail -20 "$TMP/backend.log"
  exit 1
fi

# Das Anfangspasswort muss geaendert werden, bevor irgendetwas anderes
# geht (F-16, ab 0.37.8). Genau das macht die frische Installation auch,
# und deshalb macht das Geruest es hier mit statt den Zwang fuer Tests
# abzuschalten: eine Absicherung, die im Testbetrieb nicht gilt, ist im
# Testbetrieb auch nicht geprueft.
#
# Die Sitzung wird beim Wechsel verworfen - danach also neu anmelden.
TESTPW="testlauf-passwort-2026"
curl -s --max-time 10 -X POST \
  -H "Content-Type: application/json" -H "X-Session: $SESSION" \
  -d "{\"old_password\":\"admin\",\"new_password\":\"$TESTPW\"}" \
  "http://127.0.0.1:$PORT/api/v1/me/password" > /dev/null

SESSION=$(curl -s --max-time 10 -X POST \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"admin\",\"password\":\"$TESTPW\"}" \
  "http://127.0.0.1:$PORT/api/v1/login" \
  | "$PY" -c 'import sys,json; print(json.load(sys.stdin).get("session",""))' 2>/dev/null)

if [ -z "$SESSION" ]; then
  echo "Anmeldung nach dem erzwungenen Passwortwechsel fehlgeschlagen."
  tail -20 "$TMP/backend.log"
  exit 1
fi
export CO37_TEST_SESSION="$SESSION"
export CO37_TEST_ADMIN_PW="$TESTPW"

# ---------------------------------------------------------------------
# Zeit je Reihe
# ---------------------------------------------------------------------
# Damit sichtbar ist, wo die Laufzeit hingeht, statt sie zu schaetzen.
#
# date +%s%N statt $EPOCHREALTIME: letzteres setzt das Dezimalzeichen
# nach Spracheinstellung, und mit deutschem Komma rechnet die Shell
# nicht. Kann date das nicht (dann bleibt das 'N' stehen), wird gar
# keine Zeit angezeigt - eine falsche waere schlimmer als keine.
jetzt_ms() {
  local t
  t=$(date +%s%N 2>/dev/null)
  case "$t" in
    ''|*[!0-9]*) echo "" ;;
    *) echo $((t / 1000000)) ;;
  esac
}

# ---------------------------------------------------------------------
# Reihen, die nebenher laufen
# ---------------------------------------------------------------------
# Diese vier teilen sich mit niemandem etwas: sie bringen ihre eigene
# Datenbank oder ihren eigenen Server mit und fassen weder das
# gemeinsame Backend auf $PORT noch dessen Sitzung an. Deshalb duerfen
# sie neben den uebrigen laufen, statt die Schlange aufzuhalten.
#
# Gemessen am 2026-11-01 brauchten sie zusammen rund die Haelfte der
# Gesamtzeit, bei einem Zehntel der Pruefungen: harness 51s, schluessel
# 26s, proxy-fallback 17s, qr 15s. Nacheinander ist das eine Minute
# Warten auf vier Reihen, die aufeinander gar nicht warten muessen.
#
# Wer hier eine Reihe eintraegt, muss das pruefen und nicht vermuten.
# Eine Reihe, die Hosts oder Benutzer im gemeinsamen Backend anlegt,
# gehoert NICHT hierher - sie greift den anderen in die Daten, und der
# Fehlschlag haengt dann davon ab, wer zuerst fertig war.
PARALLEL=" harness schluessel qr proxy-fallback "

ist_parallel() {
  case "$PARALLEL" in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

gesamt=0; fehlerhaft=0; uebersprungen=0
zeit_gesamt=0

# Ergebnis einer Reihe ausgeben und mitzaehlen. Eine Funktion, weil die
# nebenher laufenden Reihen erst am Ende ausgewertet werden und dabei
# genau dieselbe Behandlung brauchen wie die der Reihe nach.
auswerten() {
  local name="$1" ausgabe="$2" code="$3" ms="$4"
  local n dauer=""

  n=$(printf '%s\n' "$ausgabe" | grep -cE '^(ok|FEHLER)')
  gesamt=$((gesamt + n))

  # Jede Reihe schreibt als letzte Zeile "Reihe vollstaendig". Fehlt sie,
  # hat die Reihe ihr Ende nicht erreicht - ein ungefangenes sys.exit(0)
  # mittendrin ergab sonst Exitcode 0 und ein gruenes Haekchen fuer alles,
  # was danach nicht mehr lief. Das \r fuer Windows-Pythons unter Git Bash.
  if [ "$code" -eq 0 ] && ! printf '%s\n' "$ausgabe" | grep -qE '^Reihe vollstaendig'$'\r''?$'; then
    code=1
    ausgabe="$ausgabe
FEHLER Reihe endet ohne die Zeile \"Reihe vollstaendig\" - vorzeitig beendet?"
  fi

  if [ -n "$ms" ] && [ "$ms" -gt 0 ]; then
    zeit_gesamt=$((zeit_gesamt + ms))
    dauer=$(printf '%d.%01ds' $((ms / 1000)) $(((ms % 1000) / 100)))
  fi

  if [ "$code" -eq 0 ]; then
    printf '  \033[32m✓\033[0m %-16s %3d Prüfungen %8s\n' "$name" "$n" "$dauer"
  else
    fehlerhaft=$((fehlerhaft + 1))
    printf '  \033[31m✗\033[0m %-16s %3d Prüfungen %8s\n' "$name" "$n" "$dauer"
    printf '%s\n' "$ausgabe" | grep -E '^FEHLER' | sed 's/^/      /'
    # Bricht eine Reihe ab, statt Fehler zu melden, steht der Grund nur am
    # Ende der Ausgabe.
    #
    # Massgeblich ist, ob eine FEHLER-Zeile kam - NICHT, ob ueberhaupt
    # Pruefungen liefen. Vorher haeng das an "$n" -eq 0, und eine Reihe,
    # die nach 48 gruenen Pruefungen mit einem Rueckverfolg abstuerzte,
    # zeigte deshalb gar nichts: kein FEHLER, kein Ende der Ausgabe, nur
    # ein rotes Kreuz ohne Grund. Genau so ist watcher-sig unter Windows
    # zwei Runden lang unerklaerlich geblieben.
    if ! printf '%s\n' "$ausgabe" | grep -qE '^FEHLER'; then
      printf '%s\n' "$ausgabe" | tail -8 | sed 's/^/      /'
    fi
  fi

  if [ "$AUSFUEHRLICH" -eq 1 ]; then
    printf '%s\n' "$ausgabe" | sed 's/^/      /'
  fi
  return 0
}

# Erst die nebenher laufenden anstossen, dann die uebrigen der Reihe
# nach. Jede schreibt ihre Ausgabe in eine eigene Datei, damit sich die
# Meldungen nicht ineinanderschieben.
#
# Die Nummern der angestossenen Prozesse werden gesammelt, weil weiter
# unten GEZIELT auf sie gewartet werden muss. Ein blosses 'wait' wartet
# auf alle Hintergrundprozesse dieser Shell - und dazu gehoert das
# Backend, das bis zum Aufraeumen laeuft. Der Lauf bliebe stehen.
PAR_PIDS=""

for eintrag in "${REIHEN[@]}"; do
  name="${eintrag%% *}"
  befehl="${eintrag#* }"
  befehl="${befehl#"${befehl%%[![:space:]]*}"}"
  befehl="${befehl/PORT/$PORT}"
  befehl="${befehl/SESSION/$SESSION}"

  ist_parallel "$name" || continue
  [ -n "$NUR" ] && [ "$NUR" != "$name" ] && continue

  (
    p0=$(jetzt_ms)
    par_ausgabe=$($befehl 2>&1)
    par_code=$?
    p1=$(jetzt_ms)
    printf '%s' "$par_ausgabe" > "$TMP/par-$name.out"
    if [ -n "$p0" ] && [ -n "$p1" ]; then
      printf '%s %s\n' "$par_code" "$((p1 - p0))" > "$TMP/par-$name.meta"
    else
      printf '%s 0\n' "$par_code" > "$TMP/par-$name.meta"
    fi
  ) &
  PAR_PIDS="$PAR_PIDS $!"
done

echo

for eintrag in "${REIHEN[@]}"; do
  name="${eintrag%% *}"
  befehl="${eintrag#* }"
  befehl="${befehl#"${befehl%%[![:space:]]*}"}"
  befehl="${befehl/PORT/$PORT}"
  befehl="${befehl/SESSION/$SESSION}"

  if [ -n "$NUR" ] && [ "$NUR" != "$name" ]; then
    uebersprungen=$((uebersprungen + 1))
    continue
  fi

  # Laeuft schon nebenher, wird unten eingesammelt.
  ist_parallel "$name" && continue

  t0=$(jetzt_ms)
  ausgabe=$($befehl 2>&1)
  code=$?
  t1=$(jetzt_ms)

  ms=0
  if [ -n "$t0" ] && [ -n "$t1" ]; then
    ms=$((t1 - t0))
  fi

  auswerten "$name" "$ausgabe" "$code" "$ms"
done

# Die nebenher laufenden Reihen einsammeln. Sie stehen am Ende der
# Liste statt an ihrer Stelle - die Reihenfolge der Ausgabe gibt jetzt
# wieder, wann etwas fertig wurde, nicht wo es in REIHEN steht.
for pid in $PAR_PIDS; do
  wait "$pid" 2>/dev/null
done

for eintrag in "${REIHEN[@]}"; do
  name="${eintrag%% *}"

  ist_parallel "$name" || continue
  [ -n "$NUR" ] && [ "$NUR" != "$name" ] && continue

  if [ ! -f "$TMP/par-$name.meta" ]; then
    # Die Reihe wurde angestossen, hat aber nichts hinterlassen. Das
    # stillschweigend zu uebergehen hiesse, eine nicht gelaufene Reihe
    # als bestanden zu zaehlen.
    fehlerhaft=$((fehlerhaft + 1))
    printf '  \033[31m✗\033[0m %-16s %s\n' "$name" "kein Ergebnis hinterlassen"
    continue
  fi

  read -r par_code par_ms < "$TMP/par-$name.meta"
  auswerten "$name" "$(cat "$TMP/par-$name.out")" "$par_code" "$par_ms"
done

# ---------------------------------------------------------------------
# Ergebnis
# ---------------------------------------------------------------------
echo
# Nicht mehr mit grep gezaehlt: unter Windows steht in jedem Lauf ein
# Auszug aus der Ereignisschleife von Python, der nichts ueber CO-37
# sagt. tests/log-tracebacks.py entscheidet, was zaehlt - dort, wo die
# Entscheidung sich pruefen laesst.
tb_ausgabe=$("$PY" tests/log-tracebacks.py "$TMP_NATIV/backend.log" 2>&1)
tracebacks=$(printf '%s\n' "$tb_ausgabe" | head -1)
# Keine Zahl heisst: der Zaehler selbst ist kaputt. Das als "null
# Auszuege" durchgehen zu lassen, waere die dritte Meldung mit dem
# falschen Grund in dieser Datei.
case "$tracebacks" in
  ''|*[!0-9]*)
    echo "  Achtung: die Auszugszaehlung lief nicht"
    printf '%s\n' "$tb_ausgabe" | tail -5 | sed 's/^/      /'
    fehlerhaft=$((fehlerhaft + 1))
    tracebacks=0
    ;;
esac
if [ "$tracebacks" -gt 0 ]; then
  echo "  Achtung: $tracebacks Traceback(s) im Backend-Log"
  printf '%s\n' "$tb_ausgabe" | tail -n +2 | tail -20 | sed 's/^/      /'
  fehlerhaft=$((fehlerhaft + 1))
fi

[ "$uebersprungen" -gt 0 ] && echo "  $uebersprungen Reihe(n) übersprungen"

# Die Rechenzeit aller Reihen zusammen - NICHT die verstrichene Zeit.
# Vier Reihen laufen nebenher, ihre Sekunden zaehlen hier mit, obwohl
# die Uhr sie nur einmal gesehen hat. Die Summe ist deshalb groesser
# als die Dauer des Laufs, und das ist gewollt: sie zeigt, was eine
# Reihe kostet, waehrend 'time ./run-tests.sh' zeigt, was sie dich an
# Wartezeit kostet.
if [ "$zeit_gesamt" -gt 0 ]; then
  printf '  %d.%01ds Rechenzeit in den Reihen (vier laufen nebenher)\n' \
    $((zeit_gesamt / 1000)) $(((zeit_gesamt % 1000) / 100))
fi

if [ "$fehlerhaft" -eq 0 ]; then
  echo "  $gesamt Prüfungen, alle bestanden"
  exit 0
fi
echo "  $gesamt Prüfungen, $fehlerhaft Reihe(n) mit Fehlern"
exit 1
