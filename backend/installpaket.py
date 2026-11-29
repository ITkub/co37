"""
CO-37 - signierte Erklaerung zum Windows-Agentenpaket.

Der Installationsweg (B-2026-11-17-01) bringt das MSI auf bestehende
Windows-Hosts. Ein Installer, den SYSTEM ausfuehrt, ist beliebiger Code;
er kommt deshalb nur mit der Signatur des Herausgebers auf einen Host.

Die ZIP-Signatur prueft der Server. Der Agent sieht das ZIP nie und
braucht zu seiner Datei einen eigenen Beweis - dasselbe Muster wie
agent.py und agent.py.sig. Signiert wird nicht das MSI, sondern eine
kurze Erklaerung, die den SHA-256 des MSI nennt und dazu den Stand, den
es mitbringt (Python-Fassung und Bibliotheken). Damit laesst sich ein
altes, echt signiertes Paket nicht als neues ausgeben, und der Agent
weiss nach der Installation, was er vorfinden muss.

Format, exakt so (UTF-8, LF, mit abschliessendem LF, ohne CR):

    format=co37-install-v1
    datei=co37-agent-<version>.msi
    version=<x.y.z>
    sha256=<64 Hexstellen, klein>
    python=<x.y.z>
    paket=<name>==<fassung>        (je Bibliothek, nach Name sortiert)

Signaturdatei: eine Zeile "v1 ed25519 <base64url>" mit LF. Signiert
werden die BYTES der Erklaerung - nicht ihr SHA-256 wie bei ZIP und
agent.py. Die Erklaerung ist klein, und es gibt keinen Grund, eine
zweite Darstellung dazwischenzuschieben.

"v1" und "ed25519" sind der Anschluss fuer ein spaeteres zweites
Verfahren (TR-02102-1: Upgradepfad auf quantensichere Signaturen). Heute
wird genau eine Signatur akzeptiert, und nur diese.

Der Agent kann dieses Modul nicht importieren - agent.py ist eine
einzelne Datei. Er bildet lies_erklaerung() nach; die Pruefreihe
installationsweg verlangt, dass beide dieselben Faelle gleich
entscheiden.
"""

import base64
import re

FORMAT = "co37-install-v1"
MAX_BYTES = 4096

_VERSION = re.compile(r"\d+\.\d+\.\d+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PAKET = re.compile(r"([a-z0-9][a-z0-9._-]*)==([0-9A-Za-z.+!-]+)")

# Reihenfolge ist Teil des Formats. paket= folgt am Ende, beliebig oft.
_SCHLUESSEL = ("format", "datei", "version", "sha256", "python")


def _pruefe_werte(datei: str, version: str, sha256: str, python: str,
                  pakete: dict) -> None:
    if not _VERSION.fullmatch(version):
        raise ValueError(f"version hat nicht die Form x.y.z: {version!r}")
    if datei != f"co37-agent-{version}.msi":
        raise ValueError(f"datei passt nicht zur version: {datei!r}")
    if not _SHA256.fullmatch(sha256):
        raise ValueError("sha256 ist keine 64-stellige Hexzahl in Kleinschrift")
    if not _VERSION.fullmatch(python):
        raise ValueError(f"python hat nicht die Form x.y.z: {python!r}")
    if not pakete:
        raise ValueError("keine Bibliotheken genannt")
    for name, fassung in pakete.items():
        if not _PAKET.fullmatch(f"{name}=={fassung}"):
            raise ValueError(f"Bibliothek hat keine gueltige Form: "
                             f"{name!r}=={fassung!r}")


def schreibe_erklaerung(datei: str, version: str, sha256: str, python: str,
                        pakete: dict) -> bytes:
    """Erzeugt die Erklaerung. Prueft dieselben Regeln wie das Lesen."""
    _pruefe_werte(datei, version, sha256, python, pakete)
    zeilen = [f"format={FORMAT}", f"datei={datei}", f"version={version}",
              f"sha256={sha256}", f"python={python}"]
    zeilen += [f"paket={n}=={pakete[n]}" for n in sorted(pakete)]
    roh = ("\n".join(zeilen) + "\n").encode("utf-8")
    if len(roh) > MAX_BYTES:
        raise ValueError(f"Erklaerung waere {len(roh)} Byte, erlaubt {MAX_BYTES}")
    return roh


def lies_erklaerung(roh: bytes) -> dict:
    """
    Liest die Erklaerung streng. Jede Abweichung vom Format ist eine
    Ablehnung (ValueError) - gelesen wird erst NACH der Signaturpruefung,
    aber was gelesen wird, steuert spaeter eine Installation als SYSTEM.
    """
    if not isinstance(roh, (bytes, bytearray)):
        raise ValueError("Erklaerung ist keine Bytefolge")
    if len(roh) > MAX_BYTES:
        raise ValueError(f"Erklaerung ist groesser als {MAX_BYTES} Byte")
    if not roh:
        raise ValueError("Erklaerung ist leer")
    if b"\r" in roh:
        raise ValueError("Erklaerung enthaelt CR")
    if not roh.endswith(b"\n"):
        raise ValueError("Erklaerung endet nicht mit LF")
    try:
        text = bytes(roh).decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Erklaerung ist kein UTF-8") from None

    zeilen = text[:-1].split("\n")
    if len(zeilen) < len(_SCHLUESSEL) + 1:
        raise ValueError("Erklaerung ist unvollstaendig")

    werte = {}
    for erwartet, zeile in zip(_SCHLUESSEL, zeilen):
        schluessel, _, wert = zeile.partition("=")
        if schluessel != erwartet:
            raise ValueError(f"erwartet {erwartet}=, gefunden {zeile[:40]!r}")
        werte[schluessel] = wert
    if werte["format"] != FORMAT:
        raise ValueError(f"unbekanntes Format: {werte['format'][:40]!r}")

    pakete = {}
    for zeile in zeilen[len(_SCHLUESSEL):]:
        schluessel, _, wert = zeile.partition("=")
        if schluessel != "paket":
            raise ValueError(f"unerwartete Zeile: {zeile[:40]!r}")
        treffer = _PAKET.fullmatch(wert)
        if not treffer:
            raise ValueError(f"Bibliothek hat keine gueltige Form: {wert[:40]!r}")
        name, fassung = treffer.groups()
        if name in pakete:
            raise ValueError(f"Bibliothek doppelt: {name}")
        pakete[name] = fassung
    if list(pakete) != sorted(pakete):
        raise ValueError("Bibliotheken sind nicht nach Name sortiert")

    _pruefe_werte(werte["datei"], werte["version"], werte["sha256"],
                  werte["python"], pakete)
    return {"datei": werte["datei"], "version": werte["version"],
            "sha256": werte["sha256"], "python": werte["python"],
            "pakete": pakete}


def _unb64(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("Signatur ist kein base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def pruefe_signatur(roh: bytes, sig_zeile: str, pub) -> None:
    """
    Prueft die Signaturzeile gegen die Bytes der Erklaerung.
    pub: Ed25519PublicKey. Wirft ValueError bei jeder Ablehnung.
    """
    from cryptography.exceptions import InvalidSignature

    if not isinstance(sig_zeile, str) or not sig_zeile.endswith("\n") \
            or sig_zeile.count("\n") != 1 or "\r" in sig_zeile:
        raise ValueError("Signaturdatei ist nicht genau eine Zeile mit LF")
    teile = sig_zeile[:-1].split(" ")
    if len(teile) != 3:
        raise ValueError("Signaturzeile hat nicht drei Teile")
    kennung, verfahren, wert = teile
    if kennung != "v1":
        raise ValueError(f"unbekannte Formatkennung: {kennung[:10]!r}")
    if verfahren != "ed25519":
        raise ValueError(f"unbekanntes Verfahren: {verfahren[:20]!r}")
    try:
        signatur = _unb64(wert)
    except (ValueError, TypeError):
        raise ValueError("Signatur ist beschaedigt") from None
    try:
        pub.verify(signatur, bytes(roh))
    except InvalidSignature:
        raise ValueError("Signatur passt nicht zur Erklaerung") from None
