"""API de la mise à jour d'un profil : refus explicites, historique des essais (point 3)."""

from __future__ import annotations

import uuid

import pytest

from app.database import SessionLocal
from app.models import Machine, MinerProfile

WALLET = "demowallet000000000000000000000000000000"


def _profile(db) -> MinerProfile:
    profile = MinerProfile(
        uuid=str(uuid.uuid4()), name="Rig SRB", coin="PRL", wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360", software="srbminer",
        binary_url="https://example.invalid/a.tar.gz", sha256="c" * 64,
        binary_path="srbminer_compute", version="3.8.3",
        cmdline="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute --pool {pool}",
        api_port=18082, api_kind="srbminer", execution_mode="host", enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def _machine(db, name="Rig SRB", os_kind="ubuntu") -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()), name=name, host="192.0.2.104", ssh_port=22,
        ssh_user="fossor", auth_type="fossor_key", os_kind=os_kind, enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


@pytest.mark.asyncio
async def test_apply_sans_machine_est_refuse(client):
    db = SessionLocal()
    try:
        profile = _profile(db)
        profile_id = profile.id
    finally:
        db.close()
    response = await client.post(f"/api/miner/profiles/{profile_id}/update/apply", json={})
    assert response.status_code == 400
    assert response.json()["detail"] == "machine_id requis : une machine à la fois"


@pytest.mark.asyncio
async def test_apply_sans_version_preparee_est_refuse(client):
    db = SessionLocal()
    try:
        profile = _profile(db)
        machine = _machine(db)
        profile_id, machine_id = profile.id, machine.id
    finally:
        db.close()
    response = await client.post(
        f"/api/miner/profiles/{profile_id}/update/apply", json={"machine_id": machine_id}
    )
    assert response.status_code == 409
    assert "aucune version préparée" in response.json()["detail"]


@pytest.mark.asyncio
async def test_runs_expose_l_historique_vide(client):
    db = SessionLocal()
    try:
        profile = _profile(db)
        profile_id = profile.id
    finally:
        db.close()
    response = await client.get(f"/api/miner/profiles/{profile_id}/update/runs")
    assert response.status_code == 200
    assert response.json() == []
