import os
import uuid

import pytest

from desk import setup


@pytest.fixture
def url():
    return os.environ["DATABASE_URL"]  # set by scripts/with-pg.sh


@pytest.fixture
def desk(url):
    schema = "t_" + uuid.uuid4().hex[:10]
    d = setup.install(url, schema)
    yield d
    setup.drop(url, schema)


@pytest.fixture
def count(desk):
    def _count(table):
        with desk.connect(read_only=True) as conn:
            return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]
    return _count


@pytest.fixture
def ana(desk):
    """A message from ana, who owns ORD-1001 (4500 cents, delivered 10 days ago)."""
    return desk.add_message("ana@example.test", "refund", "I'd like a refund for ORD-1001 please.")


def events(desk, message_id=None):
    return [a["event"] for a in desk.audit(message_id)]
