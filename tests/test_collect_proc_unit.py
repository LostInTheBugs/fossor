"""Collecte : l'unité systemd du processus décide « externe », pas son chemin.

Cas réel 2026.11.044 : wam-miner (pid 1865722) tourne depuis
``/root/wam/wam-miner``, lancé par ``fossor-miner-wam-miner-adopt.service``,
alors que l'installation du profil pointe
``/opt/fossor/miners/custom/0.0.0/wam-miner``.  ``/api/machines`` le rangeait
dans ``external_miners`` et le device CPU restait ``occupied_by = "external"``.

Le vrai chemin est ``parse_collect_stats`` → ``detect_running_miners`` (une
ligne ``PS_MINERS``), pas ``nvidia-smi`` : le test passe par lui.

Faux hôte, adresse fictive.
"""

from __future__ import annotations

import uuid

from app.devices import is_fossor_process, mark_external_devices, set_external_miners
from app.stats_parser import parse_collect_stats

WALLET = "demowalletWAM000000000000000000000042"
UNIT = "fossor-miner-wam-miner-adopt.service"

PS_MINERS = (
    "USER PID %CPU ELAPSED COMMAND\n"
    "root 1865722 120.0 86400 /root/wam/wam-miner "
    f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 4\n"
)
RAW = (
    "### PS_MINERS\n" + PS_MINERS
    + "### PROC_UNIT\n" + f"1865722 {UNIT}\n"
    + "### UPTIME\n86400.00 1.00\n"
)
RAW_WITHOUT_UNIT = RAW.replace("### PROC_UNIT\n" + f"1865722 {UNIT}\n", "### PROC_UNIT\n")


def cpu_miner(raw: str = RAW) -> dict:
    return parse_collect_stats(raw)["miners"][0]


def test_proc_unit_lu_dans_la_collecte():
    from app.external_miners import parse_proc_units

    assert parse_proc_units(f"1865722 {UNIT}\n") == {1865722: UNIT}


def test_collecte_cpu_sous_unite_fossor_n_est_pas_externe():
    miner = cpu_miner()
    assert miner["pid"] == 1865722
    assert miner["unit"] == UNIT
    assert miner["cmd"].startswith("/root/wam/wam-miner")
    assert WALLET not in miner["cmd"]
    assert is_fossor_process(miner) is True


def test_sans_unite_le_meme_processus_reste_externe():
    miner = cpu_miner(RAW_WITHOUT_UNIT)
    assert miner["unit"] == ""
    assert is_fossor_process(miner) is False


def test_device_cpu_sous_unite_fossor_reste_fossor():
    from app.database import SessionLocal
    from app.models import Device, Machine

    db = SessionLocal()
    try:
        machine = Machine(
            uuid=str(uuid.uuid4()), name="Rig-HiveOS-Unit", host="192.0.2.12",
            ssh_port=22, ssh_user="user", auth_type="fossor_key", enabled=True,
            os_kind="hiveos",
        )
        db.add(machine)
        db.commit()
        db.refresh(machine)
        cpu = Device(
            uuid=str(uuid.uuid4()), machine_id=machine.id, kind="cpu",
            present=True, enabled_for_mining=True, threads=4,
        )
        db.add(cpu)
        db.commit()
        db.refresh(cpu)
        entries = parse_collect_stats(RAW)["miners"]
        mark_external_devices(db, machine, entries)
        set_external_miners(machine, entries, db)
        db.commit()
        db.refresh(machine)
        db.refresh(cpu)
        assert not (machine.external_miners or ""), machine.external_miners
        assert cpu.occupied_by != "external", cpu.occupied_by
    finally:
        db.close()
