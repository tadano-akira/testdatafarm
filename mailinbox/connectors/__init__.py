"""コネクターの登録簿。新しいコネクターはここに追加する。"""

from __future__ import annotations

from .base import Connector, StepResult
from .email_form import EmailFormConnector
from .profile_form import ProfileFormConnector

REGISTRY: dict[str, type[Connector]] = {c.key: c for c in (EmailFormConnector, ProfileFormConnector)}


def choices() -> list[tuple[str, str]]:
    return [(key, cls.label) for key, cls in REGISTRY.items()]


def get_connector(key: str, config: dict) -> Connector:
    try:
        return REGISTRY[key](config)
    except KeyError as exc:
        raise ValueError(f"未知のコネクターです: {key}") from exc


__all__ = ["Connector", "StepResult", "REGISTRY", "choices", "get_connector"]
