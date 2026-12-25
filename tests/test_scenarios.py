"""Rentabilité en trois scénarios (§4.19) — hypothèses, frais, tarif moyen, API."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import energy, mining_fees, pools, rentability, scenarios

NEUTRAL = {
    "horizon_h": 24, "price_pct": 0, "difficulty_pct": 0,
    "availability_central_pct": 100, "availability_low_pct": 100, "pool_fee_pct": 0,
}
COIN = {
    "id": 1, "name": "Alpha", "tag": "AAA", "algo": "KawPow", "block_time": 60.0,
    "block_reward": 2.0, "nethash_hs": 1e12, "btc_per_coin": 1e-3,
}


def _context(settings=None, central=0.2, high=0.2, **setup):
    # Frais de pool connus et nuls, sauf mention contraire.
    setup.setdefault("pool_fee_pct", 0.0)
    return scenarios.Context(
        scenarios.normalize({**NEUTRAL, **(settings or {})}), central, high,
        {"AAA": scenarios.Setup(**setup)},
    )


def _nets(result):
    return [result["scenarios"][name]["net_eur_day"] for name in scenarios.NAMES]


# ── Calcul ───────────────────────────────────────────────────────────
def test_scenarios_neutres_donnent_le_calcul_de_base_moins_les_frais():
    # 1 coin/jour × 0,001 BTC × 50 000 € = 50 € ; T-Rex prend 1 % sur KawPow.
    result = scenarios.evaluate(COIN, 1.0, 50_000.0, 1000.0, _context(software="t-rex"))
    assert _nets(result) == [pytest.approx(49.5 - 4.8)] * 3
    assert result["fees"]["miner"]["known"] is True


def test_frais_de_pool_et_disponibilite_reduisent_le_revenu():
    context = _context(
        {"availability_central_pct": 98, "availability_low_pct": 90},
        software="t-rex", pool="luckypool", pool_fee_pct=1.0,
    )
    result = scenarios.evaluate(COIN, 1.0, 50_000.0, 0.0, context)
    assert result["scenarios"]["central"]["revenue_eur_day"] == pytest.approx(50 * 0.99 * 0.99 * 0.98, abs=1e-4)
    assert result["scenarios"]["pessimistic"]["revenue_eur_day"] == pytest.approx(50 * 0.99 * 0.99 * 0.90, abs=1e-4)


def test_cours_et_difficulte_encadrent_le_central_et_s_elargissent():
    short = _nets(scenarios.evaluate(
        COIN, 1.0, 50_000.0, 1000.0, _context({"price_pct": 15, "difficulty_pct": 10}, software="t-rex")))
    long = _nets(scenarios.evaluate(
        COIN, 1.0, 50_000.0, 1000.0,
        _context({"price_pct": 15, "difficulty_pct": 10, "horizon_h": 96}, software="t-rex")))
    assert short[0] == pytest.approx(49.5 * 0.85 / 1.10 - 4.8, abs=1e-3)
    assert short[2] == pytest.approx(49.5 * 1.15 / 0.90 - 4.8, abs=1e-3)
    assert long[0] < short[0] < short[1] < short[2] < long[2]
    assert long[1] == short[1]
    # √(96/24) = 2 : l'écart double.
    assert long[0] == pytest.approx(49.5 * 0.70 / 1.20 - 4.8, abs=1e-3)


def test_l_ecart_deja_observe_sur_24_h_compte():
    coin = {**COIN, "btc_per_coin_now": 0.8e-3, "difficulty": 100.0, "difficulty24": 125.0}
    low, central, high = _nets(scenarios.evaluate(coin, 1.0, 50_000.0, 0.0, _context(software="t-rex")))
    assert central == pytest.approx(49.5)
    assert low == pytest.approx(49.5 * 0.8 / 1.25)
    assert high == pytest.approx(49.5)


def test_donnee_manquante_ne_donne_pas_de_net():
    for args in ((None, 50_000.0, 100.0), (1.0, None, 100.0), (1.0, 50_000.0, None)):
        result = scenarios.evaluate(COIN, *args, _context())
        assert _nets(result) == [None] * 3
        assert result["verdict"] == ""


@pytest.mark.parametrize("nets,verdict", [
    ((1, 2, 3), "solid"), ((-1, 2, 3), "fragile"), ((-2, -1, 3), "unlikely"), ((-3, -2, -1), "loss"),
])
def test_verdict(nets, verdict):
    assert scenarios._verdict(dict(zip(scenarios.NAMES, nets))) == verdict


def test_solo_sans_bloc_probable_ne_rapporte_rien_au_pire():
    # 0,02 coin/jour pour 2 coins par bloc : un bloc tous les cent jours.
    result = scenarios.evaluate(COIN, 0.02, 50_000.0, 100.0, _context(solo=True))
    assert result["scenarios"]["pessimistic"]["revenue_eur_day"] == 0
    assert result["fees"]["pool"]["central"] == 0
    assert _nets(result) == sorted(_nets(result))


@pytest.mark.parametrize("blocks", [0.01, 1, 5, 50, 199, 201, 10_000])
def test_chance_en_solo_encadre_la_moyenne(blocks):
    low, high = scenarios.solo_luck(blocks)
    assert 0 <= low <= 1 <= high
    if blocks >= 199:
        assert high - low < 0.2


# ── Frais ────────────────────────────────────────────────────────────
def test_frais_du_mineur_selon_le_logiciel():
    assert mining_fees.miner_fee("Pearl", "srbminer")["central"] == 2.0
    unknown_choice = mining_fees.miner_fee("KawPow")
    assert (unknown_choice["low"], unknown_choice["high"]) == (0.85, 2.0)
    assert unknown_choice["known"] is False
    # Un mineur maison ne reçoit pas la commission d'un autre.
    assert mining_fees.miner_fee("KawPow", "custom")["known"] is False
    assert mining_fees.miner_fee("algo-inconnu")["known"] is False


@pytest.mark.parametrize("name", [
    "CryptoNightGPU", "Autolykos", "QPoW", "CuckooCycle", "Cuckatoo32", "ProgPowZ",
    "Karlsenhashv2", "Verthash", "KawPow", "FiroPow", "Pearl", "Etchash", "Octopus",
])
def test_noms_whattomine_reconnus(name):
    assert mining_fees.algo_key(name) in mining_fees.MINER_FEES


def test_table_des_frais_coherente():
    from app.miner_catalogue import SOURCES

    assert set(mining_fees._ALIASES.values()) <= set(mining_fees.MINER_FEES)
    for by_software in mining_fees.MINER_FEES.values():
        assert set(by_software) <= set(SOURCES)


def test_frais_de_pool_annonces_ou_supposes():
    announced = mining_fees.pool_fee(1.0, 3.0, "luckypool")
    assert announced["known"] and announced["high"] == 1.0
    assumed = mining_fees.pool_fee(None, 1.0)
    assert not assumed["known"] and assumed["high"] == 2.0


@pytest.mark.asyncio
async def test_luckypool_enregistre_ses_frais(monkeypatch):
    import httpx

    def answer(request):
        if request.url.path == "/api/stats":
            return httpx.Response(200, json={"config": {"fee": 1, "coinUnits": 100000000,
                                                        "minPaymentThreshold": 100000000}})
        return httpx.Response(200, json={"stats": {"paid": "0", "unlocked": "0", "locked": "0",
                                                   "hashrate": 1}})

    monkeypatch.delenv("FOSSOR_OFFLINE", raising=False)
    monkeypatch.setattr(pools, "TRANSPORT", httpx.MockTransport(answer))
    record = await pools.luckypool_balance("a" * 40, "PRL")
    assert record["ok"] is True
    assert record["raw"]["fee"] == 1.0


# ── Réglages ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad", [
    {"horizon_h": 12}, {"price_pct": -1}, {"price_pct": 91}, {"difficulty_pct": float("nan")},
    {"pool_fee_pct": "1"}, {"availability_low_pct": 99, "availability_central_pct": 95},
])
def test_reglages_invalides_refuses(bad):
    with pytest.raises(ValueError):
        scenarios.normalize(bad)


# ── Électricité ──────────────────────────────────────────────────────
def test_prix_moyen_des_plages():
    tariff = energy.normalize_tariff({"mode": "ranges", "ranges": [
        {"start": "00:00", "end": "06:00", "price": 0.10},
        {"start": "06:00", "end": "24:00", "price": 0.30},
    ]})
    expected, worst = energy.average_prices(datetime(2026, 12, 25, 1, tzinfo=timezone.utc), 24, tariff)
    assert expected == pytest.approx(0.25)
    assert worst == pytest.approx(expected)


def test_tempo_le_pire_suppose_des_jours_rouges_en_hiver_seulement():
    tariff = energy.normalize_tariff({"mode": "tempo", "tempo": {"day": "blue"}})
    winter = energy.average_prices(datetime(2026, 12, 21, 12, tzinfo=timezone.utc), 48, tariff)
    summer = energy.average_prices(datetime(2026, 7, 20, 12, tzinfo=timezone.utc), 48, tariff)
    assert winter[1] > 2 * winter[0]
    assert summer[0] < summer[1] < 0.2


# ── Classement et API ────────────────────────────────────────────────
def test_classement_sur_le_central_et_gain_face_au_token_actuel():
    coins = [COIN, {**COIN, "id": 2, "tag": "BBB", "name": "Beta", "btc_per_coin": 2e-3}]
    rows = [{"coin_id": i, "tag": t, "hashrate_hs": 1e9, "power_w": 100.0} for i, t in ((1, "AAA"), (2, "BBB"))]
    ranked = rentability.rank_rows(rows, coins, 50_000.0, 0.2, "AAA", context=_context())
    assert [row["tag"] for row in ranked] == ["BBB", "AAA"]
    best, current = ranked
    assert best["net_eur_day"] == best["scenarios"]["central"]["net_eur_day"]
    assert best["revenue_eur_day"] < best["gross_revenue_eur_day"]
    assert best["gain_vs_current_eur_day"] == pytest.approx(best["net_eur_day"] - current["net_eur_day"], abs=1e-3)
    assert current["gain_vs_current_eur_day"] is None


@pytest.mark.asyncio
async def test_api_reglages(client):
    initial = (await client.get("/api/tokens/scenarios")).json()
    assert initial["settings"] == scenarios.DEFAULTS
    body = {**scenarios.DEFAULTS, "horizon_h": 96, "price_pct": 25}
    assert (await client.post("/api/tokens/scenarios", json=body)).status_code == 200
    assert (await client.get("/api/tokens/scenarios")).json()["settings"]["horizon_h"] == 96
    refused = await client.post("/api/tokens/scenarios", json={**body, "horizon_h": 5})
    assert refused.status_code == 400
    assert "24, 48, 72 ou 96" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_api_classement_utilise_le_profil_et_les_frais_du_pool(client, monkeypatch):
    from app.database import SessionLocal
    from app.models import Coin, Device, Machine, MinerProfile, PoolBalance, Wallet

    async def coins():
        return [{**COIN, "tag": "PRL", "algo": "Pearl"}]

    async def gpu_rows(model):
        return [{"coin_id": 1, "tag": "PRL", "hashrate_hs": 1e9, "hashrate_label": "1 Gh/s", "power_w": 100.0}]

    async def prices(ids, force=False):
        return {"bitcoin": {"eur": 50_000.0}}

    market = rentability.Market()
    monkeypatch.setattr(market, "coins", coins)
    monkeypatch.setattr(market, "gpu_rows", gpu_rows)
    monkeypatch.setattr(rentability, "_market", market)
    monkeypatch.setattr("app.prices.fetch_prices", prices)
    with SessionLocal() as db:
        if not db.query(Coin).filter(Coin.ticker == "PRL").first():
            db.add(Coin(ticker="PRL", name="Pearl"))
        machine = Machine(uuid="m-1", name="rig", host="rig.example", ssh_user="miner")
        wallet = Wallet(coin_ticker="PRL", address="adresse-de-test", pool="luckypool")
        db.add_all([machine, wallet])
        db.flush()
        db.add_all([
            Device(uuid="d-1", machine_id=machine.id, kind="gpu", model="NVIDIA GeForce RTX 3070", present=True),
            PoolBalance(wallet_id=wallet.id, pool="luckypool", coin_ticker="PRL", raw={"fee": 0.5}),
            MinerProfile(uuid="p-1", name="pearl", coin="PRL", wallet="w", pool="pool.example:3360",
                         software="srbminer", binary_url="", sha256="", binary_path="", version="1", cmdline=""),
        ])
        db.commit()
    data = (await client.get("/api/tokens/rentability")).json()
    row = data["devices"][0]["rows"][0]
    assert row["fees"]["miner"]["central"] == 2.0
    assert row["fees"]["pool"] == {
        "low": 0.5, "central": 0.5, "high": 0.5, "source": "annoncés par luckypool", "known": True,
    }
    nets = _nets(row)
    assert nets == sorted(nets) and nets[0] < nets[2]
    assert data["scenarios"] == scenarios.DEFAULTS
    assert data["devices"][0]["proposal"]["tag"] == "PRL"
