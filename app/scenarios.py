"""Rentabilité en trois scénarios : pessimiste, central, optimiste (§4.19).

Le calcul de base (``app.rentability``) prend une photo : cours, difficulté et
prix du kWh du moment, sans aucun frais. Ici, on projette cette photo sur la
durée choisie (24 à 96 h) :

    revenu = coins/jour × cours × (1 − frais mineur) × (1 − frais pool) × disponibilité
    net    = revenu − électricité moyenne sur la durée

* **Central** : cours moyen sur 24 h, réseau actuel, frais connus.
* **Pessimiste** : le plus bas du cours actuel et du cours moyen 24 h, encore
  diminué ; le réseau le plus gros des deux, encore augmenté ; frais hauts.
* **Optimiste** : l'inverse.

Les écarts de cours et de difficulté sont réglés pour 24 h et s'élargissent avec
la racine carrée de la durée. L'électricité n'est pas réduite par les arrêts :
une carte arrêtée ou en erreur consomme encore, et l'estimation reste prudente.

Ce sont des hypothèses réglables, pas des prévisions. Module pur, sans réseau.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from app.mining_fees import miner_fee, pool_fee

SETTING_KEY = "rentability_scenarios"
NAMES = ("pessimistic", "central", "optimistic")
HORIZONS_H = (24, 48, 72, 96)

DEFAULTS: dict[str, float] = {
    "horizon_h": 24,
    "price_pct": 15.0,
    "difficulty_pct": 10.0,
    "availability_central_pct": 98.0,
    "availability_low_pct": 90.0,
    "pool_fee_pct": 1.0,
}

#: Bornes acceptées pour chaque réglage en pourcentage.
_LIMITS: dict[str, tuple[float, float, str]] = {
    "price_pct": (0.0, 90.0, "variation du cours"),
    "difficulty_pct": (0.0, 200.0, "variation de la difficulté"),
    "availability_central_pct": (1.0, 100.0, "disponibilité centrale"),
    "availability_low_pct": (1.0, 100.0, "disponibilité pessimiste"),
    "pool_fee_pct": (0.0, 50.0, "frais de pool"),
}

#: Une baisse élargie par la durée ne peut pas atteindre 100 %.
_MAX_DROP = 0.95
#: Écart-type couvrant 80 % des cas (entre le 10e et le 90e centile).
_Z80 = 1.2816


def normalize(raw: Any) -> dict[str, float]:
    """Valide des réglages ; lève ``ValueError`` avec un message en français."""
    if not isinstance(raw, dict):
        raise ValueError("scénarios : objet attendu")
    out = dict(DEFAULTS)
    horizon = raw.get("horizon_h", DEFAULTS["horizon_h"])
    if isinstance(horizon, bool) or horizon not in HORIZONS_H:
        raise ValueError("durée : 24, 48, 72 ou 96 heures attendues")
    out["horizon_h"] = int(horizon)
    for key, (low, high, label) in _LIMITS.items():
        value = raw.get(key, DEFAULTS[key])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{label} : nombre attendu")
        if not low <= value <= high:
            raise ValueError(f"{label} : entre {low:g} et {high:g} %")
        out[key] = float(value)
    if out["availability_low_pct"] > out["availability_central_pct"]:
        raise ValueError("la disponibilité pessimiste ne peut pas dépasser la disponibilité centrale")
    return out


def load(db: Any) -> dict[str, float]:
    """Réglages enregistrés ; une valeur corrompue retombe sur les défauts."""
    from app.ai_config import get_setting

    try:
        return normalize(get_setting(db, SETTING_KEY, None) or {})
    except ValueError:
        return dict(DEFAULTS)


@dataclass(frozen=True)
class Setup:
    """Ce que l'installation dit d'un coin : mineur du profil, pool, solo."""

    software: str = ""
    pool: str = ""
    pool_fee_pct: float | None = None
    solo: bool = False


@dataclass(frozen=True)
class Context:
    """Données communes à toutes les lignes d'un classement."""

    settings: dict[str, float]
    tariff_central: float | None
    tariff_high: float | None
    setups: dict[str, Setup] = field(default_factory=dict)


def _poisson_quantile(mean: float, probability: float) -> int:
    term = math.exp(-mean)
    total, count = term, 0
    while total < probability:
        count += 1
        term *= mean / count
        total += term
    return count


def solo_luck(blocks: float) -> tuple[float, float]:
    """Part du revenu moyen touchée en solo, malchance (10 %) et chance (90 %)."""
    if blocks <= 0:
        return 0.0, 1.0
    if blocks > 200:
        spread = _Z80 / math.sqrt(blocks)
        return 1.0 - spread, 1.0 + spread
    # Quand un bloc est improbable, le 90e centile vaut 0 : on garde la moyenne.
    return (
        _poisson_quantile(blocks, 0.1) / blocks,
        max(1.0, _poisson_quantile(blocks, 0.9) / blocks),
    )


def _bounds(now: float | None, average: float | None) -> tuple[float, float] | None:
    values = [value for value in (now, average) if value and value > 0]
    return (min(values), max(values)) if values else None


def _verdict(nets: dict[str, float | None]) -> str:
    """``solid``, ``fragile``, ``unlikely`` ou ``loss`` ; vide si incalculable."""
    if any(nets[name] is None for name in NAMES):
        return ""
    if nets["pessimistic"] > 0:
        return "solid"
    if nets["central"] > 0:
        return "fragile"
    return "unlikely" if nets["optimistic"] > 0 else "loss"


def evaluate(
    coin: dict[str, Any],
    coins_day: float | None,
    btc_eur: float | None,
    power_w: float | None,
    context: Context,
) -> dict[str, Any]:
    """Trois estimations €/jour pour un coin et un hashrate donnés."""
    settings = context.settings
    setup = context.setups.get(str(coin.get("tag") or "").upper(), Setup())
    fees = {
        "miner": miner_fee(coin.get("algo"), setup.software),
        "pool": pool_fee(setup.pool_fee_pct, settings["pool_fee_pct"], setup.pool, setup.solo),
    }
    days = settings["horizon_h"] / 24.0
    widen = math.sqrt(days)
    price_shift = settings["price_pct"] / 100.0 * widen
    network_shift = settings["difficulty_pct"] / 100.0 * widen

    price = coin.get("btc_per_coin")
    prices = _bounds(coin.get("btc_per_coin_now"), price)
    # ``coins_day`` est calculé sur le réseau actuel ; ces rapports le corrigent.
    now, average = coin.get("difficulty"), coin.get("difficulty24")
    ratio = average / now if now and average and now > 0 and average > 0 else 1.0

    luck_low, luck_high = 1.0, 1.0
    if setup.solo and coins_day and coin.get("block_reward"):
        luck_low, luck_high = solo_luck(coins_day / coin["block_reward"] * days)

    revenue: dict[str, float | None] = dict.fromkeys(NAMES)
    if coins_day is not None and price and prices and btc_eur:
        base = coins_day * btc_eur

        def kept(level: str) -> float:
            return (1 - fees["miner"][level] / 100.0) * (1 - fees["pool"][level] / 100.0)

        revenue = {
            "pessimistic": base * prices[0] * (1 - min(price_shift, _MAX_DROP))
            / (max(1.0, ratio) * (1 + network_shift))
            * kept("high") * settings["availability_low_pct"] / 100.0 * luck_low,
            "central": base * price * kept("central") * settings["availability_central_pct"] / 100.0,
            "optimistic": base * prices[1] * (1 + price_shift)
            / (min(1.0, ratio) * (1 - min(network_shift, 0.5)))
            * kept("low") * luck_high,
        }

    tariffs = {
        "pessimistic": context.tariff_high,
        "central": context.tariff_central,
        "optimistic": context.tariff_central,
    }
    out: dict[str, Any] = {}
    nets: dict[str, float | None] = {}
    for name in NAMES:
        tariff = tariffs[name]
        cost = None if power_w is None or tariff is None else float(power_w) / 1000.0 * 24.0 * tariff
        gain = revenue[name]
        nets[name] = None if gain is None or cost is None else gain - cost
        out[name] = {
            "revenue_eur_day": None if gain is None else round(gain, 4),
            "cost_eur_day": None if cost is None else round(cost, 4),
            "net_eur_day": None if nets[name] is None else round(nets[name], 4),
        }
    return {"scenarios": out, "fees": fees, "solo": setup.solo, "verdict": _verdict(nets)}
