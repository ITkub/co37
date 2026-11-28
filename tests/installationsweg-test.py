"""
CO-37 - signierter Installationsweg fuer den Windows-Agenten.

Anlass ist B-2026-11-17-01: die Selbstaktualisierung ersetzt nur
agent.py. Python-Laufzeit und Bibliotheken kommen nur ueber das MSI auf
einen Host. Der Installationsweg bringt dieses MSI ueber CO-37 hin, und
zwar nur mit der Signatur des Herausgebers - ein Installer, den SYSTEM
ausfuehrt, ist beliebiger Code.

Teil 1 prueft das Format der signierten Erklaerung und ihre Signatur.
Legt sich dafuer ein eigenes Schluesselpaar in einem temporaeren
Verzeichnis an; der echte private Schluessel ist weder vorhanden noch
noetig. Braucht kein Backend und kein Netz.

    python3 tests/installationsweg-test.py
"""

import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

WURZEL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WURZEL / "backend"))
sys.path.insert(0, str(WURZEL / "tools"))

TMP = Path(tempfile.mkdtemp())
fails = 0


def check(label, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print(f"{'ok    ' if ok else 'FEHLER'} {label}"
          f"{'  -> ' + str(extra) if extra else ''}")


def b64(roh: bytes) -> str:
    return base64.urlsafe_b64encode(roh).decode("ascii").rstrip("=")


def abgelehnt(fn, *args) -> str:
    """Leerer Text heisst: NICHT abgelehnt."""
    try:
        fn(*args)
    except ValueError as exc:
        return str(exc) or "ValueError ohne Text"
    return ""


import installpaket  # noqa: E402

# ----------------------------------------------------------------------
print("--- Teil 1: Erklaerung ---")

PAKETE = {"certifi": "2026.10.23", "cryptography": "50.0.1",
          "idna": "3.19", "urllib3": "2.8.0"}
SUMME = "ab" * 32

roh = installpaket.schreibe_erklaerung(
    "co37-agent-0.52.0.msi", "0.52.0", SUMME, "3.14.10", PAKETE)
check("Erklaerung ist bytes", isinstance(roh, bytes))
check("endet auf LF", roh.endswith(b"\n"))
check("kein CR", b"\r" not in roh)
check("beginnt mit der Formatkennung",
      roh.startswith(b"format=co37-install-v1\n"), roh[:30])

gelesen = installpaket.lies_erklaerung(roh)
check("Rundlauf: datei", gelesen.get("datei") == "co37-agent-0.52.0.msi")
check("Rundlauf: version", gelesen.get("version") == "0.52.0")
check("Rundlauf: sha256", gelesen.get("sha256") == SUMME)
check("Rundlauf: python", gelesen.get("python") == "3.14.10")
check("Rundlauf: pakete", gelesen.get("pakete") == PAKETE, gelesen.get("pakete"))

zeilen = roh.decode("utf-8").splitlines()
paket_zeilen = [z for z in zeilen if z.startswith("paket=")]
check("Pakete nach Name sortiert", paket_zeilen == sorted(paket_zeilen))


def variante(ersetzen=None, text=None) -> bytes:
    t = text if text is not None else roh.decode("utf-8")
    for alt, neu in (ersetzen or []):
        t = t.replace(alt, neu, 1)
    return t.encode("utf-8")


FAELLE = [
    ("CR in der Datei", roh.replace(b"\n", b"\r\n")),
    ("ohne abschliessendes LF", roh[:-1]),
    ("unbekannter Schluessel", roh + b"extra=1\n"),
    ("doppelter Schluessel",
     variante([("python=3.14.10\n", "python=3.14.10\npython=3.14.10\n")])),
    ("falsche Reihenfolge",
     variante([("version=0.52.0\nsha256=" + SUMME,
                "sha256=" + SUMME + "\nversion=0.52.0")])),
    ("datei passt nicht zur version",
     variante([("datei=co37-agent-0.52.0.msi", "datei=co37-agent-0.51.0.msi")])),
    ("sha256 mit Grossbuchstaben", variante([(SUMME, SUMME.upper())])),
    ("sha256 mit 63 Stellen", variante([(SUMME, SUMME[:-1])])),
    ("version 0.52", variante([("version=0.52.0", "version=0.52"),
                               ("co37-agent-0.52.0.msi", "co37-agent-0.52.msi")])),
    ("paket ohne ==", variante([("paket=idna==3.19", "paket=idna3.19")])),
    ("paket mit Pfadzeichen", variante([("paket=idna==3.19",
                                         "paket=../idna==3.19")])),
    ("ohne Pakete", variante(text="".join(
        z + "\n" for z in zeilen if not z.startswith("paket=")))),
    ("Paket doppelt", variante([("paket=idna==3.19\n",
                                 "paket=idna==3.19\npaket=idna==3.19\n")])),
    ("format v2", variante([("co37-install-v1", "co37-install-v2")])),
    # Formal gueltig, nur zu gross - sonst faellt sie aus anderem Grund.
    ("ueber 4096 Byte", roh + "".join(
        f"paket=zz{i:04d}==1.0\n" for i in range(300)).encode()),
    ("leere Datei", b""),
    ("kein UTF-8", roh.replace(b"0.52.0", b"0.5\xff.0", 1)),
    ("Leerzeichen am Wert", variante([("python=3.14.10", "python=3.14.10 ")])),
]
for name, daten in FAELLE:
    grund = abgelehnt(installpaket.lies_erklaerung, daten)
    check(f"abgelehnt: {name}", bool(grund), grund[:60])

check("schreibe_erklaerung prueft selbst (version)",
      bool(abgelehnt(installpaket.schreibe_erklaerung,
                     "co37-agent-x.msi", "x", SUMME, "3.14.10", PAKETE)))

# ----------------------------------------------------------------------
print("--- Teil 1: Signatur ---")

privat = Ed25519PrivateKey.generate()
pub = privat.public_key()
fremd = Ed25519PrivateKey.generate()

zeile = f"v1 ed25519 {b64(privat.sign(roh))}\n"
check("echte Signatur wird angenommen",
      not abgelehnt(installpaket.pruefe_signatur, roh, zeile, pub))

SIG_FAELLE = [
    ("ein Byte der Erklaerung geaendert", roh.replace(b"3.14.10", b"3.14.11"), zeile),
    ("Praefix v2", roh, zeile.replace("v1 ", "v2 ", 1)),
    ("Verfahren ecdsa", roh, zeile.replace("ed25519", "ecdsa", 1)),
    ("zwei Signaturen in einer Zeile", roh, zeile.rstrip("\n") + " "
     + b64(privat.sign(roh)) + "\n"),
    ("leere Zeile", roh, ""),
    ("beschaedigtes base64", roh, "v1 ed25519 !!!\n"),
    ("fremder Schluessel", roh, f"v1 ed25519 {b64(fremd.sign(roh))}\n"),
    ("Signatur ueber den SHA-256 statt die Bytes", roh,
     "v1 ed25519 " + b64(privat.sign(__import__("hashlib").sha256(roh)
                                     .hexdigest().encode())) + "\n"),
]
for name, daten, z in SIG_FAELLE:
    grund = abgelehnt(installpaket.pruefe_signatur, daten, z, pub)
    check(f"Signatur abgelehnt: {name}", bool(grund), grund[:60])

# ----------------------------------------------------------------------
print("--- Teil 1: sign-release.py --erklaerung ---")

PW = "kerze-anker-wolke-nebel"
import schluessel  # noqa: E402

heim = TMP / "heim"
heim.mkdir()
schluessel.schluessel_schreiben(heim / "release-private.pem",
                                schluessel.als_pem(privat, PW.encode()))
datei = TMP / "co37-agent-0.52.0.msi.erklaerung"
datei.write_bytes(roh)
umgebung = dict(os.environ, CO37_LICENSE_HOME=str(heim),
                CO37_RELEASE_PASSPHRASE=PW)
r = subprocess.run([sys.executable, str(WURZEL / "tools" / "sign-release.py"),
                    "--erklaerung", str(datei)],
                   capture_output=True, text=True, env=umgebung)
check("sign-release.py --erklaerung laeuft", r.returncode == 0,
      (r.stdout + r.stderr).strip()[-200:])
sig_datei = datei.with_name(datei.name + ".sig")
check("legt <datei>.sig an", sig_datei.is_file())
if sig_datei.is_file():
    text = sig_datei.read_bytes()
    check("Signaturdatei ist eine Zeile mit LF",
          text.count(b"\n") == 1 and text.endswith(b"\n") and b"\r" not in text)
    check("Signatur von sign-release.py wird angenommen",
          not abgelehnt(installpaket.pruefe_signatur, roh,
                        text.decode("ascii"), pub),
          abgelehnt(installpaket.pruefe_signatur, roh,
                    text.decode("ascii"), pub))
check("keine .sha256 neben der Erklaerung",
      not datei.with_name(datei.name + ".sha256").exists())

kaputt = TMP / "kaputt.erklaerung"
kaputt.write_bytes(roh + b"extra=1\n")
r = subprocess.run([sys.executable, str(WURZEL / "tools" / "sign-release.py"),
                    "--erklaerung", str(kaputt)],
                   capture_output=True, text=True, env=umgebung)
check("ungueltige Erklaerung wird nicht signiert",
      r.returncode != 0 and not kaputt.with_name(kaputt.name + ".sig").exists(),
      r.returncode)

# ----------------------------------------------------------------------
print("--- Teil 1: MSI-Nutzlast (build_msi.py) ---")

import importlib.util  # noqa: E402
import re  # noqa: E402
import zipfile  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "co37_build_msi_iw", WURZEL / "packaging" / "build_msi.py")
bm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bm)

check("PY_SHA256 ist ein SHA-256 in Kleinschrift",
      bool(re.fullmatch(r"[0-9a-f]{64}", getattr(bm, "PY_SHA256", ""))))
check("PY_SHA256 ist der gemessene Wert fuer 3.14.10",
      bm.PY_VERSION != "3.14.10" or getattr(bm, "PY_SHA256", "") ==
      "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159")


def falsches_python(ziel: Path) -> bytes:
    """Ein Embeddable-Ersatz: zip mit ._pth, aber nicht die echte Datei."""
    puffer = TMP / "ersatz.zip"
    with zipfile.ZipFile(puffer, "w") as zf:
        zf.writestr("python314._pth", "python314.zip\n.\n\n#import site\n")
        zf.writestr("python.exe", b"MZ-ersatz")
    roh = puffer.read_bytes()
    ziel.write_bytes(roh)
    return roh


cache = TMP / "cache"
cache.mkdir()
bm.CACHE = cache
falsch = cache / bm.PY_ZIP
falsches_python(falsch)
grund = ""
try:
    bm.fetch_python()
except SystemExit as exc:
    grund = str(exc)
check("Datei im Cache mit falschem Hash bricht ab", "SHA-256" in grund, grund[:80])
check("... und wird geloescht", not falsch.exists())

_url_alt = bm.urllib.request.urlretrieve
bm.urllib.request.urlretrieve = lambda url, ziel: falsches_python(Path(ziel))
grund = ""
try:
    bm.fetch_python()
except SystemExit as exc:
    grund = str(exc)
bm.urllib.request.urlretrieve = _url_alt
check("geladene Datei mit falschem Hash bricht ab", "SHA-256" in grund, grund[:80])
check("... und wird geloescht", not falsch.exists())

# nutzlast_bauen mit Ersatz fuer pip: die Argumente werden gemessen,
# und pip legt aus Sicht des Baus genau das an, was es wirklich tut -
# dist-info je Pin und Startskripte unter bin/.
ersatz_zip = TMP / "ersatz-ok.zip"
ersatz_roh = falsches_python(ersatz_zip)
bm.fetch_python = lambda: ersatz_zip
pins = bm.lies_pins((WURZEL / "agent" / "requirements.txt").read_text(encoding="utf-8"))
aufrufe = []
_run_alt = bm.subprocess.run


class _Ergebnis:
    returncode = 0
    stdout = ""
    stderr = ""


def ersatz_run(argv, **kw):
    aufrufe.append(list(argv))
    ziel = Path(argv[argv.index("--target") + 1])
    for name, fassung in pins.items():
        (ziel / f"{name}-{fassung}.dist-info").mkdir(parents=True, exist_ok=True)
    (ziel / "bin").mkdir(exist_ok=True)
    (ziel / "bin" / "idna").write_text("#!/opt/co37/venv/bin/python\n")
    return _Ergebnis()


bm.subprocess.run = ersatz_run
nutzlast = TMP / "nutzlast"
installiert = {}
fehler_text = ""
try:
    installiert = bm.nutzlast_bauen(nutzlast)
except (Exception, SystemExit) as exc:  # noqa: BLE001
    fehler_text = f"{type(exc).__name__}: {exc}"
bm.subprocess.run = _run_alt
check("nutzlast_bauen laeuft mit Ersatz-pip durch", not fehler_text, fehler_text[:120])
pip = next((a for a in aufrufe if "pip" in a), [])
check("pip mit --no-compile", "--no-compile" in pip, pip)
check("pip mit --require-hashes", "--require-hashes" in pip)
check("pip fuer win_amd64", "win_amd64" in pip)
check("Rueckgabe sind die installierten Fassungen",
      installiert == {bm.normname(n): v for n, v in pins.items()}, installiert)
check("site-packages/bin ist entfernt",
      not (nutzlast / "python" / "Lib" / "site-packages" / "bin").exists())
pth = nutzlast / "python" / "python314._pth"
check("._pth schaltet site-packages frei",
      pth.is_file() and "import site" in pth.read_text().splitlines())


class _Marke(Exception):
    pass


def marke(work):
    raise _Marke(str(work))


bm.nutzlast_bauen = marke
bm.shutil.which = lambda name: "/usr/bin/" + name
getroffen = False
try:
    bm.build("0.0.0", TMP / "aus")
except _Marke:
    getroffen = True
except (Exception, SystemExit):  # noqa: BLE001
    pass
check("build() baut die Nutzlast ueber nutzlast_bauen()", getroffen)

# ----------------------------------------------------------------------
print()
print("Alle Pruefungen bestanden." if not fails
      else f"{fails} Pruefung(en) fehlgeschlagen.")
sys.exit(1 if fails else 0)
