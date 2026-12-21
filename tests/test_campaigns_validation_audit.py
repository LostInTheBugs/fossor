"""CAMPAGNES — refus explicites à la création, l'approbation et le lancement.

Aucun appel réseau : httpx ASGITransport, base sqlite de test, aucun runner réel.
"""

from __future__ import annotations

import uuid

from app.database import SessionLocal
from app.models import Campaign, CampaignDevice, Device, Machine, MinerProfile

START = "2026-12-01T10:00:00+00:00"
END = "2026-12-01T18:00:00+00:00"


def _seed(machine_enabled=True, device_enabled=True, role="default_and_spec"):
    db = SessionLocal()
    try:
        db.expire_on_commit = False
        machine = Machine(
            uuid=str(uuid.uuid4()),
            name=f"rig-{uuid.uuid4().hex[:6]}",
            host="10.99.0.9",
            ssh_user="tester",
            auth_type="password",
            usage="both",
            enabled=machine_enabled,
        )
        db.add(machine)
        db.commit()
        db.refresh(machine)
        device = Device(
            uuid=str(uuid.uuid4()),
            machine_id=machine.id,
            kind="gpu",
            index=0,
            vendor="Test",
            model="Carte audit",
            present=True,
            enabled_for_mining=device_enabled,
            role=role,
        )
        profile = MinerProfile(
            uuid=str(uuid.uuid4()),
            name=f"Profil audit {uuid.uuid4().hex[:6]}",
            coin="AUD",
            wallet="WALLET-TEST",
            pool="stratum+tcp://pool.exemple.tld:3333",
            software="custom",
            binary_url="http://127.0.0.1:9/mineur.tar.gz",
            sha256="b" * 64,
            binary_path="mineur",
            version="1.0.0",
            cmdline="mineur --wallet {wallet} --pool {pool}",
            execution_mode="host",
        )
        db.add(device)
        db.add(profile)
        db.commit()
        db.refresh(device)
        db.refresh(profile)
        return machine, device, profile
    finally:
        db.close()


def _body(profile, devices, start=START, end=END):
    return {
        "coin": "AUD",
        "profile_id": profile.id,
        "start_at": start,
        "end_at": end,
        "devices": devices,
        "execution_mode": "host",
    }


def _dev(device):
    return {"machine_id": device.machine_id, "device_uuid": device.uuid}


async def test_creation_refuse_duree_nulle(client):
    _, device, profile = _seed()
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)], start=START, end=START))
    assert r.status_code == 400, r.text
    assert "postérieure" in r.json()["detail"]


async def test_creation_refuse_duree_negative_fin_avant_debut(client):
    _, device, profile = _seed()
    r = await client.post(
        "/api/campaigns", json=_body(profile, [_dev(device)], start=END, end=START)
    )
    assert r.status_code == 400, r.text
    assert "postérieure" in r.json()["detail"]


async def test_creation_refuse_date_fin_invalide(client):
    _, device, profile = _seed()
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)], end="pas-une-date"))
    assert r.status_code == 400, r.text
    assert "date de fin invalide" in r.json()["detail"]


async def test_creation_refuse_machine_desactivee(client):
    _, device, profile = _seed(machine_enabled=False)
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert r.status_code == 400, r.text
    assert "désactivée" in r.json()["detail"]


async def test_creation_refuse_device_desactive(client):
    _, device, profile = _seed(device_enabled=False)
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert r.status_code == 400, r.text
    assert "désactivé" in r.json()["detail"]


async def test_creation_refuse_device_non_autorise_spec_mining(client):
    _, device, profile = _seed(role="default_only")
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert r.status_code == 400, r.text
    assert "spec mining" in r.json()["detail"]


async def test_creation_refuse_meme_device_deux_fois(client):
    _, device, profile = _seed()
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device), _dev(device)]))
    assert r.status_code == 400, r.text
    assert "deux fois" in r.json()["detail"]


async def test_creation_refuse_device_occupe_par_campagne_en_cours(client):
    _, device, profile = _seed()
    db = SessionLocal()
    try:
        running = Campaign(
            uuid=str(uuid.uuid4()),
            coin="AUD",
            profile_id=profile.id,
            start_at=START,
            end_at=END,
            status="running",
            origin="manual",
            execution_mode="host",
        )
        db.add(running)
        db.flush()
        db.add(
            CampaignDevice(
                campaign_id=running.id,
                machine_id=device.machine_id,
                device_uuid=device.uuid,
                kind="gpu",
                label="Carte audit",
            )
        )
        db.commit()
    finally:
        db.close()
    r = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert r.status_code == 400, r.text
    assert "déjà occupé" in r.json()["detail"]


async def test_approbation_refuse_machine_desactivee_apres_creation(client):
    machine, device, profile = _seed()
    created = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    db = SessionLocal()
    try:
        row = db.query(Machine).filter(Machine.id == machine.id).first()
        row.enabled = False
        db.commit()
    finally:
        db.close()
    r = await client.post(f"/api/campaigns/{cid}/approve", json={})
    assert r.status_code == 409, r.text
    assert "désactivée" in r.json()["detail"]


async def test_demarrage_refuse_device_occupe_entre_temps(client):
    _, device, profile = _seed()
    created = await client.post("/api/campaigns", json=_body(profile, [_dev(device)]))
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    approved = await client.post(f"/api/campaigns/{cid}/approve", json={})
    assert approved.status_code == 200, approved.text
    db = SessionLocal()
    try:
        other = Campaign(
            uuid=str(uuid.uuid4()),
            coin="AUD",
            profile_id=profile.id,
            start_at=START,
            end_at=END,
            status="running",
            origin="manual",
            execution_mode="host",
        )
        db.add(other)
        db.flush()
        db.add(
            CampaignDevice(
                campaign_id=other.id,
                machine_id=device.machine_id,
                device_uuid=device.uuid,
                kind="gpu",
                label="Carte audit",
            )
        )
        db.commit()
    finally:
        db.close()
    r = await client.post(f"/api/campaigns/{cid}/start")
    assert r.status_code == 409, r.text
    assert "déjà occupé" in r.json()["detail"]
