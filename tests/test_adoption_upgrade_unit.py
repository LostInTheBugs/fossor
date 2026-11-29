"""Adoption : unité déjà adoptée par Fossor → mise à niveau, jamais refus.

Constat prod 2026.11.044 : fossor-miner-wam-miner-adopt.service a été écrite
par Fossor à l'adoption 043 ; elle lance encore /root/wam/wam-miner alors que
l'installation du profil pointe /opt/fossor/miners/custom/0.0.0/wam-miner.
Le plan la refusait « diffère de l'unité proposée ».  Une unité que Fossor a
adoptée et qui lance le processus en cours est déjà adoptée : il reste à la
mettre à niveau (réécriture, redémarrage, vérification).

Faux hôte, adresse fictive.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "TfossorTestAddressBBBBBBBBBBBBBBBBBB"
PS = (
    "root 699 1 180.0 6000 /root/wam/wam-miner "
    f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
CRON_ROOT = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1\n"
START_SH = (
    "FILE /root/wam/wam-start.sh\n#!/bin/sh\nscreen -dmS wam /root/wam/wam-miner "
    f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\nEOFILE\n"
)
MINERS = [
    {"name": "wam-miner", "kind": "cpu", "pid": 699, "user": "root",
     "pool": "stratum+tcp://pool.example:3333", "coin": "WAM", "threads": 2,
     "cmd": "wam-miner --pool …"},
]


def make_runner(units: str = "", unit_body: str = "", pid_unit: str = "cron.service"):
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
            proc = (
                "SUDO ok\nPID 699\nEXE /root/wam/wam-miner\nCWD /root/wam\n"
                f"UNIT {pid_unit}\nPPID 1\nCMD /root/wam/wam-miner "
                f"-o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
            )
            return 0, proc, ""
        if "crontab -l" in command:
            return 0, CRON_ROOT + "__CRON_OK__\n" if "root" in command else "__CRON_EMPTY__\n", ""
        if "grep -rls" in command:
            return 0, "", ""
        if "FILE " in command:
            return 0, START_SH, ""
        return 0, "", ""

    machine = SimpleNamespace(id=3, name="Rig", host="192.0.2.11", os_kind="hiveos")
    return run, machine


async def plan(units: str = "", unit_body: str = "", pid_unit: str = "cron.service"):
    run, machine = make_runner(units, unit_body, pid_unit)
    return await A.build_plan(run, machine, MINERS, include_secrets=True)


def named(result, name: str):
    return next(item for item in result["miners"] if item["process"]["name"] == name)


def probe(unit_name: str, body: str) -> str:
    return f"UNITFILE {unit_name}\nenabled\nactive\n{body}EOFILE\n"


@pytest.mark.asyncio
async def test_unite_adoptee_par_fossor_passe_en_mise_a_niveau():
    first = await plan()
    proposed = named(first, "wam-miner")["_unit"]
    original = (
        "/root/wam/wam-miner -o stratum+tcp://pool.example:3333 "
        f"-u {WALLET} -t 2"
    )
    body = proposed["content"].replace(proposed["exec_start"], original)
    assert "/root/wam/wam-miner" in body
    result = await plan(
        units=proposed["name"] + " enabled enabled\n",
        unit_body=probe(proposed["name"], body),
        pid_unit=proposed["name"],
    )
    wam = named(result, "wam-miner")
    existing = wam["existing_unit"]
    assert existing["already_adopted"] is True
    assert existing["upgrade"]["to"].startswith("/opt/fossor/miners/")
    assert wam["adoptable"] is True, wam["blocked_reason"]
    assert wam["blocked_reason"] == ""
    assert "déjà adoptée" in " ".join(wam["warnings"])
    step = next(s for s in A.steps_for(wam) if s["key"] == "unit")
    assert "mise à niveau" in step["label"]
    assert "systemctl restart" in step["command"]


@pytest.mark.asyncio
async def test_unite_identique_est_nommee_deja_adoptee_sans_action():
    first = await plan()
    proposed = named(first, "wam-miner")["_unit"]
    result = await plan(
        units=proposed["name"] + " enabled enabled\n",
        unit_body=probe(proposed["name"], proposed["content"]),
        pid_unit=proposed["name"],
    )
    wam = named(result, "wam-miner")
    existing = wam["existing_unit"]
    assert existing["already_adopted"] is True
    assert existing["resumable"] is True
    assert "upgrade" not in existing
    assert wam["adoptable"] is False
    assert "déjà adoptée par Fossor" in wam["blocked_reason"]

