#!/usr/bin/env python
"""Dump the throwaway evaluation database (evaluate_readiness.build_seeded_engine) as text.

The dump is the ground truth the new benchmark questions and their references are written
from. KIRANA is not involved: rows are read with plain SQL on the SQLite engine. The
password and extracted_text columns are left out (their existence is noted).

    python dump_seed.py            -> seed_dump.txt
    python dump_seed.py --visible  -> also prints what kirana_db.run_query returns to the
                                      non-admin test user for a few tables (the application's
                                      own permission layer, no model involved)
"""
import sys

sys.dont_write_bytecode = True

import asyncio
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN_DIR = HERE.parent
READINESS_DIR = RUN_DIR.parent
BACKEND_DIR = RUN_DIR.parents[2]

os.environ["SECRET_KEY"] = "readiness-eval-only-secret-key-not-for-prod-1234567890"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for path in (READINESS_DIR, BACKEND_DIR, BACKEND_DIR / "kirana-llm"):
    sys.path.insert(0, str(path))

SKIP_COLUMNS = {"password", "extracted_text", "content", "isi_surat"}


async def main() -> None:
    from sqlalchemy import text
    from unittest.mock import patch

    import evaluate_readiness as er

    engine, users = await er.build_seeded_engine()
    lines = []
    async with engine.connect() as conn:
        tables = [r[0] for r in (await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"))).all()]
        for table in tables:
            count = (await conn.execute(text(f'SELECT COUNT(*) FROM "{table}"'))).scalar_one()
            if not count:
                lines.append(f"## {table}: 0 rows")
                continue
            result = await conn.execute(text(f'SELECT * FROM "{table}"'))
            columns = list(result.keys())
            lines.append(f"## {table}: {count} rows")
            skipped = [c for c in columns if c in SKIP_COLUMNS]
            if skipped:
                lines.append(f"(columns not shown: {', '.join(skipped)})")
            for row in result.all():
                cells = [f"{c}={v!r}" for c, v in zip(columns, row) if c not in SKIP_COLUMNS and v is not None]
                lines.append("- " + "; ".join(cells))
    (HERE / "seed_dump.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"seed_dump.txt: {len(lines)} lines")

    if "--visible" in sys.argv:
        from app.services import kirana_db
        probes = [
            "SELECT nama_dokumen, nomor_dokumen, hak_akses FROM dokumen_arsip",
            "SELECT kind, number, subject, status FROM workflow_letter",
            "SELECT nomor_tugas, tempat_tugas FROM surat_tugas",
            "SELECT nama, jabatan, role FROM pegawai",
            "SELECT kode_akun, nama_akun FROM akun_anggaran",
            "SELECT nomor_dokumen, jumlah_realisasi, status FROM realisasi_anggaran",
            "SELECT nomor_surat, perihal, status FROM surat_keluar",
            "SELECT nomor_revisi, pagu_sebelum, pagu_sesudah FROM revisi_anggaran",
        ]
        with patch.object(kirana_db, "engine", engine):
            for role in ("admin", "staff_teknis"):
                print(f"===== visible to {role}")
                for sql in probes:
                    out = await kirana_db.run_query(sql, user=users[role])
                    print(f"--- {sql}\n{out}")
    await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
