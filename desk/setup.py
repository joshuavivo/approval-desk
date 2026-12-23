"""Create the tables and the fictional sample data in one schema."""

import os
import pathlib
import sys

import psycopg

from .core import Desk
from .tools import register_all

HERE = pathlib.Path(__file__).parent


def install(url, schema):
    desk = Desk(url, schema)  # validates the schema name
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create schema {schema}")
    with desk.connect() as conn:
        conn.execute((HERE / "schema.sql").read_text())
        conn.execute((HERE / "seed.sql").read_text())
    return register_all(desk)


def drop(url, schema):
    Desk(url, schema)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"drop schema if exists {schema} cascade")


if __name__ == "__main__":
    install(os.environ["DATABASE_URL"], sys.argv[1] if len(sys.argv) > 1 else "desk")
    print("installed")
