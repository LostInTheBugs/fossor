"""Administration des agents : liste, jeton, approbation, pose en SSH, retrait."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import agent_deploy, agent_server
from app import agent_protocol as P
from app import agents as A
from app.database import get_db
from app.dependencies import require_login
from app.models import Agent, Machine

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _get(db: Session, agent_pk: int) -> Agent:
    agent = db.get(Agent, agent_pk)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent introuvable")
    return agent


def _machine(db: Session, machine_id) -> Machine:
    machine = db.get(Machine, machine_id) if isinstance(machine_id, int) else None
    if machine is None:
        raise HTTPException(status_code=404, detail="Machine introuvable")
    if (machine.machine_kind or "host") != "host":
        raise HTTPException(status_code=400, detail="Un ASIC ne peut pas recevoir d'agent.")
    return machine


def _fingerprint(db: Session) -> str:
    """Empreinte du certificat ; refuse si aucun agent ne pourrait se connecter."""
    state = agent_server.state()
    if not state["listening"]:
        raise HTTPException(status_code=409, detail=f"Fossor n'écoute pas les agents : {state['error']}")
    return agent_server.fingerprint(db)


@router.get("")
def list_agents(db: Session = Depends(get_db), _user=Depends(require_login)):
    from app.agent_bundle import bundle

    state = agent_server.state()
    fingerprint = agent_server.fingerprint(db) if state["listening"] else ""
    rows = db.query(Agent).filter(Agent.status != "revoked").order_by(Agent.id).all()
    return {
        "server": {"listening": state["listening"], "error": state["error"], "port": state["port"]},
        "bundle_sha256": bundle()[1],
        "agents": [A.to_dict(agent, fingerprint) for agent in rows],
    }


@router.post("/token")
def create_token(data: dict | None = None, db: Session = Depends(get_db), user=Depends(require_login)):
    """Jeton à usage unique, montré une seule fois."""
    machine_id = (data or {}).get("machine_id")
    machine = _machine(db, machine_id) if machine_id is not None else None
    token = A.create_token(db, _fingerprint(db), machine.id if machine else None)
    A.audit(db, "agent-token", machine.name if machine else "nouvelle machine", actor=user,
            machine_id=machine.id if machine else None)
    db.commit()
    return {"token": token, "expires_in_s": int(A.TOKEN_TTL.total_seconds())}


@router.post("/{agent_pk}/approve")
def approve(agent_pk: int, data: dict | None = None, db: Session = Depends(get_db), user=Depends(require_login)):
    agent = _get(db, agent_pk)
    if agent.status != "pending":
        raise HTTPException(status_code=409, detail="Cet agent n'est pas en attente.")
    data = data or {}
    machine = _machine(db, data["machine_id"]) if data.get("machine_id") is not None else None
    try:
        machine = A.approve(db, agent, machine=machine, name=str(data.get("name") or "").strip(), actor=user)
    except A.AgentRefused as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return {"ok": True, "machine_id": machine.id, "machine": machine.name}


@router.post("/{agent_pk}/revoke")
def revoke(agent_pk: int, db: Session = Depends(get_db), user=Depends(require_login)):
    A.revoke(db, _get(db, agent_pk), actor=user)
    return {"ok": True}


@router.post("/{agent_pk}/detect")
def detect(agent_pk: int, db: Session = Depends(get_db), _user=Depends(require_login)):
    """Demande une nouvelle détection du matériel, jointe à un prochain relevé."""
    agent = _get(db, agent_pk)
    if agent.status != "approved":
        raise HTTPException(status_code=409, detail="Agent non approuvé.")
    agent.want_detect = True
    db.commit()
    return {"ok": True}


@router.post("/machines/{machine_id}/install")
async def install(machine_id: int, data: dict, db: Session = Depends(get_db), user=Depends(require_login)):
    """Pose l'agent en SSH, puis attend son premier relevé."""
    machine = _machine(db, machine_id)
    server = str(data.get("server") or "").strip()
    if not P.SERVER_RE.match(server):
        raise HTTPException(status_code=400, detail="Adresse du serveur Fossor invalide.")
    token = A.create_token(db, _fingerprint(db), machine.id)
    try:
        await agent_deploy.install(machine, server, agent_server.public_port(), token, user)
    except Exception as exc:
        message = str(exc)[:400] or "échec inconnu"
        A.audit(db, "agent-install", machine.name, actor=user, result="fail", output=message, machine_id=machine_id)
        db.commit()
        return {"ok": False, "error": message}
    A.audit(db, "agent-install", machine.name, actor=user, machine_id=machine_id)
    db.commit()
    for _ in range(agent_deploy.FIRST_REPORT_TIMEOUT):
        db.expire_all()
        agent = db.query(Agent).filter(Agent.machine_id == machine_id, Agent.status == "approved").first()
        if agent is not None and agent.last_report_at:
            return {"ok": True, "first_report": True}
        db.rollback()  # rend la lecture : l'agent écrit pendant l'attente
        await asyncio.sleep(1)
    return {"ok": True, "first_report": False}


@router.post("/machines/{machine_id}/uninstall")
async def uninstall(machine_id: int, db: Session = Depends(get_db), user=Depends(require_login)):
    machine = _machine(db, machine_id)
    try:
        await agent_deploy.uninstall(machine, user)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:400] or "échec inconnu"}
    for agent in db.query(Agent).filter(Agent.machine_id == machine_id, Agent.status == "approved").all():
        A.revoke(db, agent, actor=user)
    return {"ok": True}
