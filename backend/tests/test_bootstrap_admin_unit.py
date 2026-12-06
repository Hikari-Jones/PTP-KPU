"""The administrator account must come from BOOTSTRAP_ADMIN_* in .env on every path:
a new database (bootstrap.py), the development seeder, and a database that already
holds data (applied again every time the backend starts)."""
import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("SECRET_KEY", "unit-test-only-secret-not-for-production-12345")

from sqlalchemy import select
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool


@compiles(LONGTEXT, "sqlite")
def _compile_longtext_sqlite(element, compiler, **kw):
    return "TEXT"


import app.models  # noqa: F401,E402
from app.core import bootstrap_admin, passwords  # noqa: E402
from app.core import database as db_module  # noqa: E402
from app.core.bootstrap_admin import (  # noqa: E402
    AdminConfig,
    AdminConfigError,
    ensure_admin,
    load_admin_config,
    sync_admin_from_env,
)
from app.core.config import settings  # noqa: E402
from app.core.database import Base  # noqa: E402
from app.core.passwords import hash_password, verify_password  # noqa: E402
from app.models.schema import Bagian, Pegawai  # noqa: E402

NIP = "199001012020011001"
DEMO_ADMIN_NIP = "198507182020031001"
PASSWORD = "Sandi-Dari-Env-01"
NEW_PASSWORD = "Sandi-Baru-Env-02"
ENV_TEXT = f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_NAME=Admin Dari Env\nBOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n"


def setUpModule():
    # Fewer hashing rounds keep the suite fast; the stored format stays the same.
    patcher = mock.patch.object(passwords, "ITERATIONS", 100_000)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


@contextlib.contextmanager
def admin_env(dotenv: str = "", **environ: str):
    """Only this .env text and these variables are visible, never the developer's real .env."""
    with tempfile.TemporaryDirectory() as folder:
        env_file = Path(folder) / ".env"
        env_file.write_text(dotenv, encoding="utf-8")
        visible = {k: v for k, v in os.environ.items() if not k.startswith("BOOTSTRAP_ADMIN_")}
        visible.update(environ)
        with mock.patch.dict(os.environ, visible, clear=True), mock.patch.dict(
            bootstrap_admin._AdminEnv.model_config, {"env_file": (str(env_file),)}
        ):
            yield


class AdminConfigTests(unittest.TestCase):
    def test_values_come_from_the_env_file_without_real_environment_variables(self):
        with admin_env(ENV_TEXT):
            self.assertNotIn("BOOTSTRAP_ADMIN_NIP", os.environ)
            config = load_admin_config()
        self.assertEqual((config.nip, config.name, config.password), (NIP, "Admin Dari Env", PASSWORD))

    def test_real_environment_overrides_the_env_file(self):
        with admin_env(ENV_TEXT, BOOTSTRAP_ADMIN_PASSWORD=NEW_PASSWORD):
            self.assertEqual(load_admin_config().password, NEW_PASSWORD)

    def test_empty_variable_from_docker_compose_counts_as_unset(self):
        with admin_env(ENV_TEXT, BOOTSTRAP_ADMIN_PASSWORD="", BOOTSTRAP_ADMIN_NIP=""):
            config = load_admin_config()
        self.assertEqual((config.nip, config.password), (NIP, PASSWORD))

    def test_no_password_means_env_does_not_manage_the_account(self):
        for text in ("", f"BOOTSTRAP_ADMIN_NIP={NIP}\n", f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD=\n"):
            with admin_env(text):
                self.assertIsNone(load_admin_config())

    def test_quoted_password_with_special_characters_is_kept_literally(self):
        with admin_env(f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD='S4ndi$Rahasia #1'\n"):
            self.assertEqual(load_admin_config().password, "S4ndi$Rahasia #1")

    def test_values_that_cannot_log_in_are_rejected_without_leaking_the_password(self):
        cases = {
            "password without NIP": f"BOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n",
            "NIP is not 18 digits": f"BOOTSTRAP_ADMIN_NIP=admin\nBOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n",
            "NIP too short": f"BOOTSTRAP_ADMIN_NIP=12345\nBOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n",
            "password too short": f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD=pendek7\n",
            "password too long": f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD={'x' * 129}\n",
            "name too long": ENV_TEXT.replace("Admin Dari Env", "n" * 151),
            # The login form only lets ASCII digits through.
            "NIP in fullwidth digits": ENV_TEXT.replace(NIP, "".join(chr(0xFF10 + int(d)) for d in NIP)),
            "NIP in Arabic-Indic digits": ENV_TEXT.replace(NIP, "".join(chr(0x0660 + int(d)) for d in NIP)),
            # A one-line password field cannot hold a line break, and it counts UTF-16 units.
            "password with a line break": f'BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD="baris1\\nbaris2"\n',
            "password too long for the form": f"BOOTSTRAP_ADMIN_NIP={NIP}\nBOOTSTRAP_ADMIN_PASSWORD={chr(0x1F600) * 70}\n",
        }
        for label, text in cases.items():
            with self.subTest(label), admin_env(text):
                with self.assertRaises(AdminConfigError) as raised:
                    load_admin_config()
                self.assertNotIn(PASSWORD, str(raised.exception))
                self.assertNotIn("pendek7", str(raised.exception))

    def test_password_never_appears_in_repr(self):
        self.assertNotIn(PASSWORD, repr(AdminConfig(nip=NIP, name="Admin", password=PASSWORD)))


class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        # autoflush=False mirrors app.core.database.AsyncSessionLocal.
        self.sessions = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession, autoflush=False
        )
        await self.create_tables()

    async def create_tables(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def add_user(self, **values) -> int:
        values.setdefault("nama", "Pegawai Lama")
        values.setdefault("role", "pegawai")
        async with self.sessions() as db:
            user = Pegawai(**values)
            db.add(user)
            await db.commit()
            return user.id_pegawai

    async def user(self, nip: str) -> Pegawai | None:
        async with self.sessions() as db:
            return await db.scalar(select(Pegawai).where(Pegawai.nip == nip))


class EnsureAdminTests(DatabaseCase):
    config = AdminConfig(nip=NIP, name="Admin Dari Env", password=PASSWORD)

    async def apply(self, config: AdminConfig | None = None) -> str:
        async with self.sessions() as db:
            change = await ensure_admin(db, config or self.config)
            await db.commit()
            self.last_details = change.details
            return change.outcome

    async def test_creates_the_administrator_on_a_database_that_has_other_data(self):
        await self.add_user(nip=DEMO_ADMIN_NIP, role="admin", password=hash_password("admin123"))
        self.assertEqual(await self.apply(), "created")
        admin = await self.user(NIP)
        self.assertEqual((admin.nama, admin.role, admin.is_active), ("Admin Dari Env", "Admin", True))
        self.assertTrue(admin.password.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password(PASSWORD, admin.password))
        async with self.sessions() as db:
            section = await db.get(Bagian, admin.id_bagian)
        self.assertEqual(section.kode_bagian, "ADMIN")
        # Applying the same values again changes nothing and adds no second section.
        self.assertEqual(await self.apply(), "unchanged")
        async with self.sessions() as db:
            self.assertEqual(len((await db.scalars(select(Bagian))).all()), 1)
        other = await self.user(DEMO_ADMIN_NIP)
        self.assertTrue(verify_password("admin123", other.password))

    async def test_name_falls_back_when_env_has_none(self):
        self.assertEqual(await self.apply(AdminConfig(nip=NIP, name="", password=PASSWORD)), "created")
        self.assertEqual((await self.user(NIP)).nama, "Administrator")
        # An empty name in .env never overwrites the stored one.
        async with self.sessions() as db:
            (await db.scalar(select(Pegawai).where(Pegawai.nip == NIP))).nama = "Nama Di Aplikasi"
            await db.commit()
        self.assertEqual(await self.apply(AdminConfig(nip=NIP, name="", password=PASSWORD)), "unchanged")
        self.assertEqual((await self.user(NIP)).nama, "Nama Di Aplikasi")

    async def test_changed_password_in_env_replaces_the_stored_one_and_ends_old_sessions(self):
        await self.apply()
        before = await self.user(NIP)
        outcome = await self.apply(AdminConfig(nip=NIP, name="Admin Dari Env", password=NEW_PASSWORD))
        after = await self.user(NIP)
        self.assertEqual(outcome, "updated")
        self.assertTrue(verify_password(NEW_PASSWORD, after.password))
        self.assertFalse(verify_password(PASSWORD, after.password))
        self.assertEqual(after.session_version, before.session_version + 1)

    async def test_existing_account_becomes_an_active_administrator(self):
        await self.add_user(nip=NIP, role="pegawai", is_active=False, password=hash_password("sandi-lama-1"))
        self.assertEqual(await self.apply(), "updated")
        admin = await self.user(NIP)
        self.assertEqual((admin.role, admin.is_active, admin.nama), ("Admin", True, "Admin Dari Env"))
        self.assertTrue(verify_password(PASSWORD, admin.password))
        self.assertEqual(admin.session_version, 1)
        # The log can say exactly what was overwritten, without any value.
        self.assertEqual(
            self.last_details, ("sandi diganti", "dijadikan Admin", "diaktifkan kembali", "nama diganti")
        )

    async def test_old_row_with_empty_columns_is_repaired(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO pegawai (nama, nip, password, role, session_version, is_active, is_online) "
                f"VALUES ('Baris Lama', '{NIP}', '', '', 0, 1, 0)"
            )
        self.assertEqual(await self.apply(), "updated")
        admin = await self.user(NIP)
        self.assertEqual(admin.role, "Admin")
        self.assertTrue(verify_password(PASSWORD, admin.password))

    async def test_same_password_in_old_plain_format_is_rehashed_without_ending_sessions(self):
        await self.add_user(nip=NIP, role="admin", nama="Admin Dari Env", password=PASSWORD)
        self.assertEqual(await self.apply(), "updated")
        admin = await self.user(NIP)
        self.assertTrue(admin.password.startswith("pbkdf2_sha256$"))
        self.assertEqual((admin.role, admin.session_version), ("admin", 0))

    async def test_unchanged_account_is_not_rewritten(self):
        await self.apply()
        stored = (await self.user(NIP)).password
        self.assertEqual(await self.apply(), "unchanged")
        self.assertEqual((await self.user(NIP)).password, stored)


class SyncAtStartTests(DatabaseCase):
    async def sync(self, **kwargs) -> str:
        kwargs.setdefault("session_factory", self.sessions)
        kwargs.setdefault("delay_seconds", 0)
        return await sync_admin_from_env(**kwargs)

    async def test_existing_database_follows_env_on_every_start(self):
        # A database seeded earlier with the public demo administrator.
        await self.add_user(nip=DEMO_ADMIN_NIP, role="admin", password=hash_password("admin123"))
        with admin_env(ENV_TEXT), self.assertLogs("ptp_kpu.bootstrap_admin", "INFO") as logs:
            self.assertEqual(await self.sync(), "created")
            self.assertEqual(await self.sync(), "unchanged")
        self.assertTrue(verify_password(PASSWORD, (await self.user(NIP)).password))
        with admin_env(ENV_TEXT.replace(PASSWORD, NEW_PASSWORD)), self.assertLogs(
            "ptp_kpu.bootstrap_admin", "INFO"
        ) as more_logs:
            self.assertEqual(await self.sync(), "updated")
        self.assertTrue(verify_password(NEW_PASSWORD, (await self.user(NIP)).password))
        output = "\n".join(logs.output + more_logs.output)
        self.assertNotIn(PASSWORD, output)
        self.assertNotIn(NEW_PASSWORD, output)
        self.assertNotIn(NIP, output)
        # Every start leaves a visible line, and the update says what was overwritten.
        self.assertTrue(all(line.startswith("WARNING") for line in logs.output + more_logs.output))
        self.assertIn("sudah sesuai .env", "\n".join(logs.output))
        self.assertIn("sandi diganti", "\n".join(more_logs.output))
        # .env manages one account only: the other ways in are pointed out, never changed.
        self.assertIn("1 akun Admin aktif lain", logs.output[1])
        self.assertEqual(sum("admin demo" in line for line in logs.output), 2)
        demo = await self.user(DEMO_ADMIN_NIP)
        self.assertTrue(demo.is_active and verify_password("admin123", demo.password))

    async def test_env_without_password_leaves_the_database_alone(self):
        stored = hash_password("diatur-di-aplikasi")
        await self.add_user(nip=NIP, role="Admin", password=stored)
        with admin_env(f"BOOTSTRAP_ADMIN_NIP={NIP}\n"), self.assertLogs(
            "ptp_kpu.bootstrap_admin", "WARNING"
        ) as logs:
            self.assertEqual(await self.sync(), "not_configured")
        self.assertIn("tidak dikelola dari .env", logs.output[0])
        self.assertEqual((await self.user(NIP)).password, stored)

    async def test_account_created_by_another_process_at_the_same_moment_is_applied_again(self):
        from sqlalchemy.exc import IntegrityError

        real, calls = bootstrap_admin.ensure_admin, []

        async def collide_once(session, config):
            calls.append(1)
            if len(calls) == 1:
                raise IntegrityError("INSERT INTO pegawai", {}, Exception("Duplicate entry"))
            return await real(session, config)

        with admin_env(ENV_TEXT), mock.patch.object(bootstrap_admin, "ensure_admin", collide_once), self.assertLogs(
            "ptp_kpu.bootstrap_admin", "WARNING"
        ):
            self.assertEqual(await self.sync(), "created")
        self.assertEqual(len(calls), 2)

    async def test_database_error_is_reported_without_nip_or_hash_and_never_raises(self):
        from sqlalchemy.exc import IntegrityError

        async def always_fails(session, config):
            raise IntegrityError(
                "INSERT INTO pegawai (nip, password) VALUES (?, ?)",
                {"nip": config.nip, "password": hash_password(config.password)},
                Exception(f"Duplicate entry '{config.nip}' for key 'pegawai.nip'"),
            )

        with admin_env(ENV_TEXT), mock.patch.object(bootstrap_admin, "ensure_admin", always_fails), self.assertLogs(
            "ptp_kpu.bootstrap_admin", "ERROR"
        ) as logs:
            self.assertEqual(await self.sync(), "failed")
        output = "\n".join(logs.output)
        self.assertIn("Duplicate entry", output)
        for secret in (NIP, PASSWORD, "pbkdf2_sha256"):
            self.assertNotIn(secret, output)

    async def test_database_from_before_the_is_online_column_still_works(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE pegawai DROP COLUMN is_online")
        with admin_env(ENV_TEXT), self.assertLogs("ptp_kpu.bootstrap_admin", "WARNING"):
            self.assertEqual(await self.sync(), "created")
        self.assertTrue((await self.user(NIP)).is_active)

    async def test_wrong_env_value_is_reported_and_never_raises(self):
        with admin_env(f"BOOTSTRAP_ADMIN_NIP=admin\nBOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n"):
            with self.assertLogs("ptp_kpu.bootstrap_admin", "ERROR") as logs:
                self.assertEqual(await self.sync(), "invalid_config")
        self.assertNotIn(PASSWORD, "\n".join(logs.output))
        self.assertIsNone(await self.user("admin"))

    async def test_database_without_tables_is_reported(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        with admin_env(ENV_TEXT), self.assertLogs("ptp_kpu.bootstrap_admin", "ERROR"):
            self.assertEqual(await self.sync(), "database_not_initialised")

    async def test_waits_for_a_database_that_is_still_starting(self):
        calls = {"count": 0}

        def flaky_factory():
            calls["count"] += 1
            if calls["count"] <= 2:
                raise ConnectionRefusedError("database is starting")
            return self.sessions()

        with admin_env(ENV_TEXT), self.assertLogs("ptp_kpu.bootstrap_admin", "INFO"):
            self.assertEqual(await self.sync(session_factory=flaky_factory, attempts=5), "created")
        self.assertIsNotNone(await self.user(NIP))

    async def test_unreachable_database_gives_up_without_raising(self):
        def dead_factory():
            raise ConnectionRefusedError("database is down")

        with admin_env(ENV_TEXT), self.assertLogs("ptp_kpu.bootstrap_admin", "ERROR"):
            self.assertEqual(await self.sync(session_factory=dead_factory, attempts=2), "database_unreachable")

    async def test_backend_start_applies_env_and_login_accepts_it(self):
        from fastapi import HTTPException

        import app.main as main_module
        from app.api.v1.endpoints.auth import LoginRequest, login

        await self.add_user(nip=NIP, role="admin", password=hash_password("sandi-lama-di-database"))
        self.assertIn(main_module.apply_env_admin, main_module.app.router.on_startup)

        # The start-up handler of the real application, pointed at the test database.
        with admin_env(ENV_TEXT), mock.patch.object(db_module, "AsyncSessionLocal", self.sessions), self.assertLogs(
            "ptp_kpu.bootstrap_admin", "WARNING"
        ):
            await main_module.apply_env_admin()
            await asyncio.gather(*list(main_module._background_tasks))

        # The function behind POST /api/v1/auth/login.
        async with self.sessions() as db:
            accepted = await login(LoginRequest(nip=NIP, password=PASSWORD), db)
        self.assertEqual((accepted.user.nip, accepted.user.role), (NIP, "Admin"))
        self.assertTrue(accepted.access_token)
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as rejected:
                await login(LoginRequest(nip=NIP, password="sandi-lama-di-database"), db)
        self.assertEqual(rejected.exception.status_code, 401)


class BootstrapScriptTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_database_gets_the_administrator_from_the_env_file(self):
        import bootstrap

        with tempfile.TemporaryDirectory() as folder:
            engine = create_async_engine("sqlite+aiosqlite:///" + (Path(folder) / "new.db").as_posix())
            sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession, autoflush=False)
            try:
                with admin_env(ENV_TEXT), mock.patch.object(bootstrap, "engine", engine), mock.patch.object(
                    bootstrap, "AsyncSessionLocal", sessions
                ), contextlib.redirect_stdout(io.StringIO()):
                    await bootstrap.main()
                async with sessions() as db:
                    people = (await db.scalars(select(Pegawai))).all()
                    section = await db.get(Bagian, people[0].id_bagian)
            finally:
                await engine.dispose()
        self.assertEqual([(p.nip, p.nama, p.role, p.is_active) for p in people], [(NIP, "Admin Dari Env", "Admin", True)])
        self.assertTrue(verify_password(PASSWORD, people[0].password))
        self.assertEqual(section.kode_bagian, "ADMIN")

    def test_missing_values_stop_with_a_clear_message_when_nobody_can_answer(self):
        import bootstrap

        with admin_env(""), mock.patch.object(bootstrap.sys, "stdin", io.StringIO("")):
            with self.assertRaises(AdminConfigError) as raised:
                bootstrap.read_admin()
        self.assertIn("BOOTSTRAP_ADMIN_PASSWORD", str(raised.exception))

    def test_values_that_cannot_log_in_stop_bootstrap(self):
        import bootstrap

        with admin_env(f"BOOTSTRAP_ADMIN_NIP=admin\nBOOTSTRAP_ADMIN_PASSWORD={PASSWORD}\n"):
            with self.assertRaises(AdminConfigError):
                bootstrap.read_admin()

    def test_terminal_that_cannot_answer_gets_the_same_clear_message(self):
        import bootstrap

        class SilentTerminal(io.StringIO):  # like input redirected from NUL on Windows
            def isatty(self):
                return True

        for stdin in (SilentTerminal(""), None):
            with self.subTest(stdin=type(stdin).__name__), admin_env(""), mock.patch.object(
                bootstrap.sys, "stdin", stdin
            ), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(AdminConfigError) as raised:
                    bootstrap.read_admin()
                self.assertIn("BOOTSTRAP_ADMIN_NIP", str(raised.exception))

    async def test_database_that_already_has_tables_is_refused_and_left_alone(self):
        import bootstrap

        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession, autoflush=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        dispose = mock.AsyncMock()  # keep the in-memory database alive for the check below
        try:
            with admin_env(ENV_TEXT), mock.patch.object(bootstrap, "engine", engine), mock.patch.object(
                bootstrap, "AsyncSessionLocal", sessions
            ), mock.patch.object(type(engine), "dispose", dispose):
                with self.assertRaises(RuntimeError) as raised:
                    await bootstrap.main()
            self.assertIn("EMPTY database", str(raised.exception))
            async with sessions() as db:
                self.assertEqual((await db.scalars(select(Pegawai))).all(), [])
        finally:
            await engine.dispose()


class DevelopmentSeederTests(DatabaseCase):
    async def create_tables(self):
        pass  # the seeder creates them

    async def seed(self):
        import setup_local_database as seeder

        with mock.patch.object(seeder, "engine", self.engine), mock.patch.object(
            seeder, "AsyncSessionLocal", self.sessions
        ), mock.patch.object(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:"), contextlib.redirect_stdout(
            io.StringIO()
        ):
            self.assertTrue(await seeder.run_setup())

    async def test_seeder_uses_the_env_administrator_instead_of_the_hardcoded_one(self):
        with admin_env(ENV_TEXT):
            await self.seed()
        admin = await self.user(NIP)
        self.assertEqual(admin.nama, "Admin Dari Env")
        self.assertTrue(verify_password(PASSWORD, admin.password))
        self.assertFalse(verify_password("admin123", admin.password))
        self.assertIsNone(await self.user(DEMO_ADMIN_NIP))
        # A later run with a new password in .env updates the existing account.
        with admin_env(ENV_TEXT.replace(PASSWORD, NEW_PASSWORD)):
            await self.seed()
        self.assertTrue(verify_password(NEW_PASSWORD, (await self.user(NIP)).password))

    async def test_seeder_keeps_the_demo_administrator_when_env_has_none(self):
        with admin_env(""):
            await self.seed()
        self.assertTrue(verify_password("admin123", (await self.user(DEMO_ADMIN_NIP)).password))
        self.assertIsNone(await self.user(NIP))


if __name__ == "__main__":
    unittest.main()
