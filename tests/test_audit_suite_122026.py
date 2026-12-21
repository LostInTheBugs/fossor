"""Suite de l'audit (12/2026) : points restés ouverts après les commits du 21/12.

Exclusion des devices (heures chères), ``simulate=False`` qui ne force plus le
réel, proposition de rentabilité sans net positif, fraîcheur minimale, durée CPU
limitée, date de fin requise, import d'analyses par URL, note auto_launch du
contexte Hermes, pages Profils et Machines (réponses décodées, échappement).
"""

from __future__ import annotations

import re
import socket
import uuid
from pathlib import Path

import pytest

from app import analyses as A
from app import energy_rules as ER
from app import rentability
from app import rules as R
from app.database import SessionLocal
from app.models import Device, Machine, MinerProfile, Rule

STATIC = Path(__file__).resolve().parent.parent / "static"


# ── 2. Heures chères : un device exclu n'est jamais touché ─────────────
def _energy_rule(**kwargs):
    base = {"enabled": True, "threshold_eur_kwh": 0.30, "trigger_negative_net": True,
            "simulation": True, "exclude_device_uuids": ["gpu-x"]}
    base.update(kwargs)
    return ER.normalize_rule(base)


def _energy_machines():
    return [{
        "machine_id": 1, "name": "rig-a", "net_eur_day": 0.5,
        "devices": [
            {"uuid": "gpu-x", "kind": "gpu", "index": 0,
             "power_limit_min_w": 100, "power_limit_max_w": 300, "power_limit_default_w": 250},
            {"uuid": "gpu-1", "kind": "gpu", "index": 1,
             "power_limit_min_w": 100, "power_limit_max_w": 300, "power_limit_default_w": 250},
        ],
    }]


@pytest.mark.parametrize("mode", ["stop", "reduce", "power_limit"])
def test_device_exclu_intact_dans_chaque_mode(mode):
    rule = _energy_rule(mode=mode, keep_devices=1, priority=["gpu-x", "gpu-1"])
    decision = ER.decide(rule, price_eur_kwh=0.35, machines=_energy_machines())
    entry = decision["machines"][0]
    assert "gpu-x" not in {a["uuid"] for a in entry["actions"]}
    untouched = {u["uuid"]: u["why"] for u in entry["untouched"]}
    assert "exclu" in untouched["gpu-x"]
    # Le device exclu ne compte pas parmi les conservés : gpu-1 reste géré.
    assert "gpu-1" in {a["uuid"] for a in entry["actions"]}


# ── 3. simulate=False ne force pas le réel sur une machine non armée ───
async def test_simulate_false_reste_simule_sur_machine_non_armee(monkeypatch):
    from app import energy, pilotage
    from app import rule_runner as RR

    monkeypatch.setattr(ER, "get_rule", lambda db: _energy_rule(mode="stop", simulation=False))
    monkeypatch.setattr(energy, "current_price", lambda db, moment: {"price_eur_kwh": 0.50})
    monkeypatch.setattr(energy, "build_report", lambda db, period, quotes=None, now=None: {})
    monkeypatch.setattr(pilotage, "simulated_for", lambda db, machine: True)
    with SessionLocal() as db:
        machine = Machine(uuid=str(uuid.uuid4()), name="rig-non-arme", host="10.99.0.9",
                          ssh_user="tester", auth_type="password", usage="gpu", enabled=True)
        db.add(machine)
        db.commit()
        payload = [{"machine_id": machine.id, "name": machine.name, "net_eur_day": 1.0,
                    "devices": [{"uuid": "gpu-1", "kind": "gpu", "index": 0}]}]
        monkeypatch.setattr(RR, "machines_payload", lambda db, report: payload)
        out = await RR.evaluate(db, simulate=False)
    assert out["decision"]["active"] is True
    assert out["decision"]["simulated"] is True
    assert out["executed"] == []


# ── 4. Rentabilité : jamais de proposition à perte ─────────────────────
def test_proposition_absente_sans_net_positif():
    rows = [{"tag": "AAA", "net_eur_day": -0.2}, {"tag": "BBB", "net_eur_day": None}]
    assert rentability.proposal(rows) is None
    assert rentability.proposal([]) is None
    assert rentability.proposal(rows + [{"tag": "CCC", "net_eur_day": 0.3}])["tag"] == "CCC"


# ── 5. Fraîcheur minimale, durée CPU limitée, date de fin requise ──────
def _seed(db, kind="gpu"):
    db.expire_on_commit = False
    machine = Machine(uuid=str(uuid.uuid4()), name="rig-audit", host="10.99.0.7",
                      ssh_user="tester", auth_type="password", usage="both", enabled=True)
    db.add(machine)
    db.commit()
    device = Device(uuid=str(uuid.uuid4()), machine_id=machine.id, kind=kind, index=0,
                    vendor="Test", model="Carte test", present=True,
                    enabled_for_mining=True, role="default_and_spec")
    profile = MinerProfile(
        uuid=str(uuid.uuid4()), name=f"Profil NEB {uuid.uuid4().hex[:6]}", coin="NEB", wallet="WALLET-TEST",
        pool="stratum+tcp://pool.exemple.tld:3333", software="custom",
        binary_url="http://127.0.0.1:9/mineur.tar.gz", sha256="b" * 64,
        binary_path="mineur", version="1.0.0",
        cmdline="mineur --wallet {wallet} --pool {pool}", execution_mode="host",
    )
    db.add(device)
    db.add(profile)
    db.commit()
    return device, profile


def _validate(candidate, kind="gpu", end_at="2026-11-21T10:00:00+00:00", params=None):
    db = SessionLocal()
    try:
        device, profile = _seed(db, kind)
        for rule_id, value in (params or {}).items():
            rule = db.get(Rule, rule_id)
            rule.params = {**(rule.params or {}), **value}
            db.commit()
        data = R.ProposalIn(
            coin="NEB", profile_id=profile.id, device_uuids=[device.uuid],
            start_at="2026-11-20T10:00:00+00:00", end_at=end_at,
            execution_mode="host", note="test", candidate=candidate,
        )
        verdict = R.validate_proposal(db, data)
        return {reason["code"] for reason in verdict["reasons"]}
    finally:
        db.close()


GOOD = {"age_hours": 5, "network_share_pct": 1.5}


def test_fraicheur_minimale_verifiee():
    codes = _validate(GOOD, params={"freshness": {"min_hours": 12}})
    assert "candidate_too_new" in codes
    assert "candidate_too_new" not in _validate({**GOOD, "age_hours": 24},
                                                params={"freshness": {"min_hours": 12}})


def test_duree_cpu_limitee_verifiee():
    # Une base par test : le cas « illimité » (défaut) d'abord, puis la limite.
    assert "cpu_duration_too_long" not in _validate(GOOD, kind="cpu")
    limited = {"cpu_duration": {"unlimited": False, "hours": 12}}
    assert "cpu_duration_too_long" in _validate(GOOD, kind="cpu", params=limited)


def test_date_de_fin_requise_quand_une_duree_est_active():
    assert "gpu_end_required" in _validate(GOOD, end_at=None)
    assert "cpu_end_required" not in _validate(GOOD, kind="cpu", end_at=None)
    limited = {"cpu_duration": {"unlimited": False, "hours": 12}}
    assert "cpu_end_required" in _validate(GOOD, kind="cpu", end_at=None, params=limited)


# ── 7. Import d'analyses par URL : ni Fossor lui-même, ni l'hôte Docker ─
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8008/api/version",
    "http://localhost/x.json",
    "http://169.254.169.254/latest/meta-data/",
    "http://0.0.0.0/x.json",
    "http://[::1]/x.json",
    "http://docker-socket-proxy:2375/containers/json",
    "http://user:pass@10.99.0.50/x.json",
    "file:///etc/passwd",
])
def test_import_url_refusee(url, monkeypatch):
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host == "docker-socket-proxy":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.18.0.3", port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(A.AnalysisError):
        A.fetch_document(url)


def test_import_url_lan_autorisee(monkeypatch):
    seen: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b'{"analyses": []}'

    class _Opener:
        def open(self, request, timeout):
            seen.append(request.full_url)
            return _Resp()

    monkeypatch.setattr(A.urllib.request, "build_opener", lambda *handlers: _Opener())
    assert A.fetch_document("http://10.99.0.50:8090/mining-analyses.json") == {"analyses": []}
    assert seen == ["http://10.99.0.50:8090/mining-analyses.json"]


def test_redirection_vers_boucle_locale_refusee():
    handler = A._CheckedRedirect()
    with pytest.raises(A.AnalysisError):
        handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1:8008/")


# ── 8. Contexte Hermes : la note décrit l'état réel d'auto_launch ──────
def test_note_auto_launch_selon_la_regle():
    from app.routers.hermes import _auto_launch_brief

    off = _auto_launch_brief(None)
    assert off["enabled"] is False and "validation" in off["note"]
    rule = Rule(id="auto_launch", name="x", scope="launch", enabled=True, params={"gpu": True})
    on = _auto_launch_brief(rule)
    assert on["gpu"] is True and on["cpu"] is False
    assert "Lancement automatique actif (GPU)" in on["note"]
    assert "Aucun lancement automatique" not in on["note"]


# ── 1 et 6. Pages Profils et Machines ──────────────────────────────────
def test_profils_n_appellent_pas_json_sur_une_reponse_decodee():
    html = (STATIC / "profiles.html").read_text(encoding="utf-8")
    # ``api()`` rend {ok, status, data} : aucun ``.json()`` sur son résultat.
    assert not re.search(r"\b(p|m|r)\.json\(\)", html.replace("await r.json();\n    $('#fBinaryInfo')", ""))
    assert "${p.name}" not in html and "${x.name}" not in html and "${i.machine}" not in html
    assert "${esc(p.name)}" in html


def test_machines_echappe_les_champs_saisis():
    html = (STATIC / "machines.html").read_text(encoding="utf-8")
    for field in ("m.name", "m.host", "m.ssh_user", "m.os_kind"):
        assert f"<td class=\"mono\">${{{field}}}</td>" not in html
        assert f"<td>${{{field}}}</td>" not in html
    assert "deleteMachine(${m.id},'${m.name}')" not in html
