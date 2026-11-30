"""Screen « bigcoin » : deux unités, nœud + script de minage.

Le démon est détaché et son script n'a pas toujours été lu : la seule preuve
du minage est la ligne ``SCREEN -dmS bigcoin ./mine-bigcoin.sh 10``. Le plan
prod 2026.11.047 proposait une seule unité et créditait le nœud d'un minage
interne (``gen=1``) : adopté tel quel, le minage s'arrêtait.
"""

from __future__ import annotations

from app import adoption as A

DIR = "/srv/bigcoin"
DATADIR = DIR + "/data"
CONF = "gen=1\ngenproclimit=4\nrpcuser=demo\nrpcpassword=demo-secret\n"
START = "#!/bin/sh\n./bitcoind -datadir=" + DATADIR + " -daemon >/dev/null 2>&1\n"
MINER = {
    "name": "Minage solo (nœud)", "kind": "solo", "pid": 3602,
    "user": "administrateur", "coin": "BCC", "datadir": DATADIR,
    "binary": DIR + "/bitcoind", "cli": DIR + "/bigcoin-cli",
}
LAUNCHER = {
    "mode": "screen", "account": "administrateur", "detail": "bigcoin",
    "verified": True, "reason": "lancé dans un screen (STY)", "screen": "bigcoin",
    "command": "./mine-bigcoin.sh 10",
}
WALLET = {"present": True, "size": 430080, "path": DATADIR + "/miner/wallet.dat"}


def item() -> dict:
    return A.build_item(
        MINER,
        raw_args=f"./bitcoind -datadir={DATADIR} -daemon",
        host={}, account="administrateur", launcher=LAUNCHER,
        proc={"pid": "3602", "exe": DIR + "/bitcoind", "cwd": DIR, "unit": ""},
        units=[], wallet=WALLET, cli_ok={DIR + "/bigcoin-cli": True},
        scripts={DIR + "/start.sh": START}, address_files={},
        confs={DATADIR + "/bitcoin.conf": CONF},
    )


def test_screen_de_minage_deux_unites_et_pas_de_gen_interne():
    plan_item = item()
    assert plan_item["adoptable"] is True, plan_item["blocked_reason"]
    assert plan_item["profile"].get("internal_mining") is not True
    assert "-gen=1" not in plan_item["_unit"]["content"]
    assert plan_item["mine_unit"] is not None, "le minage du script n'est pas adopté"
    mine = plan_item["_mine_unit"]
    assert mine["exec_start"] == f"/bin/sh {DIR}/mine-bigcoin.sh 10"
    assert mine["name"].endswith("-mine.service")
    assert f"BindsTo={plan_item['_unit']['name']}" in mine["content"]
    assert f"After={plan_item['_unit']['name']}" in mine["content"]
    assert "10 workers" in mine["review"]
