"""Mise à jour d'un profil sur une machine (points 3 à 5).

Installation **à côté** (``/opt/fossor/miners/<logiciel>/<version>/``), bascule
de l'unité vers le nouveau chemin, redémarrage, puis vérification pendant N
minutes (10 par défaut) : unité active, hashrate ≥ X % de la moyenne d'avant
(90 % par défaut), pas de hausse des rejets.  En cas d'échec, retour
automatique à l'ancienne version : l'ancien dossier n'est **jamais** supprimé.

HiveOS : proposition seulement — le flight sheet pilote le mineur, Fossor
n'exécute aucune commande.

Aucune machine n'est touchée par les tests : le runner et le push sont
injectables, et la vérification lit l'état collecté (``machine_status``).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app import miner_remote as R
from app import miner_updates as MU
from app import miners as M
from app import miner_versions as MV
from app.installations import record_installation
from app.models import MachineStatus, Metric, MinerUpdateRun, ProfileInstallation


class UpgradeError(RuntimeError):
    """Mise à jour refusée ou impossible — message affichable tel quel."""


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _profile_entry(status: MachineStatus | None, profile) -> dict | None:
    if status is None or not status.profiles_json:
        return None
    try:
        entries = json.loads(status.profiles_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(entries, list):
        return None
    unit = M.unit_name({"name": profile.name})
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("unit") == unit or entry.get("name") == profile.name:
            return entry
    return None


def runtime(db, profile, machine) -> dict[str, Any]:
    """État collecté du profil : unité active, hashrate, rejets."""
    status = (
        db.query(MachineStatus)
        .filter(MachineStatus.machine_uuid == str(machine.uuid or ""))
        .first()
    )
    if status is None:
        return {"known": False, "active": None, "hashrate_hs": None, "rejected": None, "ts": None}
    entry = _profile_entry(status, profile)
    if entry is not None:
        active = entry.get("active")
        if active is None:
            active = entry.get("running")
        if active is None:
            active = entry.get("unit_active")
        return {
            "known": True,
            "active": None if active is None else bool(active),
            "hashrate_hs": entry.get("hashrate_hs"),
            "rejected": entry.get("rejected", status.rejected),
            "ts": status.ts,
        }
    return {
        "known": True,
        "active": bool(status.online),
        "hashrate_hs": status.total_hashrate_hs,
        "rejected": status.rejected,
        "ts": status.ts,
    }


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def baseline_hashrate(db, profile, machine, minutes: int = 30) -> float | None:
    """Moyenne d'avant : somme par collecte des métriques, sinon dernier connu."""
    since = _utc() - timedelta(minutes=max(1, int(minutes)))
    rows = (
        db.query(Metric)
        .filter(Metric.machine_uuid == str(machine.uuid or ""))
        .order_by(Metric.ts.asc())
        .all()
    )
    totals: dict[str, float] = {}
    for row in rows:
        moment = _parse_ts(row.ts)
        if moment is None or moment < since or row.hashrate_hs is None:
            continue
        totals[row.ts] = totals.get(row.ts, 0.0) + float(row.hashrate_hs)
    values = [value for value in totals.values() if value > 0]
    if values:
        return sum(values) / len(values)
    last = runtime(db, profile, machine).get("hashrate_hs")
    try:
        return float(last) if last is not None and float(last) > 0 else None
    except (TypeError, ValueError):
        return None


async def verify(
    db,
    profile,
    machine,
    *,
    baseline: float | None,
    min_pct: int,
    minutes: int,
    rejects_before: int | None,
    poll_seconds: int = 60,
    sleep=None,
    clock=None,
) -> dict[str, Any]:
    """Surveille pendant ``minutes`` ; échoue tôt si l'unité tombe."""
    pause = sleep or asyncio.sleep
    now = clock or time.monotonic
    deadline = now() + max(1, int(minutes)) * 60
    samples: list[dict[str, Any]] = []
    while True:
        await pause(poll_seconds)
        sample = runtime(db, profile, machine)
        samples.append(sample)
        if sample["active"] is False:
            return {
                "ok": False,
                "reason": "unité inactive pendant la vérification",
                "samples": len(samples),
                "hashrate_hs": sample["hashrate_hs"],
                "rejected": sample["rejected"],
            }
        if now() >= deadline:
            break
    last = samples[-1]
    hashrate = last.get("hashrate_hs")
    rejected = last.get("rejected")
    if baseline is None:
        return {"ok": False, "reason": "moyenne d'avant indisponible", "samples": len(samples)}
    if hashrate is None:
        return {"ok": False, "reason": "hashrate illisible", "samples": len(samples)}
    floor = float(baseline) * (float(min_pct) / 100.0)
    if float(hashrate) < floor:
        return {
            "ok": False,
            "reason": f"hashrate {float(hashrate):.3f} < {floor:.3f} ({min_pct} % de {float(baseline):.3f})",
            "samples": len(samples),
            "hashrate_hs": hashrate,
            "rejected": rejected,
        }
    if (
        rejects_before is not None
        and rejected is not None
        and int(rejected) > int(rejects_before)
    ):
        return {
            "ok": False,
            "reason": f"rejets en hausse : {int(rejected)} > {int(rejects_before)}",
            "samples": len(samples),
            "hashrate_hs": hashrate,
            "rejected": rejected,
        }
    return {
        "ok": True,
        "reason": "",
        "samples": len(samples),
        "hashrate_hs": hashrate,
        "rejected": rejected,
    }


def snapshot(profile) -> dict[str, Any]:
    return {
        "version": profile.version,
        "sha256": profile.sha256,
        "binary_path": profile.binary_path,
        "binary_source": profile.binary_source,
        "binary_stored": profile.binary_stored,
        "binary_kind": profile.binary_kind,
        "binary_size": profile.binary_size,
        "binary_url": profile.binary_url,
        "cmdline": profile.cmdline,
    }


def _restore(db, profile, saved: dict[str, Any]) -> None:
    for field, value in saved.items():
        setattr(profile, field, value)
    db.commit()
    db.refresh(profile)


def installed_dir(db, profile, machine) -> str:
    """Dossier réellement installé sur **cette** machine (chemin de l'installation)."""
    row = (
        db.query(ProfileInstallation)
        .filter(
            ProfileInstallation.profile_id == profile.id,
            ProfileInstallation.machine_id == machine.id,
        )
        .first()
    )
    if row is not None and str(row.path or "").strip():
        return str(row.path).rsplit("/", 1)[0]
    return M.install_dir(profile.software, profile.version)


def _switch(db, profile, prepared, old_dir: str | None = None) -> None:
    old_dir = old_dir or M.install_dir(profile.software, profile.version)
    profile.version = prepared.version
    profile.sha256 = prepared.sha256
    # ``binary_path`` reste le nom local du profil : le binaire extrait a été
    # installé sous ce nom, la cmdline n'a que le dossier de version à changer.
    profile.binary_source = "fossor"
    profile.binary_stored = prepared.archive_path
    profile.binary_kind = "tar.gz"
    profile.binary_size = prepared.size_bytes
    new_dir = M.install_dir(profile.software, prepared.version)
    profile.cmdline = str(profile.cmdline or "").replace(old_dir, new_dir)
    db.commit()
    db.refresh(profile)


def flight_sheet(profile, info: dict | None) -> dict[str, Any]:
    """Proposition HiveOS : le flight sheet reste maître, Fossor ne touche à rien."""
    return {
        "miner": str(profile.software or ""),
        "version": (info or {}).get("version") or "",
        "url": (info or {}).get("asset_url") or "",
        "md5": (info or {}).get("md5") or "",
        "note": "HiveOS : le flight sheet pilote le mineur — aucune action de Fossor",
    }


def _run(db, profile, machine, **fields) -> MinerUpdateRun:
    row = MinerUpdateRun(
        profile_id=profile.id,
        machine_id=machine.id,
        from_version=str(fields.pop("from_version", "")),
        to_version=str(fields.pop("to_version", "")),
        status=str(fields.pop("status", "running")),
        started_at=_iso(_utc()),
        **fields,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _finish(db, row: MinerUpdateRun, status: str, detail: dict[str, Any], **fields) -> None:
    row.status = status
    row.detail = json.dumps(detail, ensure_ascii=False)[:4000]
    row.finished_at = _iso(_utc())
    for field, value in fields.items():
        setattr(row, field, value)
    db.commit()


async def _exec(machine, step: R.Step, runner) -> dict[str, Any]:
    result = await (runner or R.default_runner)(
        machine, step.command(), stdin=step.stdin, timeout=step.timeout
    )
    if result.get("ok") is False:
        raise UpgradeError(
            f"{step.title} : connexion impossible — {result.get('stderr') or 'erreur SSH'}"
        )
    if result.get("status", 0) != 0 and not step.allow_fail:
        detail = (result.get("stderr") or result.get("stdout") or "").strip()[:300]
        raise UpgradeError(f"{step.title} : code {result.get('status')} — {detail}")
    return result


def _unit_path(profile) -> str:
    return f"{M.UNIT_DIR}/{M.unit_name({'name': profile.name})}"


def _script_steps(profile, prepared, machine, user: str) -> list[R.Step]:
    old_dir = M.install_dir(profile.software, profile.version)
    new_dir = M.install_dir(profile.software, prepared.version)
    # Le binaire de l'archive est posé **sous le nom du profil** : la cmdline du
    # profil reste valable, seul le dossier de version change.
    name = str(profile.binary_path or "").strip().lstrip("./") or prepared.binary_name
    extracted = f"{new_dir}/{str(prepared.binary_name or name).lstrip('/').lstrip('./')}"
    binary = M.binary_path(
        {
            "software": profile.software,
            "version": prepared.version,
            "binary_path": name,
        }
    )
    tmp = f"/tmp/fossor-miner-{prepared.sha256[:12]}.tar.gz"
    unit = _unit_path(profile)
    steps = [
        R.Step("dossier de la nouvelle version", R._sudo(user, "install", "-d", "-m", "0755", new_dir)),
        R.Step("empreinte de l'archive", R._sudo(user, "sha256sum", tmp)),
        R.Step("extraction à côté", R._sudo(user, "tar", "-xf", tmp, "-C", new_dir), timeout=R.INSTALL_TIMEOUT),
    ]
    if extracted != binary:
        steps.append(
            R.Step("binaire sous le nom du profil", R._sudo(user, "install", "-m", "0755", extracted, binary))
        )
    steps += [
        R.Step("binaire présent", R._sudo(user, "test", "-f", binary)),
        R.Step("binaire exécutable", R._sudo(user, "chmod", "0755", binary)),
        R.Step("bascule de l'unité", R._sudo(user, "sed", "-i", f"s|{old_dir}|{new_dir}|g", unit)),
        R.Step("rechargement systemd", R._sudo(user, "systemctl", "daemon-reload")),
        R.Step("redémarrage de l'unité", R._sudo(user, "systemctl", "restart", M.unit_name({"name": profile.name}))),
    ]
    return steps


def _rollback_steps(profile, saved: dict[str, Any], user: str, new_version: str) -> list[R.Step]:
    current = M.install_dir(profile.software, new_version)
    previous = saved.get("installed_dir") or M.install_dir(profile.software, saved["version"])
    unit = _unit_path(profile)
    return [
        R.Step("retour du chemin dans l'unité", R._sudo(user, "sed", "-i", f"s|{current}|{previous}|g", unit)),
        R.Step("rechargement systemd", R._sudo(user, "systemctl", "daemon-reload")),
        R.Step("redémarrage de l'ancienne version", R._sudo(user, "systemctl", "restart", M.unit_name({"name": profile.name}))),
        # L'ancienne version n'est jamais supprimée : aucun rm sur son dossier.
    ]


async def apply(
    db,
    profile,
    machine,
    *,
    version: str | None = None,
    verify_minutes: int | None = None,
    hashrate_min_pct: int | None = None,
    runner=None,
    push=None,
    sleep=None,
    clock=None,
    poll_seconds: int = 60,
    simulated: bool = False,
) -> dict[str, Any]:
    """Mise à jour réelle d'**une** machine, avec retour arrière automatique."""
    info = MU.latest(str(profile.software or "").strip().lower())
    if str(getattr(machine, "os_kind", "") or "") == "hiveos" or str(
        getattr(machine, "os_kind_detected", "") or ""
    ) == "hiveos":
        row = _run(
            db,
            profile,
            machine,
            from_version=profile.version,
            to_version=(info or {}).get("version") or "",
            status="proposal",
        )
        proposal = flight_sheet(profile, info)
        _finish(db, row, "proposal", proposal)
        return {
            "action": "proposal",
            "applied": False,
            "profile": profile.name,
            "machine": machine.name,
            "flight_sheet": proposal,
            "message": "HiveOS : proposition seulement, aucune action exécutée",
        }
    prepared = MV.prepared(db, profile, version)
    if prepared is None:
        raise UpgradeError("aucune version préparée : préparez l'archive (MD5 + SHA256) d'abord")
    if simulated:
        raise UpgradeError("machine en simulation : mise à jour réelle refusée")
    settings = MU.settings(db)
    minutes = int(verify_minutes if verify_minutes is not None else settings["verify_minutes"])
    pct = int(hashrate_min_pct if hashrate_min_pct is not None else settings["hashrate_min_pct"])
    baseline = baseline_hashrate(db, profile, machine)
    before = runtime(db, profile, machine)
    saved = snapshot(profile)
    old_dir = installed_dir(db, profile, machine)
    saved["installed_dir"] = old_dir
    user = R.service_user(machine)
    row = _run(
        db,
        profile,
        machine,
        from_version=saved["version"],
        to_version=prepared.version,
        status="running",
        baseline_hashrate=baseline,
        rejects_before=before.get("rejected"),
        verify_minutes=minutes,
    )
    archive = str(prepared.archive_path or "")
    tmp = f"/tmp/fossor-miner-{prepared.sha256[:12]}.tar.gz"
    try:
        if not archive or not os.path.isfile(archive):
            raise UpgradeError("archive préparée absente de Fossor : préparation à refaire")
        await (push or R._sftp_put)(machine, archive, tmp)
        await _exec(machine, R.Step("dossier de la nouvelle version", R._sudo(user, "install", "-d", "-m", "0755", M.install_dir(profile.software, prepared.version))), runner)
        digest = await _exec(machine, R.Step("empreinte de l'archive", R._sudo(user, "sha256sum", tmp)), runner)
        remote = (digest.get("stdout") or "").split()[0].strip().lower() if digest.get("stdout") else ""
        if remote != prepared.sha256.lower():
            raise UpgradeError(f"archive reçue : SHA256 {remote or 'illisible'} != préparé {prepared.sha256}")
        for step in _script_steps(profile, prepared, machine, user)[2:]:
            await _exec(machine, step, runner)
        _switch(db, profile, prepared, old_dir)
        verified = await verify(
            db, profile, machine,
            baseline=baseline, min_pct=pct, minutes=minutes,
            rejects_before=before.get("rejected"),
            poll_seconds=poll_seconds, sleep=sleep, clock=clock,
        )
    except UpgradeError as exc:
        _restore(db, profile, saved)
        _finish(db, row, "failed", {"error": str(exc)}, verified_hashrate=None)
        raise

    if verified["ok"]:
        record_installation(db, profile, machine, prepared.sha256, M.binary_path(
            {"software": profile.software, "version": prepared.version, "binary_path": profile.binary_path}
        ), "updated")
        _finish(
            db, row, "ok", verified, verified_hashrate=verified.get("hashrate_hs"),
            rejects_after=verified.get("rejected"),
        )
        return {
            "action": "updated",
            "applied": True,
            "profile": profile.name,
            "machine": machine.name,
            "from_version": saved["version"],
            "to_version": prepared.version,
            "baseline_hashrate": baseline,
            "verified": verified,
            "old_path_kept": M.install_dir(profile.software, saved["version"]),
        }

    # Échec : retour automatique, ancien dossier conservé et unité revérifiée.
    _restore(db, profile, saved)
    for step in _rollback_steps(profile, saved, user, prepared.version):
        await _exec(machine, step, runner)
    reverted = await verify(
        db, profile, machine,
        baseline=baseline, min_pct=pct, minutes=max(1, min(2, minutes)),
        rejects_before=None, poll_seconds=poll_seconds, sleep=sleep, clock=clock,
    )
    _finish(
        db, row, "rolled_back",
        {"failure": verified, "rollback": reverted},
        verified_hashrate=reverted.get("hashrate_hs"),
        rejects_after=reverted.get("rejected"),
    )
    return {
        "action": "rolled_back",
        "applied": False,
        "profile": profile.name,
        "machine": machine.name,
        "from_version": saved["version"],
        "to_version": prepared.version,
        "baseline_hashrate": baseline,
        "failure": verified,
        "rollback": reverted,
    }


def candidate_machines(db, profile) -> list[Any]:
    """Machines où le profil est installé, jamais les ASIC ni HiveOS en action."""
    from app.models import Machine

    rows = (
        db.query(Machine)
        .join(ProfileInstallation, ProfileInstallation.machine_id == Machine.id)
        .filter(ProfileInstallation.profile_id == profile.id)
        .order_by(Machine.name.asc())
        .all()
    )
    return [machine for machine in rows if str(getattr(machine, "machine_kind", "host")) != "asic"]


def runs(db, profile) -> list[dict[str, Any]]:
    rows = (
        db.query(MinerUpdateRun)
        .filter(MinerUpdateRun.profile_id == profile.id)
        .order_by(MinerUpdateRun.id.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "machine_id": row.machine_id,
            "from_version": row.from_version,
            "to_version": row.to_version,
            "status": row.status,
            "baseline_hashrate": row.baseline_hashrate,
            "verified_hashrate": row.verified_hashrate,
            "rejects_before": row.rejects_before,
            "rejects_after": row.rejects_after,
            "verify_minutes": row.verify_minutes,
            "detail": row.detail,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
        }
        for row in rows
    ]


async def deploy(db, profile, machines=None, **kwargs) -> dict[str, Any]:
    """Machine par machine ; la suivante seulement après une réussite."""
    from app import pilotage as PIL

    targets = list(machines) if machines is not None else candidate_machines(db, profile)
    reports: list[dict[str, Any]] = []
    proposals = 0
    for machine in targets:
        call = dict(kwargs)
        call["simulated"] = PIL.simulated_for(db, machine)
        report = await apply(db, profile, machine, **call)
        reports.append(report)
        # HiveOS : proposition consignée, la machine suivante continue.
        if report.get("action") == "proposal":
            proposals += 1
            continue
        if report.get("action") != "updated":
            return {
                "ok": False,
                "reports": reports,
                "stopped_at": machine.name,
                "remaining": [m.name for m in targets[len(reports):]],
            }
    return {
        "ok": True,
        "reports": reports,
        "stopped_at": "",
        "remaining": [],
        "proposal_only": bool(targets) and proposals == len(targets),
    }
