"""Fabrique ``fossor-agent.pyz``, le fichier unique installé sur les machines.

L'archive reprend les modules de relevé de **cette** version de Fossor : l'agent
et la collecte SSH ne peuvent donc pas diverger. Elle est reproductible, pour
que son empreinte soit la même à chaque démarrage.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = ("agent_protocol", "probe_commands", "cpu_stats", "external_miners")


@lru_cache(maxsize=1)
def bundle() -> tuple[bytes, str]:
    """``(contenu, empreinte SHA-256)`` de l'agent."""
    version = (ROOT / "VERSION").read_text().strip()
    files = {
        "__main__.py": (ROOT / "agent" / "__main__.py").read_bytes(),
        "fossor_agent.py": (ROOT / "agent" / "fossor_agent.py").read_bytes(),
        "_agent_version.py": f"VERSION = {version!r}\n".encode(),
        "app/__init__.py": b"",
    }
    for name in MODULES:
        files[f"app/{name}.py"] = (ROOT / "app" / f"{name}.py").read_bytes()
    buffer = io.BytesIO()
    buffer.write(b"#!/usr/bin/env python3\n")
    with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name])
    content = buffer.getvalue()
    return content, hashlib.sha256(content).hexdigest()
