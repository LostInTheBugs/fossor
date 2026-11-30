"""Miner profiles, simulation switch and host-mode start/stop (§4.5, §4.6, §5.7)."""

from __future__ import annotations

import hashlib
import json
import uuid as uuid_lib
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import miner_remote as R
from app import miners as M
from app import pilotage
from app.ai_config import get_setting, set_setting
from app.database import get_db
from app.dependencies import require_login
from app.models import ActorEnum, AuditLog, Device, Machine, MinerProfile

router = APIRouter(prefix="/api", tags=["miners"])

SIMULATION_KEY = "simulation_mode"
DEFAULT_PROFILE_KEY = "default_miner_profile_id"
CONFIRM_WORD = "PILOTER"

PROFILE_FIELDS = (
    "name",
    "coin",
    "wallet",
    "pool",
    "software",
    "binary_url",
    "sha256",
    "binary_path",
    "version",
    "cmdline",
    "api_port",
    "api_kind",
    "binary_source",
    "binary_stored",
    "binary_size",
    "binary_kind",
    "wallet_mode",
    "execution_mode",
    "threads",
    "worker",
    "cpu_governor",
    "tty_wrapper",
    "kind",
    "node_binary",
    "datadir",
    "workers",
    "mining_cmdline",
    "enabled",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def simulation_enabled(db: Session) -> bool:
    """§5.7: the dry-run switch, **on** unless explicitly disabled."""
    value = get_setting(db, SIMULATION_KEY, True)
    return True if not isinstance(value, bool) else value


def default_profile_id(db: Session) -> int | None:
    value = get_setting(db, DEFAULT_PROFILE_KEY, None)
    return value if isinstance(value, int) else None


def profile_to_dict(profile: MinerProfile) -> dict:
    data = {field: getattr(profile, field) for field in PROFILE_FIELDS}
    if str(getattr(profile, "kind", "") or "") == "solo":
        # Un nœud solo porte une adresse de minage externe : traitée comme un
        # wallet, jamais renvoyée en clair, et sa commande est masquée.
        from app.external_miners import mask_command as _mask_command

        data["wallet"] = _mask_wallet(str(profile.wallet or ""))
        data["wallet_masked"] = True
        command = str(profile.mining_cmdline or "")
        if profile.wallet:
            command = command.replace(str(profile.wallet), _mask_wallet(str(profile.wallet)))
        data["mining_cmdline"] = _mask_command(command, max_len=300)
        data["cmdline"] = data["mining_cmdline"]
    data.update(
        {
            "id": profile.id,
            "uuid": profile.uuid,
            "enabled": bool(profile.enabled),
            "binary": (
                profile.node_binary
                if str(getattr(profile, "kind", "") or "") == "solo"
                else M.binary_path({"software": profile.software, "version": profile.version,
                                    "binary_path": profile.binary_path})
            ),
            "service": M.unit_name({"name": profile.name}),
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        }
    )
    return data


def _audit(db: Session, machine: Machine | None, action: str, result: str, output: str = "") -> None:
    db.add(
        AuditLog(
            actor=ActorEnum.fred,
            action=action,
            machine_id=machine.id if machine else None,
            object_ref=machine.name if machine else None,
            result=result,
            output=output[:500],
        )
    )
    db.commit()


def _get_profile(db: Session, profile_id: int) -> MinerProfile:
    profile = db.query(MinerProfile).filter(MinerProfile.id == profile_id).first()
    if profile is None:
        raise HTTPException(status_code=404, detail="Profil de minage introuvable")
    return profile


def _selected_profile(db: Session, machine: Machine, requested: int | None) -> MinerProfile:
    if requested:
        return _get_profile(db, requested)
    if machine.default_miner_profile_id:
        return _get_profile(db, machine.default_miner_profile_id)
    global_id = default_profile_id(db)
    if global_id:
        return _get_profile(db, global_id)
    raise HTTPException(
        status_code=400,
        detail="Aucun profil sélectionné : choisissez un profil ou définissez le token par défaut",
    )


def _gpu_indices(db: Session, machine: Machine) -> list[int]:
    rows = (
        db.query(Device)
        .filter(Device.machine_id == machine.id, Device.kind == "gpu")
        .order_by(Device.index.asc())
        .all()
    )
    from app.devices import integrated_hidden

    hide = integrated_hidden(db)
    return sorted(
        d.index for d in rows
        if d.present and d.enabled_for_mining and d.index is not None
        and not (d.integrated and hide)
    )


def _cpu_threads(db: Session, machine: Machine) -> int:
    cpu = (
        db.query(Device)
        .filter(Device.machine_id == machine.id, Device.kind == "cpu", Device.present == True)  # noqa: E712
        .first()
    )
    return int(cpu.threads or 1) if cpu else 1


def _require_pilotable(machine: Machine) -> None:
    if machine.auth_type != "fossor_key":
        raise HTTPException(
            status_code=400,
            detail="Le pilotage exige une machine en « clé Fossor » (compte dédié avec sudo)",
        )


# ── Settings ──────────────────────────────────────────────────────────
@router.get("/miner/settings")
def read_miner_settings(db: Session = Depends(get_db), _user=Depends(require_login)):
    from app import pilotage as PIL

    profiles = db.query(MinerProfile).order_by(MinerProfile.name.asc()).all()
    machines = PIL.pilotable_machines(db)
    armed = [machine.name for machine in machines if PIL.machine_armed(machine)]
    simulated = [machine.name for machine in machines if not PIL.machine_armed(machine)]
    from app.models import Machine

    asics = [
        name for (name,) in db.query(Machine.name)
        .filter(Machine.machine_kind == "asic", Machine.enabled.is_(True))  # noqa: E712
        .order_by(Machine.name.asc())
        .all()
    ]
    return {
        "simulation": simulation_enabled(db),
        "confirm_word": CONFIRM_WORD,
        "default_profile_id": default_profile_id(db),
        "meaning": "valeur par défaut des machines non armées",
        "pilotage": {
            "armed": armed,
            "simulated": simulated,
            "asics": asics,
            "real_count": len(armed),
            "simulated_count": len(simulated),
            "asic_count": len(asics),
            "all_simulated": not armed,
            "all_armed": bool(machines) and not simulated,
        },
        "profiles": [profile_to_dict(p) for p in profiles],
    }


@router.put("/miner/settings")
def write_miner_settings(
    data: dict, db: Session = Depends(get_db), _user=Depends(require_login)
):
    if "simulation" in data:
        wanted = bool(data.get("simulation"))
        if not wanted:
            if str(data.get("confirm") or "").strip() != CONFIRM_WORD:
                raise HTTPException(
                    status_code=400,
                    detail=f"Désactivation refusée : saisissez « {CONFIRM_WORD} » pour confirmer",
                )
        set_setting(db, SIMULATION_KEY, wanted)
        db.commit()
        _audit(
            db,
            None,
            "simulation",
            "ok",
            "simulation désactivée (confirmation saisie)" if not wanted else "simulation activée",
        )
    if "default_profile_id" in data:
        value = data.get("default_profile_id")
        if value in (None, "", 0):
            set_setting(db, DEFAULT_PROFILE_KEY, None)
        else:
            profile = _get_profile(db, int(value))
            set_setting(db, DEFAULT_PROFILE_KEY, profile.id)
        db.commit()
        _audit(db, None, "default-profile", "ok", f"profil par défaut : {data.get('default_profile_id')}")
    return read_miner_settings(db=db, _user=None)


# ── Profiles CRUD ─────────────────────────────────────────────────────
@router.get("/miner/profiles")
def list_profiles(db: Session = Depends(get_db), _user=Depends(require_login)):
    from app import miner_updates as MU

    rows = db.query(MinerProfile).order_by(MinerProfile.name.asc()).all()
    badges = MU.badges(rows)
    return [{**profile_to_dict(p), **badges.get(p.id, {})} for p in rows]


@router.get("/miner/updates")
def miner_updates_status(db: Session = Depends(get_db), _user=Depends(require_login)):
    """Veille des mineurs : cache des releases + badge par profil + réglages."""
    from app import miner_updates as MU

    rows = db.query(MinerProfile).order_by(MinerProfile.name.asc()).all()
    badges = MU.badges(rows)
    softwares = sorted({str(p.software or "").strip().lower() for p in rows} - {""})
    cached = [MU.cached(software) or {"software": software, "latest": None, "checked_at": None}
              for software in softwares]
    return {
        "softwares": cached,
        "repos": {software: MU.REPOS.get(software) for software in softwares},
        "profiles": [
            {
                "id": p.id,
                "name": p.name,
                "software": p.software,
                "version": p.version,
                "update_available": badges[p.id]["update_available"],
                "update_version": badges[p.id]["update_version"],
                "latest_version": badges[p.id].get("latest_version", ""),
            }
            for p in rows
        ],
        "settings": MU.settings(db),
    }


@router.post("/miner/updates/check")
async def miner_updates_check(
    data: dict | None = None, db: Session = Depends(get_db), _user=Depends(require_login)
):
    """Relit l'API GitHub d'un logiciel (force=true), MD5 publié compris."""
    from app import miner_updates as MU

    software = str((data or {}).get("software") or "srbminer").strip().lower()
    if software not in MU.REPOS:
        raise HTTPException(status_code=400, detail=f"logiciel sans dépôt GitHub connu : {software}")
    payload = await MU.check_software(software, force=bool((data or {}).get("force", True)))
    _audit(
        db,
        None,
        "miner-update-check",
        "ok" if not payload.get("error") else "fail",
        f"{software} : {(payload.get('latest') or {}).get('version') or payload.get('error') or ''}",
    )
    return payload


@router.post("/miner/profiles", status_code=201)
def create_profile(data: dict, db: Session = Depends(get_db), _user=Depends(require_login)):
    try:
        clean = M.validate_profile(data)
    except M.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if db.query(MinerProfile).filter(MinerProfile.name == clean["name"]).first():
        raise HTTPException(status_code=400, detail="Un profil porte déjà ce nom")
    profile = MinerProfile(uuid=str(uuid_lib.uuid4()), enabled=bool(data.get("enabled", True)), **{
        key: clean[key]
        for key in PROFILE_FIELDS
        if key in clean and key not in ("enabled",)
    })
    db.add(profile)
    db.commit()
    db.refresh(profile)
    _audit(db, None, "miner-profile-create", "ok", f"{profile.name} ({profile.coin})")
    return profile_to_dict(profile)


def _mask_wallet(wallet: str) -> str:
    """Aperçu non réversible d'un wallet : jamais la valeur en clair."""
    value = str(wallet or "")
    return f"{value[:4]}…{value[-4:]}" if len(value) > 8 else "…"


def _duplicate_dict(profile: MinerProfile) -> dict:
    """Profil copié : le wallet reste masqué, même dans la réponse."""
    data = profile_to_dict(profile)
    data["wallet"] = _mask_wallet(profile.wallet)
    data["wallet_masked"] = True
    return data


@router.post("/miner/profiles/{profile_id}/duplicate", status_code=201)
def duplicate_profile(
    profile_id: int, data: dict, db: Session = Depends(get_db), _user=Depends(require_login)
):
    """Copie un profil vers une autre machine — sans installation ni lancement.

    Le worker et le nom du service systemd sont recalculés pour la machine
    cible ; le wallet est copié en base mais n'apparaît jamais dans la réponse
    ni dans le journal d'audit.
    """
    source = _get_profile(db, profile_id)
    try:
        machine_id = int(data.get("machine_id") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="machine_id invalide")
    if not machine_id:
        raise HTTPException(status_code=400, detail="Machine cible requise")
    machine = db.query(Machine).filter(Machine.id == machine_id).first()
    if machine is None:
        raise HTTPException(status_code=404, detail="Machine cible introuvable")
    name = str(data.get("name") or f"{source.name} (copie)").strip()
    if not 1 <= len(name) <= 60:
        raise HTTPException(status_code=400, detail="nom du profil : 1 à 60 caractères")
    if db.query(MinerProfile).filter(MinerProfile.name == name).first():
        raise HTTPException(status_code=400, detail="Un profil porte déjà ce nom — renommez la copie")
    worker = str(data.get("worker") or M.worker_name(machine.name)).strip()
    merged = {field: getattr(source, field) for field in PROFILE_FIELDS}
    merged.update({"name": name, "worker": worker})
    try:
        clean = M.validate_profile(merged)
    except M.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    profile = MinerProfile(
        uuid=str(uuid_lib.uuid4()),
        enabled=bool(data.get("enabled", source.enabled)),
        **{key: clean[key] for key in PROFILE_FIELDS if key in clean and key != "enabled"},
    )
    # validate_profile ne rend pas les champs d'archive : sans cette copie le
    # profil dupliqué garderait le sha256 de la source sans binaire, donc il ne
    # serait ni poussable ni démarrable. Le fichier est **recopié** sous l'uuid
    # du nouveau profil : supprimer la source ne casse pas la copie.
    binary_warning = None
    source_stored = str(source.binary_stored or "").strip()
    if source_stored:
        from app import binaries as B

        try:
            src_path = B.stored_path(
                {
                    "uuid": source.uuid,
                    "binary_stored": source_stored,
                    "binary_kind": source.binary_kind,
                }
            )
            blob = src_path.read_bytes()
        except (B.BinaryError, OSError):
            raise HTTPException(
                status_code=409,
                detail=f"binaire source corrompu : fichier absent ou illisible ({source_stored})",
            )
        digest = hashlib.sha256(blob).hexdigest()
        if not source.sha256 or digest != str(source.sha256).strip().lower():
            raise HTTPException(
                status_code=409,
                detail=f"binaire source corrompu : SHA256 {digest} != {source.sha256 or '(vide)'}",
            )
        try:
            saved = B.save_binary(profile.uuid, blob)
        except B.BinaryError as exc:
            raise HTTPException(status_code=409, detail=f"binaire source corrompu : {exc}")
        profile.binary_stored = saved["path"]
        profile.binary_size = saved["size"]
        profile.binary_kind = saved["kind"]
        profile.sha256 = saved["sha256"]
    else:
        binary_warning = "aucun binaire stocké : à téléverser ou importer"
    db.add(profile)
    db.commit()
    db.refresh(profile)
    service = M.unit_name({"name": profile.name})
    # Aucune installation, aucun lancement : seule la ligne de profil est créée.
    _audit(
        db,
        machine,
        "miner-profile-duplicate",
        "ok",
        f"{profile.name} ← {source.name} (machine {machine.name}, service {service})",
    )
    result = _duplicate_dict(profile)
    result["duplicate_of"] = source.id
    result["machine_id"] = machine.id
    result["worker"] = profile.worker
    result["service"] = service
    if binary_warning:
        result["binary_warning"] = binary_warning
    return result


@router.post("/miner/profiles/{profile_id}/binary")
async def upload_profile_binary(
    profile_id: int, data: dict, db: Session = Depends(get_db), user=Depends(require_login)
):
    """Archive du mineur déposée dans Fossor : SHA256 calculé, affiché et vérifié."""
    import base64
    import binascii

    from app import binaries as B

    profile = _get_profile(db, profile_id)
    raw = str(data.get("content_b64") or "")
    try:
        blob = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="contenu base64 invalide")
    try:
        saved = B.save_binary(profile.uuid, blob)
    except B.BinaryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    profile.binary_source = "fossor"
    profile.binary_stored = saved["path"]
    profile.binary_size = saved["size"]
    profile.binary_kind = saved["kind"]
    profile.sha256 = saved["sha256"]
    profile.updated_at = _now()
    db.commit()
    db.refresh(profile)
    _audit(db, None, "miner-profile-binary", "ok",
           f"{profile.name} : {saved['size']} octets, sha256 {saved['sha256']}")
    return {"profile_id": profile.id, **saved}


@router.get("/miner/profiles/{profile_id}/installations")
def list_profile_installations(
    profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)
):
    from app import installations as I

    profile = _get_profile(db, profile_id)
    return {"profile_id": profile.id, "installations": I.installations(db, profile.id)}


@router.post("/miner/profiles/{profile_id}/adopt")
async def adopt_profile_binary(
    profile_id: int, data: dict, db: Session = Depends(get_db), user=Depends(require_login)
):
    """Adopte le binaire déjà installé : SHA256 lu à distance, comparé, aucun envoi."""
    from app import installations as I
    from app.models import Machine

    profile = _get_profile(db, profile_id)
    machine = db.get(Machine, int(data.get("machine_id") or 0))
    if machine is None:
        raise HTTPException(status_code=404, detail="Machine introuvable")
    try:
        result = await I.adopt(db, profile, machine, actor=user)
    except I.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(db, None, "adopt", "ok", f"{profile.name} · {machine.name} · sha256 {result['sha256']}")
    return result


@router.post("/miner/profiles/{profile_id}/binary/import")
async def import_profile_binary(
    profile_id: int, data: dict, db: Session = Depends(get_db), user=Depends(require_login)
):
    """Importe dans Fossor le binaire installé sur une machine (SFTP + SHA256)."""
    from app import installations as I
    from app.models import Machine

    profile = _get_profile(db, profile_id)
    machine = db.get(Machine, int(data.get("machine_id") or 0))
    if machine is None:
        raise HTTPException(status_code=404, detail="Machine introuvable")
    try:
        result = await I.import_from_machine(db, profile, machine, actor=user)
    except I.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(db, None, "binary-import", "ok", f"{profile.name} · {machine.name} · {result['size']} octets")
    return result


@router.get("/miner/profiles/{profile_id}/binary")
def read_profile_binary(profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)):
    from app import binaries as B

    profile = _get_profile(db, profile_id)
    return B.metadata(profile_to_dict(profile))


@router.get("/miner/profiles/{profile_id}/update/versions")
def list_profile_versions(
    profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)
):
    from app import miner_versions as MV

    profile = _get_profile(db, profile_id)
    return MV.history(db, profile)


@router.post("/miner/profiles/{profile_id}/update/prepare", status_code=201)
def prepare_profile_update(
    profile_id: int,
    data: dict | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_login),
):
    """Télécharge et contrôle l'archive dans Fossor ; aucune machine touchée."""
    from app import miner_updates as MU
    from app import miner_versions as MV

    profile = _get_profile(db, profile_id)
    try:
        result = MV.prepare(db, profile, (data or {}).get("version"))
    except MU.UpdateError as exc:
        _audit(db, None, "miner-update-prepare", "fail", f"{profile.name} : {exc}")
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(
        db,
        None,
        "miner-update-prepare",
        "ok",
        f"{profile.name} : {result['version']} · md5 {result['md5']} · sha256 {result['sha256'][:12]}",
    )
    return result


@router.get("/miner/profiles/{profile_id}/update/runs")
def list_profile_update_runs(
    profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)
):
    from app import miner_upgrade as UP

    return UP.runs(db, _get_profile(db, profile_id))


@router.post("/miner/profiles/{profile_id}/update/apply")
async def apply_profile_update(
    profile_id: int,
    data: dict | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_login),
):
    """Met à jour **une** machine ; retour automatique si la vérification échoue."""
    from app import miner_upgrade as UP
    from app import pilotage as PIL

    data = data or {}
    if data.get("machine_id") in (None, ""):
        raise HTTPException(status_code=400, detail="machine_id requis : une machine à la fois")
    profile = _get_profile(db, profile_id)
    machine = _machine(db, int(data["machine_id"]))
    simulated = PIL.simulated_for(db, machine)
    try:
        report = await UP.apply(
            db,
            profile,
            machine,
            version=data.get("version"),
            verify_minutes=data.get("verify_minutes"),
            hashrate_min_pct=data.get("hashrate_min_pct"),
            simulated=bool(simulated),
        )
    except UP.UpgradeError as exc:
        _audit(db, machine, "miner-update-apply", "fail", f"{profile.name} : {exc}")
        raise HTTPException(status_code=409, detail=str(exc))
    _audit(
        db,
        machine,
        "miner-update-apply",
        "ok" if report.get("action") == "updated" else str(report.get("action")),
        f"{profile.name} : {report.get('from_version')} → {report.get('to_version')}",
    )
    return report


@router.put("/miner/update/settings")
def write_miner_update_settings(
    data: dict, db: Session = Depends(get_db), _user=Depends(require_login)
):
    """Réglages : vérification (minutes, seuil %) et mise à jour auto (défaut : non)."""
    from app import miner_updates as MU

    try:
        values = MU.save_settings(db, data or {})
    except MU.UpdateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(
        db,
        None,
        "miner-update-settings",
        "ok",
        f"auto={values['auto_update']} · {values['verify_minutes']} min · {values['hashrate_min_pct']} %",
    )
    return values


@router.post("/miner/profiles/{profile_id}/update/deploy")
async def deploy_profile_update(
    profile_id: int,
    data: dict | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_login),
):
    """Déploiement progressif : machine par machine, arrêt au premier échec."""
    from app import miner_upgrade as UP

    data = data or {}
    profile = _get_profile(db, profile_id)
    machines = None
    if data.get("machine_ids"):
        machines = [_machine(db, int(machine_id)) for machine_id in data["machine_ids"]]
    try:
        report = await UP.deploy(
            db,
            profile,
            machines,
            version=data.get("version"),
            verify_minutes=data.get("verify_minutes"),
            hashrate_min_pct=data.get("hashrate_min_pct"),
        )
    except UP.UpgradeError as exc:
        _audit(db, None, "miner-update-deploy", "fail", f"{profile.name} : {exc}")
        raise HTTPException(status_code=409, detail=str(exc))
    _audit(
        db,
        None,
        "miner-update-deploy",
        "ok" if report.get("ok") else "stopped",
        f"{profile.name} : {len(report.get('reports', []))} machine(s), arrêt {report.get('stopped_at') or 'aucun'}",
    )
    return report


@router.get("/miner/profiles/{profile_id}")
def read_profile(profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)):
    return profile_to_dict(_get_profile(db, profile_id))


@router.put("/miner/profiles/{profile_id}")
def update_profile(
    profile_id: int, data: dict, db: Session = Depends(get_db), _user=Depends(require_login)
):
    profile = _get_profile(db, profile_id)
    merged = {field: getattr(profile, field) for field in PROFILE_FIELDS}
    merged.update({k: v for k, v in data.items() if k in PROFILE_FIELDS})
    try:
        clean = M.validate_profile(merged)
    except M.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    for field in PROFILE_FIELDS:
        if field in clean:
            setattr(profile, field, clean[field])
    if "enabled" in data:
        profile.enabled = bool(data["enabled"])
    profile.updated_at = _now()
    db.commit()
    db.refresh(profile)
    _audit(db, None, "miner-profile-update", "ok", profile.name)
    return profile_to_dict(profile)


@router.delete("/miner/profiles/{profile_id}")
def delete_profile(profile_id: int, db: Session = Depends(get_db), _user=Depends(require_login)):
    profile = _get_profile(db, profile_id)
    name = profile.name
    db.query(Machine).filter(Machine.default_miner_profile_id == profile.id).update(
        {Machine.default_miner_profile_id: None}
    )
    if default_profile_id(db) == profile.id:
        set_setting(db, DEFAULT_PROFILE_KEY, None)
    db.delete(profile)
    db.commit()
    _audit(db, None, "miner-profile-delete", "ok", name)
    return {"ok": True}


# ── Machine miner actions ─────────────────────────────────────────────
def _machine(db: Session, machine_id: int) -> Machine:
    machine = db.query(Machine).filter(Machine.id == machine_id).first()
    if machine is None:
        raise HTTPException(status_code=404, detail="Machine introuvable")
    return machine


@router.get("/machines/{machine_id}/miner")
def machine_miner_view(
    machine_id: int, db: Session = Depends(get_db), _user=Depends(require_login)
):
    machine = _machine(db, machine_id)
    profiles = db.query(MinerProfile).filter(MinerProfile.enabled == True).order_by(  # noqa: E712
        MinerProfile.name.asc()
    ).all()
    chosen = machine.default_miner_profile_id or default_profile_id(db)
    return {
        "simulation": pilotage.simulated_for(db, machine),
        "machine_id": machine.id,
        "auth_type": machine.auth_type,
        "pilotable": machine.auth_type == "fossor_key",
        "selected_profile_id": chosen,
        "selection_meaning": (
            "Profil sélectionné au niveau de la machine. Vide = chaque device "
            "suit son token par défaut (plusieurs profils possibles)."
        ),
        "gpus": _gpu_indices(db, machine),
        "threads": _cpu_threads(db, machine),
        "profiles": [profile_to_dict(p) for p in profiles],
    }


@router.post("/machines/{machine_id}/miner/start")
async def start_miner(
    machine_id: int, data: dict | None = None, db: Session = Depends(get_db), _user=Depends(require_login)
):
    data = data or {}
    machine = _machine(db, machine_id)
    _require_pilotable(machine)
    profile = _selected_profile(db, machine, data.get("profile_id"))
    if not profile.enabled:
        raise HTTPException(status_code=400, detail="Profil désactivé")
    # §4.2 bis : au démarrage, si la charge prévue dépasse 80 %, demander une
    # confirmation explicite au lieu de lancer à l'aveugle.
    from app.routers.psu import evaluate_machine_power

    power = evaluate_machine_power(db, machine)
    if power["worst_load_pct"] > 80 and not data.get("confirm_overload"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "psu_overload",
                "message": (
                    f"Charge prévue de {power['worst_load_pct']} % sur "
                    f"{power['worst_psu'] or 'une alimentation'} : confirmez le démarrage"
                ),
                "worst_load_pct": power["worst_load_pct"],
                "worst_psu": power["worst_psu"],
            },
        )
    try:
        gpus = _gpu_indices(db, machine)
        threads = int(data.get("threads") or profile.threads or _cpu_threads(db, machine))
        values = M.build_values(
            profile_to_dict(profile),
            worker=M.worker_name(machine.name),
            gpus=gpus,
            threads=threads,
            api_port=profile.api_port,
        )
        argv = M.render_argv(profile_to_dict(profile), values)
    except (M.ProfileError, ValueError) as exc:
        _audit(db, machine, "miner-start", "fail", str(exc))
        raise HTTPException(status_code=400, detail=str(exc))

    simulated = pilotage.simulated_for(db, machine)
    try:
        result = await R.start(machine, profile_to_dict(profile), argv, simulated=simulated, user=R.service_user(machine))
    except R.MinerError as exc:
        _audit(db, machine, "miner-start", "fail", f"{profile.name} : {exc}")
        raise HTTPException(status_code=409, detail=str(exc))

    result["profile"] = profile.name
    result["argv"] = argv
    # 2026.11.039 : un démarrage réel réussi prouve l'installation —
    # profil, machine, SHA256 et chemin sont enregistrés (idempotent).
    if not simulated:
        import logging

        from app.installations import installed_path, record_installation

        digest = str(profile.sha256 or "").strip().lower()
        if len(digest) == 64:
            try:
                record_installation(
                    db, profile, machine, digest, installed_path(profile), "started"
                )
                result["installation"] = "started"
            except Exception:  # l'installation ne casse jamais un démarrage réussi
                logging.getLogger(__name__).warning(
                    "installation non enregistrée après démarrage", exc_info=True
                )
    _audit(
        db,
        machine,
        "miner-start",
        "simulated" if simulated else "ok",
        json.dumps({"profil": profile.name, "commandes": result.get("commands", [])}, ensure_ascii=False),
    )
    return result


@router.post("/machines/{machine_id}/miner/stop")
async def stop_miner(
    machine_id: int, data: dict | None = None, db: Session = Depends(get_db), _user=Depends(require_login)
):
    data = data or {}
    machine = _machine(db, machine_id)
    _require_pilotable(machine)
    profile = _selected_profile(db, machine, data.get("profile_id"))
    simulated = pilotage.simulated_for(db, machine)
    try:
        result = await R.stop(
            machine, profile_to_dict(profile), simulated=simulated, user=R.service_user(machine)
        )
    except R.MinerError as exc:
        _audit(db, machine, "miner-stop", "fail", f"{profile.name} : {exc}")
        raise HTTPException(status_code=409, detail=str(exc))
    _audit(
        db,
        machine,
        "miner-stop",
        "simulated" if simulated else "ok",
        json.dumps({"profil": profile.name, "commandes": result.get("commands", [])}, ensure_ascii=False),
    )
    return result


@router.get("/machines/{machine_id}/miner/status")
async def miner_status(
    machine_id: int,
    profile_id: int | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_login),
):
    machine = _machine(db, machine_id)
    _require_pilotable(machine)
    from app.collector import active_profiles
    from app.models import MachineStatus, RawCollection

    if profile_id:
        profiles = [_get_profile(db, profile_id)]
    else:
        stdout = ""
        if machine.uuid:
            raw = (
                db.query(RawCollection)
                .filter(RawCollection.machine_uuid == machine.uuid)
                .first()
            )
            stdout = (raw.stdout or "") if raw else ""
        profiles = active_profiles(db, machine, stdout)
        if not profiles:
            # Compatibilité : ancienne sélection (machine ou globale), sinon 400.
            profiles = [_selected_profile(db, machine, None)]
    simulated = pilotage.simulated_for(db, machine)
    stored: dict[int, dict] = {}
    row = (
        db.query(MachineStatus)
        .filter(MachineStatus.machine_uuid == machine.uuid)
        .first()
        if machine.uuid else None
    )
    if row is not None and row.profiles_json:
        try:
            stored = {
                int(item["profile_id"]): item
                for item in json.loads(row.profiles_json)
                if item.get("profile_id") is not None
            }
        except (TypeError, ValueError):
            stored = {}
    entries: list[dict] = []
    for profile in profiles:
        data = profile_to_dict(profile)
        entry = {
            "profile_id": profile.id,
            "name": profile.name,
            "unit": data["service"],
            "coin": profile.coin or "",
            "api_port": profile.api_port or None,
            "active": False,
            "state": "inconnu",
            "pid": None,
            "uptime_s": None,
            "hashrate_hs": None,
            "accepted": None,
            "rejected": None,
        }
        try:
            result = await R.status(
                machine, data, simulated=simulated, user=R.service_user(machine)
            )
            state = result.get("status") or {}
            entry.update({
                "active": bool(state.get("running")),
                "state": state.get("state") or "inconnu",
                "pid": state.get("pid"),
                "uptime_s": state.get("uptime_s"),
                "hashrate_hs": state.get("hashrate_hs"),
            })
        except R.MinerError as exc:
            entry["error"] = str(exc)
        previous = stored.get(profile.id) or {}
        if entry.get("hashrate_hs") is None:
            entry["hashrate_hs"] = previous.get("hashrate_hs")
        entry["accepted"] = previous.get("accepted")
        entry["rejected"] = previous.get("rejected")
        entries.append(entry)
    first = entries[0]
    result = {
        "profiles": entries,
        "profile": first["name"],
        "simulated": simulated,
        "simulation": simulated,
        "status": {
            "running": first["active"],
            "state": first["state"],
            "pid": first["pid"],
            "uptime_s": first["uptime_s"],
            "hashrate_hs": first["hashrate_hs"],
            "service": first["unit"],
        },
    }
    _audit(
        db,
        machine,
        "miner-status",
        "simulated" if simulated else "ok",
        json.dumps({"profil": profile.name}, ensure_ascii=False),
    )
    return result
