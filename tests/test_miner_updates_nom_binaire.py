"""Nom local du profil vs nom canonique du binaire dans l'archive SRBMiner.

Cas réel de la prod 049 : les profils SRBMiner du parc portent
``binary_path = "srbminer_compute"`` (nom donné localement), alors que
l'archive ``SRBMiner-Multi-3-9-2-Linux.tar.gz`` contient
``SRBMiner-Multi-3-9-2/SRBMiner-MULTI``.  La préparation doit retrouver le
binaire par le catalogue, puis l'installer **sous le nom du profil** pour que
la cmdline reste valable (seul le dossier de version change).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import miner_catalogue as MC
from app import miner_upgrade as MU2
from app import miner_updates as MU
from app import miner_versions as MV
from app import miners as M
from app.database import SessionLocal
from app.models import MinerProfile

WALLET = "demowallet000000000000000000000000000000"
BINARY = b"\x7fELF fossor fake SRBMiner-MULTI 3.9.2\n"
ROOT = "SRBMiner-Multi-3-9-2/"
MEMBER = ROOT + "SRBMiner-MULTI"
ASSET = "SRBMiner-Multi-3-9-2-Linux.tar.gz"


def _archive(member: str = MEMBER, extra: tuple[str, ...] = ()) -> bytes:
    """Archive factice qui reproduit la vraie structure (sous-dossier + annexes)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        entries = [(member, BINARY)]
        entries += [
            (ROOT + "README.txt", b"SRBMiner-MULTI 3.9.2\n"),
            (ROOT + "start-srbminer.sh", b"#!/bin/sh\n./SRBMiner-MULTI\n"),
        ]
        entries += [(name, b"autre binaire\n") for name in extra]
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith("SRBMiner-MULTI") else 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _payload(blob: bytes, tag: str = "3.9.2", asset: str = ASSET) -> str:
    body = "Archive MD5 hashes:\n" + f"{asset}: {hashlib.md5(blob).hexdigest()}\n"
    return json.dumps([
        {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "body": body,
            "published_at": "2026-11-29T10:00:00Z",
            "html_url": "https://example.invalid/3.9.2",
            "assets": [{"name": asset, "browser_download_url": "https://example.invalid/srb.tar.gz"}],
        }
    ])


def _http(payload: str):
    def getter(url, headers=None, timeout=15):
        return 200, {"ETag": '"x"', "X-RateLimit-Remaining": "40"}, payload

    return getter


def _profile(db, root: str = "/opt/fossor/miners") -> MinerProfile:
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
        version="3.9.1",
        cmdline=f"{root}/srbminer/3.9.1/srbminer_compute --algorithm pearl --pool {{pool}}",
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


async def _prepare(db, blob: bytes, asset: str = ASSET, root: str = "/opt/fossor/miners"):
    await MU.check_software("srbminer", force=True, http=_http(_payload(blob, asset=asset)))
    return MV.prepare(db, _profile(db, root), downloader=lambda url: blob)


def test_le_catalogue_connait_le_nom_canonique_de_chaque_logiciel():
    assert MC.canonical_binary("srbminer") == "SRBMiner-MULTI"
    ids = [item["id"] for item in MC.CATALOGUE["softwares"]]
    assert ids and all(MC.canonical_binary(software) for software in ids)


@pytest.mark.asyncio
async def test_prepare_trouve_le_binaire_par_le_catalogue_et_garde_le_nom_du_profil(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "INSTALL_ROOT", str(tmp_path / "opt" / "fossor" / "miners"))
    blob = _archive()
    db = SessionLocal()
    try:
        result = await _prepare(db, blob, root=M.INSTALL_ROOT)
        assert result["version"] == "3.9.2"
        assert result["binary_name"] == MEMBER
        assert result["binary_sha256"] == hashlib.sha256(BINARY).hexdigest()
        profile = db.query(MinerProfile).one()
        assert profile.binary_path == "srbminer_compute"
        assert profile.version == "3.9.1"

        # L'installation : archive extraite à côté, binaire posé sous le nom du profil.
        new_dir = M.install_dir("srbminer", "3.9.2")
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            tar.extractall(new_dir, filter="data")
        assert Path(new_dir, MEMBER).read_bytes() == BINARY
        steps = MU2._script_steps(profile, MV.prepared(db, profile), SimpleNamespace(name="rig"), "root")
        install = next(step for step in steps if step.title == "binaire sous le nom du profil")
        assert install.argv == (
            "install", "-m", "0755", f"{new_dir}/{MEMBER}", f"{new_dir}/srbminer_compute",
        )
        subprocess.run(install.argv, check=True, capture_output=True)
        installed = Path(new_dir, "srbminer_compute")
        assert installed.read_bytes() == BINARY
        assert os.access(installed, os.X_OK)

        MU2._switch(db, profile, MV.prepared(db, profile))
        db.refresh(profile)
        assert profile.version == "3.9.2"
        assert profile.binary_path == "srbminer_compute"
        assert f"{new_dir}/srbminer_compute" in profile.cmdline
        assert "3.9.1" not in profile.cmdline
    finally:
        db.close()


@pytest.mark.asyncio
async def test_prepare_refuse_deux_candidats_meme_avec_le_nom_canonique():
    blob = _archive(extra=(ROOT + "SRBMiner-MULTI",))
    db = SessionLocal()
    try:
        with pytest.raises(MU.UpdateError) as error:
            await _prepare(db, blob)
        assert "ambigu" in str(error.value)
    finally:
        db.close()
