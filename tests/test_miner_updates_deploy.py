"""Déploiement progressif : machine par machine, arrêt au premier échec (point 4).

Réglage « mise à jour auto des mineurs » désactivé par défaut ; boutons = appels
explicites à l'API.  Runner et push simulés, aucune machine touchée.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import miner_updates as MU
from app import miner_upgrade as UP
from app import miner_versions as MV
from app import miners as M
from app.database import SessionLocal
from app.models import Machine, MachineStatus, Metric, MinerProfile, ProfileInstallation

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
        return 200, {"ETag": '"x"', "X-RateLimit-Remaining": "42"}, payload
    return getter


def _releases(blob: bytes) -> str:
    return json.dumps([{
        "tag_name": "3.8.4", "draft": False, "prerelease": False,
        "body": f"Archive MD5 hashes:\nSRBMiner-Multi-3-8-4-Linux.tar.gz: {hashlib.md5(blob).hexdigest()}\n",
        "assets": [{"name": "SRBMiner-Multi-3-8-4-Linux.tar.gz",
                    "browser_download_url": "https://example.invalid/a.tar.gz"}],
    }])


def _machine(db, name: str) -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()), name=name, host="192.0.2.110", ssh_port=22,
        ssh_user="fossor", auth_type="fossor_key", os_kind="ubuntu", enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


def _profile(db, machine) -> MinerProfile:
    profile = MinerProfile(
        uuid=str(uuid.uuid4()), name="Rig SRB", coin="PRL", wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360", software="srbminer",
        binary_url="https://example.invalid/a.tar.gz", sha256="c" * 64,
        binary_path="srbminer_compute", version="3.8.3",
        cmdline="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute --pool {pool}",
        api_port=18082, api_kind="srbminer", execution_mode="host", enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def _install(db, profile, machine, version="3.8.3"):
    db.add(ProfileInstallation(
        profile_id=profile.id, machine_id=machine.id, sha256="c" * 64,
        path=f"/opt/fossor/miners/srbminer/{version}/srbminer_compute", source="started",
    ))
    db.commit()


def _state(db, machine, profile, hashrate: float, baseline: float | None = None):
    now = datetime.now(timezone.utc)
    db.add(Metric(machine_uuid=machine.uuid, ts=(now - timedelta(minutes=5)).isoformat(),
                  hashrate_hs=hashrate if baseline is None else baseline))
    db.add(MachineStatus(
        machine_uuid=machine.uuid, ts=now.isoformat(), online=True, rejected=0,
        total_hashrate_hs=hashrate,
        profiles_json=json.dumps([{
            "unit": M.unit_name({"name": profile.name}), "active": True,
            "hashrate_hs": hashrate, "rejected": 0,
        }]),
    ))
    db.commit()


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


def _sleeper(clock):
    async def sleep(seconds):
        clock.value += seconds
    return sleep


def _runner(calls, prepared_sha):
    async def run(machine, command, stdin=None, timeout=None):
        calls.append((machine.name, command))
        return {"ok": True, "status": 0,
                "stdout": prepared_sha if "sha256sum" in command else "", "stderr": ""}
    return run


async def _push(machine, local, remote):
    return None


async def _prepared(db, profile):
    blob = _archive()
    await MU.check_software("srbminer", force=True, http=_http(_releases(blob)))
    return MV.prepare(db, profile, downloader=lambda url: blob)


@pytest.fixture(autouse=True)
def _fresh_cache():
    MU.reset()
    yield
    MU.reset()


@pytest.mark.asyncio
async def test_le_deploiement_s_arrete_apres_le_premier_echec(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.pilotage.simulated_for", lambda db, machine: False)
    db = SessionLocal()
    try:
        first = _machine(db, "Rig A")
        second = _machine(db, "Rig B")
        profile = _profile(db, first)
        for machine in (first, second):
            _install(db, profile, machine)
        prepared = await _prepared(db, profile)
        _state(db, first, profile, 10.0, baseline=100.0)  # échec : 10 % du hashrate d'avant
        _state(db, second, profile, 96.0)
        calls: list = []
        clock = Clock()
        report = await UP.deploy(
            db, profile, [first, second], verify_minutes=1, hashrate_min_pct=90,
            runner=_runner(calls, prepared["sha256"]), push=_push,
            sleep=_sleeper(clock), clock=clock, poll_seconds=60,
        )
        assert report["ok"] is False
        assert report["stopped_at"] == "Rig A"
        assert [r["machine"] for r in report["reports"]] == ["Rig A"]
        assert report["remaining"] == ["Rig B"]
        assert report["reports"][0]["action"] == "rolled_back"
        assert not [c for c in calls if c[0] == "Rig B"]
        db.refresh(profile)
        assert profile.version == "3.8.3"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_deux_machines_reussies_dans_l_ordre(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.pilotage.simulated_for", lambda db, machine: False)
    db = SessionLocal()
    try:
        first = _machine(db, "Rig A")
        second = _machine(db, "Rig B")
        profile = _profile(db, first)
        for machine in (first, second):
            _install(db, profile, machine)
            _state(db, machine, profile, 100.0)
        prepared = await _prepared(db, profile)
        calls: list = []
        clock = Clock()
        report = await UP.deploy(
            db, profile, [first, second], verify_minutes=1, hashrate_min_pct=90,
            runner=_runner(calls, prepared["sha256"]), push=_push,
            sleep=_sleeper(clock), clock=clock, poll_seconds=60,
        )
        assert report["ok"] is True
        assert [r["machine"] for r in report["reports"]] == ["Rig A", "Rig B"]
        assert all(r["action"] == "updated" for r in report["reports"])
        restarts = [c for c in calls if "systemctl restart" in c[1]]
        assert len(restarts) == 2
        assert "Rig A" in [c[0] for c in calls]
        assert "Rig B" in [c[0] for c in calls]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_reglages_par_defaut_et_enregistrement(client):
    response = await client.get("/api/miner/updates")
    assert response.status_code == 200
    settings = response.json()["settings"]
    assert settings == {"auto_update": False, "verify_minutes": 10, "hashrate_min_pct": 90}
    saved = await client.put(
        "/api/miner/update/settings",
        json={"auto_update": True, "verify_minutes": 15, "hashrate_min_pct": 95},
    )
    assert saved.status_code == 200
    assert saved.json() == {"auto_update": True, "verify_minutes": 15, "hashrate_min_pct": 95}
    again = await client.get("/api/miner/updates")
    assert again.json()["settings"]["verify_minutes"] == 15
