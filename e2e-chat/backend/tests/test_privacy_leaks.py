"""Phone numbers stay out of the logs, and the contact limit says nothing about who is registered."""
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import app.database as database
from app.logging_config import JsonFormatter, configure_logging, phone_hash
from app.models.contact import Contact
from app.models.user import User
from app.routers import contact as contact_router
from app.services.jwt_handler import create_access_token

ME, TARGET, SECOND = "+15550000001", "+15550000002", "+15550000003"


def _auth(phone):
    return {"Authorization": f"Bearer {create_access_token(phone)}"}


def _add_users(*phones):
    with database.SessionLocal() as db:
        db.add_all([User(phone_number=p) for p in phones])
        db.commit()


def test_app_engine_hides_sql_parameters():
    # Checked on the real engine: the client fixture builds its own.
    with pytest.raises(OperationalError) as exc, database.engine.connect() as conn:
        conn.execute(text("SELECT * FROM no_such_table WHERE phone = :p"), {"p": ME})
    record = logging.LogRecord("chat", logging.ERROR, "", 0, "x", (), (type(exc.value), exc.value, None))
    line = JsonFormatter().format(record)
    assert "no_such_table" in line
    assert ME not in line


@pytest.mark.parametrize("path", ["/users/%2B15550000002/key", "/contacts/requests/+15550000002/accept"])
def test_access_log_hashes_phone_numbers(path):
    configure_logging()
    logger = logging.getLogger("uvicorn.access")
    args = ("127.0.0.1:5000", "GET", path, "1.1", 200)
    record = logger.makeRecord(logger.name, logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)
    assert logger.filter(record)
    line = record.getMessage()
    assert "15550000002" not in line
    assert phone_hash(TARGET) in line
    assert line.startswith("127.0.0.1:5000") and line.endswith("200")


@pytest.mark.parametrize("registered", [True, False])
def test_contact_limit_does_not_reveal_registration(client, monkeypatch, registered):
    monkeypatch.setattr(contact_router, "MAX_CONTACTS_PER_USER", 2)
    filler = "+15550000009"
    _add_users(ME, SECOND, filler, *([TARGET] if registered else []))
    for phone in (filler, TARGET, SECOND):  # the last one would hit a limit counting pending rows
        res = client.post("/contacts/add", json={"contact_phone_number": phone}, headers=_auth(ME))
        assert res.status_code == 202
    requests = client.get("/contacts/requests", headers=_auth(SECOND)).json()
    assert [r["from_phone_number"] for r in requests] == [ME]
    # Accepting must not give it away either.
    client.post("/contacts/add", json={"contact_phone_number": ME}, headers=_auth(SECOND))
    assert client.post(f"/contacts/requests/{SECOND}/accept", headers=_auth(ME)).status_code == 200


def test_accepted_contacts_are_still_limited(client, monkeypatch):
    monkeypatch.setattr(contact_router, "MAX_CONTACTS_PER_USER", 1)
    _add_users(ME, TARGET, SECOND)
    with database.SessionLocal() as db:
        for a, b in ((ME, TARGET), (TARGET, ME), (SECOND, ME)):
            db.add(Contact(id=f"{a}:{b}", owner_phone=a, contact_phone=b))
        db.commit()
    assert client.post(f"/contacts/requests/{SECOND}/accept", headers=_auth(ME)).status_code == 400
    res = client.post("/contacts/add", json={"contact_phone_number": SECOND}, headers=_auth(ME))
    assert res.status_code == 400
