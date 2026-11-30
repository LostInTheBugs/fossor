"""ExecStart d'un nœud lu dans un script : aucune redirection shell en argument.

La ligne réelle est ``"$DAEMON" "$DD" -daemon >/dev/null 2>&1`` : les
redirections sont des opérateurs du shell, pas des arguments du démon. Le plan
prod 2026.11.047 proposait ``… '>/dev/null' '2>&1' -daemon=0``, un démon qui ne
démarre pas.
"""

from __future__ import annotations

import shlex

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
    "\"$DAEMON\" \"$DD\" -daemon >/dev/null 2>&1\n"
    "out=$(\"$CLI\" \"$DD\" generatetoaddress 1 " + ADDRESS + " 100 2>&1)\n"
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


def _build(**over) -> dict:
    kwargs = dict(
        raw_args=f"./bitcoind -datadir={DATADIR} -daemon",
        host={}, account="administrateur", launcher=LAUNCHER,
        proc={"pid": "3602", "exe": DIR + "/bitcoind", "cwd": DIR, "unit": ""},
        units=[], wallet=WALLET, cli_ok={DIR + "/bigcoin-cli": True},
        scripts={DIR + "/mine-bigcoin.sh": START}, address_files={},
    )
    kwargs.update(over)
    return A.build_item(MINER, **kwargs)


def test_exec_start_sans_redirection_et_garde_fou():
    item = _build()
    assert item["adoptable"] is True, item["blocked_reason"]
    exec_start = item["_unit"]["exec_start"]
    tokens = shlex.split(exec_start)
    assert tokens[:2] == [DIR + "/bitcoind", "-datadir=" + DATADIR]
    assert tokens[-1] == "-daemon=0"
    for token in tokens:
        assert token not in (">/dev/null", "2>&1")
        assert not token.startswith((">", "<", "2>", "&")), tokens
    # Garde-fou : un ExecStart qui porte encore la syntaxe shell bloque le plan.
    brute = _build(raw_args=f"./bitcoind -datadir={DATADIR} -daemon >/dev/null 2>&1", scripts={})
    assert brute["adoptable"] is False
    assert "syntaxe shell" in brute["blocked_reason"], brute["blocked_reason"]
