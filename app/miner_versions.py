"""Préparation d'une version de mineur **dans** Fossor (point 2).

Téléchargement de l'archive publiée, contrôle du MD5 **publié dans la release**
(refus si absent ou différent), extraction du binaire attendu
(``binary_path`` du profil), SHA256 enregistré, archive stockée comme les
binaires actuels.  Aucune machine n'est touchée ici : la préparation ne fait
que produire un état local vérifiable.
"""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
import urllib.error
import urllib.request
import zipfile
from typing import Any

from app import binaries
from app import miner_catalogue as MC
from app import miner_updates as MU
from app.models import MinerVersion

MAX_BYTES = binaries.MAX_BINARY_BYTES

#: Téléchargeur injectable (tests hors ligne, miroir interne).
DOWNLOADER = None


def _http_bytes(url: str, timeout: int = 120) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "fossor/miner-update", "Accept": "*/*"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise MU.UpdateError(f"téléchargement refusé : HTTP {exc.code}") from exc


def download(url: str, downloader=None) -> bytes:
    blob = (downloader or DOWNLOADER or _http_bytes)(url)
    if not isinstance(blob, (bytes, bytearray)):
        raise MU.UpdateError("téléchargement invalide : octets attendus")
    if not blob:
        raise MU.UpdateError("archive vide")
    if len(blob) > MAX_BYTES:
        raise MU.UpdateError(f"archive trop volumineuse ({len(blob)} octets, 512 Mo max)")
    return bytes(blob)


def _members(blob: bytes, kind: str) -> list[tuple[str, bytes]]:
    if kind == "elf":
        return []
    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            return [
                (info.filename, archive.read(info))
                for info in archive.infolist()
                if not info.is_dir()
            ]
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as archive:
        found = []
        for member in archive.getmembers():
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            found.append((member.name, handle.read()))
        return found


def _matches(members: list[tuple[str, bytes]], wanted: str) -> list[tuple[str, bytes]]:
    """Fichiers de l'archive correspondant à ``wanted``, du plus précis au moins précis."""
    exact = [(name, data) for name, data in members if name.lstrip("./") == wanted]
    nested = [
        (name, data)
        for name, data in members
        if name.lstrip("./").endswith("/" + wanted)
    ]
    base = os.path.basename(wanted)
    by_base = [(name, data) for name, data in members if os.path.basename(name) == base]
    return exact or nested or by_base


def extract_binary(
    blob: bytes, kind: str, expected: str, canonical: str = ""
) -> tuple[str, bytes]:
    """Binaire attendu dans l'archive ; refuse l'ambiguïté.

    ``expected`` est le ``binary_path`` du profil (nom local possible, ex.
    ``srbminer_compute``) ; ``canonical`` est le nom publié par l'éditeur (ex.
    ``SRBMiner-MULTI``), cherché seulement si le nom local n'apparaît pas.
    """
    wanted = str(expected or "").strip().lstrip("./")
    if not wanted:
        raise MU.UpdateError("profil sans binary_path : binaire attendu inconnu")
    if kind == "elf":
        return os.path.basename(wanted), blob
    members = _members(blob, kind)
    if not members:
        raise MU.UpdateError("archive sans fichier : binaire attendu introuvable")
    candidates = _matches(members, wanted)
    label = wanted
    canonical = str(canonical or "").strip().lstrip("./")
    if not candidates and canonical:
        candidates = _matches(members, canonical)
        label = f"{wanted} (nom canonique {canonical})"
    if not candidates:
        raise MU.UpdateError(f"binaire attendu absent de l'archive : {label}")
    if len(candidates) > 1:
        names = ", ".join(sorted(name for name, _ in candidates)[:4])
        raise MU.UpdateError(f"binaire attendu ambigu dans l'archive : {label} ({names})")
    name, data = candidates[0]
    if not data:
        raise MU.UpdateError(f"binaire vide dans l'archive : {name}")
    return name, data


def _row(db, profile, version: str) -> MinerVersion | None:
    return (
        db.query(MinerVersion)
        .filter(MinerVersion.profile_id == profile.id, MinerVersion.version == version)
        .first()
    )


def prepare(db, profile, version: str | None = None, downloader=None) -> dict[str, Any]:
    """Prépare la dernière version publiée pour un profil.  Lève ``UpdateError``."""
    info = MU.latest(str(profile.software or "").strip().lower())
    if not info:
        raise MU.UpdateError(
            "aucune release en cache pour ce logiciel : lancez d'abord la veille des versions"
        )
    if version and str(version).strip() != info["version"]:
        raise MU.UpdateError(
            f"version demandée {version} != dernière publiée {info['version']} : veille à relancer"
        )
    if not info.get("md5"):
        raise MU.UpdateError(
            "MD5 publié absent de la release : préparation refusée (aucune empreinte de référence)"
        )
    blob = download(info["asset_url"], downloader)
    digest = hashlib.md5(blob).hexdigest()
    if digest != str(info["md5"]).lower():
        raise MU.UpdateError(
            f"MD5 différent : archive {digest} != publié {info['md5']} — rien préparé"
        )
    try:
        kind = binaries.detect_kind(blob)
    except binaries.BinaryError as exc:
        raise MU.UpdateError(str(exc)) from exc
    if kind not in ("tar.gz", "tar.xz", "zip", "elf"):
        raise MU.UpdateError(f"format d'archive non géré : {kind}")
    binary_name, binary_bytes = extract_binary(
        blob, kind, profile.binary_path, MC.canonical_binary(profile.software)
    )
    binary_sha256 = hashlib.sha256(binary_bytes).hexdigest()
    try:
        stored = binaries.save_binary(f"{profile.uuid}-{info['version']}", blob)
    except binaries.BinaryError as exc:
        raise MU.UpdateError(str(exc)) from exc

    row = _row(db, profile, info["version"])
    if row is None:
        row = MinerVersion(profile_id=profile.id, version=info["version"])
        db.add(row)
    row.software = str(profile.software)
    row.md5 = digest
    row.sha256 = stored["sha256"]
    row.archive_path = stored["path"]
    row.binary_name = binary_name
    row.binary_sha256 = binary_sha256
    row.size_bytes = stored["size"]
    row.status = "prepared"
    db.commit()
    db.refresh(row)
    return {
        "profile_id": profile.id,
        "profile": profile.name,
        "software": profile.software,
        "version": row.version,
        "md5": row.md5,
        "sha256": row.sha256,
        "archive_path": row.archive_path,
        "binary_name": row.binary_name,
        "binary_sha256": row.binary_sha256,
        "size_bytes": row.size_bytes,
        "status": row.status,
    }


def prepared(db, profile, version: str | None = None) -> MinerVersion | None:
    query = db.query(MinerVersion).filter(
        MinerVersion.profile_id == profile.id, MinerVersion.status == "prepared"
    )
    if version:
        query = query.filter(MinerVersion.version == str(version))
    return query.order_by(MinerVersion.id.desc()).first()


def history(db, profile) -> list[dict[str, Any]]:
    rows = (
        db.query(MinerVersion)
        .filter(MinerVersion.profile_id == profile.id)
        .order_by(MinerVersion.id.desc())
        .all()
    )
    return [
        {
            "version": row.version,
            "md5": row.md5,
            "sha256": row.sha256,
            "binary_sha256": row.binary_sha256,
            "archive_path": row.archive_path,
            "status": row.status,
            "created_at": row.created_at,
        }
        for row in rows
    ]
