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


async def test_duplicate_profile_copies_without_leaking_wallet(client):
    db = SessionLocal()
    try:
        machine = _machine(db)
        created = await client.post("/api/miner/profiles", json=BODY)
        assert created.status_code == 201, created.text
        source = created.json()

        response = await client.post(
            f"/api/miner/profiles/{source['id']}/duplicate", json={"machine_id": machine.id}
        )
        assert response.status_code == 201, response.text
        data = response.json()

        # Le wallet existe en base mais ne fuit ni dans la réponse ni en clair.
        assert WALLET not in response.text
        assert data["wallet"] != WALLET
        assert data["wallet_masked"] is True
        assert data["wallet"].endswith("0000") and "…" in data["wallet"]

        # Nom par défaut modifiable, worker et service recalculés pour la cible.
        assert data["name"] == "Pearl SRBMiner (copie)"
        assert data["worker"] == "Dell-3060"
        assert data["service"] == "fossor-miner-pearl-srbminer-copie.service"

        copied = db.query(MinerProfile).filter(MinerProfile.id == data["id"]).one()
        assert copied.wallet == WALLET
        assert copied.coin == source["coin"]
        assert copied.sha256 == source["sha256"]
        assert copied.cmdline == source["cmdline"]
        # Aucune installation automatique.
        assert (
            db.query(ProfileInstallation)
            .filter(ProfileInstallation.profile_id == copied.id)
            .count()
            == 0
        )
    finally:
        db.close()
