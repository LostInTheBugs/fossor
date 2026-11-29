"""Adoption : une étape ne peut pas être « done » sans sa preuve.

Cas réel 2026.11.044 (adoption KSH du 29/11 22:05 UTC) : la réponse listait
``done=[wallet, neutralize, stop, unit, verify]`` avec des sorties vides alors
que l'ancien korshd (pid 4063) tournait encore et que la ligne
``korsh-cron.sh`` de ``/hive/etc/crontab.root`` restait active.

Chaque étape critique porte désormais une preuve relue après coup :
neutralize relit le fichier, stop constate la disparition du pid, unit attend
``is-active``, verify (différée) exige l'unité active et le processus sous son
cgroup.  Un dry-run ne déclare rien fait.

Faux hôte, adresse fictive.
"""

from __future__ import annotations

import pytest

from app import adoption as A

WALLET = "demoWAM00000000000000000000000000000042"
UNIT = "fossor-miner-wam-miner-adopt.service"
CRON_LINE = "@reboot sleep 45 && /root/wam/wam-start.sh >> /root/wam/watch.log 2>&1"


def item() -> dict:
    unit = {
        "name": UNIT,
        "path": "/etc/systemd/system/" + UNIT,
        "content": "[Unit]\nDescription=demo\n[Service]\nType=simple\nExecStart=/opt/fossor/miners/custom/0.0.0/wam-miner\n",
        "exec_start": "/opt/fossor/miners/custom/0.0.0/wam-miner -o stratum+tcp://pool.example:3333 -u " + WALLET,
    }
    return {
        "adoptable": True,
        "solo": False,
        "pid": 699,
        "process": {
            "name": "wam-miner",
            "binary": "/root/wam/wam-miner",
            "cwd": "/root/wam",
        },
        "profile": {
            "name": "wam-miner adopté",
            "software": "custom",
            "version": "0.0.0",
            "pool": "stratum+tcp://pool.example:3333",
            "coin": "WAM",
        },
        "account": "root",
        "os_kind": "hiveos",
        "datadir": "/root/wam",
        "launcher": {
            "mode": "cron @reboot",
            "account": "root",
            "detail": CRON_LINE,
            "cron_file": "/hive/etc/crontab.root",
            "cron_line": CRON_LINE,
            "screens": [],
            "verified": True,
            "script": "",
        },
        "_unit": unit,
        "unit": unit,
        "existing_unit": {},
        "_original_argv": [
            "/root/wam/wam-miner", "-o", "stratum+tcp://pool.example:3333",
            "-u", WALLET, "-t", "2",
        ],
    }


def make_runner(*, fail_proof: str = ""):
    calls: list[str] = []

    async def run(command: str):
        calls.append(command)
        if fail_proof == "neutralize" and command.startswith("c=$(sudo -n cat"):
            return 1, "", "NEUTRALIZE_FAILED_CRON c=0 a=1"
        if fail_proof == "stop" and command.startswith("if kill -0 699"):
            return 1, "STOP_FAILED pid 699 encore vivant", ""
        if fail_proof == "unit" and command.startswith("for i in $(seq 1 20)"):
            return 1, "UNIT_INACTIVE " + UNIT, ""
        return 0, "OK\n", ""

    return run, calls


def verify_step(result: dict) -> dict:
    return next(s for s in A.steps_for(item()) if s["key"] == "verify")


def test_neutralize_sans_preuve_echoue_et_arrete_l_adoption():
    runner, calls = make_runner(fail_proof="neutralize")
    result = __import__("asyncio").run(A.apply(runner, item(), dry_run=False))
    assert result["status"] == "failed"
    assert result["failed_step"] == "neutralize"
    assert "NEUTRALIZE_FAILED_CRON" in result["detail"]
    assert "neutralize" not in result["done"]
    assert "stop" not in result["done"]
    assert result["done"] == ["binary"]  # seule l'étape prouvée avant l'échec
    assert result["rollback"]["played"] == []
    assert "relaunch" in result["rollback_proposed"]
    # La preuve a bien été exécutée : le fichier est relu après modification.
    assert any(call.startswith("c=$(sudo -n cat /hive/etc/crontab.root") for call in calls)


def test_stop_sans_pid_disparu_echoue():
    runner, _ = make_runner(fail_proof="stop")
    result = __import__("asyncio").run(A.apply(runner, item(), dry_run=False))
    assert result["status"] == "failed"
    assert result["failed_step"] == "stop"
    assert "STOP_FAILED pid 699" in result["detail"]
    assert "stop" not in result["done"]
    assert result["rollback"]["played"] == []


def test_unite_inactive_echoue_apres_le_delai():
    runner, _ = make_runner(fail_proof="unit")
    result = __import__("asyncio").run(A.apply(runner, item(), dry_run=False))
    assert result["status"] == "failed"
    assert result["failed_step"] == "unit"
    assert "UNIT_INACTIVE" in result["detail"]
    # L'ancien processus a bien été arrêté : le retour arrière est joué.
    assert result["rollback"]["ok"] is True
    assert "relaunch" in result["rollback"]["played"]


def test_dry_run_ne_declare_rien_fait_et_verify_reste_du():
    runner, _ = make_runner()
    result = __import__("asyncio").run(A.apply(runner, item(), dry_run=True))
    assert result["ok"] is True
    assert result["done"] == []
    assert result["proofs"] == {}
    assert "unit" in result["planned"]
    assert result["pending"] == ["verify"]
    deferred = result["deferred"][0]
    assert deferred["after_minutes"] == A.VERIFY_MINUTES
    assert "systemctl is-active" in deferred["command"]
    assert "MainPID" in deferred["command"]
    assert "/proc/$p/cgroup" in deferred["command"]


def test_verify_exige_unite_active_et_processus_sous_cgroup():
    step = verify_step({})
    assert "systemctl is-active" in step["command"]
    assert "MainPID" in step["command"]
    assert "/proc/$p/cgroup" in step["command"]
    runner, _ = make_runner()
    ok = __import__("asyncio").run(A.verify(runner, item()))
    assert ok["ok"] is True and ok["status"] == "ok"
