"""Compatibilité GPU ↔ algorithme : besoin mémoire réel, carte par carte.

Remplace l'ancien seuil unique de 4 Go. Chaque besoin porte sa source ; quand
aucune source fiable n'existe, le besoin reste inconnu et le verdict est
« incertain » — jamais une valeur devinée.

Trois verdicts par carte :

* ``ok``   : la mémoire suffit au besoin documenté ;
* ``warn`` : on ne peut pas trancher (VRAM ou besoin inconnu, DAG variable) ;
* ``ko``   : la mémoire est sous le minimum, la carte ne peut pas miner.

Algorithmes à DAG : un token qui vient de naître part d'un petit jeu de données,
alors qu'une chaîne ancienne en a un gros. Pour une chaîne connue, la taille du
jour est estimée depuis un relevé daté ; pour un token inconnu, le besoin est
donc une fourchette, de la taille de départ à celle de la chaîne de référence.

Module pur : aucune base, aucun réseau.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Any

#: Marge au-delà du DAG (README bzminer : « 256 MiB to spare »).
DAG_MARGIN_MB = 256
#: Une carte « 8 Go » annonce 8151 à 8192 Mo : tolérance sur les tailles commerciales.
NOMINAL_TOLERANCE = 0.97

_BZMINER = "README github.com/bzminer/bzminer"
_LOLMINER = "README github.com/Lolliedieb/lolMiner-releases"
_KRYPTEX = "pool.kryptex.com/{}/dag-size-calculator"


@dataclass(frozen=True)
class Chain:
    """Taille du jeu de données d'une chaîne connue, relevée à une date."""

    ticker: str
    size_mb: int
    measured: date
    mb_per_day: float
    source: str

    def size_at(self, day: date) -> int:
        return round(self.size_mb + max(0, (day - self.measured).days) * self.mb_per_day)


#: Croissance : écart entre la taille relevée et le prochain palier daté de la même page.
CHAINS: dict[str, Chain] = {
    chain.ticker: chain
    for chain in (
        Chain("ETC", 4488, date(2026, 12, 25), 0.89, _KRYPTEX.format("etc")),
        Chain("ETHW", 7880, date(2026, 12, 25), 1.80, _KRYPTEX.format("ethw")),
        Chain("RVN", 6000, date(2026, 12, 12), 1.54, _KRYPTEX.format("rvn")),
        # +5 % toutes les 51 200 blocs de 2 min.
        Chain("ERG", 7407, date(2026, 12, 25), 5.2, _KRYPTEX.format("erg")),
        # 8,83 Gio à l'étape 309, +16 Mio tous les 524 288 blocs de 0,5 s.
        Chain("CFX", 9042, date(2026, 12, 25), 5.3, _BZMINER),
    )
}


@dataclass(frozen=True)
class Requirement:
    """Besoin d'une famille : ``min_mb`` obligatoire, ``ok_mb`` suffisant."""

    family: str
    min_mb: int | None = None
    ok_mb: int | None = None
    launch_mb: int | None = None  # DAG : taille au bloc 0
    chain: str = ""               # DAG : chaîne de référence
    note: str = ""
    source: str = ""


def _dag(family: str, launch_mb: int, chain: str = "") -> Requirement:
    return Requirement(
        family, launch_mb=launch_mb, chain=chain,
        note="DAG qui grossit avec la chaîne",
        source=CHAINS[chain].source if chain else "",
    )


def _light(family: str) -> Requirement:
    return Requirement(family, 0, 0, note="calcul pur, pas de jeu de données en mémoire")


def _unknown(family: str) -> Requirement:
    return Requirement(family, note="besoin mémoire non documenté")


#: (motifs, besoin). Le motif le plus long présent dans le texte l'emporte ;
#: un motif de moins de 6 caractères doit être un mot entier.
TABLE: tuple[tuple[tuple[str, ...], Requirement], ...] = (
    (("etchash", "etc"), _dag("etchash", 1024, "ETC")),
    (("ethash", "ethw", "ethereumpow"), _dag("ethash", 1024, "ETHW")),
    (("kawpow", "rvn", "ravencoin", "xna", "neoxa", "meowcoin", "clore"),
     _dag("kawpow", 1024, "RVN")),
    (("firopow",), _dag("firopow", 1024)),
    (("progpow", "meowpow", "evrprogpow", "progpowz"), _dag("progpow", 1024)),
    (("autolykos", "autolykos2", "ergo"), _dag("autolykos2", 2048, "ERG")),
    (("octopus", "cfx", "conflux"), _dag("octopus", 4096, "CFX")),
    (("fishhash", "ironfish"), Requirement(
        "fishhash", 5120, 6144, note="jeu de données fixe de 4608 Mo",
        source="fips.ironfish.network, FIP-3")),
    (("phihash",), Requirement(
        "phihash", 4096, note="DAG de 4 Go au départ, puis croissant",
        source="arxiv.org/html/2412.17979v1")),
    (("beamhash", "beamhash3", "beam"), Requirement(
        "beamhash", 3072, 6144, note="3 Go minimum, 6 Go pour le solveur de lolMiner",
        source="beam.mw/docs/mining ; " + _LOLMINER)),
    (("equihash1445",), Requirement(
        "equihash144_5", 2048, 2048, note="près de 2 Go", source="bytwork.com/en/soft/miniz")),
    (("equihash1927",), Requirement(
        "equihash192_7", 3072, 3072, note="2,7 Go", source="bytwork.com/en/soft/miniz")),
    (("c29", "cuckaroo29", "cuckaroom29"), Requirement(
        "cuckaroo29", 6144, 12288, note="6 Go (Grin C29M) à environ 10 Go libres (Tari)",
        source=_LOLMINER + " ; " + _BZMINER)),
    (("cuckaroo30", "cortex", "ctxc"), Requirement(
        "cuckaroo30", 8192, 10240, note="8 Go minimum",
        source=_LOLMINER + " ; 2miners.com/blog/?p=3631")),
    (("cuckatoo31",), Requirement(
        "cuckatoo31", 4096, 8192, note="solveur réduit sur 4 Go, normal sur 8 Go",
        source=_LOLMINER)),
    (("cuckatoo32",), Requirement(
        "cuckatoo32", 8192, 16384, note="expérimental sur 8 Go, solveur dédié sur 16 Go",
        source=_LOLMINER)),
    (("nexapow", "nexa"), Requirement(
        "nexa", None, 8192, note="table réduite automatiquement sur les petites cartes",
        source=_LOLMINER)),
    (("pearlhash", "pearl"), Requirement(
        "pearlhash", None, 8192, note="aucun minimum publié ; 8 Go documentés",
        source=_BZMINER)),
    (("tenrai", "tenq"), Requirement(
        "tenq", 2458, 3072, note="environ 2,4 Go libres", source=_BZMINER)),
    (("kheavyhash", "heavyhash", "kaspa"), _light("kheavyhash")),
    (("blake3", "alephium"), _light("blake3")),
    (("sha512256d", "radiant"), _light("sha512256d")),
    (("sha256ton",), _light("sha256ton")),
    (("sha256d",), _light("sha256d")),
    (("sha3x",), _light("sha3x")),
    (("quantus",), _light("quantus")),
    (("equihash",), _unknown("equihash")),
    (("zelhash", "equihash1254"), _unknown("zelhash")),
    (("equihash2109",), _unknown("equihash210_9")),
    (("cuckoo", "cuckatoo", "cuckaroo", "cuckarood29"), _unknown("cuckoo")),
    (("karlsenhash", "karlsen"), _unknown("karlsenhash")),
    (("pyrinhash", "pyrin"), _unknown("pyrinhash")),
    (("xelishash", "xelis"), _unknown("xelishash")),
    (("verthash",), _unknown("verthash")),
    (("scrypt",), _unknown("scrypt")),
    (("cryptonightgpu", "cngpu"), _unknown("cryptonight_gpu")),
)

#: Familles CPU : le critère GPU ne s'applique pas.
_CPU_PATTERNS = (
    "randomx", "rx", "rx0", "cryptonight", "argon2", "verushash", "ghostrider", "yescrypt",
    "yespower", "cpupower", "scryptjane", "nighthash", "boundhash",
)

_PATTERNS: tuple[tuple[str, Requirement | None], ...] = tuple(
    (pattern, requirement) for patterns, requirement in TABLE for pattern in patterns
) + tuple((pattern, None) for pattern in _CPU_PATTERNS)


def _plain(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(char for char in text if not unicodedata.combining(char)).lower()


def resolve(algo: Any) -> tuple[str, Requirement | None]:
    """``("gpu", besoin)``, ``("cpu", None)``, ``("unknown", None)`` ou ``("empty", None)``."""
    text = _plain(algo).strip()
    if not text:
        return "empty", None
    words = set(re.split(r"[^a-z0-9]+", text))
    compact = re.sub(r"[^a-z0-9]+", "", text)
    best: tuple[str, Requirement | None] | None = None
    for pattern, requirement in _PATTERNS:
        found = pattern in words or pattern == compact or (len(pattern) >= 6 and pattern in compact)
        if found and (best is None or len(pattern) > len(best[0])):
            best = (pattern, requirement)
    if best is not None:
        return ("cpu", None) if best[1] is None else ("gpu", best[1])
    if words & {"gpu", "cuda", "opencl"}:
        return "gpu", _unknown("algo GPU annoncé")
    return "unknown", None


def _go(mb: float) -> str:
    return f"{mb / 1024:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " Go"


@dataclass(frozen=True)
class Need:
    """Besoin chiffré pour un token donné."""

    min_mb: int | None
    ok_mb: int | None
    nominal: bool
    text: str


def need_for(
    requirement: Requirement, coin: Any = "", declared_mb: int | None = None,
    today: date | None = None,
) -> Need:
    """Besoin d'un token : chaîne connue, fourchette, ou VRAM annoncée par le projet."""
    today = today or date.today()
    if requirement.launch_mb is not None:
        low: int | None = requirement.launch_mb + DAG_MARGIN_MB
        reference = CHAINS.get(requirement.chain)
        high = reference.size_at(today) + DAG_MARGIN_MB if reference else None
        nominal = False
        if reference and str(coin or "").strip().upper() == reference.ticker:
            low = high
            text = f"DAG de {reference.ticker} estimé, {_go(high)} avec la marge"
        elif high is not None:
            text = f"DAG : {_go(low)} au lancement, {_go(high)} sur {reference.ticker} aujourd'hui"
        else:
            text = f"DAG : {_go(low)} au lancement, taille actuelle non relevée"
    else:
        low, high, nominal = requirement.min_mb, requirement.ok_mb, True
        text = requirement.note
    if declared_mb:
        # L'annonce du projet tranche, sans passer sous le minimum documenté.
        if low is None or declared_mb >= low:
            low, nominal = int(declared_mb), True
        high = low
        text = f"{_go(declared_mb)} annoncés par le projet ; {text}"
    return Need(low, high, nominal, text)


def card_verdict(vram_mb: int | None, need: Need) -> str:
    if need.ok_mb == 0:
        return "ok"
    if not vram_mb:
        return "warn"
    factor = NOMINAL_TOLERANCE if need.nominal else 1.0
    if need.min_mb is not None and vram_mb < need.min_mb * factor:
        return "ko"
    if need.ok_mb is not None and vram_mb >= need.ok_mb * factor:
        return "ok"
    return "warn"


def algo_of_cmdline(cmdline: Any) -> str:
    """Algorithme passé au mineur (``-a``, ``--algo``, ``--algorithm``), sinon vide."""
    match = re.search(r"(?:^|\s)(?:-a|--algo|--algorithm)[\s=]+([^\s{}]+)(?=\s|$)", str(cmdline or ""))
    return match.group(1).strip("'\"") if match else ""
