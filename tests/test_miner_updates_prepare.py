"""Préparation d'une version dans Fossor : MD5 publié, extraction, SHA256 (point 2).

Archive tar.gz factice construite en mémoire, API GitHub simulée : aucun réseau,
aucune machine touchée.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid

import pytest

from app import miner_updates as MU
from app import miner_versions as MV
from app.database import SessionLocal
from app.models import MinerProfile, MinerVersion

WALLET = "demowallet000000000000000000000000000000"
BINARY = b"#!/bin/sh\necho srbminer 3.8.4\n"
MEMBER = "SRBMiner-Multi-3-8-4/srbminer_compute"


def _archive(member: str = MEMBER, data: bytes = BINARY) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _releases(blob: bytes, md5: str | None = "auto", asset: str = "srbminer-3.8.4-linux.tar.gz") -> str:
    digest = hashlib.md5(blob).hexdigest() if md5 == "auto" else md5
    body = "Archive MD5 hashes:\n" + (f"{asset}: {digest}\n" if digest else "aucune empreinte\n")
    return json.dumps([
        {
            "tag_name": "3.8.4",
            "draft": False,
            "prerelease": False,
            "body": body,
            "published_at": "2026-11-05T10:00:00Z",
            "html_url": "https://example.invalid/3.8.4",
            "assets": [{"name": asset, "browser_download_url": "https://example.invalid/a.tar.gz"}],
        }
    ])


def _http(payload: str):
    def getter(url, headers=None, timeout=15):
        return 200, {"ETag": '"x"', "X-RateLimit-Remaining": "40"}, payload

    return getter


def _profile(db, version: str = "3.8.3") -> MinerProfile:
    profile = MinerProfile(
        uuid=str(uuid.uuid4()),
        name="Rig SRB",
        coin="PRL",
        wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360",
        software="srbminer",
        binary_url="https://example.invalid/srb.tar.gz",
        sha256="c" * 64,
        binary_path="srbminer_compute",
        version=version,
        cmdline="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute --pool {pool}",
        api_port=18082,
        api_kind="srbminer",
        execution_mode="host",
        enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


@pytest.fixture(autouse=True)
def _fresh_cache():
    MU.reset()
    yield
    MU.reset()


@pytest.mark.asyncio
async def test_prepare_controle_le_md5_extrait_le_binaire_et_enregistre_le_sha256():
    blob = _archive()
    await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
    db = SessionLocal()
    try:
        profile = _profile(db)
        result = MV.prepare(db, profile, downloader=lambda url: blob)
        assert result["version"] == "3.8.4"
        assert result["md5"] == hashlib.md5(blob).hexdigest()
        assert result["sha256"] == hashlib.sha256(blob).hexdigest()
        assert result["binary_sha256"] == hashlib.sha256(BINARY).hexdigest()
        assert result["binary_name"] == MEMBER
        stored = open(result["archive_path"], "rb").read()
        assert stored == blob
        row = db.query(MinerVersion).filter(MinerVersion.profile_id == profile.id).one()
        assert row.status == "prepared"
        assert row.md5 == result["md5"]
        # rien n'est poussé : le profil reste en 3.8.3
        db.refresh(profile)
        assert profile.version == "3.8.3"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_md5_different_refuse_la_preparation():
    blob = _archive()
    await MU.check_software(
        "srbminer", force=True, http=_http(_releases(blob, md5="0" * 32))
    )
    db = SessionLocal()
    try:
        profile = _profile(db)
        with pytest.raises(MU.UpdateError, match="MD5 différent"):
            MV.prepare(db, profile, downloader=lambda url: blob)
        assert db.query(MinerVersion).count() == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_md5_absent_refuse_la_preparation():
    blob = _archive()
    await MU.check_software("srbminer", force=True, http=_http(_releases(blob, md5=None)))
    db = SessionLocal()
    try:
        profile = _profile(db)
        with pytest.raises(MU.UpdateError, match="MD5 publié absent"):
            MV.prepare(db, profile, downloader=lambda url: blob)
        assert db.query(MinerVersion).count() == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_binaire_attendu_absent_de_l_archive_est_refuse():
    blob = _archive(member="autre/xmrig")
    await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
    db = SessionLocal()
    try:
        profile = _profile(db)
        with pytest.raises(MU.UpdateError):
            MV.prepare(db, profile, downloader=lambda url: blob)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_sans_veille_en_cache_la_preparation_est_refusee():
    db = SessionLocal()
    try:
        profile = _profile(db)
        with pytest.raises(MU.UpdateError, match="aucune release en cache"):
            MV.prepare(db, profile, downloader=lambda url: _archive())
    finally:
        db.close()


@pytest.mark.asyncio
async def test_prepare_puis_route_api(client):
    blob = _archive()
    db = SessionLocal()
    try:
        profile = _profile(db)
        profile_id = profile.id
    finally:
        db.close()
    await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
    MV.DOWNLOADER = lambda url: blob
    try:
        response = await client.post(f"/api/miner/profiles/{profile_id}/update/prepare", json={})
    finally:
        MV.DOWNLOADER = None
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["version"] == "3.8.4"
    versions = await client.get(f"/api/miner/profiles/{profile_id}/update/versions")
    assert versions.status_code == 200
    assert versions.json()[0]["status"] == "prepared"
