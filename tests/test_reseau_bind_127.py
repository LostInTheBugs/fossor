"""RÉSEAU — FOSSOR_BIND par défaut sur la boucle locale, LAN documenté."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_compose_default_bind_est_127_0_0_1():
    text = (ROOT / "docker-compose.yml").read_text()
    assert '"${FOSSOR_BIND:-127.0.0.1}:${FOSSOR_PORT:-8008}:8008"' in text
    assert "${FOSSOR_BIND:-0.0.0.0}" not in text


def test_env_example_documente_le_lan():
    text = (ROOT / ".env.example").read_text()
    assert "FOSSOR_BIND" in text
    assert "127.0.0.1" in text
    assert "0.0.0.0" in text
    assert "LAN" in text


def test_readme_documente_le_defaut_et_l_exposition_lan():
    text = (ROOT / "README.md").read_text()
    assert "| `FOSSOR_BIND` |" in text
    row = next(line for line in text.splitlines() if line.startswith("| `FOSSOR_BIND` |"))
    assert row.rstrip().endswith("| `127.0.0.1` |")
    assert "Accès depuis le LAN" in text
    lan = text.split("Accès depuis le LAN", 1)[1]
    assert "FOSSOR_BIND=0.0.0.0" in lan
    assert "IP précise" in lan


def test_changelog_signale_le_changement_de_comportement():
    # La section de la release qui a introduit le changement (2026.12.001),
    # pas la première section : elle doit rester vraie après les suivantes.
    text = (ROOT / "CHANGELOG.md").read_text()
    sections = text.split("\n## ")[1:]
    release = next(section for section in sections if section.startswith("2026.12.001"))
    assert "changement de comportement" in release.lower()
    assert "FOSSOR_BIND" in release
