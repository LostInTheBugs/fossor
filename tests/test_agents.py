"""Agents : inscription, approbation, relevés poussés et reprise SSH."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import agent_protocol as P

ROOT = Path(__file__).resolve().parent.parent
FP = "ab" * 32

COLLECT = """### HIVE_STAT
### HIVE_GPU
### NVSMI
0, 00000000:01:00.0, 61, 142.50, 55, 99
### PS_MINERS
USER       PID %CPU ELAPSED COMMAND
miner     4242 12.0    3600 /opt/srbminer/SRBMiner-MULTI --algorithm pearlhash --pool stratum+tcp://pool.example:3333 --api-enable --api-port 21550
### PROC_UNIT
### UPTIME
86400.00 1000.00
"""
DETECT = (ROOT / "tests" / "fixtures" / "detect_hw_ubuntu_kvm.txt").read_text()


def load_agent():
    spec = importlib.util.spec_from_file_location("fossor_agent", ROOT / "agent" / "fossor_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db():
    from app import agents
    from app.database import SessionLocal

    agents._seen_reports.clear()
    session = SessionLocal()
    yield session
    session.close()


@pytest.fixture
def door():
    """L'écoute des agents, sans réseau."""
    from app.agent_server import agent_app

    return AsyncClient(transport=ASGITransport(app=agent_app), base_url="https://fossor")


def seed_machine(db, name="rig-a", auth_type="fossor_key"):
    from app.models import Machine

    machine = Machine(name=name, host="192.0.2.10", ssh_user="fossor", auth_type=auth_type, usage="both")
    db.add(machine)
    db.commit()
    return machine


def identity(token="", **extra):
    secret = "s" * 43
    agent_id = extra.pop("agent_id", "a" * 32)
    body = {
        "agent_id": agent_id, "secret_sha256": P.sha256_hex(secret), "hostname": "rig-neuf",
        "address": "192.0.2.77", "os_kind": "ubuntu", "version": "2026.12.005", "token": token, **extra,
    }
    return body, {"Authorization": f"Bearer {agent_id}.{secret}"}


def report(**extra):
    return {"v": 1, "id": "0123456789abcdef", "collect": COLLECT, "cpu": "", "apis": {}, "detect": DETECT, **extra}


async def send(door, headers, body, age=0.0):
    return await door.post(
        "/agent/v1/report", content=gzip.compress(json.dumps(body).encode()),
        headers={**headers, "Content-Encoding": "gzip", "X-Fossor-Age": str(age)},
    )


# ── Inscription ───────────────────────────────────────────────────────
async def test_sans_jeton_l_agent_attend_l_approbation(client, door, db, monkeypatch):
    from app import agent_server
    from app.models import Agent, Machine

    monkeypatch.setitem(agent_server._state, "listening", True)
    body, auth = identity()
    assert (await door.post("/agent/v1/enroll", json=body)).json() == {"status": "pending"}
    refused = await send(door, auth, report())
    assert refused.status_code == 403 and refused.json()["status"] == "pending"
    assert db.query(Machine).count() == 0

    listed = (await client.get("/api/agents")).json()["agents"][0]
    assert listed["code"] == P.pairing_code(
        agent_server.fingerprint(db), body["agent_id"], body["secret_sha256"]
    )
    done = await client.post(f"/api/agents/{listed['id']}/approve", json={})
    assert done.json()["machine"] == "rig-neuf"
    machine = db.query(Machine).one()
    assert (machine.host, machine.auth_type, machine.os_kind) == ("192.0.2.77", "provision_pending", "ubuntu")
    assert (await send(door, auth, report())).status_code == 200
    db.expire_all()
    assert db.query(Agent).one().last_report_at


async def test_jeton_a_usage_unique_rattache_a_la_machine(door, db):
    from app import agents
    from app.models import Agent

    machine = seed_machine(db)
    secret, fingerprint = P.parse_token(agents.create_token(db, FP, machine.id))
    assert fingerprint == FP
    body, _ = identity(secret)
    assert (await door.post("/agent/v1/enroll", json=body)).json() == {"status": "approved"}
    assert db.query(Agent).one().machine_id == machine.id
    again, _ = identity(secret, agent_id="b" * 32)
    assert (await door.post("/agent/v1/enroll", json=again)).status_code == 403


async def test_jeton_expire(door, db):
    from app import agents
    from app.models import AgentToken

    secret, _ = P.parse_token(agents.create_token(db, FP))
    db.query(AgentToken).update({"expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
    db.commit()
    body, _ = identity(secret)
    assert (await door.post("/agent/v1/enroll", json=body)).status_code == 403


async def test_demandes_en_attente_bornees(door):
    from app import agents

    for number in range(agents.MAX_PENDING):
        body, _ = identity(agent_id=f"{number:032x}")
        assert (await door.post("/agent/v1/enroll", json=body)).status_code == 200
    body, _ = identity(agent_id="f" * 32)
    assert (await door.post("/agent/v1/enroll", json=body)).status_code == 429


def test_le_code_change_avec_le_certificat():
    one = P.pairing_code(FP, "a" * 32, "c" * 64)
    assert re.match(r"^[A-Z2-7]{5}-[A-Z2-7]{5}$", one)
    assert one != P.pairing_code("cd" * 32, "a" * 32, "c" * 64)


async def test_remplacer_revoquer_et_supprimer(client, door, db):
    from app import agents
    from app.models import Agent

    machine = seed_machine(db)
    for letter in "ab":
        secret, _ = P.parse_token(agents.create_token(db, FP, machine.id))
        body, auth = identity(secret, agent_id=letter * 32)
        assert (await door.post("/agent/v1/enroll", json=body)).status_code == 200
    statuses = {a.agent_id[0]: a.status for a in db.query(Agent).all()}
    assert statuses == {"a": "revoked", "b": "approved"}
    assert (await client.delete(f"/api/machines/{machine.id}")).status_code == 200
    db.expire_all()
    assert all(a.machine_id is None and a.status == "revoked" for a in db.query(Agent).all())
    assert (await send(door, auth, report())).status_code == 403


async def test_portes_fermees(door, unauth_client, db):
    assert (await door.get("/agent/v1/config")).status_code == 401
    assert (await door.get("/api/machines")).status_code == 404
    assert (await door.get("/")).status_code == 404
    assert (await unauth_client.get("/api/agents")).status_code == 401
    assert (await unauth_client.post("/api/agents/token", json={})).status_code == 401
    body, _ = identity()
    await door.post("/agent/v1/enroll", json=body)
    wrong = {"Authorization": f"Bearer {'a' * 32}.mauvais"}
    assert (await door.get("/agent/v1/config", headers=wrong)).status_code == 401


# ── Relevés ───────────────────────────────────────────────────────────
@pytest.fixture
async def enrolled(door, db, monkeypatch):
    from app import agents, collector, ssh_client

    async def forbidden(*args, **kwargs):  # pragma: no cover - ne doit pas arriver
        raise AssertionError("un relevé d'agent ne doit ouvrir aucune connexion")

    for name in ("ssh_collect_stats", "ssh_collect_cpu", "ssh_detect_hw", "ssh_miner_api"):
        monkeypatch.setattr(ssh_client, name, forbidden)
    monkeypatch.setattr(collector, "fetch_srbminer", forbidden)
    machine = seed_machine(db)
    secret, _ = P.parse_token(agents.create_token(db, FP, machine.id))
    body, auth = identity(secret)
    assert (await door.post("/agent/v1/enroll", json=body)).status_code == 200
    return machine, auth


async def test_releve_enregistre_sans_ssh(door, db, enrolled):
    from app.models import MachineStatus, Metric

    machine, auth = enrolled
    api = (ROOT / "tests" / "fixtures" / "srbminer_api.json")
    apis = {"21550": api.read_text()} if api.exists() else {}
    answer = await send(door, auth, report(apis=apis))
    assert answer.status_code == 200
    assert answer.json()["interval"] == 60
    status = db.query(MachineStatus).one()
    assert status.online and status.miner.startswith("srbminer") and status.api_port == 21550
    assert status.total_power_w == pytest.approx(142.5)
    if apis:
        assert status.total_hashrate_hs
    else:
        assert "agent" in status.api_error
    count = db.query(Metric).count()
    assert count >= 1
    # Même relevé renvoyé après une réponse perdue : compté une fois.
    assert (await send(door, auth, report(apis=apis))).status_code == 200
    assert db.query(Metric).count() == count


async def test_releve_en_retard_complete_l_historique_seulement(door, db, enrolled):
    from app.models import Agent, MachineStatus, Metric

    _, auth = enrolled
    assert (await send(door, auth, report(), age=3600)).status_code == 200
    assert db.query(MachineStatus).count() == 0
    metric = db.query(Metric).first()
    delay = datetime.now(timezone.utc) - datetime.fromisoformat(metric.ts)
    assert 3590 < delay.total_seconds() < 3620
    assert db.query(Agent).one().last_report_at is None


@pytest.mark.parametrize("raw,code", [
    (b"pas du gzip", 400),
    (gzip.compress(b"[]"), 400),
    (gzip.compress(b"0" * (P.MAX_REPORT + 1)), 413),
    (gzip.compress(json.dumps({"v": 99}).encode()), 400),
])
async def test_envois_invalides(door, enrolled, raw, code):
    _, auth = enrolled
    answer = await door.post(
        "/agent/v1/report", content=raw, headers={**auth, "Content-Encoding": "gzip"}
    )
    assert answer.status_code == code


async def test_detection_vide_ignoree(door, db, enrolled):
    from app.models import Device

    _, auth = enrolled
    answer = await send(door, auth, report(detect="### CPU\n### MEM\n"))
    assert answer.json()["detect"] is True  # redemandée, rien n'est marqué absent
    assert db.query(Device).count() == 0


async def test_detection_a_la_demande(client, door, db, enrolled):
    from app.models import Agent

    _, auth = enrolled
    await send(door, auth, report())
    agent = db.query(Agent).one()
    await client.post(f"/api/agents/{agent.id}/detect")
    assert (await door.get("/agent/v1/config", headers=auth)).json()["detect"] is True
    await send(door, auth, report(id="fedcba9876543210"))
    db.expire_all()
    assert db.query(Agent).one().want_detect is False


# ── Reprise SSH ───────────────────────────────────────────────────────
async def test_la_collecte_ssh_ne_double_pas_un_agent_actif(db, enrolled, door):
    from app import collector

    machine, auth = enrolled
    await send(door, auth, report())
    result = await collector.collect_all()
    assert result == [{"machine_id": machine.id, "name": "rig-a", "agent": True, "online": True}]


def _silence(monkeypatch, db):
    from app import agents
    from app.models import Agent

    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    monkeypatch.setattr(agents, "_started_at", old)
    db.query(Agent).update({"last_report_at": old.isoformat(), "approved_at": old.isoformat()})
    db.commit()


async def test_agent_silencieux_la_collecte_ssh_reprend(monkeypatch, db, enrolled):
    from app import collector, ssh_client

    calls = []

    async def fake_ssh(machine, actor=None):
        calls.append(machine.name)
        return {"ok": False, "error": "machine éteinte"}

    monkeypatch.setattr(ssh_client, "ssh_collect_stats", fake_ssh)
    _silence(monkeypatch, db)
    result = await collector.collect_all()
    assert calls == ["rig-a"] and result[0]["online"] is False


async def test_agent_silencieux_sans_ssh_passe_hors_ligne(monkeypatch, db, enrolled):
    from app import collector
    from app.models import Machine, MachineStatus

    db.query(Machine).update({"auth_type": "provision_pending"})
    db.commit()
    _silence(monkeypatch, db)
    await collector.collect_all()
    status = db.query(MachineStatus).one()
    assert status.online is False and "Agent silencieux" in status.error


# ── Programme installé ────────────────────────────────────────────────
def test_l_archive_est_reproductible_et_se_lance_seule(tmp_path):
    import subprocess

    from app.agent_bundle import bundle

    content, digest = bundle()
    bundle.cache_clear()
    assert bundle() == (content, digest) and hashlib.sha256(content).hexdigest() == digest
    path = tmp_path / "fossor-agent.pyz"
    path.write_bytes(content)
    # -I : ni le dépôt ni les paquets installés ne doivent servir.
    out = subprocess.run([sys.executable, "-I", str(path), "--version"], capture_output=True, text=True, cwd=tmp_path)
    assert out.stdout.strip() == (ROOT / "VERSION").read_text().strip()


def test_l_agent_n_accepte_que_des_lectures(monkeypatch):
    agent = load_agent()
    instance = agent.Agent({"server": "f", "port": 1, "fingerprint": FP, "agent_id": "a", "secret": "b"})
    instance.apply({"interval": 1, "api_ports": [21550, "22; reboot", -1, True, 70000], "detect": "oui",
                    "command": "reboot"})
    assert (instance.interval, instance.ports, instance.want_detect) == (10, [21550], False)


def test_les_releves_sont_gardes_puis_renvoyes(monkeypatch):
    agent = load_agent()
    instance = agent.Agent({"server": "f", "port": 1, "fingerprint": FP, "agent_id": "a", "secret": "b"})
    monkeypatch.setattr(agent, "build_report", lambda *a, **k: {"n": len(instance.queue)})

    def down(*args):
        raise ConnectionRefusedError("refusée")

    monkeypatch.setattr(agent, "_connect", down)
    for _ in range(3):
        instance.step()
    assert len(instance.queue) == 3

    sent = []

    class Link:
        def close(self):
            pass

    def request(connection, method, path, body=b"", headers=None):
        if body:
            sent.append(json.loads(gzip.decompress(body))["n"])
        return 200, {"interval": 60, "api_ports": [], "detect": False}

    monkeypatch.setattr(agent, "_connect", lambda *a: (Link(), FP))
    monkeypatch.setattr(agent, "_request", request)
    instance.step()
    assert sent == [3, 2, 1, 0]  # l'état actuel d'abord, puis le retard


async def test_ecoute_reelle_et_certificat_epingle(monkeypatch, db):
    """L'agent, l'écoute TLS et la collecte, de bout en bout sur la boucle locale."""
    from app import agent_server, agents
    from app.models import MachineStatus

    agent = load_agent()
    monkeypatch.setenv("FOSSOR_AGENT_LISTEN", "127.0.0.1")
    machine = seed_machine(db)
    await agent_server.start(port=0)
    try:
        port = agent_server._state["bound_port"]
        token = agents.create_token(db, agent_server.fingerprint(db), machine.id)
        config, status, _ = await asyncio.to_thread(agent.enroll, "127.0.0.1", port, token)
        assert status == "approved"
        monkeypatch.setattr(agent, "build_report", lambda *a, **k: report())
        instance = agent.Agent(config)
        await asyncio.to_thread(instance.step)
        assert not instance.queue
        assert db.query(MachineStatus).one().online

        with pytest.raises(agent.PinError):
            await asyncio.to_thread(agent._connect, "127.0.0.1", port, "00" * 32)
        wrong = agents.create_token(db, "00" * 32, machine.id)
        with pytest.raises(agent.PinError):
            await asyncio.to_thread(agent.enroll, "127.0.0.1", port, wrong)
    finally:
        await agent_server.stop()


async def test_port_occupe_n_arrete_pas_fossor(monkeypatch):
    import socket

    from app import agent_server

    monkeypatch.setenv("FOSSOR_AGENT_LISTEN", "127.0.0.1")
    with socket.create_server(("127.0.0.1", 0)) as taken:
        await agent_server.start(port=taken.getsockname()[1])
    assert agent_server.state()["listening"] is False
    assert "impossible" in agent_server.state()["error"]


async def test_cle_tls_absente_de_l_export(client, db):
    from app import agent_server

    agent_server.fingerprint(db)
    text = (await client.get("/api/config/export")).text
    assert "agent_tls" not in text


# ── Pose en SSH ───────────────────────────────────────────────────────
async def test_pose_en_ssh_sans_jeton_dans_la_commande(client, db, monkeypatch):
    from app import agent_deploy, agent_server

    machine = seed_machine(db)
    commands, written = [], []

    class File:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def write(self, data):
            written.append(data)

    class Sftp(File):
        def open(self, path, mode):
            return File()

    class Conn:
        async def run(self, command, input=""):
            commands.append((command, input))
            return type("R", (), {"exit_status": 0, "stdout": "", "stderr": ""})()

        def start_sftp_client(self):
            return Sftp()

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def connection(machine, actor):
        return Conn()

    monkeypatch.setattr(agent_deploy, "_connection", connection)
    monkeypatch.setattr(agent_deploy, "FIRST_REPORT_TIMEOUT", 0)
    monkeypatch.setitem(agent_server._state, "listening", True)
    url = f"/api/agents/machines/{machine.id}/install"
    assert (await client.post(url, json={"server": "fossor; reboot"})).status_code == 400
    done = await client.post(url, json={"server": "fossor.lan"})
    assert done.json() == {"ok": True, "first_report": False}
    from app.agent_bundle import bundle

    assert written == [bundle()[0]]
    command, stdin = commands[-1]
    assert command.startswith("sudo -n python3 /tmp/fossor-agent-") and "--server fossor.lan" in command
    assert "fossor1." not in command and stdin.startswith("fossor1.")
