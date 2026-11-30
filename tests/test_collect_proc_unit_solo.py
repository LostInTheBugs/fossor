"""Collecte : un nœud solo sous unité Fossor n'est jamais « externe ».

Cas réel 2026.11.045 : korshd tourne dans
``fossor-miner-ksh-adopt.service``, mais la boucle de minage
(``korsh-miner.sh``, ``korsh-cli generatetoaddress``) tourne dans
``fossor-miner-ksh-adopt-mine.service``.  L'entrée solo de
``detect_running_miners`` ne portait aucune unité : ``is_fossor_process``
répondait faux, ``external_miners`` recevait « KSH » et le device CPU restait
``occupied_by = "external"`` alors que le profil « KSH adopté » existe.

Faux hôte, adresse fictive (nœud KSH : préfixe ``S``).
"""

from __future__ import annotations

import uuid

from app.devices import is_fossor_process, mark_external_devices, occupancy, set_external_miners
from app.stats_parser import parse_collect_stats

WALLET = "SdemoKSH000000000000000000000000000000"
NODE_UNIT = "fossor-miner-ksh-adopt.service"
MINE_UNIT = "fossor-miner-ksh-adopt-mine.service"

PS_MINERS = (
    "USER PID %CPU ELAPSED COMMAND\n"
    "root 2448579 92.6 4513 /root/korsh/bin/korshd -datadir=/root/korsh/data -daemon=0\n"
    "root 2451535 0.0 4482 /bin/sh /root/korsh/korsh-miner.sh\n"
    f"root 2880309 0.0 1 /root/korsh/bin/korsh-cli -datadir=/root/korsh/data "
    f"generatetoaddress 1 {WALLET} 200000\n"
)
RAW = (
    "### PS_MINERS\n" + PS_MINERS
    + "### PROC_UNIT\n"
    + f"2448579 {NODE_UNIT}\n"
    + f"2451535 {MINE_UNIT}\n"
    + f"2880309 {MINE_UNIT}\n"
    + "### UPTIME\n86400.00 1.00\n"
)


def solo_entry(raw: str = RAW) -> dict:
    return next(m for m in parse_collect_stats(raw)["miners"] if m["kind"] == "solo")


def test_entree_solo_porte_l_unite_de_la_boucle_de_minage():
    entry = solo_entry()
    assert entry["coin"] == "KSH"
    assert entry["unit"] == MINE_UNIT
    assert is_fossor_process(entry) is True


def test_device_cpu_du_noeud_solo_reste_fossor():
    from app.database import SessionLocal
    from app.models import Device, Machine, MinerProfile

    db = SessionLocal()
    try:
        profile = db.query(MinerProfile).filter_by(name="KSH adopté").first()
        if profile is None:
            profile = MinerProfile(
                uuid=str(uuid.uuid4()),
                name="KSH adopté",
                coin="KSH",
                wallet=WALLET,
                pool="solo",
                software="korsh",
                binary_url="",
                sha256="0" * 64,
                binary_path="/root/korsh/bin/korshd",
                version="",
                cmdline="",
                kind="solo",
                node_binary="/root/korsh/bin/korshd",
                datadir="/root/korsh/data",
                workers=1,
                mining_cmdline="/root/korsh/bin/korsh-cli -datadir=/root/korsh/data "
                f"generatetoaddress 1 {WALLET} 200000",
            )
            db.add(profile)
            db.commit()
            db.refresh(profile)
        machine = Machine(
            uuid=str(uuid.uuid4()),
            name="Rig-KSH-Solo",
            host="192.0.2.33",
            ssh_port=22,
            ssh_user="user",
            auth_type="fossor_key",
            enabled=True,
            os_kind="hiveos",
            default_miner_profile_id=profile.id,
        )
        db.add(machine)
        db.commit()
        db.refresh(machine)
        cpu = Device(
            uuid=str(uuid.uuid4()),
            machine_id=machine.id,
            kind="cpu",
            present=True,
            enabled_for_mining=True,
            threads=4,
        )
        db.add(cpu)
        db.commit()
        db.refresh(cpu)
        entries = parse_collect_stats(RAW)["miners"]
        mark_external_devices(db, machine, entries)
        set_external_miners(machine, entries, db=db)
        db.commit()
        db.refresh(machine)
        db.refresh(cpu)
        assert not (machine.external_miners or ""), machine.external_miners
        assert cpu.occupied_by == "fossor_default", cpu.occupied_by
        assert occupancy(cpu)["occupied_label"] == "Token par défaut (Fossor)"
    finally:
        db.close()
