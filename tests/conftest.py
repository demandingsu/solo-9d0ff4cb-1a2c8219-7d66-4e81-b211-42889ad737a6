import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="adub-test-")
os.environ["ADUB_DB"] = os.path.join(_tmp, "test.sqlite3")
os.environ.pop("ADUB_AUTOSEED", None)


@pytest.fixture()
def fresh_db():
    from app import db, service

    db.init_db()
    with db.tx() as conn:
        for table in ("order_items", "orders", "bleeding", "takes", "segments", "recordings"):
            conn.execute(f"DELETE FROM {table}")
    return db, service
