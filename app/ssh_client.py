"""SSH client module for Fossor — asyncssh-based, host-key pinned, whitelisted commands only.

Host-key policy
---------------
* First contact (nothing pinned): the server host key is read **without
  authentication** through ``asyncssh.get_server_host_key()``, then pinned
  (full public key + SHA256 fingerprint) *before* any credential is sent.
* Following contacts: the pinned public key is handed to ``asyncssh.connect()``
  via ``known_hosts=([key], [], [])`` so asyncssh itself rejects a different
  key during the handshake, i.e. before password/public-key auth.
* A fingerprint mismatch is refused explicitly, with both fingerprints in the
  error message, and written to the audit log.

Authentication modes (§4.1 bis)
-------------------------------
* ``password``   — password stored encrypted (Fernet, master key);
* ``fossor_key`` — Fossor's own ed25519 key, private half encrypted in the
  settings table, public half pinned on the machine's ``authorized_keys``;
* ``key``        — legacy: private key pasted by the operator, still usable
  for machines created before the mode was removed from the UI.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import textwrap
from typing import Any

import asyncssh

from app.probe_commands import (  # noqa: F401  (réexportés)
    CPU_PROBE_BIN_RE,
    CPU_PROBE_LOG_RE,
    CPU_PROBE_PATH_RE,
    CPU_PROBE_REL_RE,
    CPU_PROBE_USER_RE,
    WHITELISTED_COMMANDS,
    cpu_probe_command,
)
from app.secrets import decrypt_secret

logger = logging.getLogger("fossor.ssh")

CONNECT_TIMEOUT = 10
COMMAND_TIMEOUT = 20
HOST_KEY_TIMEOUT = 8

# ── Host-key helpers ──────────────────────────────────────────────────
def _fingerprint_of(key: Any) -> str:
    """SHA256 fingerprint of an asyncssh public key, OpenSSH format."""
    return key.get_fingerprint("sha256")


def _public_key_of(key: Any) -> str:
    """Full OpenSSH public key line of an asyncssh public key."""
    return key.export_public_key().decode().strip()


def _host_key_algs(public_key: str | None) -> list[str] | None:
    """Host-key algorithms matching the pinned key type (None: library default)."""
    parts = (public_key or "").split()
    if not parts:
        return None
    return ["rsa-sha2-512", "rsa-sha2-256"] if parts[0] == "ssh-rsa" else [parts[0]]


async def read_server_host_key(host: str, port: int, pinned_public_key: str | None = None) -> Any:
    """Read the server host key without authenticating anything.

    A server owns several keys: ask for the type that was pinned, otherwise the
    library's preference order decides which one is compared.
    """
    algs = _host_key_algs(pinned_public_key)
    options = {"server_host_key_algs": algs} if algs else {}
    return await asyncio.wait_for(
        asyncssh.get_server_host_key(host, port, **options),
        timeout=HOST_KEY_TIMEOUT,
    )


def _pin_host_key(machine_id: int, fingerprint: str, public_key: str) -> None:
    """Persist host key data in the Machine record."""
    from app.database import SessionLocal
    from app.models import Machine

    db = SessionLocal()
    try:
        m = db.query(Machine).filter(Machine.id == machine_id).first()
        if m:
            m.host_key = fingerprint
            m.host_key_public = public_key
            db.commit()
    finally:
        db.close()


def _get_host_key_data(machine_id: int) -> tuple[str | None, str | None]:
    """Return (fingerprint, full_public_key) or (None, None)."""
    from app.database import SessionLocal
    from app.models import Machine

    db = SessionLocal()
    try:
        m = db.query(Machine).filter(Machine.id == machine_id).first()
        if not m:
            return None, None
        return m.host_key, m.host_key_public
    finally:
        db.close()


# ── Audit helper ──────────────────────────────────────────────────────
def _audit_log(
    machine_id: int | None,
    action: str,
    result: str,
    output: str = "",
    actor: str = "system",
) -> None:
    """Write an audit log entry (actor = connected user or ``system``)."""
    from app.database import SessionLocal
    from app.models import AuditLog

    db = SessionLocal()
    try:
        entry = AuditLog(
            actor=actor or "system",
            action=action,
            machine_id=machine_id,
            result=result,
            output=output[:500],
        )
        db.add(entry)
        db.commit()
    finally:
        db.close()


# ── Internals ─────────────────────────────────────────────────────────
def _failure(start_ms: float, message: str, fingerprint: str = "") -> dict[str, Any]:
    elapsed = asyncio.get_running_loop().time() * 1000 - start_ms
    return {
        "ok": False,
        "latency_ms": round(elapsed, 1),
        "error": message,
        "os_kind": "other",
        "host_key_fingerprint": fingerprint,
    }


def _parse_identify(stdout: str, fallback_user: str) -> dict[str, str]:
    """Parse identify output (hostname / whoami / uname -srm / os-release)."""
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    hostname = ""
    user = ""
    uname = ""
    os_kind = "other"

    for line in lines:
        if line.startswith("Linux") or line.startswith("Darwin"):
            uname = line
        elif line == "HIVEOS=1":
            os_kind = "hiveos"
        elif line.startswith("NAME="):
            low = line.lower()
            if "ubuntu" in low:
                os_kind = "ubuntu"
            elif "proxmox" in low:
                os_kind = "proxmox"
        elif not hostname:
            hostname = line
        elif not user:
            user = line

    return {
        "hostname": hostname or "unknown",
        "user": user or fallback_user,
        "uname": uname or "unknown",
        "os_kind": os_kind,
    }


def _auth_kwargs(auth_type: str, secret: str) -> tuple[dict[str, Any], str | None]:
    """Build credential kwargs; returns (kwargs, temporary private-key path).

    ``fossor_key`` always uses Fossor's own identity: the machine carries no
    secret in that mode, and a stale ``secret`` is deliberately ignored.
    """
    if auth_type == "fossor_key":
        from app.fossor_keys import private_key_text

        key = asyncssh.import_private_key(private_key_text())
        return {"client_keys": [key]}, None
    if auth_type == "key" and secret:
        if os.path.isfile(secret):
            return {"client_keys": [secret]}, None
        fd, tmp_key = tempfile.mkstemp(suffix="_fossor_key")
        with os.fdopen(fd, "wb") as fh:
            fh.write(secret.encode())
        os.chmod(tmp_key, 0o600)
        return {"client_keys": [tmp_key]}, tmp_key
    if auth_type == "password" and secret:
        return {"password": secret}, None
    return {}, None


async def _resolve_host_key(
    *,
    host: str,
    port: int,
    pinned_fp: str | None,
    pinned_public_key: str | None,
    machine_id: int | None,
    audit_kind: str,
    start: float,
    actor: str = "system",
) -> tuple[Any | None, str, dict[str, Any] | None]:
    """Read, verify and (on first contact) pin the host key.

    Must complete **before** any credential is handed to asyncssh.
    """
    # Fresh read: never trust a possibly stale machine object (double pin).
    if machine_id is not None:
        db_fp, db_pub = _get_host_key_data(machine_id)
        if db_fp:
            pinned_fp, pinned_public_key = db_fp, db_pub

    try:
        try:
            server_key = await read_server_host_key(
                host, port, pinned_public_key if pinned_fp else None
            )
        except asyncssh.KeyExchangeFailed:
            if not (pinned_fp and pinned_public_key):
                raise
            # The server no longer owns a key of the pinned type: read the one
            # it presents, so the mismatch below is reported and audited.
            server_key = await read_server_host_key(host, port)
    except asyncio.TimeoutError:
        return None, "", _failure(start, f"SSH host key read timed out ({HOST_KEY_TIMEOUT} s)")
    except (asyncssh.Error, OSError) as exc:
        return None, "", _failure(start, f"Connection failed: {exc}")

    new_fp = _fingerprint_of(server_key)
    new_pub = _public_key_of(server_key)

    trusted_key = None
    if pinned_fp:
        if not pinned_public_key:
            msg = (
                f"Empreinte épinglée ({pinned_fp}) sans clé publique enregistrée — "
                "connexion refusée, lancez reset-host-key"
            )
            if machine_id is not None:
                _audit_log(machine_id, "host-key-check", "fail", msg, actor=actor)
                _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
            return None, new_fp, _failure(start, msg, new_fp)
        if new_fp != pinned_fp:
            msg = f"Empreinte changée : ancienne {pinned_fp}, nouvelle {new_fp}"
            if machine_id is not None:
                _audit_log(machine_id, "host-key-mismatch", "fail", msg, actor=actor)
                _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
            return None, new_fp, _failure(start, msg, new_fp)
        try:
            trusted_key = asyncssh.import_public_key(pinned_public_key)
        except Exception:
            msg = "Clé publique épinglée illisible — connexion refusée, lancez reset-host-key"
            if machine_id is not None:
                _audit_log(machine_id, "host-key-check", "fail", msg, actor=actor)
                _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
            return None, new_fp, _failure(start, msg, new_fp)

    if trusted_key is None:
        if machine_id is not None:
            _pin_host_key(machine_id, new_fp, new_pub)
            _audit_log(machine_id, "host-key-pinned", "ok", f"Host key pinned: {new_fp}", actor=actor)
        trusted_key = server_key

    return trusted_key, new_fp, None


async def _run_whitelisted(
    host: str,
    port: int,
    username: str,
    secret: str,
    auth_type: str,
    pinned_fp: str | None,
    pinned_public_key: str | None,
    command: str,
    machine_id: int | None = None,
    audit_kind: str = "ssh-test",
    actor: str = "system",
) -> dict[str, Any]:
    """Pin/verify the host key, connect, then run one whitelisted *command*."""
    start = asyncio.get_running_loop().time() * 1000

    trusted_key, new_fp, failure = await _resolve_host_key(
        host=host,
        port=port,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        machine_id=machine_id,
        audit_kind=audit_kind,
        start=start,
        actor=actor,
    )
    if failure is not None:
        return failure

    # Connect with the pinned key handed to asyncssh: verified during the
    # handshake, i.e. before authentication.
    connect_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "username": username,
        "known_hosts": ([trusted_key], [], []),
        "connect_timeout": CONNECT_TIMEOUT,
    }
    try:
        auth_kwargs, tmp_key = _auth_kwargs(auth_type, secret)
    except Exception as exc:
        msg = f"Credentials unavailable: {exc}"
        if machine_id is not None:
            _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
        return _failure(start, msg, new_fp)
    connect_kwargs.update(auth_kwargs)

    try:
        conn = await asyncio.wait_for(asyncssh.connect(**connect_kwargs), timeout=CONNECT_TIMEOUT)
        try:
            result = await asyncio.wait_for(
                conn.run(command),
                timeout=COMMAND_TIMEOUT,
            )
        finally:
            conn.close()
            await conn.wait_closed()
    except asyncssh.HostKeyNotVerifiable:
        msg = f"Empreinte changée : ancienne {pinned_fp or 'aucune'}, nouvelle {new_fp}"
        if machine_id is not None:
            _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
        return _failure(start, msg, new_fp)
    except asyncssh.PermissionDenied:
        return _failure(start, "Le login ou le mot de passe temporaires ont été refusés par la machine", new_fp)
    except asyncio.TimeoutError:
        return _failure(
            start,
            f"SSH connection timed out ({CONNECT_TIMEOUT} s connect / {COMMAND_TIMEOUT} s command)",
            new_fp,
        )
    except (asyncssh.Error, OSError, ConnectionError) as exc:
        return _failure(start, f"Connection failed: {exc}", new_fp)
    except Exception as exc:  # pragma: no cover - defensive
        return _failure(start, f"SSH error: {exc}", new_fp)
    finally:
        if tmp_key:
            try:
                os.unlink(tmp_key)
            except OSError:
                pass

    elapsed = asyncio.get_running_loop().time() * 1000 - start
    return {
        "ok": True,
        "latency_ms": round(elapsed, 1),
        "stdout": result.stdout or "",
        "stderr": result.stderr or "",
        "host_key_fingerprint": new_fp,
    }


async def ssh_run_command(machine: Any, command: str, *, actor: str = "system",
                         audit_kind: str = "ssh-command") -> dict[str, Any]:
    """Exécute une commande **construite par le code**, jamais par l'opérateur.

    Le contrôle d'épinglage de la clé d'hôte est celui de ``_run_whitelisted`` ;
    les appelants (watchdog) passent un nom d'unité validé ou une commande
    constante, jamais un champ libre.
    """
    return await _run_whitelisted(
        host=machine.host,
        port=int(getattr(machine, "ssh_port", 22) or 22),
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=str(machine.auth_type),
        pinned_fp=getattr(machine, "host_key", None),
        pinned_public_key=getattr(machine, "host_key_public", None),
        command=command,
        machine_id=getattr(machine, "id", None),
        audit_kind=audit_kind,
        actor=actor,
    )


async def open_pinned_connection(
    *,
    host: str,
    port: int,
    username: str,
    auth_type: str,
    secret: str = "",
    pinned_fp: str | None = None,
    pinned_public_key: str | None = None,
    machine_id: int | None = None,
    audit_kind: str = "ssh",
    actor: str = "system",
) -> tuple[Any | None, str, dict[str, Any] | None]:
    """Open an authenticated connection after the same host-key policy.

    Returns ``(connection, fingerprint, failure)``; the caller owns the
    connection and must close it. Used by the provisioning flow, which needs
    several commands inside one session.
    """
    start = asyncio.get_running_loop().time() * 1000
    trusted_key, new_fp, failure = await _resolve_host_key(
        host=host,
        port=port,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        machine_id=machine_id,
        audit_kind=audit_kind,
        start=start,
        actor=actor,
    )
    if failure is not None:
        return None, new_fp, failure

    connect_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "username": username,
        "known_hosts": ([trusted_key], [], []),
        "connect_timeout": CONNECT_TIMEOUT,
    }
    try:
        auth_kwargs, tmp_key = _auth_kwargs(auth_type, secret)
    except Exception as exc:
        msg = f"Credentials unavailable: {exc}"
        if machine_id is not None:
            _audit_log(machine_id, audit_kind, "fail", msg, actor=actor)
        return None, new_fp, _failure(start, msg, new_fp)
    connect_kwargs.update(auth_kwargs)

    try:
        conn = await asyncio.wait_for(asyncssh.connect(**connect_kwargs), timeout=CONNECT_TIMEOUT)
    except asyncssh.PermissionDenied:
        return None, new_fp, _failure(start, "Le login ou le mot de passe temporaires ont été refusés par la machine", new_fp)
    except asyncio.TimeoutError:
        return None, new_fp, _failure(start, f"SSH connection timed out ({CONNECT_TIMEOUT} s)", new_fp)
    except (asyncssh.Error, OSError, ConnectionError) as exc:
        return None, new_fp, _failure(start, f"Connection failed: {exc}", new_fp)
    except Exception as exc:  # pragma: no cover - defensive
        return None, new_fp, _failure(start, f"SSH error: {exc}", new_fp)
    finally:
        if tmp_key:
            try:
                os.unlink(tmp_key)
            except OSError:
                pass

    return conn, new_fp, None


async def _collect_identify(
    host: str,
    port: int,
    username: str,
    secret: str,
    auth_type: str,
    pinned_fp: str | None,
    pinned_public_key: str | None,
    machine_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Pin/verify the host key, connect, then run the *identify* command."""
    raw = await _run_whitelisted(
        host=host,
        port=port,
        username=username,
        secret=secret,
        auth_type=auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["identify"],
        machine_id=machine_id,
        audit_kind="ssh-test",
        actor=actor,
    )
    if not raw.get("ok"):
        return raw

    parsed = _parse_identify(raw["stdout"], username)
    return {
        "ok": True,
        "latency_ms": raw["latency_ms"],
        "hostname": parsed["hostname"],
        "user": parsed["user"],
        "uname": parsed["uname"],
        "os_kind": parsed["os_kind"],
        "host_key_fingerprint": raw["host_key_fingerprint"],
    }


# ── Public API ────────────────────────────────────────────────────────
def _machine_secret(machine: Any) -> str:
    """Decrypted password / legacy private key of a machine (empty if none)."""
    if getattr(machine, "secret_ref", None):
        try:
            return decrypt_secret(machine.secret_ref)
        except Exception:
            return ""
    return ""


def ps_miners_command() -> str:
    """The ``PS_MINERS`` filter of ``collect_stats``, as executed on machines.

    Extracted from the whitelisted command so a test exercises the *same*
    string, never a copy that drifts.  2026.11.004-c4 : le filtre garde aussi
    les scripts solo (``*-miner.sh``) même à 0 % de CPU — ``korsh-miner.sh``
    dort entre deux scans et disparaissait, donc aucune sonde de log n'était
    planifiée pour le solo KORSH.
    """
    for line in WHITELISTED_COMMANDS["collect_stats"].splitlines():
        if line.strip().startswith("ps -eo user:32"):
            return line.strip()
    raise LookupError("commande PS_MINERS introuvable")


GPU_POWER_INFO_COMMAND = textwrap.dedent("""\
    echo '### LIMITS'
    if command -v nvidia-smi >/dev/null 2>&1; then
      nvidia-smi --query-gpu=index,power.min_limit,power.max_limit,power.default_limit --format=csv,noheader,nounits 2>/dev/null
    fi
    exit 0
""").strip()


async def ssh_gpu_power_limits(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Bornes min/max/défaut du power limit, **lecture seule** (nvidia-smi)."""
    from app.hw_parser import parse_gpu_power_limits

    raw = await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=(getattr(machine, "host_key", None) or "").strip() or None,
        pinned_public_key=(getattr(machine, "host_key_public", None) or "").strip() or None,
        command=GPU_POWER_INFO_COMMAND,
        machine_id=machine.id,
        audit_kind="gpu-power-limits",
        actor=actor,
    )
    if not raw.get("ok"):
        return raw
    return {"ok": True, "limits": parse_gpu_power_limits(raw.get("stdout", "")),
            "stdout": raw.get("stdout", "")}


async def ssh_set_gpu_power_limit(
    machine: Any, index: int, watts: float, actor: str = "system"
) -> dict[str, Any]:
    """Applique ``nvidia-smi -i <index> -pl <watts>`` puis relit la valeur.

    Seuls deux entiers validés entrent dans la commande : aucune valeur libre.
    """
    try:
        gpu_index, limit_w = int(index), int(round(float(watts)))
    except (TypeError, ValueError):
        raise ValueError("power limit : index et watts entiers attendus")
    if not 0 <= gpu_index <= 63:
        raise ValueError("power limit : index GPU hors bornes")
    if not 1 <= limit_w <= 1000:
        raise ValueError("power limit : valeur hors bornes (1 à 1000 W)")
    command = textwrap.dedent(f"""\
        echo '### SET'
        if ! command -v nvidia-smi >/dev/null 2>&1; then
          echo 'nvidia-smi absent'; exit 0
        fi
        sudo -n /usr/local/sbin/fossor-gpu-pl {gpu_index} {limit_w} 2>&1
        echo '### READ'
        nvidia-smi -i {gpu_index} --query-gpu=power.limit --format=csv,noheader,nounits 2>/dev/null
        exit 0
    """).strip()
    raw = await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=(getattr(machine, "host_key", None) or "").strip() or None,
        pinned_public_key=(getattr(machine, "host_key_public", None) or "").strip() or None,
        command=command,
        machine_id=machine.id,
        audit_kind="gpu-power-limit",
        actor=actor,
    )
    if not raw.get("ok"):
        return raw
    return {"ok": True, "index": gpu_index, "requested_w": limit_w,
            "stdout": raw.get("stdout", "")}


async def ssh_test_machine(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Test the SSH connection to a Machine ORM object."""
    # The caller passes the Machine row it just loaded: use its pinned key
    # (a fresh read, so no stale cache can weaken the check).
    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    result = await _collect_identify(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        machine_id=machine.id,
        actor=actor,
    )

    if result["ok"]:
        _audit_log(
            machine.id,
            "ssh-test",
            "ok",
            f"hostname={result.get('hostname')}, os={result.get('os_kind')}, "
            f"fp={result.get('host_key_fingerprint')}",
            actor=actor,
        )
    # Failures are already audited by _collect_identify.
    return result


async def ssh_detect_hw(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Run the whitelisted ``detect_hw`` inventory through the pinned host key.

    Returns the parsed detection (``cpu``, ``gpus``, ``virt``, ``os_kind``) or
    an ``ok: False`` failure — a changed fingerprint is refused exactly like
    ``ssh_test_machine``, before any credential is sent.
    """
    from app.hw_parser import parse_detect_hw

    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    raw = await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["detect_hw"],
        machine_id=machine.id,
        audit_kind="detect",
        actor=actor,
    )
    if not raw.get("ok"):
        return raw

    return {
        "ok": True,
        "latency_ms": raw["latency_ms"],
        "host_key_fingerprint": raw["host_key_fingerprint"],
        **parse_detect_hw(raw["stdout"]),
    }


async def ssh_collect_stats(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Run the whitelisted ``collect_stats`` snapshot through the pinned host key.

    Returns ``{"ok": True, "stdout": ...}`` (raw sections, parsed by
    :func:`app.stats_parser.parse_collect_stats`) or an ``ok: False`` failure.
    Nothing is audited on success: a 60 s collector would flood the log.
    """
    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    return await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["collect_stats"],
        machine_id=machine.id,
        audit_kind="collect",
        actor=actor,
    )


async def ssh_solo_getbalance(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Solde du nœud solo — ``getbalance`` en liste blanche, jamais d'écriture."""
    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    return await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["solo_getbalance"],
        machine_id=machine.id,
        audit_kind="collect",
        actor=actor,
    )


async def ssh_collect_cpu(machine: Any, probes: dict[str, Any], actor: str = "system") -> dict[str, Any]:
    """Run the read-only ``collect_cpu`` probe (hashrate CPU + état du CPU).

    Nothing is audited on success, like ``collect_stats``: this runs every
    collection round.  Only ``tail``/``cat``/``stat``/``curl`` local and the
    node getters are ever executed — no miner or node command that changes state.
    """
    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    return await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=cpu_probe_command(probes),
        machine_id=machine.id,
        audit_kind="collect",
        actor=actor,
    )


async def ssh_collect_inventory(machine: Any, actor: str = "system") -> dict[str, Any]:
    """Run the read-only ``inventory`` command (§4.2 bis).

    dmidecode via ``sudo -n``, /proc/meminfo, lsblk, lspci and the HiveOS fan
    list: nothing is written on the machine and a missing tool is not an error.
    """
    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    return await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["inventory"],
        machine_id=machine.id,
        audit_kind="collect",
        actor=actor,
    )


async def ssh_miner_api(machine: Any, port: int, actor: str = "system") -> dict[str, Any]:
    """Read a miner HTTP API **from the machine** (repli SSH, §4.6 003-c2).

    SRBMiner usually listens on ``127.0.0.1`` only, so the container's direct
    ``GET http://host:port/`` fails in silence.  This relays
    ``curl http://127.0.0.1:<port>/`` (``wget`` fallback) through the pinned
    SSH connection.  The port is validated here, never interpolated raw.
    """
    try:
        port = int(port)
    except (TypeError, ValueError):
        return {"ok": False, "error": "port d'API invalide"}
    if not 1 <= port <= 65535:
        return {"ok": False, "error": "port d'API invalide"}

    pinned_fp = (getattr(machine, "host_key", None) or "").strip() or None
    pinned_public_key = (getattr(machine, "host_key_public", None) or "").strip() or None

    result = await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=pinned_fp,
        pinned_public_key=pinned_public_key,
        command=WHITELISTED_COMMANDS["miner_api"].format(port=port),
        machine_id=machine.id,
        audit_kind="miner_api",
        actor=actor,
    )
    if result.get("ok") and not str(result.get("stdout") or "").strip():
        return {"ok": False, "error": "API du mineur injoignable"}
    return result


async def ssh_put_file(machine: Any, local_path: Any, remote_path: str) -> dict[str, Any]:
    """Envoie un fichier par SFTP, sur la connexion épinglée de la machine.

    Sert quand ``binary_source=fossor`` : Fossor **pousse** lui-même l'archive
    du mineur (l'athlon n'a aucune route vers le réseau de Fossor, donc
    ``binary_url`` ne peut pas être utilisé).
    """
    from app.secrets import decrypt_secret

    secret = ""
    if getattr(machine, "secret_ref", None):
        try:
            secret = decrypt_secret(machine.secret_ref)
        except Exception:
            secret = ""
    conn, _fingerprint, failure = await open_pinned_connection(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        auth_type=machine.auth_type,
        secret=secret,
        pinned_fp=(machine.host_key or "").strip() or None,
        pinned_public_key=(machine.host_key_public or "").strip() or None,
        machine_id=machine.id,
        audit_kind="miner",
    )
    if failure is not None:
        raise RuntimeError(failure.get("error") or "connexion SSH impossible")
    assert conn is not None  # pas d'échec ⇒ une connexion vivante
    try:
        sftp = await conn.start_sftp_client()
        await sftp.put(str(local_path), remote_path)
    finally:
        conn.close()
        try:
            await conn.wait_closed()
        except Exception:  # pragma: no cover - défensif
            pass
    return {"ok": True, "remote": remote_path}


def _safe_install_path(path: str) -> str:
    """Chemin sous le dossier d'installation uniquement, sans métacaractère."""
    root = "/opt/fossor/miners/"
    text = str(path or "").strip()
    if not text.startswith(root) or ".." in text:
        raise ValueError("chemin hors du dossier d'installation Fossor")
    if any(char in text for char in "'\"`$;&|<>\\\n\r"):
        raise ValueError("chemin d'installation invalide")
    return text


async def ssh_binary_sha256(machine: Any, path: str, actor: str = "system") -> dict[str, Any]:
    """Lit le SHA256 du binaire installé, sans rien écrire sur la machine."""
    safe = _safe_install_path(path)
    return await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=(getattr(machine, "host_key", None) or "").strip() or None,
        pinned_public_key=(getattr(machine, "host_key_public", None) or "").strip() or None,
        command=WHITELISTED_COMMANDS["binary_sha256"].format(path=safe),
        machine_id=machine.id,
        audit_kind="binary",
        actor=actor,
    )


async def ssh_get_file(machine: Any, remote_path: str, local_path: Any) -> dict[str, Any]:
    """Récupère un fichier par SFTP (import du binaire installé, §4.5)."""
    from app.secrets import decrypt_secret

    secret = ""
    if getattr(machine, "secret_ref", None):
        try:
            secret = decrypt_secret(machine.secret_ref)
        except Exception:
            secret = ""
    conn, _fingerprint, failure = await open_pinned_connection(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        auth_type=machine.auth_type,
        secret=secret,
        pinned_fp=(machine.host_key or "").strip() or None,
        pinned_public_key=(machine.host_key_public or "").strip() or None,
        machine_id=machine.id,
        audit_kind="binary",
    )
    if failure is not None:
        raise RuntimeError(failure.get("error") or "connexion SSH impossible")
    assert conn is not None
    try:
        sftp = await conn.start_sftp_client()
        await sftp.get(str(remote_path), str(local_path))
    finally:
        conn.close()
        try:
            await conn.wait_closed()
        except Exception:  # pragma: no cover - défensif
            pass
    return {"ok": True, "remote": remote_path, "local": str(local_path)}


async def reset_machine_host_key(machine_id: int, actor: str = "system") -> dict[str, Any]:
    """Clear the pinned host key of a machine (admin action)."""
    from app.database import SessionLocal
    from app.models import Machine

    db = SessionLocal()
    try:
        m = db.query(Machine).filter(Machine.id == machine_id).first()
        if not m:
            return {"ok": False, "error": "Machine not found"}
        previous = m.host_key
        m.host_key = None
        m.host_key_public = None
        db.commit()
    finally:
        db.close()

    _audit_log(
        machine_id,
        "host-key-reset",
        "ok",
        f"Host key cleared (was {previous or 'none'}) — next test pins the new key",
        actor=actor,
    )
    return {"ok": True, "message": "Host key cleared — next SSH test will pin a new key"}


#: Sonde de mesure du benchmark (§10.4) : puissance, temperature, limite et
#: compteurs de shares lus la ou le mineur les expose. Aucune ecriture.
BENCHMARK_PROBE_COMMAND = textwrap.dedent("""\
    echo '### NVSMI'
    if command -v nvidia-smi >/dev/null 2>&1; then
      nvidia-smi --query-gpu=index,power.draw,temperature.gpu,power.limit --format=csv,noheader,nounits 2>/dev/null
    fi
    exit 0
""").strip()


async def ssh_benchmark_probe(machine: Any, actor: str = "benchmark") -> dict[str, Any]:
    """Puissance et temperature par GPU, en lecture seule."""
    from app.benchmark import parse_probe

    raw = await _run_whitelisted(
        host=machine.host,
        port=machine.ssh_port,
        username=machine.ssh_user,
        secret=_machine_secret(machine),
        auth_type=machine.auth_type,
        pinned_fp=(getattr(machine, "host_key", None) or "").strip() or None,
        pinned_public_key=(getattr(machine, "host_key_public", None) or "").strip() or None,
        command=BENCHMARK_PROBE_COMMAND,
        machine_id=machine.id,
        audit_kind="benchmark-probe",
        actor=actor,
    )
    if not raw.get("ok"):
        return raw
    stdout = raw.get("stdout", "")
    text = ""
    if "### NVSMI" in stdout:
        text = stdout.split("### NVSMI", 1)[1]
        if "###" in text:
            text = text.split("###", 1)[0]
    return {"ok": True, "gpus": parse_probe(text), "stdout": stdout}
