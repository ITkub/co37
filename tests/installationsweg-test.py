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
import time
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

# Gemessen am 2026-11-28: das auf dem Baurechner gebaute MSI und die auf
# dem Signierrechner nachgebaute Nutzlast unterschieden sich nur in
# python314._pth - Path.write_text() schreibt unter Windows CRLF, unter
# Linux LF. Die Datei muss auf beiden Plattformen dieselben Bytes haben,
# also ohne Zeilenende-Uebersetzung geschrieben werden.
_wt_alt = Path.write_text


def _kein_text_fuer_pth(self, *a, **k):
    if self.name.endswith("._pth"):
        raise AssertionError("._pth per write_text geschrieben")
    return _wt_alt(self, *a, **k)


Path.write_text = _kein_text_fuer_pth
bm.subprocess.run = ersatz_run
fehler_text = ""
try:
    bm.nutzlast_bauen(TMP / "nutzlast-lf")
except (Exception, SystemExit) as exc:  # noqa: BLE001
    fehler_text = f"{type(exc).__name__}: {exc}"
Path.write_text = _wt_alt
bm.subprocess.run = _run_alt
check("._pth wird ohne Zeilenende-Uebersetzung geschrieben", not fehler_text,
      fehler_text[:120])
pth_lf = TMP / "nutzlast-lf" / "python" / "python314._pth"
check("._pth hat LF und kein CR",
      pth_lf.is_file() and b"\r" not in pth_lf.read_bytes()
      and pth_lf.read_bytes().endswith(b"\n"))


class _Marke(Exception):
    pass


def marke(work):
    raise _Marke(str(work))


bm.nutzlast_bauen = marke
bm.shutil.which = lambda name: "/usr/bin/" + name
# build() schreibt neben HERE (WiX-Beschreibung, Bauordner). Ohne diese
# Umlenkung landete ein fehlgeschlagener Lauf im echten packaging/.
(TMP / "pkg").mkdir()
bm.HERE = TMP / "pkg"
getroffen = False
try:
    bm.build("0.0.0", TMP / "aus")
except _Marke:
    getroffen = True
except (Exception, SystemExit):  # noqa: BLE001
    pass
check("build() baut die Nutzlast ueber nutzlast_bauen()", getroffen)

# ----------------------------------------------------------------------
print("--- Teil 1: Inhalt der MSI (tools/msi-inhalt.py) ---")

import hashlib  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402

# bm wurde oben fuer die Pruefung umgebogen - frisch laden.
_spec2 = importlib.util.spec_from_file_location(
    "co37_build_msi_iw2", WURZEL / "packaging" / "build_msi.py")
bm2 = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(bm2)
_spec3 = importlib.util.spec_from_file_location(
    "co37_msi_inhalt", WURZEL / "tools" / "msi-inhalt.py")
mi = importlib.util.module_from_spec(_spec3)
_spec3.loader.exec_module(mi)

# N3: --nur-nutzlast loescht keinen fremden Ordner
_voll = TMP / "nutzlast-voll"
_voll.mkdir()
(_voll / "wichtig.txt").write_text("bleibt")
_r = subprocess.run([sys.executable, str(WURZEL / "packaging" / "build_msi.py"),
                     "--nur-nutzlast", str(_voll)], capture_output=True, text=True,
                    timeout=60)
check("--nur-nutzlast auf einen Ordner mit Inhalt: Abbruch",
      _r.returncode != 0, (_r.returncode, _r.stdout[-200:], _r.stderr[-200:]))
check("... und der Inhalt ist noch da", (_voll / "wichtig.txt").exists())
check("leerer oder neuer Ordner wird angenommen",
      bm2.nutzlast_ziel_pruefen(TMP / "nutzlast-neu") is None)

# N4: pruefe_msi raeumt sein Arbeitsverzeichnis immer auf
_mk_echt, _gesehen = mi.tempfile.mkdtemp, []


def _mk_merken(*a, **k):
    pfad = _mk_echt(*a, **k)
    _gesehen.append(Path(pfad))
    return pfad


_ersatz = {"tabellen_lesen": lambda msi: {"zeilen": {"Property": [["ProductVersion", "0.52.0"]]}},
           "tabellen_vergleichen": lambda ist, soll, v: [],
           "_auszug": lambda msi, ziel, prot: (_ for _ in ()).throw(ValueError("msiexec /a scheitert"))}
_alt = {n: getattr(mi, n) for n in _ersatz}
mi.tempfile.mkdtemp = _mk_merken
for n, f in _ersatz.items():
    setattr(mi, n, f)
try:
    _erg = mi.pruefe_msi(TMP / "gibtsnicht.msi", TMP / "a.py", TMP / "k.pub")
finally:
    mi.tempfile.mkdtemp = _mk_echt
    for n, f in _alt.items():
        setattr(mi, n, f)
check("pruefe_msi meldet den Fehler", "scheitert" in str(_erg), _erg)
check("... und hinterlaesst kein Arbeitsverzeichnis",
      _gesehen and not any(p.exists() for p in _gesehen), _gesehen)

quelle = TMP / "quelle"
quelle.mkdir()
agent_py = quelle / "agent.py"
agent_py.write_text('AGENT_VERSION = "0.52.0"\nprint("agent")\n', encoding="utf-8")
key = quelle / "release_key.pub"
key.write_text("abc\n", encoding="ascii")


def baue_paar(name: str):
    """Referenz (wie --nur-nutzlast) und passender Auszug (wie msiexec /a)."""
    ref = TMP / f"{name}-ref"
    aus = TMP / f"{name}-aus"
    py = ref / "python"
    (py / "Lib" / "site-packages" / "certifi").mkdir(parents=True)
    (py / "Lib" / "site-packages" / "certifi-2026.10.23.dist-info").mkdir()
    (py / "python.exe").write_bytes(b"MZ-python")
    (py / "Lib" / "site-packages" / "certifi" / "cacert.pem").write_bytes(b"PEM")
    (py / "Lib" / "site-packages" / "certifi-2026.10.23.dist-info" / "RECORD"
     ).write_text("linux\n")
    ziel = aus / "CO37"
    shutil.copytree(py, ziel / "python")
    shutil.copy(agent_py, ziel / "agent.py")
    shutil.copy(key, ziel / "release_key.pub")
    (ziel / "install_task.py").write_text(bm2.TASK_SCRIPT, encoding="utf-8")
    (ziel / "uninstall_task.py").write_text(bm2.UNINSTALL_SCRIPT, encoding="utf-8")
    (ziel / "laufzeit.json").write_text(json.dumps(
        bm2.laufzeit_liste(ziel / "python", "0.52.0"), indent=1,
        sort_keys=True), encoding="utf-8")
    (aus / "co37-agent-0.52.0.msi").write_bytes(b"admin-abbild")
    return aus, ref


def laufzeit_neu(aus):
    """Wie der echte Bau: laufzeit.json beschreibt, was im Paket liegt."""
    ziel = aus / "CO37"
    (ziel / "laufzeit.json").write_text(json.dumps(
        bm2.laufzeit_liste(ziel / "python", "0.52.0"), indent=1,
        sort_keys=True), encoding="utf-8")


def vgl(aus, ref):
    return mi.vergleiche(aus, ref, agent_py, key)


aus, ref = baue_paar("gleich")
check("gleiche Baeume ergeben []", vgl(aus, ref) == [], vgl(aus, ref))

aus, ref = baue_paar("fremd")
(aus / "CO37" / "python" / "Lib" / "evil.py").write_text("x")
r = vgl(aus, ref)
check("fremde Datei im Auszug wird gemeldet",
      any(z.startswith("fremde Datei:") and "evil.py" in z for z in r), r)

aus, ref = baue_paar("oben")
(aus / "beilage.exe").write_bytes(b"x")
r = vgl(aus, ref)
check("fremde Datei neben CO37 wird gemeldet",
      any(z.startswith("fremde Datei:") and "beilage.exe" in z for z in r), r)

aus, ref = baue_paar("fehlt")
(aus / "CO37" / "python" / "python.exe").unlink()
r = vgl(aus, ref)
check("fehlende Datei wird gemeldet",
      any(z.startswith("fehlt:") and "python.exe" in z for z in r), r)

aus, ref = baue_paar("byte")
pem = aus / "CO37" / "python" / "Lib" / "site-packages" / "certifi" / "cacert.pem"
pem.write_bytes(b"PEN")
r = vgl(aus, ref)
check("ein geaendertes Byte in cacert.pem wird gemeldet",
      any(z.startswith("abweichend:") and "cacert.pem" in z for z in r), r)

for name in ("agent.py", "release_key.pub", "install_task.py",
             "uninstall_task.py"):
    aus, ref = baue_paar("pkg-" + name)
    d = aus / "CO37" / name
    d.write_bytes(d.read_bytes() + b"#")
    r = vgl(aus, ref)
    check(f"abweichendes {name} wird gemeldet",
          any(z.startswith("abweichend:") and name in z for z in r), r)

aus, ref = baue_paar("lz")
lz = aus / "CO37" / "laufzeit.json"
daten = json.loads(lz.read_text())
daten["dateien"].pop(next(iter(daten["dateien"])))
lz.write_text(json.dumps(daten, indent=1, sort_keys=True))
r = vgl(aus, ref)
check("abweichendes laufzeit.json wird gemeldet",
      any("laufzeit.json" in z for z in r), r)

aus, ref = baue_paar("lzv")
lz = aus / "CO37" / "laufzeit.json"
lz.write_text(lz.read_text().replace('"0.52.0"', '"0.51.0"'))
r = vgl(aus, ref)
check("laufzeit.json mit falscher Version wird gemeldet",
      any("laufzeit.json" in z for z in r), r)

aus, ref = baue_paar("gross")
(aus / "CO37" / "python" / "Lib").rename(aus / "CO37" / "python" / "lib")
check("Gross- und Kleinschreibung der Pfade gilt gleich",
      vgl(aus, ref) == [], vgl(aus, ref))

aus, ref = baue_paar("record")
(aus / "CO37" / "python" / "Lib" / "site-packages" /
 "certifi-2026.10.23.dist-info" / "RECORD").write_text("windows\n")
laufzeit_neu(aus)
check("RECORD in dist-info darf abweichen", vgl(aus, ref) == [], vgl(aus, ref))

aus, ref = baue_paar("record2")
(aus / "CO37" / "python" / "Lib" / "site-packages" / "certifi" / "RECORD"
 ).write_text("x")
r = vgl(aus, ref)
check("RECORD ausserhalb von dist-info ist eine fremde Datei",
      any(z.startswith("fremde Datei:") and "certifi/record" in z for z in r), r)

aus, ref = baue_paar("record3")
(aus / "CO37" / "python" / "Lib" / "site-packages" /
 "certifi-2026.10.23.dist-info" / "RECORD.py").write_text("x")
laufzeit_neu(aus)
r = vgl(aus, ref)
check("RECORD.py in dist-info ist eine fremde Datei",
      any(z.startswith("fremde Datei:") and z.endswith("record.py") for z in r), r)

# Die Ausnahme gilt nur dem exakten Namen: eine Datei, die auf beiden Seiten
# liegt und nur aehnlich heisst, wird verglichen.
aus, ref = baue_paar("record5")
for wurzel, inhalt in ((ref / "python", "a"), (aus / "CO37" / "python", "b")):
    (wurzel / "Lib" / "site-packages" / "certifi-2026.10.23.dist-info" /
     "RECORD.txt").write_text(inhalt)
laufzeit_neu(aus)
r = vgl(aus, ref)
check("RECORD.txt in dist-info wird verglichen",
      any(z.startswith("abweichend:") and z.endswith("record.txt") for z in r), r)

aus, ref = baue_paar("record4")
(aus / "CO37" / "python" / "Lib" / "site-packages" /
 "certifi-2026.10.23.dist-info" / "RECORD").unlink()
r = vgl(aus, ref)
check("fehlendes RECORD wird gemeldet",
      any(z.startswith("fehlt:") and z.endswith("/record") for z in r), r)

aus, ref = baue_paar("keinco37")
shutil.rmtree(aus / "CO37")
check("Auszug ohne CO37 wird gemeldet", bool(vgl(aus, ref)))

# Protokoll von msiexec /a: UTF-16, wie auf dem Signierrechner gemessen.
log = TMP / "auszug.log"
log.write_bytes(("=== Verbose logging started ===\r\n"
                 "Property(S): ALLUSERS = 1\r\n"
                 "Property(S): ProductVersion = 0.51.7\r\n").encode("utf-16"))
check("msi_version liest ProductVersion aus dem Protokoll",
      mi.msi_version(log) == "0.51.7", mi.msi_version(log))
log2 = TMP / "auszug2.log"
log2.write_bytes("Property(S): ProductVersion = 0.51.7; rm -rf\r\n".encode("utf-16"))
check("msi_version lehnt eine Version ausserhalb x.y.z ab",
      bool(abgelehnt(mi.msi_version, log2)))
log3 = TMP / "auszug3.log"
log3.write_bytes("nichts\r\n".encode("utf-16"))
check("msi_version ohne ProductVersion lehnt ab",
      bool(abgelehnt(mi.msi_version, log3)))

befehl = mi.auszug_befehl(Path("p.msi"), Path("aus"), Path("a.log"))
check("Auszug ueber msiexec /a als Argumentliste",
      befehl == [mi.MSIEXEC, "/a", "p.msi", "/qn", "TARGETDIR=aus",
                 "/L*v", "a.log"], befehl)

# ----------------------------------------------------------------------
print("--- Teil 1: Tabellen der MSI (Befund der Gesamtpruefung) ---")

# msiexec /a packt nur Dateien aus. CustomAction, Sequenzen, Binary-Streams
# fuehrt es nicht aus und zeigt es nicht - ein kompromittierter Baurechner
# koennte dort SYSTEM-Code unterbringen, und die Dateipruefung saehe nichts.
SOLL_T = _json_mod = None
import json as _js  # noqa: E402
SOLL_T = _js.loads((WURZEL / "packaging" / "msi-tabellen.json").read_text(encoding="utf-8"))


def ist_tabellen(version="0.52.0"):
    """Wie tabellen_lesen() es aus einem echten MSI liefern wuerde."""
    z = copy.deepcopy(SOLL_T["zeilen"])
    z["Property"] = [[k, "{8BC02A9D-F2D2-4FE7-B4BB-71255741BF10}" if v == "{GUID}"
                      else (version if v == "{VERSION}" else v)] for k, v in z["Property"]]
    z["Upgrade"] = [[r[0], r[1], version] + r[3:] for r in z["Upgrade"]]
    z["Media"] = [[r[0], "412"] + r[2:] for r in z["Media"]]
    # Verzeichnisbaum wie im echten MSI 0.52.1 (gemessen am 2026-11-29),
    # verkuerzt: Wurzelkette plus zwei Ebenen darunter.
    z["Directory"] = [["TARGETDIR", "", "SourceDir"],
                      ["ProgramFiles64Folder", "TARGETDIR", "."],
                      ["INSTALLDIR", "ProgramFiles64Folder", "CO37"],
                      ["d_py", "INSTALLDIR", "python"],
                      ["d_lib", "d_py", "Lib"]]
    z["Component"] = [["c_agent", "{11111111-1111-1111-1111-111111111111}", "INSTALLDIR",
                       "256", "", "f_agent"],
                      ["c_lib", "{22222222-2222-2222-2222-222222222222}", "d_lib",
                       "256", "", "f_lib"]]
    z["CreateFolder"] = []
    return {"tabellen": list(SOLL_T["tabellen"]), "streams": ["agent.cab"],
            "storages": [], "zeilen": z}


import copy  # noqa: E402,F811
check("Sollstand nennt die drei CustomActions des Paketbaus",
      sorted(r[0] for r in SOLL_T["zeilen"]["CustomAction"])
      == ["RegisterTask", "RemoveTask", "SetPyExe"])
_bm_quelle = (WURZEL / "packaging" / "build_msi.py").read_text(encoding="utf-8")
for r in SOLL_T["zeilen"]["CustomAction"]:
    if r[0] != "SetPyExe":
        check(f"Sollstand {r[0]} steht so in build_msi.py",
              r[3].replace('"', "&quot;") in _bm_quelle, r[3])
check("echter Stand ergibt []",
      mi.tabellen_vergleichen(ist_tabellen(), SOLL_T, "0.52.0") == [],
      mi.tabellen_vergleichen(ist_tabellen(), SOLL_T, "0.52.0"))


def mit(aendern):
    x = ist_tabellen()
    aendern(x)
    return mi.tabellen_vergleichen(x, SOLL_T, "0.52.0")


T_FAELLE = [
    ("zusaetzliche CustomAction", lambda x: x["zeilen"]["CustomAction"].append(
        ["Boese", "34", "SystemFolder", "cmd /c calc", ""])),
    ("geaenderte RegisterTask-Zeile", lambda x: x["zeilen"]["CustomAction"].__setitem__(
        0, ["RegisterTask", "3122", "CO37PYEXE", '-c "import os"', ""])),
    ("zusaetzlicher Sequenzschritt", lambda x: x["zeilen"]["InstallExecuteSequence"].append(
        ["Boese", "", "4002"])),
    ("unbekannte Tabelle", lambda x: x["tabellen"].append("MsiEmbeddedChainer")),
    ("fehlende Tabelle", lambda x: x["tabellen"].remove("Registry")),
    ("Binary-Eintrag", lambda x: x["zeilen"]["Binary"].append(["evil"])),
    ("zusaetzlicher Stream", lambda x: x["streams"].append("evil.dll")),
    ("Storage (eingebettete Transformation)", lambda x: x["storages"].append("t1")),
    ("Registry-Eintrag", lambda x: x["zeilen"]["Registry"].append(
        ["r", "2", "SOFTWARE\\x", "y", "z", "c"])),
    ("ProductCode keine GUID", lambda x: x["zeilen"]["Property"].__setitem__(
        3, ["ProductCode", "kein-guid"])),
    ("ProductVersion falsch", lambda x: [r.__setitem__(1, "0.51.0") for r in
                                         x["zeilen"]["Property"] if r[0] == "ProductVersion"]),
    ("Tabelle ohne Zeilen geliefert", lambda x: x["zeilen"].pop("CustomAction")),
    # Befund der zweiten Gesamtpruefung: Directory und Component wurden
    # nicht verglichen. Ein umgehaengtes INSTALLDIR saehe im Auszug gleich
    # aus und installierte unter ProgramData, wo Benutzer schreiben duerfen.
    ("INSTALLDIR unter einem anderen Standardordner", lambda x: x["zeilen"]["Directory"].__setitem__(
        2, ["INSTALLDIR", "CommonAppDataFolder", "CO37"])),
    ("zusaetzlicher Standardordner an der Wurzel", lambda x: x["zeilen"]["Directory"].append(
        ["CommonAppDataFolder", "TARGETDIR", "."])),
    ("Verzeichnis ausserhalb von INSTALLDIR", lambda x: x["zeilen"]["Directory"].append(
        ["d_aus", "TARGETDIR", "aus"])),
    ("Komponente ausserhalb von INSTALLDIR", lambda x: x["zeilen"]["Component"].append(
        ["c_aus", "{33333333-3333-3333-3333-333333333333}", "TARGETDIR", "256", "", "f_aus"])),
    ("Komponente in unbekanntem Verzeichnis", lambda x: x["zeilen"]["Component"].append(
        ["c_x", "{44444444-4444-4444-4444-444444444444}", "gibtsnicht", "256", "", "f_x"])),
    ("CreateFolder ausserhalb von INSTALLDIR", lambda x: x["zeilen"]["CreateFolder"].append(
        ["TARGETDIR", "c_agent"])),
    ("Feature geaendert", lambda x: x["zeilen"]["Feature"].__setitem__(
        0, ["Main", "", "CO-37 Agent", "", "2", "1", "TARGETDIR", "0"])),
    ("Directory nicht gelesen", lambda x: x["zeilen"].pop("Directory")),
    ("Zyklus im Verzeichnisbaum", lambda x: x["zeilen"]["Directory"].extend(
        [["d_a", "d_b", "a"], ["d_b", "d_a", "b"]])),
]
for name, fn in T_FAELLE:
    r = mit(fn)
    check(f"Tabellen: {name} wird gemeldet", bool(r), r)

# Ausgabe des PowerShell-Auslesers: eine Zeile je Eintrag, Felder
# URL-kodiert, damit Tabulatoren und Zeilenumbrueche in Werten nichts
# verschieben.
from urllib.parse import quote as _q  # noqa: E402
ausgabe = "\r\n".join([
    "Vorspann", "T\tCustomAction", "T\tProperty",
    "Z\tCustomAction\t" + "\t".join(_q(f, safe="") for f in
                                    ["SetPyExe", "51", "CO37PYEXE", "[INSTALLDIR]python\\python.exe", ""]),
    "Z\tProperty\tProductName\tCO-37%20Agent",
    "S\tagent.cab", "G\tt1", "ENDE"])
gelesen = mi.tabellen_aus_ausgabe(ausgabe)
check("Ausgabe des Auslesers wird gelesen",
      gelesen.get("tabellen") == ["CustomAction", "Property"]
      and gelesen["zeilen"]["CustomAction"] == [["SetPyExe", "51", "CO37PYEXE",
                                                 "[INSTALLDIR]python\\python.exe", ""]]
      and gelesen["zeilen"]["Property"] == [["ProductName", "CO-37 Agent"]]
      and gelesen["streams"] == ["agent.cab"] and gelesen["storages"] == ["t1"], gelesen)
check("Ausgabe ohne ENDE-Zeile wird abgelehnt",
      bool(abgelehnt(mi.tabellen_aus_ausgabe, ausgabe.replace("ENDE", ""))))

# pruefe_msi nimmt die Tabellen mit
_alt = (mi._auszug, mi.tabellen_lesen, mi._referenz_bauen)
aus_t, ref_t = baue_paar("tabellen")
mi._auszug = lambda msi, ziel, log: (shutil.copytree(aus_t, ziel, dirs_exist_ok=True), "0.52.0")[1]
mi._referenz_bauen = lambda ziel: (shutil.copytree(ref_t, ziel, dirs_exist_ok=True), "")[1]
mi.tabellen_lesen = lambda msi: ist_tabellen()
agent_ref = TMP / "agent-tab.py"
shutil.copy(agent_py, agent_ref)
r, v = mi.pruefe_msi(TMP / "x.msi", agent_py, key)
check("pruefe_msi: gleiche Dateien und Tabellen ergeben []", r == [] and v == "0.52.0", (r, v))
mi.tabellen_lesen = lambda msi: (lambda x: (x["zeilen"]["CustomAction"].append(
    ["Boese", "34", "SystemFolder", "cmd /c calc", ""]), x)[1])(ist_tabellen())
_aufgerufen = []
_auszug_t = mi._auszug
mi._auszug = lambda msi, ziel, log: (_aufgerufen.append(1), _auszug_t(msi, ziel, log))[1]
r, v = mi.pruefe_msi(TMP / "x.msi", agent_py, key)
check("pruefe_msi meldet eine fremde CustomAction", any("CustomAction" in z for z in r), r)
# Befund der zweiten Gesamtpruefung: msiexec /a fuehrt die
# AdminExecuteSequence aus - samt CustomActions. Die Tabellen muessen
# deshalb VOR dem Auszug geprueft sein, und bei Abweichung darf /a gar
# nicht erst laufen.
check("pruefe_msi startet msiexec /a nicht, wenn die Tabellen abweichen",
      _aufgerufen == [], _aufgerufen)
mi.tabellen_lesen = lambda msi: ist_tabellen()
_aufgerufen.clear()
r, v = mi.pruefe_msi(TMP / "x.msi", agent_py, key)
check("... mit stimmenden Tabellen laeuft der Auszug", _aufgerufen == [1] and r == [], (_aufgerufen, r))
mi.tabellen_lesen = lambda msi: ist_tabellen("0.53.0")
mi._auszug = lambda msi, ziel, log: (shutil.copytree(aus_t, ziel, dirs_exist_ok=True), "0.52.0")[1]
r, v = mi.pruefe_msi(TMP / "x.msi", agent_py, key)
check("pruefe_msi: Version aus Tabellen und Auszug muss gleich sein",
      any("Version" in z or "version" in z for z in r), r)
mi._auszug, mi.tabellen_lesen, mi._referenz_bauen = _alt

# ----------------------------------------------------------------------
print("--- Teil 1: build_release.py zweigeteilt ---")

import zipfile as _zip  # noqa: E402


def repo_kopie(name: str) -> Path:
    """Arbeitskopie fuer einen Bau - der echte Stand wird nie gestempelt."""
    ziel = TMP / name
    shutil.copytree(WURZEL, ziel, ignore=shutil.ignore_patterns(
        ".git", ".venv", "venv", ".superpowers", "__pycache__", "*.zip",
        "*.zip.sig", "state", "data", "cache", "_msi_build"))
    oeffentlich = privat.public_key().public_bytes(
        __import__("cryptography.hazmat.primitives.serialization",
                   fromlist=["Encoding"]).Encoding.Raw,
        __import__("cryptography.hazmat.primitives.serialization",
                   fromlist=["PublicFormat"]).PublicFormat.Raw)
    (ziel / "backend" / "release_key.pub").write_text(b64(oeffentlich) + "\n")
    return ziel


def bau(kopie: Path, argv: list, msi_ergebnis=None, pruefer=None):
    """build_release.main() in der Kopie. Rueckgabe: (Exitcode, Ausgabe)."""
    import contextlib
    import io
    spec = importlib.util.spec_from_file_location(
        f"co37_br_{kopie.name}", kopie / "build_release.py")
    br = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(br)
    if msi_ergebnis is not None:
        br.msi_pruefen = lambda msi: msi_ergebnis
    if pruefer is not None:
        br.msi_pruefen = pruefer
    alt_argv, alt_env = sys.argv, dict(os.environ)
    sys.argv = ["build_release.py"] + argv
    os.environ.update(CO37_LICENSE_HOME=str(heim), CO37_RELEASE_PASSPHRASE=PW)
    puffer = io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(puffer):
            br.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if not isinstance(exc.code, int) and exc.code:
            puffer.write(str(exc.code))
    finally:
        sys.argv = alt_argv
        os.environ.clear()
        os.environ.update(alt_env)
    return code, puffer.getvalue()


def stempel(kopie: Path) -> dict:
    return {
        "VERSION": (kopie / "backend" / "VERSION").read_text().strip(),
        "agent": re.search(r'^AGENT_VERSION = "(.*?)"', (kopie / "agent" /
                           "agent.py").read_text(), re.M).group(1),
    }


k = repo_kopie("bau-stempeln")
code, aus = bau(k, ["--nur-stempeln", "9.9.9"])
check("--nur-stempeln laeuft durch", code == 0, aus[-200:])
check("--nur-stempeln setzt die Versionen",
      stempel(k) == {"VERSION": "9.9.9", "agent": "9.9.9"}, stempel(k))
check("--nur-stempeln legt kein ZIP an", not list(k.glob("co37_v*.zip")))
check("--nur-stempeln signiert agent.py nicht",
      not (k / "agent" / "agent.py.sig").exists())

msi_attrappe = TMP / "co37-agent-9.9.9.msi"
msi_attrappe.write_bytes(os.urandom(18 * 1024 * 1024))

k = repo_kopie("bau-falsch")
bau(k, ["--nur-stempeln", "9.9.9"])
code, aus = bau(k, ["--msi", str(msi_attrappe)], msi_ergebnis=([], "9.9.8"))
check("--msi mit falscher MSI-Version bricht ab", code != 0, aus[-200:])
check("... ohne ZIP", not list(k.glob("co37_v*.zip")))

# Ort des signierten Pakets im Release-ZIP. Unter packaging/, weil der
# Watcher bis 0.51.x genau dieses Verzeichnis beim Update mitkopiert: so
# kommt das Paket auch dann auf den Server, wenn der ALTE Watcher das Update
# ausfuehrt (gemessen am 2026-11-28: auf oberster Ebene verwarf er es).
AP = "packaging/agent-pakete"
check("build_release legt das Paket unter packaging/agent-pakete ab",
      'AGENT_PAKETE = "packaging/agent-pakete"' in (WURZEL / "build_release.py").read_text())

k = repo_kopie("bau-abw")
bau(k, ["--nur-stempeln", "9.9.9"])
code, aus = bau(k, ["--msi", str(msi_attrappe)],
                msi_ergebnis=(["fremde Datei: python/evil.py"], "9.9.9"))
check("--msi bricht bei Abweichung im Inhalt ab", code != 0, aus[-200:])
check("... vor dem Signieren (keine .sig, kein ZIP)",
      not list(k.glob("co37_v*")) and not (k / "agent" / "agent.py.sig").exists()
      and not (k / AP).exists())

k = repo_kopie("bau-ohne-stempel")
code, aus = bau(k, ["--msi", str(msi_attrappe)], msi_ergebnis=([], "9.9.9"))
check("--msi ohne vorher gestempelte Version bricht ab", code != 0, aus[-200:])

k = repo_kopie("bau-gut")
bau(k, ["--nur-stempeln", "9.9.9"])
code, aus = bau(k, ["--msi", str(msi_attrappe), "--kein-archiv"],
                msi_ergebnis=([], "9.9.9"))
check("--msi laeuft durch", code == 0, aus[-300:])
zips = list(k.glob("co37_v9_9_9.zip"))
check("ZIP entstanden", len(zips) == 1)
if zips:
    with _zip.ZipFile(zips[0]) as zf:
        namen = set(zf.namelist())
        pfx = f"{AP}/co37-agent-9.9.9.msi"
        check("ZIP enthaelt MSI, Erklaerung und Signatur",
              {pfx, pfx + ".erklaerung", pfx + ".erklaerung.sig"} <= namen,
              sorted(n for n in namen if n.startswith(AP)))
        check("agent-pakete enthaelt nichts sonst",
              len([n for n in namen if n.startswith(AP + "/")]) == 3)
        if pfx + ".erklaerung" in namen:
            erk = zf.read(pfx + ".erklaerung")
            daten = installpaket.lies_erklaerung(erk)
            check("Erklaerung nennt den SHA-256 der MSI",
                  daten["sha256"] == hashlib.sha256(zf.read(pfx)).hexdigest())
            check("MSI im ZIP ist byte-gleich mit der uebergebenen",
                  zf.read(pfx) == msi_attrappe.read_bytes())
            erw = {bm2.normname(n): v for n, v in bm2.lies_pins(
                (k / "agent" / "requirements.txt").read_text()).items()}
            check("Erklaerung nennt die Pins aus agent/requirements.txt",
                  daten["pakete"] == erw, daten["pakete"])
            check("Erklaerung nennt PY_VERSION", daten["python"] == bm2.PY_VERSION)
            check("Signatur der Erklaerung wird angenommen",
                  not abgelehnt(installpaket.pruefe_signatur, erk,
                                zf.read(pfx + ".erklaerung.sig").decode(), pub))
    check("ZIP unter MAX_ZIP_BYTES (50 MB)",
          zips[0].stat().st_size < 50 * 1024 * 1024, zips[0].stat().st_size)
check("Arbeitsordner agent-pakete ist danach weg", not (k / AP).exists())

# Befund der Gesamtpruefung: geprueft wurde die Quelldatei, signiert eine
# spaeter angelegte Kopie. Wer die Quelle dazwischen tauscht, bekaeme
# Ungeprueftes signiert.
k = repo_kopie("bau-tausch")
bau(k, ["--nur-stempeln", "9.9.9"])
tausch_quelle = TMP / "tausch" / "co37-agent-9.9.9.msi"
tausch_quelle.parent.mkdir()
tausch_quelle.write_bytes(b"GEPRUEFT" * 1000)
gepruefte = []


def tausch_pruefer(msi):
    gepruefte.append((Path(msi), Path(msi).read_bytes()))
    tausch_quelle.write_bytes(b"BOESE" * 1000)      # nach der Pruefung getauscht
    return [], "9.9.9"


code, aus = bau(k, ["--msi", str(tausch_quelle), "--kein-archiv"], pruefer=tausch_pruefer)
check("--msi mit Tausch nach der Pruefung laeuft", code == 0, aus[-300:])
check("... geprueft wird die Kopie in agent-pakete, nicht die Quelle",
      gepruefte and gepruefte[0][0].parent.name == "agent-pakete", gepruefte[:1] and gepruefte[0][0])
zips = list(k.glob("co37_v9_9_9.zip"))
if zips:
    with _zip.ZipFile(zips[0]) as zf:
        check("... signiert ist genau das Gepruefte",
              zf.read(f"{AP}/co37-agent-9.9.9.msi") == b"GEPRUEFT" * 1000)
else:
    check("... ZIP fuer den Tauschfall entstanden", False)

k = repo_kopie("bau-innen")
bau(k, ["--nur-stempeln", "9.9.9"])
(k / AP).mkdir()
(k / AP / "co37-agent-9.9.9.msi").write_bytes(b"INNEN" * 1000)
code, aus = bau(k, ["--msi", str(k / AP / "co37-agent-9.9.9.msi"),
                    "--kein-archiv"], msi_ergebnis=([], "9.9.9"))
check("--msi mit Quelle in agent-pakete: klare Ablehnung vor dem Leeren",
      code != 0 and "Arbeitsordner" in aus
      and (k / AP / "co37-agent-9.9.9.msi").exists(), aus[-300:])

k = repo_kopie("bau-alt")
(k / AP).mkdir()
(k / AP / "co37-agent-0.0.1.msi").write_bytes(b"alt")
code, aus = bau(k, ["9.9.9", "--kein-archiv"])
check("Bau ohne --msi laeuft wie bisher", code == 0, aus[-300:])
zips = list(k.glob("co37_v9_9_9.zip"))
if zips:
    with _zip.ZipFile(zips[0]) as zf:
        check("ohne --msi kein agent-pakete im ZIP, auch bei Altbestand",
              not any(n.startswith(AP) for n in zf.namelist()))
        # Befund der zweiten Gesamtpruefung: das else gegen die Signatur
        # hing an "if a.msi" - ein signierter Bau ohne MSI loeschte
        # agent.py.sig gleich wieder, und jeder Agent lehnte selfupdate ab.
        check("ohne --msi bleibt agent.py.sig im ZIP",
              "agent/agent.py.sig" in zf.namelist()
              and len(zf.read("agent/agent.py.sig")) > 20, zf.namelist()[:5])

# ----------------------------------------------------------------------
print("--- Teil 1: Watcher uebernimmt die signierte MSI ---")

_wspec = importlib.util.spec_from_file_location(
    "co37_watcher_iw", WURZEL / "update_watcher.py")
watcher = importlib.util.module_from_spec(_wspec)
_wspec.loader.exec_module(watcher)
watcher.log = lambda *a, **k: None

oeffentlich_b64 = b64(pub.public_bytes(
    __import__("cryptography.hazmat.primitives.serialization",
               fromlist=["Encoding"]).Encoding.Raw,
    __import__("cryptography.hazmat.primitives.serialization",
               fromlist=["PublicFormat"]).PublicFormat.Raw))


def watcher_umgebung(name: str, version="9.9.9", msi=b"MSI-Inhalt",
                     erk_sha=None, signieren=True, ohne_pakete=False):
    """BASE (installiert), root (ausgepacktes Update), pkg_dir (state)."""
    basis = TMP / f"w-{name}"
    base = basis / "base"
    (base / "backend").mkdir(parents=True)
    (base / "backend" / "release_key.pub").write_text(oeffentlich_b64 + "\n")
    shutil.copy(WURZEL / "backend" / "installpaket.py", base / "backend")
    (base / "agent").mkdir()
    (base / "agent" / "agent.py").write_text(f'AGENT_VERSION = "{version}"\n')
    (base / "build_packages.sh").write_text("#!/bin/bash\n")
    root = basis / "root"
    shutil.copytree(base, root)
    if not ohne_pakete:
        ap = root / AP
        ap.mkdir(parents=True)
        name_msi = f"co37-agent-{version}.msi"
        (ap / name_msi).write_bytes(msi)
        erk = installpaket.schreibe_erklaerung(
            name_msi, version, erk_sha or hashlib.sha256(msi).hexdigest(),
            "3.14.10", {"certifi": "2026.10.23"})
        (ap / (name_msi + ".erklaerung")).write_bytes(erk)
        sig = f"v1 ed25519 {b64(privat.sign(erk) if signieren else fremd.sign(erk))}\n"
        (ap / (name_msi + ".erklaerung.sig")).write_text(sig)
    pkg = basis / "state" / "packages"
    pkg.mkdir(parents=True)
    watcher.BASE = base
    watcher.STATE_DIR = basis / "state"
    return root, pkg


def befehle_merken():
    gemerkt = []

    class _R:
        returncode = 0
        stdout = ""
        stderr = ""

    watcher.run = lambda cmd, **k: (gemerkt.append(list(cmd)), _R())[1]
    return gemerkt


root, pkg = watcher_umgebung("gut")
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("signierte MSI wird uebernommen", ok, zeilen)
check("... alle drei Dateien liegen im Paketordner",
      sorted(p.name for p in pkg.iterdir()) == [
          "co37-agent-9.9.9.msi", "co37-agent-9.9.9.msi.erklaerung",
          "co37-agent-9.9.9.msi.erklaerung.sig"],
      sorted(p.name for p in pkg.iterdir()))
gemerkt = befehle_merken()
ok, zeilen = watcher.build_packages()
check("build_packages baut dann nur Linux (--deb-only)",
      gemerkt and gemerkt[0][-1] == "--deb-only", gemerkt)
check("... und meldet kein fehlendes MSI",
      not any(str(e.get("k", "")).startswith("pkg.log.no_msi")
              for e in zeilen), zeilen)

root, pkg = watcher_umgebung("sha", erk_sha="cd" * 32)
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("MSI mit falschem SHA-256 wird nicht uebernommen",
      not ok and not any(pkg.iterdir()), zeilen)
check("... und das wird gemeldet",
      any(e.get("k") == "pkg.log.signed_msi_rejected" for e in zeilen), zeilen)
gemerkt = befehle_merken()
watcher.build_packages()
check("... dann baut der Watcher wie bisher selbst (ohne --deb-only)",
      gemerkt and "--deb-only" not in gemerkt[0], gemerkt)

root, pkg = watcher_umgebung("sig", signieren=False)
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("Erklaerung mit fremder Signatur wird nicht uebernommen",
      not ok and not any(pkg.iterdir()), zeilen)

root, pkg = watcher_umgebung("ohne", ohne_pakete=True)
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("ZIP ohne agent-pakete: nichts uebernommen, nichts gemeldet",
      not ok and zeilen == [] and not any(pkg.iterdir()), zeilen)
gemerkt = befehle_merken()
watcher.build_packages()
check("... und der Bau laeuft wie heute", gemerkt and "--deb-only" not in gemerkt[0])

root, pkg = watcher_umgebung("version")
(root / "agent" / "agent.py").write_text('AGENT_VERSION = "9.9.8"\n')
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("MSI fuer eine andere Agent-Version wird nicht uebernommen",
      not ok and not any(pkg.iterdir()), zeilen)

root, pkg = watcher_umgebung("extra")
(root / AP / "beilage.exe").write_bytes(b"x")
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("agent-pakete mit fremder Datei wird nicht uebernommen",
      not ok and not any(pkg.iterdir()), zeilen)

root, pkg = watcher_umgebung("link")
umgelenkt = TMP / "w-link" / "opfer"
umgelenkt.write_bytes(b"unberuehrt")
(pkg / "co37-agent-9.9.9.msi").symlink_to(umgelenkt)
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("eine Verknuepfung im Paketordner wird nicht verfolgt",
      umgelenkt.read_bytes() == b"unberuehrt", zeilen)
check("... die Datei liegt danach selbst dort",
      not (pkg / "co37-agent-9.9.9.msi").is_symlink()
      and (pkg / "co37-agent-9.9.9.msi").read_bytes() == b"MSI-Inhalt")

# Befund der Gesamtpruefung: die Erklaerung (danach richtet sich Backend
# und Bau) lag vor der Signatur im Paketordner; ein Fehler mittendrin
# liess eine halbe Uebernahme zurueck.
root, pkg = watcher_umgebung("halb")
_echt_replace = watcher.os.replace
reihenfolge = []


def _replace_bricht(src, dst):
    reihenfolge.append(Path(dst).name)
    if len(reihenfolge) == 3:
        raise OSError("Platte voll")
    _echt_replace(src, dst)


watcher.os.replace = _replace_bricht
try:
    ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
finally:
    watcher.os.replace = _echt_replace
check("Erklaerung wird als letzte Datei abgelegt",
      reihenfolge and reihenfolge[-1] == "co37-agent-9.9.9.msi.erklaerung", reihenfolge)
check("Fehler beim Ablegen: keine halbe Uebernahme zurueck",
      not ok and sorted(p.name for p in pkg.iterdir()) == [],
      sorted(p.name for p in pkg.iterdir()))

# Nachholen beim Start (C6, 2026-11-28): hat der alte Watcher das Update
# ausgefuehrt, liegt das Paket unter BASE/packaging/agent-pakete, im
# Paketordner aber ein selbst gebautes MSI ohne Erklaerung.
def nachhol_umgebung(name, **kw):
    root, pkg = watcher_umgebung(name, **kw)
    if (root / AP).is_dir():
        shutil.copytree(root / AP, watcher.BASE / AP)
    (pkg / "co37-agent-9.9.9.msi").write_bytes(b"SELBST GEBAUT")
    return pkg


pkg = nachhol_umgebung("nach")
zeilen = watcher.signiertes_paket_nachholen()
check("Nachholen: signiertes MSI ersetzt das selbst gebaute",
      (pkg / "co37-agent-9.9.9.msi").read_bytes() == b"MSI-Inhalt"
      and (pkg / "co37-agent-9.9.9.msi.erklaerung").exists()
      and any(e.get("k") == "pkg.log.signed_msi" for e in zeilen), zeilen)
check("Nachholen: ein zweiter Start tut nichts", watcher.signiertes_paket_nachholen() == [])

pkg = nachhol_umgebung("nach-ohne", ohne_pakete=True)
check("Nachholen ohne Paket im Release: nichts, selbst gebautes bleibt",
      watcher.signiertes_paket_nachholen() == []
      and (pkg / "co37-agent-9.9.9.msi").read_bytes() == b"SELBST GEBAUT")

pkg = nachhol_umgebung("nach-sig", signieren=False)
zeilen = watcher.signiertes_paket_nachholen()
check("Nachholen mit fremder Signatur: abgelehnt, selbst gebautes bleibt",
      any(e.get("k") == "pkg.log.signed_msi_rejected" for e in zeilen)
      and (pkg / "co37-agent-9.9.9.msi").read_bytes() == b"SELBST GEBAUT"
      and not (pkg / "co37-agent-9.9.9.msi.erklaerung").exists(), zeilen)

_qw = (WURZEL / "update_watcher.py").read_text(encoding="utf-8")
_mw = _qw[_qw.find("\ndef main():"):]
check("main() holt die Uebernahme vor der Schleife nach",
      0 < _mw.find("signiertes_paket_nachholen()") < _mw.find("while True"))

root, pkg = watcher_umgebung("pkglink")
shutil.rmtree(pkg)
(TMP / "w-pkglink" / "woanders").mkdir()
pkg.symlink_to(TMP / "w-pkglink" / "woanders")
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("ein Paketordner, der eine Verknuepfung ist, wird abgelehnt",
      not ok and not any((TMP / "w-pkglink" / "woanders").iterdir()), zeilen)

# N6: ohne release_key.pub keine Uebernahme - sonst richtete sich das
# Backend nach einer ungeprueften Erklaerung, und der Watcher baute kein
# eigenes MSI mehr.
root, pkg = watcher_umgebung("ohneschluessel")
(watcher.BASE / "backend" / "release_key.pub").unlink()
ok, zeilen = watcher.signiertes_paket_uebernehmen(root, pkg)
check("ohne release_key.pub: abgelehnt, nichts uebernommen",
      not ok and not any(pkg.iterdir())
      and "release_key.pub" in str(zeilen), zeilen)

# K5: ein unerwarteter Fehler bei der Uebernahme bricht nur sie ab
root, pkg = watcher_umgebung("unerwartet")
_sha_echt = watcher._sha256_datei


def _sha_kaputt(pfad):
    raise RuntimeError("unerwartet")


watcher._sha256_datei = _sha_kaputt
try:
    try:
        zeilen = watcher.signiertes_paket_sicher_uebernehmen(root, pkg)
        _fehler = None
    except Exception as exc:  # noqa: BLE001
        zeilen, _fehler = [], f"{type(exc).__name__}: {exc}"
finally:
    watcher._sha256_datei = _sha_echt
check("unerwarteter Fehler: keine Ausnahme nach aussen, Ablehnung protokolliert",
      _fehler is None and "unerwartet" in str(zeilen), _fehler or zeilen)
check("... und nichts halb uebernommen", not any(pkg.iterdir()))

quelle_w = (WURZEL / "update_watcher.py").read_text(encoding="utf-8")
check("do_update uebernimmt abgesichert, vor build_packages()",
      0 < quelle_w.find("signiertes_paket_sicher_uebernehmen(root")
      < quelle_w.find("ok, lines = build_packages()", quelle_w.find("def do_update")))
_nh = quelle_w[quelle_w.find("def signiertes_paket_nachholen"):]
_nh = _nh[:_nh.find("\ndef ", 10)]
check("auch das Nachholen beim Start ist abgesichert",
      "signiertes_paket_sicher_uebernehmen(" in _nh)

for sprache_schluessel in ("pkg.log.signed_msi", "pkg.log.signed_msi_rejected"):
    check(f"Meldung {sprache_schluessel} steht in i18n.js (de und en)",
          (WURZEL / "frontend" / "i18n.js").read_text(encoding="utf-8")
          .count(f'"{sprache_schluessel}"') == 2)

# ======================================================================
print("--- Teil 2: Backend ---")

os.environ["CO37_DB"] = f"sqlite:///{TMP / 'backend.db'}"
os.environ["CO37_DATA"] = str(TMP / "daten")
os.environ["CO37_SECRET_KEY"] = "test"
(TMP / "daten").mkdir(exist_ok=True)
# Teil 1 hat build_release.py aus Repo-Kopien geladen, und das haengt deren
# backend/ vorne an sys.path. Ohne diese Zeile kaeme main aus einer Kopie.
sys.path.insert(0, str(WURZEL / "backend"))
for _n in ("main", "release_sig", "installpaket"):
    sys.modules.pop(_n, None)
import installpaket  # noqa: E402,F811
import main  # noqa: E402
import release_sig  # noqa: E402
from datetime import timedelta  # noqa: E402
check("main kommt aus dem echten Arbeitsstand",
      Path(main.__file__).resolve() == (WURZEL / "backend" / "main.py").resolve(),
      main.__file__)

pkg_b = TMP / "pkg-backend"
pkg_b.mkdir()
ver_b = main.agent_source_version()
name_b = f"co37-agent-{ver_b}.msi"
(pkg_b / name_b).write_bytes(b"MSI")
erk_b = installpaket.schreibe_erklaerung(
    name_b, ver_b, hashlib.sha256(b"MSI").hexdigest(), "3.99.1",
    {"certifi": "2099.1.1", "idna": "9.9"})
(pkg_b / (name_b + ".erklaerung")).write_bytes(erk_b)
(pkg_b / (name_b + ".erklaerung.sig")).write_text(
    f"v1 ed25519 {b64(privat.sign(erk_b))}\n")
release_sig._oeffentlich = lambda: pub
release_sig.zwang = lambda: True

check("signiertes_paket() liest die Erklaerung",
      (main.signiertes_paket(pkg_b) or {}).get("python") == "3.99.1",
      main.signiertes_paket(pkg_b))
soll = main.paket_soll(pkg_dir=pkg_b)
check("paket_soll() nimmt den Stand aus der Erklaerung",
      soll == {"python": "3.99.1",
               "packages": {"certifi": "2099.1.1", "idna": "9.9"}}, soll)
leer = TMP / "pkg-leer"
leer.mkdir()
soll_alt = main.paket_soll(WURZEL)
check("ohne Erklaerung wie bisher aus build_msi.py",
      main.paket_soll(pkg_dir=leer) == soll_alt and soll_alt
      and soll_alt.get("python") == bm2.PY_VERSION, main.paket_soll(pkg_dir=leer))

(pkg_b / (name_b + ".erklaerung.sig")).write_text(
    f"v1 ed25519 {b64(fremd.sign(erk_b))}\n")
check("Erklaerung mit fremder Signatur zaehlt nicht",
      main.signiertes_paket(pkg_b) is None
      and main.paket_soll(pkg_dir=pkg_b) == soll_alt)
(pkg_b / (name_b + ".erklaerung.sig")).write_text(
    f"v1 ed25519 {b64(privat.sign(erk_b))}\n")

(pkg_b / (name_b + ".erklaerung")).write_bytes(erk_b + b"extra=1\n")
check("ungueltige Erklaerung zaehlt nicht", main.signiertes_paket(pkg_b) is None)
(pkg_b / (name_b + ".erklaerung")).write_bytes(erk_b)

alt_name = "co37-agent-0.0.1.msi"
check("Erklaerung zu einer anderen Version zaehlt nicht",
      main.signiertes_paket(pkg_b, "0.0.1") is None)

(pkg_b / "co37-agent-9.msi.erklaerung").unlink(missing_ok=True)
treffer = [f.name for f in pkg_b.glob("co37-agent*.msi") if f.is_file()]
check("Erklaerung und Signatur werden nicht als MSI gezaehlt",
      treffer == [name_b], treffer)

# ----------------------------------------------------------------------
print("--- Teil 2: Auftragsart install ---")

import models  # noqa: E402
from crypto import hash_token  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from sqlmodel import Session as _Session, SQLModel, select as _select  # noqa: E402

SQLModel.metadata.create_all(main.engine)
main.PKG_DIR = pkg_b
check("JobType.install gibt es", getattr(models.JobType, "install", None) == "install")
check("INSTALL_MIN_AGENT hat die Form x.y.z",
      bool(re.fullmatch(r"\d+\.\d+\.\d+", getattr(main, "INSTALL_MIN_AGENT", ""))))
# Vor dem Stempeln traegt agent.py noch das letzte Release; die Konstante
# nennt dann genau die naechste Nebenversion. Danach muss sie <= sein -
# bekommt das Release eine andere Nummer, wird diese Pruefung beim Stempeln
# rot und erzwingt die Anpassung.
_min = getattr(main, "INSTALL_MIN_AGENT", "")
_teile = [int(x) for x in ver_b.split(".")] if re.fullmatch(r"\d+\.\d+\.\d+", ver_b) else []
_naechste = f"{_teile[0]}.{_teile[1] + 1}.0" if _teile else ""
check("INSTALL_MIN_AGENT passt zur ausgelieferten agent.py",
      bool(_min) and (not main.update_manager.ist_neuer(_min, ver_b)
                      or _min == _naechste), (_min, ver_b))
from scheduling import JOB_MAX_RUNTIME  # noqa: E402
check("install hat eine Hoechstlaufzeit von 30 Minuten",
      JOB_MAX_RUNTIME.get(getattr(models.JobType, "install", None))
      == timedelta(minutes=30))

ADMIN = main.Principal("admin", models.Role.admin)
NUTZER = main.Principal("nutzer", models.Role.user)
_zaehler = {"n": 0}


def host_neu(os_type="windows", online=True, version=None):
    _zaehler["n"] += 1
    tok = f"tok-iw-{_zaehler['n']}"
    with _Session(main.engine) as s:
        h = models.Host(
            hostname=f"IW-{_zaehler['n']}", os_type=getattr(models.OSType, os_type),
            approval_state=models.ApprovalState.approved,
            agent_token_hash=hash_token(tok),
            agent_version=version or getattr(main, "INSTALL_MIN_AGENT", "0.52.0"),
            last_seen=(main.utcnow() if online
                       else main.utcnow() - timedelta(hours=3)))
        s.add(h)
        s.commit()
        s.refresh(h)
        return h.id, tok


def anlegen(hid, wer=ADMIN):
    with _Session(main.engine) as s:
        try:
            job = main.create_job(hid, main.JobCreate(job_type="install"),
                                  None, wer, s)
            return 200, job.id
        except HTTPException as exc:
            return exc.status_code, exc.detail


def protokoll(fragment):
    with _Session(main.engine) as s:
        return [e for e in s.exec(_select(models.AuditEntry)).all()
                if fragment in (e.action or "") + " " + (e.detail or "")]


hid, tok = host_neu()
code, wert = anlegen(hid)
check("Administrator legt install fuer passenden Windows-Host an", code == 200,
      (code, wert))
check("... im Pruefprotokoll", bool(protokoll("job.install")))
code2, wert2 = anlegen(hid)
check("zweiter install bei offenem Auftrag wird nicht angelegt", code2 == 409,
      (code2, wert2))

FAELLE_C1 = [
    ("Nicht-Administrator", dict(), NUTZER, 403),
    ("Host offline", dict(online=False), ADMIN, 409),
    ("Linux-Host", dict(os_type="linux"), ADMIN, 422),
    ("Agent zu alt", dict(version="0.51.7"), ADMIN, 409),
]
for name, kw, wer, soll in FAELLE_C1:
    h, _ = host_neu(**kw)
    code, wert = anlegen(h, wer)
    check(f"abgelehnt: {name} ({soll})", code == soll, (code, wert))
    with _Session(main.engine) as s:
        hname = s.get(models.Host, h).hostname
    check(f"... Ablehnung im Pruefprotokoll: {name}",
          bool(protokoll(hname)), hname)

main.PKG_DIR = leer
h, _ = host_neu()
code, wert = anlegen(h)
check("ohne signiertes Paket: 409 mit Text",
      code == 409 and "Paket" in str(wert), (code, wert))
main.PKG_DIR = pkg_b

# Die Agent-Routen
with _Session(main.engine) as s:
    def abruf(token, msi=False):
        fn = main.agent_install_package_msi if msi else main.agent_install_package
        try:
            return 200, fn(x_agent_token=token, session=s)
        except HTTPException as exc:
            return exc.status_code, exc.detail

    code, antwort = abruf("")
    check("install-package ohne Token: 401", code == 401, code)
    code, antwort = abruf(tok)
    check("install-package liefert Erklaerung und Signatur",
          code == 200 and antwort.get("erklaerung", "").encode() == erk_b
          and antwort.get("signatur", "").startswith("v1 ed25519 "), (code, antwort))
    code, antwort = abruf(tok, msi=True)
    pfad = getattr(antwort, "path", None)
    check("install-package/msi liefert die Datei",
          code == 200 and pfad and Path(pfad).read_bytes() == b"MSI", (code, antwort))
    lh, ltok = host_neu(os_type="linux")
    code, _ = abruf(ltok)
    check("install-package fuer Linux-Host: 403", code == 403, code)
    with _Session(main.engine) as s2:
        hh = s2.get(models.Host, lh)
        hh.os_type = models.OSType.windows
        hh.approval_state = models.ApprovalState.pending
        s2.commit()
    code, _ = abruf(ltok)
    check("install-package fuer nicht freigegebenen Host: 403", code == 403, code)
    main.PKG_DIR = leer
    code, antwort = abruf(tok)
    check("install-package ohne Paket: 404 mit Text",
          code == 404 and "Paket" in str(antwort), (code, antwort))
    code, antwort = abruf(tok, msi=True)
    check("install-package/msi ohne Paket: 404", code == 404, code)
    main.PKG_DIR = pkg_b

# ----------------------------------------------------------------------
print("--- Teil 2: Sammelaktion mit Pilot ---")

import json as _json  # noqa: E402

SOLL_STAND = {"python": "3.99.1", "packages": {"certifi": "2099.1.1", "idna": "9.9"}}
_echt_gebaut = main.paket_gebaut_aktuell
main.paket_gebaut_aktuell = lambda *a, **k: True
_echt_jetzt = main.utcnow
_uhr = {"versatz": timedelta(0)}
main.utcnow = lambda: _echt_jetzt() + _uhr["versatz"]


def jobs_von(hid):
    with _Session(main.engine) as s:
        return [j for j in s.exec(_select(models.Job).where(
            models.Job.host_id == hid, models.Job.job_type == "install")).all()]


def herzschlag(hid, stand=None):
    """Was der Heartbeat fuer die Staffelung tut: melden, dann weiter."""
    with _Session(main.engine) as s:
        h = s.get(models.Host, hid)
        h.last_seen = main.utcnow()
        if stand is not None:
            h.bundled = stand
        s.add(h)
        main._install_roll_weiter(s, h)
        s.commit()


def auftrag_beenden(hid, zustand="done"):
    with _Session(main.engine) as s:
        for j in s.exec(_select(models.Job).where(
                models.Job.host_id == hid, models.Job.job_type == "install")).all():
            if j.state in ("pending", "running"):
                j.state = zustand
                s.add(j)
        s.commit()


def roll():
    with _Session(main.engine) as s:
        roh = main._setting(s, "install_roll")
    return _json.loads(roh) if roh else None


def sammel(ids, wer=ADMIN):
    with _Session(main.engine) as s:
        try:
            return 200, main.install_rollout(main.InstallRollout(host_ids=ids),
                                             None, wer, s)
        except HTTPException as exc:
            return exc.status_code, exc.detail


a, _ = host_neu()
b, _ = host_neu()
c, _ = host_neu(online=False)
code, antwort = sammel([a, b, c])
check("Sammelaktion laeuft", code == 200, (code, antwort))
check("nur der Pilot bekommt sofort einen Auftrag",
      len(jobs_von(a)) == 1 and not jobs_von(b) and not jobs_von(c),
      (len(jobs_von(a)), len(jobs_von(b)), len(jobs_von(c))))
check("Pilot ist der erste berechtigte Host", (roll() or {}).get("pilot") == a, roll())

auftrag_beenden(a)
herzschlag(a, SOLL_STAND)
_uhr["versatz"] = timedelta(minutes=14)
herzschlag(a, SOLL_STAND)
herzschlag(b)
check("nach 14 Minuten Bestaetigung noch kein weiterer Auftrag", not jobs_von(b))
_uhr["versatz"] = timedelta(minutes=16)
herzschlag(a, SOLL_STAND)
herzschlag(b)
check("nach der Bestaetigungszeit bekommt der naechste Host seinen Auftrag",
      len(jobs_von(b)) == 1, len(jobs_von(b)))
check("der Host, der offline war, noch nicht", not jobs_von(c))
herzschlag(c)
check("... erst bei seinem naechsten Heartbeat", len(jobs_von(c)) == 1)
_uhr["versatz"] = timedelta(0)

# Pilot meldet nach dem Auftrag einen abweichenden Stand: Zaehler beginnt neu
p2, _ = host_neu()
q2, _ = host_neu()
code, _ = sammel([p2, q2])
auftrag_beenden(p2)
herzschlag(p2, SOLL_STAND)
_uhr["versatz"] = timedelta(minutes=10)
herzschlag(p2, {"python": "3.14.10", "packages": {"certifi": "1.0"}})
_uhr["versatz"] = timedelta(minutes=20)
herzschlag(p2, SOLL_STAND)
herzschlag(q2)
check("abweichender Stand setzt die Bestaetigung zurueck", not jobs_von(q2))
_uhr["versatz"] = timedelta(0)

# Pilot scheitert
p3, _ = host_neu()
q3, _ = host_neu()
code, _ = sammel([p3, q3])
auftrag_beenden(p3, "failed")
herzschlag(p3)
_uhr["versatz"] = timedelta(minutes=30)
herzschlag(q3)
check("gescheiterter Pilot: kein weiterer Host bekommt einen Auftrag", not jobs_von(q3))
check("... und der Zustand bleibt sichtbar", (roll() or {}).get("zustand") == "failed",
      roll())
_uhr["versatz"] = timedelta(0)

# N7: abgebrochener Pilot zaehlt wie ein gescheiterter
p5, _ = host_neu()
q5, _ = host_neu()
code, _ = sammel([p5, q5])
auftrag_beenden(p5, "cancelled")
herzschlag(p5)
_uhr["versatz"] = timedelta(minutes=30)
herzschlag(q5)
check("abgebrochener Pilot: Staffelung endet als gescheitert",
      (roll() or {}).get("zustand") == "failed" and not jobs_von(q5), roll())
_uhr["versatz"] = timedelta(0)

# N7: ein Host, der nie wieder kommt, haelt die Staffelung nicht ewig offen
p6, _ = host_neu()
q6, _ = host_neu(online=False)
code, _ = sammel([p6, q6])
auftrag_beenden(p6)
herzschlag(p6, SOLL_STAND)
_uhr["versatz"] = timedelta(minutes=16)
herzschlag(p6, SOLL_STAND)
check("Pilot bestaetigt: Rest offen mit dem Host, der offline ist",
      (roll() or {}).get("zustand") == "rest" and q6 in (roll() or {}).get("offen", []),
      roll())
_uhr["versatz"] = timedelta(hours=23)
herzschlag(p6, SOLL_STAND)
check("nach 23 Stunden noch offen", (roll() or {}).get("zustand") == "rest", roll())
_uhr["versatz"] = timedelta(hours=25)
herzschlag(p6, SOLL_STAND)
check("nach 24 Stunden faellt er heraus, die Staffelung ist fertig",
      (roll() or {}).get("zustand") == "done"
      and q6 in (roll() or {}).get("ausgelassen", []), roll())
with _Session(main.engine) as s:
    _aus = s.exec(main.select(main.AuditEntry).where(
        main.AuditEntry.action == "install.rollout_ausgelassen")).all()
with _Session(main.engine) as s:
    _name_q6 = s.get(main.Host, q6).hostname
check("... und das Pruefprotokoll nennt die ausgelassenen Hosts beim Namen",
      any(_name_q6 in (e.detail or "") for e in _aus), [e.detail for e in _aus])

# Review M4: null statt Zeitstempel im gespeicherten Stand
_uhr["versatz"] = timedelta(0)
p7, _ = host_neu()
q7, _ = host_neu(online=False)
code, _ = sammel([p7, q7])
with _Session(main.engine) as s:
    _st = _json.loads(main._setting(s, "install_roll"))
    _st.update({"zustand": "rest", "rest_seit": None, "begin": None, "pilot_seit": None})
    main.set_setting(s, "install_roll", _json.dumps(_st))
    s.commit()
try:
    herzschlag(p7, SOLL_STAND)
    _f = None
except Exception as exc:  # noqa: BLE001
    _f = exc
check("null im gespeicherten Stand: kein Fehler, Frist beginnt neu",
      _f is None and bool((roll() or {}).get("rest_seit")), (_f, roll()))

# Review M5: ein Pilot, der sich nie wieder meldet, haelt nicht ewig auf
p8, _ = host_neu(online=False)
q8, _ = host_neu()
code, _ = sammel([q8, p8])
with _Session(main.engine) as s:
    _st = _json.loads(main._setting(s, "install_roll"))
    _st["pilot"] = p8
    main.set_setting(s, "install_roll", _json.dumps(_st))
    s.commit()
_uhr["versatz"] = timedelta(hours=23)
herzschlag(q8)
check("stummer Pilot nach 23 Stunden: noch Pilotphase",
      (roll() or {}).get("zustand") == "pilot", roll())
_uhr["versatz"] = timedelta(hours=25)
herzschlag(q8)
check("stummer Pilot nach 24 Stunden: Staffelung endet als gescheitert",
      (roll() or {}).get("zustand") == "failed", roll())
with _Session(main.engine) as s:
    _st = s.exec(main.select(main.AuditEntry).where(
        main.AuditEntry.action == "install.rollout_pilot_stumm")).all()
check("... mit Eintrag im Pruefprotokoll", bool(_st))
_uhr["versatz"] = timedelta(0)
_uhr["versatz"] = timedelta(0)

# Pilot aus den Einstellungen
p4, _ = host_neu()
q4, _ = host_neu()
with _Session(main.engine) as s:
    main.set_setting(s, "agent_pilot_host", str(q4))
    s.commit()
code, _ = sammel([p4, q4])
check("agent_pilot_host wird Pilot, wenn er in der Auswahl ist",
      (roll() or {}).get("pilot") == q4 and jobs_von(q4) and not jobs_von(p4), roll())
with _Session(main.engine) as s:
    main.set_setting(s, "agent_pilot_host", "")
    s.commit()

# Neue Paketversion verwirft die Staffelung
with _Session(main.engine) as s:
    stand = _json.loads(main._setting(s, "install_roll"))
    stand["version"] = "0.0.1"
    main.set_setting(s, "install_roll", _json.dumps(stand))
    s.commit()
herzschlag(p4)
check("eine neue Paketversion verwirft die alte Staffelung", roll() is None, roll())

code, wert = sammel([])
check("leere Hostliste: 422 mit Text", code == 422 and wert, (code, wert))
code, wert = sammel([a], NUTZER)
check("Sammelaktion nur fuer Administratoren", code == 403, code)
lx, _ = host_neu(os_type="linux")
code, wert = sammel([lx])
check("kein berechtigter Host in der Auswahl: 409 mit Text",
      code == 409 and wert, (code, wert))

quelle_m = (WURZEL / "backend" / "main.py").read_text(encoding="utf-8")
_hb = quelle_m[quelle_m.find("def agent_heartbeat"):]
check("der Heartbeat ruft _install_roll_weiter() auf",
      "_install_roll_weiter(session, host)" in _hb[:_hb.find("\ndef ")])

main.utcnow = _echt_jetzt
main.paket_gebaut_aktuell = _echt_gebaut

# ======================================================================
print("--- Teil 3: Agent, Abruf und Pruefung ---")


def agent_laden(name: str, mit_schluessel=True):
    """agent.py aus einer Kopie, mit eigener agent.conf und Testschluessel."""
    ordner = TMP / f"agent-{name}"
    ordner.mkdir()
    shutil.copy(WURZEL / "agent" / "agent.py", ordner / "agent.py")
    (ordner / "agent.conf").write_text("server = http://127.0.0.1:1\n",
                                       encoding="utf-8")
    if mit_schluessel:
        (ordner / "release_key.pub").write_text(oeffentlich_b64 + "\n")
    spec = importlib.util.spec_from_file_location(f"co37agent_{name}",
                                                  ordner / "agent.py")
    modul = importlib.util.module_from_spec(spec)
    sys.modules[f"co37agent_{name}"] = modul
    spec.loader.exec_module(modul)
    return modul, ordner


ag, ag_ordner = agent_laden("iw")

# Gleichlauf: jeder Fall aus Teil 1 entscheidet der Agent wie das Backend.
abweichend_entschieden = []
for name, daten in FAELLE + [("gut", roh)]:
    a_backend = bool(abgelehnt(installpaket.lies_erklaerung, daten))
    a_agent = bool(abgelehnt(ag.lies_erklaerung_agent, daten))
    if a_backend != a_agent:
        abweichend_entschieden.append(name)
check("Agent und Backend lesen die Erklaerung gleich", not abweichend_entschieden,
      abweichend_entschieden)
check("... und liefern dieselben Werte",
      ag.lies_erklaerung_agent(roh) == installpaket.lies_erklaerung(roh))

check("Signaturpruefung im Agenten nimmt die echte an",
      not abgelehnt(ag.pruefe_erklaerung_signatur, roh, zeile))
for name, daten, z in SIG_FAELLE:
    check(f"Agent lehnt ab: {name}",
          bool(abgelehnt(ag.pruefe_erklaerung_signatur, daten, z)))
ag_ohne, _ = agent_laden("ohne", mit_schluessel=False)
check("Agent ohne release_key.pub lehnt ab, auch bei echter Signatur",
      bool(abgelehnt(ag_ohne.pruefe_erklaerung_signatur, roh, zeile)))

# install_holen mit Ersatz fuer den Server
MSI_AG = b"MSI-fuer-den-Agenten"
erk_ag = installpaket.schreibe_erklaerung(
    "co37-agent-0.52.0.msi", "0.52.0", hashlib.sha256(MSI_AG).hexdigest(),
    "3.14.10", {"certifi": "2026.10.23"})


def server_ersatz(modul, erk, sig, msi, grenze_verletzt=False):
    abrufe = []

    def api(method, path, **kw):
        abrufe.append(path)
        return {"erklaerung": erk.decode("utf-8"), "signatur": sig}

    def herunterladen(path, max_bytes, timeout):
        abrufe.append(path)
        if len(msi) > max_bytes:
            raise ValueError("zu gross")
        return msi

    modul.api = api
    modul._herunterladen = herunterladen
    return abrufe


sig_ag = f"v1 ed25519 {b64(privat.sign(erk_ag))}\n"
abrufe = server_ersatz(ag, erk_ag, sig_ag, MSI_AG)
daten_ag, msi_ag = ag.install_holen()
check("install_holen liefert Erklaerung und MSI",
      daten_ag.get("version") == "0.52.0" and msi_ag == MSI_AG)
check("... Erklaerung zuerst, dann das MSI",
      abrufe == ["/api/v1/agent/install-package",
                 "/api/v1/agent/install-package/msi"], abrufe)

abrufe = server_ersatz(ag, erk_ag, f"v1 ed25519 {b64(fremd.sign(erk_ag))}\n", MSI_AG)
grund = abgelehnt(ag.install_holen)
check("falsche Signatur: abgelehnt", bool(grund), grund)
check("... und das MSI wird gar nicht abgerufen",
      "/api/v1/agent/install-package/msi" not in abrufe, abrufe)

server_ersatz(ag, erk_ag, sig_ag, MSI_AG + b"x")
check("MSI mit geaendertem Byte: abgelehnt", bool(abgelehnt(ag.install_holen)))
check("Abrufgrenze 40 MB", ag.INSTALL_MAX_BYTES == 40 * 1024 * 1024)
server_ersatz(ag, erk_ag, sig_ag, b"x" * (ag.INSTALL_MAX_BYTES + 1))
check("MSI ueber 40 MB: abgelehnt", bool(abgelehnt(ag.install_holen)))

# Art bestimmen
STAND_OK = {"python": "3.14.10", "packages": {"certifi": "2026.10.23"}}
LZ_OK = {"zustand": "ok"}
ERK = ag.lies_erklaerung_agent(erk_ag)


def art(installiert, stand=STAND_OK, laufzeit=LZ_OK, agent="0.52.0"):
    try:
        return ag.install_art(ERK, installiert, stand, laufzeit, agent)
    except ValueError as exc:
        return f"ValueError:{exc}"


check("hoehere Version: upgrade", art("0.51.7") == "upgrade", art("0.51.7"))
check("gleiche Version, gleicher Stand: aktuell", art("0.52.0") == "aktuell")
check("gleiche Version, andere Bibliothek: reparatur",
      art("0.52.0", {"python": "3.14.10", "packages": {"certifi": "1.0"}})
      == "reparatur")
check("gleiche Version, andere Python-Fassung: reparatur",
      art("0.52.0", {"python": "3.14.9", "packages": {"certifi": "2026.10.23"}})
      == "reparatur")
check("gleiche Version, Laufzeit unvollstaendig: reparatur",
      art("0.52.0", laufzeit={"zustand": "unvollstaendig"}) == "reparatur")
check("gleiche Version, Laufzeit unpruefbar: reparatur",
      art("0.52.0", laufzeit={"zustand": "unpruefbar"}) == "reparatur")
check("niedrigere Version: abgelehnt", art("0.52.1").startswith("ValueError"),
      art("0.52.1"))
check("laufzeit.json fehlt (Version unbekannt): upgrade", art(None) == "upgrade")
# K4: das MSI bringt agent.py in seiner eigenen Fassung mit. Ist der
# laufende Agent per Selbstaktualisierung schon weiter, waere jede
# Installation ein Rueckschritt von agent.py.
check("Paket aelter als der laufende Agent: abgelehnt",
      art("0.51.7", agent="0.52.3").startswith("ValueError")
      and "Agent" in art("0.51.7", agent="0.52.3"), art("0.51.7", agent="0.52.3"))
check("Paket gleich dem laufenden Agenten: nicht abgelehnt",
      art("0.51.7", agent="0.52.0") == "upgrade")
check("ohne Angabe gilt AGENT_VERSION",
      "agent_version: str = AGENT_VERSION" in
      (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8"))

# Die installierte Paketversion kommt aus laufzeit.json, nicht aus agent.py
(ag_ordner / "laufzeit.json").write_text(_json.dumps(
    {"version": "0.51.2", "dateien": {}}), encoding="utf-8")
check("installierte_paketversion liest laufzeit.json",
      ag.installierte_paketversion(ag_ordner) == "0.51.2",
      ag.installierte_paketversion(ag_ordner))
check("... und nicht AGENT_VERSION",
      ag.installierte_paketversion(ag_ordner) != ag.AGENT_VERSION)
(ag_ordner / "laufzeit.json").write_text('{"version": "../x", "dateien": {}}')
check("installierte_paketversion mit Unfug: None",
      ag.installierte_paketversion(ag_ordner) is None)
(ag_ordner / "laufzeit.json").unlink()
check("installierte_paketversion ohne Datei: None",
      ag.installierte_paketversion(ag_ordner) is None)

# K1: massgeblich ist der Uninstall-Eintrag in der Registry
_ps_alt = ag.powershell


def ps_registry(antwort, code=0):
    skripte = []

    def powershell(script, timeout=3600):
        skripte.append(script)
        return code, antwort
    ag.powershell = powershell
    return skripte


(ag_ordner / "laufzeit.json").write_text(_json.dumps(
    {"version": "0.51.2", "dateien": {}}), encoding="utf-8")
_sk = ps_registry('Vorspann\n["0.52.5"]')
check("Registry nennt 0.52.5: diese Fassung, nicht laufzeit.json",
      ag.installierte_paketversion(ag_ordner) == "0.52.5",
      ag.installierte_paketversion(ag_ordner))
check("... gesucht wird der Eintrag CO-37 Agent in beiden Uninstall-Zweigen",
      "'CO-37 Agent'" in _sk[0] and "WOW6432Node" in _sk[0], _sk[0][:300])
ps_registry('[]')
check("kein Eintrag in der Registry: Rueckfall auf laufzeit.json",
      ag.installierte_paketversion(ag_ordner) == "0.51.2")
ps_registry('Zugriff verweigert', code=1)
check("Registry nicht lesbar: Rueckfall auf laufzeit.json",
      ag.installierte_paketversion(ag_ordner) == "0.51.2")
ps_registry('["0.52.4", "0.52.5"]')
check("zwei Eintraege: die hoehere Fassung",
      ag.installierte_paketversion(ag_ordner) == "0.52.5")
check("installierte_msi_fassungen liefert beide",
      ag.installierte_msi_fassungen() == ["0.52.4", "0.52.5"])
ps_registry('["../x"]')
check("Unfug in der Registry: Rueckfall",
      ag.installierte_paketversion(ag_ordner) == "0.51.2")
(ag_ordner / "laufzeit.json").unlink()
ag.powershell = _ps_alt

check("Reparaturhinweis im Agenten empfiehlt kein /fa mehr",
      "msiexec /fa" not in (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8")
      .split("def stand_melden", 1)[1].split("\ndef ", 1)[0])

# ----------------------------------------------------------------------
print("--- Teil 3: Agent, Ablage, Aufgabe, Abschluss ---")

ORDNER_W = r"C:\Program Files\CO37\installation"
UP = (r'"C:\Windows\System32\msiexec.exe" /i '
      rf'"{ORDNER_W}\co37-agent-0.52.0.msi" /qn REBOOT=ReallySuppress '
      rf'/L*v "{ORDNER_W}\msiexec.log"')
REP = (r'"C:\Windows\System32\msiexec.exe" /i '
       rf'"{ORDNER_W}\co37-agent-0.52.0.msi" REINSTALL=ALL REINSTALLMODE=a '
       rf'/qn REBOOT=ReallySuppress /L*v "{ORDNER_W}\msiexec.log"')
# Wie auf einem Windows-Host: _sys32 findet msiexec im Systemverzeichnis.
_sys32_echt = ag._sys32
ag._sys32 = lambda name: "C:\\Windows\\System32\\" + name
try:
    check("Upgrade-Zeile ist exakt die feste Zeile",
          ag.msiexec_befehl("upgrade", "0.52.0") == UP, ag.msiexec_befehl("upgrade", "0.52.0"))
    check("Reparatur-Zeile ist exakt die feste Zeile",
          ag.msiexec_befehl("reparatur", "0.52.0") == REP)
finally:
    ag._sys32 = _sys32_echt
for z in (UP, REP):
    check("Zeile unter 261 Zeichen, ohne /f und ohne CO37SERVER",
          len(z) < 261 and " /f" not in z and "CO37SERVER" not in z, len(z))
check("andere Art wird abgelehnt", bool(abgelehnt(ag.msiexec_befehl, "aktuell", "0.52.0")))
check("Version ausserhalb x.y.z wird abgelehnt",
      bool(abgelehnt(ag.msiexec_befehl, "upgrade", '0.52.0" & calc & "')))

# Rechte des Zielordners, Form wie in M2 gemessen (SIDs statt Namen)
SID_SYS, SID_ADM = "S-1-5-18", "S-1-5-32-544"
SID_TI = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
SID_USR, SID_CO = "S-1-5-32-545", "S-1-3-0"
F, RX, GRGE = 2032127, 1179817, -1610612736
M2_ACL = {"o": SID_ADM, "r": [
    {"s": SID_TI, "t": 0, "f": F}, {"s": SID_SYS, "t": 0, "f": F},
    {"s": SID_ADM, "t": 0, "f": F}, {"s": SID_USR, "t": 0, "f": RX},
    {"s": SID_USR, "t": 0, "f": GRGE}, {"s": SID_CO, "t": 0, "f": 268435456},
    {"s": "S-1-15-2-1", "t": 0, "f": RX}, {"s": "S-1-15-2-2", "t": 0, "f": RX}]}
check("Rechte wie in M2 gemessen: angenommen", ag.acl_auswerten(M2_ACL)[0],
      ag.acl_auswerten(M2_ACL))
import copy  # noqa: E402
fremd_besitzer = copy.deepcopy(M2_ACL)
fremd_besitzer["o"] = "S-1-5-21-1-2-3-1001"
check("fremder Besitzer: abgelehnt", not ag.acl_auswerten(fremd_besitzer)[0])
for name, recht in (("W", 2), ("M", 1245631), ("F", F), ("GENERIC_WRITE", 1073741824),
                    ("GENERIC_ALL", 268435456)):
    acl = copy.deepcopy(M2_ACL)
    acl["r"].append({"s": SID_USR, "t": 0, "f": recht})
    check(f"Benutzer mit Schreibrecht {name}: abgelehnt",
          not ag.acl_auswerten(acl)[0])
acl = copy.deepcopy(M2_ACL)
acl["r"].append({"s": SID_USR, "t": 1, "f": F})
check("Verweigern-Eintrag fuer Benutzer stoert nicht", ag.acl_auswerten(acl)[0])
check("unlesbare Rechte: abgelehnt", not ag.acl_auswerten({"o": "x"})[0])


def ps_ersatz(modul, daten):
    aufrufe = []

    def powershell(script, timeout=3600):
        aufrufe.append(script)
        if "Register-ScheduledTask" in script:
            return 0, "CO37-AUFGABE-OK"
        return 0, "Vorspann\n" + _json.dumps(daten)

    modul.powershell = powershell
    return aufrufe


ziel_ag = TMP / "installation"
ziel_ag.mkdir()
ps_ersatz(ag, M2_ACL)
check("ziel_sicher mit gemessenen Rechten: ja", ag.ziel_sicher(ziel_ag)[0],
      ag.ziel_sicher(ziel_ag))
link_ziel = TMP / "installation-link"
link_ziel.symlink_to(ziel_ag)
check("ziel_sicher: Verknuepfung abgelehnt", not ag.ziel_sicher(link_ziel)[0])
ps_ersatz(ag, fremd_besitzer)
check("ziel_sicher: fremder Besitzer abgelehnt", not ag.ziel_sicher(ziel_ag)[0])

# installation_starten
befehle = []


class _Lauf:
    def __init__(self):
        self.liste = []

    def __call__(self, cmd, timeout=3600, env=None):
        self.liste.append(list(cmd))
        return 0, "ERFOLGREICH"


def ps_mit_aufgabe(modul, acl, antwort="CO37-AUFGABE-OK", code=0):
    """Rechteabfrage wie ps_ersatz, Anlegen der Aufgabe mit eigener Antwort."""
    aufrufe = []

    def powershell(script, timeout=3600):
        aufrufe.append(script)
        if "Register-ScheduledTask" in script:
            return code, antwort
        return 0, "Vorspann\n" + _json.dumps(acl)

    modul.powershell = powershell
    return aufrufe


lauf = _Lauf()
ag.run = lauf
ps_skripte = ps_mit_aufgabe(ag, M2_ACL)
ERK_STAND = ag.lies_erklaerung_agent(erk_ag)
ag.installation_starten(4711, "upgrade", MSI_AG, ERK_STAND, ziel_ag)
msi_datei = ziel_ag / "co37-agent-0.52.0.msi"
check("MSI liegt unter dem Originalnamen", msi_datei.read_bytes() == MSI_AG)
check("keine .tmp liegt herum", not list(ziel_ag.glob("*.tmp")))
marke = _json.loads((ziel_ag / "auftrag.json").read_text())
check("Markierung nennt Auftrag und erwarteten Stand",
      marke.get("job_id") == 4711 and marke.get("version") == "0.52.0"
      and marke.get("python") == "3.14.10"
      and marke.get("pakete") == {"certifi": "2026.10.23"}, marke)
# N1 (2026-12-02): angelegt per Register-ScheduledTask statt schtasks -
# schtasks setzt "nur bei Netzbetrieb starten" und "bei Akku beenden"
# (auf dem Testhost gemessen), ein Laptop auf Akku installierte nie.
anlegen = next((sk for sk in ps_skripte if "Register-ScheduledTask" in sk), "")
check("Aufgabe per Register-ScheduledTask, nicht mehr per schtasks /Create",
      bool(anlegen) and not any("/Create" in c for c in lauf.liste), anlegen[:200])
check("... startet auch auf Akku und laeuft dort weiter",
      "-AllowStartIfOnBatteries" in anlegen and "-DontStopIfGoingOnBatteries" in anlegen,
      anlegen)
check("... als SYSTEM mit hoechsten Rechten, im Wurzelordner",
      "'S-1-5-18'" in anlegen and "-RunLevel Highest" in anlegen
      and "-TaskName 'CO37Installation'" in anlegen and "-TaskPath '\\'" in anlegen,
      anlegen)
check("... Programm und Argumente sind die feste Zeile",
      ag.powershell_text(ag.msiexec_programm()) in anlegen
      and ag.powershell_text(ag.msiexec_argumente("upgrade", "0.52.0")) in anlegen,
      anlegen)
check("... und wird gleich gestartet", "Start-ScheduledTask" in anlegen)
erk_andere = installpaket.schreibe_erklaerung(
    "co37-agent-0.52.0.msi", "0.52.0", "ef" * 32, "3.14.10", {"idna": "1.0"})
lauf2 = _Lauf()
ag.run = lauf2
ps_skripte2 = ps_mit_aufgabe(ag, M2_ACL)
ag.installation_starten(9999, "upgrade", MSI_AG, ag.lies_erklaerung_agent(erk_andere),
                        ziel_ag)
check("Befehlszeile haengt nicht an Auftrag oder Erklaerung",
      next(sk for sk in ps_skripte2 if "Register-ScheduledTask" in sk) == anlegen)

ps_mit_aufgabe(ag, M2_ACL, antwort="Zugriff verweigert", code=1)
grund = abgelehnt(ag.installation_starten, 4712, "upgrade", MSI_AG, ERK_STAND, ziel_ag)
check("Anlegen scheitert: abgelehnt mit Grund, Markierung weg",
      "Aufgabe" in grund and not (ziel_ag / "auftrag.json").exists(), grund)

# Review I1: ein liegengebliebenes, gesperrtes Altpaket blockiert die
# naechste Installation nicht
(ziel_ag / "co37-agent-0.51.9.msi").write_bytes(b"alt")
_unlink_echt1 = Path.unlink


def _alt_gesperrt(self, *a, **k):
    if self.name == "co37-agent-0.51.9.msi":
        raise PermissionError(13, "gesperrt")
    return _unlink_echt1(self, *a, **k)


Path.unlink = _alt_gesperrt
ps_mit_aufgabe(ag, M2_ACL)
try:
    _grund = abgelehnt(ag.installation_starten, 4713, "upgrade", MSI_AG, ERK_STAND, ziel_ag)
finally:
    Path.unlink = _unlink_echt1
check("gesperrtes Altpaket: Installation startet trotzdem", not _grund, _grund)
(ziel_ag / "co37-agent-0.51.9.msi").unlink(missing_ok=True)

# Review M1: auch typografische Hochkommata begrenzen in PowerShell
for _z in ("\u2018", "\u2019", "\u201a", "\u201b"):
    _t = ag.powershell_text("a" + _z + "b")
    check(f"powershell_text verdoppelt U+{ord(_z):04X}", _t == "'a" + _z + _z + "b'", _t)

# Review M2: auf Windows kein nacktes msiexec.exe ueber PATH
_win_alt, _s32_alt = ag.IS_WINDOWS, ag._sys32
ag.IS_WINDOWS, ag._sys32 = True, (lambda name: name)
try:
    _g = abgelehnt(ag.msiexec_programm)
finally:
    ag.IS_WINDOWS, ag._sys32 = _win_alt, _s32_alt
check("msiexec nicht im Systemverzeichnis: abgelehnt", "msiexec" in _g, _g)

# Review M3: kein zweiter, beim Import eingefrorener Ordnername
check("INSTALL_ORDNER gibt es nicht mehr", not hasattr(ag, "INSTALL_ORDNER"))

# Hochkommata im Pfad: verdoppelt, nicht roh ins Skript
check("powershell_text verdoppelt Hochkommata",
      ag.powershell_text("C:\\a'b") == "'C:\\a''b'", ag.powershell_text("C:\\a'b"))

# N5: keine festen Pfade auf C:
_pf_alt = os.environ.get("ProgramFiles")
os.environ["ProgramFiles"] = r"D:\Programme"
try:
    check("Installationsordner aus %ProgramFiles%",
          str(ag.install_ordner()) == r"D:\Programme\CO37\installation",
          ag.install_ordner())
finally:
    if _pf_alt is None:
        os.environ.pop("ProgramFiles", None)
    else:
        os.environ["ProgramFiles"] = _pf_alt
check("msiexec ueber das Systemverzeichnis", ag.msiexec_programm() == ag._sys32("msiexec.exe"))

ziel_boese = TMP / "installation-boese"
ziel_boese.mkdir()
ps_ersatz(ag, fremd_besitzer)
lauf3 = _Lauf()
ag.run = lauf3
grund = abgelehnt(ag.installation_starten, 1, "upgrade", MSI_AG, ERK_STAND, ziel_boese)
check("unsicherer Zielordner: abgelehnt", bool(grund), grund)
check("... nichts geschrieben, keine Aufgabe",
      not any(ziel_boese.iterdir()) and not lauf3.liste)
ps_ersatz(ag, M2_ACL)


# aufgabe_zustand (Befund der Gesamtpruefung: Lesefehler war "fehlt",
# fremde gleichnamige Aufgabe wurde nicht erkannt)
_aufgabe_echt = ag.aufgabe_zustand


def ps_roh(modul, code, ausgabe):
    aufrufe = []

    def powershell(script, timeout=3600):
        aufrufe.append(script)
        return code, ausgabe
    modul.powershell = powershell
    return aufrufe


_az = ps_roh(ag, 1, 'Zugriff verweigert\n{"z":"fehlt"}')
check("aufgabe_zustand: PowerShell-Fehler ist unbekannt, nicht fehlt",
      _aufgabe_echt() == ("unbekannt", None), _aufgabe_echt())
ps_roh(ag, 0, "Vorspann ohne JSON")
check("aufgabe_zustand: keine Antwortzeile ist unbekannt",
      _aufgabe_echt()[0] == "unbekannt")
ps_roh(ag, 0, '{"z":"fehlt"}')
check("aufgabe_zustand: ausdrueckliches fehlt bleibt fehlt",
      _aufgabe_echt() == ("fehlt", None))
ps_roh(ag, 0, '{"z":"Ready","e":3010,"s":"S-1-5-18"}')
check("aufgabe_zustand: SYSTEM-Aufgabe liefert Zustand und Ergebnis",
      _aufgabe_echt() == ("Ready", 3010), _aufgabe_echt())
ps_roh(ag, 0, '{"z":"Ready","e":0,"s":"S-1-5-21-1-2-3-1001"}')
check("aufgabe_zustand: Aufgabe eines anderen Kontos ist fremd",
      _aufgabe_echt()[0] == "fremd", _aufgabe_echt())
_az = ps_roh(ag, 0, '{"z":"Ready","e":0,"s":"S-1-5-18"}')
_aufgabe_echt()
check("aufgabe_zustand: nur im Wurzelordner der Aufgabenplanung, mit SID",
      "-TaskPath '\\'" in _az[0] and "SecurityIdentifier" in _az[0], _az[0][:300])
ps_ersatz(ag, M2_ACL)


# installation_abschliessen
def aufgabe(modul, zustand, ergebnis):
    def aufgabe_zustand():
        return zustand, ergebnis
    modul.aufgabe_zustand = aufgabe_zustand


def neu_starten(art="upgrade"):
    shutil.rmtree(ziel_ag)
    ziel_ag.mkdir()
    ag.run = _Lauf()
    ag.installation_starten(4711, art, MSI_AG, ERK_STAND, ziel_ag)
    (ziel_ag / "msiexec.log").write_text("Zeile 1\nProdukt: CO-37 Agent -- fertig\n")


ag.bundled_stand = lambda *a, **k: {"python": "3.14.10",
                                    "packages": {"certifi": "2026.10.23"}}
ag.laufzeit_pruefen = lambda *a, **k: {"zustand": "ok"}

neu_starten()
aufgabe(ag, "Running", 267009)
try:
    ag.installation_abschliessen(ziel_ag)
    _ende = None
except SystemExit as exc:
    _ende = exc.code
check("Aufgabe laeuft noch: Agent beendet sich (haelt sonst Dateien)", _ende == 0, _ende)
check("... nichts entfernt", (ziel_ag / "auftrag.json").exists()
      and (ziel_ag / "co37-agent-0.52.0.msi").exists())

_auf = _json.loads((ziel_ag / "auftrag.json").read_text())
_auf["angelegt"] = time.time() - 21 * 60
(ziel_ag / "auftrag.json").write_text(_json.dumps(_auf))
lauf_h = _Lauf()
ag.run = lauf_h
try:
    b = ag.installation_abschliessen(ziel_ag) or {}
except SystemExit:          # sonst endete dieses Skript mit 0
    b = {"beendet": True}
check("Aufgabe laeuft ueber 20 Minuten: beendet, failed",
      b.get("state") == "failed" and "20 Minuten" in (b.get("error") or "")
      and any("/End" in c for c in lauf_h.liste)
      and not (ziel_ag / "auftrag.json").exists(), (b, lauf_h.liste))

neu_starten()
aufgabe(ag, "unbekannt", None)
check("Zustand unbekannt: kein Bericht, nichts entfernt",
      ag.installation_abschliessen(ziel_ag) is None
      and (ziel_ag / "auftrag.json").exists())

neu_starten()
aufgabe(ag, "fremd", 0)
lauf_f = _Lauf()
ag.run = lauf_f
b = ag.installation_abschliessen(ziel_ag) or {}
check("fremde Aufgabe gleichen Namens: failed, fremde Aufgabe bleibt",
      b.get("state") == "failed" and not any("/Delete" in c for c in lauf_f.liste)
      and not (ziel_ag / "auftrag.json").exists(), (b, lauf_f.liste))

neu_starten()
aufgabe(ag, "Ready", 0)
lauf4 = _Lauf()
ag.run = lauf4
b = ag.installation_abschliessen(ziel_ag) or {}
check("Stand passt: Bericht done", b.get("state") == "done" and b.get("job_id") == 4711, b)
check("... Aufgabe, MSI und Markierung entfernt, Protokoll bleibt",
      any("/Delete" in c for c in lauf4.liste)
      and not (ziel_ag / "auftrag.json").exists()
      and not (ziel_ag / "co37-agent-0.52.0.msi").exists()
      and (ziel_ag / "msiexec.log").exists(), lauf4.liste)
check("danach nichts mehr zu tun", ag.installation_abschliessen(ziel_ag) is None)

neu_starten()
aufgabe(ag, "Ready", 0)
ag.bundled_stand = lambda *a, **k: {"python": "3.14.9", "packages": {"certifi": "1"}}
b = ag.installation_abschliessen(ziel_ag) or {}
check("Stand passt nicht: failed mit Protokollende",
      b.get("state") == "failed" and "fertig" in (b.get("error") or ""), b)
ag.bundled_stand = lambda *a, **k: {"python": "3.14.10",
                                    "packages": {"certifi": "2026.10.23"}}

ag.boot_time = lambda: 1000.0
neu_starten()
check("Markierung traegt den Systemstart",
      _json.loads((ziel_ag / "auftrag.json").read_text()).get("boot") == 1000.0)
aufgabe(ag, "Ready", 3010)
ag.boot_time = lambda: 5000.0
b = ag.installation_abschliessen(ziel_ag) or {}
check("3010, aber inzwischen neu gestartet: Stand geprueft, keine Neustartmarke",
      b.get("state") == "done" and b.get("reboot_required") is False
      and not (ziel_ag / "neustart-ausstehend.json").exists(), b)
ag.boot_time = lambda: 1000.0

neu_starten()
aufgabe(ag, "Ready", 3010)
ag.bundled_stand = lambda *a, **k: {"python": "3.14.9", "packages": {}}
b = ag.installation_abschliessen(ziel_ag) or {}
check("3010: done mit Neustart ausstehend, ohne Standvergleich",
      b.get("state") == "done" and b.get("reboot_required") is True
      and "Neustart" in str(b.get("result")), b)
check("... und eine Neustartmarke fuer die Neustartgruende",
      (ziel_ag / "neustart-ausstehend.json").exists())
ag.bundled_stand = lambda *a, **k: {"python": "3.14.10",
                                    "packages": {"certifi": "2026.10.23"}}

for code_msi in (1603, 1641, 267011):
    neu_starten()
    aufgabe(ag, "Ready", code_msi)
    b = ag.installation_abschliessen(ziel_ag) or {}
    check(f"Ergebnis {code_msi}: failed mit dem Wert",
          b.get("state") == "failed" and str(code_msi) in (b.get("error") or ""), b)

neu_starten()
(ziel_ag / "auftrag.json").write_text("{kaputt")
aufgabe(ag, "Ready", 0)
b = ag.installation_abschliessen(ziel_ag)
check("kaputte Markierung: kein Absturz, Markierung entfernt",
      not (ziel_ag / "auftrag.json").exists(), b)

# Neustartgrund aus der Marke
(ziel_ag / "neustart-ausstehend.json").write_text(_json.dumps({"boot": 1000.0}))
ag.boot_time = lambda: 1000.0
check("Marke vom selben Systemstart: starker Grund co37_install",
      ag.install_neustart_grund(ziel_ag) == "co37_install"
      and "co37_install" not in ag.WEAK_REBOOT_REASONS)
ag.boot_time = lambda: 2000.0
check("nach einem Neustart: kein Grund, Marke entfernt",
      ag.install_neustart_grund(ziel_ag) is None
      and not (ziel_ag / "neustart-ausstehend.json").exists())

# K1: nach 0 muss die Registry genau die Fassung des Auftrags nennen
_ps_alt2 = ag.powershell
for _antwort, _soll, _text in (('["0.52.0"]', "done", "genau die Auftragsfassung"),
                               ('["0.51.2"]', "failed", "alte Fassung"),
                               ('["0.52.0", "0.51.2"]', "failed", "zwei Produkte")):
    ag.powershell = _ps_alt2
    neu_starten()
    aufgabe(ag, "Ready", 0)
    ps_registry(_antwort)
    b = ag.installation_abschliessen(ziel_ag) or {}
    check(f"nach 0, Registry {_text}: {_soll}", b.get("state") == _soll, b)
ag.powershell = _ps_alt2

# K2: unlesbare Startzeit - die Marke verfaellt nach 7 Tagen
(ziel_ag / "neustart-ausstehend.json").write_text(_json.dumps({"boot": 1000.0}))
ag.boot_time = lambda: 0.0
_m = ziel_ag / "neustart-ausstehend.json"
_t = time.time() - 6 * 86400
os.utime(_m, (_t, _t))
check("Startzeit unlesbar, Marke 6 Tage alt: Grund bleibt",
      ag.install_neustart_grund(ziel_ag) == "co37_install")
_t = time.time() - 8 * 86400
os.utime(_m, (_t, _t))
check("Startzeit unlesbar, Marke 8 Tage alt: verfallen und entfernt",
      ag.install_neustart_grund(ziel_ag) is None and not _m.exists())
ag.boot_time = lambda: 1000.0

# N2: gesperrtes MSI beim Aufraeumen - der Bericht geht trotzdem
neu_starten()
aufgabe(ag, "Ready", 0)
_unlink_echt = Path.unlink


def _msi_gesperrt(self, *a, **k):
    if self.suffix == ".msi":
        raise PermissionError(13, "Die Datei wird von einem anderen Prozess verwendet")
    return _unlink_echt(self, *a, **k)


Path.unlink = _msi_gesperrt
try:
    try:
        b = ag.installation_abschliessen(ziel_ag) or {}
        _fehler = None
    except Exception as exc:  # noqa: BLE001
        b, _fehler = {}, f"{type(exc).__name__}: {exc}"
finally:
    Path.unlink = _unlink_echt
check("gesperrtes MSI: Bericht wird trotzdem gebildet",
      _fehler is None and b.get("state") == "done", _fehler or b)
check("... und die Markierung ist weg (kein zweiter Abschluss)",
      not (ziel_ag / "auftrag.json").exists())

# N2: Neustartmarke nicht schreibbar - der Bericht geht trotzdem
neu_starten()
aufgabe(ag, "Ready", 3010)
_schreibe_echt = ag._schreibe_ersetzend


def _marke_scheitert(pfad, daten):
    if Path(pfad).name == "neustart-ausstehend.json":
        raise OSError(28, "Kein Speicherplatz")
    return _schreibe_echt(pfad, daten)


ag._schreibe_ersetzend = _marke_scheitert
try:
    try:
        b = ag.installation_abschliessen(ziel_ag) or {}
        _fehler = None
    except Exception as exc:  # noqa: BLE001
        b, _fehler = {}, f"{type(exc).__name__}: {exc}"
finally:
    ag._schreibe_ersetzend = _schreibe_echt
check("Neustartmarke nicht schreibbar: Bericht done mit Neustart",
      _fehler is None and b.get("state") == "done" and b.get("reboot_required") is True,
      _fehler or b)

quelle_a = (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8")
_hj = quelle_a[quelle_a.find("def handle_job"):]
_hj = _hj[:_hj.find("\ndef ", 10)]
check("handle_job kennt install", 'job_type == "install"' in _hj)
_mn = quelle_a[quelle_a.find("\ndef main():"):]
check("main() schliesst eine Installation vor dem ersten Heartbeat ab",
      0 < _mn.find("installation_abschliessen()") < _mn.find("while True"))
_rr = quelle_a[quelle_a.find("def reboot_reasons"):]
check("reboot_reasons() nimmt install_neustart_grund() auf",
      "install_neustart_grund(" in _rr[:_rr.find("\ndef ", 10)])

# ----------------------------------------------------------------------
print()
print("Alle Pruefungen bestanden." if not fails
      else f"{fails} Pruefung(en) fehlgeschlagen.")
print("Reihe vollstaendig")
sys.exit(1 if fails else 0)
