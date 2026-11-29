"""Mineur CPU de pool : profil réel, unité, installation, device « Mineur Fossor ».

Aucune machine réelle : faux hôte, sorties écrites à la main, marqueurs
« demowallet… » pour l'adresse (jamais une adresse réelle).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app import adoption as A
from app import miner_remote as R
from app import miners as M
from app.database import SessionLocal
from app.miner_warnings import default_token_warnings
from app.models import Coin, Device, Machine, MinerProfile, ProfileInstallation
from app.routers.miners import profile_to_dict

WALLET = "demowallet000000000000000000000000000001"
PID = 699
POOL = "stratum+tcp://pool.wamcoin.example:3333"

PS = (
    f"root {PID} 1 95.0 3000 /root/wam/wam-miner --algo wam --pool {POOL} "
    f"-u {WALLET} -p hunter2 -t 2\n"
)
PROC = (
    f"PID {PID}\n"
    "EXE /root/wam/wam-miner\n"
    "CWD /root/wam\n"
    "UNIT cron.service\n"
    "PPID 1\n"
    f"CMD /root/wam/wam-miner --algo wam --pool {POOL} -u {WALLET} -p hunter2 -t 2\n"
)
FILES = (
    "FILE /root/wam/wam-cron.sh\n"
    "#!/bin/sh\n"
    "pgrep -f wam-miner >/dev/null || /root/wam/wam-miner --algo wam -t 2\n"
    "EOFILE\n"
)
MINER = {
    "name": "wam-miner",
    "kind": "cpu",
    "pid": PID,
    "user": "root",
    "pool": POOL,
    "threads": 2,
    "coin": "WAM",
    "cmd": "wam-miner --pool …",
}


def make_runner():
    async def run(command: str):
        if command.startswith("ps -eo user"):
            return 0, PS, ""
        if command.startswith("screen -ls"):
            return 0, "", ""
        if "list-unit-files" in command:
            return 0, "", ""
        if "readlink /proc/" in command:
            return 0, PROC, ""
        if "grep -rls" in command:
            return 0, "", ""
        if "sudo -n cat" in command or "FILE " in command:
            return 0, FILES, ""
        if "crontab -l" in command:
            return 0, "* * * * * /root/wam/wam-cron.sh\n", ""
        return 0, "", ""

    return run


async def _plan():
    machine = SimpleNamespace(id=3, name="Rig HiveOS", host="192.0.2.13", os_kind="hiveos")
    return await A.build_plan(make_runner(), machine, [MINER], include_secrets=True)


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _machine(db) -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()),
        name="Rig CPU",
        host="192.0.2.50",
        ssh_port=22,
        ssh_user="fossor",
        auth_type="fossor_key",
        enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


def _cpu(db, machine: Machine, token_id: int) -> Device:
    device = Device(
        uuid=str(uuid.uuid4()),
        machine_id=machine.id,
        kind="cpu",
        vendor="AMD",
        model="Ryzen 5 3600",
        present=True,
        enabled_for_mining=True,
        threads=12,
        default_token_id=token_id,
        occupied_external=True,
        occupied_by="external",
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


@pytest.mark.asyncio
async def test_plan_wam_cpu_profil_pool_adoptable():
    plan = await _plan()
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    assert item["profile"]["kind"] == "pool"
    assert item["profile"]["software"] == "custom"
    assert item["profile"]["coin"] == "WAM"
    assert item["profile"]["pool"] == POOL
    assert item["profile"]["threads"] == 2
    assert item["unit"]["name"] == "fossor-miner-wam-miner-adopt.service"
    # Le mot de passe et l'adresse ne sortent jamais du plan public.
    assert "hunter2" not in json.dumps(plan["miners"][0]["args_masked"])
    assert WALLET not in json.dumps(plan["miners"][0]["args_masked"])


@pytest.mark.asyncio
async def test_adoption_persiste_profil_installation_et_device(db):
    plan = await _plan()
    item = plan["miners"][0]
    machine = _machine(db)
    coin = Coin(ticker="WAM", name="WAM", kind="cpu")
    db.add(coin)
    db.commit()
    db.refresh(coin)
    device = _cpu(db, machine, coin.id)
    db.refresh(machine)

    outputs = {"binary": "f" * 64 + "  /opt/fossor/miners/custom/0.0.0/wam-miner\n"}
    profile = A.persist_profile(db, machine, item, outputs=outputs)
    assert profile is not None
    db.refresh(device)
    assert device.occupied_by == "fossor_default"
    assert device.occupied_external is False
    assert device.enabled_for_mining is True  # jamais touché

    row = db.query(ProfileInstallation).filter_by(profile_id=profile.id).one()
    assert row.machine_id == machine.id and row.sha256 == "f" * 64
    assert row.path == "/opt/fossor/miners/custom/0.0.0/wam-miner"
    assert profile.kind == "pool" and profile.coin == "WAM"
    assert profile.wallet == WALLET  # stocké pour miner, jamais servi

    served = profile_to_dict(profile)
    assert served["kind"] == "pool"

    # L'avertissement « token par défaut sans profil » disparaît.
    assert default_token_warnings(db, [machine.id]) == {}

    # Démarrage et arrêt visent exactement l'unité adoptée.
    assert M.unit_name({"name": profile.name}) == item["unit"]["name"] == item["unit"]["name"]
    argv = M.render_argv(served, M.build_values(served, worker="rig-cpu", gpus=[], threads=2))
    assert argv[0] == "/opt/fossor/miners/custom/0.0.0/wam-miner"
    assert "-t" in argv
    start = R.start_plan_systemd({**served, "_unit": "[Service]\n"}, M.unit_name(served), "fossor")
    stop = R.stop_plan_systemd(M.unit_name(served), "fossor")
    assert any(item["unit"]["name"] in step.command() for step in start)
    assert any(item["unit"]["name"] in step.command() for step in stop)


def test_hashrate_lu_dans_le_journal_de_l_unite():
    assert R.parse_hashrate_text("accepted: 4/4, 2.4 kH/s") == 2400.0
    assert R.parse_hashrate_text("0 H/s") is None
    titles = [step.title for step in R.status_plan({"name": "wam-miner adopté"}, "u.service", "fossor")]
    assert any(title.startswith("journal du service") for title in titles)
