"""Shared database fixtures. Tests only ever use a temporary recon_test_* schema."""

import os
import uuid

import pytest
from psycopg import sql

import ledger


@pytest.fixture(scope="module")
def conn():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("DATABASE_URL is not set")
    with ledger.connect() as connection:
        yield connection


@pytest.fixture
def schema(conn):
    name = f"recon_test_{uuid.uuid4().hex[:12]}"
    ledger.create_schema(conn, name)
    yield name
    assert name.startswith("recon_test_")
    conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))
