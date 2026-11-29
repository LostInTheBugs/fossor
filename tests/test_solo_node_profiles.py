"""Nœud solo : profil dédié, adresse externe sans wallet.dat, commande réelle.

Faux hôte uniquement ; l'adresse est un marqueur « demowallet… », jamais une
adresse réelle, et elle ne doit apparaître ni dans le plan public ni dans un
profil servi par l'API.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app import adoption as A
from app import miners as M
from app.database import SessionLocal
from app.miner_warnings import default_token_warnings
from app.models import Coin, Device, Machine, ProfileInstallation
from app.routers.miners import profile_to_dict

ADDRESS = "demowalletBCC00000000000000000000000001"
KSH_ADDRESS = "demowalletKSH00000000000000000000000002"
DIR = "/home/administrateur/bigcoin-mine/bigcoin"
DATADIR = "/home/administrateur/bigcoin-mine/bigcoin/data"
PID = 3602

PS = (
    f"administrateur {PID} 1 12.0 86400 ./bitcoind -datadir={DATADIR} -daemon\n"
    "administrateur 3600 1 0.0 86000 /bin/sh /usr/local/bin/bigcoin-start.sh\n"
)
PROC = (
    f"PID {PID}\n"
    f"EXE {DIR}/bitcoind\n"
    f"CWD {DIR}\n"
    "UNIT cron.service\n"
    "PPID 1\n"
    f"CMD ./bitcoind -datadir={DATADIR} -daemon\n"
)
FILES = (
    "FILE /usr/local/bin/bigcoin-start.sh\n"
    "#!/bin/sh\n"
    f"cd {DIR}\n"
    f"./bitcoind -datadir={DATADIR} -daemon\n"
    "screen -dmS bigcoin ./mine-bigcoin.sh\n"
    "EOFILE\n"
    "FILE /home/administrateur/bigcoin-mine/bigcoin/mine-bigcoin.sh\n"
    "#!/bin/sh\n"
    "while :; do\n"
    f"  ./bigcoin-cli -datadir={DATADIR} generatetoaddress 10 {ADDRESS}\n"
    "  sleep 30\n"
    "done\n"
    "EOFILE\n"
)
FILES_NO_DAEMON = (
    "FILE /usr/local/bin/bigcoin-start.sh\n"
    "#!/bin/sh\n"
    "screen -dmS bigcoin sh -c \"./bitcoind -datadir=/tmp/demo -daemon\"\n"
    "EOFILE\n"
)
LS = (
    f"LS {DIR}\n"
    "total 8\n"
    "-rwxr-xr-x 1 administrateur administrateur 900 Jan  1 00:00 bitcoind\n"
    "-rwxr-xr-x 1 administrateur administrateur 100 Jan  1 00:00 bigcoin-cli\n"
    "LSEND\n"
)
PROBES = f"X {DIR}/bigcoin-cli\nW {DATADIR}/wallet.dat -1\n"
MINER = {
    "name": "Minage solo (nœud)",
    "kind": "solo",
    "pid": PID,
    "user": "administrateur",
    "coin": "BCC",
    "binary": "bitcoind",
}


def make_runner(files: str = FILES, probes: str = PROBES, ps: str = PS, proc: str = PROC):
    async def run(command: str):
        if command.startswith("ps -eo user"):
            return 0, ps, ""
        if command.startswith("screen -ls"):
            return 0, "", ""
        if "list-unit-files" in command:
            return 0, "", ""
        if "readlink /proc/" in command:
            return 0, proc, ""
        if "ls -l " in command:
            return 0, LS, ""
        if "grep -rls" in command:
            return 0, "", ""
        if "sudo -n cat" in command or "FILE " in command:
            return 0, files, ""
        if "test -x " in command:
            return 0, probes, ""
        if "crontab -l" in command:
            return 0, "@reboot sleep 30 && /usr/local/bin/bigcoin-start.sh\n", ""
        return 0, "", ""

    return run


async def _plan(**kwargs):
    machine = SimpleNamespace(id=2, name="Ryzen", host="192.0.2.12", os_kind="linux")
    return await A.build_plan(make_runner(**kwargs), machine, [MINER], include_secrets=True)


@pytest.mark.asyncio
async def test_noeud_sans_wallet_mais_adresse_externe_est_adopte():
    plan = await _plan()
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    assert item["wallet_present"] is False
    assert item["external_mining_address"] is True
    # L'adresse complète ne sort jamais du plan public.
    public = await A.build_plan(make_runner(), SimpleNamespace(
        id=2, name="Ryzen", host="192.0.2.12", os_kind="linux"), [MINER])
    payload = json.dumps(public)
    assert ADDRESS not in payload
    assert ADDRESS[:12] not in payload
    assert "demowalletBCC" not in payload
    assert any("wallet.dat absent" in w for w in public["miners"][0]["warnings"])
    # Aucune étape de sauvegarde : le wallet n'existe pas.
    steps = A.steps_for(item)
    assert steps[0]["key"] == "wallet" and steps[0]["kind"] == "skip"
    assert "aucune sauvegarde locale" in steps[0]["label"]


@pytest.mark.asyncio
async def test_unite_reprend_la_commande_reelle_de_bigcoin_start():
    plan = await _plan()
    item = plan["miners"][0]
    # Démon : la ligne lue dans bigcoin-start.sh, en chemin absolu, sans le
    # drapeau « -daemon » mais avec « -daemon=0 » (la conf peut dire daemon=1 ;
    # Type=simple exige le premier plan quoi qu'il arrive).
    assert f"ExecStart={DIR}/bitcoind -datadir={DATADIR} -daemon=0" in item["unit"]["content"]
    assert " -daemon\n" not in item["unit"]["content"]
    assert " --daemon\n" not in item["unit"]["content"]
    assert "Type=simple" in item["unit"]["content"]
    # Minage : boucle dédiée, adresse masquée dans la revue, complète dans l'unité réelle.
    assert item["mine_unit"] is not None
    assert item["mine_unit"]["name"] == "fossor-miner-bcc-adopt-mine.service"
    assert ADDRESS not in item["mine_unit"]["content"]
    assert "generatetoaddress" in item["mine_unit"]["content"]
    assert ADDRESS in item["_mine_unit"]["content"]
    steps = A.steps_for(item)
    unit = next(s for s in steps if s["key"] == "unit")
    assert "enable --now" in unit["command"]
    assert item["mine_unit"]["name"] in unit["command"]
    assert item["unit"]["name"] in unit["command"]
    rollback = A.rollback_for(item)
    assert "stop_unit" in [a["key"] for a in rollback]
    assert item["mine_unit"]["name"] in next(a for a in rollback if a["key"] == "stop_unit")["command"]


@pytest.mark.asyncio
async def test_script_sans_commande_de_demon_bloque_avec_explication():
    plan = await _plan(files=FILES_NO_DAEMON)
    item = plan["miners"][0]
    assert item["adoptable"] is False
    assert "commande réelle du démon absente" in item["blocked_reason"]
    assert "/usr/local/bin/bigcoin-start.sh" in item["blocked_reason"]


@pytest.mark.asyncio
async def test_korsh_adresse_dans_le_demon_pas_de_boucle_ajoutee():
    ksh_ps = (
        f"root 4063 1 95.0 3000 /root/korsh/korshd -datadir=/root/korsh/data "
        f"-miningaddress {KSH_ADDRESS} -t 4\n"
    )
    ksh_proc = (
        "PID 4063\nEXE /root/korsh/korshd\nCWD /root/korsh\nUNIT cron.service\nPPID 1\n"
        f"CMD /root/korsh/korshd -datadir=/root/korsh/data -miningaddress {KSH_ADDRESS} -t 4\n"
    )
    ksh_files = "FILE /root/korsh/start.sh\n#!/bin/sh\n/root/korsh/korshd -miningaddress " + KSH_ADDRESS + " -t 4\nEOFILE\n"
    ksh_ls = (
        "LS /root/korsh\n"
        "-rwxr-xr-x 1 root root 900 Jan  1 00:00 korshd\n"
        "-rwxr-xr-x 1 root root 100 Jan  1 00:00 korsh-cli\n"
        "LSEND\n"
    )
    probes = "X /root/korsh/korsh-cli\nW /root/korsh/data/wallet.dat -1\n"
    machine = SimpleNamespace(id=3, name="Rig HiveOS", host="192.0.2.13", os_kind="hiveos")

    runner = make_runner(files=ksh_files, probes=probes, ps=ksh_ps, proc=ksh_proc)
    original = runner

    async def run(command: str):
        if "ls -l " in command:
            return 0, ksh_ls, ""
        return await original(command)

    miner = {**MINER, "pid": 4063, "user": "root", "name": "korshd", "coin": "KSH"}
    plan = await A.build_plan(run, machine, [miner], include_secrets=True)
    item = plan["miners"][0]
    assert item["adoptable"] is True, item["blocked_reason"]
    assert item["external_mining_address"] is True
    assert item["mine_unit"] is None  # le démon mine lui-même
    assert KSH_ADDRESS not in json.dumps(item["unit"]["content"])


def test_profil_solo_cree_et_masque(db):
    body = {
        "kind": "solo",
        "name": "Nœud BigCoin",
        "coin": "BCC",
        "wallet": ADDRESS,
        "node_binary": f"{DIR}/bitcoind",
        "datadir": DATADIR,
        "workers": 10,
        "mining_cmdline": f"{DIR}/bigcoin-cli -datadir={DATADIR} generatetoaddress 10 {ADDRESS}",
    }
    clean = M.validate_profile(body)
    assert clean["kind"] == "solo" and clean["wallet_mode"] == "node_address"
    bad = dict(body, node_binary="bitcoind")
    with pytest.raises(M.ProfileError):
        M.validate_profile(bad)

    from app.models import MinerProfile

    profile = MinerProfile(uuid=str(uuid.uuid4()), enabled=True, **{
        key: clean[key] for key in clean
    })
    db.add(profile)
    db.commit()
    db.refresh(profile)
    served = profile_to_dict(profile)
    blob = json.dumps(served)
    assert ADDRESS not in blob and ADDRESS[:12] not in blob
    assert served["kind"] == "solo"
    assert served["binary"] == f"{DIR}/bitcoind"
    assert ADDRESS not in served["mining_cmdline"]
    assert "generatetoaddress" in served["mining_cmdline"]


@pytest.mark.asyncio
async def test_apres_adoption_solo_device_et_avertissement(db):
    plan = await _plan()
    item = plan["miners"][0]
    machine = Machine(
        uuid=str(uuid.uuid4()), name="Ryzen", host="192.0.2.12", ssh_port=22,
        ssh_user="administrateur", auth_type="fossor_key", enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    coin = Coin(ticker="BCC", name="BigCoin", kind="cpu")
    db.add(coin)
    db.commit()
    db.refresh(coin)
    device = Device(
        uuid=str(uuid.uuid4()), machine_id=machine.id, kind="cpu", present=True,
        enabled_for_mining=True, threads=12, default_token_id=coin.id,
        occupied_external=True, occupied_by="external",
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    profile = A.persist_profile(db, machine, item, outputs={})
    assert profile is not None and profile.kind == "solo"
    db.refresh(device)
    assert device.occupied_by == "fossor_default"
    assert default_token_warnings(db, [machine.id]) == {}
    row = db.query(ProfileInstallation).filter_by(profile_id=profile.id).one()
    assert row.source == "solo_node" and row.path == f"{DIR}/bitcoind"
    assert profile.workers == 10 and ADDRESS in profile.mining_cmdline


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
