"""Grille d'évaluation des tokens : huit critères, chacun avec ses preuves (§4.8).

La veille apporte des **faits sourcés** ; Fossor recalcule lui-même ce qu'il
peut vérifier et n'affiche jamais « OK » sans preuve. Quatre verdicts :

* ``ok``   : vérifié par Fossor, ou annoncé par la veille avec une source ;
* ``warn`` : incertain — donnée absente, non sourcée ou périmée ;
* ``ko``   : refusé ;
* ``na``   : non applicable.

Fraîcheur, compatibilité, rentabilité, opportunité et confiance sont calculées
par Fossor. Utilité et équipe viennent de la veille. Le risque combine les deux :
le verdict le plus sévère l'emporte.

Une source est une adresse et une date de consultation. Fossor ne l'ouvre pas :
il vérifie qu'elle existe, qu'elle est datée et récente, pas ce qu'elle dit.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app import criteria as CRIT
from app import gpu_compat as GC
from app import scenarios

LABELS: dict[str, str] = {
    "fraicheur": "Fraîcheur",
    "utilite": "Utilité",
    "equipe": "Équipe",
    "compatibilite": "Compatibilité",
    "rentabilite": "Rentabilité",
    "risque": "Risque",
    "opportunite": "Opportunité",
    "confiance": "Confiance",
}
CHECKS: dict[str, str] = {
    "fraicheur": "Date du lancement réel du réseau (launched_at), comparée à la fenêtre de fraîcheur.",
    "utilite": "Problème résolu, avec preuves.",
    "equipe": "Identité, historique, transparence.",
    "compatibilite": "Matériel, mémoire, mineur disponible. Calculé par Fossor.",
    "rentabilite": "Revenus, frais et électricité en trois scénarios. Calculé par Fossor depuis market.",
    "risque": "Malware, liquidité, centralisation (bloc risk).",
    "opportunite": "Gain attendu face au minage actuel. Calculé par Fossor.",
    "confiance": "Nombre, diversité et date des sources. Calculé par Fossor.",
}
#: Clés de la règle « criteria », antérieures à la grille.
ALIASES = {"fenetre": "fraicheur", "gpu": "compatibilite"}
FRESHNESS_KEYS = ("fraicheur", "fenetre")
VERDICT_LABELS = {"ok": "OK", "warn": "incertain", "ko": "refusé", "na": "non applicable"}
_SEVERITY = {"na": 0, "ok": 0, "warn": 1, "ko": 2}

#: Critères qui reposent sur des informations extérieures à Fossor.
SOURCED = ("fraicheur", "utilite", "equipe", "rentabilite", "risque")
MIN_SOURCED = 4
MIN_DOMAINS = 2
SOURCE_MAX_AGE = timedelta(days=7)
MARKET_MAX_AGE = timedelta(hours=24)
REFERENCE_MAX_AGE = timedelta(hours=24)
#: Seuils d'alerte de centralisation (choix de Fossor, pas une norme).
TOP_SHARE_PCT = 50.0
PREMINE_PCT = 10.0

REFERENCE_KEY = "token_grid_reference"
MARKET_FIELDS = (
    "price_eur", "network_hashrate_hs", "block_reward", "block_time_s", "hashrate_hs", "power_w",
)
_MARKET_NAMES = {
    "price_eur": "cours", "network_hashrate_hs": "hashrate réseau",
    "block_reward": "récompense par bloc", "block_time_s": "temps de bloc",
}
MAX_SOURCES = 10


# ── Normalisation des faits transmis par la veille ────────────────────
def normalize_sources(value: Any) -> list[dict[str, str]]:
    """``[{url, title, seen_at}]`` ; seules les adresses http(s) sont gardées."""
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[dict[str, str]] = []
    for item in value:
        raw = item if isinstance(item, dict) else {"url": item}
        url = str(raw.get("url") or "").strip()[:500]
        if not _host(url) or any(known["url"] == url for known in out):
            continue
        out.append(
            {
                "url": url,
                "title": str(raw.get("title") or "").strip()[:200],
                "seen_at": str(raw.get("seen_at") or "").strip()[:40],
            }
        )
        if len(out) == MAX_SOURCES:
            break
    return out


def _host(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.") if parsed.scheme in ("http", "https") else ""


def _number(value: Any, minimum: float = 0.0, maximum: float = 1e30) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and minimum <= number <= maximum else None


def normalize_facts(raw: dict[str, Any]) -> dict[str, Any]:
    """Faits facultatifs d'un candidat ; une valeur illisible est ignorée."""
    out: dict[str, Any] = {}
    launched = str(raw.get("launched_at") or "").strip()[:40]
    if launched:
        out["launched_at"] = launched
    market = raw.get("market")
    if isinstance(market, dict):
        clean: dict[str, Any] = {}
        for name in MARKET_FIELDS:
            number = _number(market.get(name))
            if number is not None and (number > 0 or name == "price_eur"):
                clean[name] = number
        for name in ("device_model", "at"):
            text = str(market.get(name) or "").strip()[:80]
            if text:
                clean[name] = text
        if clean:
            out["market"] = clean
    risk = raw.get("risk")
    if isinstance(risk, dict):
        clean = {}
        if isinstance(risk.get("miner_open_source"), bool):
            clean["miner_open_source"] = risk["miner_open_source"]
        if isinstance(risk.get("exchanges"), list):
            clean["exchanges"] = [str(item).strip()[:60] for item in risk["exchanges"][:20] if str(item).strip()]
        for name, maximum in (("volume_24h_eur", 1e15), ("premine_pct", 100.0), ("top_miner_pct", 100.0)):
            number = _number(risk.get(name), maximum=maximum)
            if number is not None:
                clean[name] = number
        if clean:
            out["risk"] = clean
    return out


# ── Contexte : ce que Fossor sait de l'installation ───────────────────
@dataclass
class Context:
    """Données de Fossor, lues une fois pour toute une page de tokens."""

    now: datetime
    freshness: dict[str, Any] | None
    max_share_pct: float | None
    inventory: list[dict[str, Any]] = field(default_factory=list)
    cpus: list[dict[str, Any]] = field(default_factory=list)
    benchmarks: list[dict[str, Any]] = field(default_factory=list)
    reference: dict[str, Any] = field(default_factory=dict)
    money: scenarios.Context | None = None


def load_context(db: Any, now: datetime | None = None) -> Context:
    from app import energy
    from app.ai_config import get_setting
    from app.models import BenchmarkProfile, BenchmarkRun, Device, Rule
    from app.routers.rentability import _setups

    now = now or datetime.now(timezone.utc)
    rules = {row.id: row.params or {} for row in db.query(Rule).filter(Rule.enabled.is_(True)).all()}
    share = rules.get("max_network_share")
    settings = scenarios.load(db)
    average, highest = energy.average_prices(now, settings["horizon_h"], energy.get_tariff(db))
    cpus: dict[str, int] = {}
    for device in db.query(Device).filter(
        Device.kind == "cpu", Device.present.is_(True), Device.enabled_for_mining.is_(True)
    ):
        model = (device.model or "CPU").strip()
        cpus[model] = cpus.get(model, 0) + 1
    # Un benchmark simulé donne un hashrate fictif : il ne prouve rien.
    simulated = {row[0] for row in db.query(BenchmarkRun.id).filter(BenchmarkRun.simulated.is_(True))}
    reference = get_setting(db, REFERENCE_KEY, None)
    return Context(
        now=now,
        freshness=rules.get("freshness"),
        max_share_pct=None if share is None else float(share.get("max_pct", 10)),
        inventory=CRIT.gpu_inventory(db),
        cpus=[{"model": model, "count": count} for model, count in sorted(cpus.items())],
        benchmarks=[
            {"model": row.gpu_model, "algo": row.algo, "hashrate_hs": row.hashrate_hs,
             "power_w": row.power_w, "at": row.updated_at}
            for row in db.query(BenchmarkProfile).all()
            if row.hashrate_hs and row.power_w and row.run_id not in simulated
        ],
        reference=reference if isinstance(reference, dict) else {},
        money=scenarios.Context(settings, average, highest, _setups(db)),
    )


def remember_reference(db: Any, devices: list[dict[str, Any]]) -> None:
    """Garde le net central du token miné par chaque modèle de carte."""
    from app.ai_config import get_setting, set_setting

    stamp = datetime.now(timezone.utc).isoformat()
    stored = get_setting(db, REFERENCE_KEY, None)
    known = dict(stored) if isinstance(stored, dict) else {}
    for entry in devices:
        if entry.get("kind") != "gpu" or not entry.get("current_coin"):
            continue
        # Une panne de la source ne doit pas effacer la dernière valeur connue.
        if entry.get("error"):
            continue
        row = next((item for item in entry.get("rows") or [] if item.get("current")), None)
        # Cours du bitcoin indisponible : le net manque, la valeur connue reste.
        if row and row.get("net_eur_day") is None:
            continue
        known[entry["model"]] = {
            "coin": entry["current_coin"],
            "net_eur_day": row.get("net_eur_day") if row else None,
            "at": stamp,
        }
    set_setting(db, REFERENCE_KEY, known)
    db.commit()


# ── Calcul des critères ───────────────────────────────────────────────
Row = dict[str, Any]


def _parse(value: Any) -> datetime | None:
    from app.analyses import parse_ts

    return parse_ts(value)


def _hours(value: float) -> str:
    return f"{value:.0f} h" if abs(value) < 72 else f"{value / 24:.0f} j"


def _euros(value: float) -> str:
    return f"{value:+.2f} €/j".replace(".", ",")


def _percent(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " %"


def _day(value: Any) -> str:
    moment = _parse(value)
    return moment.strftime("%d/%m/%Y %H:%M UTC") if moment else str(value)


def age_hours(launched_at: Any, now: datetime) -> float | None:
    """Âge réel du réseau ; négatif si le lancement est à venir."""
    moment = _parse(launched_at)
    return None if moment is None else (now - moment).total_seconds() / 3600.0


def _freshness(candidate: dict[str, Any], sources: list[dict[str, str]], ctx: Context) -> tuple[str, str] | None:
    age = age_hours(candidate.get("launched_at"), ctx.now)
    if age is None:
        return None
    launched = f"lancé le {_day(candidate['launched_at'])}"
    if age < 0:
        return "warn", f"Réseau pas encore lancé : prévu le {_day(candidate['launched_at'])}."
    if ctx.freshness is None:
        return "na", f"Réseau {launched}, âgé de {_hours(age)} ; règle de fraîcheur désactivée."
    low = float(ctx.freshness.get("min_hours", 0))
    high = float(ctx.freshness.get("max_hours", 72))
    watch = float(ctx.freshness.get("watch_days", 7)) * 24
    text = f"Réseau {launched}, âgé de {_hours(age)} (fenêtre {low:.0f} à {high:.0f} h)"
    if age > max(high, watch):
        return "ko", text + " : trop tard."
    if age > high:
        return "warn", text + " : hors fenêtre, encore en surveillance."
    if age < low:
        return "warn", text + " : trop récent."
    if not sources:
        return "warn", text + " : date annoncée sans source."
    return "ok", text + "."


def _compatibility(candidate: dict[str, Any], ctx: Context) -> tuple[str, str]:
    from app import miner_catalogue as MC

    algo = candidate.get("algo")
    review = MC.review_candidate(candidate) if algo else {}
    kind, _need = GC.resolve(algo)
    if kind == "cpu":
        total = sum(entry["count"] for entry in ctx.cpus)
        verdict = "ok" if total else "ko"
        note = f"Algorithme CPU : {total} CPU activé(s) pour le minage" if total else (
            "Algorithme CPU, mais aucun CPU activé pour le minage")
    else:
        found = CRIT.gpu_criterion(
            None, algo, candidate.get("ticker"), candidate.get("vram_min_mb"), inventory=ctx.inventory
        )
        verdict, note = found["verdict"], found["note"][:1].upper() + found["note"][1:]
    if review.get("miners_compatible"):
        names = sorted({item["software_name"] for item in review.get("miners") or []})
        note += f". Mineurs connus : {', '.join(names[:5])}."
    else:
        verdict = "warn" if verdict == "ok" else verdict
        note += ". Aucun mineur standard confirmé pour cet algorithme."
    return verdict, note


def _same_model(left: str, right: str) -> bool:
    def plain(value: str) -> str:
        text = re.sub(r"nvidia|geforce|amd|radeon|intel|\(r\)|\(tm\)", " ", value.lower())
        return re.sub(r"[^a-z0-9]+", "", text)

    return bool(plain(left)) and plain(left) == plain(right)


def _fleet(candidate: dict[str, Any], ctx: Context) -> tuple[list[dict[str, Any]], str]:
    """Cartes chiffrables : mesure du benchmark d'abord, valeur annoncée sinon."""
    from app.mining_fees import algo_key

    market = candidate.get("market") or {}
    kind, requirement = GC.resolve(candidate.get("algo"))
    if kind == "cpu":
        pool = [dict(entry) for entry in ctx.cpus]
    else:
        need = GC.need_for(requirement, candidate.get("ticker"), candidate.get("vram_min_mb")) if requirement else None
        pool = [
            {"model": entry["model"], "count": entry["count"]}
            for entry in ctx.inventory
            if entry["usable"] and (need is None or GC.card_verdict(entry["vram_mb"], need) != "ko")
        ]
    out: list[dict[str, Any]] = []
    measured = False
    # Le benchmark range ses mesures par algorithme ou, à défaut, par ticker.
    keys = {algo_key(candidate.get("algo")), algo_key(candidate.get("ticker"))} - {""}
    models = {entry["model"] for entry in pool}
    for entry in pool:
        runs = [
            item for item in ctx.benchmarks
            if kind != "cpu" and algo_key(item["algo"]) in keys and _same_model(item["model"], entry["model"])
        ]
        if runs:
            best = max(runs, key=lambda item: item["hashrate_hs"])
            out.append({**entry, "hashrate_hs": best["hashrate_hs"], "power_w": best["power_w"]})
            measured = True
            continue
        named = market.get("device_model")
        matches = _same_model(named, entry["model"]) if named else len(models) == 1
        if matches and market.get("hashrate_hs") and market.get("power_w"):
            out.append({**entry, "hashrate_hs": market["hashrate_hs"], "power_w": market["power_w"]})
    return out, "mesuré par Fossor" if measured else "annoncé par la veille"


def _estimate(candidate: dict[str, Any], ctx: Context) -> dict[str, Any]:
    """Projection €/jour du parc, ou la liste de ce qui manque pour la faire."""
    market = candidate.get("market") or {}
    cards, origin = _fleet(candidate, ctx)
    missing = [label for name, label in _MARKET_NAMES.items() if not market.get(name)]
    if not cards:
        missing.append("hashrate et puissance de nos machines")
    ours = sum(card["hashrate_hs"] * card["count"] for card in cards)
    network = market.get("network_hashrate_hs")
    out: dict[str, Any] = {
        "missing": missing, "cards": cards, "origin": origin,
        # Notre arrivée grossit le réseau : elle dilue notre propre part.
        "share_pct": 100.0 * ours / (network + ours) if ours and network else None,
    }
    if missing or ctx.money is None or network is None:
        return out
    from app.rentability import coin_per_day

    coin = {
        "tag": candidate.get("ticker"), "algo": candidate.get("algo"),
        "nethash_hs": network + ours, "block_time": market["block_time_s"],
        "block_reward": market["block_reward"], "btc_per_coin": market["price_eur"],
    }
    power = sum(card["power_w"] * card["count"] for card in cards)
    # Cours déjà en euros : le taux de change de ``evaluate`` vaut 1.
    result = scenarios.evaluate(coin, coin_per_day(coin, ours), 1.0, power, ctx.money)
    out["nets"] = {name: result["scenarios"][name]["net_eur_day"] for name in scenarios.NAMES}
    out["verdict"] = result["verdict"]
    return out


def _market_at(candidate: dict[str, Any], evaluated_at: Any) -> datetime | None:
    return _parse((candidate.get("market") or {}).get("at")) or _parse(evaluated_at)


def _profitability(
    candidate: dict[str, Any], estimate: dict[str, Any], sources: list[dict[str, str]],
    evaluated_at: Any, ctx: Context,
) -> tuple[str, str] | None:
    if not candidate.get("market"):
        return None
    if estimate["missing"]:
        return "warn", "Calcul impossible, il manque : " + ", ".join(estimate["missing"]) + "."
    nets = estimate.get("nets") or {}
    if any(nets.get(name) is None for name in scenarios.NAMES):
        return "warn", "Calcul impossible avec les données transmises."
    count = sum(card["count"] for card in estimate["cards"])
    note = (
        f"Net pour {count} {'CPU' if GC.resolve(candidate.get('algo'))[0] == 'cpu' else 'carte(s)'} : {_euros(nets['pessimistic'])} au pire, "
        f"{_euros(nets['central'])} attendu, {_euros(nets['optimistic'])} au mieux, frais et "
        f"électricité compris (hashrate {estimate['origin']})."
    )
    verdict = {"solid": "ok", "loss": "ko"}.get(estimate["verdict"], "warn")
    moment = _market_at(candidate, evaluated_at)
    if verdict == "ok" and (moment is None or ctx.now - moment > MARKET_MAX_AGE):
        verdict = "warn"
        note += " Données de marché de plus de 24 h."
    if verdict == "ok" and not sources:
        verdict = "warn"
        note += " Données de marché sans source."
    return verdict, note


def _opportunity(candidate: dict[str, Any], estimate: dict[str, Any], ctx: Context) -> tuple[str, str]:
    if GC.resolve(candidate.get("algo"))[0] == "cpu":
        return "na", "Token CPU : le minage GPU actuel continue."
    nets = estimate.get("nets") or {}
    if any(nets.get(name) is None for name in scenarios.NAMES):
        return "warn", "Comparaison impossible : rentabilité du token non calculée."
    total, coins, oldest = 0.0, set(), ctx.now
    for card in estimate["cards"]:
        known = ctx.reference.get(card["model"]) or {}
        moment = _parse(known.get("at"))
        if known.get("net_eur_day") is None or moment is None or ctx.now - moment > REFERENCE_MAX_AGE:
            coin = known.get("coin") or "actuel"
            return "warn", f"Comparaison impossible : rentabilité récente du token {coin} inconnue sur {card['model']}."
        total += float(known["net_eur_day"]) * card["count"]
        coins.add(str(known.get("coin") or "?"))
        oldest = min(oldest, moment)
    gain = nets["central"] - total
    note = (
        f"{_euros(gain)} attendu par rapport à {', '.join(sorted(coins))} "
        f"({_euros(total)}, relevé du {oldest.strftime('%d/%m/%Y %H:%M UTC')})."
    )
    if gain > 0:
        if nets["pessimistic"] < total:
            note += " Le scénario pessimiste reste en dessous."
        return "ok", note
    return ("warn" if nets["optimistic"] > total else "ko"), note


def _risk(
    candidate: dict[str, Any], estimate: dict[str, Any], ctx: Context
) -> tuple[list[tuple[str, str]], list[str]]:
    """Alertes de Fossor et aspects du risque restés sans information."""
    from app import miner_catalogue as MC

    facts = candidate.get("risk") or {}
    flags: list[tuple[str, str]] = []
    unknown: list[str] = []
    if MC._own_miner(candidate) and not facts.get("miner_open_source"):
        flags.append(("warn", "malware : mineur propre au projet, à lancer en VM"))
    elif not candidate.get("algo") and "miner_open_source" not in facts:
        unknown.append("malware")
    if "exchanges" not in facts and "volume_24h_eur" not in facts:
        unknown.append("liquidité")
    elif facts.get("exchanges") == [] or facts.get("volume_24h_eur") == 0:
        flags.append(("warn", "liquidité : aucune vente possible pour le moment"))
    if "premine_pct" not in facts and "top_miner_pct" not in facts:
        unknown.append("centralisation")
    if (facts.get("premine_pct") or 0) > PREMINE_PCT:
        flags.append(("warn", f"centralisation : {_percent(facts['premine_pct'])} de prémine"))
    if (facts.get("top_miner_pct") or 0) > TOP_SHARE_PCT:
        flags.append(("warn", f"centralisation : un mineur ou un pool tient {_percent(facts['top_miner_pct'])} du réseau"))
    share = estimate.get("share_pct")
    if share is not None and ctx.max_share_pct is not None and share > ctx.max_share_pct:
        flags.append(("ko", f"réseau trop petit : nous en ferions {_percent(share)} "
                            f"(maximum {_percent(ctx.max_share_pct)})"))
    return flags, unknown


def _confidence(rows: dict[str, Row], links: list[str], ctx: Context) -> tuple[str, str]:
    sourced = [key for key in SOURCED if rows[key]["sources"]]
    sources = [item for key in sourced for item in rows[key]["sources"]]
    if not sources:
        if any(_host(link) for link in links):
            return "warn", "Des liens généraux, mais aucune source rattachée à un critère."
        return "ko", "Aucune source."
    domains = {_host(item["url"]) for item in sources}
    fresh = 0
    for key in sourced:
        moments = [_parse(item["seen_at"]) for item in rows[key]["sources"]]
        # Une heure de tolérance sur l'horloge ; une date future ne prouve rien.
        fresh += any(m and -timedelta(hours=1) <= ctx.now - m <= SOURCE_MAX_AGE for m in moments)
    note = (
        f"{len(sourced)} critère(s) sourcé(s) sur {len(SOURCED)}, {len(domains)} site(s) différent(s), "
        f"{fresh} critère(s) avec une source consultée depuis moins de {SOURCE_MAX_AGE.days} jours."
    )
    return ("ok" if fresh >= MIN_SOURCED and len(domains) >= MIN_DOMAINS else "warn"), note


# ── Assemblage ────────────────────────────────────────────────────────
def _claims(candidate: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Avis de la veille par critère de la grille, et critères hors grille."""
    known: dict[str, dict[str, Any]] = {}
    extra: list[dict[str, Any]] = []
    for item in candidate.get("criteria") or []:
        key = ALIASES.get(item.get("key", ""), item.get("key", ""))
        if key not in LABELS:
            extra.append(item)
        elif key in known:
            # « gpu » et « compatibilite » ensemble : le plus sévère, sources réunies.
            worst = max(known[key], item, key=lambda entry: _SEVERITY.get(entry.get("verdict", "na"), 0))
            merged = [*(known[key].get("sources") or []), *(item.get("sources") or [])]
            known[key] = {**worst, "sources": normalize_sources(merged)}
        else:
            known[key] = item
    return known, extra


def _claimed(claim: dict[str, Any] | None, required: bool, calculated: bool) -> tuple[str, str]:
    """Verdict tiré du seul avis de la veille : jamais « OK » sans source."""
    if not claim:
        return "warn", "Non évalué par la veille."
    verdict, note = claim.get("verdict") or "na", claim.get("note") or ""
    if verdict == "ok" and calculated:
        return "warn", (note + " — " if note else "") + "OK annoncé, mais Fossor n'a pas les données pour le vérifier."
    if verdict == "na" and required:
        return "warn", (note + " — " if note else "") + "critère toujours applicable, à évaluer."
    if verdict == "ok" and not claim.get("sources"):
        return "warn", (note + " — " if note else "") + "OK annoncé sans source."
    return verdict, note or "Sans justification."


def evaluate(candidate: dict[str, Any], ctx: Context, evaluated_at: Any = None) -> dict[str, Any]:
    """Grille complète d'un candidat : ``{rows, extra, counts, evaluated_at}``."""
    claims, extra = _claims(candidate)
    sources = {key: list((claims.get(key) or {}).get("sources") or []) for key in LABELS}
    estimate = _estimate(candidate, ctx)
    computed: dict[str, tuple[str, str] | None] = {
        "fraicheur": _freshness(candidate, sources["fraicheur"], ctx),
        "compatibilite": _compatibility(candidate, ctx),
        "rentabilite": _profitability(candidate, estimate, sources["rentabilite"], evaluated_at, ctx),
        "opportunite": _opportunity(candidate, estimate, ctx),
    }
    rows: dict[str, Row] = {}
    for key, label in LABELS.items():
        claim = claims.get(key)
        result = computed.get(key)
        by = "fossor"
        if result is None:
            by = "veille"
            result = _claimed(
                claim, required=key not in ("utilite", "equipe"),
                calculated=key in ("fraicheur", "rentabilite"),
            )
        rows[key] = {
            "key": key, "label": label, "verdict": result[0], "note": result[1],
            "sources": sources[key], "by": by,
            "claim": {"verdict": claim["verdict"], "note": claim.get("note") or ""} if claim else None,
        }

    risk = rows["risque"]
    flags, unknown = _risk(candidate, estimate, ctx)
    if risk["verdict"] == "ok" and unknown:
        risk["verdict"] = "warn"
    if unknown:
        risk["note"] += f" Non renseigné : {', '.join(unknown)}."
    if flags:
        risk["by"] = "fossor+veille" if claims.get("risque") else "fossor"
        risk["verdict"] = max([risk["verdict"], *(flag[0] for flag in flags)], key=lambda v: _SEVERITY[v])
        risk["note"] = "Alerte " + " ; ".join(text for _verdict, text in flags) + ". " + risk["note"]

    verdict, note = _confidence(rows, candidate.get("links") or [], ctx)
    rows["confiance"].update(verdict=verdict, note=note, by="fossor")

    ordered = list(rows.values())
    return {
        "rows": ordered,
        "extra": extra,
        "counts": {name: sum(row["verdict"] == name for row in ordered) for name in VERDICT_LABELS},
        "evaluated_at": ctx.now.isoformat(),
    }


def refused(grid: dict[str, Any]) -> list[str]:
    """Critères refusés par Fossor ; un refus de la veille a déjà son avertissement."""
    return [
        row["label"] for row in grid["rows"]
        if row["verdict"] == "ko" and (row["claim"] or {}).get("verdict") != "ko"
    ]


def unproven(grid: dict[str, Any], keys: list[str]) -> list[str]:
    """Critères exigés qui restent incertains ou refusés, avec leur justification."""
    return [
        f"{row['label']} {VERDICT_LABELS[row['verdict']]} ({row['note'].rstrip('.')})"
        for row in grid["rows"]
        if row["key"] in keys and row["verdict"] in ("warn", "ko")
    ]


def instructions() -> dict[str, Any]:
    """Mode d'emploi servi à la veille dans ``GET /api/hermes/context``."""
    return {
        "criteria": [{"key": key, "label": label, "check": CHECKS[key]} for key, label in LABELS.items()],
        "verdicts": VERDICT_LABELS,
        "format": {
            "criteria": [
                {"key": "utilite", "verdict": "ok|warn|ko|na", "note": "justification",
                 "sources": [{"url": "https://…", "title": "page lue", "seen_at": "date ISO de consultation"}]}
            ],
            "launched_at": "date ISO du premier bloc du réseau principal",
            "market": {
                "price_eur": "cours en euros", "network_hashrate_hs": "H/s", "block_reward": "tokens par bloc",
                "block_time_s": "secondes", "hashrate_hs": "H/s d'une seule carte ou d'un seul CPU",
                "power_w": "watts de cette carte ou de ce CPU", "device_model": "modèle concerné",
                "at": "date ISO du relevé",
            },
            "risk": {
                "miner_open_source": "true|false", "exchanges": ["places de marché, [] si aucune"],
                "volume_24h_eur": "euros", "premine_pct": "%", "top_miner_pct": "part du premier mineur ou pool, %",
            },
        },
        "note": "Champs du candidat d'une analyse. Un « ok » sans source devient « incertain ». Ne "
        "transmettre que des valeurs lues dans une source, jamais une estimation ; omettre le reste. "
        "Fossor recalcule fraîcheur, compatibilité, rentabilité, opportunité et confiance.",
    }
