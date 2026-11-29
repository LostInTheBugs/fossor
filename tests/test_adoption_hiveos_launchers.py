"""Adoption HiveOS : mineur lancé depuis un screen, autostart crontab.root.

Le rig .119 lance WAM par ``screen -dmS wam`` depuis ``wam-start.sh``, lui-même
appelé par ``/hive/etc/crontab.root``.  Le plan doit le prouver (STY du
processus, session dans ``screen -ls``, ligne d'autostart) au lieu de répondre
« aucun lanceur identifié », et montrer ce qu'il arrêtera puis comment revenir.

Aucune machine réelle : faux hôte, adresse fictive (192.0.2.x).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app import adoption as A

WALLET = "TfossorTestAddressAAAAAAAAAAAAAAAAAA"
BOOT = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1"

PS = (
    "root 697 1 0.0 86400 SCREEN -dmS wam bash -c exec /root/wam/wam-miner -t 2\n"
    f"root 699 697 180.0 86000 /root/wam/wam-miner -o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
)
PROC = (
    "SUDO ok\nPID 699\nEXE /root/wam/wam-miner\nCWD /root/wam\nUNIT cron.service\n"
    "PPID 697\n"
    f"CMD /root/wam/wam-miner -o stratum+tcp://pool.example:3333 -u {WALLET} -t 2\n"
    "STY 697.wam\n"
)
SCREENS = (
    "There are screens on:\n"
    "\t697.wam\t(11/14/2026 01:08:01 PM)\t(Detached)\n"
    "\t4992.korsh-miner\t(11/14/2026 01:09:09 PM)\t(Detached)\n"
    "2 Sockets in /run/screen/S-root.\n"
)
START_SH = (
    "FILE /root/wam/wam-start.sh\n"
    "#!/bin/bash\n"
    "[ -f /root/wam/campaign-stop ] && exit 0\n"
    "pgrep -x wam-miner >/dev/null && exit 0\n"
    "screen -dmS wam bash -c \"exec /root/wam/wam-miner -o stratum+tcp://pool.example:3333 "
    f"-u {WALLET} -t 2 >> /root/wam/miner.log 2>&1\"\n"
    "EOFILE\n"
)
HIVE_CRON = (
    "FILE /hive/etc/crontab.root\n"
    "# ROOT CRON\n"
    "* * * * * /root/wam/wam-cron.sh >/dev/null 2>&1\n"
    f"{BOOT}\n"
    "EOFILE\n"
)

MINERS = [{
    "name": "wam-miner", "kind": "cpu", "pid": 699, "user": "root",
    "pool": "stratum+tcp://pool.example:3333", "coin": "WAM", "threads": 2,
    "cmd": "wam-miner --pool …",
}]


def test_parse_screens_donne_la_session_pas_detached():
    assert A.parse_screens(SCREENS) == ["697.wam", "4992.korsh-miner"]
    assert A.session_name("697.wam") == "wam"
    assert A.session_name("korsh-miner") == "korsh-miner"


def test_launcher_screen_prouve_par_sty_et_session():
    tree = A.parse_ps_tree(PS)
    launcher = A.launcher_of(
        "/root/wam/wam-miner -o stratum+tcp://pool.example:3333 -t 2",
        account="root", crontabs={}, crontabs_ok={"root": True},
        screens=A.parse_screens(SCREENS), units=[], hints=["WAM"],
        proc={"pid": "699", "exe": "/root/wam/wam-miner", "sty": "697.wam"}, tree=tree,
    )
    assert launcher["mode"] == "screen"
    assert launcher["verified"] is True
    assert launcher["screen"] == "wam" and launcher["screens"] == ["wam"]
    assert "STY=697.wam" in launcher["reason"]


def test_autostart_hiveos_reconnu_comme_lanceur_verifie():
    launcher = A.launcher_of(
        "/root/korsh/bin/korshd -datadir=/root/korsh/data -daemon",
        account="root", crontabs={}, crontabs_ok={"root": True}, screens=[], units=[],
        proc={"pid": "4063", "exe": "/root/korsh/bin/korshd"}, tree=[],
        autostart={"/hive/etc/crontab.root": "*/5 * * * * /root/korsh/korsh-cron.sh\n"},
        scripts={"/root/korsh/korsh-cron.sh": "#!/bin/bash\n/root/korsh/bin/korshd -datadir=/root/korsh/data -daemon\n"},
    )
    assert launcher["mode"] == "cron"
    assert launcher["verified"] is True
    assert launcher["cron_file"] == "/hive/etc/crontab.root"
    assert launcher["script"] == "/root/korsh/korsh-cron.sh"
    assert "autostart HiveOS" in launcher["reason"]


def make_runner():
    async def run(command: str):
        if command.startswith("ps -eo user"):
            return 0, PS, ""
        if command.startswith("screen -ls"):
            return 0, SCREENS, ""
        if "list-unit-files" in command:
            return 0, "", ""
        if "UNITFILE " in command:
            return 0, "", ""
        if "readlink /proc/" in command:
            return 0, PROC, ""
        if "crontab -l" in command:
            return 0, "__CRON_EMPTY__\n", ""
        if "grep -rls" in command:
            return 0, "", ""
        if "FILE /hive/etc/crontab.root" in command:
            return 0, HIVE_CRON, ""
        if "FILE " in command:
            return 0, START_SH, ""
        return 0, "", ""

    machine = SimpleNamespace(id=3, name="Rig", host="192.0.2.12", os_kind="hiveos")
    return run, machine


@pytest.mark.asyncio
async def test_wam_dans_un_screen_est_adoptable_et_arretable():
    run, machine = make_runner()
    result = await A.build_plan(run, machine, MINERS, include_secrets=True)
    wam = result["miners"][0]
    assert wam["adoptable"] is True, wam["blocked_reason"]
    assert wam["launcher"]["mode"] == "screen"
    assert wam["launcher"]["verified"] is True
    assert wam["launcher"]["screen"] == "wam"
    assert wam["existing_unit"] is None
    neutralize = next(s for s in A.steps_for(wam) if s["key"] == "neutralize")
    assert "screen -S wam -X quit" in neutralize["command"]
    assert "cp -p /hive/etc/crontab.root /var/backups/fossor/crontab.root-" in neutralize["command"]
    assert "sed -i" in neutralize["command"]
    rollback = A.rollback_for(wam)
    assert any("screen -dmS wam" in s["command"] for s in rollback)
    run2, machine2 = make_runner()
    public = await A.build_plan(run2, machine2, MINERS)
    assert WALLET not in json.dumps(public, ensure_ascii=False)
    assert public["miners"][0]["adoptable"] is True
