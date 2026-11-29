"""Nœud Korsh : adresse dans ``mining-address.txt`` et CLI derrière ``$CLI``.

Constat prod 2026.11.043 : ``korsh-cron.sh`` lance ``korsh-miner.sh``, qui mine
avec ``$CLI generatetoaddress 1 "$ADDR"`` et lit ``$ADDR`` dans
``/root/korsh/mining-address.txt``.  Le plan ne lisait ni ce fichier ni la
variable : « wallet.dat introuvable », ``external_mining_address=false`` et
aucune unité de minage.

Faux hôte uniquement, adresse factice « demowallet… ».
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import adoption as A

ADDRESS = "demowalletKSH00000000000000000000000002"

PS = "root 4063 1 95.0 3000 /root/korsh/bin/korshd -datadir=/root/korsh/data -daemon\n"
PROC = (
    "SUDO ok\n"
    "PID 4063\n"
    "EXE /root/korsh/bin/korshd\n"
    "CWD /root/korsh\n"
    "UNIT cron.service\n"
    "PPID 1\n"
    "CMD /root/korsh/bin/korshd -datadir=/root/korsh/data -daemon\n"
)
CRON = "*/5 * * * * /root/korsh/korsh-cron.sh >/dev/null 2>&1\n"
CRON_SH = (
    "#!/bin/bash\n"
    'CLI="/root/korsh/bin/korsh-cli -datadir=/root/korsh/data"\n'
    'if ! pgrep -f "korsh[d]" >/dev/null; then\n'
    "  /root/korsh/bin/korshd -datadir=/root/korsh/data -daemon\n"
    "  sleep 15\n"
    "fi\n"
    "if ! pgrep -f \"korsh-miner.sh\" >/dev/null; then\n"
    "  screen -dmS korsh-miner /root/korsh/korsh-miner.sh\n"
    "fi\n"
)
MINER_SH = (
    "#!/bin/bash\n"
    'CLI="/root/korsh/bin/korsh-cli -datadir=/root/korsh/data"\n'
    "ADDR=$(cat /root/korsh/mining-address.txt)\n"
    "while :; do\n"
    '  OUT=$(timeout 180 $CLI generatetoaddress 1 "$ADDR" 200000 2>&1)\n'
    "  sleep 2\n"
    "done\n"
)
FILES = {
    "/hive/etc/crontab.root": CRON,
    "/root/korsh/korsh-cron.sh": CRON_SH,
    "/root/korsh/korsh-miner.sh": MINER_SH,
    "/root/korsh/mining-address.txt": ADDRESS + "\n",
}
LS = (
    "LS /root/korsh/bin\n"
    "total 8\n"
    "-rwxr-xr-x 1 root root 900 Jan  1 00:00 korshd\n"
    "-rwxr-xr-x 1 root root 100 Jan  1 00:00 korsh-cli\n"
    "LSEND\n"
)
PROBES = "X /root/korsh/bin/korsh-cli\nW /root/korsh/data/wallet.dat -1\n"
MINER = {
    "name": "korshd", "kind": "solo", "pid": 4063, "user": "root",
    "coin": "KSH", "binary": "korshd",
}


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
    if "FILE " in command:
        out = "".join(
            f"FILE {path}\n{body}EOFILE\n"
            for path, body in FILES.items() if path in command
        )
        return 0, out, ""
    if "ls -l " in command:
        return 0, LS, ""
    if "test -x " in command:
        return 0, PROBES, ""
    return 0, "", ""


@pytest.mark.asyncio
async def test_noeud_korsh_adopte_avec_adresse_dans_fichier_et_deux_unites():
    machine = SimpleNamespace(id=3, name="Rig HiveOS", host="192.0.2.13", os_kind="hiveos")
    plan = await A.build_plan(run, machine, [MINER], include_secrets=True)
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    assert item["wallet_present"] is False
    assert item["external_mining_address"] is True
    assert item["workers"] == 1
    assert item["_unit"]["name"] == "fossor-miner-ksh-adopt.service"
    assert item["mine_unit"] is not None
    assert item["mine_unit"]["name"] == "fossor-miner-ksh-adopt-mine.service"
    assert item["_mine_unit"]["exec_start"].startswith("/bin/sh /root/korsh/korsh-miner.sh")
    # Les deux unités sont installées ; le script lit lui-même son adresse.
    unit = next(s for s in A.steps_for(item) if s["key"] == "unit")
    assert item["unit"]["name"] in unit["command"]
    assert item["mine_unit"]["name"] in unit["command"]
    assert ADDRESS not in item["unit"]["content"]
    assert ADDRESS not in item["mine_unit"]["content"]
