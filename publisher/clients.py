"""MCP clients: tokens of the agent (ТЗ 10.1).  The database keeps the SHA-256 of a token, never the token.

A client is tied to a service user of SKU.  The service user is created **inactive** with a password hash that no
password can match, so it cannot sign in to the panel; role ``VIEWER`` is the lowest the panel has.  (The ТЗ names the
role ``PUBLISHER_AGENT``; a new role would change the engine's ``app_users`` rule and its fingerprint for no gain: see
ADR-028 addendum, E1.)
"""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Callable, Sequence

from .permissions import AGENT_SCOPES

TOKEN_PREFIX = "stbmcp_"
NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,55}$")
UNUSABLE_PASSWORD_HASH = "scrypt$disabled$service-user"


class ClientError(ValueError):
    pass


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def check_scopes(scopes: Sequence[str]) -> list[str]:
    cleaned = sorted(set(scopes))
    if not cleaned or any(scope not in AGENT_SCOPES for scope in cleaned):
        raise ClientError(f"права клиента — только из {', '.join(AGENT_SCOPES)}")
    return cleaned


class ClientStore:
    """Writes to ``app_users`` and ``publisher.mcp_clients``: used by the panel and by ``python -m publisher.clients``."""

    def __init__(self, config, *, connection_factory: Callable | None = None):
        self.config = config
        self.connection_factory = connection_factory

    def _connect(self):
        import psycopg
        from universal_supplier.partner_pilot import connect_postgres
        return (self.connection_factory or connect_postgres)(self.config, autocommit=True, row_factory=psycopg.rows.dict_row)

    def list(self) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT id, name, scopes, enabled, last_used_at, created_at FROM publisher.mcp_clients ORDER BY id")
            return list(q.fetchall())

    def issue(self, name: str, scopes: Sequence[str] = ("read",)) -> tuple[int, str]:
        """Create the service user and the client.  Returns ``(client_id, token)``; the token is shown once."""
        if not NAME_RE.match(name or ""):
            raise ClientError("имя клиента: латиница, цифры, _ . -, до 56 знаков, начинается с буквы")
        scopes = check_scopes(scopes)
        token = new_token()
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT 1 FROM publisher.mcp_clients WHERE name = %s", (name,))
            if q.fetchone():
                raise ClientError("клиент с таким именем уже есть")
            q.execute("INSERT INTO app_users (username, display_name, password_hash, role, is_active) "
                      "VALUES (%s, %s, %s, 'VIEWER', false) RETURNING id",
                      (f"mcp-{name}", f"MCP: {name}", UNUSABLE_PASSWORD_HASH))
            user_id = q.fetchone()["id"]
            q.execute("INSERT INTO publisher.mcp_clients (name, token_hash, scopes, user_id) VALUES (%s, %s, %s, %s) RETURNING id",
                      (name, hash_token(token), scopes, user_id))
            return q.fetchone()["id"], token

    def set_enabled(self, client_id: int, enabled: bool) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE publisher.mcp_clients SET enabled = %s WHERE id = %s", (enabled, client_id))

    def touch(self, client_id: int) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE publisher.mcp_clients SET last_used_at = now() WHERE id = %s", (client_id,))


def main(argv: Sequence[str] | None = None) -> int:       # pragma: no cover - thin command line
    import argparse
    from universal_supplier.postgres import PostgresConfig
    parser = argparse.ArgumentParser(description="Клиенты MCP публикатора")
    sub = parser.add_subparsers(dest="command", required=True)
    issue = sub.add_parser("issue"); issue.add_argument("name"); issue.add_argument("--scopes", default="read")
    sub.add_parser("list")
    off = sub.add_parser("disable"); off.add_argument("client_id", type=int)
    args = parser.parse_args(argv)
    store = ClientStore(PostgresConfig.from_env())
    if args.command == "issue":
        client_id, token = store.issue(args.name, args.scopes.split(","))
        print(f"client_id={client_id}\nТокен показан один раз. Сохраните его в менеджере паролей:\n{token}")
    elif args.command == "list":
        for row in store.list():
            print(row["id"], row["name"], ",".join(row["scopes"]), "on" if row["enabled"] else "off", row["last_used_at"])
    else:
        store.set_enabled(args.client_id, False)
    return 0


if __name__ == "__main__":     # pragma: no cover
    raise SystemExit(main())
