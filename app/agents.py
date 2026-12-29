"""Agents installés sur les machines : inscription, approbation, relevés.

Un agent ouvre lui-même la connexion et pousse ses relevés ; Fossor les fait
passer par la même analyse que la collecte SSH (:mod:`app.collector`). Tant
qu'un agent parle, sa machine n'est plus relevée en SSH. S'il se tait, la
collecte SSH reprend.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import secrets
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app import agent_protocol as P
from app.models import Agent, AgentToken, AuditLog, Device, Machine, MachineStatus, MinerProfile

logger = logging.getLogger("fossor.agents")

TOKEN_TTL = timedelta(minutes=15)
PENDING_TTL = timedelta(hours=24)
MAX_PENDING = 20
SILENCE_MIN_S = 180
#: Au-delà, un relevé complète l'historique sans toucher à l'état actuel.
LATE_S = 150
MAX_AGE_S = 24 * 3600

#: Après un redémarrage de Fossor, laisse aux agents le temps de se manifester.
_started_at = datetime.now(timezone.utc)
_seen_reports: "OrderedDict[str, None]" = OrderedDict()
SEEN_MAX = 20_000


class AgentRefused(ValueError):
    """Demande refusée ; le message est affichable."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def audit(db: Session, action: str, ref: str, *, actor: str = "agent", result: str = "ok",
          output: str = "", machine_id: int | None = None) -> None:
    db.add(AuditLog(action=action[:50], actor=actor, object_ref=ref[:255], result=result,
                    output=output[:500], machine_id=machine_id))


# ── Relevé reçu, vu comme une source de collecte ──────────────────────
class ReportSource:
    """Présente un relevé d'agent sous la forme attendue par le collecteur."""

    def __init__(self, report: dict[str, Any], detect_requested: bool = False):
        self.report = report
        self.detect_requested = detect_requested

    def _text(self, key: str) -> str:
        value = self.report.get(key)
        return value if isinstance(value, str) else ""

    @property
    def has_detection(self) -> bool:
        # Une détection vide marquerait tout le matériel absent.
        detected = self.detect_hw()
        return bool((detected.get("cpu") or {}).get("model") or detected.get("gpus"))

    def collect_stats(self) -> dict[str, Any]:
        return {"ok": True, "stdout": self._text("collect")}

    def collect_cpu(self) -> dict[str, Any]:
        text = self._text("cpu")
        return {"ok": bool(text), "stdout": text, "error": "" if text else "sonde CPU absente du relevé"}

    def miner_api(self, port: int) -> str:
        apis = self.report.get("apis")
        value = apis.get(str(int(port))) if isinstance(apis, dict) else None
        return value if isinstance(value, str) else ""

    def detect_hw(self) -> dict[str, Any]:
        from app.hw_parser import parse_detect_hw

        return {"ok": True, **parse_detect_hw(self._text("detect"))}


# ── Jetons et inscription ─────────────────────────────────────────────
def create_token(db: Session, fingerprint: str, machine_id: int | None = None) -> str:
    db.query(AgentToken).filter(AgentToken.expires_at < _now().isoformat()).delete()
    secret = secrets.token_urlsafe(32)
    db.add(AgentToken(
        token_sha256=P.sha256_hex(secret),
        expires_at=(_now() + TOKEN_TTL).isoformat(),
        machine_id=machine_id,
    ))
    db.commit()
    return P.make_token(secret, fingerprint)


def _consume_token(db: Session, secret: str) -> AgentToken:
    digest = P.sha256_hex(secret)
    row = db.get(AgentToken, digest)
    if row is None or row.expires_at < _now().isoformat():
        raise AgentRefused("Jeton d'installation inconnu, déjà utilisé ou expiré.", 403)
    db.expunge(row)
    # La suppression décide : deux demandes simultanées ne passent pas toutes deux.
    if db.query(AgentToken).filter(AgentToken.token_sha256 == digest).delete() != 1:
        raise AgentRefused("Jeton d'installation déjà utilisé.", 403)
    return row


def _clean(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    return re.sub(r"[^A-Za-z0-9._:-]", "", text)[:limit]


def _address(*candidates: Any) -> str:
    for value in candidates:
        try:
            return str(ipaddress.ip_address(str(value)))
        except ValueError:
            continue
    return ""


def enroll(db: Session, data: dict[str, Any], peer: str = "") -> Agent:
    agent_id, secret_sha256 = data.get("agent_id"), data.get("secret_sha256")
    if not (isinstance(agent_id, str) and P.AGENT_ID_RE.match(agent_id)):
        raise AgentRefused("Identifiant d'agent invalide.")
    if not (isinstance(secret_sha256, str) and P.HEX64_RE.match(secret_sha256)):
        raise AgentRefused("Secret d'agent invalide.")
    if db.query(Agent).filter(Agent.agent_id == agent_id).first():
        raise AgentRefused("Agent déjà inscrit.", 409)

    token = data.get("token")
    grant = _consume_token(db, token) if isinstance(token, str) and token else None
    if grant is None:
        limit = (_now() - PENDING_TTL).isoformat()
        db.query(Agent).filter(Agent.status == "pending", Agent.created_at < limit).delete()
        if db.query(Agent).filter(Agent.status == "pending").count() >= MAX_PENDING:
            raise AgentRefused("Trop de demandes en attente dans Fossor.", 429)

    os_kind = data.get("os_kind")
    agent = Agent(
        agent_id=agent_id,
        secret_sha256=secret_sha256,
        hostname=_clean(data.get("hostname"), 100),
        address=_address(data.get("address"), peer),
        os_kind=os_kind if os_kind in ("hiveos", "ubuntu") else "other",
        version=_clean(data.get("version"), 40),
    )
    db.add(agent)
    db.flush()
    audit(db, "agent-enroll", agent.hostname or agent_id, output=f"adresse {agent.address or '?'}")
    if grant is not None:
        machine = db.get(Machine, grant.machine_id) if grant.machine_id else None
        if grant.machine_id and machine is None:
            raise AgentRefused("La machine de ce jeton n'existe plus.", 409)
        approve(db, agent, machine=machine, actor="agent")
    db.commit()
    return agent


def _unique_name(db: Session, wanted: str) -> str:
    base = (wanted or "machine")[:60]
    name, number = base, 2
    while db.query(Machine).filter(Machine.name == name).first():
        name, number = f"{base}-{number}", number + 1
    return name


def approve(db: Session, agent: Agent, *, machine: Machine | None = None, name: str = "",
            actor: str = "fred") -> Machine:
    """Rattache l'agent à *machine*, ou crée la machine qu'il décrit."""
    from app.validation import validate_machine_payload

    if agent.status == "revoked":
        raise AgentRefused("Agent révoqué : réinstallez-le sur la machine.", 409)
    if machine is not None and (machine.machine_kind or "host") != "host":
        raise AgentRefused("Un ASIC ne peut pas recevoir d'agent.")
    if machine is None:
        if name and db.query(Machine).filter(Machine.name == name).first():
            raise AgentRefused("Une machine porte déjà ce nom.", 409)
        fields = validate_machine_payload({
            "name": name or _unique_name(db, agent.hostname),
            "host": agent.address or agent.hostname,
        })
        # Aucun accès SSH : « provision_pending » interdit toute tentative tant
        # que la machine n'a pas été préparée.
        machine = Machine(**fields, os_kind=agent.os_kind)
        db.add(machine)
        db.flush()
    db.query(Agent).filter(
        Agent.machine_id == machine.id, Agent.status == "approved", Agent.id != agent.id
    ).update({"status": "revoked"})
    agent.machine_id = machine.id
    agent.status = "approved"
    agent.approved_at = _now().isoformat()
    audit(db, "agent-approve", machine.name, actor=actor, machine_id=machine.id,
          output=f"agent {agent.hostname} ({agent.address})")
    db.commit()
    return machine


def revoke(db: Session, agent: Agent, actor: str = "fred") -> None:
    agent.status = "revoked"
    audit(db, "agent-revoke", agent.hostname or agent.agent_id, actor=actor, machine_id=agent.machine_id)
    db.commit()


def detach_machine(db: Session, machine_id: int) -> None:
    """Machine supprimée : SQLite peut réattribuer son numéro à une autre."""
    db.query(Agent).filter(Agent.machine_id == machine_id).update({"status": "revoked", "machine_id": None})
    db.query(AgentToken).filter(AgentToken.machine_id == machine_id).delete()


def authenticate(db: Session, header: str) -> Agent | None:
    scheme, _, value = (header or "").partition(" ")
    agent_id, _, secret = value.strip().partition(".")
    if scheme.lower() != "bearer" or not P.AGENT_ID_RE.match(agent_id) or not secret:
        return None
    agent = db.query(Agent).filter(Agent.agent_id == agent_id).first()
    digest = P.sha256_hex(secret)
    if agent is None or not secrets.compare_digest(digest, agent.secret_sha256):
        return None
    return agent


# ── Échanges avec un agent approuvé ───────────────────────────────────
def configuration(db: Session, agent: Agent) -> dict[str, Any]:
    """Ce que Fossor demande à l'agent : une cadence et des lectures, jamais une commande."""
    from app.collector import collect_interval

    ports: list[int] = []
    for (value,) in db.query(MinerProfile.api_port).filter(MinerProfile.api_port.isnot(None)).distinct():
        if isinstance(value, int) and 1 <= value <= 65535:
            ports.append(value)
    has_devices = (
        db.query(Device).filter(Device.machine_id == agent.machine_id, Device.present == True).count()  # noqa: E712
        > 0
    )
    interval = collect_interval()
    return {
        "status": "approved",
        "interval": interval if interval > 0 else 60,
        "api_ports": sorted(ports)[: P.MAX_API_PORTS],
        "detect": bool(agent.want_detect) or not has_devices,
    }


def validate_report(report: Any) -> dict[str, Any]:
    if not isinstance(report, dict) or report.get("v") != P.PROTOCOL:
        raise AgentRefused("Version de relevé non prise en charge : mettez l'agent à jour.")
    if not isinstance(report.get("id"), str) or not re.match(r"^[0-9a-f]{8,64}$", report["id"]):
        raise AgentRefused("Relevé sans identifiant.")
    if not isinstance(report.get("collect"), str) or "### UPTIME" not in report["collect"]:
        raise AgentRefused("Relevé incomplet.")
    return report


async def receive(db: Session, agent: Agent, report: dict[str, Any], age_s: float, version: str = "") -> dict[str, Any]:
    """Enregistre un relevé ; un envoi répété n'est compté qu'une fois."""
    from app import collector

    key = f"{agent.agent_id}:{report['id']}"
    if key in _seen_reports:
        return configuration(db, agent)
    _seen_reports[key] = None
    while len(_seen_reports) > SEEN_MAX:
        _seen_reports.popitem(last=False)

    age_s = max(0.0, age_s)
    if age_s > MAX_AGE_S:
        return configuration(db, agent)
    late = age_s > LATE_S
    source = ReportSource(report, detect_requested=bool(agent.want_detect))
    machine_id = agent.machine_id
    if version:
        agent.version = _clean(version, 40)
    if not late:
        # Avant l'analyse : la collecte SSH ne doit pas doubler ce relevé.
        agent.last_report_at = _now().isoformat()
        if source.has_detection:
            agent.want_detect = False
    db.commit()
    result = await collector.collect_machine(
        machine_id, source=source, ts=(_now() - timedelta(seconds=age_s)).isoformat(), late=late
    )
    if result.get("error"):
        logger.warning("relevé de l'agent %s non enregistré : %s", agent.hostname, result["error"])
    db.refresh(agent)
    return configuration(db, agent)


# ── État, vu par la collecte et par l'écran ───────────────────────────
def silence_limit_s() -> int:
    from app.collector import collect_interval

    return max(SILENCE_MIN_S, 3 * max(collect_interval(), 0))


def is_silent(agent: Agent) -> bool:
    marks = [_started_at]
    for value in (agent.last_report_at, agent.approved_at):
        if value:
            marks.append(datetime.fromisoformat(value))
    return (_now() - max(marks)).total_seconds() > silence_limit_s()


def covered_round(machine_id: int) -> dict[str, Any] | None:
    """Résultat du tour de collecte si l'agent couvre la machine, sinon ``None``.

    ``None`` laisse la collecte SSH se faire : pas d'agent, ou agent silencieux.
    """
    from app import collector
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        agent = db.query(Agent).filter(Agent.machine_id == machine_id, Agent.status == "approved").first()
        if agent is None:
            return None
        machine = db.get(Machine, machine_id)
        if machine is None:
            return None
        if not is_silent(agent):
            status = db.query(MachineStatus).filter(MachineStatus.machine_uuid == machine.uuid).first()
            return {"machine_id": machine_id, "name": machine.name, "agent": True,
                    "online": bool(status and status.online)}
        if str(machine.auth_type) != "provision_pending":
            return None
        error = "Agent silencieux, et aucun accès SSH de secours sur cette machine"
        collector._store_offline(db, machine, error, collector._now())
        return {"machine_id": machine_id, "name": machine.name, "agent": True, "online": False, "error": error}
    finally:
        db.close()


def to_dict(agent: Agent, fingerprint: str = "") -> dict[str, Any]:
    from app.config_io import app_version

    data = {
        "id": agent.id,
        "status": agent.status,
        "machine_id": agent.machine_id,
        "hostname": agent.hostname,
        "address": agent.address,
        "os_kind": agent.os_kind,
        "version": agent.version,
        "outdated": agent.status == "approved" and agent.version != app_version(),
        "created_at": agent.created_at,
        "last_report_at": agent.last_report_at,
        "silent": agent.status == "approved" and is_silent(agent),
    }
    if agent.status == "pending" and fingerprint:
        data["code"] = P.pairing_code(fingerprint, agent.agent_id, agent.secret_sha256)
    return data
