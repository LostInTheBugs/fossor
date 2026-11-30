"""Machines HiveOS : proposition seulement, jamais d'action (point 5).

Le flight sheet pilote le mineur.  Sur une machine HiveOS, Fossor doit renvoyer
une proposition et n'exécuter **aucune** commande, même avec une version prête.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid

import pytest

from app import miner_updates as MU
from app import miner_upgrade as UP
from app import miner_versions as MV
from app.database import SessionLocal
from app.models import Machine, MinerProfile, MinerUpdateRun

WALLET = "demowallet000000000000000000000000000000"
BINARY = b"#!/bin/sh\necho srbminer\n"
MEMBER = "SRBMiner-Multi-3-8-4/srbminer_compute"


def _archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(MEMBER)
        info.size = len(BINARY)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(BINARY))
    return buffer.getvalue()


def _http(payload: str):
    def getter(url, headers=None, timeout=15):
        return 200, {"ETag": '"x"'}, payload
    return getter


def _releases(blob: bytes) -> str:
    return json.dumps([{
        "tag_name": "3.8.4", "draft": False, "prerelease": False,
        "body": f"Archive MD5 hashes:\nSRBMiner-Multi-3-8-4-Linux.tar.gz: {hashlib.md5(blob).hexdigest()}\n",
        "assets": [{"name": "SRBMiner-Multi-3-8-4-Linux.tar.gz",
                    "browser_download_url": "https://example.invalid/a.tar.gz"}],
    }])


def _fixtures(db):
    machine = Machine(
        uuid=str(uuid.uuid4()), name="Rig HiveOS", host="192.0.2.120", ssh_port=22,
        ssh_user="user", auth_type="fossor_key", os_kind="hiveos", enabled=True,
    )
    profile = MinerProfile(
        uuid=str(uuid.uuid4()), name="Rig HiveOS", coin="PRL", wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360", software="srbminer",
        binary_url="https://example.invalid/a.tar.gz", sha256="c" * 64,
        binary_path="srbminer_compute", version="3.8.3",
        cmdline="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute --pool {pool}",
        api_port=18082, api_kind="srbminer", execution_mode="host", enabled=True,
    )
    db.add_all([machine, profile])
    db.commit()
    db.refresh(machine)
    db.refresh(profile)
    return machine, profile


@pytest.fixture(autouse=True)
def _fresh_cache():
    MU.reset()
    yield
    MU.reset()


@pytest.mark.asyncio
async def test_hiveos_proposition_sans_aucune_commande(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine, profile = _fixtures(db)
        blob = _archive()
        await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
        MV.prepare(db, profile, downloader=lambda url: blob)
        calls: list = []

        async def runner(m, command, stdin=None, timeout=None):
            calls.append(command)
            return {"ok": True, "status": 0, "stdout": "", "stderr": ""}

        async def push(m, local, remote):
            calls.append("push")

        report = await UP.apply(db, profile, machine, runner=runner, push=push)
        assert report["action"] == "proposal"
        assert report["applied"] is False
        assert calls == []
        assert report["flight_sheet"]["miner"] == "srbminer"
        assert report["flight_sheet"]["version"] == "3.8.4"
        assert "flight sheet" in report["flight_sheet"]["note"]
        db.refresh(profile)
        assert profile.version == "3.8.3"
        row = db.query(MinerUpdateRun).one()
        assert row.status == "proposal"
        assert row.to_version == "3.8.4"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_hiveos_par_l_api_ne_touche_rien(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine, profile = _fixtures(db)
        profile_id, machine_id = profile.id, machine.id
    finally:
        db.close()
    from app.main import app as application
    from httpx import AsyncClient, ASGITransport

    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login = await client.post("/api/login", data={"username": "admin", "password": "admin"})
        assert login.status_code == 200
        client.cookies.set("fossor_session", login.cookies.get("fossor_session", ""), domain="test")
        response = await client.post(
            f"/api/miner/profiles/{profile_id}/update/apply", json={"machine_id": machine_id}
        )
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "proposal"


@pytest.mark.asyncio
async def test_parc_mixte_hiveos_propose_et_ubuntu_est_mis_a_jour(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.pilotage.simulated_for", lambda db, machine: False)
    db = SessionLocal()
    try:
        hiveos, profile = _fixtures(db)
        ubuntu = Machine(
            uuid=str(uuid.uuid4()), name="Rig Ubuntu", host="192.0.2.121", ssh_port=22,
            ssh_user="fossor", auth_type="fossor_key", os_kind="ubuntu", enabled=True,
        )
        db.add(ubuntu)
        db.commit()
        db.refresh(ubuntu)
        from app.models import MachineStatus, Metric, ProfileInstallation
        from app import miners as M
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        db.add(ProfileInstallation(profile_id=profile.id, machine_id=ubuntu.id,
                                   sha256="c" * 64, path="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute",
                                   source="started"))
        db.add(Metric(machine_uuid=ubuntu.uuid, ts=(now - timedelta(minutes=5)).isoformat(),
                      hashrate_hs=100.0))
        db.add(MachineStatus(machine_uuid=ubuntu.uuid, ts=now.isoformat(), online=True,
                             rejected=0, total_hashrate_hs=96.0,
                             profiles_json=json.dumps([{"unit": M.unit_name({"name": profile.name}),
                                                        "active": True, "hashrate_hs": 96.0,
                                                        "rejected": 0}])))
        db.commit()
        blob = _archive()
        await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
        prepared = MV.prepare(db, profile, downloader=lambda url: blob)
        calls: list = []
        state = {"t": 0.0}
        clock = lambda: state["t"]

        async def sleep(seconds):
            state["t"] += seconds

        async def runner(machine, command, stdin=None, timeout=None):
            calls.append((machine.name, command))
            return {"ok": True, "status": 0,
                    "stdout": prepared["sha256"] if "sha256sum" in command else "", "stderr": ""}

        async def push(machine, local, remote):
            return None

        report = await UP.deploy(
            db, profile, [hiveos, ubuntu], verify_minutes=1, hashrate_min_pct=90,
            runner=runner, push=push, sleep=sleep, clock=clock, poll_seconds=60,
        )
        assert report["ok"] is True
        assert [r["action"] for r in report["reports"]] == ["proposal", "updated"]
        assert not [c for c in calls if c[0] == "Rig HiveOS"]
        assert [c for c in calls if c[0] == "Rig Ubuntu"]
        db.refresh(profile)
        assert profile.version == "3.8.4"
    finally:
        db.close()
