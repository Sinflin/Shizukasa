from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base

from app.config import settings

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
    hide_parameters=True,  # SQL errors would otherwise put phone numbers and ciphertext in the logs
)


@event.listens_for(engine, "connect")
def _enable_sqlite_fks(dbapi_connection, _connection_record):
    # Enforce FK invariants in SQLite instead of silently ignoring them.
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# This three code snippets are related to the configuration and setup of a database connection in a Python 
# application using SQLAlchemy and Pydantic.


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()