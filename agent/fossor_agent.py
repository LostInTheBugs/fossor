"""Agent Fossor : envoie les relevés d'une machine de minage à Fossor.

* L'agent ouvre lui-même la connexion ; aucun port n'est ouvert sur la machine.
* Il n'exécute **aucune** commande reçue du réseau. Fossor ne peut lui demander
  que des ports d'API de mineur à lire sur 127.0.0.1 et une nouvelle détection
  du matériel, deux lectures écrites ici.
* Les commandes de relevé sont celles de la collecte SSH (``app.probe_commands``).
* Le certificat de Fossor est épinglé : rien n'est envoyé à un autre serveur.

Bibliothèque standard uniquement, Python 3.8 ou plus récent.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request

from app import agent_protocol as P
from app.cpu_stats import plan_cpu_probes
from app.probe_commands import WHITELISTED_COMMANDS, cpu_probe_command

CONFIG_PATH = "/etc/fossor-agent/config.json"
INSTALL_DIR = "/usr/local/lib/fossor-agent"
INSTALL_PATH = INSTALL_DIR + "/fossor-agent.pyz"
UNIT_NAME = "fossor-agent.service"
UNIT_PATH = "/etc/systemd/system/" + UNIT_NAME
ACCOUNT = "fossor-agent"

HTTP_TIMEOUT = 60
COMMAND_TIMEOUT = 45
QUEUE_MAX = 720  # 12 h de relevés à un par minute
BACKLOG_PER_ROUND = 60
PENDING_DELAY = 15
REVOKED_DELAY = 600

API_PORT_RE = re.compile(r"--api-port[=\s]+(\d{1,5})\b")


class AgentError(RuntimeError):
    """Erreur lisible par l'opérateur."""


class PinError(AgentError):
    """Le serveur joint n'est pas le Fossor de l'installation."""


def version() -> str:
    try:
        from _agent_version import VERSION

        return VERSION
    except ImportError:
        return "dev"


def log(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def boot_clock() -> float:
    """Horloge qui avance aussi pendant une mise en veille."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    return time.clock_gettime(clock) if clock is not None else time.monotonic()


# ── Connexion à Fossor ────────────────────────────────────────────────
def _connect(server: str, port: int, fingerprint: str | None):
    """Connexion TLS dont le certificat est vérifié avant tout envoi."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Certificat auto-signé : la confiance vient de l'empreinte, pas d'une autorité.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    connection = http.client.HTTPSConnection(server, port, timeout=HTTP_TIMEOUT, context=context)
    connection.connect()
    seen = hashlib.sha256(connection.sock.getpeercert(binary_form=True) or b"").hexdigest()
    if fingerprint is not None and not secrets.compare_digest(seen, fingerprint):
        connection.close()
        raise PinError(
            "Certificat inattendu : ce serveur n'est pas le Fossor de l'installation. Rien n'a été envoyé."
        )
    return connection, seen


def _request(connection, method: str, path: str, body: bytes = b"", headers: dict | None = None):
    connection.request(method, path, body=body or None, headers=headers or {})
    response = connection.getresponse()
    raw = response.read(1024 * 1024)
    try:
        payload = json.loads(raw.decode())
    except (ValueError, UnicodeDecodeError):
        payload = {}
    return response.status, payload if isinstance(payload, dict) else {}


# ── Relevés ───────────────────────────────────────────────────────────
def run_command(command: str, timeout: int = COMMAND_TIMEOUT) -> str:
    """Exécute une commande de relevé **de ce programme**."""
    shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/hive/sbin:/hive/bin",
        "LANG": "C.UTF-8",
        "HOME": os.environ.get("HOME", "/"),
    }
    process = subprocess.Popen(
        [shell, "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    try:
        out, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Tout le groupe : un nvidia-smi bloqué survivrait à son shell.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return ""
    return out[: P.MAX_SECTION].decode("utf-8", "replace")


def ps_section(stdout: str) -> str:
    lines, inside = [], False
    for line in stdout.splitlines():
        if line.startswith("### "):
            inside = line.strip() == "### PS_MINERS"
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines)


def read_miner_api(port: int) -> str:
    """Lit l'API d'un mineur sur cette machine, jamais ailleurs."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    for path in ("/summary", "/"):
        try:
            with opener.open(f"http://127.0.0.1:{int(port)}{path}", timeout=5) as response:
                body = response.read(P.MAX_API_BODY).decode("utf-8", "replace")
        except Exception:  # port fermé, réponse invalide : le relevé continue
            continue
        if body.strip():
            return body
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def clean_ports(values) -> list:
    ports = []
    for value in values if isinstance(values, (list, tuple)) else []:
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535 and value not in ports:
            ports.append(value)
    return ports[: P.MAX_API_PORTS]


def build_report(extra_ports=(), detect: bool = False) -> dict:
    stats = run_command(WHITELISTED_COMMANDS["collect_stats"])
    if "### UPTIME" not in stats:
        raise AgentError("relevé incomplet (commande interrompue)")
    miners = ps_section(stats)
    report = {
        "v": P.PROTOCOL,
        "id": secrets.token_hex(12),
        "collect": stats,
        "cpu": run_command(cpu_probe_command(plan_cpu_probes(miners))),
        "apis": {},
    }
    found = [int(value) for value in API_PORT_RE.findall(miners)]
    for port in clean_ports(found + list(extra_ports)):
        body = read_miner_api(port)
        if body:
            report["apis"][str(port)] = body
    if detect:
        report["detect"] = run_command(WHITELISTED_COMMANDS["detect_hw"])
    return report


# ── Service ───────────────────────────────────────────────────────────
class Agent:
    def __init__(self, config: dict):
        self.server = config["server"]
        self.port = int(config["port"])
        self.fingerprint = config["fingerprint"]
        self.auth = {"Authorization": "Bearer %s.%s" % (config["agent_id"], config["secret"])}
        self.queue: collections.deque = collections.deque(maxlen=QUEUE_MAX)
        self.interval = 60
        self.ports: list = []
        self.want_detect = True
        self.approved = False
        self.stop = threading.Event()
        self._last_error = ""

    def note(self, message: str) -> None:
        """Journalise un état une seule fois, pas à chaque minute."""
        if message != self._last_error:
            log(message)
        self._last_error = message

    def apply(self, payload: dict) -> None:
        interval = payload.get("interval")
        if isinstance(interval, int) and not isinstance(interval, bool):
            self.interval = min(max(interval, 10), 3600)
        self.ports = clean_ports(payload.get("api_ports"))
        self.want_detect = payload.get("detect") is True

    def refused(self, status: int, payload: dict) -> float | None:
        """Délai d'attente si Fossor refuse cet agent, sinon ``None``."""
        if status not in (401, 403):
            return None
        self.approved = False
        self.queue.clear()
        if payload.get("status") == "pending":
            self.note("En attente d'approbation dans Fossor.")
            return PENDING_DELAY
        self.note("Agent inconnu ou révoqué par Fossor ; nouvel essai toutes les 10 minutes.")
        return REVOKED_DELAY

    def configure(self) -> float | None:
        connection, _ = _connect(self.server, self.port, self.fingerprint)
        try:
            status, payload = _request(connection, "GET", "/agent/v1/config", headers=self.auth)
        finally:
            connection.close()
        delay = self.refused(status, payload)
        if delay is not None:
            return delay
        if status != 200:
            raise AgentError("réponse %d de Fossor" % status)
        self.apply(payload)
        self.approved = True
        self.note("Agent approuvé, relevés toutes les %d s." % self.interval)
        return None

    def flush(self) -> float | None:
        """Envoie le relevé le plus récent d'abord, puis une part du retard."""
        connection, _ = _connect(self.server, self.port, self.fingerprint)
        try:
            for _ in range(BACKLOG_PER_ROUND):
                if not self.queue or self.stop.is_set():
                    break
                taken, blob = self.queue[-1]
                headers = dict(self.auth)
                headers.update({
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                    "X-Fossor-Agent": version(),
                    "X-Fossor-Age": "%.1f" % max(0.0, boot_clock() - taken),
                })
                status, payload = _request(connection, "POST", "/agent/v1/report", blob, headers)
                delay = self.refused(status, payload)
                if delay is not None:
                    return delay
                if status >= 500 or status == 429:
                    raise AgentError("réponse %d de Fossor" % status)
                self.queue.pop()
                if status == 200:
                    self.apply(payload)
                    self.note("Relevés reçus par Fossor.")
                else:
                    self.note("Relevé refusé par Fossor (%d), abandonné." % status)
        finally:
            connection.close()
        return None

    def step(self) -> float:
        """Un tour ; renvoie l'attente avant le suivant."""
        started = boot_clock()
        try:
            if not self.approved:
                delay = self.configure()
                if delay is not None:
                    return delay
        except (OSError, http.client.HTTPException, ValueError, AgentError) as exc:
            self.note("Fossor injoignable : %s" % exc)
        try:
            report = build_report(self.ports, self.want_detect)
            self.queue.append((started, gzip.compress(json.dumps(report).encode(), 6)))
        except Exception as exc:  # un relevé manqué n'arrête jamais l'agent
            self.note("Relevé impossible : %s" % exc)
        try:
            delay = self.flush()
            if delay is not None:
                return delay
        except (OSError, http.client.HTTPException, ValueError, AgentError) as exc:
            self.note("Fossor injoignable : %s (%d relevé(s) gardé(s))" % (exc, len(self.queue)))
        return max(1.0, self.interval - (boot_clock() - started))

    def run(self) -> None:
        while not self.stop.is_set():
            self.stop.wait(self.step())


# ── Installation ──────────────────────────────────────────────────────
def os_kind() -> str:
    if os.path.isdir("/hive"):
        return "hiveos"
    try:
        with open("/etc/os-release", encoding="utf-8", errors="replace") as handle:
            text = handle.read().lower()
    except OSError:
        return "other"
    return "ubuntu" if re.search(r'^id(_like)?="?.*(ubuntu|debian)', text, re.M) else "other"


def enroll(server: str, port: int, token: str = "") -> tuple:
    """Déclare la machine à Fossor ; renvoie ``(config, statut, code)``."""
    if not P.SERVER_RE.match(server):
        raise AgentError("Nom de serveur invalide : %r" % server)
    token_secret, expected = P.parse_token(token) if token else ("", None)
    connection, seen = _connect(server, port, expected)
    agent_id, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
    try:
        body = {
            "agent_id": agent_id,
            "secret_sha256": P.sha256_hex(secret),
            "hostname": socket.gethostname()[:100],
            "os_kind": os_kind(),
            "address": connection.sock.getsockname()[0],
            "version": version(),
            "token": token_secret,
        }
        status, payload = _request(
            connection, "POST", "/agent/v1/enroll", json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
    finally:
        connection.close()
    if status != 200:
        raise AgentError("Fossor a refusé l'inscription : %s" % (payload.get("detail") or status))
    config = {
        "server": server, "port": port, "fingerprint": seen,
        "agent_id": agent_id, "secret": secret,
    }
    return config, payload.get("status"), P.pairing_code(seen, agent_id, body["secret_sha256"])


def unit_text(groups: list) -> str:
    # Lecture seule : ces deux capacités remplacent sudo. La première lit les
    # journaux et compteurs réservés à root, la seconde retrouve le journal d'un
    # mineur lancé par un autre compte.
    capabilities = "CAP_DAC_READ_SEARCH CAP_SYS_PTRACE"
    return "\n".join([
        "[Unit]",
        "Description=Agent Fossor (relevés en lecture seule)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "ExecStart=%s %s run" % (sys.executable, INSTALL_PATH),
        "User=" + ACCOUNT,
        "SupplementaryGroups=" + " ".join(groups),
        "AmbientCapabilities=" + capabilities,
        "CapabilityBoundingSet=" + capabilities,
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "Restart=always",
        "RestartSec=10",
        "Nice=10",
        "MemoryMax=200M",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def _write(path: str, content: bytes, mode: int, group: int = 0) -> None:
    """Remplace *path* d'un coup, avec ses droits définitifs dès l'écriture."""
    temporary = path + ".new"
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchown(fd, 0, group)
        os.fchmod(fd, mode)
        handle.write(content)
    os.replace(temporary, path)


def _systemctl(*args: str, check: bool = True) -> None:
    result = subprocess.run(["systemctl"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if check and result.returncode != 0:
        raise AgentError("systemctl %s : %s" % (" ".join(args), result.stdout.decode("utf-8", "replace").strip()))


def _require_root() -> None:
    if os.geteuid() != 0:
        raise AgentError("À lancer avec sudo.")


def install(server: str, port: int, token: str) -> int:
    import grp
    import pwd

    _require_root()
    if not shutil.which("systemctl") or not os.path.isdir("/run/systemd/system"):
        raise AgentError("systemd est requis et n'est pas actif sur cette machine.")
    with open(os.path.abspath(sys.argv[0]), "rb") as handle:
        bundle = handle.read()
    config, status, code = enroll(server, port, token)

    try:
        account = pwd.getpwnam(ACCOUNT)
    except KeyError:
        shell = "/usr/sbin/nologin" if os.path.exists("/usr/sbin/nologin") else "/bin/false"
        subprocess.run(
            ["useradd", "--system", "--user-group", "--no-create-home", "--shell", shell, ACCOUNT], check=True
        )
        account = pwd.getpwnam(ACCOUNT)
    groups = []
    for name in ("systemd-journal", "adm", "video", "render"):
        try:
            grp.getgrnam(name)
            groups.append(name)
        except KeyError:
            pass

    os.makedirs(INSTALL_DIR, mode=0o755, exist_ok=True)
    os.makedirs(os.path.dirname(CONFIG_PATH), mode=0o755, exist_ok=True)
    _write(INSTALL_PATH, bundle, 0o644)
    _write(CONFIG_PATH, json.dumps(config).encode(), 0o640, account.pw_gid)
    _write(UNIT_PATH, unit_text(groups).encode(), 0o644)
    _systemctl("daemon-reload")
    _systemctl("enable", UNIT_NAME)
    _systemctl("restart", UNIT_NAME)
    if status == "approved":
        print("Agent installé et approuvé.")
    else:
        print("Agent installé. Approuvez-le dans Fossor (page Machines) si le code affiché est bien :")
        print("\n    %s\n" % code)
        print("Si le code est différent, ne l'approuvez pas.")
    return 0


def uninstall() -> int:
    _require_root()
    _systemctl("disable", "--now", UNIT_NAME, check=False)
    for path in (UNIT_PATH, CONFIG_PATH, INSTALL_PATH):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    for path in (INSTALL_DIR, os.path.dirname(CONFIG_PATH)):
        try:
            os.rmdir(path)
        except OSError:
            pass
    _systemctl("daemon-reload", check=False)
    subprocess.run(["userdel", ACCOUNT], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("Agent retiré.")
    return 0


def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise AgentError("Agent non installé : %s est absent." % path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="fossor-agent", description="Agent de relevés Fossor")
    parser.add_argument("--version", action="version", version=version())
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("install", help="installer le service et le déclarer à Fossor")
    setup.add_argument("--server", required=True, help="nom ou adresse du serveur Fossor")
    setup.add_argument("--port", type=int, default=P.DEFAULT_PORT)
    setup.add_argument("--token", default="", help="jeton d'installation (facultatif)")
    setup.add_argument("--token-stdin", action="store_true", help="lire le jeton sur l'entrée standard")
    commands.add_parser("uninstall", help="retirer le service")
    service = commands.add_parser("run", help="envoyer les relevés (lancé par systemd)")
    service.add_argument("--config", default=CONFIG_PATH)
    commands.add_parser("report", help="afficher un relevé sans l'envoyer")
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            token = sys.stdin.readline().strip() if args.token_stdin else args.token.strip()
            return install(args.server.strip(), args.port, token)
        if args.command == "uninstall":
            return uninstall()
        if args.command == "report":
            print(json.dumps(build_report(detect=True), indent=2, ensure_ascii=False))
            return 0
        agent = Agent(load_config(args.config))
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: agent.stop.set())
        agent.run()
        return 0
    except (AgentError, OSError, ValueError, http.client.HTTPException, subprocess.CalledProcessError) as exc:
        log("fossor-agent : %s" % exc)
        return 1
