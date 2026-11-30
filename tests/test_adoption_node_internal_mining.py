"""Minage interne d'un nœud (gen=1 + genproclimit) : une seule unité.

Le nœud mine lui-même : pas de seconde unité de boucle. Les workers viennent
de la conf, l'adresse de conf est externe et masquée, et l'absence de
``wallet.dat`` n'est plus bloquante (le ``wallet-backup.dat`` est sauvegardé).
"""

from __future__ import annotations

from app import adoption as A

DIR = "/srv/node"
DATADIR = DIR + "/data"
ADDRESS = "big1qdemo0000000000000000000000000000000000000000"
CONF = (
    "server=1\n"
    "gen=1\n"
    "genproclimit=6\n"
    f"mineraddress={ADDRESS}\n"
    "rpcuser=demo\n"
    "rpcpassword=demo-secret\n"
)
MINER = {
    "name": "Minage solo (nœud)", "kind": "solo", "pid": 5151,
    "user": "administrateur", "coin": "BCC", "datadir": DATADIR,
    "binary": DIR + "/bitcoind", "cli": DIR + "/bigcoin-cli",
}
LAUNCHER = {
    "mode": "screen", "account": "administrateur", "detail": "node",
    "verified": True, "reason": "lancé dans un screen", "screen": "node",
    "command": "",
}


def item() -> dict:
    return A.build_item(
        MINER,
        raw_args=f"{DIR}/bitcoind -datadir={DATADIR} -daemon",
        host={}, account="administrateur", launcher=LAUNCHER,
        proc={"pid": "5151", "exe": DIR + "/bitcoind", "cwd": DIR, "unit": ""},
        units=[],
        wallet={"present": False, "size": 0},
        wallet_backup={"present": True, "size": 28672, "path": DATADIR + "/wallet-backup.dat"},
        cli_ok={DIR + "/bigcoin-cli": True},
        scripts={DIR + "/start.sh": f"#!/bin/sh\n./bitcoind -datadir={DATADIR} -daemon\n"},
        address_files={},
        confs={DATADIR + "/bitcoin.conf": CONF},
    )


def test_noeud_qui_mine_seul_une_seule_unite_et_pas_de_wallet_bloquant():
    plan_item = item()
    assert plan_item["adoptable"] is True, plan_item["blocked_reason"]
    assert plan_item["profile"].get("internal_mining") is True
    assert plan_item["workers"] == 6
    assert plan_item["mine_unit"] is None
    assert plan_item["external_mining_address"] is True
    assert plan_item["wallet_present"] is False


def test_unite_porte_les_options_de_minage_interne():
    content = item()["_unit"]["content"]
    assert "-gen=1" in content
    assert "-genproclimit=6" in content
    assert "-daemon=0" in content
    assert f"-datadir={DATADIR}" in content


def test_adresse_de_la_conf_jamais_en_clair_et_wallet_backup_signale():
    plan_item = item()
    shown = plan_item["unit"]["content"] + plan_item["mining_command_masked"] + plan_item["address_masked"]
    assert ADDRESS not in shown
    assert plan_item["address_masked"] and plan_item["address_masked"] != ADDRESS
    assert any("wallet-backup.dat" in w for w in plan_item["warnings"])
    wallet_step = A.steps_for(plan_item)[0]
    assert wallet_step["key"] == "wallet"
    assert "wallet-backup.dat" in wallet_step["label"]
    assert DATADIR + "/wallet-backup.dat" in wallet_step["command"]
    assert "sha256sum" in wallet_step["command"]
