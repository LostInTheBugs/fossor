"""Commandes de relevé en lecture seule, communes à la collecte SSH et à l'agent.

Bibliothèque standard uniquement : ce module est embarqué dans l'agent
(:mod:`app.agent_bundle`), qui tourne sur les machines sans aucune dépendance.
Les deux voies exécutent donc exactement les mêmes commandes.
"""

from __future__ import annotations

import re
import textwrap
from typing import Any

# ── Whitelisted commands ──────────────────────────────────────────────
WHITELISTED_COMMANDS: dict[str, str] = {
    "identify": textwrap.dedent("""\
        hostname; whoami; uname -srm
        cat /etc/os-release 2>/dev/null | head -5
        test -d /hive && echo HIVEOS=1
    """).strip(),
    # Read-only hardware inventory. Every tool is optional: a missing tool
    # leaves its section empty instead of failing the command (exit 0).
    "detect_hw": textwrap.dedent("""\
        echo '### CPU'
        lscpu -J 2>/dev/null || cat /proc/cpuinfo 2>/dev/null
        nproc 2>/dev/null
        grep -m1 '^flags' /proc/cpuinfo 2>/dev/null
        echo '### MEM'
        free -b 2>/dev/null
        echo '### GPU_NVIDIA'
        if command -v nvidia-smi >/dev/null 2>&1; then
          nvidia-smi --query-gpu=index,name,memory.total,pci.bus_id,driver_version,uuid --format=csv,noheader,nounits 2>/dev/null
        fi
        echo '### GPU_COMPUTE'
        if command -v nvidia-smi >/dev/null 2>&1; then
          nvidia-smi --query-compute-apps=pid,process_name,gpu_id,used_memory --format=csv,noheader 2>/dev/null
        fi
        echo '### PS_MINERS'
        ps -eo args 2>/dev/null | grep -Ei 'srbminer|bzminer|xmrig|t-rex|lolminer|gminer|nbminer|onezerominer|peakminer|phoenixminer|teamredminer' | grep -v grep
        echo '### GPU_PCI'
        if command -v lspci >/dev/null 2>&1; then
          lspci -nn 2>/dev/null | grep -Ei 'vga|3d|display'
        fi
        echo '### VIRT'
        test -e /dev/kvm && echo KVM=1
        command -v virsh >/dev/null 2>&1 && echo VIRSH=1
        echo "KVM_DOMAIN=$(virsh --connect qemu:///system capabilities 2>/dev/null | grep -c \"domain type='kvm'\")"
        command -v pveversion >/dev/null 2>&1 && echo PVERSION=1
        echo '### OS'
        hostname 2>/dev/null
        uname -srm 2>/dev/null
        cat /etc/os-release 2>/dev/null | head -5
        test -d /hive && echo HIVEOS=1
        exit 0
    """).strip(),
    # Live mining snapshot (§8 phase 2). Read-only, no sudo: HiveOS dumps are
    # world-readable, nvidia-smi and ps are unprivileged. Every tool is
    # optional; a missing file/tool leaves its section empty (exit 0).
    "collect_stats": textwrap.dedent("""\
        echo '### HIVE_STAT'
        cat /run/hive/last_stat.json 2>/dev/null
        echo '### HIVE_GPU'
        cat /run/hive/gpu-stats.json 2>/dev/null
        echo '### NVSMI'
        if command -v nvidia-smi >/dev/null 2>&1; then
          nvidia-smi --query-gpu=index,pci.bus_id,temperature.gpu,power.draw,fan.speed,utilization.gpu --format=csv,noheader,nounits 2>/dev/null
        fi
        echo '### PS_MINERS'
        ps -eo user:32,pid,pcpu,etimes,args 2>/dev/null | awk 'NR==1{print;next} substr($5,1,1)=="["{next} $3+0>0 || /stratum|srbminer|cpuminer|wam-miner|xmrig|generatetoaddress|mine[-_]|miner[.]sh|--api-port|--pool|--url|korshd|bitcoind|-cli /{print}'
        echo '### PROC_UNIT'
        # 2026.11.045 : unité systemd réelle de chaque mineur candidat.  Un
        # processus HiveOS lancé depuis /root/... ne porte aucun marqueur
        # Fossor : son cgroup est la seule preuve lisible sans élever les droits.
        for p in $(ps -eo pid=,args= 2>/dev/null | grep -Ei 'stratum|srbminer|cpuminer|wam-miner|xmrig|generatetoaddress|mine[-_]|miner[.]sh|--api-port|--pool|--url|korshd|bitcoind|-cli ' | grep -v grep | awk '{print $1}'); do
          u=$(tail -1 /proc/$p/cgroup 2>/dev/null | sed 's|.*/||')
          if [ -n "$u" ]; then printf '%s %s\n' "$p" "$u"; fi
        done
        echo '### UPTIME'
        cat /proc/uptime 2>/dev/null
        exit 0
    """).strip(),
    # Pilotage compatible HiveOS (§4.1 ter, §4.6, §4.7) : sonde **lecture seule**
    # de la flight sheet, du watchdog et du mineur en cours.  Aucun fichier n'est
    # modifié ; `miner status` et `wd status` sont sans effet de bord.  Les
    # secrets (`RIG_PASSWD`) sont masqués par `app.hiveos.parse_probe`.
    "hiveos_probe": textwrap.dedent("""\
        echo '### HIVE_ROOT'
        test -d /hive && echo HIVEOS=1
        test -x /hive/bin/miner && echo MINER_BIN=/hive/bin/miner
        test -d /hive/miners/custom && echo CUSTOM_DIR=1
        echo '### WALLET_CONF'
        cat /hive-config/wallet.conf 2>/dev/null || sudo -n cat /hive-config/wallet.conf 2>/dev/null
        echo '### RIG_CONF'
        cat /hive-config/rig.conf 2>/dev/null || sudo -n cat /hive-config/rig.conf 2>/dev/null
        echo '### CUR_MINER'
        cat /run/hive/cur_miner 2>/dev/null
        echo '### MINER_DIRS'
        ls -1 /run/hive/miners 2>/dev/null
        echo '### CUSTOM'
        ls -1 /hive/miners/custom 2>/dev/null
        echo '### MINER_STATUS'
        sudo -n /hive/bin/miner status 2>/dev/null || /hive/bin/miner status 2>/dev/null || sudo -n miner status 2>/dev/null
        echo '### WD_STATUS'
        sudo -n /hive/bin/wd status 2>/dev/null || /hive/bin/wd status 2>/dev/null
        echo '### MINER_PS'
        ps -eo pid,pcpu,etimes,args 2>/dev/null | grep -F '/hive/miners/' | grep -v grep
        echo '### HIVE_STAT'
        cat /run/hive/last_stat.json 2>/dev/null
        echo '### HIVE_GPU'
        cat /run/hive/gpu-stats.json 2>/dev/null
        exit 0
    """).strip(),
    # Read-only inventory of the *other* components (§4.2 bis): RAM, disks,
    # non-GPU PCI cards and HiveOS fans.  sudo -n never prompts; a missing tool
    # leaves its section empty and the command still exits 0.
    "inventory": textwrap.dedent("""\
        echo '### DMIDECODE'
        sudo -n dmidecode -t memory 2>/dev/null
        echo '### MEMINFO'
        cat /proc/meminfo 2>/dev/null
        echo '### LSBLK'
        lsblk -d -o NAME,ROTA,TRAN,SIZE,MODEL 2>/dev/null
        echo '### LSPCI'
        lspci 2>/dev/null
        echo '### HIVE_STAT'
        cat /run/hive/last_stat.json 2>/dev/null
        exit 0
    """).strip(),
    # SRBMiner / miner HTTP API bound to 127.0.0.1 on the machine: the
    # container cannot reach it, so the request is relayed through SSH
    # (fallback used by the collector; {port} is validated as an int).
    # Parité mining.html : solde du nœud solo BigCoin (Ryzen .155), lecture seule.
    "solo_getbalance": textwrap.dedent(
        """\
        echo '### BALANCE'
        /home/administrator/bigcoin-mine/bigcoin/bigcoin-cli -datadir=/home/administrator/bigcoin-mine/bigcoin/data getbalance 2>/dev/null
        exit 0
        """
    ).strip(),
    # SRBMiner 3.8.3 sert son relevé sur ``/summary`` ; ``/`` répond 404.
    # ``-f`` fait échouer curl sur un 404 pour passer au repli, sinon un corps
    # vide passait pour une réponse et le contrôle concluait « injoignable ».
    "miner_api": (
        "curl -sf -m 5 http://127.0.0.1:{port}/summary 2>/dev/null "
        "|| curl -sf -m 5 http://127.0.0.1:{port}/ 2>/dev/null "
        "|| wget -qO- -T 5 http://127.0.0.1:{port}/summary 2>/dev/null "
        "|| wget -qO- -T 5 http://127.0.0.1:{port}/ 2>/dev/null "
        "|| exit 0"
    ),
    # Empreinte du binaire **déjà installé** sur la machine (adoption, §4.5).
    # {path} est validé avant formatage : jamais de métacaractère shell.
    "binary_sha256": "sha256sum -- '{path}' 2>/dev/null; exit 0",
}


CPU_PROBE_PATH_RE = re.compile(r"^/[A-Za-z0-9_.\-/]{1,300}$")
#: ``~`` accepté pour la redirection du lanceur d'un script solo (c1).
CPU_PROBE_LOG_RE = re.compile(r"^~?/[A-Za-z0-9_.\-/]{1,300}$")
CPU_PROBE_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
#: Relative form accepted for a ``*-cli`` / ``-datadir`` resolved from cwd.
CPU_PROBE_REL_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,300}$")
CPU_PROBE_BIN_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")


def cpu_probe_command(probes: dict[str, Any], *, extra: str = "",
                      tx_count: int = 200) -> str:
    """Whitelisted, read-only ``collect_cpu`` command built from *probes*.

    Every interpolated value is validated here: an absolute path with no shell
    metacharacter, a digit port, a safe basename.  Anything else is dropped, so
    a hostile command line can never reach the shell of the machine.
    """
    from app.cpu_stats import DEFAULT_API_PORTS  # noqa: F401  (documented coupling)

    lines = [
        # Read-only helper: the plain run first, sudo only when needed (fossor
        # account with a NOPASSWD sudoers entry), never an interactive prompt.
        "RD() { \"$@\" 2>/dev/null || sudo -n \"$@\" 2>/dev/null; }",
        "echo '### PROC_STAT'",
        "head -n 8 /proc/stat 2>/dev/null",
        "echo '### POWER'",
        # RAPL est souvent réservé à root : lecture directe puis `sudo -n`.
        "for f in /sys/class/powercap/*/energy_uj; do [ -e \"$f\" ] && "
        "printf '%s|%s|%s\\n' \"$f\" \"$(RD cat \"$f\" 2>/dev/null)\" "
        "\"$(RD cat \"${f%energy_uj}max_energy_range_uj\" 2>/dev/null)\"; done 2>/dev/null",
        "echo '### CPUINFO'",
        "grep -iE '^(processor|cpu mhz|model name)' /proc/cpuinfo 2>/dev/null",
        "echo '### FREQ'",
        "for f in /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq; do [ -e \"$f\" ] && "
        "RD cat \"$f\" 2>/dev/null; done 2>/dev/null",
        "echo '### HWMON'",
        "for d in /sys/class/hwmon/hwmon*/; do "
        "n=$(cat \"${d}name\" 2>/dev/null); "
        "for f in \"${d}\"temp*_input; do [ -r \"$f\" ] || continue; "
        "l=$(cat \"${f%_input}_label\" 2>/dev/null); "
        "printf '%s|%s|%s\\n' \"$n\" \"$l\" \"$(cat \"$f\" 2>/dev/null)\"; done; "
        "done 2>/dev/null",
        "echo '### POWERH'",
        # AMD amd_energy / zenpower exposent power1_input (microwatts) là où
        # RAPL manque : même lecture, avec la source dans la ligne.
        "for d in /sys/class/hwmon/hwmon*/; do "
        "n=$(cat \"${d}name\" 2>/dev/null); "
        "case \"$n\" in amd_energy|zenpower) "
        "for f in \"${d}\"power*_input; do [ -e \"$f\" ] || continue; "
        "printf '%s|%s|%s\\n' \"$n\" \"${f##*/}\" \"$(RD cat \"$f\" 2>/dev/null)\"; "
        "done;; esac; done 2>/dev/null",
        "sleep 1",
        "echo '### PROC_STAT2'",
        "head -n 8 /proc/stat 2>/dev/null",
        "echo '### POWER2'",
        "for f in /sys/class/powercap/*/energy_uj; do [ -r \"$f\" ] && "
        "printf '%s|%s|%s\\n' \"$f\" \"$(cat \"$f\" 2>/dev/null)\" "
        "\"$(cat \"${f%energy_uj}max_energy_range_uj\" 2>/dev/null)\"; done 2>/dev/null",
    ]

    for probe in probes.get("logs") or []:
        path = str(probe.get("path") or "")
        if not CPU_PROBE_PATH_RE.match(path):
            continue
        lines += [
            f"echo '### LOG {path}'",
            f"stat -c %Y {path} 2>/dev/null",
            f"RD tail -n 80 {path} 2>/dev/null",
        ]

    # Log deduced from the process's own stdout/stderr redirection, including
    # the one a systemd unit sets (``StandardOutput=append:…``): the symlink
    # /proc/<pid>/fd/1 is the redirection, without any path hard-coded.
    pids = [
        int(probe["pid"]) for probe in (probes.get("fds") or [])
        if isinstance(probe.get("pid"), int) and probe["pid"] > 0
    ]
    if pids:
        targets = " ".join(str(pid) for pid in pids)
        lines += [
            # 2026.11.003-c8 : `readlink` sur /proc/<pid>/fd exige les droits du
            # propriétaire (mineur lancé par root) → RD (direct puis sudo -n).
            # Un mineur dont la sortie est un socket/pty (screen, unité systemd)
            # n'a pas de fichier de log : journald le porte, lu par _PID.
            f"for p in {targets}; do "
            "f=$(RD readlink -f /proc/$p/fd/1 2>/dev/null); "
            "g=$(RD readlink -f /proc/$p/fd/2 2>/dev/null); "
            "k=0; for c in \"$f\" \"$g\"; do "
            "case \"$c\" in "
            "/var/log/*|/var/lib/*|/root/*|/home/*|/opt/*|/srv/*|/tmp/*) "
            # 2026.11.004-c3 : un « \" » échappé dans la chaîne Python donnait
            # un mot entouré de guillemets littéraux → le `case` ne matchait
            # jamais et la sonde retombait toujours sur journald.
            "{ [ -e \"$c\" ] || RD test -e \"$c\"; } && k=1 && "
            "echo \"### LOGI $p $c\" && "
            "RD stat -c %Y \"$c\" 2>/dev/null && "
            "RD tail -n 80 \"$c\" 2>/dev/null;; esac; done; "
            "[ $k = 0 ] && { echo \"### JLOG $p\"; "
            "RD journalctl _PID=$p -n 80 --no-pager 2>/dev/null; }; "
            "done 2>/dev/null",
        ]

    for probe in probes.get("apis") or []:
        try:
            port = int(probe.get("port"))
        except (TypeError, ValueError):
            continue
        if not 1 <= port <= 65535:
            continue
        lines += [
            f"echo '### API {port}'",
            f"curl -s -m 4 http://127.0.0.1:{port}/summary 2>/dev/null || "
            f"curl -s -m 4 http://127.0.0.1:{port}/ 2>/dev/null",
        ]

    for probe in probes.get("nodes") or []:
        key = str(probe.get("key") or "")
        if not CPU_PROBE_BIN_RE.match(key):
            continue
        cli = str(probe.get("cli") or "")
        token = str(probe.get("token") or "")
        datadir = str(probe.get("datadir") or "")
        pid = probe.get("pid")
        cli = cli if CPU_PROBE_PATH_RE.match(cli) else ""
        token = token if CPU_PROBE_REL_RE.match(token) else ""
        datadir = datadir if CPU_PROBE_REL_RE.match(datadir) else ""
        directory = f"/proc/{int(pid)}/cwd" if isinstance(pid, int) and pid > 0 else ""
        # 2026.11.003-c8 : le client est souvent lancé en relatif
        # (« ./bigcoin-cli ») depuis le dossier du script.  Le dossier de
        # travail vient de /proc/<pid>/cwd (RD : le démon peut être root), le
        # datadir relatif s'y résout aussi.  Getters seulement.
        lines += [
            f"echo '### NODE {key}'",
            "P=" + (cli or ""),
            "D=" + datadir,
        ]
        if directory:
            lines.append(f"C=$(RD readlink -f {directory} 2>/dev/null)")
            if token:
                lines.append(f"[ -n \"$P\" ] || P=\"$C/{token}\"")
            lines.append(f"[ -n \"$P\" ] || P=\"$C/{key}-cli\"")
            lines.append("[ \"${D#/}\" != \"$D\" ] || D=\"$C/$D\"")
        lines.append(f"[ -n \"$P\" ] || P=$(command -v {key}-cli 2>/dev/null)")
        datadir_arg = ' -datadir="$D"' if datadir else ""
        lines += [
            f"[ -n \"$P\" ] && RD \"$P\"{datadir_arg} getmininginfo",
            f"echo '### CHAIN {key}'",
            f"[ -n \"$P\" ] && RD \"$P\"{datadir_arg} getblockchaininfo",
            f"echo '### NETPS {key}'",
            f"[ -n \"$P\" ] && RD \"$P\"{datadir_arg} getnetworkhashps",
        ]
        if extra == "listtransactions":
            # Même binaire, même datadir que la sonde : seule la méthode
            # change. Lecture seule, nombre de lignes borné, aucune écriture.
            try:
                count = int(tx_count)
            except (TypeError, ValueError):
                count = 200
            if not 1 <= count <= 500:
                count = 200
            lines += [
                f"echo '### SOLO {key}'",
                f"[ -n \"$P\" ] && RD \"$P\"{datadir_arg} listtransactions '*' {count} 0",
            ]
        # (b) redirection du lanceur du script solo : « ~/… » est développé
        # avec le home du compte du processus (getent passwd).  Cette voie ne
        # dépend pas de /proc/<pid>/fd, réservé au propriétaire et à root.
        redirect = str(probe.get("redirect") or "")
        if CPU_PROBE_LOG_RE.match(redirect):
            user = str(probe.get("redirect_user") or "")
            if CPU_PROBE_USER_RE.match(user):
                lines.append(
                    f"RH=$(RD getent passwd {user} 2>/dev/null | cut -d: -f6)"
                )
            else:
                lines.append('RH="$HOME"')
            lines += [
                f"RL='{redirect}'",
                'case "$RL" in "~/"*) RL="$RH/${RL#\\~/}";; esac',
                f'echo "### LOGS {key} $RL"',
                'RD stat -c %Y "$RL" 2>/dev/null',
                'RD tail -n 80 "$RL" 2>/dev/null',
            ]
        # 2026.11.004-c4 : le script solo déclare son propre journal.  Son
        # ``/proc/<pid>/fd/255`` est le fichier de script ouvert par bash : on y
        # lit les chemins ``*.log`` qu'il redirige, on résout les relatifs sur
        # son cwd et on garde le plus récent.  Aucun nom de log n'est deviné.
        solo = probe.get("solo_pids") or {}
        script_pids = [
            pid for pid in (solo.get("script") or []) + (solo.get("parent") or [])
            if isinstance(pid, int) and pid > 0
        ]
        if script_pids and not probe.get("redirect"):
            lines.append("SF=''")
            lines.append("for sp in " + " ".join(str(pid) for pid in script_pids) + "; do")
            lines.append("  SD=$(RD readlink -f /proc/$sp/cwd 2>/dev/null)")
            lines.append(
                "  for f in $(RD grep -hoE '[A-Za-z0-9_./-]+[.]log'"
                " /proc/$sp/fd/255 2>/dev/null | sort -u); do"
            )
            lines.append('    case "$f" in /*) ;; *) f="$SD/$f";; esac')
            lines.append('    [ -n "$(RD stat -c %Y "$f" 2>/dev/null)" ] && SF="$f"')
            lines.append("  done")
            lines.append("done")
            lines.append(
                f'[ -n "$SF" ] && {{ echo "### LOGI {script_pids[0]} $SF"; '
                'RD stat -c %Y "$SF" 2>/dev/null; RD tail -n 80 "$SF" 2>/dev/null; }'
            )

        log_path = str(probe.get("log") or "")
        if CPU_PROBE_PATH_RE.match(log_path):
            lines += [
                f"echo '### LOGS {key} {log_path}'",
                f"stat -c %Y {log_path} 2>/dev/null",
                f"RD tail -n 80 {log_path} 2>/dev/null",
            ]

    lines.append("exit 0")
    return "\n".join(lines) + "\n"
