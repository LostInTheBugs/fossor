"""Plan d'adoption : aucune adresse complète, parcours récursif du JSON.

Constat prod 2026.11.043 : ``GET /api/machines/3/adoption-plan`` renvoyait
l'adresse WAM complète dans ``existing_unit.exec_start``.  Le test parcourt
toutes les chaînes de la réponse, à toute profondeur.

Faux hôte uniquement, adresse factice « demowallet… ».
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "demowalletWAM000000000000000000000001"

PS = (
    "root 699 1 180.0 6000 /root/wam/wam-miner "
    f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
PROC = (
    "SUDO ok\nPID 699\nEXE /root/wam/wam-miner\nCWD /root/wam\n"
    "UNIT cron.service\nPPID 1\n"
    f"CMD /root/wam/wam-miner -o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
START_SH = (
    "#!/bin/sh\nscreen -dmS wam /root/wam/wam-miner -o stratum+tcp://pool.example:3333 "
    f"-u {WALLET} -t 2\n"
)
CRONTAB_ROOT = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1\n"
MINER = {
    "name": "wam-miner", "kind": "cpu", "pid": 699, "user": "root",
    "pool": "stratum+tcp://pool.example:3333", "coin": "WAM", "threads": 2,
}


def make_runner(unit_name: str = "", unit_body: str = ""):
    async def run(command: str):
        if command.startswith("ps -eo user"):
            return 0, PS, ""
        if command.startswith("screen -ls"):
            return 0, "", ""
        if "list-unit-files" in command:
            return 0, (unit_name + " enabled enabled\n") if unit_name else "", ""
        if "UNITFILE " in command:
            return 0, unit_body, ""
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
        return 0, "", ""

    return run


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


@pytest.mark.asyncio
async def test_aucun_champ_du_plan_public_ne_contient_l_adresse():
    machine = SimpleNamespace(id=3, name="Rig", host="192.0.2.11", os_kind="hiveos")
    first = await A.build_plan(make_runner(), machine, [MINER], include_secrets=True)
    proposed = first["miners"][0]["_unit"]
    # Unité existante d'un essai antérieur : ExecStart porte l'adresse en clair.
    body = proposed["content"].replace(
        proposed["exec_start"], proposed["exec_start"].replace(WALLET, WALLET)
    )
    probe = (
        f"UNITFILE {proposed['name']}\nenabled\nactive\n{body}EOFILE\n"
    )
    public = await A.build_plan(
        make_runner(proposed["name"], probe), machine, [MINER]
    )
    payload = json.dumps(public, ensure_ascii=False)
    assert WALLET not in payload
    leaked = [text for text in strings(public) if WALLET in text]
    assert leaked == []
    assert public["miners"][0]["existing_unit"]["exec_start"]
    assert "…" in public["miners"][0]["existing_unit"]["exec_start"]
