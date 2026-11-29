"""Adoption : unité fossor-* déjà présente sur l'hôte.

Un essai Fossor antérieur laisse une unité ``fossor-miner-*`` dans
``/etc/systemd/system``.  Le plan ne doit plus bloquer en silence : si l'unité
est absente, aucune raison de bloquer ; si elle porte le même ExecStart et le
même compte, elle est reprise à l'identique ; si elle diffère, le refus dit ce
qui diffère et comment la reprendre.

Aucune machine réelle : faux hôte, adresse fictive.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "TfossorTestAddressAAAAAAAAAAAAAAAAAA"  # fictive, jamais une adresse de prod
UNIT_NAME = "fossor-miner-wam-miner.service"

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

CRON_ROOT = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1\n"

START_SH = (
    "FILE /root/wam/wam-start.sh\n"
    "#!/bin/sh\n"
    "screen -dmS wam /root/wam/wam-miner -o stratum+tcp://pool.example:3333 "
    f"-u {WALLET} -t 2\n"
    "EOFILE\n"
)

MINERS = [
    {
        "name": "wam-miner", "kind": "cpu", "pid": 699, "user": "root",
        "pool": "stratum+tcp://pool.example:3333", "coin": "WAM", "threads": 2,
        "cmd": "wam-miner --pool …",
    },
]


def make_runner(units: str = "", unit_body: str = ""):
    async def run(command: str):
        if command.startswith("ps -eo user"):
            return 0, PS, ""
        if command.startswith("screen -ls"):
            return 0, "", ""
        if "list-unit-files" in command:
            return 0, units, ""
        if "UNITFILE " in command:
            return 0, unit_body, ""
        if "readlink /proc/" in command:
            return 0, PROC, ""
        if "crontab -l" in command:
            if "root" in command:
                return 0, CRON_ROOT + "__CRON_OK__\n", ""
            return 0, "__CRON_EMPTY__\n", ""
        if "grep -rls" in command:
            return 0, "", ""
        if "FILE " in command:
            return 0, START_SH, ""
        return 0, "", ""

    machine = SimpleNamespace(id=3, name="Rig", host="192.0.2.11", os_kind="hiveos")
    return run, machine


async def plan(units: str = "", unit_body: str = ""):
    run, machine = make_runner(units, unit_body)
    return await A.build_plan(run, machine, MINERS, include_secrets=True)


def named(plan_result, name: str):
    return next(item for item in plan_result["miners"] if item["process"]["name"] == name)


def probe(unit_name: str, body: str, state: str = "enabled", active: str = "active") -> str:
    return f"UNITFILE {unit_name}\n{state}\n{active}\n{body}EOFILE\n"


def test_parse_unit_files_etat_et_contenu():
    parsed = A.parse_unit_files(probe(UNIT_NAME, "[Service]\nExecStart=/bin/true\n"))
    assert parsed[UNIT_NAME]["state"] == "enabled"
    assert parsed[UNIT_NAME]["active"] == "active"
    assert parsed[UNIT_NAME]["body"] == "[Service]\nExecStart=/bin/true"


@pytest.mark.asyncio
async def test_unite_absente_ne_bloque_pas():
    result = await plan()
    wam = named(result, "wam-miner")
    assert wam["existing_unit"] is None
    assert wam["adoptable"] is True
    assert wam["blocked_reason"] == ""


@pytest.mark.asyncio
async def test_unite_identique_reprise_au_lieu_du_refus():
    first = await plan()
    proposed = named(first, "wam-miner")["_unit"]
    result = await plan(
        units=proposed["name"] + " enabled enabled\n",
        unit_body=probe(proposed["name"], proposed["content"]),
    )
    wam = named(result, "wam-miner")
    assert wam["existing_unit"]["resumable"] is True
    assert wam["existing_unit"]["state"] == "enabled"
    assert wam["existing_unit"]["active"] == "active"
    assert wam["existing_unit"]["exec_start"] == proposed["exec_start"]
    assert wam["adoptable"] is True
    assert "reprise à l'identique" in " ".join(wam["warnings"])
    step = next(s for s in A.steps_for(wam) if s["key"] == "unit")
    assert "reprise de l'unité existante" in step["label"]


@pytest.mark.asyncio
async def test_unite_differente_refus_explicite_avec_reprise_proposee():
    first = await plan()
    proposed = named(first, "wam-miner")["_unit"]
    body = proposed["content"].replace(
        proposed["exec_start"], "/usr/local/bin/autre-mineur --pool stratum+tcp://pool.example:3333"
    )
    result = await plan(
        units=proposed["name"] + " enabled enabled\n",
        unit_body=probe(proposed["name"], body),
    )
    wam = named(result, "wam-miner")
    assert wam["existing_unit"]["resumable"] is False
    assert wam["adoptable"] is False
    assert "diffère de l'unité proposée" in wam["blocked_reason"]
    assert "reprendre depuis l'écran Unités" in wam["blocked_reason"]
