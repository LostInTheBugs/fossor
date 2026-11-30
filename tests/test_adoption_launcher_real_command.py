"""Lanceur d'un nœud : seule une vraie commande shell est reprise.

Un README (``bitcoind ノード本体``), un heredoc ou un ``echo`` ne sont pas des
commandes : l'argv du démon doit garder ``-datadir=…``. Sans correctif, le
parseur retenait la ligne de documentation et perdait le datadir (prod 046).
"""

from __future__ import annotations

import json

from app import adoption as A

DIR = "/srv/demo"
DATADIR = DIR + "/data"
ADDRESS = "demowalletLAUNCHER000000000000000000001"

README = (
    "■ 同梱ファイル\n"
    "\n"
    "  bitcoind         ノード本体\n"
    "\n"
    "  ./bitcoind -datadir=/srv/autre/data -daemon\n"
)
START = (
    "#!/bin/sh\n"
    "# ノード本体を起動する\n"
    "echo \"ノード本体を起動\"\n"
    "cat <<BANNER\n"
    "./bitcoind -datadir=/srv/autre/data -daemon\n"
    "BANNER\n"
    f"./bitcoind -datadir={DATADIR} -daemon\n"
    f"screen -dmS demo ./mine-demo.sh 3\n"
)
MINER = {
    "name": "Minage solo (nœud)", "kind": "solo", "pid": 4242,
    "user": "administrateur", "coin": "BCC", "datadir": DATADIR,
    "binary": "/srv/demo/bitcoind", "cli": "/srv/demo/bigcoin-cli",
}
LAUNCHER = {
    "mode": "screen", "account": "administrateur", "detail": "bigcoin",
    "verified": True, "reason": "lancé dans un screen", "screen": "bigcoin",
    "command": "./mine-demo.sh 3",
}


def item(scripts: dict[str, str] | None = None, raw: str = "") -> dict:
    return A.build_item(
        MINER,
        raw_args=raw or f"/srv/demo/bitcoind -datadir={DATADIR} -daemon",
        host={}, account="administrateur", launcher=LAUNCHER,
        proc={"pid": "4242", "exe": "/srv/demo/bitcoind", "cwd": DIR, "unit": ""},
        units=[], wallet={"present": True, "size": 2048},
        cli_ok={"/srv/demo/bigcoin-cli": True},
        scripts=scripts if scripts is not None else {
            "/srv/demo/README.ja.txt": README,
            "/srv/demo/start.sh": START,
        },
        address_files={},
    )


def test_readme_et_heredoc_japonais_ne_sont_pas_la_commande_du_demon():
    plan_item = item()
    assert plan_item["adoptable"] is True, plan_item["blocked_reason"]
    content = plan_item["_unit"]["content"]
    assert f"ExecStart={DIR}/bitcoind -datadir={DATADIR} -daemon=0" in content
    assert "ノード本体" not in content
    assert "/srv/autre/data" not in content
    assert plan_item["_unit"]["exec_start"].count("-datadir=") == 1


def test_demon_sans_datadir_dans_l_unite_bloque_le_plan():
    plan_item = item(
        scripts={"/srv/demo/start.sh": "#!/bin/sh\n./bitcoind -datadir=/srv/autre/data -daemon\n"},
        raw="/srv/demo/bitcoind -daemon",
    )
    assert plan_item["adoptable"] is False
    assert "-datadir=" + DATADIR in plan_item["blocked_reason"]
    assert "adoption bloquée" in plan_item["blocked_reason"]
    assert "-datadir=/srv/demo/data" not in plan_item["_unit"]["content"]
