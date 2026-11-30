"""Veille des versions de mineurs : API GitHub simulée, cache, badge (point 1).

Aucun réseau : ``check_software`` reçoit une API simulée.  Le corps de la
release reproduit la forme réelle de SRBMiner (« Archive MD5 hashes », pas de
SHA256) et l'archive Windows est présente pour vérifier qu'elle est ignorée.
"""

from __future__ import annotations

import json
import uuid

import pytest

from app import miner_updates as MU
from app.database import SessionLocal
from app.models import MinerProfile

MD5 = "5d1f15c5e0c1c1b2a3a4b5c6d7e8f901"
WALLET = "demowallet000000000000000000000000000000"
BODY = (
    "SRBMiner-Multi v3.8.4\n\n"
    "Archive MD5 hashes:\n"
    f"SRBMiner-Multi-3-8-4-Linux.tar.gz: {MD5}\n"
    "SRBMiner-Multi-3-8-4-Windows.zip: 0123456789abcdef0123456789abcdef\n"
)

RELEASES = [
    {
        "tag_name": "3.8.4",
        "name": "3.8.4",
        "draft": False,
        "prerelease": False,
        "body": BODY,
        "published_at": "2026-11-05T10:00:00Z",
        "html_url": "https://example.invalid/srbminer/3.8.4",
        "assets": [
            {"name": "SRBMiner-Multi-3-8-4-Windows.zip",
             "browser_download_url": "https://example.invalid/win.zip"},
            {"name": "SRBMiner-Multi-3-8-4-Linux.tar.gz",
             "browser_download_url": "https://example.invalid/linux.tar.gz"},
        ],
    },
    {
        "tag_name": "3.8.3",
        "name": "3.8.3",
        "draft": False,
        "prerelease": False,
        "body": "Archive MD5 hashes:\nSRBMiner-Multi-3-8-3-Linux.tar.gz: "
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
        "published_at": "2026-09-01T10:00:00Z",
        "html_url": "https://example.invalid/srbminer/3.8.3",
        "assets": [{"name": "SRBMiner-Multi-3-8-3-Linux.tar.gz",
                    "browser_download_url": "https://example.invalid/linux383.tar.gz"}],
    },
]


@pytest.fixture(autouse=True)
def _fresh_cache():
    MU.reset()
    yield
    MU.reset()


def _profile(db, version: str = "3.8.3") -> MinerProfile:
    profile = MinerProfile(
        uuid=str(uuid.uuid4()),
        name=f"Profil {version}",
        coin="PRL",
        wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360",
        software="srbminer",
        binary_url="https://example.invalid/srbminer.tar.gz",
        sha256="c" * 64,
        binary_path="srbminer_compute",
        version=version,
        cmdline="/opt/fossor/miners/srbminer/{version}/srbminer_compute --pool {pool}",
        api_port=18082,
        api_kind="srbminer",
        execution_mode="host",
        enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def _http(body=json.dumps(RELEASES), status=200, headers=None, calls=None):
    def getter(url, request_headers=None, timeout=15):
        if calls is not None:
            calls.append((url, dict(request_headers or {})))
        return status, headers or {"ETag": '"abc"', "X-RateLimit-Remaining": "57"}, body

    return getter


@pytest.mark.asyncio
async def test_release_lue_version_archive_linux_et_md5():
    payload = await MU.check_software("srbminer", force=True, http=_http())
    assert payload["error"] is None
    latest = payload["latest"]
    assert latest["version"] == "3.8.4"
    assert latest["asset_name"] == "SRBMiner-Multi-3-8-4-Linux.tar.gz"
    assert latest["asset_url"] == "https://example.invalid/linux.tar.gz"
    assert latest["md5"] == MD5
    assert payload["rate_limit_remaining"] == 57


def test_le_windows_n_est_jamais_l_archive_retenue():
    releases = MU.parse_releases(json.dumps(RELEASES))
    assert [r["asset_name"] for r in releases] == [
        "SRBMiner-Multi-3-8-4-Linux.tar.gz",
        "SRBMiner-Multi-3-8-3-Linux.tar.gz",
    ]


def test_md5_absent_reste_absent():
    assert MU.published_md5("Notes sans empreinte", "SRBMiner-Multi-3-8-4-Linux.tar.gz") is None


def test_md5_ambigu_n_est_pas_devine():
    body = "aaaa1111bbbb2222cccc3333dddd4444 x\n11112222333344445555666677778888 y\n"
    assert MU.published_md5(body, "inconnu.tar.gz") is None


@pytest.mark.asyncio
async def test_le_cache_evite_une_seconde_requete():
    calls: list = []
    await MU.check_software("srbminer", force=True, http=_http(calls=calls))
    again = await MU.check_software("srbminer", force=False, http=_http(calls=calls))
    assert len(calls) == 1
    assert again["from_cache"] is True
    assert again["latest"]["version"] == "3.8.4"


@pytest.mark.asyncio
async def test_le_304_conserve_la_version_et_reutilise_l_etag(monkeypatch):
    calls: list = []
    await MU.check_software("srbminer", force=True, http=_http(calls=calls))
    monkeypatch.setenv("FOSSOR_MINER_CHECK_INTERVAL", "0")
    payload = await MU.check_software(
        "srbminer", force=False,
        http=_http(body="", status=304, headers={"X-RateLimit-Remaining": "12"}, calls=calls),
    )
    assert len(calls) == 2
    assert calls[1][1].get("If-None-Match") == '"abc"'
    assert payload["latest"]["version"] == "3.8.4"
    assert payload["not_modified"] == 1


@pytest.mark.asyncio
async def test_403_signale_la_limite_de_requetes():
    payload = await MU.check_software(
        "srbminer", force=True,
        http=_http(body="{}", status=403, headers={"X-RateLimit-Remaining": "0"}),
    )
    assert "Limite de requêtes GitHub atteinte" in payload["error"]
    assert payload["rate_limit_remaining"] == 0


@pytest.mark.asyncio
async def test_badge_sur_la_liste_des_profils(client):
    db = SessionLocal()
    try:
        _profile(db, "3.8.3")
        _profile(db, "3.8.4")
    finally:
        db.close()
    await MU.check_software("srbminer", force=True, http=_http())
    response = await client.get("/api/miner/profiles")
    assert response.status_code == 200
    rows = {row["version"]: row for row in response.json()}
    assert rows["3.8.3"]["update_available"] is True
    assert rows["3.8.3"]["update_version"] == "3.8.4"
    assert rows["3.8.4"]["update_available"] is False
