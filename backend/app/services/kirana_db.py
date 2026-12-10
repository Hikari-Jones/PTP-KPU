"""Read-only database access for the KIRANA chatbot.

The model writes a SQL query; this module decides whether it may run. Only a
single SELECT over an allow-list of tables is accepted, sensitive columns are
blocked, safe MySQL 8.0 / dialect normalizations are applied to the AST, the
query runs inside a read-only transaction with a time limit, and the result is
capped in rows and size before it goes back to the model.
"""

import asyncio
import logging
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, List, Set

from sqlalchemy import text

from app.core.database import Base, engine

logger = logging.getLogger(__name__)

MAX_ROWS = 40
MAX_CELL_CHARS = 300
MAX_RESULT_CHARS = 6000
QUERY_TIMEOUT_SECONDS = 15

# Tables the chatbot may read. Chat logs and anything not listed are off-limits.
ALLOWED_TABLES = {
    "workflow_letter",
    "bagian",
    "pegawai",
    "kode_klasifikasi_arsip",
    "jenis_surat",
    "penomoran_sequence",
    "surat_keluar",
    "surat_tugas",
    "surat_tugas_pelaksana",
    "riwayat_status_surat",
    "disposisi",
    "dokumen_arsip",
    "tahun_anggaran",
    "akun_anggaran",
    "pagu_anggaran",
    "revisi_anggaran",
    "realisasi_anggaran",
}

# Columns that must never reach the model, whatever the query looks like.
BLOCKED_COLUMNS = {
    "password",
    "session_version",
    "file_path",
    "path_file",
    "bukti_file_path",
    "bukti_file_nama",
    "relative_path",
    "stored_name",
    "hapus_alasan",
    "hapus_catatan_admin",
    "extracted_text",
    "participant_tokens",
    "legal_hold_alasan",
}

# Virtual columns injected by _scoped_relation() so hints & AST normalizer know about them.
_VIRTUAL_COLUMNS = {
    "pagu_anggaran": ("tahun", "status_tahun"),
    "realisasi_anggaran": ("tahun",),
}

_TABLES_WITH_TAHUN = {
    "tahun_anggaran",
    "pagu_anggaran",
    "realisasi_anggaran",
    "surat_keluar",
    "penomoran_sequence",
}

_TABLES_WITH_STATUS = {
    "tahun_anggaran",
    "akun_anggaran",
    "realisasi_anggaran",
    "workflow_letter",
    "surat_keluar",
    "disposisi",
}

_REALISASI_STATUS_VALUES = {"draft", "submitted", "verified", "rejected"}

# No readable table has a column called just `tanggal`, yet the 3B model writes
# "ORDER BY tanggal DESC" for "terbaru". The word is mapped to the date column of the table.
_DATE_COLUMN = {
    "workflow_letter": "date",
    "dokumen_arsip": "tanggal_dokumen",
    "surat_keluar": "tanggal_surat",
    "surat_tugas": "tanggal_mulai",
    "disposisi": "tanggal_disposisi",
    "riwayat_status_surat": "waktu",
    "revisi_anggaran": "tanggal_revisi",
    "realisasi_anggaran": "tanggal_transaksi",
}

# Free-text names and titles. The 3B model sometimes compares them with "=" although the
# user gave only part of the name ("nama_bagian = 'Hukum'" finds nothing when the unit is
# called "Subbagian Hukum"), and then reports that no data exists. In a WHERE clause such
# a comparison is run as LIKE '%...%'. Codes, numbers and state columns stay exact.
_NAME_COLUMNS = {
    "nama_bagian", "nama", "jabatan", "nama_dokumen", "subject", "perihal", "sender", "recipient",
    "tujuan_surat", "nama_akun", "nama_klasifikasi", "tempat_tugas",
}

# Values the 3B model writes in a comparison although the database stores another encoding:
# a word for a 0/1 flag ("arsip_vital = 'vital'", "legal_hold = 'ya'") or the Indonesian word
# for a state that is stored as an English code ("status = 'disetujui'" for 'approved'). Such
# a comparison matches nothing, and the model then reports that no data exists. The literal
# is replaced by the stored value; any other literal is left as written.
_FLAG_TRUE = {"1", "true", "ya", "iya", "yes", "y", "benar"}
_FLAG_FALSE = {"0", "false", "tidak", "no", "n", "bukan"}
_FLAG_COLUMNS = {
    "arsip_vital": ({"vital", "arsip vital"}, set()),
    "legal_hold": ({"legal hold", "legal_hold", "hold", "ditahan"}, set()),
    "is_koreksi": ({"koreksi", "sspb"}, set()),
    "is_active": ({"aktif", "active"}, {"nonaktif", "non-aktif", "tidak aktif", "inactive"}),
    "is_online": ({"online"}, {"offline"}),
    "wajib_arsip_digital_musnah": (set(), set()),
}
_VALUE_SYNONYMS = {
    ("workflow_letter", "status"): {
        "draf": "draft", "konsep": "draft", "diajukan": "submitted", "menunggu": "submitted",
        "revisi": "revision", "direvisi": "revision", "disetujui": "approved",
        "terdaftar": "registered", "teregistrasi": "registered", "diregistrasi": "registered",
        "ditugaskan": "assigned", "didisposisi": "assigned", "didisposisikan": "assigned",
        "diteruskan": "assigned", "selesai": "completed", "tuntas": "completed",
        "diarsipkan": "archived", "terarsip": "archived", "arsip": "archived",
    },
    ("workflow_letter", "kind"): {
        "surat masuk": "masuk", "incoming": "masuk", "surat keluar": "keluar", "outgoing": "keluar",
    },
    ("realisasi_anggaran", "status"): {
        "draf": "draft", "konsep": "draft", "diajukan": "submitted", "menunggu verifikasi": "submitted",
        "terverifikasi": "verified", "diverifikasi": "verified", "sah": "verified",
        "ditolak": "rejected", "dikembalikan": "rejected",
    },
    ("tahun_anggaran", "status"): {"aktif": "active", "draf": "draft", "ditutup": "closed", "tutup": "closed"},
    ("akun_anggaran", "status"): {"aktif": "active", "nonaktif": "inactive", "tidak aktif": "inactive"},
    ("dokumen_arsip", "status_retensi"): {"siap susut": "siap_susut", "in-aktif": "inaktif", "tidak aktif": "inaktif"},
    ("dokumen_arsip", "hak_akses"): {"sangat rahasia": "sangat_rahasia", "public": "publik"},
}

# Columns returned when the outermost SELECT asks for every column (`*`) of a wide
# table. Technical columns (ids, hashes, soft-delete bookkeeping, row timestamps) are
# left out: with 30+ cells in one row the 3B model attached values to the wrong label
# when it summarised the row. A query may still name any readable column explicitly.
_STAR_COLUMNS = {
    "dokumen_arsip": (
        "nomor_dokumen", "nama_dokumen", "kategori", "sub_kategori", "tanggal_dokumen",
        "hak_akses", "status_retensi", "nasib_akhir", "tanggal_mulai_retensi",
        "tanggal_retensi_aktif", "tanggal_retensi_inaktif", "arsip_vital", "legal_hold",
        "lokasi_fisik", "nomor_berkas", "sumber_modul",
    ),
    "workflow_letter": (
        "kind", "number", "nomor_agenda", "subject", "sender", "recipient",
        "sifat_surat", "date", "batas_waktu", "status",
    ),
    "surat_keluar": (
        "nomor_surat", "perihal", "tujuan_surat", "sifat_surat", "penandatangan_nama",
        "penandatangan_jabatan", "status", "tanggal_surat", "tanggal_terbit",
    ),
    "realisasi_anggaran": (
        "nomor_dokumen", "tanggal_transaksi", "tahun", "uraian_kegiatan", "jumlah_realisasi",
        "mekanisme_bayar", "jenis_dokumen_bayar", "nomor_sp2d", "penerima_pembayaran",
        "potongan_pajak", "status", "periode",
    ),
    "pagu_anggaran": (
        "tahun", "status_tahun", "id_akun_anggaran", "pagu_awal", "pagu_aktif", "pagu_blokir",
        "rpd_triwulan_1", "rpd_triwulan_2", "rpd_triwulan_3", "rpd_triwulan_4",
        "nomor_sk", "tanggal_sk", "keterangan",
    ),
}

# Unit of numeric columns whose bare number is ambiguous. It is written next to the
# value, so neither the model nor a reader has to guess it (a bare file size of 971
# was once reported as "971 KB").
_CELL_UNITS = {"ukuran_file": "byte", "bukti_file_ukuran": "byte"}

# A result with at least this many columns and at most this many rows is handed to the
# model as labelled records instead of a pipe-separated table (see as_labelled_records).
RECORD_LAYOUT_MIN_COLUMNS = 5
RECORD_LAYOUT_MAX_ROWS = 6

_BLOCKED_WORDS = re.compile(
    r"\b(load_file|outfile|dumpfile|sleep|benchmark|get_lock|release_lock|"
    r"information_schema|performance_schema|mysql\s*\.)",
    re.IGNORECASE,
)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Compact description of the schema given to the model.
SCHEMA_DOC = """\
workflow_letter(id PK, kind ['masuk','keluar'], subject [perihal], sender, recipient, number [nomor surat], nomor_agenda, sifat_surat, batas_waktu DATE, id_klasifikasi FK kode_klasifikasi_arsip, content [isi surat], date DATE, status ['draft','submitted','revision','approved','registered','assigned','completed','archived'], owner_id FK pegawai, assignee_id FK pegawai NULL, version)
bagian(id_bagian PK, kode_bagian, nama_bagian)
pegawai(id_pegawai PK, id_bagian FK bagian, nama, nip, jabatan, role)
kode_klasifikasi_arsip(id_klasifikasi PK, kode_klasifikasi, nama_klasifikasi, kategori_utama, deskripsi, retensi_aktif_tahun, retensi_aktif_bulan, retensi_inaktif_tahun, default_nasib_akhir ['musnah','permanen'], pemicu_retensi, wajib_arsip_digital_musnah, hak_akses)
jenis_surat(id_jenis_surat PK, kode_jenis, nama_jenis, format_nomor)
penomoran_sequence(id_sequence PK, tahun, id_jenis_surat FK jenis_surat, id_bagian FK bagian, last_number)
surat_keluar(id_surat_keluar PK, id_pegawai FK pegawai [pembuat], id_bagian FK bagian, id_klasifikasi FK kode_klasifikasi_arsip, id_jenis_surat FK jenis_surat, nomor_surat, nomor_urut, tahun, bulan_romawi, sifat_surat, lampiran, perihal, tujuan_surat, isi_surat, tembusan, penandatangan_nama, penandatangan_jabatan, status ['draft','menunggu_persetujuan','revisi','disetujui','terbit','diarsipkan'], tanggal_surat DATE, tanggal_terbit DATETIME, created_at)
surat_tugas(id_surat_tugas PK, id_surat_keluar FK surat_keluar, nomor_tugas, dasar_tugas, maksud_tugas, tempat_tugas, tanggal_mulai DATE, tanggal_selesai DATE, beban_anggaran, id_pagu FK pagu_anggaran)
surat_tugas_pelaksana(id_pelaksana PK, id_surat_tugas FK surat_tugas, id_pegawai FK pegawai, peran_tugas)
riwayat_status_surat(id_riwayat PK, id_surat_keluar FK surat_keluar, id_pegawai FK pegawai, status_lama, status_baru, catatan, waktu DATETIME)
disposisi(id_disposisi PK, id_surat_keluar FK surat_keluar, id_pegawai FK pegawai [penerima], instruksi, tanggal_disposisi DATE)
dokumen_arsip(id_dokumen PK, id_surat_keluar FK surat_keluar NULL, id_klasifikasi FK kode_klasifikasi_arsip, id_pegawai FK pegawai [pengunggah], nama_dokumen, nomor_dokumen, kategori, event, tanggal_dokumen DATE, tanggal_mulai_retensi DATE NULL, ukuran_file, hak_akses ['biasa','internal','publik','terbatas','rahasia','sangat_rahasia'], status_retensi ['aktif','inaktif','siap_susut','disusutkan'], nasib_akhir ['musnah','permanen'], tanggal_retensi_aktif DATE, tanggal_retensi_inaktif DATE, arsip_vital, legal_hold, lokasi_fisik, nomor_berkas, versi_dokumen, status_hapus [0=aktif, 1=di tempat sampah], sumber_modul ['arsip','surat','realisasi'], sub_kategori [Surat Masuk/Surat Keluar/Surat Tugas atau akun], created_at)
tahun_anggaran(id_tahun_anggaran PK, tahun, status ['draft','active','closed'], tanggal_mulai, tanggal_selesai, deskripsi)
akun_anggaran(id_akun_anggaran PK, id_bagian FK bagian, kode_akun, nama_akun, total_pagu, jenis_belanja, program, sub_program, status ['active','inactive'])
pagu_anggaran(id_pagu PK, id_tahun_anggaran FK tahun_anggaran, tahun [tahun anggaran, mis. 2026], status_tahun ['draft','active','closed'], id_akun_anggaran FK akun_anggaran, pagu_awal, pagu_aktif [pagu yang berlaku sekarang], pagu_blokir [pagu diblokir/self-blocking], rpd_triwulan_1, rpd_triwulan_2, rpd_triwulan_3, rpd_triwulan_4, nomor_sk, tanggal_sk, keterangan)
revisi_anggaran(id_revisi PK, id_pagu FK pagu_anggaran, id_pegawai FK pegawai, nomor_revisi, jenis_revisi ['DIPA','POK'], batch_kode, tanggal_revisi DATE, pagu_sebelum, pagu_sesudah, alasan_revisi)
realisasi_anggaran(id_realisasi PK, id_pagu FK pagu_anggaran, tahun [tahun anggaran, mis. 2026], id_akun_anggaran FK akun_anggaran, id_pegawai FK pegawai [penginput], id_verifier FK pegawai, tanggal_transaksi DATE, nomor_dokumen, uraian_kegiatan, jumlah_realisasi, mekanisme_bayar ['UP','TUP','GUP','LS'], jenis_dokumen_bayar ['SPBy','SPP','SPM','SP2D','Kuitansi','SSPB'], nomor_sp2d, penerima_pembayaran, potongan_pajak, is_koreksi, status ['draft','submitted','verified','rejected'], periode, catatan_verifikasi, verified_at)"""


class QueryRejected(ValueError):
    """The query is not allowed to run. The message is shown to the model."""


def _dialect() -> str:
    name = engine.dialect.name
    return name if name in ("mysql", "sqlite", "postgresql") else "mysql"


def _collect_non_agg_columns(node, exp) -> list:
    """Return bare Column nodes inside `node` outside AggFunc/Subquery/Select/Window."""
    cols = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (exp.AggFunc, exp.Subquery, exp.Select, exp.Union, exp.Window)):
            continue
        if isinstance(cur, exp.Column):
            cols.append(cur)
            continue
        for child in cur.iter_expressions():
            stack.append(child)
    return cols


def _normalize_literal_values(tree) -> None:
    """Rewrite compared literals to the value the database stores (see _FLAG_COLUMNS, _VALUE_SYNONYMS)."""
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    def compared_literals(col):
        parent = col.parent
        if isinstance(parent, (exp.EQ, exp.NEQ)):
            other = parent.expression if parent.this is col else parent.this
            return [other] if isinstance(other, exp.Literal) and other.is_string else []
        if isinstance(parent, exp.In) and parent.this is col:
            return [e for e in (parent.expressions or []) if isinstance(e, exp.Literal) and e.is_string]
        return []

    for scope in traverse_scope(tree):
        alias_to_table = {
            alias.lower(): source.name.lower()
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table)
        }
        for col in scope.columns:
            name = col.name.lower()
            literals = compared_literals(col)
            if not literals:
                continue
            if name in _FLAG_COLUMNS:
                extra_true, extra_false = _FLAG_COLUMNS[name]
                for lit in literals:
                    word = " ".join(str(lit.this).lower().split())
                    if word in _FLAG_TRUE or word in extra_true:
                        lit.replace(exp.Literal.number(1))
                    elif word in _FLAG_FALSE or word in extra_false:
                        lit.replace(exp.Literal.number(0))
                continue
            if col.table:
                owner = alias_to_table.get(col.table.lower())
            else:
                owners = [t for t in set(alias_to_table.values()) if name in _readable_columns(t)]
                owner = owners[0] if len(owners) == 1 else None
            synonyms = _VALUE_SYNONYMS.get((owner or "", name))
            if synonyms:
                for lit in literals:
                    stored = synonyms.get(" ".join(str(lit.this).lower().split()))
                    if stored:
                        lit.replace(exp.Literal.string(stored))


def _normalize_ast(tree, dialect: str) -> None:
    """Apply safe, read-only AST fixes for common small-model MySQL 8.0 mistakes.

    Fixes:
    - PostgreSQL `ILIKE` -> `LIKE`
    - MySQL-incompatible `ORDER BY ... NULLS LAST/FIRST`
    - `pagu_anggaran.status` -> `pagu_anggaran.status_tahun`
    - Ambiguous unqualified `tahun` / `status` in budget JOINs
    - `=` on a free-text name column in WHERE -> `LIKE '%...%'`
    - A word compared with a 0/1 flag, or an Indonesian state word compared with a column
      that stores English codes -> the stored value
    - The non-existent column `tanggal` -> the date column of the table it is used on
    - `ORDER BY` on a single-row aggregate (an error under ONLY_FULL_GROUP_BY)
    - Missing non-aggregated columns in `GROUP BY` (MySQL 8.0 ONLY_FULL_GROUP_BY)
    """
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    # 1. Convert ILIKE -> LIKE (MySQL does not support ILIKE)
    for ilike in list(tree.find_all(exp.ILike)):
        ilike.replace(
            exp.Like(
                this=ilike.this,
                expression=ilike.expression,
                escape=ilike.args.get("escape"),
            )
        )

    # 2. Strip NULLS FIRST / NULLS LAST on MySQL
    if dialect == "mysql":
        for ordered in tree.find_all(exp.Ordered):
            if ordered.args.get("nulls_first") is not None:
                ordered.set("nulls_first", None)

    # 2b. WHERE name_column = 'text'  ->  WHERE name_column LIKE '%text%'
    try:
        for eq in list(tree.find_all(exp.EQ)):
            col, lit = eq.this, eq.expression
            if isinstance(col, exp.Literal) and isinstance(lit, exp.Column):
                col, lit = lit, col
            if not (isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string):
                continue
            value = str(lit.this)
            if col.name.lower() not in _NAME_COLUMNS or not value.strip() or "%" in value:
                continue
            if eq.find_ancestor(exp.Where) is None:  # JOIN ... ON conditions stay exact
                continue
            eq.replace(exp.Like(this=col.copy(), expression=exp.Literal.string(f"%{value}%")))
    except Exception:
        logger.debug("KIRANA name comparison normalization skipped", exc_info=True)

    # 2c. A word for a 0/1 flag, or the Indonesian word for a stored state code -> the stored value
    try:
        _normalize_literal_values(tree)
    except Exception:
        logger.debug("KIRANA literal value normalization skipped", exc_info=True)

    # 3. Disambiguate columns and map pagu_anggaran.status -> status_tahun per scope
    try:
        for scope in traverse_scope(tree):
            alias_to_table: dict[str, str] = {}
            table_to_alias: dict[str, str] = {}
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    tbl = source.name.lower()
                    alias_to_table[alias.lower()] = tbl
                    table_to_alias.setdefault(tbl, alias)

            if not alias_to_table:
                continue

            tahun_tables = [t for t in alias_to_table.values() if t in _TABLES_WITH_TAHUN]
            status_tables = [t for t in alias_to_table.values() if t in _TABLES_WITH_STATUS]

            preferred_tahun_alias = None
            for candidate in ("tahun_anggaran", "pagu_anggaran", "realisasi_anggaran", "surat_keluar", "penomoran_sequence"):
                if candidate in table_to_alias:
                    preferred_tahun_alias = table_to_alias[candidate]
                    break

            dated_tables = [t for t in alias_to_table.values() if t in _DATE_COLUMN]

            for col in scope.columns:
                col_name = col.name.lower()
                tbl_alias = col.table.lower() if col.table else ""

                # `tanggal` -> the date column of its table (only when the table is unambiguous)
                if col_name == "tanggal":
                    owner = alias_to_table.get(tbl_alias) if tbl_alias else (
                        dated_tables[0] if len(dated_tables) == 1 else None)
                    if owner in _DATE_COLUMN:
                        date_col = _DATE_COLUMN[owner]
                        parent = col.parent
                        if isinstance(parent, exp.Select) and col.arg_key == "expressions":
                            # A projected `tanggal` keeps that name as an alias, so an
                            # ORDER BY tanggal on the same query still resolves.
                            col.replace(exp.alias_(exp.column(date_col, table=col.table or None), "tanggal"))
                        else:
                            col.set("this", exp.to_identifier(date_col))
                    continue

                # pagu_anggaran.status -> pagu_anggaran.status_tahun
                if col_name == "status":
                    if tbl_alias and alias_to_table.get(tbl_alias) == "pagu_anggaran":
                        col.set("this", exp.to_identifier("status_tahun"))
                        continue
                    if not tbl_alias and set(alias_to_table.values()) == {"pagu_anggaran"}:
                        col.set("this", exp.to_identifier("status_tahun"))
                        continue

                # Ambiguous bare `tahun` across joined tables
                if not tbl_alias and col_name == "tahun" and len(tahun_tables) >= 2 and preferred_tahun_alias:
                    col.set("table", exp.to_identifier(preferred_tahun_alias))
                    continue

                # Ambiguous bare `status` when realisasi_anggaran is joined with akun_anggaran/tahun_anggaran
                if (
                    not tbl_alias
                    and col_name == "status"
                    and len(status_tables) >= 2
                    and "realisasi_anggaran" in table_to_alias
                ):
                    parent = col.parent
                    qualify_realisasi = False
                    if isinstance(parent, (exp.EQ, exp.NEQ)):
                        other = parent.expression if parent.this is col else parent.this
                        if isinstance(other, exp.Literal) and other.is_string:
                            if str(other.this).lower() in _REALISASI_STATUS_VALUES:
                                qualify_realisasi = True
                    elif isinstance(parent, exp.In):
                        literals = {
                            str(e.this).lower()
                            for e in (parent.expressions or [])
                            if isinstance(e, exp.Literal) and e.is_string
                        }
                        if literals and literals.issubset(_REALISASI_STATUS_VALUES):
                            qualify_realisasi = True
                    elif isinstance(parent, exp.Group):
                        qualify_realisasi = True
                    if qualify_realisasi:
                        col.set("table", exp.to_identifier(table_to_alias["realisasi_anggaran"]))
    except Exception:
        # Never block a valid query if scope disambiguation hits an exotic SQL shape.
        logger.debug("KIRANA AST disambiguation skipped for query shape", exc_info=True)

    # 4. A SELECT of aggregates only, without GROUP BY, returns one row: an ORDER BY on it has
    #    no effect in SQLite and is rejected by MySQL 8.0 (ONLY_FULL_GROUP_BY), so it is dropped.
    try:
        for select in tree.find_all(exp.Select):
            if select.args.get("group") is not None or select.args.get("order") is None or not select.expressions:
                continue
            projections = [p.unalias() if isinstance(p, exp.Alias) else p for p in select.expressions]
            if all(p.find(exp.AggFunc) is not None and not _collect_non_agg_columns(p, exp) for p in projections):
                select.set("order", None)
    except Exception:
        logger.debug("KIRANA single-row ORDER BY cleanup skipped", exc_info=True)

    # 5. Auto-complete missing non-aggregated SELECT columns into GROUP BY (MySQL ONLY_FULL_GROUP_BY)
    try:
        for select in tree.find_all(exp.Select):
            group = select.args.get("group")
            has_agg = False
            for proj in select.expressions:
                inner = proj.unalias() if isinstance(proj, exp.Alias) else proj
                # Check for top-level aggregate outside subqueries
                stack = [inner]
                while stack and not has_agg:
                    cur = stack.pop()
                    if isinstance(cur, (exp.Subquery, exp.Select, exp.Union, exp.Window)):
                        continue
                    if isinstance(cur, exp.AggFunc):
                        has_agg = True
                        break
                    for child in cur.iter_expressions():
                        stack.append(child)
                if has_agg:
                    break

            if group is None and not has_agg:
                continue

            existing_col_keys: Set[tuple[str, str]] = set()
            existing_bare_names: Set[str] = set()
            existing_sqls: Set[str] = set()
            if group is not None:
                for gexpr in group.expressions:
                    existing_sqls.add(gexpr.sql(dialect=dialect).lower())
                    if isinstance(gexpr, exp.Column):
                        existing_col_keys.add((gexpr.table.lower() if gexpr.table else "", gexpr.name.lower()))
                        existing_bare_names.add(gexpr.name.lower())

            missing_cols = []
            for proj in select.expressions:
                alias_name = proj.alias.lower() if isinstance(proj, exp.Alias) and proj.alias else ""
                inner = proj.unalias() if isinstance(proj, exp.Alias) else proj
                if alias_name and alias_name in existing_bare_names:
                    continue
                if inner.sql(dialect=dialect).lower() in existing_sqls:
                    continue
                for col in _collect_non_agg_columns(inner, exp):
                    key = (col.table.lower() if col.table else "", col.name.lower())
                    if key in existing_col_keys:
                        continue
                    if not col.table and col.name.lower() in existing_bare_names:
                        continue
                    if col.table and ("", col.name.lower()) in existing_col_keys:
                        continue
                    existing_col_keys.add(key)
                    existing_bare_names.add(col.name.lower())
                    missing_cols.append(col.copy())

            if missing_cols and (group is not None or has_agg):
                select.group_by(*missing_cols, copy=False)
    except Exception:
        logger.debug("KIRANA GROUP BY auto-completion skipped", exc_info=True)


def _readable_columns(name: str) -> Set[str]:
    """Real and virtual columns of an allowed table that a query may read."""
    import app.models.schema  # noqa: F401  (registers the tables on Base)
    import app.models.operations  # noqa: F401

    table = Base.metadata.tables.get(name)
    if table is None:
        return set()
    columns = {c.name.lower() for c in table.columns if c.name.lower() not in BLOCKED_COLUMNS}
    columns.update(_VIRTUAL_COLUMNS.get(name, ()))
    return columns


def _expand_star(tree) -> None:
    """Replace `*` in the outermost SELECT by the curated columns of wide tables.

    Only the outermost projection is touched, and only for a star that stands for a
    physical table listed in `_STAR_COLUMNS`. Stars inside CTEs and subqueries keep
    every column, because the outer query may refer to any of them. WHERE, JOIN and
    ORDER BY are unaffected: they still see all readable columns of the relation.
    """
    from sqlglot import exp
    from sqlglot.optimizer.scope import build_scope

    if not isinstance(tree, exp.Select) or tree.args.get("distinct") or tree.args.get("group"):
        return

    def is_plain_star(node) -> bool:
        return isinstance(node, exp.Star) and not any(node.args.values())

    def is_qualified_star(node) -> bool:
        return isinstance(node, exp.Column) and is_plain_star(node.this)

    if not any(is_plain_star(p) or is_qualified_star(p) for p in tree.expressions):
        return
    try:
        scope = build_scope(tree)
    except Exception:
        return
    if scope is None:
        return

    sources = [
        (alias, source.name.lower() if isinstance(source, exp.Table) else None)
        for alias, (_, source) in scope.selected_sources.items()
    ]

    def curated(alias: str, table):
        wanted = _STAR_COLUMNS.get(table or "")
        if not wanted:
            return None
        readable = _readable_columns(table)
        return [exp.column(c, table=alias) for c in wanted if c in readable] or None

    projections = []
    changed = False
    for proj in tree.expressions:
        if is_plain_star(proj):
            for alias, table in sources:
                columns = curated(alias, table)
                if columns:
                    changed = True
                    projections.extend(columns)
                else:
                    projections.append(exp.Column(this=exp.Star(), table=exp.to_identifier(alias)))
        elif is_qualified_star(proj):
            match = next(((a, t) for a, t in sources if a.lower() == proj.table.lower()), None)
            columns = curated(*match) if match else None
            if columns:
                changed = True
                projections.extend(columns)
            else:
                projections.append(proj)
        else:
            projections.append(proj)
    if changed:
        tree.set("expressions", projections)


def validate_sql(sql: str, *, user=None) -> str:
    """Return a safe, row-limited version of `sql`, or raise QueryRejected."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    if user is None:
        raise QueryRejected("Identitas pengguna diperlukan untuk membaca database.")
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise QueryRejected("Query kosong.")
    if _BLOCKED_WORDS.search(sql):
        raise QueryRejected("Query memakai fungsi atau skema yang tidak diizinkan.")

    dialect = _dialect()
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except Exception as exc:
        # sqlglot decorates its message with terminal colour codes and a long
        # excerpt; keep only the first, plain line for the model.
        detail = _ANSI.sub("", str(exc)).strip().splitlines()[0][:200]
        raise QueryRejected(
            f"SQL tidak valid ({detail}). Periksa tanda kurung, koma, dan nama kolom."
        ) from exc
    if len(statements) != 1:
        raise QueryRejected("Hanya satu pernyataan SELECT yang diizinkan.")

    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union)):
        raise QueryRejected("Hanya query SELECT (baca saja) yang diizinkan.")

    write_nodes = tuple(
        node
        for node in (
            getattr(exp, name, None)
            for name in ("Insert", "Update", "Delete", "Drop", "Create", "Alter",
                         "AlterTable", "Into", "Command", "Merge", "TruncateTable", "Lock")
        )
        if node is not None
    )
    if any(True for _ in tree.find_all(*write_nodes)):
        raise QueryRejected("Hanya query SELECT (baca saja) yang diizinkan.")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        if table.db or table.catalog:
            raise QueryRejected("Akses ke skema/database lain tidak diizinkan.")
        if name not in ALLOWED_TABLES and name not in cte_names:
            raise QueryRejected(
                f"Tabel '{table.name}' tidak tersedia. Gunakan hanya tabel pada skema."
            )

    for column in tree.find_all(exp.Column):
        if column.name.lower() in BLOCKED_COLUMNS:
            raise QueryRejected(f"Kolom '{column.name}' bersifat rahasia dan tidak boleh dibaca.")

    # Safe MySQL 8.0 / small-model AST normalizations BEFORE RBAC relation rewrite
    _normalize_ast(tree, dialect)

    # SELECT * on a wide table returns its curated columns, not every technical column.
    try:
        _expand_star(tree)
    except Exception:
        logger.debug("KIRANA star expansion skipped", exc_info=True)

    # Resolve physical sources separately from CTE references. Replace every
    # physical relation before executing, so aliases, stars, subqueries and
    # aggregates all see the same authorized rows and safe columns.
    for scope in traverse_scope(tree):
        for alias, (_, source) in scope.selected_sources.items():
            if isinstance(source, exp.Table):
                scoped = sqlglot.parse_one(_scoped_relation(source.name.lower(), user), read=dialect)
                source.replace(scoped.subquery(alias=alias))

    limit = tree.args.get("limit")
    if limit is None:
        tree = tree.limit(MAX_ROWS + 1)
    else:
        value = limit.expression
        if not isinstance(value, exp.Literal) or not value.is_int or int(value.this) < 0:
            raise QueryRejected("LIMIT harus berupa bilangan bulat positif.")
        tree = tree.limit(min(int(value.this), MAX_ROWS + 1))
    return tree.sql(dialect=dialect)


_WITH_TAHUN = {
    "realisasi_anggaran": "LEFT JOIN `pagu_anggaran` pg ON pg.`id_pagu` = x.`id_pagu`",
    "pagu_anggaran": "",
}
_TAHUN_KEY = {"realisasi_anggaran": "pg.`id_tahun_anggaran`", "pagu_anggaran": "x.`id_tahun_anggaran`"}


def _scoped_relation(name: str, user) -> str:
    """Project safe columns and enforce the existing module's row permissions."""
    import app.models.schema  # noqa: F401
    import app.models.operations  # noqa: F401
    from app.core.auth import is_admin

    if name not in ALLOWED_TABLES or user is None:
        raise QueryRejected("Tabel atau identitas pengguna tidak diizinkan.")
    table = Base.metadata.tables.get(name)
    if table is None:
        raise QueryRejected("Tabel tidak tersedia.")
    columns = ", ".join(f"`{c.name}`" for c in table.columns if c.name.lower() not in BLOCKED_COLUMNS)
    query = f"SELECT {columns} FROM `{name}`"
    if name in _WITH_TAHUN:
        # Budget rows carry their fiscal year directly, so "WHERE tahun = 2026" works
        # without the multi-table join small models get wrong. `status_tahun` avoids
        # colliding with `realisasi_anggaran.status` and `akun_anggaran.status` in JOINs.
        prefixed = ", ".join(f"x.`{c.name}`" for c in table.columns if c.name.lower() not in BLOCKED_COLUMNS)
        extra_cols = ", t.`tahun` AS `tahun`, t.`status` AS `status_tahun`" if name == "pagu_anggaran" else ", t.`tahun` AS `tahun`"
        query = (f"SELECT {prefixed}{extra_cols} FROM `{name}` x "
                 f"{_WITH_TAHUN[name]} LEFT JOIN `tahun_anggaran` t ON t.`id_tahun_anggaran` = {_TAHUN_KEY[name]}")
    if is_admin(user):
        return query
    from app.core.auth import is_rendatin_or_keuangan
    # IDs originate from the authenticated database user, never the prompt.
    uid = int(user.id_pegawai)
    letters = (f"SELECT id_surat_keluar FROM surat_keluar WHERE id_pegawai = {uid} "
               f"OR id_surat_keluar IN (SELECT id_surat_keluar FROM disposisi WHERE id_pegawai = {uid})")
    if name == "workflow_letter":
        return query + f" WHERE owner_id = {uid} OR assignee_id = {uid} OR participant_tokens LIKE '%,{uid},%'"
    if name == "surat_keluar":
        return query + f" WHERE id_surat_keluar IN ({letters})"
    if name in {"surat_tugas", "riwayat_status_surat", "disposisi"}:
        return query + f" WHERE id_surat_keluar IN ({letters})"
    if name == "surat_tugas_pelaksana":
        return query + f" WHERE id_surat_tugas IN (SELECT id_surat_tugas FROM surat_tugas WHERE id_surat_keluar IN ({letters}))"
    if name == "dokumen_arsip":
        # Strict 4-tier SKKAAD scoping: rahasia & sangat_rahasia owned by others are never exposed to KIRANA AI
        allowed = f"hak_akses IN ('biasa', 'internal', 'publik') OR id_pegawai = {uid}"
        if user.id_bagian is not None:
            allowed += (
                " OR (hak_akses = 'terbatas' AND (ref_tipe IS NULL OR ref_tipe != 'workflow_letter') "
                f"AND id_pegawai IN (SELECT id_pegawai FROM pegawai WHERE id_bagian = {int(user.id_bagian)}))"
            )
        return query + f" WHERE (status_hapus = 0 OR status_hapus IS NULL) AND ({allowed})"
    if name in {"akun_anggaran", "pagu_anggaran", "realisasi_anggaran", "revisi_anggaran"} and not is_rendatin_or_keuangan(user):
        if user.id_bagian is None:
            return query + " WHERE 1 = 0"
        bid = int(user.id_bagian)
        if name == "akun_anggaran":
            return query + f" WHERE id_bagian = {bid}"
        if name in {"pagu_anggaran", "realisasi_anggaran"}:
            return query + f" WHERE x.id_akun_anggaran IN (SELECT id_akun_anggaran FROM akun_anggaran WHERE id_bagian = {bid})"
        if name == "revisi_anggaran":
            return query + (
                " WHERE id_pagu IN (SELECT id_pagu FROM pagu_anggaran WHERE id_akun_anggaran IN "
                f"(SELECT id_akun_anggaran FROM akun_anggaran WHERE id_bagian = {bid}))"
            )
    return query


def _column_hint(sql: str, error_detail: str = "") -> str:
    """List the real + virtual columns of the tables a failed query used, plus
    targeted MySQL repair tips so the model stops repeating the same mistake."""
    try:
        import sqlglot
        from sqlglot import exp
        import app.models.schema  # noqa: F401  (registers the tables on Base)
        import app.models.operations  # noqa: F401

        names = {t.name.lower() for t in sqlglot.parse_one(sql, read=_dialect()).find_all(exp.Table)}
    except Exception:
        names = set()

    parts: List[str] = []
    lines = []
    for name in sorted(names & ALLOWED_TABLES):
        table = Base.metadata.tables.get(name)
        if table is not None:
            columns = [c.name for c in table.columns if c.name.lower() not in BLOCKED_COLUMNS]
            for vcol in _VIRTUAL_COLUMNS.get(name, ()):
                if vcol not in columns:
                    columns.append(vcol)
            lines.append(f"Kolom {name}: {', '.join(columns)}")
    if lines:
        parts.append("Gunakan hanya kolom berikut.\n" + "\n".join(lines))

    low = (error_detail or "").lower()
    if "1055" in low or "only_full_group_by" in low or "group by" in low:
        parts.append(
            "Petunjuk: Setiap kolom non-agregat pada SELECT wajib tercantum di GROUP BY, "
            "atau hitung SUM(realisasi) di dalam subquery terpisah."
        )
    elif "1052" in low or "ambiguous" in low:
        parts.append(
            "Petunjuk: Tambahkan alias tabel di depan kolom yang sama pada beberapa tabel (mis. p.tahun, r.status)."
        )

    return ("\n" + "\n".join(parts)) if parts else ""


def _format_cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (Decimal, float, int)):
        # Whole numbers are written without ".00" and, when large, with
        # Indonesian thousands separators (300.000.000). Small models misread
        # "300000000.00" by a factor of ten; this form they copy correctly.
        if value == value.__trunc__():
            whole = int(value)
            return f"{whole:,}".replace(",", ".") if abs(whole) >= 10000 else str(whole)
        return format(value, "f") if isinstance(value, Decimal) else repr(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return "<biner>"
    cell = " ".join(str(value).split()).replace("|", "/")
    return cell if len(cell) <= MAX_CELL_CHARS else cell[: MAX_CELL_CHARS - 1] + "…"


def _format_cell_with_unit(value: Any, unit: Any) -> str:
    cell = _format_cell(value)
    if unit and isinstance(value, (Decimal, float, int)) and not isinstance(value, bool):
        return f"{cell} {unit}"
    return cell


def _format_result(columns: List[str], rows: List[Any], truncated: bool) -> str:
    keep = [i for i, name in enumerate(columns) if name.lower() not in BLOCKED_COLUMNS]
    if not rows:
        return "Hasil: 0 baris (tidak ada data yang cocok)."

    units = {i: _CELL_UNITS.get(columns[i].lower()) for i in keep}
    lines = [" | ".join(columns[i] for i in keep)]
    size = len(lines[0])
    shown = 0
    for row in rows:
        line = " | ".join(_format_cell_with_unit(row[i], units[i]) for i in keep)
        if size + len(line) > MAX_RESULT_CHARS:
            truncated = True
            break
        lines.append(line)
        size += len(line) + 1
        shown += 1

    note = f"Hasil: {shown} baris."
    if truncated:
        note = (
            f"Hasil: {shown} baris pertama saja (hasil dipotong). Gunakan COUNT/SUM/"
            "GROUP BY atau filter WHERE bila perlu angka keseluruhan."
        )
    return note + "\n" + "\n".join(lines)


def as_labelled_records(result: str) -> str:
    """Rewrite a wide result of few rows as one "column: value" line per cell.

    In a pipe-separated row of many cells a small model loses track of which value
    belongs to which column and reports values under the wrong label. Written next to
    its column name, every value keeps its label. Empty cells are left out, and the
    first line says so, so that missing data is not narrated as if it were a finding.
    Narrow or long results, empty results and errors are returned unchanged.
    """
    if not result or not result.startswith("Hasil:") or result.startswith("Hasil: 0 baris"):
        return result
    lines = result.splitlines()
    if len(lines) < 3:
        return result
    columns = lines[1].split(" | ")
    rows = [line.split(" | ") for line in lines[2:] if line.strip()]
    if len(columns) < RECORD_LAYOUT_MIN_COLUMNS or not rows or len(rows) > RECORD_LAYOUT_MAX_ROWS:
        return result
    if any(len(row) != len(columns) for row in rows):
        return result  # a cell that does not split cleanly: keep the original table

    out = [lines[0] + ' Tiap baris ditulis sebagai "nama_kolom: nilai"; kolom tanpa nilai tidak ditampilkan.']
    for number, row in enumerate(rows, start=1):
        out.append(f"[Baris {number}]")
        out.extend(f"{column}: {cell}" for column, cell in zip(columns, row) if cell.strip() not in ("", "-"))
    return "\n".join(out)


async def run_query(sql: str, *, user=None) -> str:
    """Validate and run a model-written query; return the result as text.

    Never raises for bad queries: the explanation is returned so the model can
    correct itself.
    """
    try:
        safe_sql = validate_sql(sql, user=user)
    except QueryRejected as exc:
        logger.warning("KIRANA query rejected (%s): %s", exc, sql)
        return f"ERROR: {exc}"
    logger.info("KIRANA query: %s", safe_sql)

    try:
        async with engine.connect() as conn:
            if engine.dialect.name == "mysql":
                # A statement the client gives up on (timeout below) is also stopped on the server.
                try:
                    await conn.execute(text(f"SET SESSION MAX_EXECUTION_TIME = {QUERY_TIMEOUT_SECONDS * 1000}"))
                except Exception:
                    logger.debug("KIRANA could not set MAX_EXECUTION_TIME", exc_info=True)
                # Lists built with GROUP_CONCAT are cut at 1024 bytes by default.
                try:
                    await conn.execute(text("SET SESSION group_concat_max_len = 65535"))
                except Exception:
                    logger.debug("KIRANA could not set group_concat_max_len", exc_info=True)
                # Writes fail at the database level even if validation is wrong.
                await conn.execute(text("START TRANSACTION READ ONLY"))
            try:
                # text() treats ':name' as a bind parameter; escape literal colons.
                result = await asyncio.wait_for(
                    conn.execute(text(safe_sql.replace(":", r"\:"))),
                    timeout=QUERY_TIMEOUT_SECONDS,
                )
                columns = list(result.keys())
                rows = result.fetchmany(MAX_ROWS + 1)
            finally:
                try:
                    await conn.rollback()
                except Exception:
                    pass  # e.g. connection dropped by the timeout above
    except asyncio.TimeoutError:
        return "ERROR: Query terlalu lama dan dibatalkan. Persempit dengan WHERE atau agregasi."
    except Exception as exc:
        detail = str(getattr(exc, "orig", exc)).splitlines()[0][:300]
        logger.warning("KIRANA query failed (%s): %s", detail, safe_sql)
        return f"ERROR: Query gagal dijalankan: {detail}" + _column_hint(sql, detail)

    truncated = len(rows) > MAX_ROWS
    return _format_result(columns, rows[:MAX_ROWS], truncated)
