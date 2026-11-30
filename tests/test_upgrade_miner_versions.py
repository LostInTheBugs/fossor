"""Mise à niveau d'une base 048 vers le schéma des mises à jour de mineurs.

La 048 ne connaît ni ``miner_versions`` ni ``miner_update_runs``.  Les deux
tables sont ajoutées par le modèle (``create_all``) : ce fichier bâtit une base
048 réelle, la remplit, puis la fait démarrer avec le code courant.  Aucune
donnée de production, aucune adresse réelle (RFC 5737).
"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import app.database as database
from app.models import Base, Machine, MinerProfile

TS = "2026-11-01T00:00:00+00:00"
NEW_TABLES = ("miner_versions", "miner_update_runs")


def _point_at(path, monkeypatch):
    if database.engine is not None:
        database.engine.dispose()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    database._db_url = None
    database._lazy._engine = None
    database._lazy._session_factory = None
    database.engine = database._make_engine()
    database.SessionLocal = database._make_session()


@pytest.fixture(autouse=True)
def _restore_engine():
    engine_before = database.engine
    session_before = database.SessionLocal
    url_before = database._db_url
    yield
    database.engine.dispose()
    database.engine = engine_before
    database.SessionLocal = session_before
    database._db_url = url_before
    database._lazy._engine = engine_before
    database._lazy._session_factory = session_before


def _build_048(tmp_path):
    """Schéma complet moins les deux tables neuves, avec des données."""
    path = tmp_path / "fossor-048.db"
    plain = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=plain)
    with plain.begin() as conn:
        for table in NEW_TABLES:
            conn.execute(text(f"DROP TABLE {table}"))
    session = Session(plain)
    try:
        session.add(
            MinerProfile(
                uuid="p-048",
                name="Rig SRB",
                coin="PRL",
                wallet="demowallet000000000000000000000000000000",
                pool="stratum+tcp://pool.exemple.tld:3360",
                software="srbminer",
                binary_url="https://example.invalid/a.tar.gz",
                sha256="c" * 64,
                binary_path="srbminer_compute",
                version="3.8.3",
                cmdline="srbminer_compute --pool {pool}",
                api_port=18082,
                execution_mode="host",
                enabled=True,
            )
        )
        session.add(
            Machine(
                uuid="m-048",
                name="rig-048",
                host="192.0.2.48",
                ssh_port=22,
                ssh_user="fossor",
                auth_type="fossor_key",
                enabled=True,
            )
        )
        session.commit()
    finally:
        session.close()
    plain.dispose()
    return path


def test_base_048_gagne_les_tables_de_mise_a_jour_sans_perdre_ses_donnees(tmp_path, monkeypatch):
    path = _build_048(tmp_path)
    _point_at(path, monkeypatch)
    database.init_db()
    database.engine.dispose()

    conn = sqlite3.connect(path)
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert set(NEW_TABLES) <= tables
        assert conn.execute("SELECT COUNT(*) FROM miner_profiles").fetchone()[0] == 1
        assert conn.execute("SELECT version FROM miner_profiles").fetchone()[0] == "3.8.3"
        assert conn.execute("SELECT COUNT(*) FROM machines").fetchone()[0] == 1
    finally:
        conn.close()

    from app.models import MinerVersion

    db = database.SessionLocal()
    try:
        db.add(MinerVersion(profile_id=1, software="srbminer", version="3.8.4"))
        db.commit()
        assert db.query(MinerVersion).count() == 1
    finally:
        db.close()
