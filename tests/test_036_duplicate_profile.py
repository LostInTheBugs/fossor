"""2026.11.036 — duplication de profil, token par type, avertissement santé.

Aucune adresse ni wallet réel : les valeurs sont des marqueurs de test.
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from pathlib import Path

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


ELF_BYTES = b"\x7fELF" + b"fossor-duplication-binaire-demo" + bytes(range(64))


async def test_duplicate_copies_stored_binary_to_its_own_file(client):
    """Le profil dupliqué doit être démarrable : binaire recopié, pas partagé."""
    db = SessionLocal()
    try:
        machine = _machine(db)
        created = await client.post("/api/miner/profiles", json=BODY)
        assert created.status_code == 201, created.text
        source_id = created.json()["id"]

        uploaded = await client.post(
            f"/api/miner/profiles/{source_id}/binary",
            json={"content_b64": base64.b64encode(ELF_BYTES).decode()},
        )
        assert uploaded.status_code == 200, uploaded.text
        db.expire_all()
        source = db.query(MinerProfile).filter(MinerProfile.id == source_id).one()
        source_path = Path(source.binary_stored)
        assert source_path.is_file()
        assert source_path.stat().st_size == len(ELF_BYTES)

        response = await client.post(
            f"/api/miner/profiles/{source_id}/duplicate", json={"machine_id": machine.id}
        )
        assert response.status_code == 201, response.text
        data = response.json()
        assert "binary_warning" not in data

        db.expire_all()
        copied = db.query(MinerProfile).filter(MinerProfile.id == data["id"]).one()
        copy_path = Path(copied.binary_stored)
        assert copied.binary_stored
        assert copy_path.is_file()
        assert copy_path != source_path
        assert copy_path.read_bytes() == ELF_BYTES
        assert copied.binary_size == source.binary_size == len(ELF_BYTES)
        assert copied.binary_kind == source.binary_kind == "elf"
        digest = hashlib.sha256(ELF_BYTES).hexdigest()
        assert copied.sha256 == source.sha256 == digest

        # Supprimer la source ne touche pas l'archive de la copie.
        deleted = await client.delete(f"/api/miner/profiles/{source_id}")
        assert deleted.status_code == 200, deleted.text
        assert copy_path.is_file()
        assert copy_path.read_bytes() == ELF_BYTES
        db.expire_all()
        assert db.query(MinerProfile).filter(MinerProfile.id == source_id).count() == 0
        assert Path(db.query(MinerProfile).filter(MinerProfile.id == data["id"]).one().binary_stored) == copy_path
    finally:
        db.close()


async def test_duplicate_without_stored_binary_warns(client):
    """Source sans archive Fossor : la copie le dit au lieu d'être silencieuse."""
    db = SessionLocal()
    try:
        machine = _machine(db, "Dell-sans-binaire")
        created = await client.post("/api/miner/profiles", json=BODY)
        assert created.status_code == 201, created.text
        source = created.json()
        assert source["binary_stored"] == ""

        response = await client.post(
            f"/api/miner/profiles/{source['id']}/duplicate", json={"machine_id": machine.id}
        )
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["binary_warning"] == "aucun binaire stocké : à téléverser ou importer"
        assert data["binary_stored"] == ""
        assert data["binary_size"] == 0
        assert data["binary_kind"] == ""
    finally:
        db.close()
