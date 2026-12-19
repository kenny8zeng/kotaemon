"""Unit test for ``scripts/grove_seed_demo.py`` user resolution.

A private file index stores the owner in ``Source.user`` as ``User.id`` (a
generated UUID). The seed script used to write the ``--user`` string verbatim,
so the demo corpus was owned by ``"admin"`` while the logged-in admin's id was
a UUID; every private-index lookup then filtered the five documents out.
"""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import Column, MetaData, String, Table, create_engine

USERS = [
    {
        "id": "667db81dbc324d60966af0a8504298ce",
        "username": "admin",
        "username_lower": "admin",
    }
]


def _seed_module():
    path = Path(__file__).resolve().parents[3] / "scripts" / "grove_seed_demo.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


def _user_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'users.db'}")
    metadata = MetaData()
    users = Table(
        "user",
        metadata,
        Column("id", String, primary_key=True),
        Column("username", String),
        Column("username_lower", String),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(users.insert(), USERS)
    return engine


def test_resolve_user_id_maps_username_to_user_id(tmp_path):
    seed = _seed_module()
    engine = _user_engine(tmp_path)

    with engine.connect() as connection:
        assert (
            seed.resolve_user_id(connection, "admin")
            == "667db81dbc324d60966af0a8504298ce"
        )
        assert (
            seed.resolve_user_id(connection, "ADMIN")
            == "667db81dbc324d60966af0a8504298ce"
        )


def test_resolve_user_id_passes_through_explicit_id_or_unknown(tmp_path):
    seed = _seed_module()
    engine = _user_engine(tmp_path)

    with engine.connect() as connection:
        assert (
            seed.resolve_user_id(connection, "667db81dbc324d60966af0a8504298ce")
            == "667db81dbc324d60966af0a8504298ce"
        )
        assert seed.resolve_user_id(connection, "explicit-owner-id") == (
            "explicit-owner-id"
        )
