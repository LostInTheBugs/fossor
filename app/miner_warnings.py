"""Avertissements de minage : token par défaut sans profil utilisable.

Un device peut porter un token par défaut (``devices.default_token_id``) alors
qu'aucun profil de mineur activé n'est installé pour ce coin sur sa machine.
Le collecteur ne peut alors rien lancer : l'écran doit le dire au lieu de
laisser le device silencieusement inactif.
"""

from __future__ import annotations

from typing import Any


def default_token_warnings(db: Any, machine_ids: list[int] | None = None) -> dict[int, list[dict[str, Any]]]:
    """Avertissements par machine : devices à token sans profil utilisable.

    « Utilisable » = profil activé dont le coin correspond au token **et**
    installation enregistrée pour cette machine (``profile_installations``).
    Un ``default_token_id`` qui désigne encore un profil (ancien rattachement)
    est accepté si ce profil est installé sur la machine.
    """
    from app.models import Coin, Device, MinerProfile, ProfileInstallation

    coins = {
        int(coin.id): str(coin.ticker or "").upper()
        for coin in db.query(Coin).all()
        if coin.id is not None
    }
    profiles = {
        int(profile.id): profile
        for profile in db.query(MinerProfile).filter(MinerProfile.enabled == True).all()  # noqa: E712
    }
    installed_ids: dict[int, set[int]] = {}
    usable_coins: dict[int, set[str]] = {}
    for row in db.query(ProfileInstallation).all():
        profile = profiles.get(int(row.profile_id))
        if profile is None:
            continue
        machine_id = int(row.machine_id)
        installed_ids.setdefault(machine_id, set()).add(int(profile.id))
        usable_coins.setdefault(machine_id, set()).add(str(profile.coin or "").upper())

    query = db.query(Device).filter(
        Device.present.is_(True),  # noqa: E712
        Device.default_token_id.isnot(None),
    )
    if machine_ids is not None:
        if not machine_ids:
            return {}
        query = query.filter(Device.machine_id.in_(machine_ids))

    warnings: dict[int, list[dict[str, Any]]] = {}
    for device in query.all():
        token_id = int(device.default_token_id)
        ticker = coins.get(token_id)
        if ticker is None:
            # Ancien rattachement : l'id peut désigner directement un profil.
            profile = profiles.get(token_id)
            if profile is not None and token_id in installed_ids.get(int(device.machine_id), set()):
                continue
            ticker = str(profile.coin or "").upper() if profile is not None else ""
        elif ticker in usable_coins.get(int(device.machine_id), set()):
            continue
        label = "token par défaut sans profil de mineur" + (f" ({ticker})" if ticker else "")
        warnings.setdefault(int(device.machine_id), []).append(
            {
                "device_uuid": device.uuid,
                "device_model": device.model or "",
                "kind": device.kind,
                "token_id": token_id,
                "ticker": ticker,
                "message": label,
            }
        )
    return warnings


def summary(items: list[dict[str, Any]]) -> str:
    """Message court et lisible pour une machine (écran Machines, santé)."""
    messages = []
    for item in items:
        message = str(item.get("message") or "")
        if message and message not in messages:
            messages.append(message)
    return " · ".join(messages)
