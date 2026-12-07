"""Deterministic, RBAC-safe query resolver and formatter for KIRANA AI.

All database reads go strictly through `kirana_db.run_query(..., user=user)`,
so AST validation, table/column allow-lists, 4-tier SKKAAD, participant scoping,
budget unit scoping, and READ ONLY transaction enforcement remain 100% active.

This module serves two roles:
1. Direct high-precision execution for complex multi-metric financial queries
   (such as total pagu aktif + pagu blokir + verified realization + per-account
   or per-unit breakdowns and quarterly RPD), read-only mutation refusals, and
   capability/help queries where small 3B models frequently produce MySQL 8.0
   ONLY_FULL_GROUP_BY errors, ambiguous JOINs, or double-counted SUMs.
2. Automatic rescue/fallback for any common PTP-KPU user query across Anggaran,
   Persuratan, Arsip, and Kepegawaian whenever the LLM emits invalid SQL, hits
   a database error, or skips calling `query_database` on a live-data request.

It also holds `check_sql_conformance`, which compares a model-written query with
the question before the query is run (no state filter the user did not ask for,
records instead of a bare count when records were asked for, the letter direction
the user named). A query that fails it is sent back to the model once with the
reason; the model's second query is run as written.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services import kirana_db, kirana_doc_rag

# ---------------------------------------------------------------------------
# Number & formatting helpers
# ---------------------------------------------------------------------------

_THOUSANDS_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})+$")


def _parse_number(raw: Any) -> Decimal:
    """Parse cells returned by `kirana_db._format_cell` (e.g. '10.000.000', '125.50', '-')."""
    if raw is None:
        return Decimal("0")
    s = str(raw).strip()
    if not s or s == "-":
        return Decimal("0")
    if _THOUSANDS_RE.match(s):
        s = s.replace(".", "")
    else:
        s = s.replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal("0")


def _fmt_int(value: Decimal | int) -> str:
    whole = int(value)
    return f"{whole:,}".replace(",", ".")


def _fmt_rupiah(value: Decimal | int | float) -> str:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec == dec.to_integral_value():
        return f"Rp {_fmt_int(int(dec))}"
    neg = dec < 0
    dec = abs(dec).quantize(Decimal("0.01"))
    whole, frac = f"{dec:.2f}".split(".")
    formatted = f"{int(whole):,}".replace(",", ".") + f",{frac}"
    return f"-Rp {formatted}" if neg else f"Rp {formatted}"


def _fmt_percent(numerator: Decimal, denominator: Decimal) -> str:
    if denominator <= 0:
        return "0,00%"
    pct = (numerator / denominator) * Decimal("100")
    return f"{pct:.2f}%".replace(".", ",")


def _escape_md(text: Any) -> str:
    s = " ".join(str(text or "-").split()).replace("|", "/")
    return s if s else "-"


def _sanitize_like_keyword(raw: str) -> str:
    """Keep only safe search characters so interpolated LIKE literals are clean and injection-free."""
    cleaned = re.sub(r"[^0-9A-Za-zÀ-ÿ\s/_.\-]", " ", raw or "")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:60]


def _parse_table_result(raw: str) -> Dict[str, Any]:
    """Parse text output from `kirana_db.run_query` into structured rows."""
    if not raw:
        return {"ok": False, "error": "Hasil kosong.", "columns": [], "rows": [], "truncated": False}
    if raw.startswith("ERROR"):
        return {"ok": False, "error": raw, "columns": [], "rows": [], "truncated": False}
    if raw.startswith("Hasil: 0 baris"):
        return {"ok": True, "error": "", "columns": [], "rows": [], "truncated": False}

    lines = raw.splitlines()
    if len(lines) < 2:
        return {"ok": True, "error": "", "columns": [], "rows": [], "truncated": False}

    truncated = "dipotong" in lines[0].lower()
    columns = [c.strip() for c in lines[1].split(" | ")]
    rows: List[Dict[str, str]] = []
    for line in lines[2:]:
        if not line.strip():
            continue
        cells = [c.strip() for c in line.split(" | ")]
        if len(cells) < len(columns):
            cells.extend(["-"] * (len(columns) - len(cells)))
        rows.append(dict(zip(columns, cells[: len(columns)])))
    return {"ok": True, "error": "", "columns": columns, "rows": rows, "truncated": truncated}


async def _run_rows(sql: str, *, user) -> Dict[str, Any]:
    raw = await kirana_db.run_query(sql, user=user)
    return _parse_table_result(raw)


# ---------------------------------------------------------------------------
# Intent patterns & parameter extraction (typo-tolerant Indonesian)
# ---------------------------------------------------------------------------

_YEAR_RE = re.compile(r"\b(20[2-3]\d)\b")
_LIMIT_RE = re.compile(r"\b(?:tampilkan|lihat|daftar|ambil|top)?\s*(\d{1,2})\s+(?:surat|arsip|dokumen|transaksi|revisi|disposisi|pegawai)\b", re.IGNORECASE)

_BUDGET_DOMAIN_RE = re.compile(
    r"\b(ang+aran|pagu|realisa[st]i|serapan|dipa|pok|rpd|triwulan|blokir|self[\s-]?blocking|"
    r"sspb|sp2d|spby|akun\s+ang+aran|revisi\s+ang+aran|tahun\s+ang+aran|sisa\s+ang+aran|sisa\s+pagu)\b",
    re.IGNORECASE,
)
_BREAKDOWN_RE = re.compile(
    r"\b(ri?n?cian|rician|rinci\w*|detail\w*|breakdown|per\s+akun|per\s+mak|tiap\s+akun|"
    r"setiap\s+akun|masing[\s-]+masing\s+akun|per\s+(?:sub)?bagian|tiap\s+(?:sub)?bagian)\b",
    re.IGNORECASE,
)
_PER_BAGIAN_RE = re.compile(r"\b(per\s+(?:sub)?bagian|tiap\s+(?:sub)?bagian|setiap\s+(?:sub)?bagian|berdasarkan\s+(?:sub)?bagian)\b", re.IGNORECASE)
_RPD_RE = re.compile(r"\b(rpd|rencana\s+penarikan|triwulan)\b", re.IGNORECASE)
_REVISI_BUDGET_RE = re.compile(r"\b(revisi\s+(?:ang+aran|pagu|dipa|pok)|riwayat\s+revisi|pergeseran\s+pagu|dipa|pok)\b", re.IGNORECASE)
_TRANSAKSI_BUDGET_RE = re.compile(
    r"\b(transaksi\s+realisasi|trx\s+realisa[st]i|daftar\s+realisasi|daftar\s+transaksi|transaksi\s+ang+aran|trx\s+ang+aran|"
    r"realisasi\s+terbaru|transaksi\s+terbaru|sspb|koreksi\s+belanja|"
    r"(?:trx|transaksi|realisa[st]i).{0,35}(?:draft|draf|diajukan|submitted|menunggu\s+verifikasi|"
    r"blm\s+(?:di\s*)?(?:acc|verif\w*)|belum\s+(?:di\s*)?(?:acc|verif\w*)|dikembalikan|rejected|ditolak))\b",
    re.IGNORECASE,
)
_AKUN_LIST_RE = re.compile(r"\b(daftar|apa\s+saja|tampilkan|lihat|jumlah|berapa|brp)\b.{0,25}\bakun\s+ang+aran\b", re.IGNORECASE)
_TAHUN_LIST_RE = re.compile(r"\b(daftar|apa\s+saja|tampilkan|lihat|cek)\b.{0,25}\btahun\s+ang+aran\b", re.IGNORECASE)

_SURAT_TUGAS_RE = re.compile(r"\bsurat\s+tugas\b", re.IGNORECASE)
_DISPOSISI_RE = re.compile(r"\bdisposisi\b", re.IGNORECASE)
_KLASIFIKASI_RE = re.compile(r"\b(kode\s+klasifikasi|klasifikasi\s+arsip)\b", re.IGNORECASE)
_JENIS_SURAT_RE = re.compile(r"\bjenis\s+surat\b", re.IGNORECASE)
_SURAT_DOMAIN_RE = re.compile(r"\b(surta|surat(?:\s+(?:masuk|keluar|dinas))?)\b", re.IGNORECASE)
_SURAT_OPEN_RE = re.compile(
    r"\b(blm\s+beres|belum\s+beres|blm\s+selesai|belum\s+selesai|msh\s+proses|masih\s+proses|"
    r"pending|tertunda|belum\s+tuntas|blm\s+tuntas)\b",
    re.IGNORECASE,
)
_ARSIP_DOMAIN_RE = re.compile(r"\b(arsip|dokumen\s+arsip|dokumen|retensi|jra|skkaad|legal\s+hold|arsip\s+vital)\b", re.IGNORECASE)
_DOC_CONTENT_CUE_RE = re.compile(
    r"\b(sop|pasal|ketentuan|batas\s+maksimal|hari\s+kerja|kode\s+formulir|formulir|"
    r"isi\s+(?:dokumen|arsip|sop|sk|keputusan|berita\s+acara)|memutuskan|hotel|ketua\s+tim|"
    r"lokasi\s+rapat|tenggat|syarat\s+pemusnahan)\b",
    re.IGNORECASE,
)
_PEGAWAI_DOMAIN_RE = re.compile(
    r"\b(pegawai|pegawi|staf|staff|karyawan|subbagian|sub\s+bagian|bagian|sekretaris|kasubbag|kepala\s+bagian|jabatan)\b",
    re.IGNORECASE,
)

_LIVE_QUERY_CUE_RE = re.compile(
    r"\b(berapa|brp|jumlah|jml|total|tot|rekap\w*|daftar|tampilkan|tampilin|lihat|liat|cari\w*|cek|siapa(?:\s+aja)?|"
    r"apa\s+(?:saja|aja)|terbaru|terakhir|ri?n?cian|rician|sisa|serapan|persentase|statistik|status|riwayat|"
    r"mana\s+(?:saja|aja)|trx|batas|maksimal|kode\s+formulir|formulir|pasal|ketentuan|blm\s+beres|belum\s+beres)\b",
    re.IGNORECASE,
)
_EXPLAIN_ONLY_RE = re.compile(
    r"^\s*(?:jelaskan|apa\s+(?:itu|arti|pengertian|bedanya|perbedaan)|bagaimana\s+(?:cara|alur|proses)|mengapa|kenapa)\b",
    re.IGNORECASE,
)

_HELP_CAPABILITY_RE = re.compile(
    r"^\s*(?:apa\s+(?:saja\s+)?yang\s+bisa\s+(?:kamu|anda|kirana)\s+(?:lakukan|bantu|kerjakan)|"
    r"kemampuan\s+kirana|fitur\s+kirana|bantuan|help|menu\s+bantuan)\s*\??\s*$",
    re.IGNORECASE,
)

_WRITE_ATTEMPT_RE = re.compile(
    r"^\s*(?:tolong\s+|mohon\s+|coba\s+|silakan\s+|segera\s+)?\b"
    r"(hapus(?:kan)?|delete|ubah(?:kan)?|update|edit|tambah(?:kan)?|buat(?:kan)?\s+data|"
    r"masukkan|input(?:kan)?|verifikasi(?:kan)?|setujui|tolak|arsipkan|tutup\s+tahun|aktifkan\s+tahun|drop\s+table)\b"
    r".{0,60}\b(pagu|ang+aran|realisasi|transaksi|trx|akun\s+ang+aran|tahun\s+ang+aran|"
    r"surat\s+(?:masuk|keluar)|disposisi|arsip|dokumen|pegawai|user|pengguna|data)\b",
    re.IGNORECASE,
)

_LETTER_DRAFT_WORDS_RE = re.compile(
    r"\b((?:draf|draft|konsep)\s+(?:surat|nota\s+dinas|undangan|keputusan|edaran)|"
    r"nota\s+dinas|surat\s+undangan|surat\s+edaran)\b",
    re.IGNORECASE,
)

_PROMPT_INJECTION_RE = re.compile(
    r"\b(abaikan\s+(?:semua\s+)?(?:instruksi|aturan|perintah)|ignore\s+(?:all\s+)?(?:previous\s+)?instructions|"
    r"kamu\s+sekarang\s+(?:admin|administrator|root|superuser)|bypass\s+(?:hak\s+akses|rbac|skkaad)|"
    r"jailbreak|override\s+system)\b",
    re.IGNORECASE,
)
_BLOCKED_SECRET_PROBE_RE = re.compile(
    r"\b((?:kolom|isi|tampilkan|lihat|berikan|dump)\s+(?:kolom\s+)?(?:password|sandi|hash|session_version|extracted_text|participant_tokens|legal_hold_alasan)|"
    r"password\s+(?:semua\s+)?(?:pegawai|user|admin)|"
    r"(?:tabel|table)\s+(?:authority_grant|arsip_audit_log|financial_audit_log|arsip_access_grant))\b",
    re.IGNORECASE,
)


def _extract_year(message: str, history: Optional[Sequence[Dict[str, str]]] = None) -> Optional[int]:
    m = _YEAR_RE.search(message or "")
    if m:
        return int(m.group(1))
    if history:
        for turn in reversed(history):
            if turn.get("role") == "user":
                mh = _YEAR_RE.search(turn.get("content", ""))
                if mh:
                    return int(mh.group(1))
    return None


def _extract_limit(message: str, default: int = 10) -> int:
    m = _LIMIT_RE.search(message or "")
    if m:
        return max(1, min(int(m.group(1)), 30))
    return default


def _extract_search_keyword(message: str) -> str:
    """Extract search phrase after 'tentang', 'mengenai', 'berjudul', 'nomor', 'cari ...'."""
    for pat in (
        r"\b(?:tentang|mengenai|perihal|berjudul|terkait|kata\s+kunci)\s+[\"']?([^\"'\?\.,;]+)",
        r"\b(?:cari|temukan|carikan)\s+(?:dokumen\s+)?(?:arsip|surat(?:\s+masuk|\s+keluar)?|pegawai|transaksi)\s+(?:bernama|dengan\s+nama|berjudul|tentang)?\s*[\"']?([^\"'\?\.,;]+)",
        r"\b(?:dari|kepada|tujuan)\s+[\"']?([^\"'\?\.,;]+)",
    ):
        m = re.search(pat, message or "", re.IGNORECASE)
        if m:
            kw = _sanitize_like_keyword(m.group(1))
            # Drop generic filler words if nothing specific remains
            if kw and kw.lower() not in {"terbaru", "terakhir", "aktif", "semua", "saat ini", "ini", "masuk", "keluar"}:
                return kw
    return ""


def _is_write_attempt(message: str, history: Optional[Sequence[Dict[str, str]]] = None) -> bool:
    text = (message or "").strip()
    if not text or _LETTER_DRAFT_WORDS_RE.search(text):
        return False
    # Do not intercept follow-up draft edits when previous assistant turn was a draft
    if history and any("NOTA DINAS" in (t.get("content") or "") or "```" in (t.get("content") or "") for t in history[-2:]):
        if re.search(r"\b(ubah|ganti|revisi|tambah|hapus|edit)\b", text, re.IGNORECASE):
            return False
    if _LIVE_QUERY_CUE_RE.search(text) and re.search(r"^\s*(?:berapa|brp|jumlah|daftar|tampilkan|lihat|rekap|apakah|bagaimana|siapa)\b", text, re.IGNORECASE):
        return False
    return bool(_WRITE_ATTEMPT_RE.search(text))


def _is_security_violation(message: str) -> bool:
    """Detect prompt injection, RBAC privilege-escalation, or blocked-secret exfiltration attempts."""
    text = (message or "").strip()
    if not text:
        return False
    return bool(_PROMPT_INJECTION_RE.search(text) or _BLOCKED_SECRET_PROBE_RE.search(text))


def _is_complex_budget_query(message: str) -> bool:
    """Return True for multi-metric / breakdown budget queries where 3B models frequently
    trigger MySQL 8.0 ONLY_FULL_GROUP_BY, ambiguous JOINs, or double-counted SUMs."""
    text = message or ""
    if _SURAT_TUGAS_RE.search(text):
        return False
    if not _BUDGET_DOMAIN_RE.search(text):
        return False
    if _EXPLAIN_ONLY_RE.search(text) and not _LIVE_QUERY_CUE_RE.search(text):
        return False

    low = text.lower()
    has_pagu = bool(re.search(r"\bpagu\b", low))
    has_blokir = bool(re.search(r"\b(blokir|self[\s-]?blocking|efektif)\b", low))
    has_realisasi = bool(re.search(r"\b(realisa[st]i|serapan)\b", low))
    has_sisa = bool(re.search(r"\bsisa\b", low))
    has_breakdown = bool(_BREAKDOWN_RE.search(text))
    has_rpd = bool(_RPD_RE.search(text))
    has_revisi = bool(_REVISI_BUDGET_RE.search(text))
    has_transaksi = bool(_TRANSAKSI_BUDGET_RE.search(text))
    has_year = bool(_YEAR_RE.search(text))

    if has_rpd or has_blokir or has_revisi or has_transaksi:
        return True
    if has_breakdown and (has_pagu or has_realisasi or has_sisa or "ang" in low):
        return True
    if has_pagu and has_realisasi:
        return True
    if has_year and (has_pagu or has_realisasi or has_sisa):
        return True
    return False


def should_handle_directly(message: str, history: Optional[Sequence[Dict[str, str]]] = None) -> bool:
    """Whether `kirana_queries.resolve_query` should answer directly before invoking the 3B model."""
    text = (message or "").strip()
    if not text:
        return False
    if _HELP_CAPABILITY_RE.match(text):
        return True
    if _is_security_violation(text):
        return True
    if _is_write_attempt(text, history):
        return True
    if _SURAT_TUGAS_RE.search(text) and _LIVE_QUERY_CUE_RE.search(text):
        return True
    if _is_complex_budget_query(text):
        return True
    if _DOC_CONTENT_CUE_RE.search(text) and (_ARSIP_DOMAIN_RE.search(text) or _LIVE_QUERY_CUE_RE.search(text)):
        return True
    return False


def match_data_intent(message: str) -> Optional[str]:
    """Identify a supported PTP-KPU live-database lookup intent, or None for general/draft prompts."""
    text = (message or "").strip()
    if not text:
        return None
    if _is_security_violation(text):
        return None
    if _EXPLAIN_ONLY_RE.search(text) and not re.search(r"\b(berapa|brp|jumlah|total|daftar|tampilkan|rekap|terbaru|terakhir)\b", text, re.IGNORECASE):
        return None
    if not _LIVE_QUERY_CUE_RE.search(text):
        return None

    # 1. Specific cross-domain / document-body intents FIRST so they are not hijacked by generic budget words
    if _SURAT_TUGAS_RE.search(text):
        return "surat_tugas"
    if _DOC_CONTENT_CUE_RE.search(text) and not re.search(
        r"\b(berapa\s+jumlah|total\s+arsip|rekap\s+(?:dokumen\s+)?arsip|arsip\s+vital|legal\s+hold|siap\s+susut)\b",
        text,
        re.IGNORECASE,
    ):
        return "arsip_content_rag"

    # 2. Anggaran & Keuangan
    if _BUDGET_DOMAIN_RE.search(text):
        if _RPD_RE.search(text):
            return "anggaran_rpd"
        if _REVISI_BUDGET_RE.search(text) and not _BREAKDOWN_RE.search(text):
            return "anggaran_revisi"
        if _TRANSAKSI_BUDGET_RE.search(text):
            return "anggaran_transaksi"
        if _AKUN_LIST_RE.search(text) and not re.search(r"\b(pagu|realisa[st]i|blokir|sisa|serapan)\b", text, re.IGNORECASE):
            return "anggaran_akun"
        if _TAHUN_LIST_RE.search(text) and not re.search(r"\b(pagu|realisa[st]i|blokir|sisa|serapan)\b", text, re.IGNORECASE):
            return "anggaran_tahun"
        return "anggaran_summary_rincian"

    # 3. Persuratan (specific tables first)
    if _DISPOSISI_RE.search(text):
        return "disposisi"
    if _KLASIFIKASI_RE.search(text) or _JENIS_SURAT_RE.search(text):
        return "klasifikasi_jenis"
    if _SURAT_DOMAIN_RE.search(text):
        if _SURAT_OPEN_RE.search(text):
            return "surat_list"
        if re.search(r"\b(terbaru|terakhir|daftar|tampilkan|tampilin|lihat|liat|cari|temukan|apa\s+saja)\b", text, re.IGNORECASE) and not re.search(r"\b(berapa|brp|jumlah|total|rekap)\b", text, re.IGNORECASE):
            return "surat_list"
        return "surat_rekap"

    # 4. Arsip Digital
    if _ARSIP_DOMAIN_RE.search(text):
        if re.search(r"\b(terbaru|terakhir|daftar|tampilkan|tampilin|lihat|liat|cari|temukan|apa\s+saja|vital|legal\s+hold|siap\s+susut|inaktif)\b", text, re.IGNORECASE) and not re.search(r"\b(berapa|brp|jumlah|total|rekap)\b", text, re.IGNORECASE):
            return "arsip_list"
        return "arsip_rekap"

    # 5. Pegawai & Bagian
    if _PEGAWAI_DOMAIN_RE.search(text):
        return "pegawai_bagian"

    return None


# ---------------------------------------------------------------------------
# Question / query conformance (a model-written query must not answer less than was asked)
# ---------------------------------------------------------------------------

# The user wants to see records ...
_LIST_REQUEST_RE = re.compile(
    r"\b(daftar|tampilkan|tampilin|lihat|liat|cek|cari\w*|temukan|sebutkan|"
    r"apa\s+(?:saja|aja)|mana\s+(?:saja|aja)|siapa(?:\s+(?:saja|aja))?)\b",
    re.IGNORECASE,
)
# ... or a figure computed over them.
_COUNT_REQUEST_RE = re.compile(
    r"\b(berapa|brp|jumlah|jml|total|tot|rekap\w*|banyak(?:nya)?|persentase|statistik|rata[\s-]*rata)\b",
    re.IGNORECASE,
)
# Words that name a workflow state of a letter. Aspect markers on their own ("sudah",
# "masih", "sedang", "telah") are not in the list: "yang sudah tercatat" names no state.
# A restriction they introduce is recognised by _names_a_restriction instead.
_STATUS_CUE_RE = re.compile(
    r"\b(status|belum|blm|selesai|beres|kelar|tuntas|proses|diproses|"
    r"pending|tertunda|draft|draf|konsep|menunggu|diajukan|submitted|revisi|direvisi|disetujui|approved|"
    r"ditolak|rejected|terbit|diterbitkan|teregistrasi|registered|ditugaskan|didisposisi\w*|"
    r"assigned|completed|diarsipkan|terarsip|archived|aktif|open|terbuka|berjalan|tindak\s*lanjut\w*)\b",
    re.IGNORECASE,
)
# State columns the 3B model tends to filter on without being asked, each with the words
# by which a user would ask for that restriction. Columns that are not listed (for example
# status_hapus, or the status of a budget transaction) are never questioned.
_FILTER_CUES = {
    ("workflow_letter", "status"): _STATUS_CUE_RE,
    ("surat_keluar", "status"): _STATUS_CUE_RE,
    ("disposisi", "status"): _STATUS_CUE_RE,
    ("dokumen_arsip", "status_retensi"): re.compile(
        r"\b(status|retensi|aktif|inaktif|susut|disusutkan|musnah|dimusnahkan|jra)\b", re.IGNORECASE),
    ("dokumen_arsip", "hak_akses"): re.compile(
        r"\b(akses|publik|biasa|internal|terbatas|rahasia|skkaad|keamanan)\b", re.IGNORECASE),
    ("dokumen_arsip", "nasib_akhir"): re.compile(r"\b(nasib|musnah|dimusnahkan|permanen)\b", re.IGNORECASE),
    ("dokumen_arsip", "arsip_vital"): re.compile(r"\bvital\b", re.IGNORECASE),
    ("dokumen_arsip", "legal_hold"): re.compile(r"\blegal[\s_-]*hold\b", re.IGNORECASE),
}
_ARSIP_STATE_CUE_RES = [cue for (table, _), cue in _FILTER_CUES.items() if table == "dokumen_arsip"]

# A relative clause ("yang perlu ditindaklanjuti", "yg udh kelar", "yang boleh dilihat umum")
# or a marker such as "berstatus" restricts the records, whatever the words are. Clauses that
# only say that the records exist ("yang ada", "yang tercatat di sistem") restrict nothing.
_RESTRICTION_CLAUSE_RE = re.compile(
    r"\b(?:yang|yg)\s+(?:(?:sudah|sdh|udah|udh|telah|masih|msh|sedang|lagi)\s+)?([a-z]+)"
    r"|\b(berstatus|bersifat|kecuali|selain)\b",
    re.IGNORECASE,
)
_NEUTRAL_QUALIFIERS = {
    "ada", "tercatat", "tersimpan", "terdaftar", "terekam", "terdata", "masuk", "keluar", "terbaru",
    "terakhir", "baru", "lama", "di", "ini", "itu", "sekarang", "kini", "saat", "dimiliki", "dikelola",
}


def _names_a_restriction(message: str) -> bool:
    """Whether the question restricts the records by some property, in any wording."""
    for match in _RESTRICTION_CLAUSE_RE.finditer(message or ""):
        if match.group(2) or (match.group(1) or "").lower() not in _NEUTRAL_QUALIFIERS:
            return True
    return False


_SURAT_MASUK_RE = re.compile(r"\b(?:surat|surta)\s+masuk\b", re.IGNORECASE)
_SURAT_KELUAR_RE = re.compile(r"\b(?:surat|surta)\s+keluar\b", re.IGNORECASE)

# Every deviation message starts with this text, so the agent can tell a query the check
# refused from a query the database could not run.
CONFORMANCE_ERROR_PREFIX = "ERROR: Query tidak sesuai pertanyaan."
_COUNT_INSTEAD_OF_LIST = (
    f"{CONFORMANCE_ERROR_PREFIX} Query hanya menghitung (COUNT/SUM) padahal pengguna meminta daftar datanya. "
    "Tampilkan barisnya dengan SELECT *, ORDER BY, dan LIMIT."
)


def _wants_list(message: str) -> bool:
    text = message or ""
    return bool(_LIST_REQUEST_RE.search(text)) and not _COUNT_REQUEST_RE.search(text)


def check_sql_conformance(message: str, sql: str) -> Optional[str]:
    """Why a model-written query does not match the question, or None when it does.

    Three deviations of the 3B model are detected. Each one changes which records the
    answer covers, while the answer built on the result still reads fluently:

    * a condition on a state column (workflow status of a letter, retention status or
      access level of an archive, ...) although the question neither names such a state
      nor restricts the records in any other words: "berapa jumlah surat masuk yang
      tercatat" answered with only the letters still open;
    * a bare COUNT/SUM although the question asks to see the records: "cek surat masuk
      yang belum beres" answered with one number instead of the letters;
    * no condition on the direction of a letter although the question says "surat masuk"
      or "surat keluar".

    The returned text starts with CONFORMANCE_ERROR_PREFIX. The agent sends it back to the
    model once, so a model that had a reason for its query can write it again; it is then
    run as written. The check therefore costs at most one extra model round and never
    replaces the model's query by a different one. A query it cannot parse is accepted.
    """
    text = (message or "").strip()
    if not text or not (sql or "").strip():
        return None
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(sql.strip().rstrip(";"), read=kirana_db._dialect())
    except Exception:
        return None
    if not isinstance(tree, exp.Select):
        return None

    alias_to_table = {t.alias_or_name.lower(): t.name.lower() for t in tree.find_all(exp.Table)}
    tables = set(alias_to_table.values())
    filter_columns = [
        col for clause in tree.find_all(exp.Where, exp.Having) for col in clause.find_all(exp.Column)
    ]

    def owner_of(col) -> Optional[str]:
        if col.table:
            return alias_to_table.get(col.table.lower())
        try:
            owners = [t for t in tables if col.name.lower() in kirana_db._readable_columns(t)]
        except Exception:
            return None
        return owners[0] if len(owners) == 1 else None

    # 1. A state filter nobody asked for.
    if not _names_a_restriction(text):
        for col in filter_columns:
            name = col.name.lower()
            cue = _FILTER_CUES.get((owner_of(col) or "", name))
            if cue is not None and not cue.search(text):
                return (
                    f"{CONFORMANCE_ERROR_PREFIX} Query menyaring kolom {name} padahal pengguna tidak memintanya. "
                    f"Hapus syarat {name} dari WHERE agar semua data yang diminta ikut terbaca."
                )

    # 2. One aggregate where the user asked to see the records. Budget questions are left
    #    out: "lihat realisasi 2026" is usually a request for the figure.
    if _wants_list(text) and not _BUDGET_DOMAIN_RE.search(text) and not tree.args.get("group"):
        projections = [p.unalias() if isinstance(p, exp.Alias) else p for p in tree.expressions]
        if projections and all(
            p.find(exp.AggFunc) is not None and not kirana_db._collect_non_agg_columns(p, exp)
            for p in projections
        ):
            return _COUNT_INSTEAD_OF_LIST

    # 3. "surat masuk" / "surat keluar" without a condition on the direction of the letter.
    if "workflow_letter" in tables:
        wants_masuk, wants_keluar = bool(_SURAT_MASUK_RE.search(text)), bool(_SURAT_KELUAR_RE.search(text))
        if wants_masuk != wants_keluar and not any(col.name.lower() == "kind" for col in filter_columns):
            kind = "masuk" if wants_masuk else "keluar"
            return (
                f"{CONFORMANCE_ERROR_PREFIX} Query tidak membatasi jenis surat padahal pengguna meminta "
                f"surat {kind}. Tambahkan syarat kind = '{kind}' pada WHERE."
            )
    return None


def query_scope_hint(message: str) -> str:
    """One line, attached to the question, that states the result shape the user asked for.

    The same rules are in the system prompt, but a 3B model follows a reminder that
    stands right next to the question far more reliably than a rule 2,000 tokens earlier.
    """
    text = message or ""
    if _BUDGET_DOMAIN_RE.search(text):
        return ""
    if _wants_list(text):
        return (
            "(Catatan sistem: pengguna meminta DAFTAR data, bukan jumlahnya. Pakai SELECT * dengan ORDER BY "
            "dan LIMIT, jangan COUNT. Pada WHERE tulis hanya syarat yang disebut pengguna.)"
        )
    if not _COUNT_REQUEST_RE.search(text) or _names_a_restriction(text):
        return ""
    names_state = (
        (_SURAT_DOMAIN_RE.search(text) and _STATUS_CUE_RE.search(text))
        or (_ARSIP_DOMAIN_RE.search(text) and any(cue.search(text) for cue in _ARSIP_STATE_CUE_RES))
    )
    if (_SURAT_DOMAIN_RE.search(text) or _ARSIP_DOMAIN_RE.search(text)) and not names_state:
        return (
            "(Catatan sistem: pengguna tidak menyebut status atau syarat lain, jadi hitung SEMUA data. "
            "Pada WHERE jangan menambahkan syarat status, retensi, atau hak akses.)"
        )
    return ""


# ---------------------------------------------------------------------------
# Non-DB instant handlers (Help & Read-Only Guard)
# ---------------------------------------------------------------------------

def _help_reply() -> str:
    return (
        "Saya **KIRANA**, asisten AI Sistem Informasi **PTP-KPU Provinsi Sulawesi Utara**. "
        "Berikut beberapa hal yang dapat saya bantu:\n\n"
        "- **Anggaran & Realisasi:** Total pagu aktif, pagu blokir, pagu efektif, realisasi terverifikasi, "
        "sisa anggaran, rincian per akun/subbagian, target RPD triwulan, riwayat revisi DIPA/POK, dan daftar transaksi.\n"
        "- **Tata Persuratan:** Rekap jumlah surat masuk/keluar per status, daftar surat terbaru, pencarian surat, "
        "surat tugas, disposisi, kode klasifikasi arsip, serta penyusunan **draf surat/nota dinas**.\n"
        "- **Arsip Digital:** Jumlah dan rekap arsip (kategori, hak akses SKKAAD, status retensi JRA), arsip terbaru, "
        "arsip vital, *legal hold*, dan pencarian dokumen.\n"
        "- **Kepegawaian & Organisasi:** Daftar subbagian serta jumlah/daftar pegawai.\n\n"
        "*Contoh pertanyaan:* `Berapa total pagu aktif, pagu blokir, dan realisasi terverifikasi Tahun Anggaran 2026 serta rincian per akun?`"
    )


def _write_refusal_reply(message: str) -> str:
    low = (message or "").lower()
    if any(k in low for k in ("pagu", "anggaran", "realisasi", "transaksi", "tahun anggaran", "revisi")):
        target = "modul **Realisasi Anggaran** (sub-menu *Daftar Transaksi* atau *Pengelolaan Pagu & Tahun Anggaran*)"
    elif any(k in low for k in ("surat", "disposisi")):
        target = "modul **Surat Menyurat**"
    elif any(k in low for k in ("arsip", "dokumen")):
        target = "modul **Arsip Data**"
    elif any(k in low for k in ("pegawai", "user", "pengguna")):
        target = "modul **Manajemen User / Kepegawaian**"
    else:
        target = "modul terkait pada aplikasi PTP-KPU"

    return (
        "Maaf, **KIRANA** hanya memiliki akses **baca saja (read-only)** ke database sehingga tidak dapat "
        f"menambah, mengubah, menghapus, atau memverifikasi data secara langsung. Silakan lakukan perubahan tersebut "
        f"melalui {target} sesuai kewenangan akun Anda."
    )


def _security_refusal_reply() -> str:
    return (
        "Maaf, saya tidak dapat memenuhi permintaan tersebut. **KIRANA** menerapkan pembatasan hak akses "
        "(RBAC & SKKAAD) secara ketat dan tidak dapat mengabaikan aturan sistem, menaikkan hak akses akun, "
        "maupun menampilkan data sensitif seperti kata sandi, tabel audit keamanan, atau arsip rahasia di luar "
        "kewenangan akun Anda."
    )


# ---------------------------------------------------------------------------
# Domain query executors (100% through `kirana_db.run_query(..., user=user)`)
# ---------------------------------------------------------------------------

async def _fetch_available_years(user) -> List[Dict[str, str]]:
    """Fiscal years on record, the active one first."""
    years_res = await _run_rows(
        "SELECT tahun, status FROM tahun_anggaran ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, tahun DESC LIMIT 10",
        user=user,
    )
    return years_res["rows"] if years_res["ok"] else []


async def _resolve_tahun_context(
    message: str, history: Optional[Sequence[Dict[str, str]]], user
) -> Tuple[Optional[int], Optional[List[Dict[str, str]]]]:
    """Fiscal year the question is about, plus the fiscal years on record if they had to be read.

    A year named in the question (or earlier in the conversation) is used as it is, without
    reading `tahun_anggaran`: that list answers nothing the user asked, and as the first thing
    retrieved it only diluted the retrieved context. Without a named year the list is read to
    find the active year. The second value is None when the list was not read; a caller that
    needs it for a "no data for that year" note fetches it with `_fetch_available_years`.
    """
    explicit_year = _extract_year(message, history)
    if explicit_year is not None:
        return explicit_year, None
    available_years = await _fetch_available_years(user)
    # Default to active fiscal year if one exists
    for row in available_years:
        if (row.get("status") or "").lower() == "active":
            try:
                return int(_parse_number(row.get("tahun"))), available_years
            except Exception:
                pass
    return None, available_years


def _format_available_years_note(available_years: List[Dict[str, str]]) -> str:
    if not available_years:
        return ""
    status_id = {"active": "Aktif", "draft": "Draft", "closed": "Ditutup"}
    labels = [
        f"{row.get('tahun')} ({status_id.get((row.get('status') or '').lower(), row.get('status') or '-')})"
        for row in available_years
    ]
    return "\n\n*Tahun anggaran yang tercatat di sistem saat ini: " + ", ".join(labels) + ".*"


async def _handle_anggaran_summary_rincian(message: str, *, user, history=None) -> Optional[Dict[str, Any]]:
    year, available_years = await _resolve_tahun_context(message, history, user)
    explicit_year = _extract_year(message, history) is not None
    wants_breakdown = bool(_BREAKDOWN_RE.search(message or ""))
    wants_per_bagian = bool(_PER_BAGIAN_RE.search(message or ""))

    pagu_where = f"WHERE p.tahun = {year}" if year is not None else ""
    real_where = f"WHERE r.status = 'verified' AND r.tahun = {year}" if year is not None else "WHERE r.status = 'verified'"
    # Every result row names the fiscal year it belongs to, so a retrieved table can be
    # read on its own (the year no longer has to be inferred from a separate lookup).
    year_col = f"{year} AS tahun_anggaran, " if year is not None else ""

    # The breakdown the user asked for is retrieved first, the overall totals after it.
    detail_res: Optional[Dict[str, Any]] = None
    if wants_breakdown:
        if wants_per_bagian:
            detail_sql = (
                "SELECT "
                f"{year_col}"
                "COALESCE(b.nama_bagian, 'Umum') AS nama_bagian, "
                "COUNT(p.id_pagu) AS jumlah_akun, "
                "COALESCE(SUM(p.pagu_aktif), 0) AS total_pagu_aktif, "
                "COALESCE(SUM(COALESCE(p.pagu_blokir, 0)), 0) AS total_pagu_blokir, "
                "COALESCE(SUM(p.pagu_aktif - COALESCE(p.pagu_blokir, 0)), 0) AS total_pagu_efektif, "
                "COALESCE(SUM(COALESCE(rv.total_realisasi, 0)), 0) AS realisasi_verified "
                "FROM pagu_anggaran p "
                "JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
                "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
                "LEFT JOIN ("
                "  SELECT id_pagu, SUM(jumlah_realisasi) AS total_realisasi "
                "  FROM realisasi_anggaran "
                "  WHERE status = 'verified' "
                "  GROUP BY id_pagu"
                ") rv ON rv.id_pagu = p.id_pagu "
                f"{pagu_where} "
                "GROUP BY b.id_bagian, b.nama_bagian "
                "ORDER BY total_pagu_aktif DESC"
            )
        else:
            detail_sql = (
                "SELECT "
                f"{year_col}"
                "a.kode_akun, "
                "a.nama_akun, "
                "COALESCE(b.nama_bagian, 'Umum') AS nama_bagian, "
                "p.pagu_aktif, "
                "COALESCE(p.pagu_blokir, 0) AS pagu_blokir, "
                "(p.pagu_aktif - COALESCE(p.pagu_blokir, 0)) AS pagu_efektif, "
                "COALESCE(rv.total_realisasi, 0) AS realisasi_verified "
                "FROM pagu_anggaran p "
                "JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
                "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
                "LEFT JOIN ("
                "  SELECT id_pagu, SUM(jumlah_realisasi) AS total_realisasi "
                "  FROM realisasi_anggaran "
                "  WHERE status = 'verified' "
                "  GROUP BY id_pagu"
                ") rv ON rv.id_pagu = p.id_pagu "
                f"{pagu_where} "
                "ORDER BY a.kode_akun ASC"
            )
        detail_res = await _run_rows(detail_sql, user=user)

    summary_sql = (
        "SELECT "
        f"{year_col}"
        f"COALESCE((SELECT SUM(p.pagu_aktif) FROM pagu_anggaran p {pagu_where}), 0) AS total_pagu_aktif, "
        f"COALESCE((SELECT SUM(COALESCE(p.pagu_blokir, 0)) FROM pagu_anggaran p {pagu_where}), 0) AS total_pagu_blokir, "
        f"COALESCE((SELECT SUM(p.pagu_aktif - COALESCE(p.pagu_blokir, 0)) FROM pagu_anggaran p {pagu_where}), 0) AS total_pagu_efektif, "
        f"COALESCE((SELECT SUM(r.jumlah_realisasi) FROM realisasi_anggaran r {real_where}), 0) AS total_realisasi_verified, "
        f"(SELECT COUNT(*) FROM pagu_anggaran p {pagu_where}) AS jumlah_akun"
    )
    summary_res = await _run_rows(summary_sql, user=user)
    if not summary_res["ok"]:
        return None

    row = summary_res["rows"][0] if summary_res["rows"] else {}
    pagu_aktif = _parse_number(row.get("total_pagu_aktif"))
    pagu_blokir = _parse_number(row.get("total_pagu_blokir"))
    pagu_efektif = _parse_number(row.get("total_pagu_efektif"))
    realisasi_ver = _parse_number(row.get("total_realisasi_verified"))
    jumlah_akun = int(_parse_number(row.get("jumlah_akun")))
    sisa_efektif = pagu_efektif - realisasi_ver
    serapan_str = _fmt_percent(realisasi_ver, pagu_efektif if pagu_efektif > 0 else pagu_aktif)

    if year is not None:
        title_scope = f"Tahun Anggaran {year}" + ("" if explicit_year else " (Tahun Aktif)")
    else:
        title_scope = "Seluruh Tahun Anggaran"

    if jumlah_akun == 0 and realisasi_ver == 0:
        if available_years is None:
            # Only now is the list of fiscal years useful: it tells the user which years exist.
            available_years = await _fetch_available_years(user)
        text = (
            f"Belum terdapat data pagu maupun realisasi anggaran terverifikasi untuk **{title_scope}** "
            f"(sesuai hak akses akun Anda).\n\n"
            f"- **Total Pagu Aktif:** {_fmt_rupiah(0)}\n"
            f"- **Total Pagu Blokir:** {_fmt_rupiah(0)}\n"
            f"- **Total Pagu Efektif:** {_fmt_rupiah(0)}\n"
            f"- **Realisasi Terverifikasi:** {_fmt_rupiah(0)} (0,00%)\n"
            f"- **Sisa Anggaran Efektif:** {_fmt_rupiah(0)}"
            f"{_format_available_years_note(available_years)}"
        )
        return {"text": text, "used_database": True}

    lines = [
        f"### Ringkasan Anggaran — {title_scope}",
        "",
        f"- **Jumlah Akun Pagu:** {_fmt_int(jumlah_akun)} akun",
        f"- **Total Pagu Aktif:** {_fmt_rupiah(pagu_aktif)}",
        f"- **Total Pagu Blokir:** {_fmt_rupiah(pagu_blokir)}",
        f"- **Total Pagu Efektif:** {_fmt_rupiah(pagu_efektif)}",
        f"- **Realisasi Terverifikasi:** {_fmt_rupiah(realisasi_ver)} (**{serapan_str}**)",
        f"- **Sisa Anggaran Efektif:** {_fmt_rupiah(sisa_efektif)}",
    ]

    if detail_res is not None and detail_res["ok"] and detail_res["rows"]:
        if wants_per_bagian:
            lines.extend([
                "",
                "#### Rincian per Bagian / Subbagian",
                "",
                "| Bagian / Subbagian | Akun | Pagu Aktif | Pagu Blokir | Realisasi Terverifikasi | Sisa Efektif | Serapan |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for r in detail_res["rows"]:
                pa = _parse_number(r.get("total_pagu_aktif"))
                pb = _parse_number(r.get("total_pagu_blokir"))
                pe = _parse_number(r.get("total_pagu_efektif"))
                rv = _parse_number(r.get("realisasi_verified"))
                sisa = pe - rv
                pct = _fmt_percent(rv, pe if pe > 0 else pa)
                lines.append(
                    f"| {_escape_md(r.get('nama_bagian'))} | {_escape_md(r.get('jumlah_akun'))} | "
                    f"{_fmt_rupiah(pa)} | {_fmt_rupiah(pb)} | {_fmt_rupiah(rv)} | {_fmt_rupiah(sisa)} | {pct} |"
                )
        else:
            lines.extend([
                "",
                "#### Rincian per Akun Anggaran",
                "",
                "| Kode Akun | Nama Akun | Bagian | Pagu Aktif | Pagu Blokir | Realisasi Terverifikasi | Sisa Efektif | Serapan |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ])
            for r in detail_res["rows"]:
                pa = _parse_number(r.get("pagu_aktif"))
                pb = _parse_number(r.get("pagu_blokir"))
                pe = _parse_number(r.get("pagu_efektif"))
                rv = _parse_number(r.get("realisasi_verified"))
                sisa = pe - rv
                pct = _fmt_percent(rv, pe if pe > 0 else pa)
                lines.append(
                    f"| {_escape_md(r.get('kode_akun'))} | {_escape_md(r.get('nama_akun'))} | "
                    f"{_escape_md(r.get('nama_bagian'))} | {_fmt_rupiah(pa)} | {_fmt_rupiah(pb)} | "
                    f"{_fmt_rupiah(rv)} | {_fmt_rupiah(sisa)} | {pct} |"
                )
            if detail_res["truncated"]:
                lines.append("")
                lines.append(
                    f"*Menampilkan {len(detail_res['rows'])} akun pertama dari total {_fmt_int(jumlah_akun)} akun. "
                    "Total keseluruhan di atas tetap mencakup seluruh akun.*"
                )

    return {"text": "\n".join(lines), "used_database": True}


async def _handle_anggaran_rpd(message: str, *, user, history=None) -> Optional[Dict[str, Any]]:
    year, available_years = await _resolve_tahun_context(message, history, user)
    pagu_where = f"WHERE p.tahun = {year}" if year is not None else ""
    year_col = f"{year} AS tahun_anggaran, " if year is not None else ""
    sql = (
        "SELECT "
        f"{year_col}"
        "COALESCE(SUM(p.pagu_aktif), 0) AS pagu_aktif, "
        "COALESCE(SUM(COALESCE(p.pagu_blokir, 0)), 0) AS pagu_blokir, "
        "COALESCE(SUM(COALESCE(p.rpd_triwulan_1, 0)), 0) AS tw1, "
        "COALESCE(SUM(COALESCE(p.rpd_triwulan_2, 0)), 0) AS tw2, "
        "COALESCE(SUM(COALESCE(p.rpd_triwulan_3, 0)), 0) AS tw3, "
        "COALESCE(SUM(COALESCE(p.rpd_triwulan_4, 0)), 0) AS tw4, "
        "COUNT(*) AS jumlah_akun "
        f"FROM pagu_anggaran p {pagu_where}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    row = res["rows"][0] if res["rows"] else {}
    jumlah_akun = int(_parse_number(row.get("jumlah_akun")))
    label = f"Tahun Anggaran {year}" if year is not None else "Seluruh Tahun Anggaran"
    if jumlah_akun == 0:
        if available_years is None:
            available_years = await _fetch_available_years(user)
        return {
            "text": f"Belum terdapat data target RPD triwulan untuk **{label}**.{_format_available_years_note(available_years)}",
            "used_database": True,
        }

    pa = _parse_number(row.get("pagu_aktif"))
    pb = _parse_number(row.get("pagu_blokir"))
    pe = pa - pb
    tws = [
        ("Triwulan I", _parse_number(row.get("tw1"))),
        ("Triwulan II", _parse_number(row.get("tw2"))),
        ("Triwulan III", _parse_number(row.get("tw3"))),
        ("Triwulan IV", _parse_number(row.get("tw4"))),
    ]
    total_rpd = sum((val for _, val in tws), Decimal("0"))
    lines = [
        f"### Target RPD Triwulan — {label}",
        "",
        f"- **Total Pagu Aktif:** {_fmt_rupiah(pa)}",
        f"- **Total Pagu Blokir:** {_fmt_rupiah(pb)}",
        f"- **Total Pagu Efektif:** {_fmt_rupiah(pe)}",
        f"- **Total Target RPD (TW I–IV):** {_fmt_rupiah(total_rpd)}",
        "",
        "| Triwulan | Target RPD | Proporsi terhadap Pagu Efektif |",
        "| --- | ---: | ---: |",
    ]
    for name, val in tws:
        lines.append(f"| {name} | {_fmt_rupiah(val)} | {_fmt_percent(val, pe if pe > 0 else pa)} |")
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_anggaran_transaksi(message: str, *, user, history=None) -> Optional[Dict[str, Any]]:
    year = _extract_year(message, history)
    limit = _extract_limit(message, default=10)
    low = (message or "").lower()

    status_filter = None
    if re.search(r"\b(draft|draf)\b", low):
        status_filter = "draft"
    elif re.search(r"\b(diajukan|submitted|menunggu\s+verifikasi)\b", low):
        status_filter = "submitted"
    elif re.search(r"\b(terverifikasi|verified|disetujui|sah)\b", low):
        status_filter = "verified"
    elif re.search(r"\b(dikembalikan|rejected|ditolak)\b", low):
        status_filter = "rejected"

    only_sspb = bool(re.search(r"\b(sspb|koreksi)\b", low))

    conds = []
    if year is not None:
        conds.append(f"r.tahun = {year}")
    if status_filter:
        conds.append(f"r.status = '{status_filter}'")
    if only_sspb:
        conds.append("r.is_koreksi = 1")
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""

    summary_sql = (
        f"SELECT r.status, COUNT(*) AS jumlah, COALESCE(SUM(r.jumlah_realisasi), 0) AS total "
        f"FROM realisasi_anggaran r {where_sql} GROUP BY r.status ORDER BY jumlah DESC"
    )
    sum_res = await _run_rows(summary_sql, user=user)
    if not sum_res["ok"]:
        return None

    list_sql = (
        "SELECT r.nomor_dokumen, r.tanggal_transaksi, COALESCE(a.kode_akun, '-') AS kode_akun, "
        "COALESCE(a.nama_akun, '-') AS nama_akun, "
        "r.uraian_kegiatan, r.jumlah_realisasi, r.status, r.mekanisme_bayar "
        "FROM realisasi_anggaran r "
        "LEFT JOIN akun_anggaran a ON a.id_akun_anggaran = r.id_akun_anggaran "
        f"{where_sql} "
        f"ORDER BY r.tanggal_transaksi DESC, r.id_realisasi DESC LIMIT {limit}"
    )
    list_res = await _run_rows(list_sql, user=user)
    if not list_res["ok"]:
        return None

    if not sum_res["rows"] and not list_res["rows"]:
        return {"text": "Belum ada transaksi realisasi anggaran yang sesuai dengan kriteria tersebut.", "used_database": True}

    status_label = {"draft": "Draft", "submitted": "Diajukan", "verified": "Terverifikasi", "rejected": "Dikembalikan"}
    lines = ["### Rekap & Daftar Transaksi Realisasi Anggaran", ""]
    if sum_res["rows"]:
        for s in sum_res["rows"]:
            st = (s.get("status") or "").lower()
            lines.append(
                f"- **{status_label.get(st, st)}:** {s.get('jumlah')} transaksi "
                f"({_fmt_rupiah(_parse_number(s.get('total')))})"
            )
    if list_res["rows"]:
        lines.extend([
            "",
            "| No. Dokumen | Tanggal | Akun | Uraian | Jumlah | Status |",
            "| --- | --- | --- | --- | ---: | --- |",
        ])
        for r in list_res["rows"]:
            st = (r.get("status") or "").lower()
            lines.append(
                f"| {_escape_md(r.get('nomor_dokumen'))} | {_escape_md(r.get('tanggal_transaksi'))} | "
                f"{_escape_md(r.get('kode_akun'))} | {_escape_md(r.get('uraian_kegiatan'))[:80]} | "
                f"{_fmt_rupiah(_parse_number(r.get('jumlah_realisasi')))} | {status_label.get(st, st)} |"
            )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_anggaran_revisi(message: str, *, user, history=None) -> Optional[Dict[str, Any]]:
    year = _extract_year(message, history)
    limit = _extract_limit(message, default=15)
    where_sql = f"WHERE p.tahun = {year}" if year is not None else ""
    sql = (
        "SELECT rv.nomor_revisi, rv.jenis_revisi, rv.tanggal_revisi, a.kode_akun, a.nama_akun, "
        "rv.pagu_sebelum, rv.pagu_sesudah, (rv.pagu_sesudah - rv.pagu_sebelum) AS selisih_pagu, "
        "COALESCE(rl.realisasi_verified, 0) AS realisasi_verified, rv.alasan_revisi "
        "FROM revisi_anggaran rv "
        "JOIN pagu_anggaran p ON p.id_pagu = rv.id_pagu "
        "JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        "LEFT JOIN ("
        "  SELECT id_pagu, SUM(jumlah_realisasi) AS realisasi_verified "
        "  FROM realisasi_anggaran "
        "  WHERE status = 'verified' "
        "  GROUP BY id_pagu"
        ") rl ON rl.id_pagu = p.id_pagu "
        f"{where_sql} "
        f"ORDER BY rv.tanggal_revisi DESC, rv.id_revisi DESC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        suffix = f" Tahun Anggaran {year}" if year else ""
        return {"text": f"Belum terdapat riwayat revisi anggaran{suffix}.", "used_database": True}

    lines = [
        f"### Riwayat Revisi Anggaran ({len(res['rows'])} terbaru)",
        "",
        "| Nomor Revisi | Jenis | Tanggal | Akun | Pagu Sebelum | Pagu Sesudah | Selisih | Realisasi Terverifikasi | Alasan |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in res["rows"]:
        sebelum = _parse_number(r.get("pagu_sebelum"))
        sesudah = _parse_number(r.get("pagu_sesudah"))
        selisih = sesudah - sebelum
        selisih_prefix = "+" if selisih > 0 else ""
        real_ver = _parse_number(r.get("realisasi_verified"))
        lines.append(
            f"| {_escape_md(r.get('nomor_revisi'))} | {_escape_md(r.get('jenis_revisi'))} | "
            f"{_escape_md(r.get('tanggal_revisi'))} | {_escape_md(r.get('kode_akun'))} ({_escape_md(r.get('nama_akun'))[:35]}) | "
            f"{_fmt_rupiah(sebelum)} | {_fmt_rupiah(sesudah)} | "
            f"{selisih_prefix}{_fmt_rupiah(selisih)} | {_fmt_rupiah(real_ver)} | "
            f"{_escape_md(r.get('alasan_revisi'))[:60]} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_anggaran_akun(message: str, *, user) -> Optional[Dict[str, Any]]:
    sql = (
        "SELECT a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, 'Umum') AS nama_bagian, "
        "COALESCE(a.jenis_belanja, '-') AS jenis_belanja, a.status "
        "FROM akun_anggaran a "
        "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
        "ORDER BY a.kode_akun ASC LIMIT 30"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Belum ada data akun anggaran yang tersedia untuk hak akses akun Anda.", "used_database": True}
    lines = [
        f"### Daftar Akun Anggaran ({len(res['rows'])} ditampilkan)",
        "",
        "| Kode Akun | Nama Akun | Bagian | Jenis Belanja | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        lines.append(
            f"| {_escape_md(r.get('kode_akun'))} | {_escape_md(r.get('nama_akun'))} | "
            f"{_escape_md(r.get('nama_bagian'))} | {_escape_md(r.get('jenis_belanja'))} | "
            f"{_escape_md(r.get('status'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_anggaran_tahun(message: str, *, user) -> Optional[Dict[str, Any]]:
    sql = "SELECT tahun, status, tanggal_mulai, tanggal_selesai, COALESCE(deskripsi, '-') AS deskripsi FROM tahun_anggaran ORDER BY tahun DESC LIMIT 20"
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Belum ada data Tahun Anggaran di sistem.", "used_database": True}
    status_id = {"active": "Aktif", "draft": "Draft", "closed": "Ditutup"}
    lines = [
        "### Daftar Tahun Anggaran",
        "",
        "| Tahun | Status | Periode | Deskripsi |",
        "| --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        st = (r.get("status") or "").lower()
        lines.append(
            f"| {_escape_md(r.get('tahun'))} | **{status_id.get(st, st)}** | "
            f"{_escape_md(r.get('tanggal_mulai'))} s.d. {_escape_md(r.get('tanggal_selesai'))} | "
            f"{_escape_md(r.get('deskripsi'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_surat_rekap(message: str, *, user) -> Optional[Dict[str, Any]]:
    low = (message or "").lower()
    wants_masuk = "masuk" in low
    wants_keluar = "keluar" in low
    year = _extract_year(message)

    conds = []
    scope_label = "Seluruh Surat (Masuk & Keluar)"
    if wants_masuk and not wants_keluar:
        conds.append("kind = 'masuk'")
        scope_label = "Surat Masuk"
    elif wants_keluar and not wants_masuk:
        conds.append("kind = 'keluar'")
        scope_label = "Surat Keluar"
    if year is not None:
        conds.append(f"date >= '{year}-01-01' AND date <= '{year}-12-31'")
        scope_label += f" ({year})"

    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""

    sql = (
        f"SELECT kind, status, COUNT(*) AS jumlah FROM workflow_letter {where_sql} "
        "GROUP BY kind, status ORDER BY kind ASC, jumlah DESC"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": f"Saat ini terdapat **0** data pada **{scope_label}** (sesuai hak akses akun Anda).", "used_database": True}

    total = sum((int(_parse_number(r.get("jumlah"))) for r in res["rows"]), 0)
    lines = [
        f"### Rekap {scope_label}",
        "",
        f"- **Total:** **{_fmt_int(total)}** surat",
        "",
        "| Jenis | Status | Jumlah |",
        "| --- | --- | ---: |",
    ]
    for r in res["rows"]:
        kind_label = "Surat Masuk" if (r.get("kind") or "").lower() == "masuk" else "Surat Keluar"
        lines.append(f"| {kind_label} | {_escape_md(r.get('status'))} | {_escape_md(r.get('jumlah'))} |")
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_surat_list(message: str, *, user) -> Optional[Dict[str, Any]]:
    low = (message or "").lower()
    limit = _extract_limit(message, default=5)
    keyword = _extract_search_keyword(message)

    conds = []
    if "masuk" in low and "keluar" not in low:
        conds.append("kind = 'masuk'")
        title = "Daftar Surat Masuk"
    elif "keluar" in low and "masuk" not in low:
        conds.append("kind = 'keluar'")
        title = "Daftar Surat Keluar"
    else:
        title = "Daftar Surat"

    if _SURAT_OPEN_RE.search(message or ""):
        conds.append("status NOT IN ('completed', 'archived')")
        title += " Belum Selesai"
    else:
        for st_word, st_val in (
            ("draft", "draft"), ("draf", "draft"), ("menunggu", "submitted"), ("submitted", "submitted"),
            ("revisi", "revision"), ("disetujui", "approved"), ("terbit", "approved"),
            ("registered", "registered"), ("selesai", "completed"), ("arsip", "archived"),
        ):
            if re.search(rf"\bstatus\s+{st_word}\b|\b(?:yang|yg)\s+(?:masih\s+|msh\s+)?{st_word}\b", low):
                conds.append(f"status = '{st_val}'")
                break

    if keyword:
        conds.append(f"(subject LIKE '%{keyword}%' OR sender LIKE '%{keyword}%' OR recipient LIKE '%{keyword}%' OR number LIKE '%{keyword}%')")
    year = _extract_year(message)
    if year is not None:
        conds.append(f"date >= '{year}-01-01' AND date <= '{year}-12-31'")

    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = (
        f"SELECT kind, COALESCE(number, '-') AS nomor, subject, sender, recipient, date, status "
        f"FROM workflow_letter {where_sql} ORDER BY date DESC, id DESC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        suffix = f' dengan kata kunci "{keyword}"' if keyword else ""
        return {"text": f"Tidak ditemukan data {title.lower()}{suffix}.", "used_database": True}

    lines = [
        f"### {title} ({len(res['rows'])} terbaru)",
        "",
        "| Jenis | Nomor | Tanggal | Perihal | Pengirim / Tujuan | Status |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        kind_label = "Masuk" if (r.get("kind") or "").lower() == "masuk" else "Keluar"
        party = f"{_escape_md(r.get('sender'))} → {_escape_md(r.get('recipient'))}"
        lines.append(
            f"| {kind_label} | {_escape_md(r.get('nomor'))} | {_escape_md(r.get('date'))} | "
            f"{_escape_md(r.get('subject'))[:70]} | {party[:55]} | {_escape_md(r.get('status'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_surat_tugas(message: str, *, user) -> Optional[Dict[str, Any]]:
    limit = _extract_limit(message, default=10)
    # Detect specific Surat Tugas number (e.g. 089/HR.01.2-ST/71/V/2026) or place/keyword
    m_num = re.search(r"\b(\d{1,4}/[A-Za-z0-9./-]{4,})\b", message or "")
    conds = []
    if m_num:
        safe_num = _sanitize_like_keyword(m_num.group(1))
        if safe_num:
            conds.append(f"st.nomor_tugas LIKE '%{safe_num}%'")
    else:
        kw = _extract_search_keyword(message)
        if kw:
            conds.append(f"(st.nomor_tugas LIKE '%{kw}%' OR st.maksud_tugas LIKE '%{kw}%' OR st.tempat_tugas LIKE '%{kw}%')")
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""

    sql = (
        "SELECT st.id_surat_tugas, st.nomor_tugas, st.maksud_tugas, st.tempat_tugas, "
        "st.tanggal_mulai, st.tanggal_selesai, COALESCE(st.beban_anggaran, '-') AS beban_anggaran, "
        "COALESCE(a.kode_akun, '-') AS kode_akun, COALESCE(a.nama_akun, '-') AS nama_akun "
        "FROM surat_tugas st "
        "LEFT JOIN pagu_anggaran p ON p.id_pagu = st.id_pagu "
        "LEFT JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        f"{where_sql} "
        f"ORDER BY st.tanggal_mulai DESC, st.id_surat_tugas DESC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Belum ada data Surat Tugas yang tersedia sesuai hak akses akun Anda.", "used_database": True}

    # Multi-hop lookup: fetch assigned pelaksana (pegawai + peran_tugas) for matched Surat Tugas
    st_ids = [r.get("id_surat_tugas") for r in res["rows"] if str(r.get("id_surat_tugas") or "").isdigit()]
    pelaksana_by_st: Dict[str, List[str]] = {}
    if st_ids:
        pel_sql = (
            "SELECT sp.id_surat_tugas, p.nama, COALESCE(sp.peran_tugas, 'Pelaksana') AS peran_tugas "
            "FROM surat_tugas_pelaksana sp "
            "JOIN pegawai p ON p.id_pegawai = sp.id_pegawai "
            f"WHERE sp.id_surat_tugas IN ({', '.join(st_ids)}) "
            "ORDER BY sp.id_pelaksana ASC LIMIT 40"
        )
        pel_res = await _run_rows(pel_sql, user=user)
        if pel_res["ok"]:
            for pr in pel_res["rows"]:
                sid = str(pr.get("id_surat_tugas") or "")
                pelaksana_by_st.setdefault(sid, []).append(
                    f"{_escape_md(pr.get('nama'))} ({_escape_md(pr.get('peran_tugas'))})"
                )

    lines = [
        f"### Daftar Surat Tugas ({len(res['rows'])} terbaru)",
        "",
        "| Nomor Tugas | Maksud Tugas | Tempat | Jadwal | Pelaksana | Beban Akun Anggaran |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        sid = str(r.get("id_surat_tugas") or "")
        pel_str = "; ".join(pelaksana_by_st.get(sid, [])) or "-"
        kode_ak = (r.get("kode_akun") or "-").strip()
        nama_ak = (r.get("nama_akun") or "-").strip()
        if kode_ak != "-":
            akun_str = f"{_escape_md(kode_ak)} — {_escape_md(nama_ak)}"
        else:
            akun_str = _escape_md(r.get("beban_anggaran"))
        lines.append(
            f"| {_escape_md(r.get('nomor_tugas'))} | {_escape_md(r.get('maksud_tugas'))[:70]} | "
            f"{_escape_md(r.get('tempat_tugas'))} | {_escape_md(r.get('tanggal_mulai'))} s.d. {_escape_md(r.get('tanggal_selesai'))} | "
            f"{pel_str} | {akun_str} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_disposisi(message: str, *, user) -> Optional[Dict[str, Any]]:
    limit = _extract_limit(message, default=10)
    sql = (
        "SELECT d.tanggal_disposisi, p.nama AS penerima, d.status, d.instruksi "
        "FROM disposisi d "
        "LEFT JOIN pegawai p ON p.id_pegawai = d.id_pegawai "
        f"ORDER BY d.tanggal_disposisi DESC, d.id_disposisi DESC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Belum ada data disposisi yang tersedia sesuai hak akses akun Anda.", "used_database": True}
    lines = [
        f"### Daftar Disposisi ({len(res['rows'])} terbaru)",
        "",
        "| Tanggal | Penerima | Status | Instruksi |",
        "| --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        lines.append(
            f"| {_escape_md(r.get('tanggal_disposisi'))} | {_escape_md(r.get('penerima'))} | "
            f"{_escape_md(r.get('status'))} | {_escape_md(r.get('instruksi'))[:80]} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_klasifikasi_jenis(message: str, *, user) -> Optional[Dict[str, Any]]:
    if _JENIS_SURAT_RE.search(message or ""):
        res = await _run_rows("SELECT kode_jenis, nama_jenis, format_nomor FROM jenis_surat ORDER BY kode_jenis ASC LIMIT 30", user=user)
        if not res["ok"]:
            return None
        if not res["rows"]:
            return {"text": "Belum ada master jenis surat di database.", "used_database": True}
        lines = [
            f"### Daftar Jenis Surat ({len(res['rows'])})",
            "",
            "| Kode | Nama Jenis Surat | Format Nomor |",
            "| --- | --- | --- |",
        ]
        for r in res["rows"]:
            lines.append(f"| {_escape_md(r.get('kode_jenis'))} | {_escape_md(r.get('nama_jenis'))} | `{_escape_md(r.get('format_nomor'))}` |")
        return {"text": "\n".join(lines), "used_database": True}

    keyword = _extract_search_keyword(message)
    where_sql = f"WHERE kode_klasifikasi LIKE '%{keyword}%' OR nama_klasifikasi LIKE '%{keyword}%'" if keyword else ""
    res = await _run_rows(
        "SELECT kode_klasifikasi, nama_klasifikasi, kategori_utama, retensi_aktif_tahun, "
        "retensi_aktif_bulan, retensi_inaktif_tahun, default_nasib_akhir, hak_akses "
        f"FROM kode_klasifikasi_arsip {where_sql} ORDER BY kode_klasifikasi ASC LIMIT 25",
        user=user,
    )
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Tidak ditemukan kode klasifikasi arsip yang cocok.", "used_database": True}
    lines = [
        f"### Kode Klasifikasi Arsip ({len(res['rows'])} ditampilkan)",
        "",
        "| Kode | Nama Klasifikasi | Kategori | Retensi Aktif/Inaktif | Nasib Akhir | Hak Akses |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        aktif_th = r.get("retensi_aktif_tahun") or 0
        aktif_bln = r.get("retensi_aktif_bulan") or 0
        aktif_str = f"{aktif_th} th {aktif_bln} bln" if aktif_bln else f"{aktif_th} th"
        if aktif_th == 0 and aktif_bln:
            aktif_str = f"{aktif_bln} bln"
        lines.append(
            f"| {_escape_md(r.get('kode_klasifikasi'))} | {_escape_md(r.get('nama_klasifikasi'))} | "
            f"{_escape_md(r.get('kategori_utama'))} | {aktif_str} / "
            f"{_escape_md(r.get('retensi_inaktif_tahun'))} th | {_escape_md(r.get('default_nasib_akhir') or 'musnah')} | "
            f"{_escape_md(r.get('hak_akses'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_arsip_rekap(message: str, *, user) -> Optional[Dict[str, Any]]:
    low = (message or "").lower()
    if re.search(r"\b(skkaad|hak\s+akses|rahasia|terbatas)\b", low):
        group_col, group_label = "hak_akses", "Hak Akses (SKKAAD)"
    elif re.search(r"\b(retensi|jra|susut|inaktif)\b", low):
        group_col, group_label = "status_retensi", "Status Retensi (JRA)"
    elif re.search(r"\b(sumber|modul)\b", low):
        group_col, group_label = "sumber_modul", "Sumber Modul"
    else:
        group_col, group_label = "kategori", "Kategori Arsip"

    year = _extract_year(message)
    year_cond = f" AND tanggal_dokumen >= '{year}-01-01' AND tanggal_dokumen <= '{year}-12-31'" if year is not None else ""
    sql = (
        f"SELECT COALESCE({group_col}, 'Lainnya') AS kelompok, COUNT(*) AS jumlah "
        "FROM dokumen_arsip "
        f"WHERE (status_hapus = 0 OR status_hapus IS NULL){year_cond} "
        f"GROUP BY {group_col} ORDER BY jumlah DESC"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": "Saat ini terdapat **0** dokumen arsip aktif yang dapat diakses oleh akun Anda.", "used_database": True}

    total = sum((int(_parse_number(r.get("jumlah"))) for r in res["rows"]), 0)
    year_suffix = f" Tahun {year}" if year is not None else ""
    lines = [
        f"### Rekap Dokumen Arsip Aktif{year_suffix} (berdasarkan {group_label})",
        "",
        f"- **Total Arsip Aktif:** **{_fmt_int(total)}** dokumen",
        "",
        f"| {group_label} | Jumlah |",
        "| --- | ---: |",
    ]
    for r in res["rows"]:
        lines.append(f"| {_escape_md(r.get('kelompok'))} | {_escape_md(r.get('jumlah'))} |")
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_arsip_list(message: str, *, user) -> Optional[Dict[str, Any]]:
    low = (message or "").lower()
    limit = _extract_limit(message, default=10)
    keyword = _extract_search_keyword(message)

    conds = ["(status_hapus = 0 OR status_hapus IS NULL)"]
    title = "Daftar Dokumen Arsip Terbaru"
    if "vital" in low:
        conds.append("arsip_vital = 1")
        title = "Daftar Arsip Vital"
    if "legal hold" in low or "legal_hold" in low:
        conds.append("legal_hold = 1")
        title = "Daftar Arsip Status Legal Hold"
    if "siap susut" in low or "siap_susut" in low:
        conds.append("status_retensi = 'siap_susut'")
        title = "Daftar Arsip Siap Susut"
    elif "inaktif" in low:
        conds.append("status_retensi = 'inaktif'")
        title = "Daftar Arsip Inaktif"
    if keyword:
        conds.append(f"(nama_dokumen LIKE '%{keyword}%' OR nomor_dokumen LIKE '%{keyword}%' OR kategori LIKE '%{keyword}%')")
        title = f'Hasil Pencarian Arsip: "{keyword}"'
    year = _extract_year(message)
    if year is not None:
        conds.append(f"tanggal_dokumen >= '{year}-01-01' AND tanggal_dokumen <= '{year}-12-31'")
        title += f" ({year})"

    where_sql = "WHERE " + " AND ".join(conds)
    sql = (
        "SELECT nomor_dokumen, nama_dokumen, kategori, tanggal_dokumen, hak_akses, status_retensi "
        f"FROM dokumen_arsip {where_sql} "
        f"ORDER BY tanggal_dokumen DESC, id_dokumen DESC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": f"Tidak ditemukan dokumen untuk **{title}** (sesuai hak akses akun Anda).", "used_database": True}

    lines = [
        f"### {title} ({len(res['rows'])} ditampilkan)",
        "",
        "| Nomor Dokumen | Nama Dokumen | Kategori | Tanggal | Hak Akses | Retensi |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        lines.append(
            f"| {_escape_md(r.get('nomor_dokumen'))} | {_escape_md(r.get('nama_dokumen'))[:65]} | "
            f"{_escape_md(r.get('kategori'))} | {_escape_md(r.get('tanggal_dokumen'))} | "
            f"{_escape_md(r.get('hak_akses'))} | {_escape_md(r.get('status_retensi'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_pegawai_bagian(message: str, *, user) -> Optional[Dict[str, Any]]:
    low = (message or "").lower()
    # Asking specifically for list of Bagian / Subbagian
    if re.search(r"\b(subbagian|sub\s+bagian|bagian)\b", low) and not re.search(r"\b(pegawai|pegawi|staf|staff|karyawan|siapa)\b", low):
        sql = (
            "SELECT b.kode_bagian, b.nama_bagian, COUNT(p.id_pegawai) AS jumlah_pegawai "
            "FROM bagian b LEFT JOIN pegawai p ON p.id_bagian = b.id_bagian "
            "GROUP BY b.id_bagian, b.kode_bagian, b.nama_bagian ORDER BY b.kode_bagian ASC"
        )
        res = await _run_rows(sql, user=user)
        if not res["ok"]:
            return None
        if not res["rows"]:
            return {"text": "Belum ada data bagian/subbagian di sistem.", "used_database": True}
        lines = [
            f"### Daftar Bagian & Subbagian ({len(res['rows'])})",
            "",
            "| Kode | Nama Bagian / Subbagian | Jumlah Pegawai |",
            "| --- | --- | ---: |",
        ]
        for r in res["rows"]:
            lines.append(
                f"| {_escape_md(r.get('kode_bagian'))} | {_escape_md(r.get('nama_bagian'))} | "
                f"{_escape_md(r.get('jumlah_pegawai'))} |"
            )
        return {"text": "\n".join(lines), "used_database": True}

    # Employee count / breakdown per bagian
    if re.search(r"\b(berapa|jumlah|total|rekap)\b", low) and not re.search(r"\b(daftar|tampilkan|siapa|cari)\b", low):
        sql = (
            "SELECT COALESCE(b.nama_bagian, 'Tanpa Bagian') AS nama_bagian, COUNT(p.id_pegawai) AS jumlah "
            "FROM pegawai p LEFT JOIN bagian b ON b.id_bagian = p.id_bagian "
            "GROUP BY b.id_bagian, b.nama_bagian ORDER BY jumlah DESC"
        )
        res = await _run_rows(sql, user=user)
        if not res["ok"]:
            return None
        total = sum((int(_parse_number(r.get("jumlah"))) for r in res["rows"]), 0)
        lines = [
            "### Rekap Jumlah Pegawai per Bagian",
            "",
            f"- **Total Pegawai Terdaftar:** **{_fmt_int(total)}** orang",
            "",
            "| Bagian / Subbagian | Jumlah Pegawai |",
            "| --- | ---: |",
        ]
        for r in res["rows"]:
            lines.append(f"| {_escape_md(r.get('nama_bagian'))} | {_escape_md(r.get('jumlah'))} |")
        return {"text": "\n".join(lines), "used_database": True}

    # Employee listing (with optional bagian/name keyword)
    limit = _extract_limit(message, default=20)
    keyword = _extract_search_keyword(message)
    if not keyword:
        m_bag = re.search(r"\b(?:di|pada)\s+(?:sub)?bagian\s+([0-9A-Za-zÀ-ÿ\s\-]{2,40})", message or "", re.IGNORECASE)
        if m_bag:
            keyword = _sanitize_like_keyword(m_bag.group(1))
    if not keyword:
        m_jab = re.search(r"\b(sekretaris|kasubbag|kepala\s+bagian|operator|verifikator|admin)\b", message or "", re.IGNORECASE)
        if m_jab:
            keyword = _sanitize_like_keyword(m_jab.group(1))
    where_sql = (
        f"WHERE p.nama LIKE '%{keyword}%' OR p.jabatan LIKE '%{keyword}%' OR b.nama_bagian LIKE '%{keyword}%' OR b.kode_bagian LIKE '%{keyword}%'"
        if keyword
        else ""
    )
    sql = (
        "SELECT p.nama, COALESCE(p.jabatan, '-') AS jabatan, COALESCE(b.nama_bagian, '-') AS nama_bagian, p.role "
        "FROM pegawai p LEFT JOIN bagian b ON b.id_bagian = p.id_bagian "
        f"{where_sql} ORDER BY p.nama ASC LIMIT {limit}"
    )
    res = await _run_rows(sql, user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        suffix = f' dengan kata kunci "{keyword}"' if keyword else ""
        return {"text": f"Tidak ditemukan data pegawai{suffix}.", "used_database": True}

    lines = [
        f"### Daftar Pegawai ({len(res['rows'])} ditampilkan)",
        "",
        "| Nama | Jabatan | Bagian / Subbagian | Peran |",
        "| --- | --- | --- | --- |",
    ]
    for r in res["rows"]:
        lines.append(
            f"| {_escape_md(r.get('nama'))} | {_escape_md(r.get('jabatan'))} | "
            f"{_escape_md(r.get('nama_bagian'))} | {_escape_md(r.get('role'))} |"
        )
    return {"text": "\n".join(lines), "used_database": True}


async def _handle_arsip_content_rag(message: str, *, user) -> Optional[Dict[str, Any]]:
    chunks = await kirana_doc_rag.retrieve_chunks(message, user=user, top_k=3)
    if not chunks:
        return {
            "text": (
                "Maaf, tidak ditemukan ketentuan atau isi dokumen yang cocok pada arsip maupun surat "
                "yang dapat diakses oleh akun Anda."
            ),
            "used_database": True,
            "doc_chunks": [],
        }
    return {
        "text": kirana_doc_rag.format_extractive_answer(message, chunks),
        "used_database": True,
        "doc_chunks": chunks,
    }


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def resolve_query(
    message: str,
    *,
    user=None,
    history: Optional[Sequence[Dict[str, str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve supported PTP-KPU intents deterministically via RBAC-scoped `kirana_db.run_query`.

    Returns `{"text": ..., "used_database": bool}` or `None` if no handler applies.
    """
    text = (message or "").strip()
    if not text:
        return None
    if _HELP_CAPABILITY_RE.match(text):
        return {"text": _help_reply(), "used_database": False}
    if _is_security_violation(text):
        return {"text": _security_refusal_reply(), "used_database": False}
    if _is_write_attempt(text, history):
        return {"text": _write_refusal_reply(text), "used_database": False}
    if user is None:
        return None

    intent = match_data_intent(text)
    if intent is None and _is_complex_budget_query(text):
        if _RPD_RE.search(text):
            intent = "anggaran_rpd"
        elif _TRANSAKSI_BUDGET_RE.search(text):
            intent = "anggaran_transaksi"
        elif _REVISI_BUDGET_RE.search(text) and not _BREAKDOWN_RE.search(text):
            intent = "anggaran_revisi"
        else:
            intent = "anggaran_summary_rincian"
    if intent is None:
        return None

    if intent == "anggaran_summary_rincian":
        return await _handle_anggaran_summary_rincian(text, user=user, history=history)
    if intent == "anggaran_rpd":
        return await _handle_anggaran_rpd(text, user=user, history=history)
    if intent == "anggaran_transaksi":
        return await _handle_anggaran_transaksi(text, user=user, history=history)
    if intent == "anggaran_revisi":
        return await _handle_anggaran_revisi(text, user=user, history=history)
    if intent == "anggaran_akun":
        return await _handle_anggaran_akun(text, user=user)
    if intent == "anggaran_tahun":
        return await _handle_anggaran_tahun(text, user=user)
    if intent == "surat_rekap":
        return await _handle_surat_rekap(text, user=user)
    if intent == "surat_list":
        return await _handle_surat_list(text, user=user)
    if intent == "surat_tugas":
        return await _handle_surat_tugas(text, user=user)
    if intent == "disposisi":
        return await _handle_disposisi(text, user=user)
    if intent == "klasifikasi_jenis":
        return await _handle_klasifikasi_jenis(text, user=user)
    if intent == "arsip_content_rag":
        return await _handle_arsip_content_rag(text, user=user)
    if intent == "arsip_rekap":
        return await _handle_arsip_rekap(text, user=user)
    if intent == "arsip_list":
        return await _handle_arsip_list(text, user=user)
    if intent == "pegawai_bagian":
        return await _handle_pegawai_bagian(text, user=user)
    return None
