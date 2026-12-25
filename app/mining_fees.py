"""Frais prélevés sur le minage : commission du mineur et frais de pool (§4.19).

La commission d'un mineur est celle que son éditeur publie dans le README du
dépôt des releases (URL dans ``miner_catalogue.SOURCES``), relevée à la date
``RETRIEVED``. Un algorithme absent de la table n'est pas deviné : on retombe
sur une fourchette, signalée comme hypothèse.

Chaque frais est une fourchette ``(bas, central, haut)`` en pourcentage. Un frais
connu porte trois fois la même valeur.
"""

from __future__ import annotations

import re
from statistics import median
from typing import Any

RETRIEVED = "2026-12-25"

#: Commission (%) par famille d'algorithme, puis par logiciel.
MINER_FEES: dict[str, dict[str, float]] = {
    "alephium": {"lolminer": 0.75, "rigel": 0.7},
    "autolykos2": {
        "srbminer": 1.0, "lolminer": 1.5, "t-rex": 2.0, "rigel": 1.0, "bzminer": 1.0, "gminer": 2.0,
    },
    "beamhash": {"lolminer": 1.0, "gminer": 2.0},
    "cryptonightgpu": {"srbminer": 0.85, "bzminer": 1.0},
    "cuckatoo31": {"lolminer": 2.0},
    "cuckatoo32": {"lolminer": 2.0},
    "cuckoo29": {"lolminer": 2.0, "gminer": 2.0},
    "equihash1254": {"gminer": 2.0},
    "equihash1445": {"lolminer": 1.0, "gminer": 2.0},
    "equihash2109": {"lolminer": 1.0, "gminer": 2.0},
    "etchash": {
        "srbminer": 0.65, "lolminer": 0.7, "t-rex": 1.0, "rigel": 0.7, "bzminer": 0.5, "gminer": 2.0,
    },
    "ethash": {
        "srbminer": 0.65, "lolminer": 0.7, "t-rex": 1.0, "rigel": 0.7, "bzminer": 0.5, "gminer": 2.0,
    },
    "evrprogpow": {"srbminer": 0.85},
    "firopow": {"srbminer": 0.85, "t-rex": 1.0},
    "fishhash": {"srbminer": 0.0, "lolminer": 1.0, "rigel": 1.0},
    "ghostrider": {"srbminer": 0.85, "xmrig": 1.0},
    "karlsenhashv2": {"lolminer": 1.0, "rigel": 1.0},
    "kawpow": {"srbminer": 0.85, "t-rex": 1.0, "rigel": 1.0, "bzminer": 1.0, "gminer": 2.0},
    "kheavyhash": {"lolminer": 0.75, "gminer": 1.0},
    "meowpow": {"srbminer": 0.85},
    "nexapow": {"lolminer": 2.0, "rigel": 2.0, "bzminer": 2.0},
    "octopus": {"lolminer": 2.0, "t-rex": 2.0, "rigel": 2.0, "bzminer": 1.0},
    "pearlhash": {"srbminer": 2.0, "bzminer": 2.0},
    "progpowz": {"srbminer": 0.85, "rigel": 1.0},
    "quantus": {"srbminer": 2.0, "bzminer": 2.0},
    "randomx": {"srbminer": 0.85, "xmrig": 1.0, "bzminer": 1.0},
    "sha3x": {"lolminer": 1.0, "rigel": 1.0},
    "sha512256d": {"lolminer": 0.75, "rigel": 1.0},
    "verthash": {"srbminer": 1.0},
    "verushash": {"bzminer": 1.0},
    "warthog": {"bzminer": 2.0},
    "xelishashv3": {"srbminer": 1.5, "rigel": 2.0},
    "yespower": {"srbminer": 0.85, "cpuminer-opt": 0.0},
}

#: Autres noms du même algorithme (WhatToMine, catalogue, lignes de commande).
_ALIASES: dict[str, str] = {
    "autolykos": "autolykos2",
    "autolykosv2": "autolykos2",
    "beamhash3": "beamhash",
    "beamhashiii": "beamhash",
    "blake3alephium": "alephium",
    "cngpu": "cryptonightgpu",
    "cuckoocycle": "cuckoo29",
    "heavyhash": "kheavyhash",
    "karlsenhash": "karlsenhashv2",
    "nexa": "nexapow",
    "pearl": "pearlhash",
    "progpowzano": "progpowz",
    "qpow": "quantus",
    "randomx0": "randomx",
    "rx0": "randomx",
}

#: Algorithme sans commission publiée connue : hypothèse, pas un relevé.
UNKNOWN_MINER_FEE = (0.85, 1.0, 2.0)
#: Écart retenu au-dessus de l'hypothèse quand le pool n'annonce pas ses frais.
UNKNOWN_POOL_MARGIN = 1.0

Fee = dict[str, Any]


def _fee(low: float, central: float, high: float, source: str, known: bool) -> Fee:
    return {"low": low, "central": central, "high": high, "source": source, "known": known}


def algo_key(algo: Any) -> str:
    key = re.sub(r"[^a-z0-9]+", "", str(algo or "").lower())
    return _ALIASES.get(key, key)


def miner_fee(algo: Any, software: str = "") -> Fee:
    """Commission du mineur ; sans logiciel choisi, fourchette des mineurs connus."""
    by_software = MINER_FEES.get(algo_key(algo)) or {}
    software = str(software or "").strip().lower()
    if software in by_software:
        value = by_software[software]
        return _fee(value, value, value, f"{software}, README du {RETRIEVED}", True)
    if by_software and not software:
        values = list(by_software.values())
        return _fee(
            min(values), median(values), max(values),
            f"mineur non choisi : {', '.join(sorted(by_software))}", False,
        )
    return _fee(*UNKNOWN_MINER_FEE, "commission inconnue : hypothèse", False)


def pool_fee(announced: float | None, assumed: float, pool: str = "", solo: bool = False) -> Fee:
    """Frais du pool : ceux qu'il annonce, sinon l'hypothèse des réglages."""
    if solo:
        return _fee(0.0, 0.0, 0.0, "solo : pas de pool", True)
    if announced is not None and 0 <= announced < 100:
        return _fee(announced, announced, announced, f"annoncés par {pool or 'le pool'}", True)
    return _fee(
        assumed, assumed, min(assumed + UNKNOWN_POOL_MARGIN, 100.0), "hypothèse des réglages", False,
    )
