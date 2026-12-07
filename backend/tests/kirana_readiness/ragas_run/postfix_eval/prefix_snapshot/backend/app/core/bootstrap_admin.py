"""The administrator account configured in .env.

BOOTSTRAP_ADMIN_NIP, BOOTSTRAP_ADMIN_NAME and BOOTSTRAP_ADMIN_PASSWORD describe one
administrator. They are read from the real environment (Docker) first and then from the
same .env files as the other settings, so they work with and without Docker.

.env is the source of truth for this one account. bootstrap.py creates it on a new
database, and the backend applies it again on every start, so editing .env and starting
the backend again changes the administrator's NIP or password on a database that already
holds data. With Docker that means `docker compose ... up -d`, which recreates the
container; `restart` keeps the old environment. Leave BOOTSTRAP_ADMIN_PASSWORD empty to
stop managing the account from .env.
"""
import asyncio
import logging
import re
from dataclasses import dataclass, field

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, inspect, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.core.config import ENV_FILES
from app.core.passwords import PREFIX, hash_password, verify_password
from app.models.schema import Bagian, Pegawai

logger = logging.getLogger("ptp_kpu.bootstrap_admin")

ADMIN_ROLES = ("admin", "administrator")
ADMIN_SECTION = ("ADMIN", "Administrasi Sistem")
DEFAULT_ADMIN_NAME = "Administrator"
# The login page only accepts 18 ASCII digits and at most 128 password characters, so any
# other value would create an account that nobody can log in to.
NIP_PATTERN = re.compile(r"[0-9]{18}")
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
NAME_MAX_LENGTH = 150
# Demonstration administrator of setup_local_database.py. Both values are public, so a
# database that still has this account with this password gets a warning at every start.
DEMO_ADMIN_NIP = "198507182020031001"
DEMO_ADMIN_PASSWORD = "admin123"


class AdminConfigError(ValueError):
    """BOOTSTRAP_ADMIN_* is set but cannot work. The message never contains the password."""


@dataclass(frozen=True)
class AdminConfig:
    nip: str
    name: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class AdminChange:
    outcome: str  # "created", "updated" or "unchanged"
    details: tuple[str, ...] = ()  # what was brought in line with .env, for the log


class _AdminEnv(BaseSettings):
    BOOTSTRAP_ADMIN_NIP: str = ""
    BOOTSTRAP_ADMIN_NAME: str = ""
    BOOTSTRAP_ADMIN_PASSWORD: str = ""

    # An empty variable (Docker Compose passes "" when .env has no such line) counts as unset.
    model_config = SettingsConfigDict(env_file=ENV_FILES, env_ignore_empty=True, extra="ignore")


def validate_admin_config(nip: str, name: str, password: str) -> AdminConfig:
    nip, name = nip.strip(), name.strip()
    if not NIP_PATTERN.fullmatch(nip):
        raise AdminConfigError(
            "BOOTSTRAP_ADMIN_NIP must be exactly 18 digits; the login page accepts nothing else"
        )
    typed_length = len(password.encode("utf-16-le")) // 2  # what the login form counts
    if len(password) < PASSWORD_MIN_LENGTH or typed_length > PASSWORD_MAX_LENGTH:
        raise AdminConfigError(
            f"BOOTSTRAP_ADMIN_PASSWORD must have {PASSWORD_MIN_LENGTH} to {PASSWORD_MAX_LENGTH} characters"
        )
    if not password.isprintable():
        raise AdminConfigError(
            "BOOTSTRAP_ADMIN_PASSWORD must not contain line breaks, tabs or other characters "
            "that cannot be typed on the login page"
        )
    if len(name) > NAME_MAX_LENGTH:
        raise AdminConfigError(f"BOOTSTRAP_ADMIN_NAME must have at most {NAME_MAX_LENGTH} characters")
    return AdminConfig(nip=nip, name=name, password=password)


def read_admin_env() -> tuple[str, str, str]:
    """BOOTSTRAP_ADMIN_NIP, _NAME and _PASSWORD as configured ("" for a missing value)."""
    env = _AdminEnv()
    return (
        env.BOOTSTRAP_ADMIN_NIP.strip(),
        env.BOOTSTRAP_ADMIN_NAME.strip(),
        env.BOOTSTRAP_ADMIN_PASSWORD,
    )


def load_admin_config() -> AdminConfig | None:
    """The administrator from .env, or None when .env does not manage one.

    Raises AdminConfigError when the values are present but cannot work.
    """
    nip, name, password = read_admin_env()
    if not password:
        return None
    if not nip:
        raise AdminConfigError("BOOTSTRAP_ADMIN_PASSWORD is set but BOOTSTRAP_ADMIN_NIP is empty")
    return validate_admin_config(nip, name, password)


async def ensure_admin(session: AsyncSession, config: AdminConfig) -> AdminChange:
    """Make the account with config.nip an active administrator with config.password.

    Other accounts are never touched. The caller commits.
    """
    user = await session.scalar(select(Pegawai).where(Pegawai.nip == config.nip))
    if user is None:
        kode, nama = ADMIN_SECTION
        section = await session.scalar(select(Bagian).where(Bagian.kode_bagian == kode))
        if section is None:
            section = Bagian(kode_bagian=kode, nama_bagian=nama)
            session.add(section)
            await session.flush()
        session.add(Pegawai(
            nip=config.nip,
            nama=config.name or DEFAULT_ADMIN_NAME,
            password=hash_password(config.password),
            role="Admin",
            is_active=True,
            id_bagian=section.id_bagian,
        ))
        await session.flush()
        return AdminChange("created")

    details: list[str] = []
    access_changed = False
    if not verify_password(config.password, user.password or ""):
        user.password = hash_password(config.password)
        details.append("sandi diganti")
        access_changed = True
    elif not user.password.startswith(PREFIX + "$"):
        # Same password, stored in an old format: store it as a salted hash.
        user.password = hash_password(config.password)
        details.append("sandi disimpan ulang sebagai hash")
    if (user.role or "").strip().lower() not in ADMIN_ROLES:
        user.role = "Admin"
        details.append("dijadikan Admin")
        access_changed = True
    if not user.is_active:
        user.is_active = True
        details.append("diaktifkan kembali")
        access_changed = True
    if config.name and user.nama != config.name:
        user.nama = config.name
        details.append("nama diganti")
    if access_changed:
        # Sessions opened with the previous password or role stop working.
        user.session_version = (user.session_version or 0) + 1
    if details:
        await session.flush()
        return AdminChange("updated", tuple(details))
    return AdminChange("unchanged")


@dataclass(frozen=True)
class _Applied:
    change: AdminChange
    other_admins: int = 0
    demo_admin_open: bool = False


async def _database_reachable(session_factory) -> bool:
    try:
        async with session_factory() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - any failure here means "not reachable yet"
        return False


async def _apply(session_factory, config: AdminConfig) -> _Applied | None:
    """One attempt. None means the database has no tables yet."""
    from app.services.account_requests import ensure_is_online_column

    async with session_factory() as session:
        connection = await session.connection()
        if not await connection.run_sync(lambda c: inspect(c).has_table("pegawai")):
            return None
        await ensure_is_online_column(session)
        change = await ensure_admin(session, config)
        await session.commit()

        # .env manages one account only. Tell the operator about other ways in.
        other_admins = await session.scalar(
            select(func.count()).select_from(Pegawai).where(
                Pegawai.is_active.is_(True),
                func.lower(func.trim(Pegawai.role)).in_(ADMIN_ROLES),
                or_(Pegawai.nip.is_(None), Pegawai.nip != config.nip),
            )
        )
        demo_admin_open = False
        if config.nip != DEMO_ADMIN_NIP:
            demo = await session.scalar(select(Pegawai).where(Pegawai.nip == DEMO_ADMIN_NIP))
            demo_admin_open = bool(
                demo and demo.is_active and verify_password(DEMO_ADMIN_PASSWORD, demo.password or "")
            )
        return _Applied(change, other_admins or 0, demo_admin_open)


async def sync_admin_from_env(
    *, session_factory=None, attempts: int = 24, delay_seconds: float = 5.0
) -> str:
    """Apply the .env administrator to the database the backend uses.

    Meant for application start. It never raises: a wrong .env value or a database that is
    still starting must not stop the application. The outcome is returned (created, updated,
    unchanged, not_configured, invalid_config, database_unreachable, database_not_initialised
    or failed) and logged without the password, the full NIP or any stored hash. The lines
    use WARNING or ERROR because uvicorn's default logging drops INFO from application
    loggers, and an operator must be able to see in the log what happened to this account.
    """
    try:
        config = load_admin_config()
    except AdminConfigError as exc:
        logger.error("Akun administrator dari .env tidak diterapkan: %s", exc)
        return "invalid_config"
    except Exception as exc:  # noqa: BLE001 - for example an unreadable .env file
        logger.error("Akun administrator dari .env tidak diterapkan: %s", type(exc).__name__)
        return "invalid_config"
    if config is None:
        if read_admin_env()[0]:
            logger.warning(
                "BOOTSTRAP_ADMIN_PASSWORD kosong: akun administrator tidak dikelola dari .env "
                "(sandi dan status akun diatur dari dalam aplikasi)."
            )
        else:
            logger.info("BOOTSTRAP_ADMIN_* kosong; akun administrator dikelola dari dalam aplikasi.")
        return "not_configured"

    masked_nip = "*" * 14 + config.nip[-4:]
    session_factory = session_factory or database.AsyncSessionLocal
    for attempt in range(attempts):
        if await _database_reachable(session_factory):
            break
        if attempt + 1 < attempts:
            await asyncio.sleep(delay_seconds)
    else:
        logger.error("Akun administrator dari .env tidak diterapkan: database tidak dapat dihubungi.")
        return "database_unreachable"

    try:
        try:
            applied = await _apply(session_factory, config)
        except IntegrityError:
            # Another process created the same account at the same moment: apply once more.
            applied = await _apply(session_factory, config)
    except Exception as exc:  # noqa: BLE001 - never block application start
        # Only the driver's own message: a full SQLAlchemy error would print the statement
        # parameters, which include the NIP and the new password hash.
        detail = str(getattr(exc, "orig", None) or exc).replace(config.nip, masked_nip)
        logger.error(
            "Akun administrator dari .env gagal diterapkan (NIP %s): %s: %s",
            masked_nip, type(exc).__name__, detail,
        )
        return "failed"

    if applied is None:
        logger.error(
            "Akun administrator dari .env tidak diterapkan: database belum berisi tabel. "
            "Jalankan bootstrap.py terlebih dahulu."
        )
        return "database_not_initialised"

    change = applied.change
    if change.outcome == "created":
        logger.warning("Akun administrator dari .env dibuat (NIP %s).", masked_nip)
    elif change.outcome == "updated":
        logger.warning(
            "Akun administrator disamakan dengan .env (NIP %s): %s.", masked_nip, ", ".join(change.details)
        )
    else:
        logger.warning("Akun administrator sudah sesuai .env (NIP %s).", masked_nip)
    if applied.other_admins and change.outcome == "created":
        logger.warning(
            "Masih ada %d akun Admin aktif lain yang tidak dikelola .env. Periksa di Kelola User "
            "dan nonaktifkan yang tidak dipakai.", applied.other_admins,
        )
    if applied.demo_admin_open:
        logger.warning(
            "Akun admin demo dari setup_local_database.py masih aktif dengan sandi bawaan yang "
            "diketahui umum. Nonaktifkan akun itu atau ganti sandinya di Kelola User."
        )
    return change.outcome
