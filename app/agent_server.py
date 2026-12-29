"""Écoute HTTPS réservée aux agents, sur son propre port (8009).

Une petite application à part : l'interface et l'API d'administration ne sont
pas joignables par ce port. Le certificat est auto-signé, créé une fois et gardé
en base (clé chiffrée par la clé maître) ; les agents en épinglent l'empreinte.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import socket
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import agent_protocol as P
from app import agents as A
from app.database import get_db

logger = logging.getLogger("fossor.agents")

KEY_SETTING = "agent_tls_key"
CERT_SETTING = "agent_tls_cert"
ENROLL_MAX_BODY = 8 * 1024

agent_app = FastAPI(title="Fossor agents", docs_url=None, redoc_url=None, openapi_url=None)

_server: "_Server | None" = None
_task: asyncio.Task | None = None
_state: dict[str, Any] = {"listening": False, "error": "écoute non démarrée"}


# ── Certificat ────────────────────────────────────────────────────────
def _generate() -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fossor-agents")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365 * 20))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


def ensure_certificate(db: Session) -> tuple[str, str]:
    """``(clé PEM, certificat PEM)``, créés au premier appel.

    Une clé illisible (clé maître changée) lève une erreur : la remplacer en
    silence couperait tous les agents déjà installés.
    """
    from app.ai_config import get_setting, set_setting
    from app.secrets import decrypt_secret, encrypt_secret

    stored_key, stored_cert = get_setting(db, KEY_SETTING, None), get_setting(db, CERT_SETTING, None)
    if stored_key and stored_cert:
        return decrypt_secret(stored_key), stored_cert
    key_pem, cert_pem = _generate()
    set_setting(db, KEY_SETTING, encrypt_secret(key_pem))
    set_setting(db, CERT_SETTING, cert_pem)
    db.commit()
    return key_pem, cert_pem


def fingerprint(db: Session) -> str:
    import ssl

    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(ensure_certificate(db)[1])).hexdigest()


# ── Lecture bornée ────────────────────────────────────────────────────
async def _body(request: Request, limit: int) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Envoi trop volumineux")
        chunks.append(chunk)
    return b"".join(chunks)


def _json(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Envoi illisible")
    return value


def _gunzip(raw: bytes, limit: int = P.MAX_REPORT) -> bytes:
    engine = zlib.decompressobj(31)
    try:
        out = engine.decompress(raw, limit)
    except zlib.error:
        raise HTTPException(status_code=400, detail="Envoi illisible")
    if not engine.eof:
        raise HTTPException(status_code=413, detail="Relevé trop volumineux ou tronqué")
    return out


def _agent(request: Request, db: Session = Depends(get_db)):
    agent = A.authenticate(db, request.headers.get("authorization") or "")
    if agent is None:
        raise HTTPException(status_code=401, detail="Agent inconnu")
    return agent


def _not_approved(agent) -> JSONResponse | None:
    if agent.status == "approved" and agent.machine_id:
        return None
    return JSONResponse({"status": agent.status}, status_code=403)


# ── Routes ────────────────────────────────────────────────────────────
@agent_app.get("/agent/fossor-agent.pyz")
def download():
    from app.agent_bundle import bundle

    return Response(bundle()[0], media_type="application/octet-stream")


@agent_app.post("/agent/v1/enroll")
async def enroll(request: Request, db: Session = Depends(get_db)):
    data = _json(await _body(request, ENROLL_MAX_BODY))
    try:
        agent = A.enroll(db, data, request.client.host if request.client else "")
    except A.AgentRefused as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return {"status": agent.status}


@agent_app.get("/agent/v1/config")
def config(agent=Depends(_agent), db: Session = Depends(get_db)):
    return _not_approved(agent) or A.configuration(db, agent)


@agent_app.post("/agent/v1/report")
async def report(request: Request, agent=Depends(_agent), db: Session = Depends(get_db)):
    refusal = _not_approved(agent)
    if refusal is not None:
        return refusal
    raw = await _body(request, P.MAX_BODY)
    if (request.headers.get("content-encoding") or "").lower() == "gzip":
        raw = _gunzip(raw)
    try:
        age = float(request.headers.get("x-fossor-age") or 0)
        if age != age:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Âge du relevé invalide")
    try:
        data = A.validate_report(_json(raw))
    except A.AgentRefused as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return await A.receive(db, agent, data, age, request.headers.get("x-fossor-agent") or "")


# ── Écoute ────────────────────────────────────────────────────────────
class _Server(uvicorn.Server):
    """Second serveur du même processus : les signaux restent au premier."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def listen_host() -> str:
    """``FOSSOR_AGENT_LISTEN`` : adresse d'écoute, ``off`` pour désactiver."""
    return (os.environ.get("FOSSOR_AGENT_LISTEN") or "0.0.0.0").strip()


def inner_port() -> int:
    return P.DEFAULT_PORT


def public_port() -> int:
    """Port vu des machines (celui que Compose publie)."""
    try:
        return int(os.environ.get("FOSSOR_AGENT_PORT") or P.DEFAULT_PORT)
    except ValueError:
        return P.DEFAULT_PORT


def state() -> dict[str, Any]:
    return {**_state, "port": public_port()}


def _load_config() -> uvicorn.Config:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        key_pem, cert_pem = ensure_certificate(db)
    finally:
        db.close()
    # ``ssl`` ne lit la clé que dans un fichier : dossier privé, effacé aussitôt.
    with tempfile.TemporaryDirectory(prefix="fossor-agent-") as folder:
        paths = {}
        for name, text in (("key", key_pem), ("cert", cert_pem)):
            paths[name] = os.path.join(folder, name)
            with open(paths[name], "w") as handle:
                handle.write(text)
        config = uvicorn.Config(
            agent_app, ssl_keyfile=paths["key"], ssl_certfile=paths["cert"], lifespan="off",
            log_config=None, access_log=False, server_header=False, limit_concurrency=100,
            timeout_keep_alive=15,
        )
        config.load()
    return config


async def start(port: int | None = None) -> None:
    """Démarre l'écoute. Un échec est affiché, il n'arrête jamais Fossor."""
    global _server, _task
    host = listen_host()
    if host.lower() in ("off", "none", "0"):
        _state.update(listening=False, error="écoute désactivée (FOSSOR_AGENT_LISTEN)")
        return
    if _task is not None and not _task.done():
        return
    try:
        config = _load_config()
        # Ouvert ici : uvicorn quitterait tout le processus sur un port occupé.
        sock = socket.create_server((host, inner_port() if port is None else port), backlog=128)
    except Exception as exc:
        logger.error("écoute des agents impossible : %s", exc)
        _state.update(listening=False, error=f"écoute impossible : {exc}")
        return
    _server = _Server(config)
    _task = asyncio.create_task(_server.serve(sockets=[sock]))
    _state.update(listening=True, error="", bound_port=sock.getsockname()[1])
    logger.info("agents : écoute HTTPS sur %s:%s", host, sock.getsockname()[1])


async def stop() -> None:
    global _server, _task
    if _server is not None and _task is not None:
        _server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(_task, timeout=5)
    _server = _task = None
    _state.update(listening=False, error="écoute arrêtée")
