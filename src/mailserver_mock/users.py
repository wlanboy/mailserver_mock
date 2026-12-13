"""Lädt Test-User aus users.json für Login und simulierte Fehlerszenarien.

Fehlt die Datei, wird ein einzelner Normal-User aus MAIL_USER/MAIL_PASS
gebildet, damit bestehende Umgebungsvariablen-Konfigurationen weiterhin
funktionieren. Die Datei wird bei jedem Login neu gelesen, Änderungen
(z. B. ein aktualisierter ConfigMap-Mount) greifen ohne Neustart.
"""
import json
from typing import Any

from . import config

User = dict[str, Any]


def _fallback_users() -> list[User]:
    return [{"username": config.MAIL_USER, "password": config.MAIL_PASS, "behavior": "normal"}]


def load_users() -> list[User]:
    if not config.USERS_FILE.exists():
        return _fallback_users()
    with open(config.USERS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    return data.get("users", [])


def find_user(username: str) -> User | None:
    for user in load_users():
        if user.get("username") == username:
            return user
    return None
