"""
CO-37 - Paketmanager: apt, zypper, dnf, yum.

DER ANLASS

Der Agent sollte auch Red Hat und SUSE bedienen. Beim Nachsehen stand
dort weniger, als die Dateien vermuten liessen:

  * SUSE war gar nicht unterstuetzt. Der einzige zypper-Aufruf im
    ganzen Agenten stand in der Neustartpruefung und lautete

        code, _ = run(["zypper", "ps", "-s"], timeout=180)

    Das Ergebnis wurde verworfen. Der Aufruf entschied nichts, kostete
    aber bis zu drei Minuten - und 'zypper ps' beantwortet ohnehin eine
    andere Frage (welche PROZESSE ersetzte Dateien offen halten), nicht
    die nach einem Neustart.

  * Der Kernelvergleich rief 'dpkg --compare-versions' auf. Auf einer
    RPM-Anlage gibt es das nicht, und der Rueckfall war ein
    alphabetischer Vergleich: dort steht '6.4.0-9' hinter '6.4.0-10'.

  * Die dnf-Auswertung verlangte drei Felder je Zeile. dnf bricht lange
    Paketnamen aber um - genau die fielen aus dem Scan, lautlos.

  * Und sie las die Ausgabe in der Sprache der Anlage. Auf einem
    deutschen System heisst die Kopfzeile nicht "Last metadata
    expiration check" - die Filterzeile griff nicht, und die Kopfzeile
    landete als Paket im Bericht.

WAS DIESE REIHE TUT

Sie prueft die Auswerter gegen ECHTE Ausgaben der Werkzeuge, nicht
gegen selbst erfundene Zeilen: umgebrochene dnf-Zeilen, die
Tabellenform von 'zypper list-updates', die Bloecke aus einem
Trockenlauf von 'zypper patch'. Dazu die Erkennung selbst, mit
vorgetaeuschten Werkzeugen.

Was sie NICHT kann: eine Aussage darueber, ob die Befehle auf einer
echten Anlage das tun, was hier angenommen wird. Das misst nur eine
Maschine - siehe die Test-VMs.

Braucht kein Backend und kein Netz.

    python3 tests/paketmanager-test.py
"""
import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

WURZEL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp())

fails = 0


def check(label, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print(f"{'ok    ' if ok else 'FEHLER'} {label}"
          f"{'  -> ' + str(extra) if extra else ''}")


def lade_agent():
    """agent.py als Modul, aus einem eigenen Verzeichnis mit agent.conf."""
    ordner = TMP / "agent"
    ordner.mkdir(parents=True, exist_ok=True)
    shutil.copy(WURZEL / "agent" / "agent.py", ordner / "agent.py")
    (ordner / "agent.conf").write_text("server = http://127.0.0.1:1\n",
                                       encoding="utf-8")
    spec = importlib.util.spec_from_file_location("co37agent_pm",
                                                  ordner / "agent.py")
    modul = importlib.util.module_from_spec(spec)
    sys.modules["co37agent_pm"] = modul
    spec.loader.exec_module(modul)
    return modul


agent = lade_agent()
quelle_agent = (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8")


# ======================================================================
# dnf check-update
# ======================================================================
print("--- Die Ausgabe von dnf check-update ---")

# Echte Form, mit allem, was dnf dort hineinschreibt: Kopfzeile,
# Leerzeile, ein umgebrochener langer Name, und am Ende der Abschnitt
# 'Obsoleting Packages', der keine Aktualisierungen enthaelt.
DNF_AUSGABE = """Last metadata expiration check: 0:12:31 ago on Tue 08 Sep 2026.

bash.x86_64                             5.1.8-9.el9              baseos
NetworkManager-config-server.noarch
                                        1:1.46.0-19.el9          baseos
kernel.x86_64                           5.14.0-503.el9           baseos
python3.11.x86_64                       3.11.9-7.el9             appstream
libfoo.loongarch64                      1.2-3.el9                appstream

Obsoleting Packages
grub2-tools.x86_64                      1:2.06-95.el9            baseos
    grub2-tools-minimal.x86_64          1:2.06-90.el9            @baseos
"""

zeilen = agent._dnf_zeilen(DNF_AUSGABE)
namen = [n for n, _ in zeilen]

check("die Kopfzeile zaehlt nicht als Paket",
      not any("metadata" in n for n in namen), namen)
check("bash wird gefunden", ("bash", "5.1.8-9.el9") in zeilen, zeilen)
check("und die Architektur steht nicht im Namen",
      "bash.x86_64" not in namen, namen)

# Der eigentliche Fund: ein umgebrochener Name.
check("ein umgebrochener Name geht nicht verloren",
      ("NetworkManager-config-server", "1:1.46.0-19.el9") in zeilen, zeilen)

# Und die Gegenprobe zur Architekturerkennung: '3.11' hinter 'python' ist
# keine Architektur.
check("python3.11 bleibt python3.11",
      ("python3.11", "3.11.9-7.el9") in zeilen, zeilen)

check("der Abschnitt Obsoleting Packages zaehlt nicht mit",
      not any(n.startswith("grub2") for n in namen), namen)
check("und es sind genau fuenf Pakete", len(zeilen) == 5, zeilen)

# Eine Architektur, die in keiner Liste steht, wird trotzdem
# abgeschnitten. Waere die Erkennung an eine Aufzaehlung bekannter
# Architekturen gebunden, bliebe sie hier stehen.
check("auch eine unbekannte Architektur faellt weg",
      ("libfoo", "1.2-3.el9") in zeilen, zeilen)

# Kernel weiterhin als Kernel erkennbar - daran haengt requires_reboot.
check("der Kernel ist unter seinem Namen dabei", "kernel" in namen, namen)

# Ein Name ganz ohne Punkt. In der Ausgabe von check-update kommt das
# nicht vor - die erste Spalte traegt immer 'name.arch'. Geprueft wird es
# trotzdem: sonst haengt an dieser Stelle ein Rueckgabewert, der bei
# unerwarteter Eingabe einen LEEREN Paketnamen liefert, und ein leerer
# Name faende in der Sicherheitsliste alles oder nichts.
ohne_punkt = agent._dnf_zeilen("weirdpkg    1.0-1    repo\n")
check("ein Name ohne Punkt bleibt stehen, statt leer zu werden",
      ohne_punkt == [("weirdpkg", "1.0-1")], ohne_punkt)

# Eine leere Ausgabe (dnf gibt bei 'nichts zu tun' gar nichts aus).
check("keine Ausgabe heisst keine Aktualisierung",
      agent._dnf_zeilen("") == [], agent._dnf_zeilen(""))


# ======================================================================
# zypper list-updates
# ======================================================================
print()
print("--- Die Tabelle von zypper list-updates ---")

ZYPPER_TABELLE = """S | Repository          | Name           | Current Version | Available Version | Arch
--+---------------------+----------------+-----------------+-------------------+-------
v | Update Repository   | bash           | 5.2.15-150600.1 | 5.2.21-150600.3   | x86_64
v | Update Repository   | kernel-default | 6.4.0-150600.21 | 6.4.0-150600.23   | x86_64
v | Main Repository     | glibc          | 2.38-150600.1   | 2.38-150600.4     | x86_64
"""


def zypper_zeilen(text):
    """Dieselbe Zerlegung wie in scan_zypper()."""
    ergebnis = []
    for zeile in text.splitlines():
        teile = [t.strip() for t in zeile.split("|")]
        if len(teile) != 6 or teile[0] != "v":
            continue
        ergebnis.append((teile[2], teile[4]))
    return ergebnis


tab = zypper_zeilen(ZYPPER_TABELLE)
check("drei Aktualisierungen erkannt", len(tab) == 3, tab)
check("Name und neue Version stimmen",
      ("bash", "5.2.21-150600.3") in tab, tab)
check("die Kopfzeile faellt weg",
      not any(n == "Name" for n, _ in tab), tab)
check("die Trennzeile faellt weg",
      not any(set(n) <= set("-+") for n, _ in tab if n), tab)

# Und der Grund, warum der Scan das mit LC_ALL=C liest.
check("der Agent liest die Ausgabe mit fester Sprache",
      'C_UMGEBUNG = {"LC_ALL": "C", "LANG": "C"}' in
      (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8"))


# ======================================================================
# zypper patch --dry-run --category security
# ======================================================================
print()
print("--- Welche Pakete ein Sicherheitslauf anfasst ---")

# Gekuerzt, aber Zeile fuer Zeile die ECHTE Form: gemessen am
# 2026-09-09 auf openSUSE Leap 16.0. Vier Bloecke, von denen genau EINER
# gemeint ist - und die drei anderen sehen ihm zum Verwechseln aehnlich.
ZYPPER_TROCKEN = """Refreshing service 'openSUSE'.
Loading repository data...
Reading installed packages...
Patch 'openSUSE-Leap-16.0-1314-1' is not in the specified category.
Warning: Patch 'openSUSE-Leap-16.0-1602-1' is interactive, skipping.
Resolving package dependencies...

The following 114 packages are going to be upgraded:
  NetworkManager NetworkManager-lang bind-utils bzip2 cpio curl glibc gzip
  kernel-default krb5 libcurl4 pam perl python313 util-linux vim wget

The following 26 NEW packages are going to be installed:
  libbrotlicommon1-x86-64-v3 libbz2-1-x86-64-v3 python3 python3-base

The following 60 NEW patches are going to be installed:
  openSUSE-Leap-16.0-1004 openSUSE-Leap-16.0-1005 openSUSE-Leap-16.0-1007

The following NEW pattern is going to be installed:
  x86_64_v3

114 packages to upgrade, 26 new.

Package download size:   130.7 MiB
"""

sicher = agent._zypper_block(ZYPPER_TROCKEN, agent.ZYPPER_KOPF)

check("die Pakete des Sicherheitslaufs werden gefunden",
      {"glibc", "curl", "pam"} <= sicher, sorted(sicher)[:6])
check("und zwar alle siebzehn der Kurzfassung", len(sicher) == 17,
      sorted(sicher))
check("der Kernel ist dabei", "kernel-default" in sicher, sorted(sicher))

# Die drei Bloecke, die genauso aussehen und NICHT gemeint sind. Jeder
# einzelne wuerde die Zahl der Sicherheitsupdates verfaelschen.
check("NEUE Pakete sind keine Aktualisierungen",
      "python3-base" not in sicher and "libbz2-1-x86-64-v3" not in sicher,
      sorted(sicher))
check("PATCH-Namen sind keine Pakete",
      not any(n.startswith("openSUSE-Leap") for n in sicher), sorted(sicher))
check("und ein Installationsmuster auch nicht",
      "x86_64_v3" not in sicher, sorted(sicher))

# Die Zusammenfassung am Ende steht nicht eingerueckt und gehoert
# deshalb nicht mehr zum Block.
check("die Zusammenfassung zaehlt nicht mit",
      not any(n.isdigit() or n.endswith("MiB") for n in sicher),
      sorted(sicher))

# Nichts zu tun.
check("ohne Sicherheitsupdates bleibt die Menge leer",
      agent._zypper_block("Nothing to do.\n", agent.ZYPPER_KOPF) == set())

# Und der Grund fuer LC_ALL=C, an der echten deutschen Ausgabe derselben
# Anlage: die Kopfzeile heisst dort anders, und der Auswerter faende
# NICHTS - ohne Fehler, ohne Meldung, nur mit null Sicherheitsupdates.
ZYPPER_DEUTSCH = """Paketabhaengigkeiten werden aufgeloest...

Die folgenden 114 Pakete werden aktualisiert:
  NetworkManager bind-taeutils glibc kernel-default

119 Pakete werden aktualisiert, 31 neue.
"""
check("die deutsche Ausgabe passt auf keine Kopfzeile - darum LC_ALL=C",
      agent._zypper_block(ZYPPER_DEUTSCH, agent.ZYPPER_KOPF) == set(),
      sorted(agent._zypper_block(ZYPPER_DEUTSCH, agent.ZYPPER_KOPF)))

# Die Regel "der Block beginnt an einer Kopfzeile MIT Doppelpunkt".
# Diese Zeilen sind ausdruecklich NICHT von zypper gemessen, sondern
# beschreiben die Regel selbst: eine Fliesstextzeile, die beide Woerter
# traegt und keine Aufzaehlung einleitet. Ohne den Doppelpunkt als
# Bedingung zoege der Auswerter alles Eingerueckte darunter mit herein.
NUR_FLIESSTEXT = """some packages were not upgraded because of conflicts
  siehe-die-anleitung nicht-ein-paket
"""
check("eine Fliesstextzeile ohne Doppelpunkt oeffnet keinen Block",
      agent._zypper_block(NUR_FLIESSTEXT, agent.ZYPPER_KOPF) == set(),
      sorted(agent._zypper_block(NUR_FLIESSTEXT, agent.ZYPPER_KOPF)))

# Und dass wirklich PAKETE gemeint sind, nicht irgendetwas Aktualisiertes.
# Auch das beschreibt die Regel, statt eine gemessene Ausgabe zu zeigen:
# in den Trockenlaeufen dieser Anlage werden Patches "installed", nicht
# "upgraded". Faende der Auswerter einen solchen Block trotzdem, stuenden
# Patchnamen in der Sicherheitsliste - und dort wuerde nie ein Paket
# darauf passen.
NUR_PATCHES = """The following 3 patches are going to be upgraded:
  openSUSE-Leap-16.0-1004  openSUSE-Leap-16.0-1005
"""
check("ein Block ueber PATCHES zaehlt nicht als Paketliste",
      agent._zypper_block(NUR_PATCHES, agent.ZYPPER_KOPF) == set(),
      sorted(agent._zypper_block(NUR_PATCHES, agent.ZYPPER_KOPF)))

# Und der Schalter, ohne den der Kernel fehlt.
check("der Sicherheitslauf laeuft mit --with-interactive",
      '"--with-interactive"' in quelle_agent)

# Gegenprobe zur Blockerkennung: der Block endet an der ersten Zeile, die
# nicht eingerueckt ist. Ohne diese Regel liefe er bis zum Dateiende und
# nimmt die Zusammenfassung mit.
check("der Block endet an der ersten nicht eingerueckten Zeile",
      "2" not in sicher and "packages" not in sicher, sorted(sicher))


# ======================================================================
# Die Erkennung selbst
# ======================================================================
print()
print("--- Welcher Paketmanager gilt ---")
# Vorgetaeuschte Werkzeuge in einem eigenen PATH. Es geht um die
# REIHENFOLGE: eine Anlage kann mehrere haben.
import os  # noqa: E402


def mit_werkzeugen(*namen):
    ordner = TMP / ("pfad_" + "_".join(namen) if namen else "pfad_leer")
    ordner.mkdir(parents=True, exist_ok=True)
    for name in namen:
        datei = ordner / name
        datei.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        datei.chmod(0o755)
    alt = os.environ.get("PATH", "")
    os.environ["PATH"] = str(ordner)
    try:
        return agent.paketmanager()
    finally:
        os.environ["PATH"] = alt


# Diese Pruefung geht nur unter Linux. paketmanager() gibt unter
# Windows ausdruecklich "" zurueck - dort gibt es keinen dieser
# Paketmanager, und der Agent geht seinen eigenen Weg ueber PowerShell.
# Kein stilles Ueberspringen: unter Windows wird stattdessen genau das
# geprueft, und die ausgelassene Pruefung steht in der Ausgabe.
if agent.IS_WINDOWS:
    check("unter Windows gibt es keinen dieser Paketmanager",
          agent.paketmanager() == "", agent.paketmanager())
    print("       (Reihenfolgepruefung nur unter Linux moeglich)")
else:
    # Und auch unter Linux nur sinnvoll, wenn der Rechner die Werkzeuge
    # nicht selbst unter /usr/bin liegen hat - _werkzeug_da() sieht dort
    # zuerst nach. Das wird gemessen statt angenommen.
    vorhanden = [n for n in ("apt-get", "zypper", "dnf", "yum")
                 if Path(f"/usr/bin/{n}").exists()]

    if "zypper" not in vorhanden and "apt-get" not in vorhanden:
        check("zypper allein ergibt zypper",
              mit_werkzeugen("zypper") == "zypper", mit_werkzeugen("zypper"))
    if not vorhanden:
        check("ohne jedes Werkzeug bleibt es leer", mit_werkzeugen() == "",
              mit_werkzeugen())
        check("dnf und yum zusammen ergeben dnf",
              mit_werkzeugen("dnf", "yum") == "dnf",
              mit_werkzeugen("dnf", "yum"))
        check("apt geht dnf vor - ein Debian mit dnf bleibt ein Debian",
              mit_werkzeugen("apt-get", "dnf") == "apt",
              mit_werkzeugen("apt-get", "dnf"))
    else:
        print(f"       (Reihenfolgepruefung ausgelassen, /usr/bin hat: "
              f"{', '.join(vorhanden)})")

# Die Reihenfolge steht auch im Quelltext, und die laesst sich immer
# pruefen - unabhaengig davon, was auf diesem Rechner installiert ist.
quelle = (WURZEL / "agent" / "agent.py").read_text(encoding="utf-8")
check("die Reihenfolge im Quelltext ist apt, zypper, dnf, yum",
      'for name in ("apt-get", "zypper", "dnf", "yum"):' in quelle)


# ======================================================================
# Was der Patchlauf als Erfolg zaehlt
# ======================================================================
print()
print("--- zypper meldet Erfolge mit Rueckgabewerten ueber 100 ---")
# Der folgenreichste Fall: 102 heisst 'Neustart noetig' und kommt bei
# jedem Kernelupdate. Wer nur 0 als Erfolg zaehlt, meldet genau diesen
# Lauf als fehlgeschlagen - und CO-37 wiederholt ihn, statt neu zu
# starten.
check("102 (Neustart noetig) gilt als Erfolg", 102 in agent.ZYPPER_OK,
      agent.ZYPPER_OK)
check("103 (zypper hat sich selbst erneuert) ebenfalls",
      103 in agent.ZYPPER_OK, agent.ZYPPER_OK)
check("0 selbstverstaendlich auch", 0 in agent.ZYPPER_OK, agent.ZYPPER_OK)
check("ein echter Fehler nicht", 1 not in agent.ZYPPER_OK, agent.ZYPPER_OK)
check("und ein Abbruch durch Signal auch nicht",
      105 not in agent.ZYPPER_OK, agent.ZYPPER_OK)


# ======================================================================
# Der Kernelvergleich
# ======================================================================
print()
print("--- Der Kernelvergleich kommt ohne dpkg aus ---")
# Ueber den Syntaxbaum und ohne den Docstring: der ERKLAERT, warum dpkg
# hier falsch waere, und nennt es dabei. Eine Zeichenkettensuche findet
# genau diese Erklaerung und meldet den Befund, den sie beschreibt.
# Derselbe Fall wie schon dreimal in dieser Anlage.
import ast  # noqa: E402

_baum = ast.parse(quelle)


def rumpf(name: str) -> str:
    """Der ausgefuehrte Teil einer Funktion, ohne ihren Docstring."""
    fn = next(k for k in ast.walk(_baum)
              if isinstance(k, ast.FunctionDef) and k.name == name)
    koerper = list(fn.body)
    if (koerper and isinstance(koerper[0], ast.Expr)
            and isinstance(koerper[0].value, ast.Constant)
            and isinstance(koerper[0].value.value, str)):
        koerper = koerper[1:]
    return "\n".join(ast.unparse(k) for k in koerper)


_kernelcode = "\n".join(rumpf(n) for n in ("_kernel_verschwunden_reason",
                                           "_kernel_namen",
                                           "_laufender_kernel_weg"))

check("kein dpkg mehr im Kernelvergleich",
      "dpkg" not in _kernelcode,
      [z for z in _kernelcode.splitlines() if "dpkg" in z])
check("und kein alphabetisches sorted() als Rueckfall",
      "sorted(" not in _kernelcode)
# Keine Zeitstempel mehr, in keiner der drei Funktionen. Beide
# widerlegten Fassungen haengen an einem: die erste an der juengsten
# Datei, die zweite an der Startzeit.
# Und dass er ueberhaupt aufgerufen wird - eine Funktion, die niemand
# ruft, ist kein Rueckfall.
check("reboot_reasons faellt am Ende darauf zurueck",
      "_kernel_verschwunden_reason()" in rumpf("reboot_reasons"))

check("der Rueckfall vergleicht keine Zeitstempel",
      "ctime" not in _kernelcode and "btime" not in _kernelcode,
      [z for z in _kernelcode.splitlines() if "time" in z])
# Gegenprobe zur Pruefung selbst: der ausgewertete Text ist nicht leer
# und enthaelt wirklich die Rumpfe.
check("und der Syntaxbaum hat die Rumpfe wirklich hergegeben",
      "glob" in _kernelcode and len(_kernelcode) > 300, len(_kernelcode))

# ----------------------------------------------------------------------
# Der Kernel-Rueckfall
# ----------------------------------------------------------------------
# Zweimal falsch gebaut, beide Male von einer Messung widerlegt. Die
# Faelle stehen hier als Daten, damit kein dritter Anlauf sie vergisst.
print()
print("--- Kernel: der Rueckfall sagt nur ja, wenn er sicher ist ---")

# Gemessen am 2026-09-09 auf Oracle Linux 10.2. Drei Abbilder, das
# juengste ist das Rettungsabbild ohne Kernelversion, und es laufen zwei
# Varianten nebeneinander (UEK und der von Red Hat).
ORACLE = {"0-rescue-05ac793a16c54e71bdbbbb87ebd265d6",
          "6.12.0-204.92.4.2.el10uek.x86_64",
          "6.12.0-211.7.3.el10_2.x86_64"}
check("Oracle: der laufende Kernel liegt da -> kein Neustart",
      agent._laufender_kernel_weg(
          ORACLE, "6.12.0-204.92.4.2.el10uek.x86_64") is False)

# Gemessen am 2026-09-09 auf openSUSE Leap 16.0. Genau ein Abbild, und
# es ist ein Symlink nach /usr/lib/modules.
LEAP = {"6.12.0-160000.35-default"}
check("Leap: dasselbe, mit nur einem Abbild",
      agent._laufender_kernel_weg(LEAP, "6.12.0-160000.35-default") is False)

# Der eine Fall, in dem die Aussage sicher ist.
check("ist der laufende Kernel aus /boot verschwunden -> Neustart",
      agent._laufender_kernel_weg(
          {"6.12.0-211.7.3.el10_2.x86_64"},
          "6.12.0-204.92.4.2.el10uek.x86_64") is True)

# Und der Fall, den dieser Rueckfall bewusst NICHT sieht: ein neuer
# Kernel liegt neben dem laufenden. Auf allen drei Familien beantwortet
# das ihr eigenes Werkzeug, und die stehen davor.
check("ein neuer Kernel NEBEN dem laufenden gilt hier nicht als Grund",
      agent._laufender_kernel_weg(
          {"6.12.0-204.92.4.2.el10uek.x86_64",
           "6.12.0-999.neu.el10uek.x86_64"},
          "6.12.0-204.92.4.2.el10uek.x86_64") is False)

check("ohne Abbilder wird nichts behauptet",
      agent._laufender_kernel_weg(set(), "6.12.0-204") is False)
check("und ohne laufenden Kernel auch nicht",
      agent._laufender_kernel_weg({"6.12.0-204"}, "") is False)

# Die Namen kommen aus den Dateinamen in /boot.
_boot = TMP / "boot"
_boot.mkdir(exist_ok=True)
for _name in ("vmlinuz-0-rescue-05ac793a16c54e71bdbbbb87ebd265d6",
              "vmlinuz-6.12.0-204.92.4.2.el10uek.x86_64",
              "vmlinuz-6.12.0-211.7.3.el10_2.x86_64",
              "initramfs-6.12.0-204.img"):
    (_boot / _name).write_text("x", encoding="utf-8")

_namen = agent._kernel_namen(_boot)
check("die Kernelversionen werden aus /boot gelesen", _namen == ORACLE,
      sorted(_namen))
check("initramfs ist kein Kernel",
      not any("initramfs" in n for n in _namen), sorted(_namen))

# ----------------------------------------------------------------------
# Debian/Proxmox: neuer Kernel NEBEN dem laufenden (0.38.4)
# ----------------------------------------------------------------------
# Auf Proxmox schreibt nichts /var/run/reboot-required (kein
# update-notifier-common), und kein zypper/dnf antwortet. Der alte
# Rueckfall _laufender_kernel_weg sieht einen frisch installierten Kernel
# nicht, solange der laufende noch in /boot liegt - genau das war der
# Befund vom 2026-09-10 auf PVE01: lief 7.0.14-15, installiert
# 7.0.14-16, "Neustart steht aus: nein". Fuer die Debian-Familie gibt es
# darum den Versionsvergleich.
print()
print("--- Debian/Proxmox: neuerer Kernel als der laufende ---")

check("Zahlenfelder eines pve-Kernelnamens",
      agent._kernel_version_tupel("7.0.14-16-pve") == (7, 0, 14, 16),
      agent._kernel_version_tupel("7.0.14-16-pve"))
check("das Flavor-Suffix traegt keine Zahl",
      agent._kernel_version_tupel("6.17.13-21-pve") == (6, 17, 13, 21),
      agent._kernel_version_tupel("6.17.13-21-pve"))

# Genau die /boot-Liste von PVE01 am 2026-09-10.
PVE_BOOT = {
    "6.14.8-2-pve", "6.14.11-3-pve", "6.14.11-4-pve", "6.14.11-5-pve",
    "6.14.11-6-pve", "6.14.11-9-pve", "6.17.2-2-pve", "6.17.9-1-pve",
    "6.17.13-3-pve", "6.17.13-13-pve", "6.17.13-18-pve", "6.17.13-21-pve",
    "7.0.6-2-pve", "7.0.14-5-pve", "7.0.14-11-pve", "7.0.14-12-pve",
    "7.0.14-14-pve", "7.0.14-15-pve", "7.0.14-16-pve",
}
check("PVE01-Lage: laufend 7.0.14-15, 7.0.14-16 liegt daneben -> Neustart",
      agent._neuerer_kernel_installiert(PVE_BOOT, "7.0.14-15-pve") is True)
check("nach dem Reboot: laufend 7.0.14-16 ist der neueste -> kein Grund",
      agent._neuerer_kernel_installiert(PVE_BOOT, "7.0.14-16-pve") is False)
# Serienuebergreifend richtig: 6.x ist nicht neuer als ein laufendes 7.x.
check("6.17.x gilt nicht als neuer, wenn 7.0.x laeuft",
      agent._neuerer_kernel_installiert(
          {"6.17.13-21-pve", "7.0.14-16-pve"}, "7.0.14-16-pve") is False)
# Ein Rescue-Abbild ohne Version loest keinen Neustart aus.
check("ein Name ohne Version zaehlt nicht als neuer",
      agent._neuerer_kernel_installiert(
          {"0-rescue-05ac793a16c54e71bdbbbb87ebd265d6"}, "7.0.14-16-pve")
      is False)
check("ohne laufenden Kernel wird nichts behauptet",
      agent._neuerer_kernel_installiert(PVE_BOOT, "") is False)

# Und die Verdrahtung in reboot_reasons(): fuer die Debian-Familie steht
# der neue Vergleich NACH /var/run/reboot-required und VOR zypper/dnf,
# sonst griffe er auf Proxmox nie oder zu spaet.
_rr = rumpf("reboot_reasons")
check("reboot_reasons nutzt den Debian-Kernelvergleich",
      "_debian_neuerer_kernel_reason()" in _rr)
check("er haengt an /etc/debian_version", "/etc/debian_version" in _rr)
check("Reihenfolge: reboot-required -> Debian-Kernel -> zypper",
      _rr.index("reboot-required") < _rr.index("_debian_neuerer_kernel_reason")
      < _rr.index("needs-rebooting"),
      (_rr.index("reboot-required"),
       _rr.index("_debian_neuerer_kernel_reason"),
       _rr.index("needs-rebooting")))

# Und der tote Aufruf ist weg.
check("der tote 'zypper ps'-Aufruf ist entfernt",
      'run(["zypper", "ps"' not in quelle)

# Die Neustartpruefung fragt zypper jetzt richtig.
check("gefragt wird 'zypper needs-rebooting'",
      '"needs-rebooting"' in quelle)
check("und 102 wird dort als 'Neustart noetig' gelesen",
      "if code == 102:" in quelle)

# dnf5 kennt needs-restarting nur noch als Unterbefehl.
check("beide Aufrufformen von needs-restarting sind da",
      '["needs-restarting", "-r"]' in quelle
      and '["dnf", "needs-restarting", "-r"]' in quelle)


# ======================================================================
# Tumbleweed
# ======================================================================
print()
print("--- Eine rollende Anlage wird nicht geraten ---")
check("Tumbleweed wird an ID aus os-release erkannt",
      'ID", "") == "opensuse-tumbleweed"' in quelle)
check("und der Patchlauf lehnt dort ab, statt das Falsche zu tun",
      "if is_tumbleweed():" in quelle
      and "zypper dup" in quelle)


# ======================================================================
# Das RPM-Paket
# ======================================================================
print()
print("--- Das Agentenpaket fuer RPM-Anlagen ---")
import re  # noqa: E402
import subprocess  # noqa: E402

rpm_quelle = (WURZEL / "packaging" / "build_rpm.py").read_text(encoding="utf-8")
deb_quelle = (WURZEL / "packaging" / "build_deb.py").read_text(encoding="utf-8")

# Dieselben Pfade wie im .deb. Ein Agent, der auf Debian woanders liegt
# als auf RHEL, waere zwei Produkte - jede Anleitung und jede Fehlersuche
# muesste nach Distribution unterscheiden.
for _pfad in ("usr/lib/co37/agent.py", "usr/lib/co37/release_key.pub",
              "usr/bin/co37-connect"):
    check(f"{_pfad} liegt in beiden Paketen gleich",
          _pfad in deb_quelle and "/" + _pfad in rpm_quelle)

# F-44: ein Paket ohne Signaturschluessel entsteht nicht stillschweigend.
check("ohne release_key.pub bricht der RPM-Bau ab",
      "CO37_OHNE_SIGNATUR" in rpm_quelle
      and "wuerden ihre Selbstaktualisierung nicht pruefen" in rpm_quelle)

# Und der Bau prueft sein ERGEBNIS, nicht seine Absicht - die Lehre aus
# der MSI-Saga.
check("der Bau prueft das fertige Paket nach",
      "pruefe_paket(ziel, dateien, mit_schluessel)" in rpm_quelle)

# Der Buildroot wird NICHT vorgegeben, sondern im %install-Abschnitt
# gefuellt. Gemessen am 2026-09-09: mit rpm 4.18.2 lief beides, mit
# 4.20.1 auf OPS01 nur noch dieser Weg - ab 4.20 bestimmt rpmbuild
# den Buildroot selbst und uebergeht ein --define.
#
# Diese Pruefung liest den Quelltext, weil sie den Unterschied sonst
# nicht sehen koennte: auf einem Rechner mit rpm 4.18 laeuft auch der
# falsche Weg durch. Genau daran ist es hier vorbeigekommen.
check("der Bau gibt den Buildroot nicht mehr vor",
      '"buildroot ' not in rpm_quelle,
      [z.strip() for z in rpm_quelle.splitlines() if '"buildroot ' in z])
# Am Zeilenanfang gesucht, nicht irgendwo im Text: der Kommentar zwei
# Absaetze weiter oben nennt beides ebenfalls, und eine
# Zeichenkettensuche findet die Begruendung statt der Sache. Sechster
# Fall dieser Art in diesem Projekt.
check("sondern fuellt ihn im %install-Abschnitt",
      bool(re.search(r"^%install$", rpm_quelle, re.M))
      and bool(re.search(r"^cp -a .*%\{\{buildroot\}\}", rpm_quelle, re.M)))

if not shutil.which("rpmbuild"):
    # Kein stilles Ueberspringen: wenn hier nicht gebaut werden kann,
    # steht das da. Unter Windows ist das der Normalfall - das Paket
    # entsteht ohnehin nur auf dem Server.
    print("       (kein rpmbuild - der Bau selbst wurde nicht ausgefuehrt)")
else:
    _ziel = TMP / "rpmout"
    _bau = subprocess.run(
        [sys.executable, str(WURZEL / "packaging" / "build_rpm.py"),
         "--version", "9.9.9", "--out", str(_ziel)],
        capture_output=True, text=True, timeout=300)
    check("der Bau laeuft durch", _bau.returncode == 0,
          (_bau.stdout + _bau.stderr)[-300:])

    _pakete = list(_ziel.glob("co37-agent-*.rpm")) if _ziel.is_dir() else []
    check("und hinterlaesst genau ein Paket", len(_pakete) == 1,
          [x.name for x in _pakete])

    if _pakete:
        def _rpm(*args):
            return subprocess.run(["rpm", *args, str(_pakete[0])],
                                  capture_output=True, text=True).stdout

        _inhalt = set(_rpm("-qlp").split())
        check("agent.py ist drin", "/usr/lib/co37/agent.py" in _inhalt,
              sorted(_inhalt))
        check("der Signaturschluessel liegt daneben",
              "/usr/lib/co37/release_key.pub" in _inhalt, sorted(_inhalt))
        check("die systemd-Unit ist drin",
              "/usr/lib/systemd/system/co37-agent.service" in _inhalt,
              sorted(_inhalt))
        # /lib/systemd waere auf RHEL und SUSE eine Verknuepfung, und rpm
        # weist ein Paket zurueck, das dort hineininstalliert.
        check("und zwar unter /usr/lib, nicht /lib",
              not any(x.startswith("/lib/") for x in _inhalt), sorted(_inhalt))
        check("das Paket ist architekturunabhaengig",
              "noarch" in _pakete[0].name, _pakete[0].name)

        _verlangt = set(_rpm("-qp", "--requires").split())
        check("es verlangt die Pakete, die der Agent braucht",
              {"python3", "python3-requests", "python3-cryptography"}
              <= _verlangt, sorted(_verlangt))

        _skripte = _rpm("-qp", "--scripts")
        check("die Unit wird beim Installieren eingeschaltet",
              "systemctl enable co37-agent.service" in _skripte)
        # Der wichtigste Unterschied zum .deb: rpm ruft %preun auch beim
        # Upgrade auf. Ohne die Unterscheidung legte jedes Upgrade den
        # Dienst still und schaltete ihn erst im %post wieder ein -
        # dieselbe Luecke wie F-48 unter Windows.
        check("ein Upgrade schaltet den Dienst nicht ab",
              '"$1" = "0"' in _skripte)
        # Und /etc/co37 bleibt stehen: dort liegt auch die backend.env
        # des Servers, wenn Agent und Backend auf derselben Maschine sind.
        check("die Konfiguration wird beim Entfernen nicht geloescht",
              "rm -rf /etc/co37" not in _skripte)


# ======================================================================
# Versionsnummer aus dem Paketdateinamen
# ======================================================================
# Drei Formate, drei Schreibweisen derselben Version. Die Oberflaeche
# vergleicht die ermittelte Version mit der der ausgelieferten agent.py
# und warnt bei Abweichung - liest sie beim RPM "0.37.27-1.noarch",
# warnt sie bei jedem Bau.
print("\n=== Version aus dem Paketdateinamen ===")
import sys as _sys  # noqa: E402
_sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
try:
    from main import paket_version as _pv  # noqa: E402
except Exception as exc:  # noqa: BLE001
    check("backend/main.py laesst sich laden", False, str(exc)[:120])
else:
    for _name, _soll in [
            ("co37-agent_0.37.27_all.deb", "0.37.27"),
            ("co37-agent-0.37.27-1.noarch.rpm", "0.37.27"),
            ("co37-agent-0.37.27.msi", "0.37.27"),
            # Zweistellige Release-Nummer und eine andere Architektur -
            # beides erzeugt rpmbuild, sobald man einmal neu baut.
            ("co37-agent-1.2.3-12.x86_64.rpm", "1.2.3"),
            ("co37-agent_1.2.3_all.deb", "1.2.3")]:
        check(f"{_name} -> {_soll}", _pv(_name) == _soll, _pv(_name))
    # Gegenprobe: die Zerlegung darf nicht einfach immer beim ersten
    # Bindestrich abschneiden. Beim .deb steht dort nichts zum
    # Abschneiden, und ein MSI traegt gar kein Release.
    check("beim .deb wird nicht am Bindestrich abgeschnitten",
          _pv("co37-agent_0.37.27_all.deb") == "0.37.27")

    # ------------------------------------------------------------------
    # Alle drei Pakete werden auch gemeldet
    # ------------------------------------------------------------------
    # Im Testaufbau baut niemand Pakete - der Watcher ist ein eigener,
    # privilegierter Prozess. Ohne diesen Abschnitt bliebe ungeprueft,
    # ob das Backend ein vorhandenes RPM ueberhaupt findet: die
    # Oberflaechenpruefung sieht dann nur "noch nicht gebaut" und ist
    # damit gruen, egal was das Backend tut. Also hier ein Verzeichnis
    # mit den drei Dateien unterschieben.
    import main as _main  # noqa: E402
    _echt = _main.paketverzeichnis
    _v = _main.agent_source_version()
    with tempfile.TemporaryDirectory() as _d:
        _dir = Path(_d)
        _namen = {
            "linux":   f"co37-agent_{_v}_all.deb",
            "rpm":     f"co37-agent-{_v}-1.noarch.rpm",
            "windows": f"co37-agent-{_v}.msi",
        }
        for _n in _namen.values():
            (_dir / _n).write_bytes(b"x")
        _main.paketverzeichnis = lambda: _dir
        try:
            _antwort = _main.list_packages()
        finally:
            _main.paketverzeichnis = _echt
    for _schluessel, _n in _namen.items():
        _eintrag = _antwort.get(_schluessel)
        check(f"{_schluessel} wird gemeldet", bool(_eintrag),
              str(_antwort.get(_schluessel)))
        if _eintrag:
            check(f"{_schluessel} nennt {_n}", _eintrag["name"] == _n,
                  _eintrag["name"])
            # Der Grund fuer die ganze Zerlegung: passt die Version
            # nicht, zeigt die Oberflaeche eine Abweichung an, die keine
            # ist.
            check(f"{_schluessel} gilt als passend",
                  _eintrag["matches"] is True, _eintrag["version"])
    check("keine falsche Abweichung gemeldet",
          not _antwort.get("mismatch"), str(_antwort.get("mismatch")))



# ======================================================================
# Reihenfolge der zypper-Optionen
# ======================================================================
# zypper trennt globale Optionen von denen des Befehls. --non-interactive
# gilt global und darf vor dem Verb stehen, --auto-agree-with-licenses
# gehoert dem Befehl 'update' und muss dahinter. Stand es davor, brach
# der Patchlauf am 2026-09-09 auf LEAP sofort ab:
#
#     Flag --auto-agree-with-licenses ist unbekannt.
#
# Gemeldet wurde das als Fehler des Systemupdates - der Scan davor und
# danach lief normal weiter und zaehlte die offenen Pakete richtig. Eine
# Reihe, die nur den Scan prueft, sieht davon nichts.
print("\n=== Reihenfolge der zypper-Optionen ===")

# Was zypper VOR dem Befehl annimmt. Alles andere, was dort steht, ist
# eine Option des Befehls am falschen Platz.
ZYPPER_GLOBAL = {"--non-interactive", "-n", "--quiet", "-q",
                 "--no-refresh", "--xmlout", "--terse"}
ZYPPER_VERBEN = {"refresh", "update", "patch", "install", "dup",
                 "list-updates", "needs-rebooting", "ps", "search",
                 "purge-kernels"}

_baum = ast.parse(quelle_agent)
_listen = []
for _knoten in ast.walk(_baum):
    if not isinstance(_knoten, ast.List) or not _knoten.elts:
        continue
    _teile = [e.value for e in _knoten.elts
              if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    if len(_teile) == len(_knoten.elts) and _teile and _teile[0] == "zypper":
        _listen.append(_teile)

check("zypper-Aufrufe im Agenten gefunden", len(_listen) >= 4, len(_listen))
for _cmd in _listen:
    _verb = next((t for t in _cmd[1:] if t in ZYPPER_VERBEN), None)
    check(f"{' '.join(_cmd)}: nennt einen bekannten Befehl",
          _verb is not None, str(_cmd))
    if _verb is None:
        continue
    _davor = _cmd[1:_cmd.index(_verb)]
    _fremd = [t for t in _davor if t not in ZYPPER_GLOBAL]
    check(f"{_verb}: vor dem Befehl steht nur Globales",
          not _fremd, str(_fremd))

# Und der Aufruf selbst, nicht nur seine Form: patch_linux() wirklich
# ausfuehren und mitschreiben, was an zypper ginge.
class _Sink:
    def __init__(self):
        self.zeilen = []

    def write(self, line, progress=None):
        self.zeilen.append(line)


_aufrufe = []


def _mitschreiben(cmd, sink, timeout=7200, progress_prefix=None):
    _aufrufe.append(list(cmd))
    return 0


_echt = (agent.paketmanager, agent.is_tumbleweed, agent.run_streaming)
agent.paketmanager = lambda: "zypper"
agent.is_tumbleweed = lambda: False
agent.run_streaming = _mitschreiben
try:
    agent.patch_linux(_Sink())
finally:
    agent.paketmanager, agent.is_tumbleweed, agent.run_streaming = _echt

_update = [c for c in _aufrufe if "update" in c]
check("patch_linux ruft zypper update auf", len(_update) == 1, str(_aufrufe))
if _update:
    _c = _update[0]
    check("--auto-agree-with-licenses steht dabei",
          "--auto-agree-with-licenses" in _c, str(_c))
    if "--auto-agree-with-licenses" in _c:
        check("und zwar HINTER dem Befehl",
              _c.index("--auto-agree-with-licenses") > _c.index("update"),
              str(_c))
    check("--non-interactive steht davor",
          _c.index("--non-interactive") < _c.index("update"), str(_c))
# Gegenprobe zur Reihenfolgepruefung oben: eine rollende Anlage bekommt
# gar keinen Patchlauf, dort waere 'update' der falsche Befehl.
_aufrufe.clear()
agent.paketmanager = lambda: "zypper"
agent.is_tumbleweed = lambda: True
agent.run_streaming = _mitschreiben
try:
    _ergebnis = agent.patch_linux(_Sink())
finally:
    agent.paketmanager, agent.is_tumbleweed, agent.run_streaming = _echt
check("auf Tumbleweed wird nicht gepatcht",
      _ergebnis is False and not _aufrufe, str(_aufrufe))


# ======================================================================
# apt: neue Pakete und Versionen
# ======================================================================
print()
print("--- apt: neue Pakete und Versionen ---")
# Befund vom 2026-11-30 auf einem Debian-13-Server: 'apt-get upgrade'
# haelt linux-image-amd64 zurueck, weil das neue Metapaket ein NEUES
# Paket braucht. Kernel-Updates erschienen damit nie. Die beiden Zeilen
# sind die echte Ausgabe von 'apt-get -s upgrade --with-new-pkgs' dort.
APT_NEU = ("Inst linux-image-6.12.118+deb13-amd64 (6.12.118-1 "
           "Debian-Security:13/stable-security [amd64])")
APT_UPG = ("Inst linux-image-amd64 [6.12.94-1] (6.12.118-1 "
           "Debian-Security:13/stable-security [amd64])")

_zeile = getattr(agent, "apt_inst_zeile", None)
check("apt_inst_zeile gibt es", callable(_zeile))
if callable(_zeile):
    # Vorher meldete der Scan das dritte Feld, also [6.12.94-1] - die
    # ALTE Version - als neue.
    check("Upgrade-Zeile: neue Version aus runden Klammern",
          _zeile(APT_UPG) == ("linux-image-amd64", "6.12.118-1"),
          _zeile(APT_UPG))
    check("Neuinstallation: Version ohne eckige Klammer",
          _zeile(APT_NEU) == ("linux-image-6.12.118+deb13-amd64",
                              "6.12.118-1"), _zeile(APT_NEU))
    check("Zusatz am Ende stoert nicht",
          _zeile(APT_UPG + " []") == ("linux-image-amd64", "6.12.118-1"),
          _zeile(APT_UPG + " []"))
    check("Conf-Zeile ist keine Inst-Zeile",
          _zeile(APT_UPG.replace("Inst", "Conf", 1)) is None)
    check("Leerzeile ist keine Inst-Zeile", _zeile("") is None)

_apt_echt = (agent.is_proxmox, agent.paketmanager, agent.run,
             agent.run_streaming)
_apt_aufrufe = []


def _ist_sim(cmd):
    """Ist das die Simulation 'apt-get -s ... <verb>' (Liste oder Shell)?"""
    text = " ".join(cmd)
    return "apt-get -s" in text or ("apt-get" in cmd and "-s" in cmd)


def _apt_run(cmd, timeout=None, **kw):
    _apt_aufrufe.append(list(cmd))
    if _ist_sim(cmd):
        return 0, APT_NEU + "\n" + APT_UPG + "\n"
    return 0, ""


def _apt_lauf(proxmox):
    """Verb, Scan und Patchlauf auf einer vorgetaeuschten apt-Anlage."""
    _apt_aufrufe.clear()
    _gestreamt = []

    def _strom(cmd, sink, timeout=7200, progress_prefix=None):
        _gestreamt.append(list(cmd))
        return 0

    agent.is_proxmox = lambda: proxmox
    agent.paketmanager = lambda: "apt"
    agent.run = _apt_run
    agent.run_streaming = _strom
    try:
        verb = agent.apt_upgrade_verb()
        scan = agent.scan_linux()
        agent.patch_linux(_Sink())
    finally:
        (agent.is_proxmox, agent.paketmanager, agent.run,
         agent.run_streaming) = _apt_echt
    sim = [" ".join(c) for c in _apt_aufrufe if _ist_sim(c)]
    inst = [c[2] for c in _gestreamt
            if c[:2] == ["sh", "-c"] and "apt-get -y" in c[2]]
    return verb, scan, sim, inst


_verb, _scan, _sim, _inst = _apt_lauf(proxmox=False)
check("Debian: Verb ist upgrade --with-new-pkgs",
      _verb == "upgrade --with-new-pkgs", _verb)
check("Debian: Scan simuliert upgrade --with-new-pkgs",
      len(_sim) == 1 and "upgrade --with-new-pkgs" in _sim[0], _sim)
check("Debian: Patchlauf installiert mit upgrade --with-new-pkgs",
      len(_inst) == 1 and _inst[0].endswith("upgrade --with-new-pkgs"),
      _inst)
check("Debian: nirgends dist-upgrade",
      not any("dist-upgrade" in c for c in _sim + _inst), _sim + _inst)
check("Debian: Scan meldet beide Kernelpakete",
      sorted(u["id"] for u in _scan)
      == ["linux-image-6.12.118+deb13-amd64", "linux-image-amd64"],
      [u["id"] for u in _scan])
check("Debian: beide mit der neuen Version",
      all(u["new_version"] == "6.12.118-1" for u in _scan),
      [u["new_version"] for u in _scan])
check("Debian: beide als Sicherheitsupdate",
      _scan and all(u["is_security"] for u in _scan))
check("Debian: beide verlangen einen Neustart",
      _scan and all(u["requires_reboot"] for u in _scan))

_verb, _scan, _sim, _inst = _apt_lauf(proxmox=True)
check("Proxmox: Verb bleibt dist-upgrade", _verb == "dist-upgrade", _verb)
check("Proxmox: Scan und Patchlauf mit dist-upgrade",
      len(_sim) == 1 and _sim[0].count("dist-upgrade") == 1
      and len(_inst) == 1 and _inst[0].endswith("dist-upgrade"),
      _sim + _inst)
check("Proxmox: kein --with-new-pkgs",
      not any("--with-new-pkgs" in c for c in _sim + _inst), _sim + _inst)

# ======================================================================
# apt: Scan ohne Pipe, Fehler statt "0 Updates"
# ======================================================================
print()
print("--- apt: Scan ohne Pipe ---")


_scan_log = []


def _scan_mit(sim_antwort, update_code=0):
    """scan_linux() auf einer apt-Anlage; gibt (Ergebnis|Ausnahme, Aufrufe)."""
    aufrufe = []

    def _r(cmd, timeout=None, **kw):
        aufrufe.append(list(cmd))
        if _ist_sim(cmd):
            return sim_antwort
        if cmd[:2] == ["apt-get", "update"]:
            return update_code, "E: Fehler 401"
        return 0, ""

    echt = (agent.is_proxmox, agent.paketmanager, agent.run, agent.log)
    agent.is_proxmox = lambda: False
    agent.paketmanager = lambda: "apt"
    agent.run = _r
    agent.log = lambda msg, err=False: _scan_log.append(msg)
    try:
        try:
            erg = agent.scan_linux()
        except Exception as exc:  # noqa: BLE001
            erg = exc
    finally:
        agent.is_proxmox, agent.paketmanager, agent.run, agent.log = echt
    return erg, aufrufe


_erg, _auf = _scan_mit((100, "E: Unmet dependencies.\nE: Try 'apt --fix-broken'"))
check("Simulation mit Code 100: RuntimeError",
      isinstance(_erg, RuntimeError), repr(_erg))
check("Meldung nennt den Code und die Ausgabe",
      isinstance(_erg, RuntimeError) and "Code 100" in str(_erg)
      and "Unmet dependencies" in str(_erg)
      and str(_erg).startswith("apt-Simulation fehlgeschlagen"), repr(_erg))

_erg, _auf = _scan_mit((0, APT_UPG + "\n"))
check("Simulation mit Code 0: ein Update",
      isinstance(_erg, list) and len(_erg) == 1
      and _erg[0]["id"] == "linux-image-amd64", repr(_erg))
_simc = [c for c in _auf if _ist_sim(c)]
check("Simulation ist eine Liste, keine Shell, keine Pipe",
      len(_simc) == 1 and _simc[0][0] == "apt-get" and "sh" not in _simc[0]
      and "-c" not in _simc[0] and not any("|" in t for t in _simc[0]),
      _simc)
check("Simulation traegt Verb und NoLocking als eigene Argumente",
      len(_simc) == 1 and "Debug::NoLocking=true" in _simc[0]
      and "--with-new-pkgs" in _simc[0] and "upgrade" in _simc[0], _simc)

_erg, _auf = _scan_mit((0, APT_UPG + "\n"), update_code=100)
check("apt-get update mit Code 100: kein Fehler, Scan laeuft weiter",
      isinstance(_erg, list) and len(_erg) == 1, repr(_erg))
check("apt-get update mit Code 100: Warnung im Protokoll",
      any("Code 100" in z for z in _scan_log), _scan_log)


# ======================================================================
# Scanfehler bei dnf und zypper (0.54.0)
# ======================================================================
print()
print("--- Scanfehler bei dnf und zypper ---")

_DNF_ZEILE = "bash.x86_64    5.2.26-4.el10    baseos\n"
_ZYP_TAB = ("S | Repository | Name | Current Version | Available Version | Arch\n"
            "v | repo-oss   | bash | 5.2-1           | 5.2-2             | x86_64\n")


def _rpm_scan(mgr, antworten):
    """scan_linux() mit mgr; antworten: Schluessel -> (code, ausgabe)."""
    _scan_log.clear()

    def _r(cmd, timeout=None, **kw):
        if mgr == "dnf":
            schluessel = "sec" if "--security" in cmd else "haupt"
        elif "refresh" in cmd:
            schluessel = "refresh"
        elif "list-updates" in cmd:
            schluessel = "lu"
        else:
            schluessel = "dry"
        return antworten.get(schluessel, (0, ""))

    echt = (agent.paketmanager, agent.run, agent.log)
    agent.paketmanager = lambda: mgr
    agent.run = _r
    agent.log = lambda msg, err=False: _scan_log.append(msg)
    try:
        try:
            return agent.scan_linux()
        except Exception as exc:  # noqa: BLE001
            return exc
    finally:
        agent.paketmanager, agent.run, agent.log = echt


_e = _rpm_scan("dnf", {"haupt": (100, _DNF_ZEILE), "sec": (0, "")})
check("dnf: Code 100 und leere Sicherheitsliste -> ein Update",
      isinstance(_e, list) and len(_e) == 1 and _e[0]["id"] == "bash", repr(_e))
_e = _rpm_scan("dnf", {"haupt": (0, ""), "sec": (0, "")})
check("dnf: Code 0 -> leere Liste", _e == [], repr(_e))
_e = _rpm_scan("dnf", {"haupt": (1, "Error: Failed to download metadata for repo 'x'"),
                       "sec": (0, "")})
check("dnf: Code 1 -> RuntimeError mit Code und Ausgabe",
      isinstance(_e, RuntimeError)
      and str(_e).startswith("dnf-Scan fehlgeschlagen (Code 1)")
      and "Failed to download" in str(_e), repr(_e))
_e = _rpm_scan("dnf", {"haupt": (100, _DNF_ZEILE), "sec": (1, "Error: kaputt")})
check("dnf: Sicherheitsabfrage Code 1 -> RuntimeError",
      isinstance(_e, RuntimeError) and "Code 1" in str(_e), repr(_e))

_e = _rpm_scan("zypper", {"lu": (0, _ZYP_TAB)})
check("zypper: list-updates 0 -> ein Update",
      isinstance(_e, list) and len(_e) == 1 and _e[0]["id"] == "bash", repr(_e))
_e = _rpm_scan("zypper", {"lu": (100, _ZYP_TAB)})
check("zypper: list-updates 100 (Hinweis) -> kein Fehler",
      isinstance(_e, list) and len(_e) == 1, repr(_e))
_e = _rpm_scan("zypper", {"lu": (106, _ZYP_TAB)})
check("zypper: list-updates 106 -> Updates und Warnung",
      isinstance(_e, list) and len(_e) == 1
      and any("106" in z for z in _scan_log), (repr(_e), _scan_log))
_e = _rpm_scan("zypper", {"lu": (4, "Problem retrieving files from 'repo-oss'.")})
check("zypper: list-updates 4 -> RuntimeError mit Code und Ausgabe",
      isinstance(_e, RuntimeError)
      and str(_e).startswith("zypper-Scan fehlgeschlagen (Code 4)")
      and "Problem retrieving" in str(_e), repr(_e))
_e = _rpm_scan("zypper", {"refresh": (4, "Problem"), "lu": (0, _ZYP_TAB)})
check("zypper: refresh 4 -> nur Warnung, Scan laeuft",
      isinstance(_e, list) and len(_e) == 1
      and any("Code 4" in z for z in _scan_log), (repr(_e), _scan_log))
_e = _rpm_scan("zypper", {"lu": (0, _ZYP_TAB), "dry": (7, "System management is locked")})
check("zypper: Sicherheits-Trockenlauf 7 -> RuntimeError",
      isinstance(_e, RuntimeError) and "Code 7" in str(_e), repr(_e))
# Gesamtpruefung, Befund 2: run() meldet eine Zeitueberschreitung als 124.
# Nur 100 bis 107 sind zypper-Hinweise; 124 ist ein Fehler.
_e = _rpm_scan("zypper", {"lu": (124, "Zeitueberschreitung")})
check("zypper: list-updates Zeitueberschreitung (124) -> RuntimeError",
      isinstance(_e, RuntimeError) and "Code 124" in str(_e), repr(_e))
_e = _rpm_scan("zypper", {"lu": (0, _ZYP_TAB), "dry": (124, "Zeitueberschreitung")})
check("zypper: Trockenlauf Zeitueberschreitung (124) -> RuntimeError",
      isinstance(_e, RuntimeError) and "Code 124" in str(_e), repr(_e))
_e = _rpm_scan("zypper", {"lu": (0, _ZYP_TAB), "dry": (102, "")})
check("zypper: Sicherheits-Trockenlauf 102 (Neustart-Hinweis) -> kein Fehler",
      isinstance(_e, list) and len(_e) == 1, repr(_e))


# ======================================================================
# Kernel aufraeumen
# ======================================================================
print()
print("--- Kernel aufraeumen ---")


def _vgl(a, b):
    """Attrappe fuer dpkg --compare-versions: Zahlengruppen als Tupel."""
    ka = tuple(int(x) for x in re.findall(r"\d+", a))
    kb = tuple(int(x) for x in re.findall(r"\d+", b))
    return (ka > kb) - (ka < kb)


_v43 = "6.12.43+deb13-amd64"
_v94 = "6.12.94+deb13-amd64"
_v118 = "6.12.118+deb13-amd64"
_pk = [f"linux-image-{v}" for v in (_v43, _v94, _v118)]

_var = getattr(agent, "kernel_variante", None)
check("kernel_variante gibt es", callable(_var))
if callable(_var):
    for _rel, _soll in (("6.12.118+deb13-amd64", "amd64"),
                        ("6.8.0-40-generic", "generic"),
                        ("6.8.0-40-lowlatency", "lowlatency"),
                        ("6.1.0-30-cloud-amd64", "cloud-amd64")):
        check(f"Variante von {_rel}", _var(_rel) == _soll, _var(_rel))

_plan = getattr(agent, "kernel_aufraeum_plan", None)
check("kernel_aufraeum_plan gibt es", callable(_plan))
if callable(_plan):
    def _p(pakete, laufend):
        b, e = _plan(pakete, laufend, _vgl)
        return set(b), set(e)

    _b, _e = _p(_pk, _v118)
    check("laufend neuester: behalten {118, 94}, entfernen {43}",
          _b == {_v118, _v94} and _e == {_v43}, (_b, _e))
    _b, _e = _p(_pk, _v94)
    check("118 wartet auf Neustart: alles bleibt",
          _b == {_v118, _v94, _v43} and _e == set(), (_b, _e))
    _b, _e = _p(_pk, _v43)
    check("laufend aeltester: alles bleibt",
          _b == {_v118, _v94, _v43} and _e == set(), (_b, _e))
    _b, _e = _p([_pk[2]], _v118)
    check("nur ein Kernel: nichts zu entfernen",
          _b == {_v118} and _e == set(), (_b, _e))
    _b, _e = _p(_pk + ["linux-image-6.8.0-40-lowlatency",
                       "linux-image-6.8.0-31-lowlatency"], _v118)
    check("fremde Variante lowlatency steht in keiner Liste",
          not any("lowlatency" in x for x in _b | _e)
          and _e == {_v43}, (_b, _e))
    _b, _e = _p(_pk + ["linux-image-amd64", "linux-image-generic",
                       "linux-image-6.12.43+deb13-amd64-dbg",
                       "linux-image-6.12.118+deb13-amd64-dbg",
                       "linux-headers-6.12.43+deb13-amd64"], _v118)
    check("Metapakete und -dbg tauchen nie auf",
          _b == {_v118, _v94} and _e == {_v43}, (_b, _e))
    _b, _e = _p(_pk, "6.12.7+deb13-amd64")
    check("laufender Kernel nicht installiert: nichts entfernen",
          _e == set(), (_b, _e))
    _b, _e = _p(_pk + ["linux-image-6.8.0-40-generic"], "6.8.0-40-generic")
    check("Ubuntu-Form: einziger generic-Kernel bleibt, amd64 unberuehrt",
          _e == set(), (_b, _e))


_ENV_ECHT = (agent.run, agent.run_streaming, agent.paketmanager,
             agent.is_proxmox, os.uname)
_DPKG_ZEILEN = "\n".join(
    [f"linux-image-{v} install ok installed" for v in (_v43, _v94, _v118)]
    + ["linux-image-amd64 install ok installed",
       f"linux-headers-{_v43} install ok installed",
       f"linux-headers-{_v94} install ok installed",
       f"linux-modules-extra-{_v43} deinstall ok config-files"]) + "\n"


class _FakeUname:
    def __init__(self, release):
        self.release = release


def _aufraeum_lauf(sim_antwort, laufend=_v118, run_wirft=False,
                   dpkg=_DPKG_ZEILEN, purge_code=0, vgl_code=None):
    """kernel_aufraeumen() mit Attrappen; gibt (Aufrufe, Streams, Sink)."""
    aufrufe, strome, sink = [], [], _Sink()

    def _r(cmd, timeout=None, **kw):
        aufrufe.append(list(cmd))
        if run_wirft:
            raise OSError("Platte weg")
        if cmd[0] == "dpkg-query":
            return 0, dpkg
        if cmd[:2] == ["dpkg", "--compare-versions"]:
            return vgl_code, "Zeitueberschreitung"
        if _ist_sim(cmd):
            return sim_antwort
        return 0, ""

    def _s(cmd, sink_, timeout=7200, progress_prefix=None):
        strome.append(list(cmd))
        return purge_code

    agent.run, agent.run_streaming = _r, _s
    agent.paketmanager = lambda: "apt"
    agent.is_proxmox = lambda: False
    os.uname = lambda: _FakeUname(laufend)
    agent_vgl = agent.kernel_vergleich
    if vgl_code is None:
        agent.kernel_vergleich = _vgl
    try:
        agent.kernel_aufraeumen(sink)
    finally:
        (agent.run, agent.run_streaming, agent.paketmanager,
         agent.is_proxmox, os.uname) = _ENV_ECHT
        agent.kernel_vergleich = agent_vgl
    return aufrufe, strome, sink


# M1 (abschliessende Pruefung): die Faehigkeit fuer den Heartbeat wird je
# Prozess einmal ermittelt - is_proxmox() startet sonst bei jedem
# Heartbeat ein dpkg-query.
_pm_zaehler = []
_pm_echt, _pkm_echt = agent.is_proxmox, agent.paketmanager
agent.is_proxmox = lambda: _pm_zaehler.append(1) or False
agent.paketmanager = lambda: "apt"
try:
    if hasattr(agent, "_KERNEL_FAEHIG"):
        agent._KERNEL_FAEHIG = None
    _f1 = getattr(agent, "kernel_faehigkeit_gemerkt", lambda: None)()
    _f2 = getattr(agent, "kernel_faehigkeit_gemerkt", lambda: None)()
finally:
    agent.is_proxmox, agent.paketmanager = _pm_echt, _pkm_echt
check("Faehigkeit fuer den Heartbeat: einmal ermittelt, dann gemerkt",
      _f1 is True and _f2 is True and len(_pm_zaehler) == 1, (_f1, _f2, len(_pm_zaehler)))
_quelle_ag = (Path(agent.__file__)).read_text(encoding="utf-8")
_hb = _quelle_ag[_quelle_ag.find("\ndef main():"):]
_hb = _hb[:_hb.find("\ndef ", 10)]
check("Heartbeat nutzt die gemerkte Faehigkeit",
      "kernel_faehigkeit_gemerkt()" in _hb and "kernel_aufraeumen_moeglich()" not in _hb)
_en = _quelle_ag[_quelle_ag.find("def enroll"):]
_en = _en[:_en.find("\ndef ", 10)]
check("Enroll schickt die Faehigkeit nicht mehr (das Backend verwarf sie)",
      "kernel_aufraeumen_moeglich" not in _en, _en[:200])

_kauf = getattr(agent, "kernel_aufraeumen", None)
check("kernel_aufraeumen gibt es", callable(_kauf))
if callable(_kauf) and hasattr(agent, "kernel_vergleich"):
    _SIM_OK = (f"Purg linux-image-{_v43} [6.12.43-1] []\n"
               f"Purg linux-headers-{_v43} [6.12.43-1] []\n")
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK))
    _purge = [c for c in _str if "purge" in c]
    check("Simulation ok: genau ein 'apt-get -y purge'",
          len(_purge) == 1 and "apt-get" in _purge[0]
          and "-y" in _purge[0], _str)
    _namen = sorted(t for t in (_purge[0] if _purge else [])
                    if t.startswith("linux-"))
    check("Liste: Image + vorhandenes Begleitpaket, sonst nichts",
          _namen == sorted([f"linux-image-{_v43}",
                            f"linux-headers-{_v43}"]), _namen)
    check("nicht installiertes Paket (deinstall) fehlt in der Liste",
          f"linux-modules-extra-{_v43}" not in _namen)
    _simc = [c for c in _auf if _ist_sim(c)]
    check("Simulation lief vor dem Purge, mit Namen aus der Liste",
          len(_simc) == 1 and "purge" in _simc[0]
          and f"linux-image-{_v43}" in _simc[0], _simc)
    check("Protokoll nennt entfernten und behaltene Kernel",
          any(_v43 in z for z in _sk.zeilen)
          and any(_v118 in z for z in _sk.zeilen)
          and any(_v94 in z for z in _sk.zeilen), _sk.zeilen)
    check("kein Aufruf enthaelt sh -c",
          not any(c[:2] == ["sh", "-c"] or "sh" == c[0]
                  for c in _auf + _str), _auf + _str)

    # M4 (abschliessende Pruefung): Begleitpakete OHNE Variante derselben
    # Version gehoeren dazu - Debian 'linux-headers-<ver>-common', Ubuntu
    # 'linux-headers-<ver>'. Die Simulation prueft sie wie alle anderen.
    _basis43 = _v43[:-len("-amd64")]
    _dpkg_c = _DPKG_ZEILEN + (f"linux-headers-{_basis43}-common install ok installed\n"
                              f"linux-headers-{_v94[:-len('-amd64')]}-common install ok installed\n")
    _sim_c = _SIM_OK + f"Purg linux-headers-{_basis43}-common [6.12.43-1] []\n"
    _auf, _str, _sk = _aufraeum_lauf((0, _sim_c), dpkg=_dpkg_c)
    _purge = [c for c in _str if "purge" in c]
    _namen = sorted(t for t in (_purge[0] if _purge else []) if t.startswith("linux-"))
    check("Debian: linux-headers-<ver>-common des alten Kernels wird mit entfernt",
          f"linux-headers-{_basis43}-common" in _namen, _namen)
    check("... das -common des behaltenen Kernels nicht",
          not any("6.12.94" in n for n in _namen), _namen)
    _ub_alt, _ub_neu = "6.8.0-40-generic", "6.8.0-45-generic"
    _ub_mitte = "6.8.0-42-generic"
    _dpkg_u = "\n".join([f"linux-image-{v} install ok installed"
                         for v in (_ub_alt, _ub_mitte, _ub_neu)]
                        + ["linux-headers-6.8.0-40 install ok installed",
                           "linux-headers-6.8.0-40-generic install ok installed"]) + "\n"
    _sim_u = ("Purg linux-image-6.8.0-40-generic []\n"
              "Purg linux-headers-6.8.0-40-generic []\nPurg linux-headers-6.8.0-40 []\n")
    _vgl_echt = _vgl

    def _vgl_ubuntu(a, b):
        def n(r):
            return tuple(int(x) for x in re.findall(r"\d+", r.split("-generic")[0]))
        return (n(a) > n(b)) - (n(a) < n(b))

    _vgl = _vgl_ubuntu
    try:
        _auf, _str, _sk = _aufraeum_lauf((0, _sim_u), laufend=_ub_neu, dpkg=_dpkg_u)
    finally:
        _vgl = _vgl_echt
    _purge = [c for c in _str if "purge" in c]
    _namen = sorted(t for t in (_purge[0] if _purge else []) if t.startswith("linux-"))
    check("Ubuntu: linux-headers-<ver> ohne Variante wird mit entfernt",
          "linux-headers-6.8.0-40" in _namen, (_namen, _sk.zeilen))

    _SIM_FREMD = (f"Remv linux-image-amd64 [6.12.118-1] []\n"
                  f"Purg linux-image-{_v43} [6.12.43-1] []\n")
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_FREMD))
    check("fremdes Remv: kein 'purge -y'",
          not [c for c in _str if "purge" in c], _str)
    check("fremdes Remv: Protokoll nennt linux-image-amd64",
          any("linux-image-amd64" in z for z in _sk.zeilen), _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf(
        (0, f"Purg linux-image-{_v43} []\nPurg grub-pc [1] []\n"))
    check("fremdes Purg: kein 'purge -y', Name im Protokoll",
          not _str and any("grub-pc" in z for z in _sk.zeilen), _sk.zeilen)
    # 0.54.0: auch Installieren oder Konfigurieren in der Simulation ist
    # fremd - ein purge, der etwas nachzieht, ist nicht mehr "nur alte
    # Kernel entfernen".
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK + "Inst libfoo1 (1.0 stable [amd64])\n"))
    check("Simulation mit Inst: kein 'purge -y', Name im Protokoll",
          not _str and any("libfoo1" in z for z in _sk.zeilen), _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK + "Conf grub-pc (2.12 stable [amd64])\n"))
    check("Simulation mit Conf eines fremden Pakets: kein 'purge -y'",
          not _str and any("grub-pc" in z for z in _sk.zeilen), _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_FREMD))
    check("abgebrochene Simulation: keine Zeile 'entferne ' im Protokoll",
          not any("entferne " in z for z in _sk.zeilen), _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK))
    check("bestandene Simulation: genau eine Zeile 'entferne ', danach der Purge",
          sum("entferne " in z for z in _sk.zeilen) == 1 and len(_str) == 1,
          _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf((100, "E: kaputt\n" + _SIM_OK))
    check("Simulation mit Code 100: nicht purgen",
          not _str and any("100" in z for z in _sk.zeilen), _sk.zeilen)

    try:
        _auf, _str, _sk = _aufraeum_lauf((0, ""), run_wirft=True)
        _wurf = None
    except Exception as exc:  # noqa: BLE001
        _wurf, _sk, _str = exc, _Sink(), []
    check("Ausnahme in run: keine Ausnahme nach aussen", _wurf is None,
          repr(_wurf))
    check("Ausnahme in run: Protokollzeile, kein Purge",
          not _str and any("Platte weg" in z for z in _sk.zeilen),
          _sk.zeilen)

    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK), laufend="6.12.7+deb13-amd64")
    check("laufender Kernel nicht unter den installierten: nichts, mit Grund",
          not _str and not [c for c in _auf if _ist_sim(c)]
          and any("6.12.7+deb13-amd64" in z for z in _sk.zeilen), _sk.zeilen)
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK), laufend=_v94)
    check("118 wartet auf Neustart: nichts zu entfernen, kein Purge",
          not _str, _str)
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK), purge_code=100)
    check("Purge scheitert: kein Wurf, Fehlzeile im Protokoll",
          any("100" in z for z in _sk.zeilen), _sk.zeilen)

# dpkg scheitert (Zeitueberschreitung 124): nichts entfernen, nie raten
    _auf, _str, _sk = _aufraeum_lauf((0, _SIM_OK), vgl_code=124)
    check("dpkg-Vergleich scheitert (124): kein purge",
          not _str and not [c for c in _auf if _ist_sim(c)], _str)
    check("dpkg-Vergleich scheitert (124): Protokollzeile mit Code",
          any("124" in z for z in _sk.zeilen), _sk.zeilen)

# der Versionsvergleich im Betrieb: dpkg --compare-versions, als Liste
_vg = getattr(agent, "kernel_vergleich", None)
check("kernel_vergleich gibt es", callable(_vg))
if callable(_vg):
    _cmds = []

    def _r2(cmd, timeout=None, **kw):
        _cmds.append(list(cmd))
        a, op, b = cmd[2], cmd[3], cmd[4]
        ka = tuple(int(x) for x in re.findall(r"\d+", a))
        kb = tuple(int(x) for x in re.findall(r"\d+", b))
        return (0 if (op == "gt" and ka > kb) or (op == "lt" and ka < kb)
                else 1), ""

    _echt_run = agent.run
    agent.run = _r2
    try:
        _g = (_vg("6.12.118+deb13-amd64", "6.12.94+deb13-amd64"),
              _vg("6.12.43+deb13-amd64", "6.12.94+deb13-amd64"),
              _vg("6.12.43+deb13-amd64", "6.12.43+deb13-amd64"))
    finally:
        agent.run = _echt_run
    check("kernel_vergleich: groesser, kleiner, gleich",
          _g[0] > 0 and _g[1] < 0 and _g[2] == 0, _g)
    check("kernel_vergleich ruft dpkg --compare-versions als Liste",
          bool(_cmds) and all(c[:2] == ["dpkg", "--compare-versions"]
                              for c in _cmds), _cmds)


# ======================================================================
# Kernel aufraeumen auf SUSE (0.54.0)
# ======================================================================
print()
print("--- Kernel aufraeumen: SUSE ---")

# Gemessen auf openSUSE Leap 16.0 (LC_ALL=C), gekuerzt.
_ZYP_PK = ("Running kernel arch: x86_64\n\nResolving package dependencies...\n\n"
           "The following 4 packages are going to be REMOVED:\n"
           "  kernel-default-6.12.0-160000.35.1 kernel-default-6.12.0-160000.37.1\n"
           "  kernel-default-extra-6.12.0-160000.35.1 kernel-default-extra-6.12.0-160000.37.1\n"
           "\n4 packages to remove.\n")


def _zyp_aufraeumen(dry, echt_code=0, laufend="6.12.0-160000.41-default"):
    """kernel_aufraeumen() auf zypper; gibt (Aufrufe, Streams, Sink)."""
    aufrufe, strome, sink = [], [], _Sink()

    def _r(cmd, timeout=None, **kw):
        aufrufe.append(list(cmd))
        return dry if "--dry-run" in cmd else (0, "")

    def _s(cmd, sink_, timeout=7200, progress_prefix=None):
        strome.append(list(cmd))
        return echt_code

    echt = (agent.run, agent.run_streaming, agent.paketmanager, agent.is_proxmox, os.uname)
    agent.run, agent.run_streaming = _r, _s
    agent.paketmanager = lambda: "zypper"
    agent.is_proxmox = lambda: False
    os.uname = lambda: _FakeUname(laufend)
    try:
        agent.kernel_aufraeumen(sink)
    finally:
        (agent.run, agent.run_streaming, agent.paketmanager, agent.is_proxmox,
         os.uname) = echt
    return aufrufe, strome, sink


_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK))
check("SUSE: Trockenlauf von purge-kernels vor dem echten Lauf",
      any(c[:1] == ["zypper"] and "purge-kernels" in c and "--dry-run" in c for c in _a),
      _a)
check("SUSE: genau ein echter 'zypper -n purge-kernels'",
      len(_s) == 1 and _s[0][0] == "zypper" and "purge-kernels" in _s[0]
      and "--dry-run" not in _s[0] and "--non-interactive" in _s[0], _s)
check("SUSE: Protokoll nennt die zu entfernenden Pakete",
      any("kernel-default-6.12.0-160000.35.1" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK.replace(
    "kernel-default-extra-6.12.0-160000.37.1", "grub2-2.12-1")))
check("SUSE: Trockenlauf entfernt ein Nicht-Kernel-Paket -> Abbruch",
      not _s and any("grub2" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK + "\nThe following NEW package is going to be installed:\n  foo\n"))
check("SUSE: Trockenlauf installiert etwas -> Abbruch",
      not _s and any("foo" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((7, "System management is locked"))
check("SUSE: Trockenlauf Code 7 -> kein Lauf, Code im Protokoll",
      not _s and any("Code 7" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, "Resolving package dependencies...\n\nNothing to do.\n"))
check("SUSE: nichts zu entfernen -> kein Lauf",
      not _s and any("nichts zu entfernen" in z for z in _k.zeilen), _k.zeilen)
# Gesamtpruefung, Befund 3: ohne 'running' in multiversion.kernels wuerde
# purge-kernels nach dem Patchen den noch laufenden Kernel entfernen.
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK), laufend="6.12.0-160000.37-default")
check("SUSE: Trockenlauf wuerde den laufenden Kernel entfernen -> Abbruch",
      not _s and any("laufend" in z and "6.12.0-160000.37" in z for z in _k.zeilen),
      _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK), laufend="6.12.0-160000.3-default")
check("SUSE: Versionspraefix (…000.3 vs …000.35) ist kein Treffer",
      len(_s) == 1, _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((124, "Zeitueberschreitung"))
check("SUSE: Trockenlauf Zeitueberschreitung -> kein Lauf",
      not _s and any("Code 124" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK), echt_code=124)
check("SUSE: echter Lauf Zeitueberschreitung -> Fehlzeile, nicht 'entfernt'",
      any("Code 124" in z and "fehlgeschlagen" in z for z in _k.zeilen)
      and not any("alte Kernel entfernt" in z for z in _k.zeilen), _k.zeilen)
_a, _s, _k = _zyp_aufraeumen((0, _ZYP_PK), echt_code=8)
check("SUSE: echter Lauf scheitert -> Fehlzeile mit Code, kein Wurf",
      any("Code 8" in z and "fehlgeschlagen" in z for z in _k.zeilen), _k.zeilen)


# ======================================================================
# Faehigkeit und Heartbeat
# ======================================================================
print()
print("--- Kernel aufraeumen: Faehigkeit ---")
_moeg = getattr(agent, "kernel_aufraeumen_moeglich", None)
check("kernel_aufraeumen_moeglich gibt es", callable(_moeg))
if callable(_moeg):
    _echt_f = (agent.paketmanager, agent.is_proxmox)
    try:
        for _mgr, _pve, _soll in (("apt", False, True), ("apt", True, False),
                                  ("zypper", False, True),
                                  ("dnf", False, False), ("", False, False)):
            agent.paketmanager = lambda m=_mgr: m
            agent.is_proxmox = lambda p=_pve: p
            check(f"moeglich: {_mgr or 'kein'} / proxmox={_pve} -> {_soll}",
                  _moeg() is _soll, _moeg())
    finally:
        agent.paketmanager, agent.is_proxmox = _echt_f

# Beide Stellen, die den Heartbeat-/Anmeldeinhalt bauen, melden das Feld.
_stellen = [d for d in ast.walk(_baum) if isinstance(d, ast.Dict)
            and any(isinstance(k, ast.Constant) and k.value == "os_version"
                    for k in d.keys)]
check("zwei Stellen bauen die os_version-Nutzlast", len(_stellen) == 2,
      len(_stellen))
# Seit der abschliessenden Pruefung (M2) meldet nur der Heartbeat das Feld,
# und zwar gemerkt (M1); die Anmeldung verwarf es im Backend ohnehin.
_werte = []
for _d in _stellen:
    _schl = {k.value: v for k, v in zip(_d.keys, _d.values)
             if isinstance(k, ast.Constant)}
    _w = _schl.get("kernel_aufraeumen_moeglich")
    _werte.append(ast.unparse(_w) if _w is not None else None)
check("genau eine Nutzlast meldet die Faehigkeit, gemerkt",
      sorted(_werte, key=str) == sorted([None, "kernel_faehigkeit_gemerkt()"], key=str),
      _werte)


# ======================================================================
# Patch-Auftrag ruft das Aufraeumen nur auf Wunsch und nach Erfolg
# ======================================================================
print()
print("--- Kernel aufraeumen: Patch-Auftrag ---")
_ATTR = ("api", "reboot_reasons", "IS_WINDOWS", "patch_linux", "do_scan",
         "trigger_reboot", "bericht_abliefern", "kernel_aufraeumen",
         "reboot_required_strong")


_BERICHTE = []


def _job(params, patch_ok, scan_wirft=False, neustart=False):
    """handle_job(patch) mit Attrappen; Aufrufe von kernel_aufraeumen."""
    echt = {n: getattr(agent, n) for n in _ATTR}
    gerufen = []
    reihe = []
    _BERICHTE.clear()
    agent.api = lambda *a, **kw: {"approved": False, "reason": "Test"}
    agent.reboot_reasons = lambda: (["kernel"] if neustart else [])
    agent.reboot_required_strong = lambda: neustart
    agent.IS_WINDOWS = False
    agent.patch_linux = lambda sink: patch_ok
    agent.kernel_aufraeumen = lambda sink: (gerufen.append(1),
                                            reihe.append("kern"))
    def _scan(job_id=None):
        reihe.append("scan")
        if scan_wirft:
            raise RuntimeError("apt-Simulation fehlgeschlagen (Code 100)")
        return {"found": 0}
    agent.do_scan = _scan
    agent.trigger_reboot = lambda d: None
    agent.bericht_abliefern = lambda b: (_BERICHTE.append(b), True)[1]
    try:
        agent.handle_job({"id": 1, "type": "patch", "params": params})
    finally:
        for n, w in echt.items():
            setattr(agent, n, w)
    return len(gerufen), reihe


_n, _reihe = _job({"kernel_aufraeumen": True}, True)
check("Patch ok + Parameter wahr: genau ein Aufruf", _n == 1, _n)
check("Aufraeumen vor dem Nachlauf-Scan", _reihe[:2] == ["kern", "scan"],
      _reihe)
for _txt, _par, _ok in (("Parameter falsch", {"kernel_aufraeumen": False}, True),
                        ("Parameter fehlt", {}, True),
                        ("Parameter als Text 'true'",
                         {"kernel_aufraeumen": "true"}, True),
                        ("Patch fehlgeschlagen", {"kernel_aufraeumen": True},
                         False)):
    _n, _ = _job(_par, _ok)
    check(f"{_txt}: kein Aufruf", _n == 0, _n)



# 0.54.0: scheitert der Nachlauf-Scan, steht das im Patchbericht - sonst
# bliebe der Host trotz kaputter Pruefung unmarkiert.
print("--- Nachlauf-Scan im Patchbericht ---")


def _ergebnis():
    return [b.get("result") or {} for b in _BERICHTE]


_job({}, True, scan_wirft=True)
check("Nachlauf scheitert, Patch ok: Bericht traegt nachlauf_fehlgeschlagen",
      _BERICHTE and all(e.get("nachlauf_fehlgeschlagen") is True for e in _ergebnis()),
      _BERICHTE)
_job({}, False, scan_wirft=True)
check("Nachlauf scheitert, Patch gescheitert: Vermerk auch dort",
      _BERICHTE and _BERICHTE[-1].get("state") == "failed"
      and _ergebnis()[-1].get("nachlauf_fehlgeschlagen") is True, _BERICHTE)
_job({}, True, scan_wirft=True, neustart=True)
check("Nachlauf scheitert, Neustart nicht freigegeben: Vermerk im Bericht",
      _BERICHTE and _ergebnis()[-1].get("nachlauf_fehlgeschlagen") is True
      and _ergebnis()[-1].get("reboot_required") is True, _BERICHTE)
_job({}, True)
check("Nachlauf ok: kein Vermerk",
      _BERICHTE and all("nachlauf_fehlgeschlagen" not in e for e in _ergebnis()),
      _BERICHTE)

print(f"\nFehler: {fails}")
print("Reihe vollstaendig")
raise SystemExit(1 if fails else 0)
