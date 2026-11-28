"""2026.11.036 — duplication de profil, token par type, avertissement santé.

Aucune adresse ni wallet réel : les valeurs sont des marqueurs de test.
"""

from __future__ import annotations

import uuid

from app.database import SessionLocal
from app.models import Coin, Device, Machine, MinerProfile, ProfileInstallation

WALLET = "demowallet000000000000000000000000000000"
MODEL = "NVIDIA GeForce RTX 3060"

BODY = {
    "name": "Pearl SRBMiner",
    "coin": "PRL",
    "wallet": WALLET,
    "pool": "stratum+tcp://pool.exemple.tld:3360",
    "software": "srbminer",
    "binary_url": "https://exemple.tld/srbminer-2.4.7.tar.gz",
    "sha256": "a" * 64,
    "binary_path": "SRBMiner-MULTI",
    "version": "2.4.7",
    "cmdline": (
        "/opt/fossor/miners/srbminer/2.4.7/SRBMiner-MULTI --algorithm pearl "
        "--pool {pool} --wallet {wallet} --worker {worker} --gpu-id {gpus} "
        "--api-port {api_port}"
    ),
    "api_port": 21373,
    "execution_mode": "host",
}


def _machine(db, name: str = "Dell-3060") -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()),
        name=name,
        host="dell.exemple.tld",
        ssh_port=22,
        ssh_user="fossor",
        auth_type="fossor_key",
        enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


def _device(db, machine: Machine, default_token_id: int | None = None) -> Device:
    device = Device(
        uuid=str(uuid.uuid4()),
        machine_id=machine.id,
        kind="gpu",
        index=0,
        vendor="NVIDIA",
        model=MODEL,
        present=True,
        enabled_for_mining=True,
        default_token_id=default_token_id,
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


async def test_warning_default_token_without_usable_miner_profile(client):
    db = SessionLocal()
    try:
        machine = _machine(db, name="Dell")
        coin = Coin(ticker="PRL", name="Pearl", kind="gpu")
        db.add(coin)
        db.commit()
        db.refresh(coin)
        # Token par défaut mais aucun profil installé sur cette machine.
        _device(db, machine, default_token_id=coin.id)

        machines = await client.get("/api/machines")
        assert machines.status_code == 200, machines.text
        row = next(item for item in machines.json() if item["uuid"] == machine.uuid)
        assert row["default_token_warnings"], row
        assert "token par défaut sans profil de mineur (PRL)" in row["default_token_warning"]

        health = await client.get("/api/health")
        assert health.status_code == 200, health.text
        card = next(item for item in health.json()["machines"] if item["uuid"] == machine.uuid)
        assert "token par défaut sans profil de mineur (PRL)" in card["default_token_warning"]
    finally:
        db.close()
