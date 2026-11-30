"""Veille des versions de mineurs (§ mises à jour des mineurs, point 1).

Le catalogue de profils ne connaît que des logiciels ; ce module relie chacun
à son dépôt GitHub, lit l'API des releases, et retient pour la dernière version
publiée l'archive Linux et le MD5 **écrit dans le corps de la release**.

Deux règles de la vérification de version de Fossor sont reprises telles
quelles : un cache avec ``ETag``/``304`` et le respect du rate-limit GitHub
(``X-RateLimit-Remaining``, ``403`` = limite atteinte).  Aucune requête n'est
faite à l'import : la veille est déclenchée par l'API ou par un test explicite.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone

from app import update_checker

#: Dépôts GitHub connus, un par logiciel du catalogue.
REPOS: dict[str, str] = {
    "srbminer": "doktor83/SRBMiner-Multi",
    "lolminer": "Lolliedieb/lolMiner-releases",
    "bzminer": "bzminer/bzminer",
    "xmrig": "xmrig/xmrig",
    "t-rex": "trexminer/T-Rex",
    "rigel": "rigelminer/rigel",
    "gminer": "develsoftware/GMinerRelease",
    "cpuminer-opt": "JayDDee/cpuminer-opt",
}

DEFAULT_INTERVAL = 3600
TIMEOUT = 15

#: Cache par logiciel : ``{"releases": [...], "etag": ..., "checked_at": ...}``.
CACHE: dict[str, dict] = {}

_TAG = re.compile(r"^[vV]?(\d+(?:\.\d+){1,3})$")
_MD5 = re.compile(r"\b([0-9a-fA-F]{32})\b")
_ARCHIVE = (".tar.gz", ".tar.xz", ".zip")


class UpdateError(RuntimeError):
    """Veille ou préparation refusée — message affichable tel quel."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def interval() -> int:
    raw = os.environ.get("FOSSOR_MINER_CHECK_INTERVAL")
    if raw is None or not str(raw).strip():
        return DEFAULT_INTERVAL
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_INTERVAL


def releases_url(software: str) -> str:
    repo = REPOS.get(str(software or "").strip().lower())
    if not repo:
        raise UpdateError(f"logiciel sans dépôt GitHub connu : {software or '(vide)'}")
    base = (os.environ.get("FOSSOR_MINER_RELEASES_URL") or "https://api.github.com").rstrip("/")
    return f"{base}/repos/{repo}/releases"


def version_key(value: str) -> tuple[int, ...]:
    """Clé de comparaison des versions de logiciels (``3.8.4`` → ``(3, 8, 4)``)."""
    return tuple(int(part) for part in re.findall(r"\d+", str(value or "")))


def is_newer(candidate: str, current: str) -> bool:
    try:
        return version_key(candidate) > version_key(current)
    except (TypeError, ValueError):
        return False


def linux_asset(assets: list[dict]) -> dict | None:
    """Archive Linux d'une release : ``.tar.gz`` d'abord, jamais un installeur Windows."""
    candidates = []
    for asset in assets or []:
        name = str((asset or {}).get("name") or "")
        url = str((asset or {}).get("browser_download_url") or "")
        low = name.lower()
        if not name or not url or "linux" not in low:
            continue
        if not low.endswith(_ARCHIVE):
            continue
        rank = 0 if low.endswith(".tar.gz") else 1
        candidates.append((rank, name, url))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return {"name": candidates[0][1], "url": candidates[0][2]}


def published_md5(body: str, asset_name: str = "") -> str | None:
    """MD5 publié dans le corps de la release, pour l'archive Linux.

    Le dépôt SRBMiner ne publie que des MD5 (« Archive MD5 hashes »), pas de
    SHA256.  On cherche d'abord la ligne qui nomme l'archive ; à défaut, un
    unique MD5 dans le corps est retenu, plusieurs restent ambigus et valent
    ``None`` (la préparation refusera).
    """
    text = str(body or "")
    if not text:
        return None
    wanted = str(asset_name or "").strip().lower()
    if wanted:
        for line in text.splitlines():
            if wanted in line.lower():
                match = _MD5.search(line)
                if match:
                    return match.group(1).lower()
    found = {match.group(1).lower() for match in _MD5.finditer(text)}
    if len(found) == 1:
        return next(iter(found))
    return None


def parse_release(item: dict) -> dict | None:
    """Une release GitHub → version, archive Linux, MD5 publié."""
    if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
        return None
    raw_tag = str(item.get("tag_name") or "").strip()
    match = _TAG.match(raw_tag)
    if not match:
        return None
    version = match.group(1)
    asset = linux_asset(item.get("assets") or [])
    if asset is None:
        return None
    body = item.get("body") or ""
    return {
        "version": version,
        "tag": raw_tag,
        "asset_name": asset["name"],
        "asset_url": asset["url"],
        "md5": published_md5(body, asset["name"]),
        "published_at": item.get("published_at"),
        "html_url": item.get("html_url"),
        "body": body,
    }


def parse_releases(payload: str) -> list[dict]:
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    releases = [release for release in (parse_release(item) for item in data) if release]
    releases.sort(key=lambda release: version_key(release["version"]), reverse=True)
    return releases


def _http_get(url: str, headers: dict | None = None, timeout: int = TIMEOUT):
    """Même client que la vérification de version de Fossor (UA, en-têtes)."""
    return update_checker._http_get(url, headers, timeout)


def _state(software: str) -> dict:
    return CACHE.setdefault(
        software,
        {
            "software": software,
            "repo": REPOS.get(software),
            "releases": [],
            "latest": None,
            "etag": None,
            "checked_at": None,
            "rate_limit_remaining": None,
            "error": None,
            "checks": 0,
            "not_modified": 0,
        },
    )


def cached(software: str) -> dict | None:
    state = CACHE.get(str(software or "").strip().lower())
    return dict(state) if state else None


def reset() -> None:
    CACHE.clear()


async def check_software(software: str, force: bool = False, http=None) -> dict:
    """Lit l'API des releases une fois par intervalle ; ne lève jamais.

    ``http`` est injectable : les tests passent une API simulée, le code de
    production utilise ``update_checker._http_get``.
    """
    key = str(software or "").strip().lower()
    if key not in REPOS:
        return {"software": key, "error": f"logiciel sans dépôt GitHub connu : {key or '(vide)'}"}
    state = _state(key)
    ttl = interval()
    if not force and state["checked_at"] and ttl > 0:
        try:
            age = time.time() - float(state["checked_at"])
        except (TypeError, ValueError):
            age = ttl + 1
        if age < ttl:
            payload = dict(state)
            payload["from_cache"] = True
            return payload

    headers = {}
    if state["etag"] and not force:
        headers["If-None-Match"] = state["etag"]
    getter = http or _http_get
    try:
        status, response_headers, body = getter(releases_url(key), headers, TIMEOUT)
    except Exception as exc:  # réseau, DNS, TLS
        state["error"] = f"{type(exc).__name__}: {exc}"
        state["checked_at"] = time.time()
        state["checks"] += 1
        return dict(state)

    remaining = update_checker._header(response_headers, "X-RateLimit-Remaining")
    state["rate_limit_remaining"] = (
        int(remaining) if remaining is not None and str(remaining).isdigit() else None
    )
    state["checked_at"] = time.time()
    state["checks"] += 1

    if status == 304:
        state["not_modified"] += 1
        state["error"] = None
    elif status == 200:
        releases = parse_releases(body)
        state["releases"] = releases
        state["latest"] = releases[0] if releases else None
        state["etag"] = update_checker._header(response_headers, "ETag") or state["etag"]
        state["error"] = None
        state["not_modified"] = 0
    elif status == 403:
        state["error"] = (
            "Limite de requêtes GitHub atteinte"
            f" (X-RateLimit-Remaining={remaining if remaining is not None else '?'})"
        )
    else:
        state["error"] = f"Réponse GitHub inattendue : HTTP {status}"
    payload = dict(state)
    payload["from_cache"] = False
    return payload


def latest(software: str) -> dict | None:
    state = CACHE.get(str(software or "").strip().lower())
    return dict(state["latest"]) if state and state.get("latest") else None


def profile_badge(profile) -> dict:
    """Badge d'un profil : version publiée seulement si elle est plus récente.

    Ne fait aucune requête : lit le cache.  Un profil dont le logiciel n'a pas
    de dépôt connu, ou dont la version est à jour, n'affiche rien.
    """
    software = str(getattr(profile, "software", "") or "").strip().lower()
    current = str(getattr(profile, "version", "") or "").strip()
    info = latest(software)
    if not info:
        return {"update_available": False, "update_version": "", "software": software}
    newer = is_newer(info["version"], current)
    return {
        "update_available": newer,
        "update_version": info["version"] if newer else "",
        "latest_version": info["version"],
        "software": software,
        "md5_known": bool(info.get("md5")),
    }


def badges(profiles) -> dict[int, dict]:
    return {profile.id: profile_badge(profile) for profile in profiles}


# ── Réglages (aucune mise à jour automatique par défaut) ─────────────
AUTO_KEY = "miner_auto_update"
VERIFY_KEY = "miner_verify_minutes"
PCT_KEY = "miner_hashrate_min_pct"
SETTINGS_DEFAULTS = {"auto_update": False, "verify_minutes": 10, "hashrate_min_pct": 90}


def _get(db, key: str, default):
    from app.ai_config import get_setting

    try:
        value = get_setting(db, key, default)
    except Exception:  # base sans réglages : le défaut s'applique
        value = None
    return default if value is None else value


def settings(db) -> dict:
    auto = _get(db, AUTO_KEY, SETTINGS_DEFAULTS["auto_update"])
    minutes = _get(db, VERIFY_KEY, SETTINGS_DEFAULTS["verify_minutes"])
    pct = _get(db, PCT_KEY, SETTINGS_DEFAULTS["hashrate_min_pct"])
    try:
        minutes = max(1, int(minutes))
    except (TypeError, ValueError):
        minutes = SETTINGS_DEFAULTS["verify_minutes"]
    try:
        pct = min(100, max(1, int(pct)))
    except (TypeError, ValueError):
        pct = SETTINGS_DEFAULTS["hashrate_min_pct"]
    return {"auto_update": bool(auto), "verify_minutes": minutes, "hashrate_min_pct": pct}


def save_settings(db, values: dict) -> dict:
    from app.ai_config import set_setting

    if "auto_update" in values:
        set_setting(db, AUTO_KEY, bool(values.get("auto_update")))
    if "verify_minutes" in values:
        try:
            minutes = max(1, int(values.get("verify_minutes")))
        except (TypeError, ValueError):
            raise UpdateError("durée de vérification invalide : minutes entières attendues")
        set_setting(db, VERIFY_KEY, minutes)
    if "hashrate_min_pct" in values:
        try:
            pct = min(100, max(1, int(values.get("hashrate_min_pct"))))
        except (TypeError, ValueError):
            raise UpdateError("seuil de hashrate invalide : pourcentage entier attendu")
        set_setting(db, PCT_KEY, pct)
    db.commit()
    return settings(db)
