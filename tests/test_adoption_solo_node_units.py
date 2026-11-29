"""Nœud solo : démon supervisé sans « -daemon » et boucle de minage à part.

korshd est lancé par korsh-cron.sh en ``-daemon`` (le processus se détache), et
le minage tourne dans un screen qui appelle korsh-miner.sh.  Adopter le seul
nœud donnerait un nœud qui ne mine pas.  Le plan doit produire deux unités :
le démon en Type=simple sans ``-daemon``, et le script de minage lié au nœud
par After= / BindsTo=.

Aucune machine réelle : adresse fictive, données écrites à la main.
"""

from __future__ import annotations

import json

from app import adoption as A

ADDRESS = "SfossorTestAddressAAAAAAAAAAAAAAAA"  # fictive, préfixe S comme KSH
NODE = "fossor-miner-korsh-adopt.service"
MINE = "fossor-miner-korsh-adopt-mine.service"

KORSH_CRON = (
    "#!/bin/bash\n"
    "CLI=\"/root/korsh/bin/korsh-cli -datadir=/root/korsh/data\"\n"
    "[ -f /root/korsh/campaign-stop ] && exit 0\n"
    "if ! pgrep -f \"korsh[d] -datadir=/root/korsh/data\" >/dev/null; then\n"
    "  /root/korsh/bin/korshd -datadir=/root/korsh/data -daemon\n"
    "  sleep 15\n"
    "fi\n"
    "screen -dmS korsh-miner /root/korsh/korsh-miner.sh\n"
    "# --- /root/korsh/korsh-miner.sh (chaîne de lancement, lu par Fossor) ---\n"
    "#!/bin/bash\n"
    "CLI=\"/root/korsh/bin/korsh-cli -datadir=/root/korsh/data\"\n"
    "while :; do\n"
    f"  OUT=$(timeout 180 korsh-cli -datadir=/root/korsh/data generatetoaddress 1 {ADDRESS} 200000 2>&1)\n"
    "  sleep 2\n"
    "done\n"
)

MINER = {
    "name": "korshd", "kind": "solo", "pid": 4063, "user": "root", "coin": "KORSH",
    "binary": "/root/korsh/bin/korshd", "datadir": "/root/korsh/data",
    "cli": "/root/korsh/bin/korsh-cli",
}
LAUNCHER = {
    "mode": "cron", "account": "root", "detail": "*/5 * * * * /root/korsh/korsh-cron.sh",
    "verified": True, "reason": "autostart HiveOS", "script": "/root/korsh/korsh-cron.sh",
    "cron_file": "/hive/etc/crontab.root", "cron_line": "*/5 * * * * /root/korsh/korsh-cron.sh",
    "screens": ["korsh-miner"],
}


def item() -> dict:
    return A.build_item(
        MINER,
        raw_args="/root/korsh/bin/korshd -datadir=/root/korsh/data -daemon",
        host={}, account="root", launcher=LAUNCHER, os_kind="hiveos",
        proc={"pid": "4063", "exe": "/root/korsh/bin/korshd", "cwd": "/root/korsh", "unit": ""},
        units=[], wallet={"present": True, "size": 2048},
        cli_ok={"/root/korsh/bin/korsh-cli": True}, scripts={"/root/korsh/korsh-cron.sh": KORSH_CRON},
    )


def test_noeud_adoptable_et_deux_unites():
    plan_item = item()
    assert plan_item["adoptable"] is True, plan_item["blocked_reason"]
    assert plan_item["_unit"]["name"] == NODE
    assert plan_item["_mine_unit"]["name"] == MINE
    assert plan_item["mine_unit"]["name"] == MINE


def test_noeud_sans_daemon_en_type_simple():
    content = item()["_unit"]["content"]
    assert "Type=simple" in content
    # « -daemon » seul est retiré, mais le premier plan est forcé : la conf du
    # nœud (korsh.conf, daemon=1) ne doit jamais détacher le processus.
    assert "-daemon=0" in content
    assert " -daemon\n" not in content and " --daemon\n" not in content
    assert "ExecStart=/root/korsh/bin/korshd -datadir=/root/korsh/data -daemon=0" in content


def test_noeud_force_le_premier_plan_malgre_daemon_dans_la_conf():
    """Cas réel 2026.11.044 : korsh.conf contient daemon=1.

    L'unité doit porter ``-daemon=0`` pour que la valeur de la conf soit
    écrasée ; sans ce drapeau le démon se détache, systemd voit un exit 0 et
    tue le processus (l'ancien korshd restait seul, pid 4063).
    """
    content = item()["_unit"]["content"]
    assert content.count("-daemon=0") == 1
    assert "Type=simple" in content


def test_unite_de_minage_depend_du_noeud_et_reprend_le_script():
    content = item()["_mine_unit"]["content"]
    assert "Type=simple" in content
    assert "After=" + NODE in content
    assert "BindsTo=" + NODE in content
    assert "ExecStart=/bin/sh /root/korsh/korsh-miner.sh" in content
    assert "-daemon" not in content
    assert ADDRESS not in content


def test_adresse_masquee_dans_ce_que_montre_le_plan():
    plan_item = item()
    shown = {
        "unit": plan_item["unit"],
        "mine_unit": plan_item["mine_unit"],
        "mining_command_masked": plan_item["mining_command_masked"],
        "address_masked": plan_item["address_masked"],
    }
    payload = json.dumps(shown, ensure_ascii=False)
    assert ADDRESS not in payload
    assert "generatetoaddress" in plan_item["mining_command_masked"].lower()
    assert plan_item["workers"] == 1


def test_arret_du_screen_et_de_l_autostart_puis_retour_arriere():
    plan_item = item()
    neutralize = next(s for s in A.steps_for(plan_item) if s["key"] == "neutralize")
    assert "screen -S korsh-miner -X quit" in neutralize["command"]
    assert "sed -i" in neutralize["command"] and "/hive/etc/crontab.root" in neutralize["command"]
    unit_step = next(s for s in A.steps_for(plan_item) if s["key"] == "unit")
    assert MINE in unit_step["command"] and NODE in unit_step["command"]
    rollback = A.rollback_for(plan_item)
    assert any("systemctl disable --now" in s["command"] and MINE in s["command"] for s in rollback)
    assert any("-daemon" in s["command"] for s in rollback if s["key"] == "relaunch")
