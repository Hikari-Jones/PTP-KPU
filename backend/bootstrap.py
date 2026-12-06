"""Initialize a provisioned EMPTY database with one administrator, no demo data.

The administrator comes from BOOTSTRAP_ADMIN_NIP, BOOTSTRAP_ADMIN_NAME and
BOOTSTRAP_ADMIN_PASSWORD: the real environment first (Docker), then the .env file.
Missing values are asked for only when the script runs in an interactive terminal.
"""
import asyncio
import getpass
import sys
from sqlalchemy import inspect
from app.core.bootstrap_admin import (
    AdminConfig, AdminConfigError, ensure_admin, read_admin_env, validate_admin_config,
)
from app.core.database import engine, Base, AsyncSessionLocal
import app.models

MISSING = 'Set BOOTSTRAP_ADMIN_NIP, BOOTSTRAP_ADMIN_NAME and BOOTSTRAP_ADMIN_PASSWORD in .env'
NEXT_STEP = ('Correct .env, then start again. With Docker run '
             '"docker compose -f docker-compose.production.yml up -d" again; "restart" keeps the old values.')


def read_admin() -> AdminConfig:
    nip, name, password = read_admin_env()
    if not (nip and password):
        if sys.stdin is None or not sys.stdin.isatty():
            raise AdminConfigError(MISSING)
        try:
            nip = nip or input('Administrator NIP (18 digits): ')
            name = name or input('Administrator name: ')
            password = password or getpass.getpass('Administrator password (8+ characters): ')
        except EOFError:
            # A terminal that cannot answer (for example input redirected from NUL on Windows).
            raise AdminConfigError(MISSING) from None
    return validate_admin_config(nip, name, password)


async def main():
    admin = read_admin()
    try:
        async with engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                raise RuntimeError(
                    'Bootstrap requires an EMPTY database. On an existing installation the backend '
                    'applies BOOTSTRAP_ADMIN_* from .env by itself when it starts; use '
                    'upgrade_operations.py for schema upgrades.')
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSessionLocal() as db:
            await ensure_admin(db, admin)
            from app.core.reference_data import ensure_reference_data, ensure_subbagian_master
            await ensure_reference_data(db)
            await ensure_subbagian_master(db)
            await db.commit()
        print('Created one administrator and the official reference data (archive classifications, '
              'letter types). No sample users, letters or financial transactions were inserted.')
    finally:
        await engine.dispose()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except AdminConfigError as exc:
        raise SystemExit(f'bootstrap.py: {exc}. {NEXT_STEP}') from None
