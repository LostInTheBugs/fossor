"""PROPOSITIONS — une donnée manquante ne contourne pas freshness / part réseau."""

from __future__ import annotations

import uuid

from app import rules as R
from app.database import SessionLocal
from app.models import Device, Machine, MinerProfile, Rule


def _seed(db):
    db.expire_on_commit = False
    machine = Machine(
        uuid=str(uuid.uuid4()),
        name="rig-test",
        host="10.99.0.7",
        ssh_user="tester",
        auth_type="password",
        usage="both",
        enabled=True,
    )
    db.add(machine)
    db.commit()
    device = Device(
        uuid=str(uuid.uuid4()),
        machine_id=machine.id,
        kind="gpu",
        index=0,
        vendor="Test",
        model="Carte test",
        present=True,
        enabled_for_mining=True,
        role="default_and_spec",
    )
    profile = MinerProfile(
        uuid=str(uuid.uuid4()),
        name="Profil NEB",
        coin="NEB",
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
    return device, profile


def _proposal(device, profile, candidate):
    return R.ProposalIn(
        coin="NEB",
        profile_id=profile.id,
        device_uuids=[device.uuid],
        start_at="2026-11-20T10:00:00+00:00",
        end_at="2026-11-21T10:00:00+00:00",
        execution_mode="host",
        note="test",
        candidate=candidate,
    )


def _codes(verdict):
    return {reason["code"] for reason in verdict["reasons"]}


def _run(candidate, toggle_rule=None):
    db = SessionLocal()
    try:
        device, profile = _seed(db)
        if toggle_rule:
            db.query(Rule).filter(Rule.id == toggle_rule).update({"enabled": False})
            db.commit()
        verdict = R.validate_proposal(db, _proposal(device, profile, candidate))
        return verdict
    finally:
        db.close()


def test_freshness_active_champ_absent_refuse():
    verdict = _run({"network_share_pct": 1.5})
    assert verdict["ok"] is False
    assert "candidate_age_missing" in _codes(verdict)
    assert any("fenêtre de fraîcheur" in r["message"] for r in verdict["reasons"])


def test_freshness_active_champ_present_conforme_accepte():
    verdict = _run({"age_hours": 5, "network_share_pct": 1.5})
    assert verdict["ok"] is True, verdict["reasons"]
    assert "candidate_age_missing" not in _codes(verdict)


def test_freshness_active_champ_present_hors_limite_refuse():
    verdict = _run({"age_hours": 200, "network_share_pct": 1.5})
    assert verdict["ok"] is False
    assert "candidate_stale" in _codes(verdict)


def test_freshness_inactive_champ_absent_accepte():
    verdict = _run({"network_share_pct": 1.5}, toggle_rule="freshness")
    assert verdict["ok"] is True, verdict["reasons"]
    assert "candidate_age_missing" not in _codes(verdict)


def test_part_reseau_active_champ_absent_refuse():
    verdict = _run({"age_hours": 5})
    assert verdict["ok"] is False
    assert "network_share_missing" in _codes(verdict)
    assert any("part réseau max" in r["message"] for r in verdict["reasons"])


def test_part_reseau_active_champ_present_conforme_accepte():
    verdict = _run({"age_hours": 5, "network_share_pct": 5})
    assert verdict["ok"] is True, verdict["reasons"]


def test_part_reseau_active_champ_present_hors_limite_refuse():
    verdict = _run({"age_hours": 5, "network_share_pct": 50})
    assert verdict["ok"] is False
    assert "network_share_too_high" in _codes(verdict)


def test_part_reseau_inactive_champ_absent_accepte():
    verdict = _run({"age_hours": 5}, toggle_rule="max_network_share")
    assert verdict["ok"] is True, verdict["reasons"]
    assert "network_share_missing" not in _codes(verdict)
