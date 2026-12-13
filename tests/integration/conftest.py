"""Fixtures for tests against Postgres 18 and an S3 server with object lock.

Postgres comes from ARK_TEST_PG* when set (CI service containers, make test-integration);
otherwise a throwaway postgres:18 container is started through Docker and removed afterwards.
The S3 server comes from ARK_TEST_S3_* only; without it the S3 tests are skipped. The tests
also need the Postgres 18, age and rclone binaries, which the image's test target carries.
"""

import os
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

PG_BIN = Path(os.environ.get("ARK_PG_BIN", "/usr/lib/postgresql/18/bin"))


def _need_binaries() -> None:
    missing = [
        name
        for name, path in (
            ("pg_dump", PG_BIN / "pg_dump"),
            ("initdb", PG_BIN / "initdb"),
            ("age", shutil.which("age")),
            ("rclone", shutil.which("rclone")),
        )
        if not path or not Path(path).exists()
    ]
    if missing:
        pytest.skip(f"missing binaries: {', '.join(missing)}; run make test-integration")


@dataclass(frozen=True)
class Server:
    host: str
    port: str
    user: str
    password: str

    def connect(self, dbname: str = "postgres", **kwargs: Any) -> psycopg.Connection[Any]:
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            dbname=dbname,
            **kwargs,
        )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="session")
def pg_server() -> Iterator[Server]:
    _need_binaries()
    if os.environ.get("ARK_TEST_PGHOST"):
        yield Server(
            os.environ["ARK_TEST_PGHOST"],
            os.environ.get("ARK_TEST_PGPORT", "5432"),
            os.environ.get("ARK_TEST_PGUSER", "postgres"),
            os.environ.get("ARK_TEST_PGPASSWORD", ""),
        )
        return
    if not shutil.which("docker"):
        pytest.skip("no ARK_TEST_PGHOST and no Docker to start Postgres 18")
    name = f"ark-test-pg-{uuid.uuid4().hex[:8]}"
    port = _free_port()
    password = secrets.token_hex(16)
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", "POSTGRES_USER=ark_test", "-e", "POSTGRES_DB=postgres",
            "-e", f"POSTGRES_PASSWORD={password}",
            "-p", f"127.0.0.1:{port}:5432", "postgres:18",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    server = Server("127.0.0.1", str(port), "ark_test", password)
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                server.connect().close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        yield server
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


@dataclass
class Database:
    server: Server
    name: str
    role: str
    role_password: str

    def connect(self, **kwargs: Any) -> psycopg.Connection[Any]:
        return self.server.connect(self.name, **kwargs)

    def execute(self, query: str) -> None:
        with self.connect(autocommit=True) as conn:
            conn.execute(query.encode())

    def counts(self) -> dict[str, int]:
        from ark.postgres.client import count_rows

        with self.connect() as conn:
            return count_rows(conn)


@pytest.fixture
def database(pg_server: Server, monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    """A fresh database with a few tables and Ark's read-only role, set up in the libpq env."""
    name = f"app_{uuid.uuid4().hex[:10]}"
    role = f"ark_{uuid.uuid4().hex[:8]}"
    password = secrets.token_hex(16)
    with pg_server.connect(autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        conn.execute(sql.SQL("GRANT pg_read_all_data TO {}").format(sql.Identifier(role)))
    db = Database(pg_server, name, role, password)
    db.execute(
        "CREATE TABLE customers (id bigserial PRIMARY KEY, name text NOT NULL);"
        "INSERT INTO customers (name) SELECT 'c' || n FROM generate_series(1, 250) n;"
        "CREATE SCHEMA audit;"
        "CREATE TABLE audit.events (id serial, what text);"
        "INSERT INTO audit.events (what) SELECT 'e' || n FROM generate_series(1, 40) n;"
    )
    monkeypatch.setenv("PGHOST", pg_server.host)
    monkeypatch.setenv("PGPORT", pg_server.port)
    monkeypatch.setenv("PGDATABASE", name)
    monkeypatch.setenv("PGUSER", role)
    monkeypatch.setenv("PGPASSWORD", password)
    monkeypatch.setenv("RESTORE_PGUSER", pg_server.user)
    monkeypatch.setenv("RESTORE_PGPASSWORD", pg_server.password)
    yield db
    with pg_server.connect(autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s", (f"{name}%",)
        ).fetchall()
        for (datname,) in rows:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(datname))
            )
        conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@dataclass(frozen=True)
class S3Server:
    endpoint: str
    access_key: str
    secret_key: str

    def client(self) -> Any:
        import boto3

        return boto3.client(
            "s3",
            endpoint_url=self.endpoint,
            region_name="us-east-1",
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
        )

    def bucket(self, lock: bool = False) -> str:
        name = f"ark-{uuid.uuid4().hex[:12]}"
        client = self.client()
        if lock:
            client.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
            client.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        else:
            client.create_bucket(Bucket=name)
        return name


@pytest.fixture(scope="session")
def s3_server() -> S3Server:
    _need_binaries()
    endpoint = os.environ.get("ARK_TEST_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("no ARK_TEST_S3_ENDPOINT")
    return S3Server(
        endpoint,
        os.environ.get("ARK_TEST_S3_ACCESS_KEY", "ark-ci"),
        os.environ.get("ARK_TEST_S3_SECRET_KEY", "ark-ci-secret"),
    )


@pytest.fixture
def age_identity(tmp_path: Path) -> tuple[Path, str]:
    identity = tmp_path / "identity.txt"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.run(
        ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    return identity, recipient
