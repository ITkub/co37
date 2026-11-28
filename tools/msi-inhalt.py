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

Dazu die TABELLEN des MSI: msiexec /a packt nur Dateien aus und fuehrt
weder CustomAction noch Sequenzen aus. Genau dort koennte ein
kompromittierter Baurechner SYSTEM-Code unterbringen (eine weitere
CustomAction, eine DLL im Binary-Stream, eine geaenderte RegisterTask-
Zeile), und die Dateipruefung saehe nichts. Deshalb werden die
sicherheitsrelevanten Tabellen, die Tabellenliste, die Streams und die
Storages exakt gegen packaging/msi-tabellen.json verglichen. Gemessen am
2026-11-28: zwei Bauten desselben Commits sind dort gleich bis auf den
ProductCode, der bei jedem Bau neu entsteht.

Einzige Ausnahme bei den Dateien: RECORD in einem *.dist-info-Ordner. pip schreibt dort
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
from urllib.parse import unquote

HIER = Path(__file__).resolve().parent
PROJEKT = HIER.parent
MSIEXEC = r"C:\Windows\System32\msiexec.exe"
ZIEL = "CO37"
SOLL_TABELLEN = PROJEKT / "packaging" / "msi-tabellen.json"
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
_GUID = re.compile(r"\{[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\}")

# Tabellen mit Datenstrom-Spalte: ausgelesen wird nur der Name.
_NUR_NAME = {"Binary", "Icon"}

# Liest das MSI ueber die COM-Schnittstelle von Windows Installer, ohne
# es auszufuehren. Jede Zeile ein Eintrag, Felder URL-kodiert:
#   T <tabelle> | Z <tabelle> <feld>... | S <stream> | G <storage> | ENDE
_PS_TABELLEN = r"""
$ErrorActionPreference = 'Stop'
$i = New-Object -ComObject WindowsInstaller.Installer
function M($o, $n, $a) { $o.GetType().InvokeMember($n, 'InvokeMethod', $null, $o, $a) }
function G($o, $n, $a) { $o.GetType().InvokeMember($n, 'GetProperty', $null, $o, $a) }
$db = M $i 'OpenDatabase' @($env:CO37_MSI, 0)
function Zeilen($sql) {
  $v = M $db 'OpenView' @($sql); M $v 'Execute' $null | Out-Null
  $n = G (G $v 'ColumnInfo' @(0)) 'FieldCount' $null
  $erg = New-Object System.Collections.ArrayList
  while ($true) {
    $r = M $v 'Fetch' $null
    if ($r -eq $null) { break }
    $f = @(); for ($k = 1; $k -le $n; $k++) { $f += [uri]::EscapeDataString([string](G $r 'StringData' @($k))) }
    [void]$erg.Add(($f -join "`t"))
  }
  M $v 'Close' $null | Out-Null
  return ,$erg
}
$namen = Zeilen 'SELECT `Name` FROM `_Tables`'
foreach ($t in $namen) { "T`t$t" }
foreach ($t in $namen) {
  $tn = [uri]::UnescapeDataString($t)
  if (@('Binary','Icon') -contains $tn) { $sql = "SELECT ``Name`` FROM ``$tn``" } else { $sql = "SELECT * FROM ``$tn``" }
  foreach ($z in (Zeilen $sql)) { "Z`t$t`t$z" }
}
foreach ($s in (Zeilen 'SELECT `Name` FROM `_Streams`')) { "S`t$s" }
foreach ($s in (Zeilen 'SELECT `Name` FROM `_Storages`')) { "G`t$s" }
'ENDE'
"""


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


def tabellen_aus_ausgabe(text: str) -> dict:
    """Ausgabe von _PS_TABELLEN als {tabellen, zeilen, streams, storages}."""
    zeilen = [z.rstrip("\r") for z in text.split("\n")]
    if "ENDE" not in zeilen:
        raise ValueError("Auslesen der Tabellen nicht vollstaendig (keine ENDE-Zeile)")
    erg = {"tabellen": [], "zeilen": {}, "streams": [], "storages": []}
    for z in zeilen:
        teile = z.split("\t")
        art = teile[0]
        if art == "T" and len(teile) == 2:
            name = unquote(teile[1])
            erg["tabellen"].append(name)
            erg["zeilen"].setdefault(name, [])
        elif art == "Z" and len(teile) >= 3:
            erg["zeilen"].setdefault(unquote(teile[1]), []).append(
                [unquote(f) for f in teile[2:]])
        elif art == "S" and len(teile) == 2:
            erg["streams"].append(unquote(teile[1]))
        elif art == "G" and len(teile) == 2:
            erg["storages"].append(unquote(teile[1]))
    erg["tabellen"].sort()
    return erg


def tabellen_lesen(msi: Path) -> dict:
    """Tabellen, Streams und Storages des MSI ueber COM (nur Windows)."""
    import os
    umgebung = dict(os.environ, CO37_MSI=str(msi))
    r = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass", "-Command", _PS_TABELLEN],
                       capture_output=True, text=True, env=umgebung)
    if r.returncode != 0:
        raise ValueError(f"Tabellen nicht lesbar: {(r.stdout + r.stderr).strip()[-300:]}")
    return tabellen_aus_ausgabe(r.stdout)


def _normalisieren(ist: dict, version: str) -> tuple[dict, list[str]]:
    """Ersetzt die Werte, die je Bau oder Version wechseln, durch Platzhalter."""
    meldungen = []
    zeilen = {}
    for name, liste in ist.get("zeilen", {}).items():
        neu = []
        for r in liste:
            r = list(r)
            if name == "Property" and len(r) == 2:
                if r[0] == "ProductCode":
                    if not _GUID.fullmatch(r[1]):
                        meldungen.append(f"Property ProductCode ist keine GUID: {r[1][:40]}")
                    r[1] = "{GUID}"
                elif r[0] == "ProductVersion":
                    if r[1] != version:
                        meldungen.append(f"Property ProductVersion ist {r[1][:20]}, erwartet {version}")
                    r[1] = "{VERSION}"
            elif name == "Upgrade" and len(r) >= 3 and r[2] == version:
                r[2] = "{VERSION}"
            elif name == "Media" and len(r) >= 2 and r[1].isdigit():
                r[1] = "{ANZAHL}"
            neu.append(r)
        zeilen[name] = sorted(neu)
    return dict(ist, zeilen=zeilen), meldungen


def tabellen_vergleichen(ist: dict, soll: dict, version: str) -> list[str]:
    """
    Exakter Vergleich gegen den Sollstand. Gemeldet wird jede fremde oder
    fehlende Tabelle, jede abweichende Zeile in einer gepruefften Tabelle,
    jeder fremde Stream und jedes Storage.
    """
    ist, meldungen = _normalisieren(ist, version)
    for name in sorted(set(ist.get("tabellen", [])) - set(soll["tabellen"])):
        meldungen.append(f"fremde Tabelle: {name}")
    for name in sorted(set(soll["tabellen"]) - set(ist.get("tabellen", []))):
        meldungen.append(f"Tabelle fehlt: {name}")
    for name, erwartet in sorted(soll["zeilen"].items()):
        vorhanden = ist["zeilen"].get(name)
        if vorhanden is None:
            meldungen.append(f"Tabelle {name} nicht gelesen")
            continue
        for r in vorhanden:
            if r not in erwartet:
                meldungen.append(f"{name}: fremde Zeile {r}")
        for r in erwartet:
            if r not in vorhanden:
                meldungen.append(f"{name}: fehlende Zeile {r}")
    for s in sorted(set(ist.get("streams", [])) - set(soll["streams"])):
        if not s.startswith("\x05"):          # Zusammenfassung, kein Inhalt
            meldungen.append(f"fremder Stream: {s}")
    for s in sorted(set(soll["streams"]) - set(ist.get("streams", []))):
        meldungen.append(f"Stream fehlt: {s}")
    for s in ist.get("storages", []):
        meldungen.append(f"Storage im MSI (eingebettete Transformation?): {s}")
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
    try:
        version = _auszug(msi, auszug, arbeit / "auszug.log")
    except ValueError as exc:
        return [str(exc)], ""
    fehler = _referenz_bauen(referenz)
    if fehler:
        return [fehler], version
    meldungen = vergleiche(auszug, referenz, agent_py, release_key)
    try:
        soll = json.loads(SOLL_TABELLEN.read_text(encoding="utf-8"))
        meldungen += tabellen_vergleichen(tabellen_lesen(msi), soll, version)
    except (OSError, ValueError, KeyError) as exc:
        meldungen.append(f"Tabellen nicht gepruefft: {exc}")
    return meldungen, version


def _auszug(msi: Path, ziel: Path, protokoll: Path) -> str:
    """msiexec /a in ziel; Rueckgabe ProductVersion aus dem Protokoll."""
    r = subprocess.run(auszug_befehl(msi.resolve(), ziel, protokoll),
                       capture_output=True)
    if r.returncode != 0:
        raise ValueError(f"msiexec /a endete mit {r.returncode}")
    return msi_version(protokoll)


def _referenz_bauen(ziel: Path) -> str:
    """build_msi.py --nur-nutzlast; Rueckgabe Fehlertext oder ''."""
    r = subprocess.run([sys.executable, str(PROJEKT / "packaging" / "build_msi.py"),
                        "--nur-nutzlast", str(ziel)], capture_output=True, text=True)
    if r.returncode != 0:
        return f"Referenz liess sich nicht bauen: {(r.stdout + r.stderr).strip()[-300:]}"
    return ""


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--tabellen-zeigen":
        # Fuer die Durchsicht, wenn sich das WiX-Geruest aendert: zeigt den
        # Stand so, wie er in packaging/msi-tabellen.json stuende. Bewusst
        # kein Schreiben - der Sollstand wird gelesen, bevor er gilt.
        msi = Path(sys.argv[2])
        ist, _ = _normalisieren(tabellen_lesen(msi), "?")
        print(json.dumps(ist, ensure_ascii=False, indent=1, sort_keys=True))
        return
    if len(sys.argv) != 2:
        sys.exit("Aufruf: python tools/msi-inhalt.py <datei.msi>\n"
                 "       python tools/msi-inhalt.py --tabellen-zeigen <datei.msi>")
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
