"""HiveOS : mineur CPU hors flight sheet piloté sans toucher /hive ni rig.conf.

Faux hôte uniquement. Le lanceur vit sous /hive : Fossor ne l'édite pas, ne
désactive pas le flight sheet et n'écrit pas rig.conf ; il installe sa propre
unité dans /etc/systemd/system.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "demowallet000000000000000000000000000010"
PS = (
    f"root 750 1 99.0 3000 /hive/miners/wam/wam-miner --algo wam "
    f"-u {WALLET} -t 2\n"
)
PROC = (
    "PID 750\nEXE /hive/miners/wam/wam-miner\nCWD /hive/miners/wam\n"
    "UNIT cron.service\nPPID 1\n"
    f"CMD /hive/miners/wam/wam-miner --algo wam -u {WALLET} -t 2\n"
)
FILES = (
    "FILE /hive/miners/wam/wam.sh\n"
    "#!/bin/sh\n"
    "/hive/miners/wam/wam-miner --algo wam -t 2\n"
    "EOFILE\n"
)
MINER = {
    "name": "wam-miner", "kind": "cpu", "pid": 750, "user": "root",
    "pool": "stratum+tcp://pool.wamcoin.example:3333", "threads": 2,
    "coin": "WAM", "cmd": "wam-miner --pool …",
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
            return 0, "* * * * * /hive/miners/wam/wam.sh\n", ""
        return 0, "", ""

    return run


@pytest.mark.asyncio
async def test_lanceur_hive_non_modifie_et_unite_fossor_hors_flight_sheet():
    machine = SimpleNamespace(id=3, name="Rig HiveOS", host="192.0.2.13", os_kind="hiveos")
    plan = await A.build_plan(make_runner(), machine, [MINER], include_secrets=True)
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    steps = A.steps_for(item)
    commands = " ".join(
        str(step.get("command") or "") for step in steps + A.rollback_for(item)
    )
    # Aucune écriture dans /hive, jamais rig.conf.
    assert "rig.conf" not in commands
    assert "sed -i" not in commands
    assert "> /hive" not in commands and "tee /hive" not in commands
    neutralize = next(step for step in steps if step["key"] == "neutralize")
    assert "HiveOS laissé intact" in neutralize["label"]
    # Le pilotage passe par une unité Fossor persistante.
    unit = next(step for step in steps if step["key"] == "unit")
    assert "/etc/systemd/system/fossor-miner-wam-miner-adopt.service" in unit["command"]
    assert "systemctl enable --now" in unit["command"]
    assert "systemctl is-enabled" in unit["command"]  # persistance au reboot
    # Le flight sheet n'apparaît nulle part comme cible.
    assert "/hive/flight" not in commands.lower()


@pytest.mark.asyncio
async def test_plan_public_sans_adresse_et_dry_run_sans_ecriture_hive():
    machine = SimpleNamespace(id=3, name="Rig HiveOS", host="192.0.2.13", os_kind="hiveos")
    plan = await A.build_plan(make_runner(), machine, [MINER])
    item = plan["miners"][0]
    assert WALLET not in str(plan)
    result = await A.apply(make_runner(), item, dry_run=True)
    assert result["ok"] is True
    assert result["done"] == []
    assert "unit" in result["planned"]
