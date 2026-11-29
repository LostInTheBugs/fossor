"""Affichage de la page Machines : ASIC sans préparation, résumé = /api/health/power."""

from __future__ import annotations

from pathlib import Path

from app.psu import compute_power

HTML = (Path(__file__).resolve().parents[1] / "static" / "machines.html").read_text(encoding="utf-8")


def test_asic_sans_preparation_ni_mineur_ni_benchmark():
    """Un ASIC garde Watchdog, Pilotage, Modifier et Supprimer — rien d'autre."""
    start = HTML.index("${m.machine_kind==='asic'?`<button class=\"btn sm outline\" onclick=\"document.getElementById('mtabWatchdog-")
    end = HTML.index("`}`", start)
    branch = HTML[start:end]
    for interdit in (
        "detectMachine",
        "openMiner",
        "benchmark",
        "retryProvision",
        "Réessayer la préparation",
        "Détecter le matériel",
        "Préparation requise",
    ):
        assert interdit not in branch
    assert "Watchdog" in branch
    # Pilotage (simChip) et suppression restent dans la ligne Machines.
    assert "simChip(m)" in HTML
    assert "deleteMachine(${m.id}" in HTML
    # La fiche d'un ASIC ne contient que le journal du watchdog, rendu avant
    # tout bloc de préparation (provision_pending).
    asic_row = "if(m.machine_kind==='asic'){\n    return `<tr class=\"detail\">"
    assert asic_row in HTML
    assert HTML.index(asic_row) < HTML.index("if(pending){")

