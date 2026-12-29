"""Pose et retrait de l'agent en SSH, depuis Fossor."""

from __future__ import annotations

import asyncio
import secrets
import shlex
from typing import Any

from app import agent_protocol as P

INSTALL_TIMEOUT = 90
FIRST_REPORT_TIMEOUT = 30
REMOTE_PATH = "/usr/local/lib/fossor-agent/fossor-agent.pyz"

_CHECK = "python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 3)'"


class DeployError(RuntimeError):
    """Échec affichable."""


async def _connection(machine: Any, actor: str):
    from app.ssh_client import _machine_secret, open_pinned_connection

    if str(machine.auth_type) == "provision_pending":
        raise DeployError("Machine non préparée : Fossor n'a pas d'accès SSH pour y poser l'agent.")
    conn, _fingerprint, failure = await open_pinned_connection(
        host=machine.host,
        port=int(machine.ssh_port or 22),
        username=machine.ssh_user,
        auth_type=str(machine.auth_type),
        secret=_machine_secret(machine),
        pinned_fp=(machine.host_key or "").strip() or None,
        pinned_public_key=(machine.host_key_public or "").strip() or None,
        machine_id=machine.id,
        audit_kind="agent-install",
        actor=actor,
    )
    if failure is not None:
        raise DeployError(failure.get("error") or "connexion SSH impossible")
    return conn


def _sudo(machine: Any) -> str:
    return "" if machine.ssh_user == "root" else "sudo -n "


async def _run(conn, command: str, stdin: str = "") -> str:
    try:
        result = await asyncio.wait_for(conn.run(command, input=stdin), timeout=INSTALL_TIMEOUT)
    except asyncio.TimeoutError:
        raise DeployError(f"délai dépassé ({INSTALL_TIMEOUT} s)")
    if result.exit_status != 0:
        detail = str(result.stderr or result.stdout or "").strip()[-400:]
        raise DeployError(detail or f"code de sortie {result.exit_status}")
    return str(result.stdout or "")


async def _close(conn) -> None:
    conn.close()
    try:
        await conn.wait_closed()
    except Exception:  # pragma: no cover - défensif
        pass


async def install(machine: Any, server: str, port: int, token: str, actor: str) -> None:
    """Copie l'agent, l'installe et l'inscrit. Le jeton passe par l'entrée standard."""
    from app.agent_bundle import bundle

    if not P.SERVER_RE.match(server or ""):
        raise DeployError("Adresse du serveur Fossor invalide.")
    remote = f"/tmp/fossor-agent-{secrets.token_hex(12)}.pyz"
    conn = await _connection(machine, actor)
    try:
        try:
            await _run(conn, _CHECK)
        except DeployError:
            raise DeployError("Python 3.8 ou plus récent est requis sur la machine.")
        async with conn.start_sftp_client() as sftp:
            async with sftp.open(remote, "wb") as handle:
                await handle.write(bundle()[0])
        command = (
            f"{_sudo(machine)}python3 {remote} install --server {shlex.quote(server)} "
            f"--port {int(port)} --token-stdin; rc=$?; rm -f {remote}; exit $rc"
        )
        await _run(conn, command, token + "\n")
    finally:
        await _close(conn)


async def uninstall(machine: Any, actor: str) -> None:
    conn = await _connection(machine, actor)
    try:
        await _run(conn, f"test ! -e {REMOTE_PATH} || {_sudo(machine)}python3 {REMOTE_PATH} uninstall")
    finally:
        await _close(conn)
