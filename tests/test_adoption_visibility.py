"""Après adoption : plus de « Lancé hors Fossor », device CPU « Mineur Fossor ».

La page Machines ne lit que ces données : la liste des mineurs externes, le
device et l'avertissement de token. Aucune adresse réelle (marqueurs demo).
"""

from __future__ import annotations

import json
import uuid

from app import adoption as A
from app.database import SessionLocal
from app.models import Coin, Device, Machine, MinerProfile, ProfileInstallation

WALLET = "demowallet000000000000000000000000000009"


def _machine(db) -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()),
        name="Ryzen-CPU",
        host="192.0.2.61",
        ssh_port=22,
        ssh_user="administrateur",
        auth_type="fossor_key",
        enabled=True,
        external_miners=json.dumps(
            [
                {"name": "wam-miner", "kind": "cpu", "pid": 699, "coin": "WAM"},
                {"name": "korshd", "kind": "cpu", "pid": 750, "coin": "KSH"},
            ]
        ),
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


async def test_page_machines_apres_adoption_pool_cpu(client):
    db = SessionLocal()
    try:
        machine = _machine(db)
        coin = Coin(ticker="WAM", name="WAM", kind="cpu")
        db.add(coin)
        db.commit()
        db.refresh(coin)
        device = Device(
            uuid=str(uuid.uuid4()), machine_id=machine.id, kind="cpu", present=True,
            enabled_for_mining=True, threads=4, default_token_id=coin.id,
            occupied_external=True, occupied_by="external",
        )
        db.add(device)
        profile = MinerProfile(
            uuid=str(uuid.uuid4()), name="wam-miner adopté", coin="WAM", wallet=WALLET,
            pool="stratum+tcp://pool.wamcoin.example:3333", software="custom",
            binary_url="", sha256="a" * 64, binary_path="wam-miner", version="0.0.0",
            cmdline="/opt/fossor/miners/custom/0.0.0/wam-miner -t 2",
            api_port=0, enabled=True,
        )
        db.add(profile)
        db.commit()
        db.refresh(profile)
        db.add(ProfileInstallation(
            profile_id=profile.id, machine_id=machine.id, sha256="a" * 64,
            path="/opt/fossor/miners/custom/0.0.0/wam-miner", source="adopted",
        ))
        db.commit()
        db.refresh(device)
        db.refresh(machine)

        A.finish_adoption(db, machine, {"pid": 699, "process": {"name": "wam-miner"}}, profile=profile)
        db.refresh(device)
        db.refresh(machine)

        remaining = [entry["name"] for entry in json.loads(machine.external_miners or "[]")]
        assert "wam-miner" not in remaining
        assert "korshd" in remaining  # les autres mineurs restent visibles
        assert device.occupied_by == "fossor_default"
        assert device.occupied_external is False

        response = await client.get("/api/machines")
        rows = response.json()
        if isinstance(rows, dict):
            rows = rows.get("machines") or []
        row = next(item for item in rows if item["id"] == machine.id)
        assert all(entry.get("name") != "wam-miner" for entry in row["external_miners"])
        assert row["default_token_warning"] == ""
        assert row["default_token_warnings"] == []
    finally:
        db.close()
