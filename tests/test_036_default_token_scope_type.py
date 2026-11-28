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


async def test_default_token_scope_type_updates_existing_devices(client):
    db = SessionLocal()
    try:
        machine = _machine(db)
        coin = Coin(ticker="PRL", name="Pearl", kind="gpu")
        db.add(coin)
        db.commit()
        db.refresh(coin)
        device = _device(db, machine)

        response = await client.post(
            "/api/tokens/default",
            json={"kind": "gpu", "model": MODEL, "ticker": "PRL", "scope": "type"},
        )
        assert response.status_code == 200, response.text
        choice = response.json()["choice"]
        assert choice["scope"] == "type"
        assert choice["devices_updated"] == 1

        db.expire_all()
        assert db.get(Device, device.id).default_token_id == coin.id

        current = await client.get("/api/tokens/default")
        assert current.status_code == 200
        payload = current.json()
        assert payload["by_model"][f"gpu:{MODEL}"] == "PRL"
        assert any(
            row["uuid"] == device.uuid and row["default_token_id"] == coin.id
            for row in payload["devices"]
        )
    finally:
        db.close()
