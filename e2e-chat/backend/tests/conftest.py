import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Tests must never inherit a real deployment's .env: no live SMS, no real DB.
os.environ["ENV"] = "dev"
os.environ["SMS_PROVIDER"] = ""
os.environ.setdefault("DATABASE_URL", "sqlite://")

import app.database as database  # noqa: E402
import app.main as main_mod  # noqa: E402
import app.metrics as metrics  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.routers import auth as auth_router, contact as contact_router, users as users_router  # noqa: E402
from app.websocket import chat_socket  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "test.db"
    test_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

    @event.listens_for(test_engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    Base.metadata.create_all(bind=test_engine)

    orig_engine = database.engine
    orig_session = database.SessionLocal
    database.engine = test_engine
    database.SessionLocal = TestingSession

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    main_mod.app.dependency_overrides[get_db] = override_get_db
    main_mod.manager.active_connections.clear()
    chat_socket._last_seen_mem.clear()
    auth_router._phone_otp_limiter.reset()
    auth_router._ip_otp_limiter.reset()
    auth_router._ip_verify_limiter.reset()
    contact_router._add_contact_limiter.reset()
    contact_router._daily_add_contact_limiter.reset()
    users_router._key_upload_limiter.reset()
    metrics.reset()

    with TestClient(main_mod.app) as c:
        yield c

    main_mod.app.dependency_overrides.clear()
    main_mod.manager.active_connections.clear()
    chat_socket._last_seen_mem.clear()
    auth_router._phone_otp_limiter.reset()
    auth_router._ip_otp_limiter.reset()
    auth_router._ip_verify_limiter.reset()
    contact_router._add_contact_limiter.reset()
    contact_router._daily_add_contact_limiter.reset()
    users_router._key_upload_limiter.reset()
    metrics.reset()
    database.engine = orig_engine
    database.SessionLocal = orig_session
    test_engine.dispose()
