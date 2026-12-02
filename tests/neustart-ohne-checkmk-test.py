"""
CO-37 - automatischer Neustart nach einem geplanten Patch ohne Checkmk-Ziel.

Bis Release B lehnte agent_pre_reboot() den Neustart eines Patch-Auftrags
aus dem Zeitplan ab, sobald keine Downtime gesetzt werden konnte. Wer
CO-37 ohne Checkmk betreibt, bekam nach einem geplanten Patch also nie
einen Neustart - und Hosts einer Testumgebung stehen oft gar nicht in
Checkmk.

Jetzt gilt fuer Auftraege mit params.scheduled (Host- und Bereichszeitplan):
- kein Checkmk angebunden -> Neustart ohne Downtime
- Checkmk angebunden, aber kein Ziel verknuepft -> Neustart ohne Downtime
- Ziel verknuepft -> wie bisher: scheitert die Downtime, kein Neustart

Neustarts von Hand bleiben, wie sie sind.

Braucht kein Backend und kein Netz.

    python3 tests/neustart-ohne-checkmk-test.py
"""
import os
import sys
import tempfile
from pathlib import Path

WURZEL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp())
os.environ["CO37_DB"] = f"sqlite:///{TMP}/neustart.db"
os.environ["CO37_DATA"] = str(TMP)
os.environ["CO37_SECRET_KEY"] = "test"

sys.path.insert(0, str(WURZEL / "backend"))
import main  # noqa: E402
import models  # noqa: E402
from crypto import encrypt  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(label, ok, extra=""):
    global fails
    if not ok:
        fails += 1
    print(f"{'ok    ' if ok else 'FEHLER'} {label}{'  -> ' + str(extra) if extra else ''}")


def checkmk_anbinden(an: bool):
    with main.Session(main.engine) as s:
        for key, wert in (("cmk_url", "https://cmk.example"), ("cmk_site", "s"),
                          ("cmk_user", "u"), ("cmk_secret", encrypt("geheim"))):
            row = s.get(models.Setting, key)
            if an:
                if row:
                    row.value = wert
                else:
                    row = models.Setting(key=key, value=wert)
                s.add(row)
            elif row:
                s.delete(row)
        s.commit()


def host_setzen(host_id, **felder):
    with main.Session(main.engine) as s:
        h = s.get(models.Host, host_id)
        for k, v in felder.items():
            setattr(h, k, v)
        s.add(h)
        s.commit()


def auftrag(host_id, params):
    with main.Session(main.engine) as s:
        j = models.Job(host_id=host_id, job_type=models.JobType.patch, params=params)
        s.add(j)
        s.commit()
        return j.id


def protokoll(job_id):
    with main.Session(main.engine) as s:
        return s.get(models.Job, job_id).log or ""


GEPLANT = {"scheduled": True, "reboot_if_needed": True, "downtime_minutes": 30}

# Wessen Verknuepfung die Downtime bekommt, ohne Checkmk zu befragen: die
# Ersatzfunktion merkt sich die Quelle und laesst das Abrufen scheitern -
# dann wird nicht neu gestartet, und es geht nichts ins Netz.
QUELLEN = []


async def ziele_mitschneiden(quelle, cmk):
    QUELLEN.append(type(quelle).__name__)
    raise main.CheckmkError("nicht erreichbar (Test)")

with TestClient(main.app) as klient:
    anmeldung = klient.post("/api/v1/agent/enroll", json={
        "hostname": "TEST-NEUSTART01", "os_type": "linux",
        "os_version": "Debian 13", "agent_version": "0.53.0"})
    token = (anmeldung.json() or {}).get("agent_token", "")
    check("Testhost angemeldet", bool(token), anmeldung.status_code)
    with main.Session(main.engine) as s:
        hid = s.exec(main.select(models.Host).where(
            models.Host.hostname == "TEST-NEUSTART01")).first().id
    # Freigegeben, Wartungsfenster leer (jederzeit), Richtlinie erlaubt
    host_setzen(hid, approval_state=models.ApprovalState.approved,
                maintenance_window=None, auto_reboot=True,
                checkmk_hosts=[], checkmk_downtime_all=False)

    def freigabe(params):
        jid = auftrag(hid, dict(params))
        r = klient.post(f"/api/v1/agent/pre-reboot?job_id={jid}",
                        headers={"X-Agent-Token": token})
        return r.status_code, (r.json() if r.status_code == 200 else r.text), jid

    print("--- Geplanter Patch ohne Checkmk ---")
    checkmk_anbinden(False)
    code, res, jid = freigabe(GEPLANT)
    check("ohne Checkmk: freigegeben ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    check("Protokoll nennt den Grund", "kein Checkmk angebunden" in protokoll(jid),
          protokoll(jid))

    host_setzen(hid, checkmk_hosts=["rest-von-frueher"])
    code, res, jid = freigabe(GEPLANT)
    check("ohne Checkmk, aber alte Verknuepfung am Host: freigegeben",
          code == 200 and res.get("approved") is True, (code, res))
    host_setzen(hid, checkmk_hosts=[])

    print("--- Geplanter Patch mit Checkmk, Host nicht verknuepft ---")
    checkmk_anbinden(True)
    code, res, jid = freigabe(GEPLANT)
    check("mit Checkmk, ohne Verknuepfung: freigegeben ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    check("Protokoll nennt die fehlende Verknuepfung",
          "keine Checkmk-Verknuepfung" in protokoll(jid), protokoll(jid))

    print("--- Bereichszeitplan, Bereich nicht verknuepft ---")
    with main.Session(main.engine) as s:
        bereich = models.Area(name="Testumgebung", checkmk_hosts=[],
                              checkmk_downtime_all=False)
        s.add(bereich)
        s.commit()
        aid = bereich.id
    # Host ebenfalls ohne Verknuepfung - mit einer springt sie ein
    # (Block "Bereichslauf, Bereich ohne Ziel, Host verknuepft").
    host_setzen(hid, area_id=aid, checkmk_hosts=[])
    code, res, jid = freigabe({**GEPLANT, "source_area_id": aid})
    check("Bereich ohne Verknuepfung: freigegeben ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    host_setzen(hid, area_id=None, checkmk_hosts=[])

    print("--- Nachschlag nach einem Bereichslauf ---")
    # Hat ein Bereichslauf die Kette eroeffnet, traegt der Nachschlag
    # dessen source_area_id (scheduling.patch_auftraege_planen) - die
    # Downtime gilt dann wie beim Eroeffner dem Bereich.
    with main.Session(main.engine) as s:
        verknuepft = models.Area(name="Produktion", checkmk_hosts=["cluster-01"],
                                 checkmk_downtime_all=False)
        s.add(verknuepft)
        s.commit()
        vid = verknuepft.id
    host_setzen(hid, area_id=vid, checkmk_hosts=[])
    original_ziele = main.downtime_targets
    main.downtime_targets = ziele_mitschneiden
    QUELLEN.clear()
    try:
        code, res, jid = freigabe({**GEPLANT, "followup": True, "source_area_id": vid})
    finally:
        main.downtime_targets = original_ziele
    check("Nachschlag, Bereich verknuepft, Host nicht: kein Neustart ohne Downtime",
          code == 200 and not (res.get("approved") is True
                               and res.get("downtime_set") is False), (code, res))
    check("Nachschlag: die Downtime gilt der Verknuepfung des Bereichs",
          QUELLEN == ["Area"], QUELLEN)

    print("--- Der Nachschlag erbt den Bereich nur vom Eroeffner ---")
    import scheduling  # noqa: E402

    class _Meldung:
        reboot_pending = False
        reboot_required = False

    def nachschlag_nach(eroeffner_params):
        with main.Session(main.engine) as s:
            for j in s.exec(main.select(models.Job).where(
                    models.Job.host_id == hid,
                    models.Job.state.in_([models.JobState.pending,
                                          models.JobState.running]))).all():
                j.state = models.JobState.done
                s.add(j)
            s.add(models.Job(host_id=hid, job_type=models.JobType.patch,
                             state=models.JobState.done, params=eroeffner_params))
            h = s.get(models.Host, hid)
            h.patch_followup_left = 1
            h.updates_available = 3
            s.add(h)
            s.commit()
            scheduling.patch_auftraege_planen(s, h, _Meldung())
            s.commit()
            neu = s.exec(main.select(models.Job).where(
                models.Job.host_id == hid, models.Job.job_type == models.JobType.patch)
                .order_by(models.Job.id.desc())).first()
            return dict(neu.params or {})

    p = nachschlag_nach({"scheduled": True, "source_area_id": vid, "reboot_if_needed": True})
    check("Kette aus einem Bereichslauf: Nachschlag traegt source_area_id",
          p.get("followup") is True and p.get("source_area_id") == vid, p)
    p = nachschlag_nach({"scheduled": True, "reboot_if_needed": True})
    check("Kette aus dem eigenen Zeitplan: Nachschlag ohne source_area_id",
          p.get("followup") is True and "source_area_id" not in p, p)

    # 0.54.0: in einer Bereichskette gelten auch Neustart und Downtime-Dauer
    # des Bereichs, nicht die des Hosts.
    print("--- Der Nachschlag nimmt Neustart und Downtime vom Bereich ---")

    def bereich_setzen(area_id, **felder):
        with main.Session(main.engine) as s:
            a = s.get(models.Area, area_id)
            for k, v in felder.items():
                setattr(a, k, v)
            s.add(a)
            s.commit()

    host_setzen(hid, patch_auto_reboot=False, downtime_minutes=15)
    bereich_setzen(vid, patch_auto_reboot=True, downtime_minutes=45)
    p = nachschlag_nach({"scheduled": True, "source_area_id": vid, "reboot_if_needed": True})
    check("Bereichskette: reboot_if_needed vom Bereich (True)",
          p.get("reboot_if_needed") is True, p)
    check("Bereichskette: downtime_minutes vom Bereich (45)",
          p.get("downtime_minutes") == 45, p)
    host_setzen(hid, patch_auto_reboot=True, downtime_minutes=15)
    bereich_setzen(vid, patch_auto_reboot=False, downtime_minutes=45)
    p = nachschlag_nach({"scheduled": True, "source_area_id": vid, "reboot_if_needed": False})
    check("Bereichskette, Bereich ohne Neustart: reboot_if_needed False",
          p.get("reboot_if_needed") is False, p)
    p = nachschlag_nach({"scheduled": True, "reboot_if_needed": True})
    check("eigene Kette: Werte des Hosts (True, 15)",
          p.get("reboot_if_needed") is True and p.get("downtime_minutes") == 15, p)
    p = nachschlag_nach({"scheduled": True, "source_area_id": 999999, "reboot_if_needed": True})
    check("Bereich gibt es nicht mehr: Werte des Hosts, kein Absturz",
          p.get("followup") is True and p.get("reboot_if_needed") is True
          and p.get("downtime_minutes") == 15, p)
    # Gesamtpruefung, Befund 4: massgeblich ist, was der ERoeffner tat.
    # Eine Bereichseinstellung, die mitten in der Kette geaendert wird,
    # aendert den Nachschlag nicht.
    host_setzen(hid, patch_auto_reboot=False, downtime_minutes=15)
    bereich_setzen(vid, patch_auto_reboot=False, downtime_minutes=45)
    p = nachschlag_nach({"scheduled": True, "source_area_id": vid,
                         "reboot_if_needed": True, "downtime_minutes": 20})
    check("Eroeffner mit Neustart, Bereich inzwischen ohne: Nachschlag startet neu",
          p.get("reboot_if_needed") is True and p.get("downtime_minutes") == 20, p)
    # Manueller Bereichslauf: nur source_area_id. Der Eroeffner startete nach
    # host.auto_reboot neu (Vorgabe in agent_pre_reboot) - der Nachschlag
    # muss dasselbe tun, also keinen eigenen Wert setzen.
    p = nachschlag_nach({"source_area_id": vid})
    check("manueller Bereichslauf: Nachschlag ohne eigenes reboot_if_needed",
          p.get("followup") is True and "reboot_if_needed" not in p, p)
    bereich_setzen(vid, patch_auto_reboot=False, downtime_minutes=30)
    host_setzen(hid, patch_auto_reboot=False, downtime_minutes=30)

    print("--- Bereichslauf, Bereich ohne Ziel, Host verknuepft ---")
    host_setzen(hid, area_id=aid, checkmk_hosts=["web-eigen"])
    main.downtime_targets = ziele_mitschneiden
    QUELLEN.clear()
    try:
        code, res, jid = freigabe({**GEPLANT, "source_area_id": aid})
    finally:
        main.downtime_targets = original_ziele
    check("Bereich ohne Ziel, Host verknuepft: kein Neustart ohne Downtime",
          code == 200 and not (res.get("approved") is True
                               and res.get("downtime_set") is False), (code, res))
    check("dann gilt die Downtime der Verknuepfung des Hosts",
          QUELLEN == ["Host"], QUELLEN)
    host_setzen(hid, area_id=vid, checkmk_hosts=[])
    # Abschliessende Pruefung I1: eroeffnete der EIGENE Zeitplan des Hosts
    # die Kette, zaehlt die Verknuepfung des Bereichs nicht - sonst setzte
    # der Nachschlag eine Downtime (bis hin zu "alle Checkmk-Hosts"), wo
    # der erste Neustart derselben Kette keine hatte.
    code, res, jid = freigabe({**GEPLANT, "followup": True})
    check("Nachschlag aus dem eigenen Zeitplan: Bereich zaehlt nicht, ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    host_setzen(hid, area_id=aid)
    code, res, jid = freigabe({**GEPLANT, "followup": True})
    check("Nachschlag, Bereich ebenfalls ohne Verknuepfung: ohne Downtime freigegeben",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    host_setzen(hid, area_id=None)

    print("--- 'Jetzt patchen' mit Neustart per Richtlinie ---")
    # Kein scheduled, kein manual: der Host startet nach seiner Richtlinie
    # (auto_reboot) neu. Gleiche Regel wie beim geplanten Patch.
    JETZT = {"downtime_minutes": 30}
    checkmk_anbinden(False)
    code, res, jid = freigabe(JETZT)
    check("Jetzt patchen ohne Checkmk: freigegeben ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    checkmk_anbinden(True)
    code, res, jid = freigabe(JETZT)
    check("Jetzt patchen, Host nicht verknuepft: freigegeben ohne Downtime",
          code == 200 and res.get("approved") is True and res.get("downtime_set") is False,
          (code, res))
    host_setzen(hid, auto_reboot=False)
    code, res, jid = freigabe(JETZT)
    check("Jetzt patchen ohne Richtlinie: weiter kein Neustart",
          code == 200 and res.get("approved") is False, (code, res))
    host_setzen(hid, auto_reboot=True)

    print("--- Checkmk eingerichtet, Zugang unlesbar ---")
    # Schluessel gewechselt oder Klartext-Rest: get_checkmk() liefert None,
    # eingerichtet ist Checkmk trotzdem. Dann nicht still ohne Downtime.
    with main.Session(main.engine) as s:
        row = s.get(models.Setting, "cmk_secret")
        row.value = "enc:v1:nicht-entschluesselbar"
        s.add(row)
        s.commit()
    code, res, jid = freigabe(GEPLANT)
    check("unlesbares Secret: geplanter Patch startet nicht ohne Downtime",
          code == 200 and res.get("approved") is False, (code, res))
    check("und das Protokoll nennt den Grund",
          "Zugang nicht nutzbar" in protokoll(jid), protokoll(jid))
    checkmk_anbinden(True)

    print("--- Gegenproben: unveraendert ---")
    code, res, jid = freigabe({"manual": True, "downtime_minutes": 30})
    check("Handauftrag ohne Verknuepfung wird weiter abgelehnt",
          code == 200 and res.get("approved") is False, (code, res))

    host_setzen(hid, checkmk_hosts=["web-01"])
    original = main.downtime_targets

    async def scheitert(*a, **kw):
        raise main.CheckmkError("nicht erreichbar")

    main.downtime_targets = scheitert
    try:
        code, res, jid = freigabe(GEPLANT)
    finally:
        main.downtime_targets = original
    check("geplanter Patch MIT Verknuepfung, Checkmk scheitert: kein Neustart",
          code == 200 and res.get("approved") is False, (code, res))

print()
print("Alles gruen." if not fails else f"{fails} Fehler.")
print("Reihe vollstaendig")
sys.exit(1 if fails else 0)
