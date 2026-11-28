"""
CO-37 - Inhalt eines Agent-MSI gegen seine Quellen pruefen.

Nur fuer den Herausgeber, auf dem Signierrechner (Windows). Gehoert nicht
ins Paket (F-45 nimmt tools/ aus dem ZIP).

Das MSI entsteht auf dem Baurechner, weil wixl nur unter Linux laeuft.
Auf dem Baurechner laeuft aber auch das Backend - er ist kein
Vertrauensanker. Die Signatur des Herausgebers beglaubigt deshalb nur,
was hier vorher geprueft wurde, und geprueft wird alles:

  - jede Datei der Laufzeit gegen eine hier nachgebaute Nutzlast
    (packaging/build_msi.py --nur-nutzlast: Embeddable gegen PY_SHA256,
    Bibliotheken gegen die gepinnten Hashes);
  - agent.py und release_key.pub byte-gleich mit dem Arbeitsstand;
  - install_task.py und uninstall_task.py gleich den Vorlagen in
    build_msi.py;
  - laufzeit.json neu berechnet ueber den Auszug selbst;
  - keine Datei, die in keiner dieser Quellen vorkommt.

Einzige Ausnahme: RECORD in einem *.dist-info-Ordner. pip schreibt dort
Pfade und Hashes der Bauplattform hinein (am 2026-11-28 im Paket 0.51.7
gemessen). Die Datei ist reiner Text und wird nie ausgefuehrt.

Ausgepackt wird mit "msiexec /a" (administrativer Auszug). Das geht ohne
Administratorrechte und ohne Zusatzwerkzeug (gemessen am 2026-11-28).

    python tools/msi-inhalt.py co37-agent-0.52.0.msi
"""

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HIER = Path(__file__).resolve().parent
PROJEKT = HIER.parent
MSIEXEC = r"C:\Windows\System32\msiexec.exe"
ZIEL = "CO37"


def _build_msi():
    spec = importlib.util.spec_from_file_location(
        "co37_build_msi_inhalt", PROJEKT / "packaging" / "build_msi.py")
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


def _erlaubt_abweichend(rel: tuple) -> bool:
    """Genau eine Datei namens RECORD direkt in einem *.dist-info-Ordner."""
    return len(rel) >= 2 and rel[-1] == "record" and rel[-2].endswith(".dist-info")


def _dateien(wurzel: Path) -> dict:
    """Relativer Pfad (klein, als Tupel) -> echter Pfad. Nur Dateien."""
    gefunden = {}
    for pfad in wurzel.rglob("*"):
        if pfad.is_file() or pfad.is_symlink():
            rel = tuple(t.lower() for t in pfad.relative_to(wurzel).parts)
            gefunden[rel] = pfad
    return gefunden


def _agent_version(agent_py: Path) -> str:
    for zeile in agent_py.read_text(encoding="utf-8").splitlines():
        if zeile.startswith("AGENT_VERSION"):
            return zeile.split("=", 1)[1].strip().strip("\"'")
    raise ValueError(f"AGENT_VERSION nicht in {agent_py}")


def vergleiche(auszug: Path, referenz: Path, agent_py: Path,
               release_key: Path) -> list[str]:
    """
    auszug: TARGETDIR von msiexec /a (enthaelt CO37/ und die Admin-MSI).
    referenz: Verzeichnis von build_msi.py --nur-nutzlast (enthaelt python/).
    Rueckgabe: Abweichungen, leer heisst gleich.
    """
    bm = _build_msi()
    meldungen = []
    paket = auszug / ZIEL

    for pfad in sorted(auszug.iterdir()):
        if pfad.name == ZIEL and pfad.is_dir():
            continue
        if pfad.is_file() and not pfad.is_symlink() and pfad.suffix.lower() == ".msi":
            continue  # die Kopie des administrativen Abbilds
        meldungen.append(f"fremde Datei: {pfad.name}")
    if not paket.is_dir():
        return meldungen + [f"fehlt: {ZIEL}/"]

    soll = {}
    for rel, pfad in _dateien(referenz / "python").items():
        soll[("python",) + rel] = pfad.read_bytes()
    soll[("agent.py",)] = agent_py.read_bytes()
    soll[("release_key.pub",)] = release_key.read_bytes()
    soll[("install_task.py",)] = bm.TASK_SCRIPT.encode("utf-8")
    soll[("uninstall_task.py",)] = bm.UNINSTALL_SCRIPT.encode("utf-8")

    ist = _dateien(paket)
    for rel in sorted(set(ist) - set(soll) - {("laufzeit.json",)}):
        meldungen.append(f"fremde Datei: {'/'.join(rel)}")
    for rel in sorted(set(soll) - set(ist)):
        meldungen.append(f"fehlt: {'/'.join(rel)}")
    for rel in sorted(set(soll) & set(ist)):
        if _erlaubt_abweichend(rel):
            continue
        pfad = ist[rel]
        if pfad.is_symlink() or pfad.read_bytes() != soll[rel]:
            meldungen.append(f"abweichend: {'/'.join(rel)}")

    lz = paket / "laufzeit.json"
    if not lz.is_file():
        meldungen.append("fehlt: laufzeit.json")
    else:
        erwartet = bm.laufzeit_liste(paket / "python", _agent_version(agent_py))
        try:
            vorhanden = json.loads(lz.read_text(encoding="utf-8"))
        except ValueError:
            vorhanden = None
        if vorhanden != erwartet:
            meldungen.append("abweichend: laufzeit.json (beschreibt nicht den "
                             "Inhalt des Pakets)")
    return meldungen


def msi_version(protokoll: Path) -> str:
    """ProductVersion aus dem Protokoll von msiexec /a (UTF-16)."""
    roh = protokoll.read_bytes()
    text = roh.decode("utf-16") if roh[:2] in (b"\xff\xfe", b"\xfe\xff") \
        else roh.decode("utf-8", "replace")
    treffer = re.findall(r"^Property\(S\): ProductVersion = (.*?)\r?$", text,
                         re.MULTILINE)
    if not treffer:
        raise ValueError("ProductVersion steht nicht im Protokoll")
    wert = treffer[-1]
    if not re.fullmatch(r"\d+\.\d+\.\d+", wert):
        raise ValueError(f"ProductVersion hat nicht die Form x.y.z: {wert[:40]!r}")
    return wert


def auszug_befehl(msi: Path, ziel: Path, protokoll: Path) -> list[str]:
    return [MSIEXEC, "/a", str(msi), "/qn", f"TARGETDIR={ziel}",
            "/L*v", str(protokoll)]


def pruefe_msi(msi: Path, agent_py: Path,
               release_key: Path) -> tuple[list[str], str]:
    """
    Packt das MSI administrativ aus, baut die Referenz nach und vergleicht.
    Rueckgabe: (Abweichungen, ProductVersion). Nur unter Windows.
    """
    arbeit = Path(tempfile.mkdtemp(prefix="co37-msi-"))
    auszug, referenz = arbeit / "auszug", arbeit / "referenz"
    auszug.mkdir()
    protokoll = arbeit / "auszug.log"
    r = subprocess.run(auszug_befehl(msi.resolve(), auszug, protokoll),
                       capture_output=True)
    if r.returncode != 0:
        return [f"msiexec /a endete mit {r.returncode}"], ""
    version = msi_version(protokoll)
    r = subprocess.run([sys.executable, str(PROJEKT / "packaging" / "build_msi.py"),
                        "--nur-nutzlast", str(referenz)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return [f"Referenz liess sich nicht bauen: "
                f"{(r.stdout + r.stderr).strip()[-300:]}"], version
    return vergleiche(auszug, referenz, agent_py, release_key), version


def main():
    if len(sys.argv) != 2:
        sys.exit("Aufruf: python tools/msi-inhalt.py <datei.msi>")
    abweichungen, version = pruefe_msi(
        Path(sys.argv[1]), PROJEKT / "agent" / "agent.py",
        PROJEKT / "backend" / "release_key.pub")
    print(f"ProductVersion: {version or '?'}")
    for zeile in abweichungen:
        print(f"  {zeile}")
    if abweichungen:
        sys.exit(f"{len(abweichungen)} Abweichung(en) - das Paket wird nicht signiert.")
    print("Inhalt stimmt mit den Quellen ueberein.")


if __name__ == "__main__":
    main()
