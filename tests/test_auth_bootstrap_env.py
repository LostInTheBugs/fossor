"""AUTH — la base fait foi ; l'environnement n'amorce qu'une base vide.

Un mot de passe changé dans l'interface ne doit jamais être écrasé par
``FOSSOR_ADMIN_PASSWORD`` / ``FOSSOR_ADMIN_PASSWORD_HASH`` restés dans le
conteneur.  Aucun appel réseau : httpx ASGITransport et base sqlite de test.
"""

from __future__ import annotations

import app.database as database
from app import auth
from app.models import User


def _drop_admin():
    db = database.SessionLocal()
    try:
        db.query(User).delete()
        db.commit()
    finally:
        db.close()


async def test_env_defini_et_mot_de_passe_change_en_base(unauth_client, monkeypatch):
    monkeypatch.setenv("FOSSOR_ADMIN_PASSWORD", "ancien-env")
    monkeypatch.delenv("FOSSOR_ADMIN_PASSWORD_HASH", raising=False)
    db = database.SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        assert admin is not None
        admin.password_hash = auth.hash_password("nouveau-en-base")
        db.commit()
    finally:
        db.close()

    old = await unauth_client.post(
        "/api/login", data={"username": "admin", "password": "ancien-env"}
    )
    assert old.status_code == 401, old.text
    new = await unauth_client.post(
        "/api/login", data={"username": "admin", "password": "nouveau-en-base"}
    )
    assert new.status_code == 200, new.text


async def test_base_vide_env_cree_l_admin(unauth_client, monkeypatch):
    monkeypatch.setenv("FOSSOR_ADMIN_PASSWORD", "amorce")
    monkeypatch.delenv("FOSSOR_ADMIN_PASSWORD_HASH", raising=False)
    _drop_admin()

    response = await unauth_client.post(
        "/api/login", data={"username": "admin", "password": "amorce"}
    )
    assert response.status_code == 200, response.text
    db = database.SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        assert admin is not None
        assert auth.verify_password("amorce", admin.password_hash)
    finally:
        db.close()


async def test_hash_env_amorce_base_vide(unauth_client, monkeypatch):
    monkeypatch.delenv("FOSSOR_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("FOSSOR_ADMIN_PASSWORD_HASH", auth.hash_password("par-hash"))
    _drop_admin()

    response = await unauth_client.post(
        "/api/login", data={"username": "admin", "password": "par-hash"}
    )
    assert response.status_code == 200, response.text


def test_ensure_admin_initialise_depuis_env_hash(monkeypatch):
    monkeypatch.setenv("FOSSOR_ADMIN_PASSWORD_HASH", auth.hash_password("init-hash"))
    monkeypatch.setenv("FOSSOR_ADMIN_PASSWORD", "init-clair")
    _drop_admin()

    database._ensure_admin()

    db = database.SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        assert admin is not None
        assert auth.verify_password("init-hash", admin.password_hash)
        assert not auth.verify_password("init-clair", admin.password_hash)
        # Un second passage ne touche pas au mot de passe existant.
        admin.password_hash = auth.hash_password("change-plus-tard")
        db.commit()
    finally:
        db.close()
    database._ensure_admin()
    db = database.SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        assert auth.verify_password("change-plus-tard", admin.password_hash)
    finally:
        db.close()
