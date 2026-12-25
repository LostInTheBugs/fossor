"""Grille d'évaluation des tokens : huit critères, preuves, contrôle avant lancement."""

from __future__ import annotations

import uuid as uuid_lib
from datetime import datetime, timedelta, timezone

import pytest

from app import analyses as A
from app import rules as R
from app import scenarios
from app import token_grid as G
from app.ai_config import new_token
from app.database import SessionLocal
from app.models import Analysis, BenchmarkProfile, BenchmarkRun, CampaignEvent, Device, Machine, MinerProfile, Rule

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
FRESH = {"min_hours": 0, "max_hours": 72, "watch_days": 7}


def _iso(hours: float, now: datetime = NOW) -> str:
    return (now - timedelta(hours=hours)).isoformat()


def _ctx(**extra) -> G.Context:
    base = {
        "now": NOW, "freshness": FRESH, "max_share_pct": 10.0,
        "inventory": [{"model": "RTX 3060", "vram_mb": 12288, "usable": True, "count": 2, "machines": ["rig"]}],
        "cpus": [{"model": "Ryzen 5 3600", "count": 1}],
        "reference": {"RTX 3060": {"coin": "PRL", "net_eur_day": 0.5, "at": _iso(1)}},
        "money": scenarios.Context(dict(scenarios.DEFAULTS), 0.2, 0.2),
    }
    return G.Context(**{**base, **extra})


def _sources(*hosts: str, seen: str | None = None) -> list[dict]:
    return [{"url": f"https://{host}/page", "title": host, "seen_at": seen or _iso(2)} for host in hosts]


def _candidate(now: datetime = NOW, **extra) -> dict:
    seen = _iso(2, now)
    raw = {
        "ticker": "NEUF", "name": "Neuf", "algo": "kHeavyHash", "verdict": "retenu", "reason": "Réseau frais.",
        "launched_at": _iso(10, now),
        "market": {"price_eur": 0.01, "network_hashrate_hs": 1e12, "block_reward": 50, "block_time_s": 10,
                   "hashrate_hs": 5e8, "power_w": 120, "device_model": "NVIDIA GeForce RTX 3060", "at": seen},
        "risk": {"miner_open_source": True, "exchanges": ["Exemple"], "premine_pct": 0, "top_miner_pct": 20},
        "criteria": [
            {"key": key, "verdict": "ok", "note": f"preuve {key}", "sources": _sources(host, seen=seen)}
            for key, host in (("fraicheur", "explorer.test"), ("utilite", "site.test"), ("equipe", "github.test"),
                              ("rentabilite", "pool.test"), ("risque", "forum.test"))
        ],
    }
    return A.normalize_candidate({**raw, **extra})


def _rows(candidate: dict, ctx: G.Context | None = None, evaluated_at=None) -> dict[str, dict]:
    grid = G.evaluate(candidate, ctx or _ctx(), evaluated_at or _iso(2))
    assert [row["key"] for row in grid["rows"]] == list(G.LABELS)
    assert sum(grid["counts"].values()) == 8
    return {row["key"]: row for row in grid["rows"]}


def test_candidat_entierement_prouve():
    rows = _rows(_candidate())
    assert {key: row["verdict"] for key, row in rows.items()} == dict.fromkeys(G.LABELS, "ok")
    assert rows["utilite"]["by"] == "veille" and rows["fraicheur"]["by"] == "fossor"


def test_sans_donnee_rien_n_est_ok():
    rows = _rows(A.normalize_candidate({"ticker": "VIDE", "verdict": "retenu"}))
    assert not [key for key, row in rows.items() if row["verdict"] == "ok"]
    assert rows["confiance"]["verdict"] == "ko"


def test_ok_sans_source_devient_incertain():
    criteria = [{"key": key, "verdict": "ok", "note": "vu"} for key in ("utilite", "fenetre", "risque")]
    rows = _rows(_candidate(criteria=criteria, launched_at=""))
    assert rows["utilite"]["verdict"] == "warn" and "sans source" in rows["utilite"]["note"]
    # « fenetre » est l'ancien nom de la fraîcheur : reconnu, mais invérifiable sans date.
    assert rows["fraicheur"]["verdict"] == "warn" and rows["fraicheur"]["claim"]["note"] == "vu"


def test_non_applicable_ne_contourne_pas_un_critere_obligatoire():
    criteria = [{"key": key, "verdict": "na", "note": ""} for key in ("fraicheur", "risque", "utilite")]
    rows = _rows(_candidate(criteria=criteria, launched_at=""))
    assert (rows["fraicheur"]["verdict"], rows["risque"]["verdict"], rows["utilite"]["verdict"]) == ("warn", "warn", "na")


@pytest.mark.parametrize("hours,verdict", [(10, "ok"), (100, "warn"), (400, "ko"), (-5, "warn")])
def test_fraicheur_calculee_sur_la_date_de_lancement(hours, verdict):
    assert _rows(_candidate(launched_at=_iso(hours)))["fraicheur"]["verdict"] == verdict


def test_compatibilite():
    small = _ctx(inventory=[{"model": "GTX 1650", "vram_mb": 4096, "usable": True, "count": 1, "machines": []}])
    assert _rows(_candidate(algo="FishHash"), small)["compatibilite"]["verdict"] == "ko"
    assert _rows(_candidate(algo="AlgoMaison"))["compatibilite"]["verdict"] == "warn"
    assert _rows(_candidate(algo="RandomX"), _ctx(cpus=[]))["compatibilite"]["verdict"] == "ko"
    cpu = _rows(_candidate(algo="RandomX"))
    assert cpu["compatibilite"]["verdict"] == "ok" and cpu["opportunite"]["verdict"] == "na"


def test_rentabilite_et_opportunite():
    market = _candidate()["market"]
    loss = _rows(_candidate(market={**market, "price_eur": 0.00001}))
    assert loss["rentabilite"]["verdict"] == "ko" and loss["opportunite"]["verdict"] == "ko"
    partial = _rows(_candidate(market={"price_eur": 0.01}))
    assert partial["rentabilite"]["verdict"] == "warn" and "temps de bloc" in partial["rentabilite"]["note"]
    assert partial["opportunite"]["verdict"] == "warn"
    old = _rows(_candidate(market={**market, "at": _iso(30)}))
    assert old["rentabilite"]["verdict"] == "warn" and "plus de 24 h" in old["rentabilite"]["note"]
    stale = _ctx(reference={"RTX 3060": {"coin": "PRL", "net_eur_day": 0.5, "at": _iso(48)}})
    assert _rows(_candidate(), stale)["opportunite"]["verdict"] == "warn"


def test_montant_de_la_rentabilite():
    """2 cartes à 0,5 GH/s sur 1 TH/s : 2×5e8/(1e12+1e9) × 8640 blocs × 50 × 0,01 €, moins 0,24 kW."""
    estimate = G._estimate(_candidate(), _ctx())
    share = 1e9 / (1e12 + 1e9)
    gross = share * 8640 * 50 * 0.01
    # Mêmes frais et même disponibilité que l'aide au choix du token par défaut.
    fees = scenarios.evaluate({"tag": "NEUF", "algo": "kHeavyHash"}, None, 1.0, None, _ctx().money)["fees"]
    kept = (1 - fees["miner"]["central"] / 100) * (1 - fees["pool"]["central"] / 100) * 0.98
    assert estimate["share_pct"] == pytest.approx(share * 100)
    assert estimate["nets"]["central"] == pytest.approx(gross * kept - 0.24 * 24 * 0.2, abs=1e-3)


def test_benchmark_prime_sur_la_valeur_annoncee():
    ctx = _ctx(benchmarks=[{"model": "GeForce RTX 3060", "algo": "KHEAVYHASH", "hashrate_hs": 4e8, "power_w": 100}])
    cards, origin = G._fleet(_candidate(), ctx)
    assert cards[0]["hashrate_hs"] == 4e8 and origin == "mesuré par Fossor"


def test_risque():
    market = _candidate()["market"]
    dead = _rows(_candidate(market={**market, "network_hashrate_hs": 2e9}))
    assert dead["risque"]["verdict"] == "ko" and "réseau trop petit" in dead["risque"]["note"]
    premine = _rows(_candidate(risk={"exchanges": [], "premine_pct": 30, "miner_open_source": True}))["risque"]
    assert premine["verdict"] == "warn" and "prémine" in premine["note"] and "liquidité" in premine["note"]
    unknown = _rows(_candidate(risk={}))["risque"]
    assert unknown["verdict"] == "warn" and "liquidité, centralisation" in unknown["note"]
    own = _rows(_candidate(links=["https://github.com/neuf/neuf-miner"], risk={"exchanges": ["X"], "premine_pct": 0}))
    assert own["risque"]["verdict"] == "warn" and "malware" in own["risque"]["note"]


def test_confiance_exige_des_sources_variees_et_recentes():
    def with_sources(sources):
        criteria = [{"key": key, "verdict": "ok", "note": "", "sources": sources} for key in G.SOURCED]
        return _rows(_candidate(criteria=criteria))["confiance"]["verdict"]

    assert with_sources(_sources("a.test", "b.test")) == "ok"
    assert with_sources(_sources("a.test", "www.a.test")) == "warn"
    assert with_sources(_sources("a.test", "b.test", seen=_iso(24 * 30))) == "warn"
    assert with_sources(_sources("a.test", "b.test", seen=_iso(-48))) == "warn"
    assert with_sources([{"url": "https://a.test"}, {"url": "https://b.test"}]) == "warn"


def test_sources_et_nombres_illisibles_ignores():
    assert G.normalize_sources(["javascript:alert(1)", "http://[", {"url": "ftp://x.test"}, None, "https://x.test"]) == [
        {"url": "https://x.test", "title": "", "seen_at": ""}
    ]
    facts = G.normalize_facts({"market": {"price_eur": float("nan"), "power_w": True, "block_time_s": 0,
                                          "hashrate_hs": "5"}, "risk": {"premine_pct": 150}})
    assert facts == {}


def test_empreinte_inchangee_par_la_grille_et_les_champs_absents():
    entry = A.normalize_analysis({"ts": _iso(0), "candidates": [
        {"ticker": "OLD", "verdict": "retenu", "criteria": [{"key": "gpu", "verdict": "ok", "note": ""}]}]})
    assert "sources" not in entry["candidates"][0]["criteria"][0]
    before = A.fingerprint(entry)
    entry["candidates"][0]["grid"] = {"rows": []}
    assert A.fingerprint(entry) == before


def test_date_de_lancement_conservee_entre_deux_evaluations():
    first = _candidate()
    second = A.normalize_candidate({"ticker": "NEUF", "name": "Neuf", "algo": "kHeavyHash", "verdict": "surveillance"})
    rows = A.token_rows([{"ts": _iso(5), "candidates": [first]}, {"ts": _iso(1), "candidates": [second]}])
    assert _rows(rows[0]["facts"])["fraicheur"]["verdict"] == "ok"


# ── API ───────────────────────────────────────────────────────────────
def _rig(db) -> tuple[MinerProfile, Device]:
    machine = Machine(name="rig", host="10.0.0.9", ssh_port=22, ssh_user="tester", auth_type="fossor_key",
                      simulation_disabled=True)
    db.add(machine)
    db.commit()
    device = Device(uuid=str(uuid_lib.uuid4()), machine_id=machine.id, kind="gpu", model="RTX 3060",
                    vram_mb=12288, present=True, enabled_for_mining=True, role="default_and_spec")
    profile = MinerProfile(uuid=str(uuid_lib.uuid4()), name="Neuf", coin="NEUF", wallet="x" * 30,
                           pool="stratum+tcp://pool.test:1", software="custom", binary_url="", sha256="", binary_path="m", version="1",
                           cmdline="m --algo kheavyhash",
                           execution_mode="host", enabled=True)
    db.add_all([device, profile])
    db.commit()
    db.refresh(device)
    db.refresh(profile)
    return profile, device


@pytest.fixture
def hermes(unauth_client, monkeypatch):
    """Client Hermes, rentabilité du minage actuel simulée (aucun appel réseau)."""
    async def report(db, _user):
        G.remember_reference(db, [{"kind": "gpu", "model": "RTX 3060", "current_coin": "PRL",
                                   "rows": [{"current": True, "net_eur_day": 0.5}]}])

    monkeypatch.setattr("app.routers.rentability.rentability_report", report)
    with SessionLocal() as db:
        R.seed_rules(db)
        unauth_client.headers["Authorization"] = f"Bearer {new_token(db)['token']}"
    return unauth_client


async def _analysis(hermes, **extra) -> dict:
    now = datetime.now(timezone.utc)
    candidate = {**_candidate(now), **extra}
    response = await hermes.post("/api/hermes/analyses", json={
        "ts": now.isoformat(), "run": "grille", "action": "rien", "detail": "grille", "candidates": [candidate]})
    assert response.status_code == 200, response.text
    return response.json()["analysis"]


def _proposal(profile, device, analysis_id, age=10.0) -> dict:
    now = datetime.now(timezone.utc)
    return {"analysis_id": analysis_id, "coin": "NEUF", "profile_id": profile.id, "device_uuids": [device.uuid],
            "start_at": now.isoformat(), "end_at": (now + timedelta(hours=24)).isoformat(),
            "execution_mode": "host", "candidate": {"age_hours": age, "network_share_pct": 1}}


async def test_grille_figee_puis_recalculee(hermes, client):
    context = (await hermes.get("/api/hermes/context")).json()
    assert [item["key"] for item in context["criteria"]["grid"]["criteria"]] == list(G.LABELS)
    with SessionLocal() as db:
        _rig(db)
    stored = await _analysis(hermes)
    assert stored["candidates"][0]["grid"]["counts"]["ok"] == 8
    with SessionLocal() as db:
        db.query(Device).update({"enabled_for_mining": False})
        db.commit()
    row = (await client.get("/api/analyses/tokens")).json()["tokens"][0]
    assert row["history"][0]["grid"]["counts"]["ok"] == 8
    live = {item["key"]: item["verdict"] for item in row["grid"]["rows"]}
    assert live["compatibilite"] == "ko" and "facts" not in row
    assert any("la grille refuse : Compatibilité" in text for text in row["warnings"])


async def test_panne_de_la_reference_n_empeche_pas_le_depot(hermes, monkeypatch):
    async def broken(db, _user):
        raise RuntimeError("source indisponible")

    monkeypatch.setattr("app.routers.rentability.rentability_report", broken)
    with SessionLocal() as db:
        _rig(db)
    rows = {row["key"]: row for row in (await _analysis(hermes))["candidates"][0]["grid"]["rows"]}
    assert rows["opportunite"]["verdict"] == "warn"


async def test_proposition_refusee_si_l_analyse_contredit_l_age(hermes):
    with SessionLocal() as db:
        profile, device = _rig(db)
    old = await _analysis(hermes, launched_at=_iso(300, datetime.now(timezone.utc)))
    response = await hermes.post("/api/hermes/proposals", json=_proposal(profile, device, old["id"]))
    assert response.status_code == 422
    assert [item["code"] for item in response.json()["detail"]["reasons"]] == ["candidate_stale"]


@pytest.mark.parametrize("rule_on,proven,launched", [(True, False, False), (True, True, True), (False, False, True)])
async def test_preuves_exigees_avant_lancement_auto(hermes, monkeypatch, rule_on, proven, launched):
    calls = []

    async def fake_start(campaign_id, db, actor):
        calls.append(campaign_id)

    monkeypatch.setattr("app.routers.campaigns.start_campaign", fake_start)
    with SessionLocal() as db:
        db.get(Rule, "auto_launch").enabled = True
        db.get(Rule, "launch_evidence").enabled = rule_on
        db.commit()
        profile, device = _rig(db)
    analysis = await _analysis(hermes, **({} if proven else {"launched_at": ""}))
    response = await hermes.post("/api/hermes/proposals", json=_proposal(profile, device, analysis["id"]))
    assert response.status_code == 201, response.text
    assert bool(calls) is launched
    if not launched:
        assert response.json()["status"] == "proposed"
        assert "Fraîcheur" in response.json()["auto_launch_detail"]["reason"]
        with SessionLocal() as db:
            assert db.query(CampaignEvent).filter(CampaignEvent.kind == "auto_launch_blocked").count() == 1


def test_lancement_bloque_sans_analyse_liee():
    with SessionLocal() as db:
        R.seed_rules(db)
        db.get(Rule, "launch_evidence").enabled = True
        db.commit()
        assert R.launch_evidence_gaps(db, None, "NEUF")


def test_benchmark_simule_ignore():
    with SessionLocal() as db:
        run = BenchmarkRun(uuid=str(uuid_lib.uuid4()), machine_id=1, simulated=True)
        db.add(run)
        db.commit()
        db.add_all([
            BenchmarkProfile(gpu_model="A", algo="X", mode="performance", hashrate_hs=1, power_w=1, run_id=run.id),
            BenchmarkProfile(gpu_model="B", algo="X", mode="performance", hashrate_hs=1, power_w=1),
        ])
        db.commit()
        assert [item["model"] for item in G.load_context(db).benchmarks] == ["B"]


def test_reference_conservee_quand_le_net_manque():
    def entry(net):
        return [{"kind": "gpu", "model": "RTX 3060", "current_coin": "PRL", "rows": [{"current": True, "net_eur_day": net}]}]

    with SessionLocal() as db:
        G.remember_reference(db, entry(0.7))
        G.remember_reference(db, entry(None))
        assert G.load_context(db).reference["RTX 3060"]["net_eur_day"] == 0.7
        assert db.query(Analysis).count() == 0
