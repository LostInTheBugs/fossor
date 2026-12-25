"""Compatibilité GPU ↔ algorithme : besoin mémoire par famille, carte par carte."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from app import criteria as CRIT
from app import gpu_compat as GC
from app import rules as R
from app.database import SessionLocal
from app.models import Coin, Device, Machine, MinerProfile
from app.ai_config import new_token

DAY = date(2026, 12, 25)


def _verdict(algo, vram, coin="", declared=None, day=DAY):
    kind, requirement = GC.resolve(algo)
    assert kind == "gpu", algo
    return GC.card_verdict(vram, GC.need_for(requirement, coin, declared, day))


# ── Reconnaissance de l'algorithme ────────────────────────────────────
@pytest.mark.parametrize("text,family", [
    ("Ethash", "ethash"), ("etchash", "etchash"), ("KawPow (GPU)", "kawpow"), ("rvn", "kawpow"),
    ("ProgPowZ", "progpow"), ("progpow_zano", "progpow"), ("Autolykos v2", "autolykos2"),
    ("Equihash 144,5", "equihash144_5"), ("Equihash 192/7", "equihash192_7"),
    ("equihash", "equihash"), ("BeamHash III", "beamhash"), ("cn/gpu", "cryptonight_gpu"),
    ("cryptonight_gpu", "cryptonight_gpu"), ("kHeavyHash", "kheavyhash"),
    ("algo maison CUDA", "algo GPU annoncé"),
])
def test_algo_gpu_reconnu(text, family):
    kind, requirement = GC.resolve(text)
    assert (kind, requirement.family) == ("gpu", family)


@pytest.mark.parametrize("text", ["RandomX", "rx/0", "rx/arq", "yescryptR16", "yespower", "GhostRider", "Argon2d"])
def test_algo_cpu_reconnu(text):
    assert GC.resolve(text) == ("cpu", None)


@pytest.mark.parametrize("text,kind", [("", "empty"), (None, "empty"), ("AlgoMaison", "unknown"),
                                       ("etcetera", "unknown")])
def test_algo_non_reconnu(text, kind):
    assert GC.resolve(text) == (kind, None)


# ── Verdict par carte ─────────────────────────────────────────────────
@pytest.mark.parametrize("algo,vram,coin,expected", [
    ("fishhash", 4096, "", "ko"),          # l'ancien seuil de 4 Go disait oui
    ("fishhash", 8188, "", "ok"),
    ("octopus", 4096, "", "ko"),
    ("octopus", 8192, "", "warn"),         # chaîne neuve : dépend de la hauteur
    ("octopus", 8192, "CFX", "ko"),        # DAG de Conflux : 8,8 Go
    ("octopus", 10240, "CFX", "ok"),
    ("ethash", 6144, "ETHW", "ko"),
    ("ethash", 6144, "NEUF", "warn"),
    ("ethash", 8192, "ETHW", "ok"),
    ("ethash", 1024, "NEUF", "ko"),
    ("c29", 10240, "", "warn"),
    ("c29", 12288, "", "ok"),
    ("kheavyhash", 2048, "", "ok"),
    ("kheavyhash", None, "", "ok"),
    ("zelhash", 24576, "", "warn"),        # besoin non documenté : jamais deviné
    ("firopow", 24576, "", "warn"),
    ("pearlhash", 12288, "PRL", "ok"),
    ("kawpow", None, "", "warn"),          # AMD : VRAM non détectée
])
def test_verdict_par_carte(algo, vram, coin, expected):
    assert _verdict(algo, vram, coin) == expected


def test_dag_grossit_avec_le_temps():
    assert _verdict("ethash", 8192, "ETHW", day=DAY) == "ok"
    assert _verdict("ethash", 8192, "ETHW", day=date(2027, 12, 25)) == "ko"
    # Une date antérieure au relevé ne réduit pas la taille.
    assert GC.CHAINS["ETHW"].size_at(date(2020, 1, 1)) == 7880


def test_vram_annoncee_par_le_projet():
    assert _verdict("zelhash", 8192, declared=6144) == "ok"
    assert _verdict("zelhash", 8192, declared=12288) == "ko"
    # Une carte « 8 Go » annonce un peu moins de 8192 Mo.
    assert _verdict("zelhash", 8151, declared=8192) == "ok"
    # L'annonce ne passe pas sous le minimum documenté.
    assert _verdict("fishhash", 4096, declared=2048) == "ko"


@pytest.mark.parametrize("cmdline,algo", [
    ("miner --algorithm pearlhash --pool x", "pearlhash"), ("miner --algo=KAWPOW", "KAWPOW"),
    ("bzminer -a rvn -p pool", "rvn"), ("miner --algo {algo}", ""), ("miner --wallet w", ""), (None, ""),
])
def test_algo_de_la_ligne_de_commande(cmdline, algo):
    assert GC.algo_of_cmdline(cmdline) == algo


# ── Critère et proposition ────────────────────────────────────────────
def _rig(db, *cards, **device_kwargs):
    machine = Machine(uuid=str(uuid.uuid4()), name="rig-compat", host="10.99.0.8", ssh_user="tester",
                      auth_type="password", usage="both", enabled=True)
    db.add(machine)
    db.commit()
    uuids = []
    for index, (model, vram) in enumerate(cards):
        device = Device(uuid=str(uuid.uuid4()), machine_id=machine.id, kind="gpu", index=index,
                        model=model, vram_mb=vram, present=True,
                        **{"enabled_for_mining": True, "role": "default_and_spec", **device_kwargs})
        db.add(device)
        uuids.append(device.uuid)
    db.commit()
    return uuids


def test_critere_detaille_chaque_carte():
    with SessionLocal() as db:
        _rig(db, ("RTX 3060", 12288), ("GTX 1650", 4096))
        result = CRIT.gpu_criterion(db, "fishhash")
        assert result["verdict"] == "ok"
        assert [card["verdict"] for card in result["cards"]] == ["ok", "ko"]
        assert "mémoire insuffisante : GTX 1650 4 Go" in result["note"]


@pytest.mark.parametrize("flags", [{"enabled_for_mining": False}, {"integrated": True}])
def test_critere_ignore_les_gpu_inutilisables(flags):
    with SessionLocal() as db:
        _rig(db, ("RTX 4080", 16384), **flags)
        assert CRIT.gpu_criterion(db, "ethash")["verdict"] == "ko"


def _proposal(db, uuids, cmdline, coin="NEUF", **candidate):
    R.seed_rules(db)
    profile = MinerProfile(
        uuid=str(uuid.uuid4()), name=f"Profil {uuid.uuid4().hex[:6]}", coin=coin, wallet="WALLET-TEST",
        pool="stratum+tcp://pool.exemple.tld:3333", software="custom",
        binary_url="http://127.0.0.1:9/mineur.tar.gz", sha256="b" * 64, binary_path="mineur",
        version="1.0.0", cmdline=cmdline, execution_mode="host",
    )
    db.add(profile)
    db.commit()
    return R.validate_proposal(db, R.ProposalIn(
        coin=coin, profile_id=profile.id, device_uuids=uuids,
        start_at="2026-11-20T10:00:00+00:00", end_at="2026-11-21T10:00:00+00:00",
        execution_mode="host",
        candidate={"age_hours": 5, "network_share_pct": 1.5, **candidate},
    ))


def test_proposition_refuse_seulement_la_carte_trop_petite():
    with SessionLocal() as db:
        uuids = _rig(db, ("RTX 3060", 12288), ("GTX 1650", 4096))
        verdict = _proposal(db, uuids, "mineur --algo fishhash")
        assert [item["code"] for item in verdict["reasons"]] == ["gpu_memory_insufficient"]
        assert "GTX 1650" in verdict["reasons"][0]["message"]
        assert _proposal(db, uuids[:1], "mineur --algo fishhash")["ok"] is True


def test_proposition_incertaine_acceptee_avec_avertissement():
    with SessionLocal() as db:
        uuids = _rig(db, ("RTX 3070", 8192))
        verdict = _proposal(db, uuids, "mineur --algo octopus")
        assert verdict["ok"] is True and "à confirmer" in verdict["warnings"][0]
        unknown = _proposal(db, uuids, "mineur --wallet {wallet}")
        assert unknown["ok"] is True and "non vérifiée" in unknown["warnings"][0]
        refused = _proposal(db, uuids, "mineur --algo octopus", vram_min_mb=12288)
        assert [item["code"] for item in refused["reasons"]] == ["gpu_memory_insufficient"]


def test_proposition_algo_du_catalogue_quand_la_commande_est_muette():
    with SessionLocal() as db:
        uuids = _rig(db, ("GTX 1650", 4096))
        db.add(Coin(ticker="NEUF", name="Neuf", algo="FishHash"))
        db.commit()
        verdict = _proposal(db, uuids, "mineur --wallet {wallet}")
        assert [item["code"] for item in verdict["reasons"]] == ["gpu_memory_insufficient"]


# ── API : contexte Hermes et tableau des tokens ───────────────────────
async def test_contexte_et_tableau_des_tokens(unauth_client, client):
    with SessionLocal() as db:
        _rig(db, ("GTX 1650", 4096))
        headers = {"Authorization": f"Bearer {new_token(db)['token']}"}
    context = (await unauth_client.get("/api/hermes/context", headers=headers)).json()
    families = {row["algo"]: row["verdict"] for row in context["criteria"]["gpu_compatibility"]}
    assert families["fishhash"] == "ko" and families["kheavyhash"] == "ok"

    def candidate(ticker, algo, **extra):
        return {"ticker": ticker, "name": ticker, "algo": algo, "verdict": "retenu", "reason": "Réseau frais.",
                "criteria": [{"key": "gpu", "verdict": "ok", "note": ""}], **extra}

    response = await unauth_client.post("/api/hermes/analyses", headers=headers, json={
        "run": "compat", "action": "rien", "detail": "compat",
        "candidates": [candidate("POISSON", "FishHash"), candidate("LEGER", "kHeavyHash"),
                       candidate("ANNONCE", "ZelHash", vram_min_mb=8192)],
    })
    assert response.status_code == 200, response.text
    rows = {row["ticker"]: row for row in (await client.get("/api/analyses/tokens")).json()["tokens"]}
    assert rows["POISSON"]["gpu_compat"]["verdict"] == "ko"
    assert any("sans GPU compatible" in text for text in rows["POISSON"]["warnings"])
    assert rows["LEGER"]["gpu_compat"]["verdict"] == "ok"
    assert rows["ANNONCE"]["gpu_compat"]["verdict"] == "ko"
