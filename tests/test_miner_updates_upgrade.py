"""Mise à jour d'un profil sur une machine : vérification et retour arrière (point 3).

Runner SSH et push simulés, état collecté écrit en base : aucune machine, aucun
réseau.  L'ancienne version ne doit jamais être supprimée.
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
from app import miners as M
from app.database import SessionLocal
from app.models import Machine, MachineStatus, Metric, MinerProfile, MinerUpdateRun

WALLET = "demowallet000000000000000000000000000000"
BINARY = b"#!/bin/sh\necho srbminer\n"
MEMBER = "SRBMiner-Multi-3-8-4/srbminer_compute"
UNIT = "fossor-miner-rig-srb.service"


def _archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(MEMBER)
        info.size = len(BINARY)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(BINARY))
    return buffer.getvalue()


def _releases(blob: bytes) -> str:
    digest = hashlib.md5(blob).hexdigest()
    return json.dumps([{
        "tag_name": "3.8.4", "draft": False, "prerelease": False,
        "body": f"Archive MD5 hashes:\nSRBMiner-Multi-3-8-4-Linux.tar.gz: {digest}\n",
        "assets": [{"name": "SRBMiner-Multi-3-8-4-Linux.tar.gz",
                    "browser_download_url": "https://example.invalid/a.tar.gz"}],
    }])


def _http(payload: str):
    def getter(url, headers=None, timeout=15):
        return 200, {"ETag": '"x"', "X-RateLimit-Remaining": "50"}, payload
    return getter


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


def _machine(db, os_kind: str = "ubuntu") -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()), name="Rig SRB", host="192.0.2.103", ssh_port=22,
        ssh_user="fossor", auth_type="fossor_key", os_kind=os_kind, enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


def _seed(db, machine, profile, hashrates, active=True):
    for index, value in enumerate(hashrates):
        ts = f"2026-11-30T10:00:{index:02d}+00:00"
        db.add(Metric(machine_uuid=machine.uuid, ts=ts, hashrate_hs=value))
    db.add(MachineStatus(
        machine_uuid=machine.uuid, ts="2026-11-30T10:10:00+00:00", online=True,
        rejected=0, total_hashrate_hs=hashrates[-1] if hashrates else None,
        profiles_json=json.dumps([{
            "unit": M.unit_name({"name": profile.name}), "active": active,
            "hashrate_hs": hashrates[-1] if hashrates else None, "rejected": 0,
        }]),
    ))
    db.commit()


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


def _sleeper(db, machine, profile, samples, clock):
    state = {"index": 0}
    async def sleep(seconds):
        clock.value += seconds
        index = min(state["index"], len(samples) - 1)
        sample = samples[index]
        state["index"] += 1
        status = db.query(MachineStatus).filter(MachineStatus.machine_uuid == machine.uuid).one()
        status.ts = f"2026-11-30T10:{20 + index:02d}:00+00:00"
        status.profiles_json = json.dumps([{
            "unit": M.unit_name({"name": profile.name}),
            "active": sample["active"], "hashrate_hs": sample["hashrate_hs"],
            "rejected": sample.get("rejected", 0),
        }])
        db.commit()
    return sleep


def _runner(calls, prepared_sha=None):
    async def run(machine, command, stdin=None, timeout=None):
        calls.append(command)
        stdout = prepared_sha if "sha256sum" in command and prepared_sha else ""
        return {"ok": True, "status": 0, "stdout": stdout, "stderr": ""}
    return run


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
async def test_succes_installe_a_cote_bascule_et_conserve_l_ancienne_version(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine = _machine(db)
        profile = _profile(db, machine)
        prepared = await _prepared(db, profile)
        _seed(db, machine, profile, [100.0, 100.0, 100.0])
        calls: list[str] = []
        clock = Clock()
        sleep = _sleeper(db, machine, profile, [{"active": True, "hashrate_hs": 96.0}] * 10, clock)
        report = await UP.apply(
            db, profile, machine, verify_minutes=10, hashrate_min_pct=90,
            runner=_runner(calls, prepared["sha256"]),
            push=lambda m, local, remote: _noop(),
            sleep=sleep, clock=clock, poll_seconds=60,
        )
        assert report["action"] == "updated"
        assert report["baseline_hashrate"] == 100.0
        assert report["verified"]["ok"] is True
        assert report["verified"]["hashrate_hs"] == 96.0
        db.refresh(profile)
        assert profile.version == "3.8.4"
        assert profile.binary_path == "srbminer_compute"
        assert "/opt/fossor/miners/srbminer/3.8.4/" in profile.cmdline
        # le binaire extrait est posé sous le nom du profil, dans le dossier de version
        assert any(
            "3.8.4/SRBMiner-Multi-3-8-4/srbminer_compute" in c
            and "/opt/fossor/miners/srbminer/3.8.4/srbminer_compute" in c
            and "install -m 0755" in c
            for c in calls
        )
        assert any("restart fossor-miner-rig-srb.service" in c for c in calls)
        assert any("3.8.4" in c and "install -d" in c for c in calls)
        assert not any("rm -rf /opt/fossor/miners/srbminer/3.8.3" in c for c in calls)
        row = db.query(MinerUpdateRun).one()
        assert row.status == "ok"
        assert row.from_version == "3.8.3" and row.to_version == "3.8.4"
    finally:
        db.close()


async def _noop():
    return None


@pytest.mark.asyncio
async def test_hashrate_insuffisant_retour_automatique(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine = _machine(db)
        profile = _profile(db, machine)
        prepared = await _prepared(db, profile)
        _seed(db, machine, profile, [100.0, 100.0, 100.0])
        calls: list[str] = []
        clock = Clock()
        sleep = _sleeper(db, machine, profile, [{"active": True, "hashrate_hs": 40.0}] * 12, clock)
        report = await UP.apply(
            db, profile, machine, verify_minutes=10, hashrate_min_pct=90,
            runner=_runner(calls, prepared["sha256"]),
            push=lambda m, local, remote: _noop(),
            sleep=sleep, clock=clock, poll_seconds=60,
        )
        assert report["action"] == "rolled_back"
        assert report["applied"] is False
        assert "hashrate" in report["failure"]["reason"]
        db.refresh(profile)
        assert profile.version == "3.8.3"
        assert "/opt/fossor/miners/srbminer/3.8.3/" in profile.cmdline
        restarts = [c for c in calls if "systemctl restart" in c]
        assert len(restarts) == 2
        assert any("s|/opt/fossor/miners/srbminer/3.8.4|/opt/fossor/miners/srbminer/3.8.3|g" in c for c in calls)
        row = db.query(MinerUpdateRun).one()
        assert row.status == "rolled_back"
        assert row.from_version == "3.8.3" and row.to_version == "3.8.4"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_unite_inactive_echoue_sans_attendre_la_fin(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine = _machine(db)
        profile = _profile(db, machine)
        prepared = await _prepared(db, profile)
        _seed(db, machine, profile, [100.0, 100.0])
        calls: list[str] = []
        clock = Clock()
        sleep = _sleeper(db, machine, profile, [{"active": False, "hashrate_hs": 0.0}], clock)
        report = await UP.apply(
            db, profile, machine, verify_minutes=30, hashrate_min_pct=90,
            runner=_runner(calls, prepared["sha256"]),
            push=lambda m, local, remote: _noop(),
            sleep=sleep, clock=clock, poll_seconds=60,
        )
        assert report["action"] == "rolled_back"
        assert report["failure"]["samples"] == 1
        assert "inactive" in report["failure"]["reason"]
        db.refresh(profile)
        assert profile.version == "3.8.3"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_maj_refusee_si_rien_n_est_prepare(tmp_path, monkeypatch):
    monkeypatch.setenv("FOSSOR_DATA_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        machine = _machine(db)
        profile = _profile(db, machine)
        with pytest.raises(UP.UpgradeError, match="aucune version préparée"):
            await UP.apply(db, profile, machine, runner=_runner([]), push=lambda m, l, r: _noop())
    finally:
        db.close()
