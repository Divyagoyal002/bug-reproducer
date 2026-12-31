"""Accounts, teams, sessions and run history, in Postgres or in one SQLite file.

`python -m src.store` checks the connection to the configured database and creates its tables.
"""

import atexit
import hashlib
import json
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from src.config import load_auth_settings
from src.runlog import redact

SESSION_SEC = 7 * 24 * 3600
HISTORY_LIMIT = 25
MAX_TEAM_SIZE = 50

POSTGRES_SCHEMES = ("postgres://", "postgresql://")
DATABASE_ERRORS = (sqlite3.OperationalError, psycopg.OperationalError)
_INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)
_SCHEMA_LOCK = 7_310_842  # any fixed number: stops two processes creating tables at once

# memberships.user_id stays NULL while the person has only been invited, and is unique, so a
# user is in one team at most. Times are DOUBLE PRECISION: Postgres REAL would round them.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id {id}, google_sub TEXT NOT NULL UNIQUE, email TEXT NOT NULL,
    name TEXT NOT NULL, account_type TEXT, created_at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS teams (id {id}, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memberships (
    team_id BIGINT NOT NULL REFERENCES teams ON DELETE CASCADE, email TEXT NOT NULL,
    user_id BIGINT UNIQUE REFERENCES users, role TEXT NOT NULL, invited_by TEXT,
    PRIMARY KEY (team_id, email));
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users,
    expires_at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id {id}, user_id BIGINT NOT NULL REFERENCES users,
    team_id BIGINT REFERENCES teams ON DELETE SET NULL, created_at DOUBLE PRECISION NOT NULL,
    request TEXT NOT NULL, report TEXT);
CREATE INDEX IF NOT EXISTS runs_by_user ON runs (user_id, created_at)
"""

_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()


def _statements(id_type: str) -> list[str]:
    return _SCHEMA.format(id=id_type).split(";")


def _pool(url: str) -> ConnectionPool:
    """One pool per database: a new TLS connection for every query would be slow."""
    with _pools_lock:
        if url not in _pools:
            pool = ConnectionPool(
                url,
                min_size=1,
                max_size=5,
                timeout=10,
                # Server-side prepared statements break transaction-mode connection poolers.
                kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10},
                check=ConnectionPool.check_connection,  # hosted databases drop idle connections
                open=True,
            )
            try:
                with pool.connection() as connection:
                    connection.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK,))
                    for statement in _statements("BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"):
                        connection.execute(statement)
            except BaseException:
                pool.close()
                raise
            _pools[url] = pool
        return _pools[url]


@atexit.register
def close_pools() -> None:
    with _pools_lock:
        while _pools:
            _pools.popitem()[1].close()


class _Postgres:
    """A psycopg connection that takes the same `?` placeholders as sqlite3."""

    def __init__(self, connection: psycopg.Connection) -> None:
        self.connection = connection

    def execute(self, sql: str, params: tuple = ()):
        return self.connection.execute(sql.replace("?", "%s"), params or None)


class AccountError(Exception):
    """A change the account rules do not allow. The message is shown to the user."""


class LimitReached(Exception):
    """The user has no runs left today."""


@dataclass(frozen=True)
class User:
    id: int
    email: str
    name: str
    account_type: str | None  # None until sign-up is finished, then "individual" or "team"


@dataclass(frozen=True)
class Team:
    id: int
    name: str
    role: str  # "owner" or "member"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _day_start() -> float:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _user(row) -> User:
    return User(row["id"], row["email"], row["name"], row["account_type"])


class Store:
    def __init__(self, location: str | Path) -> None:
        """`location` is a postgres:// URL or the path of a SQLite file."""
        postgres = str(location).startswith(POSTGRES_SCHEMES)
        self.url = str(location) if postgres else None
        self.path = None if postgres else Path(location).expanduser()

    @contextmanager
    def _db(self) -> Iterator["sqlite3.Connection | _Postgres"]:
        """One transaction, committed at the end or rolled back on an error."""
        if self.url:
            with _pool(self.url).connection() as connection:
                yield _Postgres(connection)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            for statement in _statements("INTEGER PRIMARY KEY"):
                db.execute(statement)
            with db:
                yield db
        finally:
            db.close()

    def check(self) -> None:
        """Connect and create the tables, or raise."""
        with self._db() as db:
            db.execute("SELECT 1")

    # ---- users and sessions ------------------------------------------------------

    def sign_in(self, google_sub: str, email: str, name: str) -> str:
        """Create or update the user and return a new session token."""
        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute(
                "INSERT INTO users (google_sub, email, name, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (google_sub) DO UPDATE SET email = excluded.email, "
                "name = excluded.name",
                (google_sub, email.lower(), name, time.time()),
            )
            user_id = db.execute(
                "SELECT id FROM users WHERE google_sub = ?", (google_sub,)
            ).fetchone()["id"]
            # A changed Google address must not leave the membership under the old one.
            db.execute(
                "UPDATE memberships SET email = ? WHERE user_id = ? AND NOT EXISTS "
                "(SELECT 1 FROM memberships AS other WHERE other.team_id = memberships.team_id "
                "AND other.email = ?)",
                (email.lower(), user_id, email.lower()),
            )
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?)",
                (_hash(token), user_id, time.time() + SESSION_SEC),
            )
        return token

    def session_user(self, token: str) -> User | None:
        with self._db() as db:
            row = db.execute(
                "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE token_hash = ? AND expires_at >= ?",
                (_hash(token), time.time()),
            ).fetchone()
        return _user(row) if row else None

    def sign_out(self, token: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))

    # ---- teams -------------------------------------------------------------------

    @staticmethod
    def _team(db, user_id: int) -> Team | None:
        row = db.execute(
            "SELECT teams.id, teams.name, role FROM memberships "
            "JOIN teams ON teams.id = team_id WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return Team(row["id"], row["name"], row["role"]) if row else None

    def team_of(self, user: User) -> Team | None:
        with self._db() as db:
            return self._team(db, user.id)

    def members(self, team_id: int) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT email, role, user_id FROM memberships WHERE team_id = ? "
                "ORDER BY role DESC, email",
                (team_id,),
            ).fetchall()
        return [
            {
                "email": row["email"],
                "role": row["role"],
                "status": "active" if row["user_id"] else "invited",
            }
            for row in rows
        ]

    def invites_for(self, user: User) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT teams.id AS team_id, teams.name AS team_name, invited_by "
                "FROM memberships JOIN teams ON teams.id = team_id "
                "WHERE email = ? AND user_id IS NULL",
                (user.email,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _require_no_team(self, db, user: User) -> None:
        if self._team(db, user.id):
            raise AccountError("Leave your current team first.")

    def set_individual(self, user: User) -> None:
        with self._db() as db:
            self._require_no_team(db, user)
            db.execute("UPDATE users SET account_type = 'individual' WHERE id = ?", (user.id,))

    @contextmanager
    def _joining(self) -> Iterator["sqlite3.Connection | _Postgres"]:
        """A transaction that puts a user in a team. Two at once must not both succeed."""
        try:
            with self._db() as db:
                yield db
        except _INTEGRITY_ERRORS as exc:
            raise AccountError("Leave your current team first.") from exc

    def create_team(self, user: User, name: str) -> None:
        with self._joining() as db:
            self._require_no_team(db, user)
            team_id = db.execute(
                "INSERT INTO teams (name) VALUES (?) RETURNING id", (name,)
            ).fetchall()[0]["id"]
            db.execute(
                "INSERT INTO memberships VALUES (?, ?, ?, 'owner', NULL)",
                (team_id, user.email, user.id),
            )
            db.execute("UPDATE users SET account_type = 'team' WHERE id = ?", (user.id,))

    def accept_invite(self, user: User, team_id: int) -> None:
        with self._joining() as db:
            self._require_no_team(db, user)
            accepted = db.execute(
                "UPDATE memberships SET user_id = ? "
                "WHERE team_id = ? AND email = ? AND user_id IS NULL",
                (user.id, team_id, user.email),
            ).rowcount
            if not accepted:
                raise AccountError("That invitation is no longer open.")
            db.execute("UPDATE users SET account_type = 'team' WHERE id = ?", (user.id,))

    def decline_invite(self, user: User, team_id: int) -> None:
        with self._db() as db:
            db.execute(
                "DELETE FROM memberships WHERE team_id = ? AND email = ? AND user_id IS NULL",
                (team_id, user.email),
            )

    def invite(self, team: Team, email: str, invited_by: str) -> None:
        with self._db() as db:
            size = db.execute(
                "SELECT COUNT(*) AS n FROM memberships WHERE team_id = ?", (team.id,)
            ).fetchone()["n"]
            if size >= MAX_TEAM_SIZE:
                raise AccountError(f"A team can have at most {MAX_TEAM_SIZE} people.")
            try:
                db.execute(
                    "INSERT INTO memberships VALUES (?, ?, NULL, 'member', ?)",
                    (team.id, email.lower(), invited_by),
                )
            except _INTEGRITY_ERRORS as exc:
                raise AccountError("That person is already in the team or invited.") from exc

    def remove_member(self, team_id: int, email: str) -> None:
        """Remove a member or withdraw an invitation. The owner cannot be removed."""
        with self._db() as db:
            row = db.execute(
                "SELECT user_id, role FROM memberships WHERE team_id = ? AND email = ?",
                (team_id, email.lower()),
            ).fetchone()
            if row is None:
                raise AccountError("No such member.")
            if row["role"] == "owner":
                raise AccountError("The owner cannot leave. Delete the team instead.")
            db.execute(
                "DELETE FROM memberships WHERE team_id = ? AND email = ?", (team_id, email.lower())
            )
            db.execute(
                "UPDATE users SET account_type = 'individual' WHERE id = ?", (row["user_id"],)
            )

    def delete_team(self, team_id: int) -> None:
        """Members become individuals, and each keeps the runs they made."""
        with self._db() as db:
            db.execute(
                "UPDATE users SET account_type = 'individual' WHERE id IN "
                "(SELECT user_id FROM memberships WHERE team_id = ?)",
                (team_id,),
            )
            db.execute("DELETE FROM teams WHERE id = ?", (team_id,))

    # ---- runs --------------------------------------------------------------------

    @staticmethod
    def _count_today(db, user_id: int) -> int:
        return db.execute(
            "SELECT COUNT(*) AS n FROM runs WHERE user_id = ? AND created_at >= ?",
            (user_id, _day_start()),
        ).fetchone()["n"]

    def runs_today(self, user: User) -> int:
        with self._db() as db:
            return self._count_today(db, user.id)

    def start_run(self, user: User, request: dict, limit: int) -> int:
        """Count a run against today's limit. Raises LimitReached."""
        with self._db() as db:
            # The count and the insert must not be split between two requests.
            if self.url:
                db.execute("SELECT id FROM users WHERE id = ? FOR UPDATE", (user.id,))
            else:
                db.execute("BEGIN IMMEDIATE")
            if self._count_today(db, user.id) >= limit:
                raise LimitReached(f"Daily limit of {limit} runs reached. It resets at 00:00 UTC.")
            team = self._team(db, user.id)
            return db.execute(
                "INSERT INTO runs (user_id, team_id, created_at, request) "
                "VALUES (?, ?, ?, ?) RETURNING id",
                (user.id, team.id if team else None, time.time(), json.dumps(request)),
            ).fetchall()[0]["id"]

    def finish_run(self, run: int, report_json: str) -> None:
        with self._db() as db:
            db.execute("UPDATE runs SET report = ? WHERE id = ?", (report_json, run))

    def history(self, user: User) -> list[dict]:
        """The team's runs, plus the user's own from outside any team. Newest first."""
        with self._db() as db:
            team = self._team(db, user.id)
            rows = db.execute(
                "SELECT runs.created_at, request, report, users.email FROM runs "
                "JOIN users ON users.id = user_id "
                "WHERE report IS NOT NULL AND (team_id = ? OR (user_id = ? AND team_id IS NULL)) "
                "ORDER BY runs.created_at DESC LIMIT ?",
                (team.id if team else None, user.id, HISTORY_LIMIT),
            ).fetchall()
        return [
            {
                "time": datetime.fromtimestamp(row["created_at"], UTC).isoformat(),
                "request": json.loads(row["request"]),
                "report": json.loads(row["report"]),
                "by": row["email"],
            }
            for row in rows
        ]


def main() -> int:
    try:
        store = Store(load_auth_settings().database)
        store.check()
    except (ValueError, OSError, psycopg.Error, sqlite3.Error) as exc:
        print(redact(f"could not use the database: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    print("connected to Postgres" if store.url else f"using SQLite at {redact(str(store.path))}")
    print("tables are ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
