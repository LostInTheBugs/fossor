"""Affichage de la page Machines : ASIC sans préparation, résumé = /api/health/power."""

from __future__ import annotations

from pathlib import Path

from app.psu import compute_power

HTML = (Path(__file__).resolve().parents[1] / "static" / "machines.html").read_text(encoding="utf-8")


def _litteral_gabarit(texte: str, debut: int) -> str:
    """Contenu du littéral `...` qui commence à ``debut`` (gère les ${...} imbriqués)."""
    assert texte[debut] == "`", texte[debut : debut + 20]
    i, profondeur = debut + 1, 0
    while i < len(texte):
        c = texte[i]
        if c == "\\":
            i += 2
            continue
        if c == "`" and profondeur == 0:
            return texte[debut + 1 : i]
        if texte.startswith("${", i):
            profondeur += 1
            i += 2
            continue
        if c == "}" and profondeur:
            profondeur -= 1
        i += 1
    raise AssertionError("littéral gabarit non terminé")


def _branche_asic() -> str:
    """Branche vraie du ternaire qui rend les boutons d'une ligne ASIC.

    Ancrage stable : le marqueur ``machine_kind==='asic'?`` puis le littéral
    gabarit qui le suit — jamais une sous-chaîne du HTML recopiée à la main.
    """
    ancre = "${m.machine_kind==='asic'?`"
    position = -1
    while True:
        position = HTML.find(ancre, position + 1)
        assert position >= 0, "branche ASIC introuvable"
        branche = _litteral_gabarit(HTML, position + len(ancre) - 1)
        if "Watchdog" in branche:
            return branche


def test_asic_sans_preparation_ni_mineur_ni_benchmark():
    """Un ASIC garde Watchdog, Pilotage, Modifier et Supprimer — rien d'autre."""
    branche = _branche_asic()
    assert "Watchdog" in branche
    for interdit in (
        "detectMachine",
        "openMiner",
        "benchmark",
        "retryProvision",
        "Réessayer la préparation",
        "Détecter le matériel",
        "Préparation requise",
    ):
        assert interdit not in branche
    # Pilotage (simChip) et suppression restent dans la ligne Machines.
    assert "simChip(m)" in HTML
    assert "deleteMachine(${m.id}" in HTML
    # La fiche d'un ASIC ne contient que le journal du watchdog, rendu avant
    # tout bloc de préparation (provision_pending).
    asic_row = "if(m.machine_kind==='asic'){\n    return `<tr class=\"detail\">"
    assert asic_row in HTML
    assert HTML.index(asic_row) < HTML.index("if(pending){")


def _dell(psu_gpu1: int) -> dict:
    psus = [
        {"id": 5, "name": "PSU 1", "rated_w": 250, "certification": "none", "is_default": True},
        {"id": 6, "name": "PSU 2", "rated_w": 1000, "certification": "gold", "is_default": False},
    ]
    composants = [
        {"kind": "motherboard", "label": "Carte mère", "watts": 30, "quantity": 1, "psu_id": None},
        {"kind": "fan", "label": "Ventilateurs", "watts": 2, "quantity": 2, "psu_id": None},
    ]
    devices = [
        {"kind": "cpu", "label": "CPU", "model": "i7-9700", "power_w": None, "psu_id": None},
        {"kind": "gpu", "label": "GPU 0", "model": "NVIDIA GeForce RTX 3060", "power_w": 169.82, "psu_id": 6},
        {"kind": "gpu", "label": "GPU 1", "model": "NVIDIA GeForce RTX 5060 Ti", "power_w": 163.27, "psu_id": psu_gpu1},
    ]
    return compute_power(psus, composants, devices, machine_power_w=65)


def test_resume_puissance_lit_les_champs_de_health_power():
    """Le résumé affiche wall_power_w / worst_load_pct de /api/health/power.

    Cause de l'écart constaté : l'ancien résumé lisait LIVE[m.uuid].wall_power_w
    et LIVE[m.uuid].worst_psu_load_pct, remplis par /api/metrics/live avec
    exactement les mêmes champs de compute_power (metrics.py). La 5060 Ti de la
    Dell était encore affectée à la PSU 1 de 250 W (défaut, aucune
    certification) : 262,3 W DC / 250 W = 104,9 %, et 262,3/0,78 + 169,8/0,90 =
    525,0 W. Une fois la carte sur la PSU 2 : 491,3 W et 39,6 % (99,0/250).
    """
    avant = _dell(psu_gpu1=5)
    assert (avant["total_wall_w"], avant["worst_load_pct"]) == (525.0, 104.9)
    assert avant["psus"][0]["load_dc_w"] == 262.3

    actuel = _dell(psu_gpu1=6)
    assert (actuel["total_wall_w"], actuel["worst_load_pct"]) == (491.3, 39.6)
    assert [(p["load_dc_w"], p["load_pct"]) for p in actuel["psus"]] == [(99.0, 39.6), (333.1, 33.3)]

    # Une seule source côté page : les champs de GET /api/health/power.
    assert "api('/api/health/power')" in HTML
    assert "HPOWER[m.uuid].wall_power_w" in HTML
    assert "HPOWER[m.uuid].worst_load_pct" in HTML
    assert "LIVE[m.uuid].wall_power_w" not in HTML
    assert "LIVE[m.uuid].worst_psu_load_pct" not in HTML
