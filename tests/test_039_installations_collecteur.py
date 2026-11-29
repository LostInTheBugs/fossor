"""2026.11.039 — installations (import, démarrage) et choix du profil de collecte.

Aucune adresse réelle : 192.0.2.x (RFC 5737) et wallet de test.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from app import miners as M
from app.collector import _apply_profile_api, active_profiles, profile_devices
from app.database import SessionLocal
from app.installations import import_from_machine, purge_imported_installations
from app.models import Device, Machine, MinerProfile, ProfileInstallation, RawCollection

WALLET = "demowallet000000000000000000000000000000"
CMDLINE = (
    "/opt/fossor/miners/srbminer/3.8.3/srbminer_compute --algorithm pearlhash "
    "--pool {pool} --wallet {wallet} --worker {worker} --api-port {api_port}"
)


def _machine(db, name: str = "Dell", host: str = "192.0.2.103") -> Machine:
    machine = Machine(
        uuid=str(uuid.uuid4()),
        name=name,
        host=host,
        ssh_port=22,
        ssh_user="fossor",
        auth_type="fossor_key",
        enabled=True,
    )
    db.add(machine)
    db.commit()
    db.refresh(machine)
    return machine


def _profile(db, name: str, api_port: int, sha256: str = "c" * 64) -> MinerProfile:
    profile = MinerProfile(
        uuid=str(uuid.uuid4()),
        name=name,
        coin="PRL",
        wallet=WALLET,
        pool="stratum+tcp://pool.exemple.tld:3360",
        software="srbminer",
        binary_url="https://exemple.tld/srbminer-3.8.3.tar.gz",
        version="3.8.3",
        binary_path="srbminer_compute",
        cmdline=CMDLINE,
        api_port=api_port,
        api_kind="srbminer",
        execution_mode="host",
        sha256=sha256,
        enabled=True,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


def _device(db, machine: Machine, token: int | None, kind: str = "gpu", bus: str = "08:00.0") -> Device:
    device = Device(
        uuid=str(uuid.uuid4()),
        machine_id=machine.id,
        kind=kind,
        index=0,
        vendor="NVIDIA",
        model="NVIDIA GeForce RTX 3060",
        pci_bus=bus,
        present=True,
        enabled_for_mining=True,
        default_token_id=token,
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


async def test_import_binary_n_enregistre_pas_installation(monkeypatch):
    """A — l'import récupère un binaire, il ne prouve pas une installation."""
    from app import installations as I

    content = b"srbminer-binary"
    digest = hashlib.sha256(content).hexdigest()
    db = SessionLocal()
    try:
        machine = _machine(db, "Ryzen", "192.0.2.155")
        profile = _profile(db, "Profil importé", 21373, digest)

        async def fake_get_file(machine_, remote_path, local_path):
            Path(local_path).write_bytes(content)

        monkeypatch.setattr(I, "ssh_get_file", fake_get_file)
        monkeypatch.setattr(
            I.B,
            "save_binary",
            lambda profile_uuid, content: {
                "sha256": digest,
                "path": "/tmp/stocke.bin",
                "size": len(content),
                "kind": "file",
            },
        )
        out = await import_from_machine(db, profile, machine, actor="test")
        assert out["imported"] is True
        assert out["sha256"] == digest
        rows = (
            db.query(ProfileInstallation)
            .filter(
                ProfileInstallation.profile_id == profile.id,
                ProfileInstallation.machine_id == machine.id,
            )
            .count()
        )
        assert rows == 0, "un import ne doit créer aucune installation"
    finally:
        db.close()


def test_purge_imported_ne_garde_que_ce_qui_tourne():
    """A bis — nettoyage idempotent : seule l'unité vue dans le dernier ``ps`` reste."""
    db = SessionLocal()
    try:
        machine = _machine(db, "Dell purge", "192.0.2.104")
        running = _profile(db, "Dell Pearl GPU (SRBMiner)", 21373)
        absent = _profile(db, "Ryzen Pearl GPU (SRBMiner)", 21373)
        for profile in (running, absent):
            db.add(
                ProfileInstallation(
                    profile_id=profile.id,
                    machine_id=machine.id,
                    sha256="e" * 64,
                    path="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute",
                    source="imported",
                )
            )
        db.commit()
        unit = M.unit_name({"name": running.name})
        db.add(
            RawCollection(
                machine_uuid=machine.uuid,
                ts="2026-11-29T09:00:00+00:00",
                stdout=f"2057 fossor 3.3 491 /usr/bin/script -qfec /opt/fossor/... {unit}",
            )
        )
        db.commit()

        other = _machine(db, "Sans relevé", "192.0.2.105")
        unread = _profile(db, "Profil sans relevé", 21373)
        db.add(
            ProfileInstallation(
                profile_id=unread.id,
                machine_id=other.id,
                sha256="f" * 64,
                path="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute",
                source="imported",
            )
        )
        db.commit()

        assert purge_imported_installations(db) == 1
        kept = {
            row.profile_id
            for row in db.query(ProfileInstallation)
            .filter(ProfileInstallation.machine_id.in_([machine.id, other.id]))
            .all()
        }
        assert running.id in kept
        assert absent.id not in kept, "la ligne du profil qui ne tourne pas doit partir"
        assert unread.id in kept, "machine sans relevé : on ne supprime rien"
        assert purge_imported_installations(db) == 0, "le nettoyage doit être idempotent"
    finally:
        db.close()


async def test_start_reel_enregistre_installation(client, monkeypatch):
    """B — un démarrage réel réussi enregistre l'installation, une seule fois."""
    from app.routers import miners as routers_miners

    db = SessionLocal()
    try:
        machine = _machine(db, "Dell start", "192.0.2.106")
        machine.simulation_disabled = True
        profile = _profile(db, "Dell Pearl GPU (SRBMiner)", 21373, "a" * 64)
        _device(db, machine, profile.id)
        db.commit()

        async def fake_start(machine_, profile_dict, argv, simulated=False, user=None):
            assert simulated is False
            return {"commands": ["systemctl start fossor-miner-dell.service"], "simulated": False}

        monkeypatch.setattr(routers_miners.R, "start", fake_start)
        body = {"profile_id": profile.id}
        first = await client.post(f"/api/machines/{machine.id}/miner/start", json=body)
        assert first.status_code == 200, first.text
        second = await client.post(f"/api/machines/{machine.id}/miner/start", json=body)
        assert second.status_code == 200, second.text

        rows = (
            db.query(ProfileInstallation)
            .filter(
                ProfileInstallation.profile_id == profile.id,
                ProfileInstallation.machine_id == machine.id,
            )
            .all()
        )
        assert len(rows) == 1, "un démarrage réussi enregistre une installation unique"
        assert rows[0].source == "started"
        assert rows[0].sha256 == "a" * 64
        assert rows[0].path.endswith("srbminer_compute")
    finally:
        db.close()


def test_collecte_ignore_le_token_d_une_autre_machine():
    """C — le port lu est celui du profil installé ici, pas celui d'une autre machine."""
    db = SessionLocal()
    try:
        dell = _machine(db, "Dell collecte", "192.0.2.107")
        athlon = _machine(db, "Athlon", "192.0.2.101")
        foreign = _profile(db, "Athlon Pearl GPU (SRBMiner)", 21550)
        local = _profile(db, "Dell Pearl GPU (SRBMiner)", 21373)
        _device(db, athlon, foreign.id, bus="05:00.0")
        gpu = _device(db, dell, foreign.id, bus="08:00.0")
        db.add(
            ProfileInstallation(
                profile_id=local.id,
                machine_id=dell.id,
                sha256="b" * 64,
                path="/opt/fossor/miners/srbminer/3.8.3/srbminer_compute",
                source="adopted",
            )
        )
        db.commit()

        unit = M.unit_name({"name": local.name})
        stdout = f"2057 fossor 3.3 491 /usr/bin/script -qfec /opt/fossor/miners/srbminer/3.8.3/srbminer_compute ... {unit}"

        profiles = active_profiles(db, dell, stdout)
        ids = [p.id for p in profiles]
        assert ids == [local.id], f"seul le profil de la machine doit rester : {ids}"

        owned = profile_devices(db, dell, local)
        assert [d.id for d in owned] == [gpu.id]

        stats = {"devices": [{"kind": "gpu", "pci_bus": "08:00.0", "hashrate_hs": None}]}
        stats = _apply_profile_api(stats, local)
        assert stats["api_port"] == 21373, "la collecte doit lire le port du profil local"
    finally:
        db.close()
