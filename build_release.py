#!/usr/bin/env python3
"""
CO-37 - Update-Paket bauen.

    python build_release.py            Version aus backend/VERSION
    python build_release.py 0.33.0     setzt die Version vorher
    python build_release.py --no-sign  ohne Signatur

Ersetzt build_release.sh. Grund: das Shell-Skript braucht 'zip' und
'unzip', und Git Bash unter Windows bringt beide nicht mit. Python kann
ZIP-Dateien von Haus aus - damit laeuft das Bauen auf jedem Rechner
gleich.
"""

import argparse
import base64
import getpass
import hashlib
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

HIER = Path(__file__).resolve().parent

# Verzeichnisse und Dateien, die ins Paket gehoeren.
# tools/ ist NICHT dabei (F-45 der Pruefung vom 2026-08-31).
#
# make-license.py sagt in seiner zweiten Zeile selbst: "Gehoert NICHT auf
# den Server und nicht in das Auslieferungspaket" - und wurde trotzdem
# mitgeliefert, hier und in build_release.sh. Kein Schluesselmaterial
# betroffen (pruefe_keine_geheimnisse haelt *.pem heraus), aber
# sign-release.py --init lag damit auf jedem Kundensystem, und eine
# falsche Aussage im Quelltext ist das, woran man sich spaeter orientiert.
#
# Der Watcher fasst tools/ ohnehin nicht an: MANAGED_DIRS kennt nur
# backend, frontend, agent und packaging. Ein bereits installiertes
# tools/ bleibt also stehen und muss von Hand weg.
VERZEICHNISSE = ["backend", "frontend", "agent", "packaging", "tests"]

# Das signierte Windows-Agentenpaket (Installationsweg, B-2026-11-17-01).
# Entsteht nur mit --msi, nur fuer die Dauer des Baus, und wird vor jedem
# Bau entfernt: ein liegengebliebener Ordner aus einem frueheren Lauf
# darf nie in ein Paket wandern, zu dessen Version er nicht gehoert.
#
# Unter packaging/ und nicht auf oberster Ebene: der Watcher bis 0.51.x
# kopiert packaging/ beim Update vollstaendig mit, alles andere verwirft
# er. So kommt das Paket auch dann auf den Server, wenn noch der ALTE
# Watcher das Update ausfuehrt; der neue holt die Uebernahme nach seinem
# Start nach (signiertes_paket_nachholen). Gemessen am 2026-11-28.
# packaging/ wird ohnehin gesammelt - deshalb steht der Ordner unten in
# sammle() nicht noch einmal.
AGENT_PAKETE = "packaging/agent-pakete"
DATEIEN = [
    "update_watcher.py", "setup.sh", "build_packages.sh",
    "build_release.sh", "build_release.py", "migrate_to_co37.sh",
    "README.md", "REVERSE-PROXY.md", "CHECKMK-MONITORING.md", "GITHUB.md",
    "LICENSE", "run-tests.sh", ".gitignore", ".gitattributes",
]

# .log/.log.1: der Agent schreibt sein Protokoll neben agent.py. Wer ihn
# einmal im Projektverzeichnis von Hand startet, hat danach eine
# agent.log darin liegen - sie ist per .gitignore nicht im Repository,
# wanderte aber bis 0.36.12 in jedes Paket. Damit hing der Paketinhalt
# davon ab, was auf dem Baurechner zufaellig herumlag, und im schlechten
# Fall stuenden dort Hostnamen und Fehlermeldungen aus einem fremden Netz.
# ki-hinweise-test.py prueft das REPOSITORY (verfolgte Dateien, Pfade,
# Commit-Kopfdaten) und braucht dafuer git und ein .git. In einem
# entpackten Release-ZIP ist beides nicht da; die Reihe koennte dort
# also gar nicht gruen werden und waere beim Kunden eine rote Zeile ohne
# Sinn. Repo-Hygiene ist nicht Teil des Produkts.
AUSSCHLUSS = ("__pycache__", ".pyc", ".db", ".db-shm", ".db-wal", ".DS_Store",
              ".log", ".log.1", "ki-hinweise-test.py")
AUSSCHLUSS_ORDNER = ("__pycache__", "packaging/cache", "packaging/_msi_build")

# Diese Dateien brauchen im Paket das Ausfuehrungsrecht. Pythons
# ZIP-Werkzeug uebertraegt Dateirechte nicht von selbst - ohne das kaeme
# setup.sh beim Kunden ohne Ausfuehrungsrecht an und liesse sich nicht
# starten.
AUSFUEHRBAR = (".sh",)


def fehler(text: str):
    print(f"!!! {text}")
    sys.exit(1)


# ======================================================================
# Versionsnummern
# ======================================================================
def setze_versionen(version: str):
    """
    Traegt die Version an allen Stellen ein.

    Der Agent traegt dieselbe Nummer wie das System. Zwei getrennte
    Versionen haben nur verwirrt - und beim Wechsel des Schemas ging die
    Paketversion rueckwaerts, worauf apt die Installation als Downgrade
    verweigert hat.
    """
    ersetzungen = [
        ("agent/agent.py", r'^AGENT_VERSION = .*',
         f'AGENT_VERSION = "{version}"'),
        ("update_watcher.py", r'^WATCHER_VERSION = .*',
         f'WATCHER_VERSION = "{version}"'),
        # Kennung der Oberflaeche. Die Selbstdiagnose im Backend sucht
        # genau diese Zeile; ohne sie meldet sie dauerhaft eine
        # Oberflaeche ohne Kennung.
        ("frontend/index.html", r'CO37_FRONTEND_VERSION: .*',
         f'CO37_FRONTEND_VERSION: {version} -->'),
    ]
    for name, muster, neu in ersetzungen:
        p = HIER / name
        text = p.read_text(encoding="utf-8")
        text, n = re.subn(muster, neu, text, count=1, flags=re.M)
        if n != 1:
            fehler(f"In {name} liess sich die Version nicht setzen "
                   f"(Muster nicht gefunden).")
        # newline="" verhindert, dass Windows die Zeilenenden umschreibt.
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    print(f"Agent-, Watcher- und Frontend-Version auf {version} gesetzt")


def pruefe_versionen(version: str):
    """
    Gegenpruefung. Eine vergessene Nummer faellt sonst erst im Betrieb
    auf, und zwar als scheinbar nicht erneuerter Watcher.
    """
    for name, var in (("agent/agent.py", "AGENT_VERSION"),
                      ("update_watcher.py", "WATCHER_VERSION")):
        text = (HIER / name).read_text(encoding="utf-8")
        m = re.search(rf'^{var} = "([^"]*)"', text, re.M)
        if not m or m.group(1) != version:
            fehler(f"{var} in {name} steht auf "
                   f"'{m.group(1) if m else '?'}', erwartet '{version}'.")

    text = (HIER / "frontend/index.html").read_text(encoding="utf-8")
    m = re.search(r"CO37_FRONTEND_VERSION: ([0-9.]+)", text)
    if not m or m.group(1) != version:
        fehler(f"CO37_FRONTEND_VERSION steht auf "
               f"'{m.group(1) if m else '?'}', erwartet '{version}'.")


# ======================================================================
# Sicherungen vor dem Packen
# ======================================================================
def pruefe_keine_geheimnisse():
    """
    Kein privater Schluessel im Projektverzeichnis.

    Er gehoert nach ~/.co37 und niemals hierher. Laege er trotzdem hier -
    versehentlich hineinkopiert, aus einer Sicherung zurueckgeholt - waere
    er sonst in jedem ausgelieferten Paket.
    """
    # Ordner, die nie ins Paket wandern. Ohne sie durchsucht rglob auch
    # eine virtuelle Umgebung im Projektverzeichnis - und certifi bringt
    # dort cacert.pem mit, ein Buendel oeffentlicher Wurzelzertifikate
    # ohne einen einzigen privaten Schluessel. Am 2026-09-07 hat genau
    # das einen Bau abgebrochen: die Meldung sagte "Privater Schluessel
    # gefunden", und es war keiner.
    #
    # Die Muster treffen den DATEINAMEN, nicht den Inhalt. Das ist in
    # Ordnung, solange nur durchsucht wird, was auch ausgeliefert wird.
    NICHT_IM_PAKET = {".git", ".venv", "venv", "env", "node_modules",
                      "__pycache__", ".mypy_cache", ".pytest_cache",
                      ".ruff_cache", "htmlcov"}
    MUSTER = ("*.pem", "*.key", "license-private*", "release-private*")

    treffer = []
    for muster in MUSTER:
        for p in HIER.rglob(muster):
            if NICHT_IM_PAKET & set(p.parts) or p.name == "secret.key":
                continue
            treffer.append(p.relative_to(HIER))

    # Und dieselbe Frage noch einmal an der Stelle, an der sie wirklich
    # zaehlt: an der Dateiliste des Pakets. Die Suche oben laesst Ordner
    # aus - wuerde einer davon eines Tages doch mitgeliefert, faenden wir
    # es hier. Der Paketinhalt ist eine weisse Liste, Fehlalarme kann es
    # also nicht geben.
    import fnmatch
    for pfad, name in sammle():
        if pfad.name == "secret.key":
            continue
        if any(fnmatch.fnmatch(pfad.name, m) for m in MUSTER):
            rel = pfad.relative_to(HIER)
            if rel not in treffer:
                treffer.append(rel)
    if treffer:
        print("!!! Privater Schluessel im Projektverzeichnis gefunden:")
        for t in sorted(set(str(t) for t in treffer)):
            print(f"    {t}")
        print("    Er darf nicht ins Paket. Nach ~/.co37 verschieben und "
              "erneut bauen.")
        sys.exit(1)


def managed_files() -> list:
    """Was der Watcher austauschen will - steht in update_watcher.py."""
    text = (HIER / "update_watcher.py").read_text(encoding="utf-8")
    m = re.search(r"MANAGED_FILES = \[(.*?)\]", text, re.S)
    return re.findall(r'"([^"]+)"', m.group(1)) if m else []


# ======================================================================
# Packen
# ======================================================================
def sammle() -> list:
    """Alle Dateien, die ins Paket gehoeren, als (Pfad, Name im Paket)."""
    raus = []

    def passt(p: Path) -> bool:
        rel = p.relative_to(HIER).as_posix()
        if any(rel.startswith(o + "/") or f"/{o}/" in f"/{rel}"
               for o in AUSSCHLUSS_ORDNER):
            return False
        return not any(p.name.endswith(e) or e == p.name for e in AUSSCHLUSS)

    for name in VERZEICHNISSE:
        d = HIER / name
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if p.is_file() and passt(p):
                raus.append((p, p.relative_to(HIER).as_posix()))

    for name in DATEIEN:
        p = HIER / name
        if p.is_file():
            raus.append((p, name))

    return raus


def packe(ziel: Path, dateien: list):
    with zipfile.ZipFile(ziel, "w", zipfile.ZIP_DEFLATED) as zf:
        for pfad, name in dateien:
            info = zipfile.ZipInfo.from_file(pfad, name)
            info.compress_type = zipfile.ZIP_DEFLATED
            # Rechte ausdruecklich setzen. Ohne das kaemen Shell-Skripte
            # ohne Ausfuehrungsrecht beim Kunden an - unter Windows gibt
            # es dieses Recht gar nicht, es kann also nicht uebernommen
            # werden.
            ausfuehrbar = name.endswith(AUSFUEHRBAR) or name in (
                "packaging/checkmk/co37_monitoring",
                "packaging/checkmk/co37_agent")
            rechte = 0o755 if ausfuehrbar else 0o644
            info.external_attr = (stat.S_IFREG | rechte) << 16
            zf.writestr(info, pfad.read_bytes())


def pruefe_paket(ziel: Path):
    """
    Alles, was der Watcher austauschen will, muss auch im Paket liegen.

    Fehlt eine Datei, ueberspringt er sie stillschweigend - und die
    Korrektur daran erreicht den Betrieb nie.
    """
    with zipfile.ZipFile(ziel) as zf:
        drin = set(zf.namelist())
    fehlend = [f for f in managed_files() if f not in drin]
    if fehlend:
        print("!!! Diese Dateien stehen in MANAGED_FILES, fehlen aber im Paket:")
        print("   " + " ".join(fehlend))
        print("    Der Watcher wuerde sie stillschweigend ueberspringen.")
        ziel.unlink(missing_ok=True)
        sys.exit(1)


# ======================================================================
# Passphrase des Signaturschluessels (0.37.21)
# ======================================================================
# Der private Signaturschluessel liegt seit 0.37.21 verschluesselt. Ohne
# den folgenden Umweg wuerde er DREIMAL je Bau nach der Passphrase
# fragen - einmal fuer agent.py, einmal fuer die Gegenprobe darueber,
# einmal fuer das Paket.
#
# Schlimmer: signiere() und signiere_agent() rufen das Werkzeug mit
# capture_output=True auf. Die Eingabeaufforderung von getpass ginge
# damit in den abgefangenen Strom und waere unsichtbar - der Bau saehe
# aus, als haenge er, und stuende in Wahrheit auf einer Eingabe, die
# niemand sieht.
#
# Also: hier einmal fragen, im Speicher halten, und ueber die Umgebung
# NUR DER KINDPROZESSE weiterreichen. Nicht ueber os.environ des eigenen
# Prozesses - das wuerde an alles vererbt, was sonst noch gestartet wird.
PRIVATER_SCHLUESSEL = Path.home() / ".co37" / "release-private.pem"
if os.environ.get("CO37_LICENSE_HOME"):
    PRIVATER_SCHLUESSEL = (Path(os.environ["CO37_LICENSE_HOME"])
                           / "release-private.pem")

_UMGEBUNG = {}


def passphrase_vorbereiten():
    """
    Wenn der Schluessel verschluesselt ist: einmal fragen und pruefen.

    Geprueft wird SOFORT, nicht erst beim ersten Signieren. Ein Vertipper
    soll vor dem Bau auffallen und nicht mittendrin - zu dem Zeitpunkt
    sind die Versionsnummern schon in die Dateien geschrieben.
    """
    if not PRIVATER_SCHLUESSEL.is_file():
        return
    # Am PEM-Kopf ablesbar, ohne zu entschluesseln und ohne cryptography.
    if b"ENCRYPTED PRIVATE KEY" not in PRIVATER_SCHLUESSEL.read_bytes():
        return

    werkzeug = HIER / "tools" / "sign-release.py"
    if not werkzeug.is_file():
        return

    # Dieselbe Frage wie in tools/schluessel.py, und deshalb dieselbe
    # Antwort: sys.stdin.isatty() taugt unter Windows nicht, dort meldet
    # auch NUL ein Zeichengeraet. Die Funktion wird von dort geholt statt
    # hier ein zweites Mal geschrieben - eine Zweitfassung waere genau
    # der Fehler, der in dieser Baustrecke schon einmal steckte.
    sys.path.insert(0, str(HIER / "tools"))
    from schluessel import _tastatur_da  # noqa: E402
    if not _tastatur_da():
        fehler("Der Signaturschluessel ist mit einer Passphrase geschuetzt,\n"
               "aber hier sitzt niemand an der Tastatur. Ohne Terminal\n"
               "laesst sich nicht signieren - mit --no-sign bauen oder von\n"
               "Hand aufrufen.")

    pw = getpass.getpass("Passphrase fuer den Signaturschluessel: ")
    umgebung = dict(os.environ, CO37_RELEASE_PASSPHRASE=pw)
    r = subprocess.run([sys.executable, str(werkzeug), "--schluessel-pruefen"],
                       capture_output=True, text=True, env=umgebung)
    if r.returncode != 0:
        fehler((r.stdout + r.stderr).strip() or "Die Passphrase passt nicht.")
    _UMGEBUNG["CO37_RELEASE_PASSPHRASE"] = pw
    print("Passphrase angenommen.")


def _kindumgebung():
    """Die Umgebung fuer sign-release.py - nur dort steht die Passphrase."""
    return dict(os.environ, **_UMGEBUNG) if _UMGEBUNG else None


def signiere(ziel: Path) -> bool:
    """
    Signiert das Paket, wenn ein privater Signaturschluessel vorliegt.

    Ohne Schluessel kein Fehler: wer aus dem Quelltext baut, signiert
    nichts und hat auch nichts davon.
    """
    werkzeug = HIER / "tools" / "sign-release.py"
    if not werkzeug.is_file():
        return False
    r = subprocess.run([sys.executable, str(werkzeug), str(ziel)],
                       capture_output=True, text=True, env=_kindumgebung())
    if r.returncode != 0:
        # Kein Abbruch: ohne Schluessel ist das der Normalfall.
        print(f"    (nicht signiert: {r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr.strip()})")
        return False
    print(r.stdout.rstrip())
    return True


def signiere_agent() -> bool:
    """
    Signiert agent/agent.py, damit der Agent seine eigene Aktualisierung
    pruefen kann (F-07 der Sicherheitspruefung vom 2026-08-22).

    Reihenfolge ist entscheidend und deshalb hier festgehalten: das muss
    NACH setze_versionen() geschehen - die schreibt die Zeile
    AGENT_VERSION in die Datei und aendert damit ihre Pruefsumme - und VOR
    sammle(), damit die entstandene .sig mit ins Paket wandert. Beides
    falschherum faellt nicht beim Bauen auf, sondern erst, wenn ein Agent
    beim Kunden die Aktualisierung ablehnt.

    Ohne privaten Schluessel kein Fehler, aber die alte .sig muss weg:
    sonst bliebe eine Signatur zu einer frueheren Fassung liegen, wanderte
    ins Paket, und jeder Agent mit ausgeliefertem Schluessel wiese die
    Aktualisierung mit "Signatur passt nicht" zurueck. Eine fehlende
    Signatur ist die ehrlichere Auskunft.
    """
    quelle = HIER / "agent" / "agent.py"
    sig = quelle.with_name(quelle.name + ".sig")
    # sign-release.py legt neben der Signatur auch eine .sha256 an. Beim
    # Paket ist die zum Abgleich von Hand gedacht; hier braucht sie
    # niemand und im Paket waere sie nur eine zweite Wahrheit.
    summe = quelle.with_name(quelle.name + ".sha256")
    werkzeug = HIER / "tools" / "sign-release.py"
    sig.unlink(missing_ok=True)
    summe.unlink(missing_ok=True)
    if not werkzeug.is_file():
        return False
    r = subprocess.run([sys.executable, str(werkzeug), str(quelle)],
                       capture_output=True, text=True, env=_kindumgebung())
    summe.unlink(missing_ok=True)
    if r.returncode != 0 or not sig.is_file():
        print("    (agent.py nicht signiert - Agents mit ausgeliefertem "
              "Schluessel lehnen die Selbstaktualisierung ab)")
        sig.unlink(missing_ok=True)
        return False

    # Gegenprobe mit dem ausgelieferten oeffentlichen Schluessel - genau
    # dem, den der Agent spaeter benutzt. Faengt ab, was hier am ehesten
    # schiefgeht: eine Signatur ueber einen Stand, den es nach dem
    # naechsten Schreibvorgang so nicht mehr gibt.
    p = subprocess.run([sys.executable, str(werkzeug), "--pruefen", str(quelle)],
                       capture_output=True, text=True, env=_kindumgebung())
    if p.returncode != 0:
        sig.unlink(missing_ok=True)
        fehler(f"Die Signatur von agent.py passt nicht zur Datei: "
               f"{(p.stdout + p.stderr).strip()[:200]}")
    print(f"agent/agent.py signiert -> {sig.name}")
    return True


# ======================================================================
# Signiertes Windows-Agentenpaket (--msi)
# ======================================================================
def msi_pruefen(msi: Path) -> tuple:
    """
    Inhalt des MSI gegen die Quellen (tools/msi-inhalt.py), auf diesem
    Rechner. Rueckgabe: (Abweichungen, ProductVersion).

    Eigene Funktion, damit die Pruefreihe sie ersetzen kann - msiexec gibt
    es nur unter Windows.
    """
    spec = importlib.util.spec_from_file_location(
        "co37_msi_inhalt", HIER / "tools" / "msi-inhalt.py")
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul.pruefe_msi(msi, HIER / "agent" / "agent.py",
                            HIER / "backend" / "release_key.pub")


def msi_kopieren(msi: Path, version: str) -> Path:
    """
    Kopiert das MSI nach agent-pakete/, BEVOR es geprueft wird. Geprueft,
    gehasht und signiert wird danach nur diese Kopie: wer die Quelldatei
    nach der Pruefung tauscht, aendert nichts mehr am Paket.
    """
    ziel = HIER / AGENT_PAKETE
    shutil.rmtree(ziel, ignore_errors=True)
    ziel.mkdir()
    kopie = ziel / f"co37-agent-{version}.msi"
    shutil.copyfile(msi, kopie)
    return kopie


def agent_pakete_anlegen(kopie: Path, version: str):
    """
    Legt neben der gepruefften Kopie (msi_kopieren) Erklaerung und Signatur
    an und prueft die Signatur gegen den ausgelieferten Schluessel -
    denselben, den der Agent spaeter benutzt.
    """
    sys.path.insert(0, str(HIER / "backend"))
    import installpaket  # noqa: E402
    spec = importlib.util.spec_from_file_location(
        "co37_build_msi_release", HIER / "packaging" / "build_msi.py")
    bm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bm)

    ziel = kopie.parent
    name = kopie.name
    pins = bm.lies_pins((HIER / "agent" / "requirements.txt")
                        .read_text(encoding="utf-8"))
    erklaerung = ziel / (name + ".erklaerung")
    erklaerung.write_bytes(installpaket.schreibe_erklaerung(
        name, version, hashlib.sha256(kopie.read_bytes()).hexdigest(),
        bm.PY_VERSION, {bm.normname(n): v for n, v in pins.items()}))

    werkzeug = HIER / "tools" / "sign-release.py"
    r = subprocess.run([sys.executable, str(werkzeug), "--erklaerung",
                        str(erklaerung)], capture_output=True, text=True,
                       env=_kindumgebung())
    sig = erklaerung.with_name(erklaerung.name + ".sig")
    if r.returncode != 0 or not sig.is_file():
        shutil.rmtree(ziel, ignore_errors=True)
        fehler(f"Erklaerung zum MSI nicht signiert: "
               f"{(r.stdout + r.stderr).strip()[-200:]}")

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey)
    roh = (HIER / "backend" / "release_key.pub").read_text(encoding="ascii").strip()
    pub = Ed25519PublicKey.from_public_bytes(
        base64.urlsafe_b64decode(roh + "=" * (-len(roh) % 4)))
    try:
        installpaket.pruefe_signatur(erklaerung.read_bytes(),
                                     sig.read_text(encoding="ascii"), pub)
    except ValueError as exc:
        shutil.rmtree(ziel, ignore_errors=True)
        fehler(f"Signatur der Erklaerung passt nicht zum ausgelieferten "
               f"Schluessel: {exc}")
    print(f"{AGENT_PAKETE}/{name} samt Erklaerung signiert")


# ======================================================================
def main():
    p = argparse.ArgumentParser(description="CO-37 Update-Paket bauen.")
    p.add_argument("version", nargs="?", help="Version, sonst backend/VERSION")
    p.add_argument("--no-sign", action="store_true",
                   help="nicht signieren, auch wenn ein Schluessel vorliegt")
    p.add_argument("--kein-archiv", action="store_true",
                   help="alte Pakete liegen lassen statt ins Archiv zu schieben")
    p.add_argument("--behalten", type=int, default=2,
                   help="wie viele Pakete im Ordner bleiben (Vorgabe 2)")
    p.add_argument("--nur-stempeln", action="store_true",
                   help="nur die Versionen setzen (Schritt 1 des Release-Baus); "
                        "danach committen, pushen, MSI bauen, dann --msi")
    p.add_argument("--msi", metavar="DATEI",
                   help="vom Baurechner kopiertes Agent-MSI pruefen, signieren "
                        "und ins Paket legen (Schritt 2); die Versionen muessen "
                        "schon gestempelt sein")
    a = p.parse_args()
    if a.nur_stempeln and a.msi:
        fehler("--nur-stempeln und --msi schliessen sich aus.")
    if a.msi and (a.no_sign or a.version):
        fehler("--msi verlangt eine Signatur und nimmt die Version aus "
               "backend/VERSION - keine Version und kein --no-sign angeben.")


    # Passphrase GANZ am Anfang, vor der ersten Schreiboperation. Steht
    # sie weiter unten, hat setze_versionen() die Versionsnummern schon in
    # agent.py, update_watcher.py und index.html geschrieben - und ein
    # Vertipper hinterlaesst einen halb angehobenen Arbeitsstand, den
    # niemand als solchen erkennt.
    if not a.no_sign and not a.nur_stempeln:
        passphrase_vorbereiten()

    # Und aus demselben Grund AUCH die Geheimnissuche hierher, vor die
    # erste Schreiboperation.
    #
    # Sie stand bis 0.37.23 hinter setze_versionen(), also genau da, wovor
    # der Kommentar oben warnt. Am 2026-09-07 ist sie angeschlagen: der
    # Bau brach ab, die Versionsnummern standen aber schon in vier
    # Dateien - ein halb angehobener Arbeitsstand, der prompt als
    # "Version 0.37.23" eingecheckt wurde, ohne dass es ein Paket dazu
    # gab. Derselbe Fehler wie bei der Passphrase, eine Zeile weiter
    # unten, und deshalb ein Jahr lang uebersehen.
    #
    # Regel: alles, was abbrechen kann und nicht vom Ergebnis abhaengt,
    # gehoert VOR die erste Schreiboperation. pruefe_versionen() gehoert
    # nicht dazu - sie prueft nach, was setze_versionen() geschrieben hat.
    pruefe_keine_geheimnisse()

    # agent-pakete/ ist Arbeitsordner und wird gleich geleert; ein MSI
    # darin waere danach weg.
    if a.msi and (HIER / AGENT_PAKETE).resolve() in Path(a.msi).resolve().parents:
        fehler(f"Das MSI liegt in {AGENT_PAKETE}/, dem Arbeitsordner dieses "
               "Skripts - bitte von ausserhalb angeben.")

    # Altbestand weg, bevor irgendetwas gesammelt wird.
    shutil.rmtree(HIER / AGENT_PAKETE, ignore_errors=True)

    if a.nur_stempeln:
        vfile = HIER / "backend" / "VERSION"
        if a.version:
            with open(vfile, "w", encoding="ascii", newline="\n") as fh:
                fh.write(a.version + "\n")
        version = vfile.read_text(encoding="ascii").strip()
        setze_versionen(version)
        pruefe_versionen(version)
        print(f"Versionen auf {version} gesetzt. Weiter: committen, pushen, "
              f"MSI auf dem Baurechner aus diesem Commit bauen, dann "
              f"build_release.py --msi <datei>.")
        return

    vfile = HIER / "backend" / "VERSION"
    if a.version:
        with open(vfile, "w", encoding="ascii", newline="\n") as fh:
            fh.write(a.version + "\n")
    version = vfile.read_text(encoding="ascii").strip()

    if a.msi:
        # Gestempelt sein muss der Stand schon (Schritt 1): das MSI auf dem
        # Baurechner enthaelt das gestempelte agent.py. Ein erneutes
        # Stempeln hier aenderte nichts - und wenn doch, passte das MSI
        # nicht mehr zum ZIP.
        pruefe_versionen(version)
        msi = Path(a.msi)
        if not msi.is_file():
            fehler(f"MSI nicht gefunden: {msi}")
        msi = msi_kopieren(msi, version)
        abweichungen, msi_version = msi_pruefen(msi)
        if abweichungen or msi_version != version:
            shutil.rmtree(HIER / AGENT_PAKETE, ignore_errors=True)
        if abweichungen:
            fehler("Das MSI passt nicht zu den Quellen und wird nicht "
                   "signiert:\n  " + "\n  ".join(abweichungen[:20]))
        if msi_version != version:
            fehler(f"Das MSI hat die Version {msi_version or '?'}, gebaut wird "
                   f"{version}.")
    else:
        setze_versionen(version)
        pruefe_versionen(version)

    if not a.no_sign:
        signiere_agent()
    else:
        # Auch hier weg - siehe Begruendung in signiere_agent().
        (HIER / "agent" / "agent.py.sig").unlink(missing_ok=True)
        (HIER / "agent" / "agent.py.sha256").unlink(missing_ok=True)
    # Getrennt vom Zweig oben: das else gehoert zur Signatur, nicht zum
    # MSI. Haengt es an "if a.msi", loescht ein signierter Bau ohne MSI
    # agent.py.sig gleich wieder (zweite Gesamtpruefung, 2026-11-29).
    if a.msi:
        agent_pakete_anlegen(msi, version)

    ziel = HIER / f"co37_v{version.replace('.', '_')}.zip"
    ziel.unlink(missing_ok=True)

    dateien = sammle()
    packe(ziel, dateien)
    pruefe_paket(ziel)

    shutil.rmtree(HIER / AGENT_PAKETE, ignore_errors=True)

    groesse = ziel.stat().st_size
    summe = hashlib.sha256(ziel.read_bytes()).hexdigest()
    print(f"{ziel.name}  ({groesse // 1024} KB, {len(dateien)} Dateien)")
    print(f"SHA-256: {summe}")

    if not a.no_sign:
        signiere(ziel)

    if not a.kein_archiv:
        archiviere_alte(a.behalten)


def archiviere_alte(behalten: int):
    """
    Schiebt alte Pakete ins Archiv - als eigener Prozess, wie beim
    Signieren, damit der Dateiname mit Bindestrich kein Importproblem ist.

    Bewusst zum Schluss und ausdruecklich fehlertolerant: das frische
    Paket ist zu diesem Zeitpunkt gebaut und signiert. Scheitert das
    Aufraeumen - Ziel nicht beschreibbar, Datei gesperrt - darf der Bau
    deswegen nicht als gescheitert dastehen. Ein Hinweis genuegt.
    """
    werkzeug = HIER / "tools" / "archiv-pakete.py"
    if not werkzeug.is_file():
        return
    r = subprocess.run(
        [sys.executable, str(werkzeug), "--behalten", str(behalten)],
        capture_output=True, text=True)
    ausgabe = (r.stdout or "").rstrip() or (r.stderr or "").rstrip()
    if ausgabe:
        print(ausgabe)
    if r.returncode != 0:
        print("Hinweis: Archivieren fehlgeschlagen. Das Paket selbst ist fertig.")


if __name__ == "__main__":
    main()
