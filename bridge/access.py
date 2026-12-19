"""Opt-in per-client HTTP access. Grants are checked before touching storage."""

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from .store import BridgeError, _IDENT_RE, resolve_agent_id


@dataclass(frozen=True)
class Client:
    token: str = field(repr=False)
    grants: dict[str, frozenset[str]]

    def allows(self, action: str, *addresses: str) -> bool:
        allowed = self.grants.get(action, ())
        return bool(addresses) and all(resolve_agent_id(addr) in allowed for addr in addresses)


def load_clients(path: Path) -> tuple[Client, ...]:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict) or not data:
            raise ValueError
        clients = []
        for name, record in data.items():
            if not _IDENT_RE.fullmatch(name) or not isinstance(record, dict) or set(record) != {"token", "grants"}:
                raise ValueError
            token, grants = record["token"], record["grants"]
            if not isinstance(token, str) or not token.isascii() or not token.isprintable() or not token or " " in token:
                raise ValueError
            if any(client.token == token for client in clients) or not isinstance(grants, dict):
                raise ValueError
            clean = {}
            for action, addresses in grants.items():
                if action == "monitor" and addresses == ["*"]:
                    clean[action] = frozenset({"*"})
                    continue
                if action not in {"read", "send", "deliver", "wake", "register"} or not isinstance(addresses, list):
                    raise ValueError
                if not all(isinstance(a, str) and _IDENT_RE.fullmatch(a) for a in addresses):
                    raise ValueError
                clean[action] = frozenset(resolve_agent_id(a) for a in addresses)
            clients.append(Client(token, clean))
        return tuple(clients)
    except (OSError, ValueError):
        raise BridgeError("invalid Bridge client policy") from None


def allow_post(client: Client, route: str, data: dict[str, Any]) -> bool:
    def allowed(action, key):
        value = data.get(key)
        return isinstance(value, str) and client.allows(action, value)

    if route == "/v1/messages/send":
        return allowed("send", "sender")
    if route == "/v1/messages/cancel":
        bulk = data.get("sender") and not data.get("message_id")
        return allowed("send", "sender" if bulk else "actor")
    if route in ("/v1/messages/offer", "/v1/messages/ack"):
        return allowed("deliver", "recipient")
    if route in ("/v1/wakes/reserve", "/v1/wakes/finish", "/v1/wakes/observe"):
        return allowed("wake", "recipient")
    if route == "/v1/sessions/register":
        return allowed("register", "session_id")
    return False
