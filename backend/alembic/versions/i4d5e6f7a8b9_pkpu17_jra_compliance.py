"""PKPU 17/2023 JRA compliance columns for kode_klasifikasi_arsip and dokumen_arsip

Revision ID: i4d5e6f7a8b9
Revises: a1b2c3d4e5f7, h3c4d5e6f7a8
Create Date: 2026-12-02 00:10:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "i4d5e6f7a8b9"
down_revision: Union[str, Sequence[str], None] = ("a1b2c3d4e5f7", "h3c4d5e6f7a8")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "kode_klasifikasi_arsip" in tables:
        klas_cols = {c["name"] for c in inspector.get_columns("kode_klasifikasi_arsip")}
        if "retensi_aktif_bulan" not in klas_cols:
            op.add_column(
                "kode_klasifikasi_arsip",
                sa.Column("retensi_aktif_bulan", sa.Integer(), server_default="0", nullable=False),
            )
        if "default_nasib_akhir" not in klas_cols:
            op.add_column(
                "kode_klasifikasi_arsip",
                sa.Column("default_nasib_akhir", sa.String(length=30), server_default="musnah", nullable=False),
            )
        if "pemicu_retensi" not in klas_cols:
            op.add_column(
                "kode_klasifikasi_arsip",
                sa.Column("pemicu_retensi", sa.String(length=255), nullable=True),
            )
        if "wajib_arsip_digital_musnah" not in klas_cols:
            op.add_column(
                "kode_klasifikasi_arsip",
                sa.Column("wajib_arsip_digital_musnah", sa.Boolean(), server_default="0", nullable=False),
            )

    if "dokumen_arsip" in tables:
        arsip_cols = {c["name"] for c in inspector.get_columns("dokumen_arsip")}
        arsip_idxs = {idx["name"] for idx in inspector.get_indexes("dokumen_arsip")}
        if "tanggal_mulai_retensi" not in arsip_cols:
            op.add_column(
                "dokumen_arsip",
                sa.Column("tanggal_mulai_retensi", sa.Date(), nullable=True),
            )
        if "ix_dokumen_arsip_tanggal_mulai_retensi" not in arsip_idxs:
            op.create_index(
                "ix_dokumen_arsip_tanggal_mulai_retensi",
                "dokumen_arsip",
                ["tanggal_mulai_retensi"],
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "dokumen_arsip" in tables:
        arsip_cols = {c["name"] for c in inspector.get_columns("dokumen_arsip")}
        arsip_idxs = {idx["name"] for idx in inspector.get_indexes("dokumen_arsip")}
        if "ix_dokumen_arsip_tanggal_mulai_retensi" in arsip_idxs:
            op.drop_index("ix_dokumen_arsip_tanggal_mulai_retensi", table_name="dokumen_arsip")
        if "tanggal_mulai_retensi" in arsip_cols:
            op.drop_column("dokumen_arsip", "tanggal_mulai_retensi")

    if "kode_klasifikasi_arsip" in tables:
        klas_cols = {c["name"] for c in inspector.get_columns("kode_klasifikasi_arsip")}
        for col_name in (
            "wajib_arsip_digital_musnah",
            "pemicu_retensi",
            "default_nasib_akhir",
            "retensi_aktif_bulan",
        ):
            if col_name in klas_cols:
                op.drop_column("kode_klasifikasi_arsip", col_name)
