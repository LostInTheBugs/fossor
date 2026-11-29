"""Unité adoptée : binaire installé par Fossor et rattachement au profil.

Constat prod 2026.11.043 : l'unité ``fossor-miner-wam-miner-adopt.service``
lançait ``/root/wam/wam-miner`` alors que l'installation du profil pointe vers
``/opt/fossor/miners/custom/0.0.0/wam-miner``.  Le collecteur ne reconnaît que
les chemins Fossor (``/opt/fossor/miners``, journal, run, ``fossor-miner-*``) :
le processus restait « mineur externe » et le device CPU « hors Fossor ».

Faux hôte uniquement, adresse factice « demowallet… ».
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "demowalletWAM000000000000000000000001"
INSTALLED = "/opt/fossor/miners/custom/0.0.0/wam-miner"

PS = (
    "root 699 1 180.0 6000 /root/wam/wam-miner "
    f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
PROC = (
    "SUDO ok\n"
    "PID 699\n"
    "EXE /root/wam/wam-miner\n"
    "CWD /root/wam\n"
    "UNIT cron.service\n"
    "PPID 1\n"
    f"CMD /root/wam/wam-miner -o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
CRONTAB_ROOT = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1\n"
START_SH = (
    "#!/bin/sh\n"
    "screen -dmS wam /root/wam/wam-miner -o stratum+tcp://pool.example:3333 "
    f"-u {WALLET} -t 2\n"
)
LS = (
    "LS /root/wam\n"
    "total 8\n"
    "-rwxr-xr-x 1 root root 900 Jan  1 00:00 wam-miner\n"
    "LSEND\n"
)

MINER = {
    "name": "wam-miner", "kind": "cpu", "pid": 699, "user": "root",
    "pool": "stratum+tcp://pool.example:3333", "coin": "WAM", "threads": 2,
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
        if "crontab -l" in command:
            return 0, "__CRON_EMPTY__\n", ""
        if "grep -rls" in command:
            return 0, "", ""
        if "FILE /hive/etc/crontab.root" in command:
            return 0, f"FILE /hive/etc/crontab.root\n{CRONTAB_ROOT}EOFILE\n", ""
        if "FILE /root/wam/wam-start.sh" in command:
            return 0, f"FILE /root/wam/wam-start.sh\n{START_SH}EOFILE\n", ""
        if "ls -l " in command:
            return 0, LS, ""
        return 0, "", ""

    return run


@pytest.mark.asyncio
async def test_unite_adoptee_lance_le_binaire_installe_par_fossor():
    machine = SimpleNamespace(id=3, name="Rig", host="192.0.2.11", os_kind="hiveos")
    plan = await A.build_plan(make_runner(), machine, [MINER], include_secrets=True)
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    assert item["_unit"]["exec_start"].startswith(INSTALLED + " "), item["_unit"]["exec_start"]
    assert "/root/wam/wam-miner" not in item["_unit"]["exec_start"]
    # L'installation enregistrée par persist_profile atteste exactement le
    # binaire que l'unité lance (comme les profils GPU sous /opt/fossor/miners).
    payload = A.adopted_profile_payload(item)
    assert payload["cmdline"].startswith(INSTALLED + " ")
    assert payload["binary_path"] == "wam-miner"


def test_unite_fossor_sur_hiveos_n_est_jamais_un_mineur_externe():
    from app.database import SessionLocal
    from app.devices import mark_external_devices
    from app.models import Device, Machine

    db = SessionLocal()
    try:
        machine = Machine(
            uuid=str(uuid.uuid4()), name="Rig-HiveOS", host="192.0.2.11",
            ssh_port=22, ssh_user="user", auth_type="fossor_key", enabled=True,
            os_kind="hiveos",
        )
        db.add(machine)
        db.commit()
        db.refresh(machine)
        cpu = Device(
            uuid=str(uuid.uuid4()), machine_id=machine.id, kind="cpu", present=True,
            enabled_for_mining=True, threads=4,
        )
        db.add(cpu)
        db.commit()
        db.refresh(cpu)
        mark_external_devices(db, machine, [
            {"name": "wam-miner", "kind": "cpu", "pid": 699,
             "cmd": f"{INSTALLED} -o stratum+tcp://pool.example:3333 -u {WALLET} -t 2"},
        ])
        db.commit()
        db.refresh(cpu)
        assert cpu.occupied_external is False
        assert cpu.occupied_by == "fossor_default"
    finally:
        db.close()
