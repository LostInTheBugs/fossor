"""Adoption des mineurs lancés hors Fossor (§6.7).

Un mineur « lancé hors Fossor » (nœud solo, mineur de pool sous ``screen`` ou
script ``@reboot``) reste visible mais non pilotable.  Ce module construit un
**plan d'adoption** en lecture seule, puis la séquence d'adoption et son retour
arrière.  Aucune commande n'est exécutée à la construction du plan.

Règles de sécurité
------------------
* le lanceur est **prouvé**, jamais deviné : unité systemd lue dans
  ``/proc/<pid>/cgroup`` (celle du processus et de ses parents), cron croisé
  avec le script lu sur l'hôte ; une chaîne incertaine bloque le mineur ;
* une unité ``fossor-miner-*`` n'est jamais attribuée à un processus qu'elle ne
  lance pas ; tout plan qui arrêterait, désactiverait ou modifierait une unité
  existante est refusé ;
* chemins **absolus** : binaire par ``readlink /proc/<pid>/exe``, répertoire par
  ``/proc/<pid>/cwd``, CLI du même répertoire vérifié par ``test -x`` ; l'unité
  n'utilise que des chemins absolus ;
* l'unité garde le **compte d'origine** du processus (root compris) ; le compte
  ``fossor`` ne sert qu'à piloter l'unité par ``sudo systemctl`` ;
* un lanceur de surveillance (cron à la minute, boucle de script) est neutralisé
  **avant** l'arrêt du mineur et restauré au retour arrière ;
* les secrets et les wallets ne sortent jamais : ``mask_command`` masque les
  mots de passe et tronque les wallets, y compris dans les argv proposés ;
* un **nœud solo** n'est arrêté que par ``<coin>-cli -datadir=… stop`` ; jamais
  de ``kill -9``, jamais de signal direct au démon qui porte le wallet ;
* le ``wallet.dat`` est **copié** (droits 600) et vérifié (taille + sha256)
  avant l'arrêt ; son contenu n'est ni lu, ni affiché, ni déplacé.
"""

from __future__ import annotations

import re
import shlex
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from app.external_miners import _datadir, mask_command, truncate_wallet
from app.miners import slug

UNIT_PREFIX = "fossor-miner-"
INSTALL_ROOT = "/opt/fossor/miners"
VERIFY_MINUTES = 5
CRON_BACKUP_TAG = ".fossor-backup-"
WALLET_BACKUP_TAG = ".fossor-backup-"
SOLO_TIMEOUT = 120
POOL_STOP_TIMEOUT = 30

#: Répertoires balayés en lecture seule pour trouver un lanceur (HiveOS, rc.local).
SEARCH_DIRS = ("/hive/etc", "/hive/miners/custom", "/hive-config", "/etc/rc.local", "/etc/systemd/system")
# Fichiers d'autostart HiveOS : HiveOS réapplique crontab.root au démarrage.
HIVE_AUTOSTART = ("/hive/etc/crontab.root",)
#: Processus système jamais présentés comme lanceur d'un mineur.
SYSTEM_UNITS = ("cron.service", "crond.service", "atd.service", "systemd-user.service")


class AdoptionError(Exception):
    """Le plan ne peut pas être exécuté en l'état."""


def stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _sq(value: str) -> str:
    return shlex.quote(str(value))


def _sudo(inner: str) -> str:
    return f"sudo -n sh -c {_sq(inner)}"


def _launcher(
    mode: str,
    account: str,
    detail: str,
    *,
    script: str = "",
    unit: str = "",
    verified: bool,
    reason: str,
    schedule: str = "",
) -> dict[str, Any]:
    return {
        "mode": mode,
        "account": account,
        "detail": detail,
        "schedule": schedule,
        "script": script,
        "unit": unit,
        "verified": bool(verified),
        "reason": reason,
        "backup": None,
    }


# --------------------------------------------------------------------------- #
# Lecture de l'hôte (sorties brutes, jamais d'exécution ici)
# --------------------------------------------------------------------------- #
def parse_crontab(text: str) -> list[dict[str, Any]]:
    """Lignes utiles d'une crontab : ``schedule``, ``command``, ``reboot``."""
    entries: list[dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            schedule, command = parts[0], parts[1]
        else:
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            schedule, command = " ".join(parts[:5]), parts[5]
        entries.append(
            {
                "line": line,
                "schedule": schedule,
                "command": command,
                "reboot": schedule == "@reboot",
            }
        )
    return entries


def parse_screens(text: str) -> list[str]:
    """``697.wam`` — le jeton de session, jamais ``(Detached)``.

    ``screen -ls`` sort ``\\t697.wam\\t(date)\\t(Detached)`` : prendre la
    dernière colonne rendait toutes les sessions identiques et aucune ne
    correspondait au binaire.
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        match = re.match(r"^\s*(\d+\.\S+)", line)
        if match:
            out.append(match.group(1))
    return out


def session_name(session: str) -> str:
    """``697.wam`` → ``wam`` (nom utilisable par ``screen -S``)."""
    text = str(session or "").strip()
    head, sep, tail = text.partition(".")
    return tail if sep and head.isdigit() else text


def _script_path(args: str) -> str:
    """Script ``.sh`` d'une ligne cron : tous les jetons, pas seulement le premier.

    ``@reboot sleep 30 && /usr/local/bin/x.sh`` n'a que deux champs et la commande
    peut être composée : chercher le ``.sh`` dans tous les jetons.
    """
    tokens = shlex.split(args or "")
    if not tokens:
        return ""
    if tokens[0].split("/")[-1] in ("sh", "bash", "dash") and len(tokens) >= 2:
        return tokens[1] if tokens[1].endswith(".sh") else ""
    for token in tokens:
        if token.endswith(".sh") and not token.startswith("-"):
            return token
    return ""


def _clean_path(value: str) -> str:
    """Un chemin venu d'une sortie d'hôte : caractères sûrs, sinon vide."""
    text = str(value or "").strip()
    if not text.startswith("/"):
        return ""
    if not re.match(r"^[A-Za-z0-9_./@:+-]+$", text):
        return ""
    return text


def parse_ps_tree(text: str) -> list[dict[str, Any]]:
    """Rows of ``ps -eo user,pid,ppid,pcpu,etimes,args``."""
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith("user "):
            continue
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid, ppid = int(parts[1]), int(parts[2])
            cpu = float(str(parts[3]).replace(",", "."))
        except (TypeError, ValueError):
            continue
        rows.append(
            {
                "user": parts[0],
                "pid": pid,
                "ppid": ppid,
                "cpu_pct": cpu,
                "elapsed_s": int(parts[4]) if str(parts[4]).isdigit() else None,
                "args": parts[5],
            }
        )
    return rows


def parse_proc_info(text: str) -> dict[str, dict[str, str]]:
    """Sortie de la sonde ``/proc`` : ``PID n`` puis EXE, CWD, UNIT, PPID, CMD."""
    facts: dict[str, dict[str, str]] = {}
    current = ""
    for raw in (text or "").splitlines():
        line = raw.rstrip("\n")
        if line.startswith("PID "):
            current = line.split(None, 1)[1].strip()
            facts[current] = {"pid": current, "exe": "", "cwd": "", "unit": "", "ppid": "", "cmd": ""}
            continue
        if not current:
            continue
        for key, prefix in (("exe", "EXE "), ("cwd", "CWD "), ("unit", "UNIT "),
                            ("ppid", "PPID "), ("cmd", "CMD "), ("sty", "STY ")):
            if line.startswith(prefix):
                facts[current][key] = line[len(prefix):].strip()
                break
    return facts


def parse_cli_ok(text: str) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for line in (text or "").splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[0] in ("X", "N"):
            out[parts[1].strip()] = parts[0] == "X"
    return out


def parse_wallet_info(text: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        parts = line.strip().split(" ", 2)
        if len(parts) == 3 and parts[0] == "W":
            try:
                size = int(parts[2])
            except ValueError:
                continue
            out[parts[1].strip()] = {
                "present": size >= 0,
                "size": max(size, 0),
                "denied": size == -2,
            }
    return out


def parse_files(text: str) -> dict[str, str]:
    """Sortie ``FILE <chemin>`` … ``EOFILE`` : contenu des scripts lus."""
    files: dict[str, str] = {}
    path = ""
    body: list[str] = []
    for raw in (text or "").splitlines():
        if raw.startswith("FILE "):
            path, body = raw[5:].strip(), []
            continue
        if raw.strip() == "EOFILE":
            if path:
                files[path] = "\n".join(body)
            path, body = "", []
            continue
        if path:
            body.append(raw)
    return files


def ancestors(pid: str, tree: Sequence[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    """Chaîne des parents d'un PID, du plus proche au plus ancien."""
    by_pid = {str(row.get("pid")): row for row in tree or []}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    current = str(pid or "")
    for _ in range(limit):
        row = by_pid.get(current)
        if not row:
            break
        parent = str(row.get("ppid") or "")
        if not parent or parent in ("0", "1") or parent in seen:
            break
        seen.add(parent)
        nxt = by_pid.get(parent)
        if not nxt:
            break
        out.append(nxt)
        current = parent
    return out


def unit_from_cgroup(text: str) -> str:
    """Unité systemd réelle d'un processus, lue dans ``/proc/<pid>/cgroup``."""
    for line in (text or "").splitlines():
        path = line.split(":", 2)[-1].strip()
        match = re.search(r"/([^/]+\.service)$", path)
        if match:
            return match.group(1)
    return ""


def _screen_of(proc: dict[str, Any], chain: Sequence[dict[str, Any]]) -> dict[str, str]:
    """Preuve qu'un processus tourne dans un screen : STY, ou parent ``SCREEN``."""
    sty = str(proc.get("sty") or "")
    if sty:
        return {"session": session_name(sty), "sty": sty, "source": "STY=" + sty}
    for parent in chain:
        text = str(parent.get("args") or "")
        tokens = text.split()
        head = tokens[0].rsplit("/", 1)[-1].lower() if tokens else ""
        if head.startswith("screen"):
            match = re.search(r"(?:^|\s)-[A-Za-z]*S\s+(\S+)", text)
            return {
                "session": session_name(match.group(1)) if match else "",
                "sty": "",
                "source": "parent " + str(parent.get("pid")) + " = SCREEN",
            }
    return {}


def _screen_launch_command(tree: Sequence[dict[str, Any]], session: str) -> str:
    """Commande passée à ``screen -dmS <session> …`` (argv du processus SCREEN)."""
    for row in tree or []:
        text = str(row.get("args") or "")
        tokens = text.split()
        if not tokens:
            continue
        head = tokens[0].rsplit("/", 1)[-1].lower()
        if not head.startswith("screen"):
            continue
        match = re.search(r"(?:^|\s)-[A-Za-z]*S\s+(\S+)\s+(.+)$", text)
        if match and session_name(match.group(1)) == session:
            return match.group(2).strip()
    return ""


def _boot_entry(
    binary: str, args: str, chain_args: str,
    mapping: dict[str, str], scripts: dict[str, str],
) -> tuple[str, dict[str, Any], str, str, str] | None:
    """Ligne de démarrage (cron ou autostart) qui lance le binaire ou son script."""
    for owner, text in (mapping or {}).items():
        for entry in parse_crontab(text):
            command = entry["command"]
            script = _script_path(command)
            how = ""
            if binary and re.search(r"(^|[\s/])" + re.escape(binary) + r"(\s|$)", command):
                how = "binaire " + binary + " dans la ligne"
            elif script and script in str(args or ""):
                how = "script du processus"
            elif script and script in (chain_args or ""):
                how = "script dans la chaîne des parents"
            elif script and binary and binary in (scripts.get(script) or ""):
                how = "script lu sur l'hôte (" + script + ")"
            if how:
                return owner, entry, script, how, owner
    return None


def launcher_of(
    args: str,
    *,
    account: str,
    crontabs: dict[str, str] | None = None,
    crontabs_ok: dict[str, bool] | None = None,
    screens: Sequence[str] = (),
    units: Sequence[str] = (),
    hints: Sequence[str] = (),
    proc: dict[str, Any] | None = None,
    tree: Sequence[dict[str, Any]] = (),
    scripts: dict[str, str] | None = None,
    autostart: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Lanceur réel du processus, prouvé par sa chaîne (cgroup, parents, cron).

    Une unité ``fossor-miner-*`` n'est retenue que si le processus (ou l'un de
    ses parents) y est rattaché : la simple présence de l'unité sur l'hôte ne
    prouve rien.  À défaut de preuve, ``verified`` est faux et le mineur sera
    bloqué.
    """
    proc = dict(proc or {})
    scripts = dict(scripts or {})
    tokens = shlex.split(str(args or ""))
    declared = tokens[0] if tokens else ""
    exe = str(proc.get("exe") or "")
    binary_path = exe if exe.startswith("/") else (declared if declared.startswith("/") else "")
    binary = binary_path.split("/")[-1] or declared.split("/")[-1]
    names = [n for n in (binary, *hints) if n]
    pid = str(proc.get("pid") or "")
    chain = ancestors(pid, tree) if pid else []
    chain_args = " ".join(str(row.get("args") or "") for row in chain)

    # 1. L'unité systemd réelle du processus — jamais une unité voisine.
    own_unit = str(proc.get("unit") or "")
    if own_unit.startswith(UNIT_PREFIX):
        return _launcher(
            "service", account, own_unit, unit=own_unit, verified=True,
            reason=f"cgroup du processus {pid} = {own_unit}",
        )
    for parent in chain:
        unit = str(parent.get("unit") or "")
        if unit.startswith(UNIT_PREFIX):
            return _launcher(
                "service", account, unit, unit=unit, verified=True,
                reason=f"parent {parent.get('pid')} rattaché à {unit}",
            )

    # 1 bis. Un screen : STY du processus ou parent « SCREEN », puis la ligne
    # d'autostart qui l'a démarré (à commenter pour ne pas le relancer au boot).
    screen_info = _screen_of(proc, chain)
    if screen_info:
        wanted = [n.lower() for n in (*names, *(hints or ())) if len(n) >= 3]
        sessions = list(dict.fromkeys(
            s for s in screens if any(w in s.lower() for w in wanted)
        ))
        session = screen_info["session"]
        if session and not any(session_name(s) == session for s in sessions):
            sessions.insert(0, session)
        launcher = _launcher(
            "screen", account, session or "session screen", verified=True,
            reason="lancé dans un screen (" + screen_info["source"] + ")",
        )
        launcher.update({
            "screen": session,
            "screens": list(dict.fromkeys(session_name(s) for s in sessions)),
            "sty": screen_info["sty"],
            "command": _screen_launch_command(tree, session),
        })
        boot = _boot_entry(binary, args, chain_args, autostart or {}, scripts)
        if boot:
            owner, entry, script, how, _file = boot
            launcher.update({
                "cron_line": entry["line"],
                "cron_file": owner,
                "cron_account": "root",
                "script": script,
                "reason": launcher["reason"] + " ; démarrage au boot par « " + entry["line"] + " » (" + how + ")",
            })
        return launcher

    # 2. Cron : la ligne lance le binaire, ou un script dont le contenu le lance.
    weak: tuple[str, dict[str, Any], str] | None = None
    for owner, text in (crontabs or {}).items():
        for entry in parse_crontab(text):
            command = entry["command"]
            script = _script_path(command)
            how = ""
            if binary and re.search(r"(^|[\s/])" + re.escape(binary) + r"(\s|$)", command):
                how = f"binaire {binary} dans la ligne"
            elif script and script in str(args or ""):
                how = "script du processus"
            elif script and script in chain_args:
                how = f"script dans la chaîne des parents ({script})"
            elif script and binary and binary in (scripts.get(script) or ""):
                how = f"script lu sur l'hôte ({script})"
            if how:
                return _launcher(
                    "cron @reboot" if entry["reboot"] else "cron", owner, entry["line"],
                    script=script, verified=True, reason=how,
                    schedule=entry["schedule"],
                )
            if (
                script
                and script in (scripts or {})
                and any(n.lower() in script.lower() for n in names if len(n) >= 3)
            ):
                weak = (owner, entry, script)

    if weak:
        owner, entry, script = weak
        return _launcher(
            "cron @reboot" if entry["reboot"] else "cron", owner, entry["line"],
            script=script, verified=False, schedule=entry["schedule"],
            reason=(
                "cron lu, script " + script + " ne lance pas " + binary
                + " directement (chaîne intermédiaire non prouvée)"
            ),
        )

    # 2 bis. Autostart HiveOS : /hive/etc/crontab.root, réappliqué au démarrage.
    boot = _boot_entry(binary, args, chain_args, autostart or {}, scripts)
    if boot:
        owner, entry, script, how, _file = boot
        launcher = _launcher(
            "cron @reboot" if entry["reboot"] else "cron", owner, entry["line"],
            script=script, verified=True, schedule=entry["schedule"],
            reason="autostart HiveOS " + owner + " : " + how,
        )
        wanted = [n.lower() for n in (*names, *(hints or ())) if len(n) >= 3]
        related = list(dict.fromkeys(
            session_name(s) for s in screens if any(w in s.lower() for w in wanted)
        ))
        launcher.update({"cron_file": owner, "cron_account": "root", "screens": related})
        return launcher

    # 3. Écran détaché : nom de session, binaire ou indice du mineur.
    wanted = [n.lower() for n in (*names, *(hints or ())) if len(n) >= 3]
    for session in screens:
        if any(w in session.lower() for w in wanted):
            launcher = _launcher("screen", account, session_name(session), verified=True,
                                 reason="session screen " + session + " (nom du mineur)")
            launcher.update({"screen": session_name(session), "screens": [session_name(session)]})
            return launcher

    # 4. Fichier de l'hôte qui lance le binaire (HiveOS, rc.local, unité tierce).
    for path, body in scripts.items():
        if not binary or binary not in (body or ""):
            continue
        if path.endswith(".service"):
            unit = path.split("/")[-1]
            if unit.startswith(UNIT_PREFIX):
                continue
            return _launcher("service hors Fossor", account, path, unit=unit,
                             verified=True, reason=f"unité de l'hôte {unit}")
        return _launcher("script", account, path, script=path, verified=True,
                         reason=f"script de l'hôte {path}")

    # 5. Le processus est lui-même ``sh script.sh``.
    script = _script_path(str(args or ""))
    if script:
        return _launcher("script", account, script, script=script, verified=True,
                         reason="script dans la ligne de commande du processus")

    # 6. Autre service systemd (hors Fossor) : information, jamais une session
    #    SSH ni un scope, qui ne lancent rien au démarrage.
    if (
        own_unit.endswith(".service")
        and own_unit not in SYSTEM_UNITS
        and not own_unit.startswith(("session-", "user@"))
    ):
        return _launcher("service hors Fossor", account, own_unit, unit=own_unit,
                         verified=True, reason=f"cgroup {own_unit}")

    # 7. Rien de sûr : bloqué avec la raison, jamais deviné.
    if crontabs_ok is not None and crontabs_ok.get(account) is False:
        denied_launcher = _launcher(
            "",
            account,
            "processus " + (raw_args.split()[0].split("/")[-1] if raw_args.split() else "inconnu"),
            verified=False,
            reason="droits insuffisants : crontab du compte " + account + " illisible sans sudo -n",
        )
        denied_launcher["denied_reason"] = denied_launcher["reason"]
        return denied_launcher

    return _launcher(
        "manuel", account, f"processus {binary or names[0] if names else '?'}",
        verified=False,
        reason="aucun lanceur identifié (ni cron, ni script, ni unité systemd)",
    )


# --------------------------------------------------------------------------- #
# Plan
# --------------------------------------------------------------------------- #
def mask_args(args: str) -> str:
    """argv destiné à l'UI et au rapport : secrets ``•••``, wallets tronqués."""
    return mask_command(args, max_len=600)


def _mask_text(text: str, addresses: Sequence[str]) -> str:
    """Une chaîne du plan : adresses connues remplacées, puis masquage argv."""
    masked = text
    for address in addresses:
        if address and len(address) >= 8:
            masked = masked.replace(address, truncate_wallet(address))
    return mask_args(masked)


def _mask_tree(value: Any, addresses: Sequence[str]) -> Any:
    """Parcours récursif : aucun champ du plan public ne porte une adresse.

    ``existing_unit.exec_start`` (contenu d'une unité antérieure) était renvoyé
    tel quel et fuyait l'adresse complète (constat prod 2026.11.043).
    """
    if isinstance(value, str):
        return _mask_text(value, addresses)
    if isinstance(value, list):
        return [_mask_tree(item, addresses) for item in value]
    if isinstance(value, dict):
        return {key: _mask_tree(item, addresses) for key, item in value.items()}
    return value


def _wallet_path(datadir: str) -> str:
    return (datadir.rstrip("/") + "/wallet.dat") if datadir else ""


#: Documentation lue par la recherche de scripts (README.ja.txt, *.md…) : ce
#: n'est pas du shell, une ligne « bitcoind ノード本体 » n'y est pas une commande.
_DOC_FILE_RE = re.compile(
    r"(?i)(^|/)(readme|license|licence|copying|changelog|news|install)([^/]*)$"
    r"|\.(md|txt|rst|html?|pdf|1|man)$"
)
_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_DISPLAY_HEADS = frozenset((
    "echo", "printf", "cat", "tee", "logger", "sed", "awk", "grep", "test",
    "[", "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
    "done", "case", "esac", "return", "exit", "cd", "true", "false", ":",
))
_COMMAND_PREFIXES = frozenset((
    "sudo", "runuser", "nohup", "timeout", "env", "exec", "command", "setsid",
))


#: Opérateurs shell qui terminent une commande : ce qui suit n'est plus son argv.
_SHELL_SEPARATORS = frozenset((";", ";;", "&&", "||", "|", "&", "(", ")"))
#: Redirections : opérateurs, jamais des arguments du démon.
_REDIRECT_RE = re.compile(r"^(?:\d*[<>]|&>>?)")


def _clean_shell_argv(tokens: Sequence[str]) -> list[str]:
    """Retire d'un argv les jetons de syntaxe shell d'une ligne de script.

    ``./bitcoind -datadir=… -daemon >/dev/null 2>&1`` donne des jetons
    ``>/dev/null`` et ``2>&1`` qui ne sont pas des arguments : systemd les
    passerait au démon (``'>/dev/null' '2>&1'``) et celui-ci refuserait de
    démarrer (constat prod 2026.11.047).  Un séparateur (``;``, ``&&``, ``|``,
    ``&`` final) termine la commande : la suite appartient à une autre ligne et
    est écartée.
    """
    out: list[str] = []
    for token in tokens or []:
        text = str(token)
        if not text:
            continue
        if text in _SHELL_SEPARATORS:
            break
        if _REDIRECT_RE.match(text):
            continue
        out.append(text)
    return out


def _exec_shell_tokens(exec_start: str) -> list[str]:
    """Jetons de syntaxe shell restés dans un ExecStart (redirection, ``&``)."""
    try:
        tokens = shlex.split(str(exec_start or ""))
    except ValueError:
        return ["<illisible>"]
    return [token for token in tokens if token and _REDIRECT_RE.match(token)]


def _is_shell_script(path: str, body: str) -> bool:
    """Un fichier dont les lignes peuvent être exécutées, pas de la prose."""
    text = str(body or "")
    if text.startswith("#!"):
        return True
    return not _DOC_FILE_RE.search(str(path or ""))


def _strip_shell_comment(line: str) -> str:
    """Retire un commentaire ``#`` hors guillemets (``echo "#"`` reste entier)."""
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _command_tokens(line: str) -> list[str]:
    """Tokens d'une **vraie** commande shell, sinon liste vide.

    Rejette les commentaires, les chaînes affichées (``echo``, heredoc) et une
    ligne de documentation : un mot japonais nu (« ノード本体 ») n'est pas un
    argument de commande.
    """
    text = _strip_shell_comment(line).strip()
    if not text or "<<" in text:
        return []
    try:
        tokens = shlex.split(text)
    except ValueError:
        return []
    tokens = _clean_shell_argv(tokens)
    if not tokens:
        return []
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]
    while tokens and tokens[0] in _COMMAND_PREFIXES:
        tokens = tokens[1:]
        while tokens and (
            tokens[0].startswith("-")
            or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0])
            or tokens[0].isdigit()
        ):
            tokens = tokens[1:]
    if not tokens:
        return []
    head = tokens[0].rsplit("/", 1)[-1]
    if head in _DISPLAY_HEADS:
        return []
    # « bitcoind ノード本体 » : un mot en prose, sans « / » ni « - », n'est pas
    # un argument de ligne de commande (README.ja.txt, constat prod 2026.11.046).
    for token in tokens[1:]:
        if _CJK_RE.search(token) and not token.startswith("-") and "/" not in token:
            return []
    return tokens


def _script_body_lines(body: str):
    """Lignes exécutables d'un script : commentaires et heredocs retirés.

    Le marqueur ``# --- <enfant> (chaîne de lancement…) ---`` est conservé tel
    quel : il nomme le script enfant recollé par :func:`read_host`.
    """
    heredoc = ""
    for raw in str(body or "").splitlines():
        stripped = raw.strip()
        if stripped.startswith("# --- ") and stripped.endswith("---"):
            yield stripped
            continue
        if heredoc:
            if stripped.rstrip(";") == heredoc:
                heredoc = ""
            continue
        code = _strip_shell_comment(raw)
        match = _HEREDOC_RE.search(code)
        if match:
            heredoc = match.group(2)
        if code.strip():
            yield code


def _datadir_arg(argv: Sequence[str]) -> str:
    """Valeur de ``-datadir=…`` (ou ``-datadir …``) dans un argv."""
    tokens = [str(token) for token in argv or []]
    for index, token in enumerate(tokens):
        if token.startswith("-datadir="):
            return token.split("=", 1)[1].rstrip("/")
        if token == "-datadir" and index + 1 < len(tokens):
            return tokens[index + 1].rstrip("/")
    return ""


#: Fichier d'adresse lu par un script de minage (``ADDR=$(cat …)``, ``cat …``).
_ADDRESS_FILE_RE = re.compile(
    r"(?:\$\(\s*cat\s+|`cat\s+|(?:^|[\s;])cat\s+)(/[A-Za-z0-9_./-]+)"
)
_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def _address_from_text(text: str) -> str:
    """Première adresse de minage d'un fichier d'adresse (jamais devinée)."""
    for line in (text or "").splitlines():
        token = line.strip()
        if not token or token.startswith("#"):
            continue
        found = find_address(token)
        if found:
            return found
    return ""


def _expand_vars(text: str, variables: dict[str, str]) -> str:
    """``$CLI``/``${ADDR}`` → valeur connue du script, sinon laissé tel quel."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return variables.get(name, match.group(0))

    return _VAR_RE.sub(replace, text or "")


_CONF_ADDRESS_KEYS = ("mineraddress", "miningaddress", "mining_address", "pooladdress")


def parse_node_conf(text: str) -> dict[str, Any]:
    """Réglages de minage d'une conf de nœud (``gen=1``, adresse, workers).

    ``genproclimit`` est le nombre de threads du mineur intégré ; ``gen=1`` le
    lance sans aucun client RPC.  L'adresse, quand elle est dans la conf, est
    une adresse **externe** : elle ne doit jamais ressortir en clair.
    """
    values: dict[str, str] = {}
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().lower()] = value.strip().strip("\"'")
    gen = values.get("gen", "").lower() in ("1", "true", "yes")
    workers = 0
    limit = values.get("genproclimit", "")
    if limit.isdigit():
        workers = int(limit)
    if workers < 0 or workers > 1024:
        workers = 0
    address = ""
    for key in _CONF_ADDRESS_KEYS:
        candidate = values.get(key, "")
        if candidate:
            address = find_address(candidate)
            if address:
                break
    return {"gen": bool(gen and workers), "workers": workers, "address": address}


def node_conf_for(datadir: str, confs: dict[str, str] | None) -> tuple[str, str]:
    """Conf du datadir (``bitcoin.conf``, ``bigcoin.conf``…), jamais devinée."""
    base = str(datadir or "").rstrip("/")
    if not base:
        return "", ""
    exact = base + "/bitcoin.conf"
    if exact in (confs or {}):
        return exact, str((confs or {})[exact])
    for path in sorted(confs or {}):
        if path.rsplit("/", 1)[0] == base and path.endswith(".conf"):
            return path, str(confs[path])
    return "", ""


def script_address_paths(scripts: dict[str, str] | None) -> set[str]:
    """Fichiers d'adresse cités par un script, variables simples résolues.

    ``DATADIR="$PWD/data"`` puis ``ADDRFILE="$DATADIR/mining-addresses.txt"`` :
    ``PWD`` est le répertoire du script (les lanceurs font ``cd $(dirname $0)``).
    Sans cela l'adresse d'un nœud dont le script lit un tableau d'adresses reste
    introuvable et le wallet manquant bloque l'adoption.
    """
    paths: set[str] = set()
    for path, body in (scripts or {}).items():
        directory = path.rsplit("/", 1)[0] if "/" in path else ""
        variables: dict[str, str] = {"PWD": directory}
        for raw in str(body or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            assignment = _ASSIGN_RE.match(line)
            if not assignment:
                continue
            value = _expand_vars(assignment.group(2).strip().strip("\"'"), variables)
            variables[assignment.group(1)] = value
            name = value.rsplit("/", 1)[-1].lower()
            if value.startswith("/") and "address" in name and "." in name:
                paths.add(value)
    return paths



def _cli_for(binary: str) -> str:
    base = (binary or "").split("/")[-1]
    return (base[:-1] + "-cli") if base.endswith("d") else (base + "-cli")


def _cli_path(binary: str) -> str:
    """CLI du même répertoire que le démon, en chemin absolu."""
    if not binary.startswith("/"):
        return ""
    return binary.rsplit("/", 1)[0] + "/" + _cli_for(binary)


def _version_from_path(binary: str) -> str:
    """Version lisible dans le chemin (``…/srbminer/1.9.4/srbminer``)."""
    for token in str(binary or "").split("/"):
        match = re.match(r"^v?(\d+\.\d+(?:\.\d+)?)$", token)
        if match:
            return match.group(1)
    return ""


_SOFTWARE_NAMES = ("srbminer", "lolminer", "bzminer", "xmrig")
_WALLET_FLAGS = ("-u", "--user", "--wallet", "-w", "-O", "--userpass")


def software_for(name: str) -> str:
    """Logiciel Fossor reconnu ; tout autre mineur CPU/nœud est « custom »."""
    low = str(name or "").lower()
    for software in _SOFTWARE_NAMES:
        if software in low:
            return software
    return "custom"


def wallet_from_argv(argv: Sequence[str]) -> str:
    """Adresse de pool lue dans l'argv réel (``-u``, ``--user``, ``-O user:pass``)."""
    tokens = list(argv or [])
    for index, token in enumerate(tokens):
        if token in _WALLET_FLAGS and index + 1 < len(tokens):
            value = tokens[index + 1]
            return value.split(":", 1)[0] if token in ("-O", "--userpass") else value
        for flag in _WALLET_FLAGS:
            if token.startswith(flag + "="):
                value = token.split("=", 1)[1]
                return value.split(":", 1)[0] if flag in ("-O", "--userpass") else value
    return ""


MINING_VERBS = (
    "generatetoaddress",
    "generatetoadress",
    "setgenerate",
    "startmining",
    "miningaddress",
    "pooladdress",
    "gen=",
)
#: Adresse de minage externe : marqueur de test, EVM, bech32 ou base58.
_ADDRESS_RE = re.compile(
    r"(?:demowallet[0-9A-Za-z]{8,}"
    r"|0x[0-9a-fA-F]{40,64}"
    r"|big1[0-9a-z]{20,70}"
    r"|bc1[0-9a-z]{20,70}"
    r"|[13S][1-9A-HJ-NP-Za-km-z]{25,40})"
)


def find_address(text: str) -> str:
    """Première adresse de minage d'une ligne de commande, sinon vide."""
    match = _ADDRESS_RE.search(text or "")
    return match.group(0) if match else ""


def mask_solo_command(text: str, address: str = "") -> str:
    """Commande d'un nœud : adresse explicite puis masquage des secrets."""
    masked = text or ""
    if address:
        masked = masked.replace(address, truncate_wallet(address))
    return mask_command(masked, max_len=400)


def solo_mining(
    scripts: dict[str, str], *, binary: str, cli: str, fallback_argv: Sequence[str] = (),
    address_files: dict[str, str] | None = None, workers_hint: int = 0,
) -> dict[str, Any]:
    """Commande réelle d'un nœud lue dans ses scripts de lancement.

    ``daemon_argv`` est la ligne qui lance le démon (``./bitcoind -datadir=…``),
    ``mining_command`` celle qui mine (``…-cli generatetoaddress N <adresse>``),
    ``address`` l'adresse externe, ``workers`` le nombre de workers.  Aucune
    valeur n'est inventée : un script illisible laisse les champs vides et une
    raison explicite.

    Les scripts réels passent par des variables (``$CLI generatetoaddress``) et
    lisent l'adresse dans un fichier (``ADDR=$(cat …/mining-address.txt)``) :
    les deux sont résolus depuis les fichiers lus, jamais depuis une valeur
    supposée.
    """
    base = str(binary or "").rsplit("/", 1)[-1]
    cli_base = str(cli or "").rsplit("/", 1)[-1]
    daemon_argv: list[str] = []
    daemon_source = ""
    mining_command = ""
    mining_source = ""
    mining_script = ""
    address = ""
    for path, body in (scripts or {}).items():
        # Un README n'est pas un script : « bitcoind ノード本体 » y est une
        # description, pas une commande (constat prod 2026.11.046).
        if not _is_shell_script(path, body):
            continue
        child = ""
        variables: dict[str, str] = {
            "PWD": path.rsplit("/", 1)[0] if "/" in path else ""
        }
        for raw in _script_body_lines(body):
            line = raw.strip()
            if line.startswith("# --- ") and line.endswith("---"):
                # Script lu par Fossor et recollé ici : le vrai fichier est nommé.
                child = line[len("# --- "):].split(" (")[0].strip()
                continue
            if not line:
                continue
            line = line.strip("&; ")
            assignment = _ASSIGN_RE.match(line)
            if assignment:
                name, value = assignment.group(1), assignment.group(2).strip().strip("\"'")
                expanded = _expand_vars(value, variables)
                source = _ADDRESS_FILE_RE.search(expanded)
                if source:
                    found = _address_from_text(
                        str((address_files or {}).get(source.group(1)) or "")
                    )
                    if found:
                        address = found
                        expanded = found
                else:
                    # « ADDRFILE="$DATADIR/mining-addresses.txt" » : le fichier
                    # cité est une liste d'adresses, jamais un wallet.
                    listed = (address_files or {}).get(expanded)
                    if listed is not None:
                        found = _address_from_text(listed)
                        if found and not address:
                            address = found
                variables[name] = expanded
                # Une affectation simple n'est pas une commande ; seule une
                # substitution « out=$(… generatetoaddress …) » porte une boucle.
                if "$(" not in line:
                    continue
            line = _expand_vars(line, variables)
            tokens = _command_tokens(line)
            head = tokens[0].rsplit("/", 1)[-1] if tokens else ""
            if tokens and base and head == base and not daemon_argv:
                argv = list(tokens)
                argv[0] = binary
                daemon_argv, daemon_source = argv, path
            looks_mining = any(verb in line.lower() for verb in MINING_VERBS)
            # La boucle de minage est une ligne de *CLI* ; la ligne du démon
            # n'est jamais transformée en boucle (elle serait relancée).
            first = line.split()[0] if line.split() else ""
            if (
                cli_base and looks_mining and not mining_command
                and cli_base in line
                and not first.endswith(("echo", "printf"))
            ):
                # « OUT=$(timeout 180 $CLI generatetoaddress …) » : la
                # boucle est dans une substitution, pas en tête de ligne.
                mining_command, mining_source = line, (child or path)
                mining_script = child
                inline_address = find_address(line)
                if inline_address:
                    address = inline_address
            if not address and base and head == base:
                address = find_address(line)
    if not address:
        flat = " ".join(str(token) for token in fallback_argv)
        address = find_address(flat)
        if not mining_command and any(verb in flat.lower() for verb in MINING_VERBS):
            mining_command = flat
    if not address and mining_command:
        address = find_address(mining_command)
    workers = int(workers_hint or 0)
    for text in ([] if workers else (mining_command, " ".join(str(t) for t in fallback_argv))):
        match = re.search(
            r"(?:-genproclimit[= ]|-workers[= ]|-threads[= ]|-t[= ])(\d{1,3})", text or ""
        ) or re.search(r"generatetoaddress\s+(\d{1,3})", text or "")
        if match:
            workers = int(match.group(1))
            break
    reason = ""
    if scripts and base and not daemon_argv:
        reason = "commande réelle du démon absente des scripts lus"
    return {
        "daemon_argv": daemon_argv,
        "daemon_source": daemon_source,
        "mining_command": mining_command,
        "mining_source": mining_source,
        "mining_script": mining_script,
        "address": address,
        "workers": workers,
        "reason": reason,
    }


def parse_ls_exec(text: str) -> dict[str, dict[str, str]]:
    """``ls -l`` par répertoire : nom -> mode des entrées exécutables (fichier ou lien)."""
    out: dict[str, dict[str, str]] = {}
    current = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("LS "):
            current = line[3:].strip()
            out.setdefault(current, {})
            continue
        if line in ("LSEND", "LS_DENIED", ""):
            continue
        if not current or len(line) < 11:
            continue
        mode = line.split(" ", 1)[0]
        if mode[0] not in ("-", "l") or len(mode) < 10:
            continue
        if mode[0] == "-" and "x" not in mode[1:]:
            continue
        rest = line[len(mode):].split(None, 7)
        if len(rest) < 8:
            continue
        out[current][rest[7].split(" -> ")[0]] = mode
    return out


def resolve_cli(binary: str, execs: dict[str, dict[str, str]]) -> dict[str, Any]:
    """CLI du nœud : ``<base>-cli``, sinon l'unique ``*-cli`` du répertoire du démon.

    Le démon lui-même n'est **jamais** retenu faute de preuve d'un RPC ``stop``
    documenté : cette preuve ne peut pas être obtenue sans arrêter le nœud.
    """
    if not binary.startswith("/"):
        return {
            "path": "",
            "reason": "chemin absolu du démon inconnu (droits insuffisants ou processus disparu)",
            "candidates": [],
        }
    directory = binary.rsplit("/", 1)[0]
    names = sorted(execs.get(directory) or {})
    expected = _cli_for(binary)
    candidates = [n for n in names if n.endswith("-cli")]
    if expected in names:
        return {"path": directory + "/" + expected, "reason": "", "candidates": candidates}
    if len(candidates) == 1:
        return {"path": directory + "/" + candidates[0], "reason": "", "candidates": candidates}
    if len(candidates) > 1:
        reason = (
            "plusieurs *-cli dans " + directory + " (" + ", ".join(candidates) + ") : aucun choix prouvé"
        )
    elif not names:
        reason = "répertoire " + directory + " illisible ou vide (sudo -n ls -l)"
    else:
        reason = (
            "aucun *-cli dans " + directory + " ; " + binary.split("/")[-1]
            + " n'est pas retenu sans preuve d'un RPC stop documenté"
        )
    return {"path": "", "reason": reason, "candidates": candidates}


def profile_for(miner: dict[str, Any]) -> dict[str, Any]:
    """Profil Fossor proposé, au plus près de ce qui tourne déjà."""
    solo = str(miner.get("kind") or "") == "solo"
    software = str(miner.get("name") or miner.get("miner_name") or "miner").lower()
    coin = str(miner.get("coin") or "").upper()
    collected = str(miner.get("version") or "").lstrip("vV")
    source = "collecte" if re.match(r"^\d+\.\d+", collected) else ""
    version = collected if source else _version_from_path(str(miner.get("binary") or ""))
    if version and not source:
        source = "chemin"
    if not re.match(r"^\d+\.\d+", version or ""):
        version, source = "0.0.0", "inconnue"
    profile: dict[str, Any] = {
        "kind": "solo" if solo else "pool",
        "name": f"{coin or 'Solo'} adopté" if solo else f"{miner.get('name') or software} adopté",
        "software": software_for(str(miner.get("name") or software)) if not solo else "custom",
        "version": version,
        "version_source": source,
        "coin": coin,
        "pool": "" if solo else str(miner.get("pool") or ""),
        "algorithm": str(miner.get("algorithm") or ""),
        "threads": int(miner.get("threads") or 0) or None,
        "workers": int(miner.get("workers") or 0) or None,
        "wallet": str(miner.get("wallet") or ""),
        "mining_cmdline": str(miner.get("mining_cmdline") or ""),
        "tty_wrapper": False,
        "solo": solo,
        "adopted": True,
    }
    if solo:
        profile["node_binary"] = str(miner.get("binary") or miner.get("daemon") or "")
        profile["datadir"] = str(miner.get("datadir") or "")
        profile["cli"] = str(miner.get("cli") or "")
        profile["cli_candidates"] = list(miner.get("cli_candidates") or [])
    return profile


def unit_for(
    profile: dict[str, Any], argv: Sequence[str], *, user: str, cwd: str = "",
    depends_on: str = "", restart_sec: int = 10,
) -> dict[str, Any]:
    """Unité systemd proposée : même argv absolu, même compte que le processus."""
    name = f"{UNIT_PREFIX}{slug(str(profile['name']))}.service"
    exec_start = " ".join(_sq(token) for token in argv)
    description = (
        f"Fossor miner {slug(str(profile['name']))} ({profile.get('coin') or '?'}), adopté hors Fossor"
    )
    lines = [
        "[Unit]",
        f"Description={description}",
        "After=network-online.target",
    ]
    if depends_on:
        # Le minage ne démarre qu'avec le nœud et s'arrête avec lui.
        lines += ["After=" + depends_on, "BindsTo=" + depends_on]
    lines += [
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={user}",
    ]
    if cwd:
        lines.append(f"WorkingDirectory={cwd}")
    lines += [
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        f"RestartSec={restart_sec}",
        "KillSignal=SIGTERM",
        "TimeoutStopSec=30",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return {
        "name": name,
        "path": f"/etc/systemd/system/{name}",
        "user": user,
        "content": "\n".join(lines),
        "exec_start": exec_start,
    }


def _launcher_script(launcher: dict[str, Any], *, cwd: str = "") -> dict[str, Any]:
    """Script de minage lancé par un screen (``./mine-bigcoin.sh 10``).

    Le démon est détaché (parent 1) : sa ligne de commande ne dit plus qui mine.
    La table ``ps`` garde la ligne ``SCREEN -dmS <nom> ./mine-…`` et c'est ce
    script, avec son argument de workers, qui boucle sur ``generatetoaddress``
    par RPC (constat prod 2026.11.047 : plan à une seule unité, ``mine_unit``
    nul, minage arrêté dès l'adoption).  Aucune valeur inventée : sans screen
    vérifié ni commande lisible, le dictionnaire est vide.
    """
    if str((launcher or {}).get("mode") or "") != "screen":
        return {}
    if not launcher.get("verified"):
        return {}
    try:
        tokens = shlex.split(str(launcher.get("command") or ""))
    except ValueError:
        return {}
    if not tokens:
        return {}
    head = tokens[0]
    base = head.rsplit("/", 1)[-1].lower()
    if base.endswith(("-cli", "-tx", "-util")) or base.endswith("coind") or base.startswith("bitcoin"):
        return {}
    if not (base.endswith((".sh", ".bash")) or head.startswith(("./", "/"))):
        return {}
    path = head
    if not path.startswith("/"):
        path = (str(cwd or "").rstrip("/") + "/" + path[2:]) if str(cwd or "").startswith("/") else ""
    if not path:
        return {}
    workers = 0
    for token in tokens[1:]:
        if token.isdigit() and 1 <= int(token) <= 256:
            workers = int(token)
    return {"path": path, "workers": workers, "command": " ".join(tokens)}


def _launcher_workers(launcher: dict[str, Any]) -> int:
    """Nombre de workers passé au lanceur screen (``./mine-bigcoin.sh 10``)."""
    if str((launcher or {}).get("mode") or "") != "screen":
        return 0
    text = str(launcher.get("command") or "")
    try:
        tokens = shlex.split(text)
    except ValueError:
        return 0
    workers = 0
    for token in tokens[1:]:
        if token.isdigit() and 1 <= int(token) <= 256:
            workers = int(token)
    return workers


def build_item(
    miner: dict[str, Any],
    *,
    raw_args: str,
    host: dict[str, Any],
    account: str,
    launcher: dict[str, Any],
    os_kind: str = "",
    proc: dict[str, Any] | None = None,
    units: Sequence[str] = (),
    unit_files: dict[str, dict[str, str]] | None = None,
    wallet: dict[str, Any] | None = None,
    wallet_backup: dict[str, Any] | None = None,
    cli_ok: dict[str, bool] | None = None,
    scripts: dict[str, str] | None = None,
    address_files: dict[str, str] | None = None,
    confs: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Une entrée du plan : processus, lancement prouvé, profil et unité."""
    solo = str(miner.get("kind") or "") == "solo"
    proc = dict(proc or {})
    cli_ok = dict(cli_ok or {})
    argv = [token for token in shlex.split(raw_args or "") if token]
    exe = str(proc.get("exe") or "")
    cwd = str(proc.get("cwd") or "")
    binary = exe if exe.startswith("/") else (argv[0] if argv and argv[0].startswith("/") else "")
    if binary and argv:
        argv[0] = binary
    datadir = str(miner.get("datadir") or "")
    conf_path, conf_text = node_conf_for(datadir, confs) if solo else ("", "")
    conf_mining = parse_node_conf(conf_text) if solo else {"gen": False, "workers": 0, "address": ""}
    mining = (
        solo_mining(
            scripts or {},
            binary=binary,
            cli=str(miner.get("cli") or ""),
            fallback_argv=argv,
            address_files=address_files,
            workers_hint=_launcher_workers(launcher),
        )
        if solo
        else {}
    )
    if solo:
        if not mining.get("workers") and conf_mining["workers"]:
            mining["workers"] = conf_mining["workers"]
        if not mining.get("address") and conf_mining["address"]:
            mining["address"] = conf_mining["address"]
    # Le screen prouve le script de minage et son nombre de workers, même quand
    # son corps n'a pas été lu : le nœud détaché ne dit plus qui mine.
    launcher_script = _launcher_script(launcher, cwd=cwd) if solo else {}
    script_mining = bool(launcher_script.get("path"))
    if script_mining and not mining.get("mining_command"):
        if not mining.get("workers"):
            mining["workers"] = int(launcher_script.get("workers") or 0)
        mining["mining_script"] = str(launcher_script["path"])
    # Minage interne : le nœud mine lui-même (gen=1 + genproclimit), aucun
    # client RPC à relancer. Une seule unité, celle du nœud.
    internal_mining = bool(
        solo and conf_mining["gen"] and not mining.get("mining_command") and not script_mining
    )
    # La ligne du démon doit porter le datadir détecté. Un README ou une ligne
    # affichée peut fournir un faux argv (constat prod 2026.11.046) : on ne le
    # retient que s'il est cohérent, sinon la ligne de commande du processus fait foi.
    daemon_argv = [str(token) for token in (mining.get("daemon_argv") or [])]
    if solo and datadir and daemon_argv:
        found_datadir = _datadir_arg(daemon_argv)
        if not found_datadir:
            # Le script lance le démon sans répéter le datadir (variable, conf
            # par défaut) : la ligne de commande du processus, elle, le porte.
            daemon_argv.append("-datadir=" + datadir.rstrip("/"))
            mining["daemon_argv"] = list(daemon_argv)
            mining["reason"] = (
                (str(mining.get("reason") or "") + " ; " if mining.get("reason") else "")
                + "datadir repris de la ligne de commande du processus"
            )
        elif found_datadir != datadir.rstrip("/"):
            daemon_argv = []
            mining["daemon_argv"] = []
            mining["reason"] = (
                (str(mining.get("reason") or "") + " ; " if mining.get("reason") else "")
                + "commande du démon écartée : -datadir=" + found_datadir
                + " au lieu de " + datadir
            )
    wallet_path = (
        str((wallet or {}).get("path") or _wallet_path(datadir)) if solo else ""
    )
    wallet_info = dict(wallet or {})
    wallet_present = bool(wallet_info.get("present")) if wallet_info else False
    wallet_denied = bool(wallet_info.get("denied")) if wallet_info else False
    wallet_size = int(wallet_info.get("size") or 0) if wallet_present else 0
    wallet_backup_info = dict(wallet_backup or {})
    wallet_backup_present = bool(wallet_backup_info.get("present")) if wallet_backup_info else False
    wallet_backup_path = str(wallet_backup_info.get("path") or "") if wallet_backup_present else ""
    cli = str(miner.get("cli") or "") if solo else ""
    cli_reason = str(miner.get("cli_reason") or "")
    profile = profile_for(
        {
            **miner,
            "binary": binary,
            "cli": cli,
            "wallet": str(mining.get("address") or miner.get("wallet") or ""),
            "workers": mining.get("workers") or miner.get("workers"),
            "mining_cmdline": str(mining.get("mining_command") or ""),
        }
    )
    if internal_mining:
        profile["internal_mining"] = True
    # Le compte d'origine pilote l'unité ; fossor n'intervient que par sudo.
    unit_user = account
    workdir = datadir if solo else (cwd if cwd.startswith("/") else (binary.rsplit("/", 1)[0] if "/" in binary else "/"))
    # Même choix que les profils GPU : un mineur de pool adopté est installé
    # sous /opt/fossor/miners par pool_steps, et l'unité lance CE fichier, pas
    # le binaire d'origine.  Le collecteur ne reconnaît que les chemins Fossor
    # (is_fossor_process, _binary_markers) : sans cela le processus reste
    # « mineur externe » et l'installation enregistrée ne décrit pas ce qui
    # tourne (constat prod 2026.11.043).
    installed_binary = ""
    if not solo and binary:
        installed_binary = (
            f"{INSTALL_ROOT}/{profile['software']}/{profile['version']}/"
            + binary.rsplit("/", 1)[-1]
        )
    # La commande réelle du démon vient du script lu (bigcoin-start.sh), pas
    # d'une supposition : c'est elle que l'unité Fossor reprend.
    unit_argv = list(daemon_argv or argv)
    if solo:
        # Type=simple : systemd supervise le démon, qui ne doit pas se détacher.
        # « -daemon » est retiré (le CLI, le datadir et l'API RPC sont inchangés) ;
        # Type=forking + PIDFile serait l'autre option, mais le PIDFile du
        # datadir n'existe qu'après le fork et un démon mort le laisse périmé.
        # La conf du nœud peut elle-même dire ``daemon=1`` (korsh.conf) : un
        # simple retrait du drapeau ne suffit pas, le démon se détacherait
        # encore, l'unité sortirait en 0 et systemd tuerait le processus.
        # ``-daemon=0`` force le premier plan quelle que soit la conf.
        unit_argv = [
            token
            for token in unit_argv
            if token not in ("-daemon", "--daemon")
            and not token.lower().startswith(("-daemon=", "--daemon="))
        ]
        daemon_name = str(mining.get("daemon") or binary.rsplit("/", 1)[-1]).lower()
        # Minage interne : le nœud mine seul, les réglages viennent de la conf
        # (déjà lue par le démon) mais l'unité les rend explicites pour que le
        # profil décrive ce qui tourne réellement.
        if internal_mining and conf_mining["workers"]:
            if not any(token.startswith("-gen=") for token in unit_argv):
                unit_argv.append("-gen=1")
            if not any(token.startswith("-genproclimit=") for token in unit_argv):
                unit_argv.append("-genproclimit=" + str(conf_mining["workers"]))
        if daemon_name in ("bitcoind", "korshd") or daemon_name.endswith("coind"):
            unit_argv.append("-daemon=0")
    elif installed_binary and unit_argv:
        unit_argv[0] = installed_binary
    unit = unit_for(profile, unit_argv, user=unit_user, cwd=workdir)
    # Revue : l'unité montrée à l'opérateur ne contient jamais le mot de passe,
    # mais garde le chemin absolu du binaire réel.
    review_source = (
        mask_solo_command(" ".join(str(token) for token in unit_argv), str(mining.get("address") or ""))
        if solo
        else mask_args(" ".join(str(token) for token in unit_argv))
    )
    review_argv = review_source.split()
    if review_argv and (installed_binary or binary):
        review_argv[0] = installed_binary or binary
    unit_review = unit_for(profile, review_argv, user=unit_user, cwd=workdir)
    mine_unit = None
    if solo and (mining.get("mining_command") or script_mining) and mining.get("daemon_argv"):
        loop = "while :; do " + str(mining["mining_command"]) + "; sleep 30; done"
        mine_script = str(mining.get("mining_script") or "")
        # Le script d'origine est repris tel quel quand Fossor l'a lu : il lit
        # lui-même l'adresse dans son fichier (mining-address.txt), qui n'entre
        # donc ni dans l'unité, ni dans le plan. Son argument de workers est
        # celui du lanceur screen (« ./mine-bigcoin.sh 10 »), sinon le script
        # retombe sur « nproc - 1 » et le profil ne décrit plus ce qui tourne.
        if mine_script:
            mine_args = ["/bin/sh", mine_script]
            if re.search(r"(?:^|/)mine-", mine_script) and int(mining.get("workers") or 0):
                mine_args.append(str(int(mining["workers"])))
        else:
            mine_args = ["/bin/sh", "-c", loop]
        mine_profile = {"name": str(profile["name"]) + " mine", "coin": profile.get("coin") or "?"}
        mine_unit = unit_for(
            mine_profile, mine_args, user=unit_user, cwd=workdir,
            depends_on=unit["name"], restart_sec=30,
        )
        mine_review = unit_for(
            mine_profile,
            list(mine_args)
            if mine_script
            else ["/bin/sh", "-c", mask_solo_command(loop, str(mining.get("address") or ""))],
            user=unit_user,
            cwd=workdir,
            depends_on=unit["name"], restart_sec=30,
        )
        mine_unit = {**mine_unit, "review": mine_review["content"]}
        if mine_script and mining.get("mining_command"):
            # Revue seule : le script exécuté mine bien, mais l'opérateur doit
            # voir la boucle qu'il contient (adresse masquée).
            mine_unit["review"] += (
                "# boucle de minage : "
                + mask_solo_command(
                    str(mining["mining_command"]), str(mining.get("address") or "")
                )
                + "\n"
            )
        elif mine_script and script_mining:
            # Script non lu : le screen prouve son nom et ses workers, pas sa
            # boucle. L'opérateur doit voir ce qui mine, sans adresse.
            mine_unit["review"] += (
                "# "
                + mine_script.rsplit("/", 1)[-1]
                + " boucle sur generatetoaddress par RPC ("
                + str(int(mining.get("workers") or 0))
                + " workers) : le nœud ne mine pas lui-même\n"
            )

    warnings: list[str] = []
    blocked = ""
    mode = str(launcher.get("mode") or "")
    denied = str((proc or {}).get("denied_reason") or launcher.get("denied_reason") or "")
    if not binary:
        blocked = denied or "binaire non résolu en chemin absolu (readlink /proc/<pid>/exe)"
    elif not argv:
        blocked = "ligne de commande du processus illisible"
    elif _exec_shell_tokens(str(unit.get("exec_start") or "")):
        blocked = (
            "ExecStart porte une syntaxe shell ("
            + " ".join(_exec_shell_tokens(str(unit.get("exec_start") or "")))
            + ") : systemd la passerait au démon en argument — adoption bloquée"
        )
    elif mode == "service":
        blocked = f"déjà lancé par l'unité {launcher.get('unit') or launcher.get('detail')} : rien à adopter"
    elif not launcher.get("verified"):
        blocked = str(launcher.get("denied_reason") or ("lanceur incertain : " + str(launcher.get("reason") or "aucun lanceur identifié")))
    elif solo and not datadir:
        blocked = "datadir illisible : impossible de sauvegarder le wallet"
    elif solo and datadir and not _datadir_arg(unit_argv):
        blocked = (
            "unité du nœud sans -datadir=" + datadir + " : le démon démarrerait "
            "sur un autre datadir — adoption bloquée"
        )
    elif solo and datadir and _datadir_arg(unit_argv) != datadir.rstrip("/"):
        blocked = (
            "unité du nœud avec -datadir=" + _datadir_arg(unit_argv)
            + " au lieu de " + datadir + " : adoption bloquée"
        )
    elif solo and launcher.get("script") and scripts and not mining.get("daemon_argv"):
        blocked = (
            "commande réelle du démon absente de " + str(launcher.get("script"))
            + " : " + (str(mining.get("reason") or "chaîne de lancement non prouvée"))
        )
    elif solo and (not cli or not cli_ok.get(cli)):
        blocked = cli_reason or f"CLI {cli or '?'} introuvable ou non exécutable dans le répertoire du démon"
    elif solo and wallet_denied:
        blocked = "droits insuffisants : wallet.dat de " + str(miner.get("datadir") or "?") + " illisible sans sudo -n"
    elif solo and not internal_mining and not wallet_present and not mining.get("address"):
        blocked = f"wallet.dat introuvable dans {datadir} : sauvegarde impossible"
    existing_unit: dict[str, Any] | None = None
    if unit["name"] in set(units):
        facts = dict((unit_files or {}).get(unit["name"]) or {})
        body = str(facts.get("body") or "")
        same = _same_miner_unit(body, unit["content"])
        launch_text = " ".join(
            str(launcher.get(key) or "") for key in ("unit", "detail", "reason")
        )
        launched_by_it = mode == "service" and unit["name"] in launch_text
        existing_unit = {
            "name": unit["name"],
            "path": unit["path"],
            "state": str(facts.get("state") or ""),
            "active": str(facts.get("active") or ""),
            "exec_start": _unit_field(body, "ExecStart"),
            "user": _unit_field(body, "User"),
            "origin": "essai Fossor antérieur (unité " + UNIT_PREFIX + "*)",
            "resumable": bool(same),
        }
        if same:
            existing_unit["reason"] = (
                "unité Fossor existante au même ExecStart et au même compte : reprise à l'identique"
            )
            warnings.append(
                f"unité Fossor existante {unit['name']} ({existing_unit['state'] or 'état inconnu'}, "
                f"{existing_unit['active'] or 'activité inconnue'}) : reprise à l'identique — "
                "elle sera réécrite puis redémarrée, sans second mineur en double."
            )
            if launched_by_it:
                # Le profil connu lance déjà le processus par cette unité :
                # c'est un mineur Fossor, pas un essai inconnu à adopter.
                existing_unit["already_adopted"] = True
                existing_unit["reason"] = (
                    "unité écrite par Fossor, identique à l'unité proposée : déjà adoptée, aucune action"
                )
                blocked = (
                    f"unité {unit['name']} déjà adoptée par Fossor (identique) : aucune action"
                )
        else:
            if launched_by_it and installed_binary and _unit_launches(body, binary):
                # Unité écrite par Fossor (c'est elle qui lance le processus en
                # cours) dont l'ExecStart pointe encore le binaire d'origine :
                # le profil et son installation sont connus, il n'y a plus rien
                # à adopter — seulement l'unité à mettre à niveau vers le
                # binaire installé par Fossor (constat prod 2026.11.044).
                existing_unit["already_adopted"] = True
                existing_unit["upgrade"] = {
                    "from": existing_unit["exec_start"],
                    "to": installed_binary,
                }
                existing_unit["reason"] = (
                    "unité écrite par Fossor, qui lance le processus en cours : déjà adoptée — "
                    "mise à niveau de l'unité vers le binaire installé"
                )
                warnings.append(
                    f"unité {unit['name']} déjà adoptée ({existing_unit['state'] or 'état inconnu'}, "
                    f"{existing_unit['active'] or 'activité inconnue'}) : rien à adopter — "
                    "mise à niveau de l'unité (réécriture vers le binaire installé, redémarrage, vérification)."
                )
                blocked = ""
            else:
                existing_unit["reason"] = (
                    "unité Fossor existante au contenu différent ou illisible : reprise manuelle requise"
                )
                blocked = (
                    f"l'unité existante {unit['name']} diffère de l'unité proposée "
                    f"(ExecStart actuel « {existing_unit['exec_start'] or 'illisible'} ») : adoption refusée — "
                    "la reprendre depuis l'écran Unités, ou la supprimer, avant de relancer le plan"
                )
    if profile["version_source"] == "inconnue":
        warnings.append(
            "version non détectée : profil proposé en 0.0.0, à renseigner dans le profil avant activation."
        )
    if solo and mining.get("address") and not wallet_present:
        warnings.append(
            "wallet.dat absent : le nœud mine vers une adresse externe "
            + truncate_wallet(str(mining["address"]))
            + " ; aucune sauvegarde locale possible, l'adresse n'est ni affichée ni journalisée."
        )
    if solo and wallet_backup_present and not wallet_present:
        warnings.append(
            "wallet.dat absent mais " + wallet_backup_path + " présent ("
            + str(int(wallet_backup_info.get("size") or 0))
            + " octets) : copie datée avant toute action, l'adresse de minage reste externe."
        )
    if internal_mining:
        warnings.append(
            "minage interne au nœud (gen=1, genproclimit=" + str(conf_mining["workers"])
            + ") : une seule unité, le nœud mine lui-même ; aucun wallet.dat local requis."
        )
    if os_kind == "hiveos":
        warnings.append(
            "HiveOS : vérifier que l'unité reste activée après reboot "
            "(systemctl is-enabled + persistance /etc/systemd/system)."
        )
    script = str(launcher.get("script") or "")
    if script.startswith("/hive"):
        warnings.append(
            f"lanceur HiveOS ({script}) laissé intact : flight sheet et rig.conf ne sont pas "
            "modifiés ; le mineur CPU hors flight sheet est piloté par l'unité Fossor."
        )
    return {
        "key": f"{miner.get('pid') or '?'}:{miner.get('name') or miner.get('miner_name') or '?'}",
        "pid": miner.get("pid"),
        "process": {
            "name": miner.get("name") or miner.get("miner_name") or "",
            "binary": binary,
            "version": miner.get("version") or "",
            "kind": miner.get("kind") or "gpu",
            "cpu_pct": miner.get("cpu_pct"),
            "cwd": cwd,
        },
        "account": account,
        "args_masked": mask_args(raw_args),
        "datadir": datadir,
        "wallet": wallet_path,
        "wallet_present": wallet_present,
        "wallet_size": wallet_size,
        "wallet_backup": wallet_backup_path,
        "wallet_backup_present": wallet_backup_present,
        "pool": miner.get("pool") or "",
        "threads": miner.get("threads") or 0,
        "api_port": miner.get("api_port"),
        "log": miner.get("log") or host.get("log") or "",
        "launcher": launcher,
        "existing_unit": existing_unit,
        "solo": solo,
        "workers": int(mining.get("workers") or miner.get("workers") or 0),
        "external_mining_address": bool(solo and mining.get("address")),
        "address_masked": truncate_wallet(str(mining.get("address") or "")),
        "mining_command_masked": mask_solo_command(
            str(mining.get("mining_command") or ""), str(mining.get("address") or "")
        ),
        "_addresses": [
            value
            for value in dict.fromkeys(
                (
                    str(mining.get("address") or ""),
                    wallet_from_argv(argv),
                    wallet_from_argv(argv).split(".")[0],
                )
            )
            if value
        ],
        "_solo_address": str(mining.get("address") or ""),
        "_mining_command": str(mining.get("mining_command") or ""),
        "_mine_unit": mine_unit,
        "mine_unit": (
            {
                **{key: value for key, value in mine_unit.items() if key not in ("content", "exec_start")},
                "content": mine_unit.get("review") or "",
                "exec_start": mask_solo_command(
                    str(mine_unit.get("exec_start") or ""), str(mining.get("address") or "")
                ),
            }
            if mine_unit
            else None
        ),
        "os_kind": os_kind,
        "adoptable": not blocked,
        "blocked_reason": blocked,
        "warnings": warnings,
        "profile": profile,
        "unit": unit_review,
        "_unit": unit,
        "verify_after_minutes": VERIFY_MINUTES,
    }


def _digest(outputs: dict[str, Any] | None, key: str) -> str:
    text = str((outputs or {}).get(key) or "").lower()
    match = re.search(r"\b([a-f0-9]{64})\b", text)
    return match.group(1) if match else ""


def adopted_profile_payload(item: dict[str, Any]) -> dict[str, Any]:
    """Charge utile d'un profil Fossor réel, tirée de l'entrée adoptable.

    Le binaire est celui que ``pool_steps`` copie sous ``/opt/fossor/miners`` ;
    le gabarit reprend l'argv réel, donc un démarrage ultérieur par la route
    ``/miner/start`` exécute exactement le même mineur.
    """
    profile = dict(item.get("profile") or {})
    binary = str((item.get("process") or {}).get("binary") or "")
    argv = list(item.get("_original_argv") or [])
    if argv:
        argv[0] = binary
    software = str(profile.get("software") or "custom")
    version = str(profile.get("version") or "0.0.0")
    rel = binary.rsplit("/", 1)[-1] if binary else ""
    installed = f"{INSTALL_ROOT}/{software}/{version}/{rel}" if rel else binary
    cmdline = " ".join([installed] + [str(token) for token in argv[1:]]) if argv else ""
    wallet = str(profile.get("wallet") or "") or wallet_from_argv(argv)
    if item.get("solo"):
        node = str(profile.get("node_binary") or binary)
        return {
            "kind": "solo",
            "name": str(profile.get("name") or (item.get("process") or {}).get("name") or "adopté"),
            "coin": str(profile.get("coin") or ""),
            "wallet": wallet,
            "pool": "solo",
            "software": "custom",
            "binary_url": "",
            "sha256": "",
            "binary_path": node,
            "version": str(profile.get("version") or "0.0.0"),
            "cmdline": str(item.get("_mining_command") or node),
            "api_port": 0,
            "api_kind": "",
            "execution_mode": "host",
            "threads": 0,
            "wallet_mode": "node_address",
            "node_binary": node,
            "datadir": str(profile.get("datadir") or item.get("datadir") or ""),
            "workers": int(item.get("workers") or 0),
            "mining_cmdline": str(item.get("_mining_command") or ""),
        }
    return {
        "kind": "pool",
        "name": str(profile.get("name") or (item.get("process") or {}).get("name") or "adopté"),
        "coin": str(profile.get("coin") or ""),
        "wallet": wallet,
        "pool": "solo" if item.get("solo") else str(profile.get("pool") or item.get("pool") or ""),
        "software": software,
        "binary_url": "",
        "sha256": "",
        "binary_path": rel or str(profile.get("node_binary") or ""),
        "version": version,
        "cmdline": cmdline,
        "api_port": int(item.get("api_port") or 0),
        "api_kind": "",
        "execution_mode": "host",
        "threads": int(item.get("threads") or 0),
        "wallet_mode": "node_address" if item.get("solo") else "pool_address",
    }


def persist_profile(db, machine, item: dict[str, Any], *, outputs: dict[str, Any] | None = None,
                    actor: str = "fred"):
    """Crée le profil réel et l'installation après une adoption réussie.

    Sans ``_original_argv`` (plan public, secrets retirés), rien n'est écrit :
    le wallet et la commande ne se devinent pas.
    """
    import uuid as uuid_lib

    from app.installations import installed_path, record_installation
    from app.models import AuditLog, Device, MinerProfile, ProfileInstallation

    if not item.get("adoptable") or not item.get("_original_argv"):
        return None
    payload = adopted_profile_payload(item)
    name = str(payload.pop("name"))
    existing = db.query(MinerProfile).filter(MinerProfile.name == name).first()
    if existing is not None:
        row = (
            db.query(ProfileInstallation)
            .filter(
                ProfileInstallation.profile_id == existing.id,
                ProfileInstallation.machine_id == machine.id,
            )
            .first()
        )
        if row is not None:
            return existing
        name = f"{name} ({machine.id})"
    digest = _digest(outputs, "binary")
    payload["sha256"] = digest
    profile = MinerProfile(uuid=str(uuid_lib.uuid4()), enabled=True, name=name, **payload)
    db.add(profile)
    db.commit()
    db.refresh(profile)
    if item.get("solo"):
        # Un nœud n'est pas copié : l'installation atteste le profil sur la
        # machine (l'avertissement « token sans profil » s'éteint), sans SHA256.
        record_installation(
            db, profile, machine, digest, str(profile.node_binary or ""), "solo_node"
        )
    else:
        record_installation(db, profile, machine, digest, installed_path(profile), "adopted")
    kind = str((item.get("process") or {}).get("kind") or "")
    if kind in ("cpu", "solo"):
        for device in db.query(Device).filter(
            Device.machine_id == machine.id, Device.kind == "cpu"
        ).all():
            device.occupied_external = False
            device.occupied_by = "fossor_default"
    db.add(
        AuditLog(
            actor=actor,
            action="profil adopté",
            object_ref=f"profil #{profile.id} · {machine.name}",
            result="ok",
            output=f"{payload['coin']} · {name}",
        )
    )
    db.commit()
    return profile


def _neutralize(
    item: dict[str, Any], when: str
) -> tuple[list[str], list[dict[str, str]], list[str], list[str]]:
    """Copie datée puis neutralisation du ou des lanceurs, avant tout arrêt.

    Retourne aussi les **preuves** : chaque fichier est relu après la
    modification et la ligne doit y être commentée.  Une preuve qui échoue
    arrête l'adoption (``apply``), elle ne peut pas être déclarée faite.
    """
    launcher = item.get("launcher") or {}
    mode = str(launcher.get("mode") or "")
    account = str(launcher.get("account") or item.get("account") or "")
    binary = str((item.get("process") or {}).get("binary") or "").split("/")[-1]
    commands: list[str] = []
    restores: list[dict[str, str]] = []
    labels: list[str] = []
    proofs: list[str] = []
    sessions = [str(s) for s in (launcher.get("screens") or []) if s]
    if mode == "screen" and launcher.get("screen"):
        sessions = list(dict.fromkeys([str(launcher["screen"]), *sessions]))
    for session in sessions:
        commands.append(f"sudo -n screen -S {_sq(session)} -X quit 2>/dev/null || true")
        labels.append("screen " + session)
        proofs.append(
            "if sudo -n screen -ls 2>/dev/null | grep -q " + _sq("." + session)
            + "; then echo NEUTRALIZE_FAILED_SCREEN; exit 1; "
            "else echo NEUTRALIZE_OK_SCREEN; fi"
        )
    cron_file = _clean_path(str(launcher.get("cron_file") or ""))
    cron_line = str(launcher.get("cron_line") or "")
    if cron_file and cron_line:
        backup = "/var/backups/fossor/" + cron_file.split("/")[-1] + "-" + when
        expr = "s|^(" + re.escape(cron_line) + ")|# fossor-adoption " + when + " : \\1|"
        commands += [
            "sudo -n mkdir -p /var/backups/fossor",
            f"sudo -n cp -p {_sq(cron_file)} {_sq(backup)}",
            f"sudo -n sed -i -e {_sq(expr)} {_sq(cron_file)}",
        ]
        restores.append({"kind": "script", "account": account, "backup": backup, "target": cron_file})
        labels.append("entrée de " + cron_file + " commentée")
        commented = f"# fossor-adoption {when} : {cron_line}"
        proofs.append(
            "c=$(sudo -n cat " + _sq(cron_file) + " | grep -cF " + _sq(commented)
            + "); a=$(sudo -n cat " + _sq(cron_file) + " | grep -cxF " + _sq(cron_line)
            + "); if [ \"$c\" -ge 1 ] && [ \"$a\" -eq 0 ]; "
            "then echo NEUTRALIZE_OK_CRON; else echo \"NEUTRALIZE_FAILED_CRON c=$c a=$a\"; exit 1; fi"
        )
    if mode in ("cron", "cron @reboot") and not cron_file:
        backup = f"/var/backups/fossor/cron-{account}-{when}.cron"
        detail = str(launcher.get("detail") or "")
        if detail:
            expr = "s|^(" + re.escape(detail) + ")|# fossor-adoption " + when + " : \\1|"
            commands += [
                "sudo -n mkdir -p /var/backups/fossor",
                f"sudo -n -u {_sq(account)} crontab -l | sudo -n tee {_sq(backup)} >/dev/null",
                f"sudo -n chmod 600 {_sq(backup)}",
                f"sudo -n -u {_sq(account)} crontab -l | sed {_sq(expr)} | sudo -n -u {_sq(account)} crontab -",
            ]
            restores.append({"kind": "cron", "account": account, "backup": backup, "target": ""})
            labels.append("crontab")
            commented = f"# fossor-adoption {when} : {detail}"
            read = f"sudo -n -u {_sq(account)} crontab -l 2>/dev/null"
            proofs.append(
                "c=$(" + read + " | grep -cF " + _sq(commented)
                + "); a=$(" + read + " | grep -cxF " + _sq(detail)
                + "); if [ \"$c\" -ge 1 ] && [ \"$a\" -eq 0 ]; "
                "then echo NEUTRALIZE_OK_CRONTAB; else echo \"NEUTRALIZE_FAILED_CRONTAB c=$c a=$a\"; exit 1; fi"
            )
    script = _clean_path(str(launcher.get("script") or ""))
    if script.startswith(("/hive/", "/hive-config/")):
        # HiveOS possède /hive : flight sheet et rig.conf ne sont jamais
        # modifiés. Le mineur CPU hors flight sheet est piloté par l'unité
        # fossor-miner-* installée dans /etc/systemd/system.
        labels.append("script HiveOS laissé intact (flight sheet, rig.conf)")
        script = ""
    if script and mode != "service hors Fossor" and binary:
        backup = f"/var/backups/fossor/script-{script.split('/')[-1]}-{when}"
        expr = "/" + re.escape(binary) + "/s/^/# fossor-adoption " + when + " : /"
        commands += [
            f"sudo -n mkdir -p /var/backups/fossor",
            f"sudo -n cp -p {_sq(script)} {_sq(backup)}",
            f"sudo -n sed -i -e {_sq(expr)} {_sq(script)}",
        ]
        restores.append({"kind": "script", "account": account, "backup": backup, "target": script})
        labels.append("script")
        active = "^[^#].*/" + re.escape(binary)
        proofs.append(
            "c=$(sudo -n cat " + _sq(script) + " | grep -cF " + _sq(f"# fossor-adoption {when} :")
            + "); a=$(sudo -n cat " + _sq(script) + " | grep -cE " + _sq(active)
            + "); if [ \"$c\" -ge 1 ] && [ \"$a\" -eq 0 ]; "
            "then echo NEUTRALIZE_OK_SCRIPT; else echo \"NEUTRALIZE_FAILED_SCRIPT c=$c a=$a\"; exit 1; fi"
        )
    if mode == "service hors Fossor" and launcher.get("unit"):
        unit = str(launcher["unit"])
        commands.append(f"sudo -n systemctl disable --now {_sq(unit)}")
        restores.append({"kind": "unit", "account": account, "backup": "", "target": unit})
        labels.append("unité " + unit)
        proofs.append(
            "if ! systemctl is-enabled --quiet " + _sq(unit) + " 2>/dev/null && "
            "! systemctl is-active --quiet " + _sq(unit) + " 2>/dev/null; "
            "then echo NEUTRALIZE_OK_UNIT; else echo NEUTRALIZE_FAILED_UNIT; exit 1; fi"
        )
    return commands, restores, labels, proofs


def _units_active_proof(names: Sequence[str], *, tries: int = 20) -> str:
    """``systemctl is-active`` = active pour toutes les unités, après délai."""
    clean = [str(name) for name in names if name]
    checks = " && ".join(
        f"[ \"$(systemctl is-active {_sq(name)} 2>/dev/null)\" = active ]" for name in clean
    )
    listing = " ".join(clean)
    return (
        f"for i in $(seq 1 {tries}); do if {checks}; "
        f"then echo UNIT_ACTIVE {listing}; exit 0; fi; sleep 1; done; "
        f"echo UNIT_INACTIVE {listing}; exit 1"
    )


def _unit_cgroup_check(name: str) -> str:
    """Unité active ET processus principal vu sous son cgroup (à l'échéance)."""
    q = _sq(name)
    return (
        f"u={q}; a=$(systemctl is-active \"$u\" 2>/dev/null); "
        f"p=$(systemctl show -p MainPID --value \"$u\" 2>/dev/null); "
        f"if [ \"$a\" = active ] && [ \"${{p:-0}}\" -gt 0 ] "
        f"&& grep -qF \"$u\" \"/proc/$p/cgroup\" 2>/dev/null; then "
        f"echo \"VERIFY_OK unit=$u pid=$p cgroup=$(tail -1 /proc/$p/cgroup)\"; "
        f"else echo \"VERIFY_FAILED unit=$u active=$a pid=${{p:-0}}\"; exit 1; fi"
    )


def pool_steps(item: dict[str, Any], *, when: str | None = None) -> list[dict[str, Any]]:
    """Séquence d'un mineur de pool : lanceur neutralisé **avant** l'arrêt."""
    when = when or stamp()
    unit = item.get("_unit") or item["unit"]
    binary = str((item.get("process") or {}).get("binary") or "")
    dest_dir = f"{INSTALL_ROOT}/{item['profile']['software']}/{item['profile']['version']}"
    dest = f"{dest_dir}/{binary.split('/')[-1]}" if binary else ""
    pid = int(item.get("pid") or 0)
    commands, restores, labels, proofs = _neutralize(item, when)
    neutralize: dict[str, Any]
    if commands:
        neutralize = {
            "key": "neutralize",
            "label": "lanceur neutralisé avant l'arrêt (" + ", ".join(labels) + "), copie datée conservée",
            "command": " && ".join(commands),
            "backup": restores[0]["backup"] if restores else "",
            "restores": restores,
            "proof": " && ".join(proofs),
        }
    else:
        neutralize = {
            "key": "neutralize",
            "label": "aucun lanceur automatique à neutraliser",
            "kind": "skip",
            "command": "",
            "backup": "",
            "restores": [],
        }
    persist = ""
    if item.get("os_kind") == "hiveos":
        persist = " && test \"$(systemctl is-enabled " + _sq(unit["name"]) + ")\" = enabled"
    return [
        {
            "key": "profile",
            "label": "création du profil Fossor",
            "kind": "db",
            "command": "",
        },
        {
            "key": "binary",
            "label": "binaire adopté et empreinte relevée",
            "command": _sudo(
                f"test -x {_sq(binary)} && install -d -m 0755 {_sq(dest_dir)} "
                f"&& cp -p {_sq(binary)} {_sq(dest)} && sha256sum {_sq(dest)}"
            ),
        },
        neutralize,
        {
            "key": "stop",
            "label": "arrêt propre du processus actuel (SIGTERM, attente de sortie)",
            "command": (
                f"kill -TERM {pid} && "
                f"for i in $(seq 1 {POOL_STOP_TIMEOUT}); do kill -0 {pid} 2>/dev/null || exit 0; sleep 1; done; exit 1"
            ),
            "proof": (
                f"if kill -0 {pid} 2>/dev/null; then echo 'STOP_FAILED pid {pid} encore vivant'; exit 1; "
                f"else echo 'STOP_OK pid {pid} disparu'; fi"
            ),
        },
        {
            "key": "unit",
            "label": (
                f"mise à niveau de l'unité existante {unit['name']} vers le binaire installé par Fossor "
                "(réécriture, redémarrage, vérification)"
                if (item.get("existing_unit") or {}).get("upgrade")
                else f"reprise de l'unité existante {unit['name']} (réécriture à l'identique) et redémarrage"
                if (item.get("existing_unit") or {}).get("resumable")
                else f"installation de l'unité sous le compte d'origine ({item.get('account')}), activation"
            ),
            "command": _sudo(
                f"cat > {_sq(unit['path'])} <<'FOSSOR_UNIT'\n{unit['content']}FOSSOR_UNIT\n"
                f"systemctl daemon-reload && systemctl enable --now {_sq(unit['name'])}"
                + (
                    f" && systemctl restart {_sq(unit['name'])}"
                    if (item.get("existing_unit") or {}).get("upgrade")
                    else ""
                )
                + persist
            ),
            "proof": _units_active_proof([unit["name"]]),
        },
        {
            "key": "verify",
            "label": f"vérification du hashrate dans {VERIFY_MINUTES} minutes",
            "kind": "deferred",
            "command": _unit_cgroup_check(unit["name"]),
            "after_minutes": VERIFY_MINUTES,
        },
    ]


def solo_steps(item: dict[str, Any], *, when: str | None = None) -> list[dict[str, Any]]:
    """Séquence d'un nœud solo : wallet, lanceur neutralisé, arrêt par CLI."""
    when = when or stamp()
    unit = item.get("_unit") or item["unit"]
    datadir = str(item["datadir"]).rstrip("/")
    wallet = item["wallet"]
    backup = f"{wallet}{WALLET_BACKUP_TAG}{when}"
    cli = item["profile"].get("cli") or ""
    pid = int(item.get("pid") or 0)
    stop_cmd = _sq(cli) + " -datadir=" + _sq(datadir) + " stop"
    commands, restores, labels, proofs = _neutralize(item, when)
    neutralize: dict[str, Any]
    if commands:
        neutralize = {
            "key": "neutralize",
            "label": "lanceur neutralisé avant l'arrêt (" + ", ".join(labels) + "), copie datée conservée",
            "command": " && ".join(commands),
            "backup": restores[0]["backup"] if restores else "",
            "restores": restores,
            "proof": " && ".join(proofs),
        }
    else:
        neutralize = {
            "key": "neutralize",
            "label": "aucun lanceur automatique à neutraliser",
            "kind": "skip",
            "command": "",
            "backup": "",
            "restores": [],
        }
    wallet_step: dict[str, Any]
    if item.get("wallet_present"):
        wallet_step = {
            "key": "wallet",
            "label": "sauvegarde du wallet.dat (copie datée, droits 600, taille et empreinte)",
            "command": (
                f"test -s {_sq(wallet)} && cp -p {_sq(wallet)} {_sq(backup)} && chmod 600 {_sq(backup)} "
                f"&& test \"$(stat -c %s {_sq(wallet)})\" = \"$(stat -c %s {_sq(backup)})\" "
                f"&& test \"$(sha256sum < {_sq(wallet)} | cut -d' ' -f1)\" = \"$(sha256sum < {_sq(backup)} | cut -d' ' -f1)\" "
                f"&& echo WALLET_BACKUP_OK"
            ),
            "backup": backup,
        }
    elif item.get("wallet_backup_present"):
        source = str(item.get("wallet_backup") or "")
        backup = f"{source}{WALLET_BACKUP_TAG}{when}"
        wallet_step = {
            "key": "wallet",
            "label": (
                "wallet.dat absent : copie datée de wallet-backup.dat avant toute action "
                "(droits 600, taille et empreinte)"
            ),
            "command": (
                f"test -s {_sq(source)} && cp -p {_sq(source)} {_sq(backup)} && chmod 600 {_sq(backup)} "
                f"&& test \"$(stat -c %s {_sq(source)})\" = \"$(stat -c %s {_sq(backup)})\" "
                f"&& test \"$(sha256sum < {_sq(source)} | cut -d' ' -f1)\" = \"$(sha256sum < {_sq(backup)} | cut -d' ' -f1)\" "
                f"&& echo WALLET_BACKUP_OK"
            ),
            "backup": backup,
        }
    else:
        # Pas de wallet.dat : le nœud mine vers une adresse externe. Rien à
        # sauvegarder, et l'adresse n'apparaît jamais ici.
        wallet_step = {
            "key": "wallet",
            "label": (
                "aucun wallet.dat dans " + datadir
                + " : le nœud mine vers une adresse externe, aucune sauvegarde locale"
            ),
            "kind": "skip",
            "command": "",
            "backup": "",
        }
    unit_command = (
        f"cat > {_sq(unit['path'])} <<'FOSSOR_UNIT'\n{unit['content']}FOSSOR_UNIT\n"
    )
    mine = item.get("_mine_unit") or {}
    enable = _sq(unit["name"])
    if mine:
        unit_command += (
            f"cat > {_sq(mine['path'])} <<'FOSSOR_UNIT'\n{mine['content']}FOSSOR_UNIT\n"
        )
        enable = _sq(mine["name"]) + " " + enable
    return [
        wallet_step,
        neutralize,
        {
            "key": "stop",
            "label": "arrêt par le CLI absolu du nœud, attente de la fin du processus",
            "command": (
                f"{stop_cmd} && for i in $(seq 1 {SOLO_TIMEOUT}); do kill -0 {pid} 2>/dev/null || exit 0; sleep 1; done; exit 1"
            ),
            "proof": (
                f"if kill -0 {pid} 2>/dev/null; then echo 'STOP_FAILED pid {pid} encore vivant'; exit 1; "
                f"else echo 'STOP_OK pid {pid} disparu'; fi"
            ),
            "forbids": ["kill -9"],
        },
        {
            "key": "unit",
            "label": (
                f"reprise de l'unité existante {unit['name']} (réécriture à l'identique) et redémarrage"
                if (item.get("existing_unit") or {}).get("resumable")
                else f"unité identique à la commande d'origine, compte d'origine ({item.get('account')}), même datadir"
            ),
            "command": _sudo(
                unit_command
                + f"systemctl daemon-reload && systemctl enable --now {enable}"
            ),
            "proof": _units_active_proof(
                ([mine["name"]] if mine else []) + [unit["name"]]
            ),
        },
        {
            "key": "verify",
            "label": "getblockchaininfo, hauteur qui progresse, getmininginfo",
            "kind": "deferred",
            "command": " && ".join(
                part
                for part in (
                    _unit_cgroup_check(mine["name"]) if mine else "",
                    _unit_cgroup_check(unit["name"]),
                    f"{_sq(cli)} -datadir={_sq(datadir)} getblockchaininfo",
                )
                if part
            ),
            "after_minutes": VERIFY_MINUTES,
        },
    ]


def steps_for(item: dict[str, Any], *, when: str | None = None) -> list[dict[str, Any]]:
    return solo_steps(item, when=when) if item.get("solo") else pool_steps(item, when=when)


def rollback_for(item: dict[str, Any], *, when: str | None = None) -> list[dict[str, Any]]:
    """Retour arrière : unité arrêtée, ancien processus et lanceurs d'origine."""
    steps = steps_for(item, when=when)
    unit = item.get("_unit") or item["unit"]
    original = item["process"]["binary"]
    raw_argv = list(item.get("_original_argv") or ([original] if original else []))
    if item.get("solo") and raw_argv and "-daemon" not in raw_argv:
        raw_argv.append("-daemon")
    relaunch = " ".join(_sq(token) for token in raw_argv) if raw_argv else _sq(original)
    account = item["account"]
    cwd = str(item.get("datadir") or (item.get("process") or {}).get("cwd") or "")
    inner = (f"cd {_sq(cwd)} && " if cwd else "") + "exec " + relaunch
    # Un nœud lancé par un script screen (``./mine-bigcoin.sh 10``) se relance
    # par CE script, pas par le seul démon : sinon les workers de minage
    # manquent après le retour arrière.
    launcher = dict(item.get("launcher") or {})
    launch_command = str(launcher.get("command") or "")
    process_cwd = str((item.get("process") or {}).get("cwd") or cwd)
    screen_inner = (
        (f"cd {_sq(process_cwd)} && " if process_cwd else "") + "exec " + launch_command
    ) if launch_command else inner
    actions: list[dict[str, Any]] = [
        {
            "key": "stop_unit",
            "label": "arrêt des unités Fossor adoptées",
            "command": _sudo(
                "systemctl disable --now "
                + " ".join(
                    _sq(name)
                    for name in (
                        [(item.get("_mine_unit") or {}).get("name") or ""] + [unit["name"]]
                    )
                    if name
                )
                + " || true"
            ),
        },
        {
            "key": "relaunch",
            "label": (
                "relance de l'ancien mineur dans son screen d'origine"
                if (item.get("launcher") or {}).get("mode") == "screen"
                and (item.get("launcher") or {}).get("screen")
                else "relance de l'ancien processus, commande absolue, même compte"
            ),
            "command": _sudo(
                f"runuser -u {_sq(account)} -- screen -dmS {_sq(str(launcher.get('screen')))} sh -c {_sq(screen_inner)}"
                if launcher.get("mode") == "screen" and launcher.get("screen")
                else f"runuser -u {_sq(account)} -- sh -c {_sq(inner)}"
            ),
        },
    ]
    neutralize = next((s for s in steps if s["key"] == "neutralize"), None)
    order = {"script": 0, "unit": 1, "cron": 2}
    for restore in sorted(
        (neutralize or {}).get("restores") or [],
        key=lambda entry: order.get(entry.get("kind"), 3),
    ):
        kind = restore.get("kind")
        backup = restore.get("backup") or ""
        if kind == "script":
            actions.append(
                {
                    "key": "restore_script",
                    "label": "script d'origine restauré depuis la copie datée",
                    "command": _sudo(f"cp -p {_sq(backup)} {_sq(restore.get('target') or '')}"),
                }
            )
        elif kind == "cron":
            actions.append(
                {
                    "key": "restore_cron",
                    "label": "crontab d'origine restaurée depuis la copie datée",
                    "command": f"sudo -n -u {_sq(restore.get('account') or account)} crontab {_sq(backup)}",
                }
            )
        elif kind == "unit":
            actions.append(
                {
                    "key": "restore_unit",
                    "label": "unité d'origine réactivée",
                    "command": _sudo(f"systemctl enable --now {_sq(restore.get('target') or '')}"),
                }
            )
    return actions


def touches_existing_unit(steps: Sequence[dict[str, Any]], units: Iterable[str]) -> str:
    """Une unité ``fossor-miner-*`` existante touchée par une étape → refus."""
    existing = sorted({str(u) for u in units or [] if str(u).startswith(UNIT_PREFIX)})
    for step in steps:
        command = str(step.get("command") or "")
        for unit in existing:
            if unit in command:
                return unit
    return ""


def height_of(text: str) -> int | None:
    match = re.search(r'"blocks"\s*:\s*(\d+)', text or "")
    return int(match.group(1)) if match else None


def hashrate_seen(text: str) -> bool:
    """Une ligne de hashrate réelle (``123.4 kH/s``), pas un zéro."""
    for match in re.finditer(r"(\d+(?:[.,]\d+)?)\s*([kKmMgGtT]?H/s)", text or ""):
        value = float(match.group(1).replace(",", "."))
        if value > 0:
            return True
    return False


def verify_solo(snapshot_before: str, snapshot_after: str) -> dict[str, Any]:
    before, after = height_of(snapshot_before), height_of(snapshot_after)
    ok = after is not None and (before is None or after >= before)
    return {"ok": ok, "height_before": before, "height_after": after}


# --------------------------------------------------------------------------- #
# Exécution (utilisée par la mission d'exécution, jamais à la construction)
# --------------------------------------------------------------------------- #
async def apply(
    runner,
    item: dict[str, Any],
    *,
    when: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Joue la séquence ; une étape n'est « done » qu'avec sa preuve.

    ``dry_run`` reste vrai par défaut : la conception n'exécute rien et ne
    prétend rien avoir fait (``done`` reste vide, ``planned`` liste le prévu).
    Une commande qui réussit sans que sa **preuve** réussisse est un échec :
    la réponse dit ``failed``, l'étape, la sortie et le retour arrière proposé.
    """
    if not item.get("adoptable"):
        raise AdoptionError(item.get("blocked_reason") or "adoption impossible")
    steps = steps_for(item, when=when)
    done: list[str] = []
    planned: list[str] = []
    deferred: list[dict[str, Any]] = []
    outputs: dict[str, str] = {}
    proofs: dict[str, str] = {}

    async def fail(step: dict[str, Any], detail: str) -> dict[str, Any]:
        actions = rollback_for(item, when=when)
        if "stop" in done:
            rolled = await rollback(runner, item, when=when)
        else:
            # Rien de destructif n'a été joué : ne pas relancer un processus
            # qui tourne encore (doublon). Le retour arrière reste proposé.
            rolled = {"ok": True, "played": [], "skipped": "aucune action destructive exécutée"}
        return {
            "ok": False,
            "status": "failed",
            "failed_step": step["key"],
            "detail": str(detail)[:400],
            "done": done,
            "outputs": outputs,
            "proofs": proofs,
            "rollback": rolled,
            "rollback_proposed": [action["key"] for action in actions],
        }

    for step in steps:
        kind = step.get("kind")
        if kind == "deferred":
            deferred.append({
                "key": step["key"],
                "after_minutes": step.get("after_minutes"),
                "command": step.get("command", ""),
            })
            continue
        if kind in ("db", "skip"):
            planned.append(step["key"])
            continue
        if dry_run:
            planned.append(step["key"])
            continue
        status, out, err = await runner(step["command"])
        outputs[step["key"]] = out or ""
        if status != 0:
            return await fail(step, err or out or "commande en échec")
        proof = str(step.get("proof") or "")
        if proof:
            proof_status, proof_out, proof_err = await runner(proof)
            proofs[step["key"]] = proof_out or ""
            if proof_status != 0:
                return await fail(step, proof_out or proof_err or "preuve absente")
        done.append(step["key"])
    return {
        "ok": True,
        "status": "dry-run" if dry_run else "ok",
        "done": done,
        "planned": planned,
        "pending": [step["key"] for step in deferred],
        "deferred": deferred,
        "outputs": outputs,
        "proofs": proofs,
        "pending_verification": VERIFY_MINUTES,
        "dry_run": dry_run,
    }


async def verify(runner, item: dict[str, Any], *, when: str | None = None) -> dict[str, Any]:
    """Vérification différée : unité active ET processus vu sous son cgroup."""
    step = next((s for s in steps_for(item, when=when) if s["key"] == "verify"), None)
    if step is None:
        return {
            "ok": False,
            "status": "failed",
            "failed_step": "verify",
            "detail": "étape verify absente du plan",
            "rollback_proposed": [],
        }
    status, out, err = await runner(step["command"])
    if status != 0:
        return {
            "ok": False,
            "status": "failed",
            "failed_step": "verify",
            "detail": (out or err or "vérification en échec")[:400],
            "rollback_proposed": [action["key"] for action in rollback_for(item, when=when)],
        }
    return {"ok": True, "status": "ok", "step": "verify", "output": out or ""}


async def rollback(runner, item: dict[str, Any], *, when: str | None = None) -> dict[str, Any]:
    actions = rollback_for(item, when=when)
    played: list[str] = []
    for action in actions:
        status, _out, _err = await runner(action["command"])
        played.append(action["key"])
        if status != 0 and action["key"] == "relaunch":
            return {"ok": False, "played": played, "error": "relance de l'ancien processus impossible"}
    return {"ok": True, "played": played}


def finish_adoption(db, machine, item: dict[str, Any], profile=None) -> None:
    """Bascule d'occupation après succès : ``fossor_default``, minage inchangé."""
    from app.devices import mark_external_devices

    kept = [
        entry
        for entry in _machine_miners(machine)
        if str(entry.get("pid")) != str(item.get("pid")) or entry.get("name") != item["process"]["name"]
    ]
    machine.external_miners = _json(kept)
    devices = getattr(machine, "devices", []) or []
    for device in devices:
        if device.occupied_external:
            device.occupied_external = False
            device.occupied_by = "fossor_default"
    if profile is not None and str(getattr(profile, "kind", "") or "") in ("pool", "solo"):
        from app.models import Device

        for device in db.query(Device).filter(
            Device.machine_id == machine.id, Device.kind == "cpu", Device.present == True  # noqa: E712
        ).all():
            if device.occupied_external or device.default_token_id:
                device.occupied_external = False
                device.occupied_by = "fossor_default"
    db.commit()


def _machine_miners(machine) -> list[dict[str, Any]]:
    import json

    try:
        value = json.loads(machine.external_miners or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Sondes de l'hôte et plan complet (toutes en lecture seule)
# --------------------------------------------------------------------------- #
PROBE_PS = "ps -eo user:20,pid,ppid,pcpu,etimes,args --no-headers"
PROBE_UNITS = "systemctl list-unit-files 'fossor-miner-*' --no-legend --no-pager 2>/dev/null || true"


def _unit_command(units: Sequence[str]) -> str:
    """État et contenu des unités fossor-* déjà présentes (lecture seule)."""
    lines: list[str] = []
    for raw in units:
        name = re.sub(r"[^A-Za-z0-9_.@-]", "", str(raw or ""))
        if not name.startswith(UNIT_PREFIX):
            continue
        lines += [
            "echo " + _sq("UNITFILE " + name),
            f"systemctl show -p UnitFileState -p ActiveState --value {_sq(name)} 2>/dev/null",
            f"sudo -n cat {_sq('/etc/systemd/system/' + name)} 2>/dev/null || cat {_sq('/etc/systemd/system/' + name)} 2>/dev/null || true",
            "echo EOFILE",
        ]
    if not lines:
        return ""
    return "sh -c " + _sq("\n".join(lines))


def parse_unit_files(text: str) -> dict[str, dict[str, str]]:
    """``UNITFILE n`` puis UnitFileState, ActiveState, contenu jusqu'à EOFILE."""
    out: dict[str, dict[str, str]] = {}
    name = ""
    body: list[str] = []
    state: list[str] = []
    for raw in (text or "").splitlines():
        if raw.startswith("UNITFILE "):
            name, body, state = raw.split(None, 1)[1].strip(), [], []
            out[name] = {"state": "", "active": "", "body": ""}
            continue
        if not name:
            continue
        if raw == "EOFILE":
            out[name]["body"] = "\n".join(body)
            if state:
                out[name]["state"] = state[0]
            if len(state) > 1:
                out[name]["active"] = state[1]
            name = ""
            continue
        stripped = raw.strip()
        if not body and stripped and "=" not in stripped and len(state) < 2:
            state.append(stripped)
            continue
        body.append(raw)
    return out


def _unit_field(body: str, field: str) -> str:
    prefix = field + "="
    for line in (body or "").splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def _same_miner_unit(body: str, content: str) -> bool:
    """Même mineur : même argv absolu et même compte, le reste étant réécrit."""
    mine, theirs = _unit_field(content, "ExecStart"), _unit_field(body, "ExecStart")
    if not mine or not theirs or " ".join(mine.split()) != " ".join(theirs.split()):
        return False
    return _unit_field(body, "User") == _unit_field(content, "User")


def _unit_launches(body: str, binary: str) -> bool:
    """L'``ExecStart`` de *body* démarre exactement *binary* (premier jeton)."""
    first = (_unit_field(body, "ExecStart").split() or [""])[0]
    return bool(binary) and first == binary


def _proc_command(pids: Sequence[str]) -> str:
    lines: list[str] = ['if sudo -n true 2>/dev/null; then echo "SUDO ok"; else echo "SUDO denied"; fi']
    for pid in pids:
        p = re.sub(r"[^0-9]", "", str(pid or ""))
        if not p:
            continue
        lines.append("echo 'PID " + p + "'")
        lines.append('echo "EXE $(sudo -n readlink /proc/{p}/exe 2>/dev/null || readlink /proc/{p}/exe 2>/dev/null)"'.replace("{p}", p))
        lines.append('echo "CWD $(sudo -n readlink /proc/{p}/cwd 2>/dev/null || readlink /proc/{p}/cwd 2>/dev/null)"'.replace("{p}", p))
        lines.append('echo "UNIT $( (sudo -n cat /proc/{p}/cgroup 2>/dev/null || cat /proc/{p}/cgroup 2>/dev/null) | tail -1 | sed \'s|.*/||\')"'.replace("{p}", p))
        lines.append('echo "PPID $( (sudo -n sed -n \'s/^PPid:[[:space:]]*//p\' /proc/{p}/status 2>/dev/null || sed -n \'s/^PPid:[[:space:]]*//p\' /proc/{p}/status 2>/dev/null) | head -1)"'.replace("{p}", p))
        lines.append('echo "CMD $( (sudo -n tr \'\\0\' \' \' < /proc/{p}/cmdline 2>/dev/null || tr \'\\0\' \' \' < /proc/{p}/cmdline 2>/dev/null) )"'.replace("{p}", p))
        lines.append('echo "STY $( (sudo -n cat /proc/{p}/environ 2>/dev/null || cat /proc/{p}/environ 2>/dev/null) | tr \'\\0\' \'\\n\' | sed -n \'s/^STY=//p\' | head -1)"'.replace("{p}", p))
    return "sh -c " + _sq("\n".join(lines))


def _ls_command(dirs: Sequence[str]) -> str:
    """``sudo -n ls -l`` du répertoire du démon : noms et droits, jamais le contenu."""
    lines: list[str] = []
    for raw in dirs:
        path = _clean_path(raw)
        if not path:
            continue
        lines += [
            "echo " + _sq("LS " + path),
            "sudo -n ls -l " + _sq(path) + " 2>/dev/null || ls -l " + _sq(path) + " 2>/dev/null || echo LS_DENIED",
            "echo LSEND",
        ]
    if not lines:
        return ""
    return "sh -c " + _sq("\n".join(lines))


def _read_files_command(paths: Sequence[str]) -> str:
    lines: list[str] = []
    for raw in paths:
        path = _clean_path(raw)
        if not path:
            continue
        lines += [
            "echo " + _sq("FILE " + path),
            f"sudo -n cat {_sq(path)} 2>/dev/null || cat {_sq(path)} 2>/dev/null || true",
            "echo EOFILE",
        ]
    return "sh -c " + _sq("\n".join(lines))


def _search_command(names: Sequence[str], dirs: Sequence[str] = ()) -> str:
    wanted = [re.sub(r"[^A-Za-z0-9_.+-]", "", str(n)) for n in names if n]
    wanted = [n for n in wanted if len(n) >= 4]
    if not wanted:
        return ""
    args = " ".join("-e " + _sq(n) for n in wanted)
    where = " ".join(
        dict.fromkeys([*SEARCH_DIRS, *(str(d) for d in dirs if str(d).startswith("/"))])
    )
    return (
        f"timeout 25 sudo -n grep -rls --binary-files=without-match {args} {where} 2>/dev/null | head -20 || true"
    )


def _conf_command(datadirs: Sequence[str]) -> str:
    """Contenu des ``*.conf`` de chaque datadir (lecture seule, sudo -n)."""
    lines: list[str] = []
    for raw in datadirs:
        path = _clean_path(raw)
        if not path:
            continue
        lines += [
            "echo " + _sq("CONF " + path),
            "for f in " + _sq(path + "/") + "*.conf; do [ -f \"$f\" ] || continue; "
            "echo \"FILE $f\"; sudo -n cat \"$f\" 2>/dev/null || cat \"$f\" 2>/dev/null; "
            "echo EOFILE; done",
        ]
    if not lines:
        return ""
    return "sh -c " + _sq("\n".join(lines))


def _probe_command(
    wallets: Sequence[str], clis: Sequence[str], datadirs: Sequence[str] = (),
) -> str:
    lines: list[str] = []
    for raw in clis:
        path = _clean_path(raw)
        if path:
            lines.append(
                "if sudo -n test -x " + _sq(path) + " 2>/dev/null || test -x " + _sq(path) + " 2>/dev/null; "
                "then echo " + _sq("X " + path) + "; else echo " + _sq("N " + path) + "; fi"
            )
    for raw in wallets:
        path = _clean_path(raw)
        if path:
            lines.append(
                "if sudo -n test -f " + _sq(path) + " 2>/dev/null; then "
                "echo " + _sq("W " + path) + " $(sudo -n stat -c %s " + _sq(path) + " 2>/dev/null); "
                "elif test -f " + _sq(path) + " 2>/dev/null; then "
                "echo " + _sq("W " + path) + " $(stat -c %s " + _sq(path) + " 2>/dev/null); "
                "elif sudo -n true 2>/dev/null; then echo " + _sq("W " + path) + " -1; "
                "elif ! test -r $(dirname " + _sq(path) + ") 2>/dev/null; then echo " + _sq("W " + path) + " -2; "
                "else echo " + _sq("W " + path) + " -1; fi"
            )
    # Wallet d'un nœud : à la racine du datadir ou dans un sous-répertoire de
    # wallet (``data/miner/wallet.dat`` pour un wallet descripteur), plus la
    # sauvegarde manuelle ``wallet-backup.dat``.
    for raw in datadirs:
        path = _clean_path(raw)
        if not path:
            continue
        lines.append(
            "for f in " + _sq(path) + "/wallet.dat " + _sq(path) + "/*/wallet.dat "
            + _sq(path) + "/wallet-backup.dat; do "
            "if sudo -n test -f \"$f\" 2>/dev/null; then echo \"W $f $(sudo -n stat -c %s \"$f\" 2>/dev/null)\"; "
            "elif test -f \"$f\" 2>/dev/null; then echo \"W $f $(stat -c %s \"$f\")\"; fi; done"
        )
    if not lines:
        return ""
    return "sh -c " + _sq("\n".join(lines))


async def read_host(runner, miners: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Lectures **seulement** : ps, écrans, unités, crontabs, /proc, scripts, CLI, wallets.

    Toute lecture d'un processus, d'un fichier ou d'une crontab d'un autre compte passe
    par ``sudo -n`` ; si ``sudo -n`` échoue, le mineur est marqué « droits insuffisants ».
    """
    _status, ps_text, _err = await runner(PROBE_PS)
    _status, screens, _err = await runner(
        "screen -ls 2>/dev/null; sudo -n screen -ls 2>/dev/null || true"
    )
    _status, units_text, _err = await runner(PROBE_UNITS)
    units = [line.split()[0] for line in (units_text or "").splitlines() if line.strip()]
    unit_files: dict[str, dict[str, str]] = {}
    if units:
        _s, unit_text, _e = await runner(_unit_command(units))
        unit_files = parse_unit_files(unit_text)

    rows = parse_ps_tree(ps_text)
    by_pid = {str(row.get("pid")): row for row in rows}
    accounts: set[str] = set()
    for row in rows:
        accounts.add(str(row.get("user") or ""))
    for miner in miners or []:
        accounts.add(str(miner.get("user") or ""))
    crontabs: dict[str, str] = {}
    crontabs_ok: dict[str, bool] = {}
    for account in sorted({a for a in accounts if a}):
        cleaned = re.sub(r"[^a-z0-9_.-]", "", str(account).lower())
        if not cleaned:
            continue
        script = (
            "if sudo -n -u " + cleaned + " true 2>/dev/null; then\n"
            "  out=$(sudo -n -u " + cleaned + " crontab -l 2>&1); rc=$?\n"
            "  if [ $rc -eq 0 ]; then printf '%s\\n' \"$out\"; echo __CRON_OK__;\n"
            "  elif printf '%s' \"$out\" | grep -q 'no crontab'; then echo __CRON_EMPTY__;\n"
            "  else printf '%s\\n' \"$out\"; echo __CRON_DENIED__; fi\n"
            "elif [ \"$(id -un)\" = '" + cleaned + "' ]; then\n"
            "  out=$(crontab -l 2>&1); rc=$?\n"
            "  if [ $rc -eq 0 ]; then printf '%s\\n' \"$out\"; echo __CRON_OK__;\n"
            "  elif printf '%s' \"$out\" | grep -q 'no crontab'; then echo __CRON_EMPTY__;\n"
            "  else printf '%s\\n' \"$out\"; echo __CRON_DENIED__; fi\n"
            "else echo __CRON_DENIED__; fi\n"
        )
        _s, text, _e = await runner("sh -c " + _sq(script))
        text = text or ""
        crontabs_ok[account] = "__CRON_DENIED__" not in text
        crontabs[account] = "\n".join(
            line
            for line in text.splitlines()
            if line not in ("__CRON_OK__", "__CRON_EMPTY__", "__CRON_DENIED__")
        )

    pids = [str(m.get("pid") or "") for m in miners or []]
    _s, proc_text, _e = await runner(_proc_command(pids))
    proc = parse_proc_info(proc_text)
    sudo_ok = "SUDO ok" in (proc_text or "")

    autostart: dict[str, str] = {}
    _s, hive_text, _e = await runner(_read_files_command(HIVE_AUTOSTART))
    autostart = {path: body for path, body in parse_files(hive_text).items() if (body or "").strip()}
    script_paths: set[str] = set()
    for text in [*crontabs.values(), *autostart.values()]:
        for entry in parse_crontab(text):
            path = _script_path(entry["command"])
            if path:
                script_paths.add(path)
    names: list[str] = []
    wallets: list[str] = []
    cli_dirs: list[str] = []
    datadirs: list[str] = []
    binaries: dict[str, str] = {}
    for miner in miners or []:
        pid = str(miner.get("pid") or "")
        facts = proc.get(pid, {})
        exe = str(facts.get("exe") or "")
        binary = exe.split("/")[-1] if exe else str(miner.get("binary") or "").split("/")[-1]
        if binary:
            names.append(binary)
        if str(miner.get("kind")) == "solo":
            raw_row = str((by_pid.get(pid) or {}).get("args") or facts.get("cmd") or "")
            absolute = exe if exe.startswith("/") else str(miner.get("binary") or "")
            if not absolute.startswith("/"):
                absolute = ""
            binaries[pid] = absolute
            datadir = str(miner.get("datadir") or "") or _datadir(raw_row)
            if not datadir and absolute:
                datadir = absolute.rsplit("/", 1)[0] + "/data"
            wallets.append(_wallet_path(datadir))
            if datadir and datadir not in datadirs:
                datadirs.append(datadir)
            if absolute:
                cli_dirs.append(absolute.rsplit("/", 1)[0])
    confs: dict[str, str] = {}
    conf_command = _conf_command(datadirs)
    if conf_command:
        _s, conf_text, _e = await runner(conf_command)
        confs = parse_files(conf_text)
    search = _search_command(
        names, [value.rsplit("/", 1)[0] for value in binaries.values() if "/" in value]
    )
    if search:
        _s, found, _e = await runner(search)
        for line in (found or "").splitlines():
            path = _clean_path(line.strip())
            if path:
                script_paths.add(path)
    scripts: dict[str, str] = {}
    if script_paths:
        _s, files, _e = await runner(_read_files_command(sorted(script_paths)))
        scripts = parse_files(files)
    if scripts:
        extra: set[str] = set()
        for path, body in list(scripts.items()):
            directory = path.rsplit("/", 1)[0] if "/" in path else ""
            for token in re.findall(r"[A-Za-z0-9_./-]+\.sh", body or ""):
                child = token if token.startswith("/") else (directory + "/" + token if directory else token)
                if child not in scripts:
                    extra.add(child)
        if extra:
            _s, more, _e = await runner(_read_files_command(sorted(extra)[:5]))
            children = parse_files(more)
            for path, body in list(scripts.items()):
                directory = path.rsplit("/", 1)[0] if "/" in path else ""
                linked: list[str] = []
                for token in re.findall(r"[A-Za-z0-9_./-]+\.sh", body or ""):
                    child = token if token.startswith("/") else (directory + "/" + token if directory else token)
                    if child in children:
                        linked.append("# --- " + child + " (chaîne de lancement, lu par Fossor) ---\n" + children[child])
                if linked:
                    scripts[path] = body + "\n" + "\n".join(linked)

    # Fichiers d'adresse cités par les scripts (« ADDR=$(cat …) ») : lus en
    # lecture seule, comme les scripts eux-mêmes.  Le nœud Korsh n'a pas de
    # wallet.dat : son adresse est la seule preuve de minage.
    address_files: dict[str, str] = {}
    address_paths = sorted({
        match.group(1)
        for body in scripts.values()
        for match in _ADDRESS_FILE_RE.finditer(body or "")
    } | script_address_paths(scripts) | {
        datadir.rstrip("/") + "/" + name
        for datadir in datadirs
        for name in ("mining-addresses.txt", "mining-address.txt", "address.txt")
    })
    if address_paths:
        _s, address_text, _e = await runner(_read_files_command(address_paths[:8]))
        address_files = parse_files(address_text)

    execs: dict[str, dict[str, str]] = {}
    listing_cmd = _ls_command(cli_dirs)
    if listing_cmd:
        _s, listing, _e = await runner(listing_cmd)
        execs = parse_ls_exec(listing)

    clis: dict[str, dict[str, Any]] = {}
    resolved: list[str] = []
    for pid, absolute in binaries.items():
        info = resolve_cli(absolute, execs)
        clis[pid] = info
        if info["path"]:
            resolved.append(str(info["path"]))
    probe = _probe_command(wallets, resolved, datadirs)
    cli_ok: dict[str, bool] = {}
    wallet_info: dict[str, dict[str, Any]] = {}
    if probe:
        _s, probed, _e = await runner(probe)
        cli_ok = parse_cli_ok(probed)
        wallet_info = parse_wallet_info(probed)
        for pid, info in list(clis.items()):
            path = str(info.get("path") or "")
            if path and cli_ok.get(path) is False:
                clis[pid] = {
                    "path": "",
                    "reason": "CLI " + path + " non exécutable",
                    "candidates": list(info.get("candidates") or []),
                }
    denied: dict[str, str] = {}
    for pid in binaries:
        if not str((proc.get(pid) or {}).get("exe") or "") and not sudo_ok:
            denied[pid] = "droits insuffisants : /proc/" + pid + "/exe illisible sans sudo -n"
    return {
        "ps": ps_text,
        "tree": parse_ps_tree(ps_text),
        "screens": parse_screens(screens),
        "units": units,
        "unit_files": unit_files,
        "crontabs": crontabs,
        "crontabs_ok": crontabs_ok,
        "autostart": autostart,
        "proc": proc,
        "scripts": scripts,
        "address_files": address_files,
        "confs": confs,
        "cli_ok": cli_ok,
        "clis": clis,
        "denied": denied,
        "wallets": wallet_info,
    }


def _enrich_solo(
    miner: dict[str, Any],
    raw_args: str,
    facts: dict[str, Any],
    *,
    cli_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    argv = shlex.split(raw_args or "")
    exe = str(facts.get("exe") or "")
    declared = str(miner.get("binary") or "")
    binary = exe if exe.startswith("/") else (declared if declared.startswith("/") else (argv[0] if argv and argv[0].startswith("/") else ""))
    datadir = str(miner.get("datadir") or "") or _datadir(raw_args)
    if not datadir and binary.startswith("/"):
        datadir = binary.rsplit("/", 1)[0] + "/data"
    info = dict(cli_info or {})
    return {
        **miner,
        "binary": binary,
        "datadir": datadir,
        "cli": str(info.get("path") or ""),
        "cli_reason": str(info.get("reason") or ""),
        "cli_candidates": list(info.get("candidates") or []),
    }


def _pick_wallet(
    wallets: dict[str, dict[str, Any]], datadir: str,
) -> tuple[str, dict[str, Any] | None]:
    """``wallet.dat`` du datadir, y compris dans un sous-répertoire de wallet."""
    base = str(datadir or "").rstrip("/")
    if not base:
        return "", None
    exact = base + "/wallet.dat"
    for path in [exact] + sorted(p for p in wallets if p != exact):
        info = dict(wallets.get(path) or {})
        if not path.endswith("/wallet.dat"):
            continue
        if path != exact and not path.startswith(base + "/"):
            continue
        if info.get("present"):
            return path, {**info, "path": path}
    info = dict(wallets.get(exact) or {})
    return exact, ({**info, "path": exact} if info else None)


async def build_plan(runner, machine, miners: Sequence[dict[str, Any]], *, include_secrets: bool = False) -> dict[str, Any]:
    """Plan d'adoption en lecture seule. Aucune commande d'écriture."""
    miners = [dict(m) for m in (miners or [])]
    host = await read_host(runner, miners)
    tree = host["tree"]
    by_pid = {str(row["pid"]): row for row in tree}
    items: list[dict[str, Any]] = []
    for miner in miners:
        pid = str(miner.get("pid") or "")
        row = by_pid.get(pid, {})
        raw = str(row.get("args") or "") or str(miner.get("cmd") or "")
        account = str(row.get("user") or miner.get("user") or "")
        facts = dict(host["proc"].get(pid) or {})
        facts["pid"] = pid
        if pid in host["denied"]:
            facts["denied_reason"] = host["denied"][pid]
        if str(miner.get("kind")) == "solo":
            miner = _enrich_solo(miner, raw, facts, cli_info=host["clis"].get(pid))
        hints = [
            str(miner.get("coin") or ""),
            str(miner.get("name") or "").split("-")[0],
        ]
        launcher = launcher_of(
            raw,
            account=account,
            crontabs=host["crontabs"],
            crontabs_ok=host["crontabs_ok"],
            screens=host["screens"],
            units=host["units"],
            hints=[h for h in hints if h],
            proc=facts,
            tree=tree,
            scripts=host["scripts"],
            autostart=host["autostart"],
        )
        if str(miner.get("kind")) == "solo":
            wallet_path, wallet_choice = _pick_wallet(host["wallets"], str(miner.get("datadir") or ""))
            backup_path = str(miner.get("datadir") or "").rstrip("/") + "/wallet-backup.dat"
            backup_info = dict(host["wallets"].get(backup_path) or {})
            if backup_info.get("present"):
                backup_info["path"] = backup_path
            else:
                backup_info = {}
        else:
            wallet_path, wallet_choice, backup_info = "", None, {}
        item = build_item(
            miner,
            raw_args=raw,
            host={"log": miner.get("log") or ""},
            account=account,
            launcher=launcher,
            os_kind=str(getattr(machine, "os_kind", "") or ""),
            proc=facts,
            units=host["units"],
            unit_files=host["unit_files"],
            wallet=wallet_choice,
            wallet_backup=backup_info,
            cli_ok=host["cli_ok"],
            scripts=host["scripts"],
            address_files=host.get("address_files") or {},
            confs=host.get("confs") or {},
        )
        conflict = touches_existing_unit(list(steps_for(item)) + list(rollback_for(item)), host["units"])
        own = str((item.get("_unit") or {}).get("name") or "")
        resumed = bool(
            (item.get("existing_unit") or {}).get("resumable")
            or (item.get("existing_unit") or {}).get("upgrade")
        )
        if conflict and item["adoptable"] and not (resumed and conflict == own):
            item["adoptable"] = False
            item["blocked_reason"] = (
                f"le plan toucherait l'unité existante {conflict} : adoption refusée"
            )
        if include_secrets:
            # Jamais renvoyés par l'API : servent uniquement à l'exécution.
            item["_original_argv"] = shlex.split(raw) if raw else []
        else:
            # Le plan public ne porte ni unité réelle, ni adresse de nœud, ni
            # commande de minage en clair — y compris dans le profil proposé.
            addresses = [str(value) for value in item.pop("_addresses", []) or []]
            address = str(item.pop("_solo_address", "") or "")
            if address and address not in addresses:
                addresses.append(address)
            if address:
                proposed = dict(item.get("profile") or {})
                proposed["wallet"] = truncate_wallet(address)
                proposed["mining_cmdline"] = mask_solo_command(
                    str(proposed.get("mining_cmdline") or ""), address
                )
                item["profile"] = proposed
            item.pop("_unit", None)
            item.pop("_mine_unit", None)
            item.pop("_mining_command", None)
            item = _mask_tree(item, addresses)
        items.append(item)
    return {
        "machine": {
            "id": getattr(machine, "id", None),
            "name": getattr(machine, "name", ""),
            "host": getattr(machine, "host", ""),
            "os_kind": getattr(machine, "os_kind", ""),
        },
        "miners": items,
        "read_only": True,
    }
