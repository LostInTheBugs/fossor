"""Règles communes à Fossor et à l'agent : codes, jetons, limites.

Bibliothèque standard uniquement et Python 3.8 : ce module est embarqué dans
l'agent (:mod:`app.agent_bundle`).
"""

from __future__ import annotations

import base64
import hashlib
import re

PROTOCOL = 1
DEFAULT_PORT = 8009

#: Tailles maximales d'un relevé, compressé puis décompressé.
MAX_BODY = 2 * 1024 * 1024
MAX_REPORT = 12 * 1024 * 1024
MAX_SECTION = 2 * 1024 * 1024
MAX_API_BODY = 256 * 1024
MAX_API_PORTS = 16

TOKEN_RE = re.compile(r"^fossor1\.([A-Za-z0-9_-]{40,64})\.([0-9a-f]{64})$")
AGENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SERVER_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")

#: Le code est comparé à l'œil : il doit être court, donc coûteux à calculer.
#: Un intermédiaire qui voudrait fabriquer un code identique devrait essayer
#: environ 2^50 valeurs, chacune au prix de ces itérations.
_CODE_ITERATIONS = 100_000


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def make_token(secret: str, fingerprint: str) -> str:
    """Jeton d'installation : le secret et l'empreinte du certificat attendu."""
    return f"fossor1.{secret}.{fingerprint}"


def parse_token(token: str) -> tuple[str, str]:
    match = TOKEN_RE.match((token or "").strip())
    if not match:
        raise ValueError("Jeton d'installation illisible : recopiez-le en entier.")
    return match.group(1), match.group(2)


def pairing_code(fingerprint: str, agent_id: str, secret_sha256: str) -> str:
    """Code affiché des deux côtés lors d'une installation sans jeton.

    Il dépend du certificat **vu par l'agent** : si quelqu'un s'interpose entre
    la machine et Fossor, les deux codes diffèrent.
    """
    raw = hashlib.pbkdf2_hmac(
        "sha256",
        f"{fingerprint}|{agent_id}|{secret_sha256}".encode(),
        b"fossor-agent-pairing",
        _CODE_ITERATIONS,
    )
    text = base64.b32encode(raw).decode()[:10]
    return f"{text[:5]}-{text[5:]}"
