import pytest
import pytest_asyncio
from datetime import datetime
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.database import models as _all_models  # noqa: F401
from app.database.base import Base
from app.features.companies.company_models import Company
from app.features.users.user_models import User
from app.shared.enums import UserRole
from app.shared.trusted_time_service import trusted_time_service

if not settings.SECRET_KEY:
    settings.SECRET_KEY = "test-secret-key-for-jwt-signing-spe-app"
if not settings.FIRST_SUPERUSER:
    settings.FIRST_SUPERUSER = "admin"
if not settings.FIRST_SUPERUSER_PASSWORD:
    settings.FIRST_SUPERUSER_PASSWORD = "adminpassword"


@pytest.fixture(scope="session", autouse=True)
def cleanup_app_database():
    yield
    from app.database.session import engine
    engine.dispose()


@pytest.fixture(autouse=True)
def prevent_real_email_sending(monkeypatch, request, async_db_mock, db_session_mock):
    mock_smtp_class = MagicMock(name="PreventRealSMTP")
    mock_smtp_instance = mock_smtp_class.return_value
    mock_smtp_instance.__enter__.return_value = mock_smtp_instance
    mock_smtp_instance.__exit__.return_value = None
    monkeypatch.setattr("smtplib.SMTP", mock_smtp_class)
    monkeypatch.setattr("smtplib.SMTP_SSL", mock_smtp_class)
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    monkeypatch.setattr(settings, "SMTP_USER", None)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", None)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr(settings, "BACKGROUND_JOBS_ENABLED", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    if request.node.path.name != "test_trusted_time_service.py":
        monkeypatch.setattr(trusted_time_service, "sync_ntp_with_backoff_async", AsyncMock(return_value=True))

    if "integration" not in request.node.nodeid:
        import app.database.session as db_session_mod

        mock_async_cm = MagicMock()
        mock_async_cm.__aenter__ = AsyncMock(return_value=async_db_mock)
        mock_async_cm.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(
            db_session_mod,
            "AsyncSessionLocal",
            MagicMock(return_value=mock_async_cm),
        )
        monkeypatch.setattr(
            db_session_mod,
            "SessionLocal",
            MagicMock(return_value=db_session_mock),
        )
    return mock_smtp_class



@pytest.fixture
def db_session_mock():
    """AsyncSession simulada: consultas devolvem session.rows, ou rows_by_model[modelo] quando informado."""
    session = MagicMock(spec=AsyncSession)
    session.info = {}
    session.rows = []
    session.rows_by_model = {}

    def rows_for(statement):
        if not session.rows_by_model:
            return session.rows
        return session.rows_by_model.get(statement.column_descriptions[0]["entity"], [])

    def result(statement, *args, **kwargs):
        found = MagicMock()
        found.all.side_effect = lambda: rows_for(statement)
        found.first.side_effect = lambda: next(iter(rows_for(statement)), None)
        found.scalars.return_value = found
        return found

    session.scalars.side_effect = result
    session.execute.side_effect = result
    session.scalar.side_effect = lambda statement, *args, **kwargs: next(iter(rows_for(statement)), None)
    return session


@pytest.fixture
def async_db_mock():
    session = MagicMock()
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.get = AsyncMock()
    session.delete = AsyncMock()
    session.info = {}
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.add = MagicMock()
    session.run_sync = AsyncMock()
    return session


@pytest.fixture
def mock_get_db_session(mocker, db_session_mock):
    mock = mocker.patch("app.database.session.get_db_session")

    class ContextManagerMock:
        def __enter__(self):
            return db_session_mock

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

    mock.return_value = ContextManagerMock()
    return mock


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionClass = sessionmaker(bind=engine)
    session = SessionClass()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest_asyncio.fixture
async def async_db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionClass = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionClass() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def async_normal_user(async_db_session):
    usr = User(
        username="testuser",
        name="Test User",
        password_hash="hashedpass",
        role=UserRole.EMPLOYEE,
        is_active=True
    )
    async_db_session.add(usr)
    await async_db_session.commit()
    await async_db_session.refresh(usr, attribute_names=["biometrics"])
    return usr


@pytest.fixture
def company(db_session):
    comp = Company(name="Test Company", cnpj="44555666000181", address="Rua Teste 123")
    db_session.add(comp)
    db_session.commit()
    db_session.refresh(comp)
    return comp


@pytest.fixture
def normal_user(db_session):
    usr = User(
        username="testuser",
        name="Test User",
        password_hash="hashedpass",
        role=UserRole.EMPLOYEE,
        is_active=True
    )
    db_session.add(usr)
    db_session.commit()
    db_session.refresh(usr)
    return usr


@pytest.fixture
def current_time():
    return datetime.now(ZoneInfo(settings.TIMEZONE))
