"""Plan BigCoin : lanceur screen réel, unité avec datadir, workers et retour.

Le script réel (``mine-bigcoin.sh``) démarre le nœud puis lance N workers qui
appellent ``generatetoaddress`` par RPC ; les adresses vivent dans
``data/mining-addresses.txt`` et le wallet dans ``data/miner/wallet.dat``.
L'unité doit reprendre ``bitcoind -datadir=<datadir> -daemon=0`` et la boucle
``/bin/sh mine-bigcoin.sh <workers>``, jamais une adresse en clair.
"""

from __future__ import annotations

import json

from app import adoption as A

DIR = "/srv/bigcoin"
DATADIR = DIR + "/data"
ADDRESS = "big1qdemo0000000000000000000000000000000000000001"
START = (
    "#!/bin/sh\n"
    "cd \"$(dirname \"$0\")\"\n"
    "DAEMON=./bitcoind\n"
    "CLI=./bigcoin-cli\n"
    "DATADIR=\"$PWD/data\"\n"
    "DD=\"-datadir=$DATADIR\"\n"
    "ADDRFILE=\"$DATADIR/mining-addresses.txt\"\n"
    "\"$DAEMON\" \"$DD\" -daemon\n"
    "while :; do\n"
    "  out=$(\"$CLI\" \"$DD\" \"-rpcclienttimeout=3600\" generatetoaddress 1 \"$addr\" \"$budget\" 2>&1)\n"
    "  sleep 30\n"
    "done\n"
)
MINER = {
    "name": "Minage solo (nœud)", "kind": "solo", "pid": 3602,
    "user": "administrateur", "coin": "BCC", "datadir": DATADIR,
    "binary": DIR + "/bitcoind", "cli": DIR + "/bigcoin-cli", "workers": 10,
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
        units=[], wallet=WALLET,
        cli_ok={DIR + "/bigcoin-cli": True},
        scripts={DIR + "/mine-bigcoin.sh": START},
        address_files={DATADIR + "/mining-addresses.txt": ADDRESS + "\n" + ADDRESS[:40] + "2\n"},
    )


def test_plan_montre_le_screen_et_l_unite_avec_datadir():
    plan_item = item()
    assert plan_item["adoptable"] is True, plan_item["blocked_reason"]
    assert plan_item["launcher"]["mode"] == "screen"
    assert plan_item["launcher"]["screen"] == "bigcoin"
    assert "mine-bigcoin.sh 10" in plan_item["launcher"]["command"]
    content = plan_item["_unit"]["content"]
    assert f"ExecStart={DIR}/bitcoind -datadir={DATADIR} -daemon=0" in content
    assert "Type=simple" in content


def test_dossier_wallet_du_noeud_et_workers_du_lanceur():
    plan_item = item()
    assert plan_item["wallet"] == DATADIR + "/miner/wallet.dat"
    assert plan_item["wallet_present"] is True
    assert plan_item["workers"] == 10
    assert plan_item["external_mining_address"] is True
    assert plan_item["mine_unit"] is not None
    # Boucle inline (le script ne porte pas de marqueur enfant) : elle mine bien
    # via generatetoaddress, adresse masquée dans la revue.
    assert "generatetoaddress" in plan_item["mine_unit"]["content"]
    assert "/bin/sh -c" in plan_item["mine_unit"]["content"]


def test_adresse_jamais_en_clair_et_retour_arriere_par_le_script():
    plan_item = item()
    shown = json.dumps({
        "unit": plan_item["unit"],
        "mine_unit": plan_item["mine_unit"],
        "mining_command_masked": plan_item["mining_command_masked"],
        "address_masked": plan_item["address_masked"],
    })
    assert ADDRESS not in shown
    neutralize = next(s for s in A.steps_for(plan_item) if s["key"] == "neutralize")
    assert "screen -S bigcoin -X quit" in neutralize["command"]
    rollback = A.rollback_for(plan_item)
    relaunch = next(s for s in rollback if s["key"] == "relaunch")
    assert "screen -dmS bigcoin" in relaunch["command"]
    assert "mine-bigcoin.sh 10" in relaunch["command"]
