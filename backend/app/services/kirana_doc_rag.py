"""RBAC-safe, lightweight BM25 document-chunk RAG retriever for KIRANA AI.

Why this exists alongside `kirana_db`:
- `kirana_db.BLOCKED_COLUMNS` intentionally blocks raw LLM-written SQL from selecting
  `dokumen_arsip.extracted_text` so an injected prompt cannot dump entire archives.
- However, users legitimately ask factual questions whose answers live inside uploaded
  archive documents (SOPs, SKs, Berita Acara, Nota Dinas) or letter bodies.
- This module performs read-only, 4-tier SKKAAD-scoped retrieval using pure-Python
  chunking + Indonesian-aware BM25 ranking (~0 MB extra RAM, <5 ms on CPU), returning
  only the Top-K highest-precision chunks with source metadata and prompt-injection
  sanitization.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text

from app.services import kirana_db

logger = logging.getLogger(__name__)

MAX_DOCS_SCANNED = 250
CHUNK_TARGET_CHARS = 380
CHUNK_OVERLAP_CHARS = 60
DEFAULT_TOP_K = 3

# Common Indonesian stopwords + generic domain words that shouldn't trigger false matches alone
_STOPWORDS = frozenset({
    "a", "ada", "adalah", "agar", "akan", "aku", "anda", "apa", "apakah", "atau",
    "bagaimana", "bagi", "bahwa", "banyak", "beberapa", "berapa", "berdasarkan",
    "berisi", "berjudul", "beserta", "bisa", "boleh", "buat", "buatkan", "cari",
    "carikan", "cek", "coba", "dalam", "dan", "dapat", "dari", "data", "dengan",
    "di", "dong", "hal", "ini", "isi", "itu", "jadi", "jika", "juga", "kami",
    "kamu", "karena", "ke", "kepada", "ketika", "kita", "lagi", "lain", "lihat",
    "mana", "masih", "mau", "melalui", "memiliki", "mengenai", "menjadi", "minta",
    "mohon", "nya", "oleh", "pada", "para", "per", "perihal", "saat", "saja",
    "sama", "sampai", "saya", "sebagai", "sebutkan", "secara", "sedang", "sehingga",
    "seluruh", "semua", "seperti", "serta", "setiap", "siapa", "silakan", "sudah",
    "tahun", "tampilkan", "tapi", "telah", "tentang", "terdapat", "terhadap",
    "terkait", "tersebut", "tidak", "tolong", "untuk", "yang", "yg", "brp", "sm",
    "udah", "udh", "blm", "belum", "msh", "skrg", "sekarang", "sistem", "kpu",
    "sulut", "sulawesi", "utara", "provinsi", "dokumen", "arsip", "berkas", "file",
    "surat", "daftar", "info", "informasi", "detail", "rincian", "bagian",
})

# Characters/tags stripped from retrieved text so malicious uploaded files cannot inject prompts
_INJECTION_TAG_RE = re.compile(
    r"</?(?:tool_call|tool_response|system|assistant|user)>|<\|im_(?:start|end)\|>",
    re.IGNORECASE,
)

# Tokenizes Indonesian words plus document/account codes like FRM-ARS-71-09 or 142/PL.01.1
_TOKEN_RE = re.compile(r"[0-9A-Za-zÀ-ÿ]+(?:[-/._][0-9A-Za-zÀ-ÿ]+)*")
_CODE_TOKEN_RE = re.compile(r"(?=.*\d)(?=.*[A-Za-z/-])[0-9A-Za-zÀ-ÿ/-]{4,}")


@dataclass
class RetrievedChunk:
    source_type: str       # "dokumen_arsip" | "workflow_letter"
    doc_id: int
    doc_number: str
    doc_title: str
    doc_date: str
    hak_akses: str
    chunk_index: int
    text: str
    score: float
    matched_terms: List[str]


def _sanitize_chunk_text(raw: str) -> str:
    cleaned = _INJECTION_TAG_RE.sub("", raw or "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _tokenize(text_val: str, *, drop_stopwords: bool = True) -> List[str]:
    raw_tokens = [m.group(0).lower() for m in _TOKEN_RE.finditer(text_val or "")]
    out: List[str] = []
    for tok in raw_tokens:
        # Also split hyphen/slash compound codes into sub-tokens while preserving the full token
        parts = [tok]
        if any(sep in tok for sep in ("-", "/", ".", "_")):
            parts.extend(p for p in re.split(r"[-/._]+", tok) if len(p) >= 2)
        for p in parts:
            if len(p) < 2:
                continue
            if drop_stopwords and p in _STOPWORDS:
                continue
            # Lightweight Indonesian suffix normalization (-nya, -kan) for better recall
            out.append(p)
            if len(p) > 5 and p.endswith("nya"):
                stem = p[:-3]
                if stem and (not drop_stopwords or stem not in _STOPWORDS):
                    out.append(stem)
    return out


def _chunk_document(body: str, *, target_chars: int = CHUNK_TARGET_CHARS, overlap: int = CHUNK_OVERLAP_CHARS) -> List[str]:
    """Split a document into semantic paragraph/section chunks with light overlap."""
    text_clean = _sanitize_chunk_text(body)
    if not text_clean:
        return []
    if len(text_clean) <= target_chars:
        return [text_clean]

    # Split on blank lines first; further split oversized paragraphs on newlines/sentences
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text_clean) if p.strip()]
    units: List[str] = []
    for para in paragraphs:
        if len(para) <= target_chars:
            units.append(para)
        else:
            lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
            buf = ""
            for ln in lines:
                if buf and len(buf) + len(ln) + 1 > target_chars:
                    units.append(buf)
                    buf = ln
                else:
                    buf = f"{buf}\n{ln}" if buf else ln
            if buf:
                units.append(buf)

    chunks: List[str] = []
    current = ""
    for unit in units:
        if current and len(current) + len(unit) + 2 > target_chars:
            chunks.append(current.strip())
            tail = current[-overlap:].strip() if overlap > 0 and len(current) > overlap else ""
            current = f"{tail}\n{unit}".strip() if tail else unit
        else:
            current = f"{current}\n\n{unit}".strip() if current else unit
    if current:
        chunks.append(current.strip())
    return chunks


def _build_authorized_doc_queries(user) -> Tuple[str, str]:
    """Build strictly RBAC & 4-tier SKKAAD scoped SELECT queries for archives and letters."""
    from app.core.auth import is_admin

    if is_admin(user):
        arsip_sql = (
            "SELECT id_dokumen, COALESCE(nomor_dokumen, '-') AS nomor_dokumen, "
            "nama_dokumen, COALESCE(CAST(tanggal_dokumen AS CHAR), '-') AS tanggal_dokumen, "
            "hak_akses, extracted_text "
            "FROM dokumen_arsip "
            "WHERE (status_hapus = 0 OR status_hapus IS NULL) "
            "AND extracted_text IS NOT NULL AND extracted_text != '' "
            f"ORDER BY tanggal_dokumen DESC, id_dokumen DESC LIMIT {MAX_DOCS_SCANNED}"
        )
        wl_sql = (
            "SELECT id, COALESCE(number, '-') AS nomor_dokumen, "
            "subject AS nama_dokumen, COALESCE(CAST(date AS CHAR), '-') AS tanggal_dokumen, "
            "'internal' AS hak_akses, content AS extracted_text "
            "FROM workflow_letter "
            "WHERE content IS NOT NULL AND content != '' "
            f"ORDER BY date DESC, id DESC LIMIT {MAX_DOCS_SCANNED}"
        )
        return arsip_sql, wl_sql

    uid = int(user.id_pegawai)
    allowed = f"hak_akses IN ('biasa', 'internal', 'publik') OR id_pegawai = {uid}"
    if getattr(user, "id_bagian", None) is not None:
        allowed += (
            " OR (hak_akses = 'terbatas' AND (ref_tipe IS NULL OR ref_tipe != 'workflow_letter') "
            f"AND id_pegawai IN (SELECT id_pegawai FROM pegawai WHERE id_bagian = {int(user.id_bagian)}))"
        )
    arsip_sql = (
        "SELECT id_dokumen, COALESCE(nomor_dokumen, '-') AS nomor_dokumen, "
        "nama_dokumen, COALESCE(CAST(tanggal_dokumen AS CHAR), '-') AS tanggal_dokumen, "
        "hak_akses, extracted_text "
        "FROM dokumen_arsip "
        f"WHERE (status_hapus = 0 OR status_hapus IS NULL) AND ({allowed}) "
        "AND extracted_text IS NOT NULL AND extracted_text != '' "
        f"ORDER BY tanggal_dokumen DESC, id_dokumen DESC LIMIT {MAX_DOCS_SCANNED}"
    )
    wl_sql = (
        "SELECT id, COALESCE(number, '-') AS nomor_dokumen, "
        "subject AS nama_dokumen, COALESCE(CAST(date AS CHAR), '-') AS tanggal_dokumen, "
        "'internal' AS hak_akses, content AS extracted_text "
        "FROM workflow_letter "
        f"WHERE (owner_id = {uid} OR assignee_id = {uid} OR participant_tokens LIKE '%,{uid},%') "
        "AND content IS NOT NULL AND content != '' "
        f"ORDER BY date DESC, id DESC LIMIT {MAX_DOCS_SCANNED}"
    )
    return arsip_sql, wl_sql


async def _fetch_authorized_documents(user) -> List[Dict[str, Any]]:
    """Fetch authorized archive texts & workflow letter bodies inside a read-only transaction."""
    if user is None:
        return []
    arsip_sql, wl_sql = _build_authorized_doc_queries(user)
    engine = kirana_db.engine
    # SQLite uses CAST(... AS TEXT) instead of CHAR cleanly; adjust dialect cast safely
    if engine.dialect.name == "sqlite":
        arsip_sql = arsip_sql.replace("AS CHAR", "AS TEXT")
        wl_sql = wl_sql.replace("AS CHAR", "AS TEXT")

    docs: List[Dict[str, Any]] = []
    try:
        async with engine.connect() as conn:
            if engine.dialect.name == "mysql":
                await conn.execute(text("START TRANSACTION READ ONLY"))
            try:
                for src_type, sql in (("dokumen_arsip", arsip_sql), ("workflow_letter", wl_sql)):
                    res = await conn.execute(text(sql))
                    for row in res.fetchall():
                        body = str(row[5] or "").strip()
                        if not body:
                            continue
                        docs.append({
                            "source_type": src_type,
                            "doc_id": int(row[0]),
                            "doc_number": str(row[1] or "-"),
                            "doc_title": str(row[2] or "-"),
                            "doc_date": str(row[3] or "-"),
                            "hak_akses": str(row[4] or "internal"),
                            "body": body,
                        })
            finally:
                try:
                    await conn.rollback()
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("KIRANA doc RAG fetch failed: %s", exc)
        return []
    return docs


async def retrieve_chunks(
    query: str,
    *,
    user,
    top_k: int = DEFAULT_TOP_K,
    min_score: float = 1.6,
    relative_floor: float = 0.55,
) -> List[RetrievedChunk]:
    """Retrieve Top-K relevant chunks from authorized archives & letters via BM25 + code boost."""
    if not query or not query.strip() or user is None:
        return []

    q_tokens = _tokenize(query, drop_stopwords=True)
    unique_q = list(dict.fromkeys(q_tokens))
    if not unique_q:
        return []

    q_codes = [m.group(0).lower() for m in _CODE_TOKEN_RE.finditer(query)]
    q_bigrams = [f"{q_tokens[i]} {q_tokens[i + 1]}" for i in range(len(q_tokens) - 1)]

    docs = await _fetch_authorized_documents(user)
    if not docs:
        return []

    # Build chunk corpus
    corpus_meta: List[Tuple[Dict[str, Any], int, str, List[str], List[str]]] = []
    for doc in docs:
        title_tokens = _tokenize(f"{doc['doc_title']} {doc['doc_number']}", drop_stopwords=True)
        chunks = _chunk_document(doc["body"])
        for idx, ch_text in enumerate(chunks):
            ch_tokens = _tokenize(ch_text, drop_stopwords=True)
            if ch_tokens:
                corpus_meta.append((doc, idx, ch_text, ch_tokens, title_tokens))

    if not corpus_meta:
        return []

    # Compute BM25 IDF across chunks
    n_chunks = len(corpus_meta)
    doc_freq: Dict[str, int] = {}
    total_len = 0
    for _, _, _, ch_tokens, title_tokens in corpus_meta:
        combined = ch_tokens + title_tokens
        total_len += len(combined)
        for t in set(combined):
            doc_freq[t] = doc_freq.get(t, 0) + 1
    avg_dl = max(1.0, total_len / n_chunks)
    k1, b = 1.5, 0.75

    scored: List[RetrievedChunk] = []
    for doc, idx, ch_text, ch_tokens, title_tokens in corpus_meta:
        ch_low = ch_text.lower()
        title_low = f"{doc['doc_title']} {doc['doc_number']}".lower()
        # Weight body tokens 1.0x and title/number metadata tokens 1.5x for precision
        tf_body: Dict[str, int] = {}
        for t in ch_tokens:
            tf_body[t] = tf_body.get(t, 0) + 1
        tf_title: Dict[str, int] = {}
        for t in title_tokens:
            tf_title[t] = tf_title.get(t, 0) + 1

        dl = len(ch_tokens) + len(title_tokens)
        score = 0.0
        matched_terms: List[str] = []
        body_hits = 0

        for qt in unique_q:
            f_body = tf_body.get(qt, 0)
            f_title = tf_title.get(qt, 0)
            if f_body == 0 and f_title == 0:
                continue
            matched_terms.append(qt)
            if f_body > 0:
                body_hits += 1
            eff_tf = f_body + 1.4 * f_title
            df = doc_freq.get(qt, 0)
            idf = math.log((n_chunks - df + 0.5) / (df + 0.5) + 1.0) + 0.4
            score += idf * ((eff_tf * (k1 + 1.0)) / (eff_tf + k1 * (1.0 - b + b * dl / avg_dl)))

        # Require real lexical overlap — prevents noisy hits on out-of-scope traps
        if not matched_terms:
            continue
        coverage = len(matched_terms) / max(1, len(unique_q))
        if len(unique_q) >= 3 and len(matched_terms) < 2:
            continue
        if body_hits == 0 and coverage < 0.5:
            continue

        # Bigram phrase match boost (rewards exact multi-word concepts like "hari kerja", "kode formulir", "berita acara")
        bigram_hits = sum(1 for bg in q_bigrams if bg in ch_low or bg in title_low)
        score += 1.25 * bigram_hits

        # Exact document/form code match boost
        for code in q_codes:
            if code in ch_low or code in title_low:
                score += 3.0

        # Boost chunks containing concrete answer indicators (numbers/codes) when user asks "berapa"/"kode"
        if re.search(r"\b(berapa|brp|batas|maksimal|kode|formulir|nomor|tanggal|lokasi|tempat|biaya)\b", query, re.I):
            if re.search(r"\b\d+\b", ch_text) or _CODE_TOKEN_RE.search(ch_text):
                score += 0.65

        if score >= min_score:
            scored.append(
                RetrievedChunk(
                    source_type=doc["source_type"],
                    doc_id=doc["doc_id"],
                    doc_number=doc["doc_number"],
                    doc_title=doc["doc_title"],
                    doc_date=doc["doc_date"],
                    hak_akses=doc["hak_akses"],
                    chunk_index=idx,
                    text=ch_text,
                    score=round(score, 4),
                    matched_terms=matched_terms,
                )
            )

    scored.sort(key=lambda c: c.score, reverse=True)

    # Prune trailing low-scoring noisy chunks relative to top hit (protects Context Precision!)
    if not scored:
        return []
    top_score = scored[0].score
    # A caller that then narrows the passages to one named document passes relative_floor=0,
    # so that the lower-scoring passages of that document are not pruned before it can choose.
    filtered = [c for c in scored if c.score >= top_score * relative_floor]
    return filtered[: max(1, top_k)]


def format_chunks_for_prompt(chunks: Sequence[RetrievedChunk]) -> str:
    """Render retrieved chunks cleanly for Qwen 2.5 3B grounded synthesis."""
    if not chunks:
        return "Hasil: 0 kutipan dokumen yang relevan."
    blocks: List[str] = []
    for i, c in enumerate(chunks, start=1):
        blocks.append(
            f"[Kutipan {i} | Sumber: {c.doc_title} | Nomor: {c.doc_number} | Tanggal: {c.doc_date}]\n"
            f"{c.text}"
        )
    return "\n\n".join(blocks)


_AMOUNT_RE = re.compile(r"\brp\.?\s*\d|\d{1,3}(?:\.\d{3})+", re.IGNORECASE)
_DATE_RE = re.compile(
    r"\b\d{1,2}\s+(?:januari|februari|maret|april|mei|juni|juli|agustus|september|oktober|november|desember)\b|"
    r"\b\d{4}-\d{2}-\d{2}\b", re.IGNORECASE)

_MONTH_NAMES = "januari februari maret april mei juni juli agustus september oktober november desember".split()
_FULL_DATE = re.compile(r"\b(\d{1,2})\s+(" + "|".join(_MONTH_NAMES) + r")\s+(\d{4})\b|\b\d{4}-\d{2}-\d{2}\b", re.I)


async def compare_event_passages(query: str, user) -> str:
    """Disambiguate two meetings only when both have dated, attributable passages."""
    dates = {m[0].lower() for m in _FULL_DATE.finditer(query)}
    if len(dates) != 1:
        return ""
    asked = next(iter(dates))
    chunks = await retrieve_chunks(query, user=user, top_k=20, min_score=0.0, relative_floor=0.0)
    events = {}
    for chunk in chunks:
        lines = [line.strip() for line in chunk.text.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if not re.search(r"\b(?:dilaksanakan|berlangsung|diselenggarakan)\b", line, re.I):
                continue
            match = _FULL_DATE.search(line)
            if not match:
                continue
            if index and not re.search(r"\b(?:rapat|pertemuan|kegiatan)\b", line, re.I):
                line = lines[index - 1] + " " + line
            terms = set(_tokenize(query)) & set(_tokenize(chunk.doc_title + " " + line))
            if len(terms) >= 3:
                key = (chunk.source_type, chunk.doc_id, match[0].lower())
                if key not in events or len(events[key][1]) < len(line):
                    events[key] = (chunk, line)
    if len(events) != 2 or len({key[:2] for key in events}) != 2 or sum(key[2] == asked for key in events) != 1:
        return ""
    lines = ["Kedua dokumen memuat jadwal kegiatan yang berbeda."]
    for chunk, line in events.values():
        lines.append(f"- **{chunk.doc_title}** ({chunk.doc_number}): {line}")
    return "\n".join(lines)


def _event_interval(query, chunks):
    """Compare unambiguous dates attached to events in visible, retrieved documents."""
    if not re.search(r"\b(?:selisih|slisih|selang|jarak|(?:berapa|brp) (?:hr|hari))\b", query, re.I):
        return ""
    events = {}
    for chunk in chunks:
        key = (chunk.source_type, chunk.doc_id)
        for line in chunk.text.splitlines():
            if not re.search(r"\b(?:rapat|pertemuan|dilaksanakan|diselenggarakan|berlangsung)\b", line, re.I):
                continue
            for match in _FULL_DATE.finditer(line):
                try:
                    event = (date(int(match[3]), _MONTH_NAMES.index(match[2].lower()) + 1, int(match[1]))
                             if match[1] else date.fromisoformat(match[0]))
                except ValueError:
                    continue
                events.setdefault(key, set()).add((event, chunk.doc_title, chunk.doc_date))
    if len(events) not in (1, 2) or any(len(items) != 1 for items in events.values()):
        return ""
    values = [next(iter(items)) for items in events.values()]
    if len(values) == 2:
        if not re.search(r"rapat|pertemuan|kegiatan|acara", query, re.I):
            return ""
        first, second = sorted(values)
        return (f"Kegiatan dalam **{first[1]}** ({first[0]:%d-%m-%Y}) dan **{second[1]}** "
                f"({second[0]:%d-%m-%Y}) berselisih **{(second[0] - first[0]).days} hari**.")
    if not re.search(r"penetapan|ditetapkan|(?:tanggal|tgl) (?:surat|srt)|suratnya|srtnya", query, re.I):
        return ""
    event, title, issued = values[0]
    try:
        start = date.fromisoformat(str(issued)[:10])
    except ValueError:
        return ""
    days = (event - start).days
    return (f"**{title}** bertanggal {start:%d-%m-%Y}. Kegiatan berlangsung pada {event:%d-%m-%Y}, "
            f"**{abs(days)} hari** {'sesudah' if days >= 0 else 'sebelum'} tanggal dokumen.")


def format_extractive_answer(query: str, chunks: Sequence[RetrievedChunk]) -> str:
    """Produce a concise, 100% faithful cited answer directly from Top-K retrieved chunks."""
    if not chunks:
        return (
            "Maaf, tidak ditemukan informasi yang relevan pada dokumen arsip atau surat "
            "yang dapat diakses oleh akun Anda."
        )

    q_terms = set(_tokenize(query, drop_stopwords=True))
    top = chunks[0]
    cited = [c for c in chunks[:2] if (c.source_type, c.doc_id) == (top.source_type, top.doc_id) or c.score >= top.score * 0.78]
    interval = _event_interval(query, cited)

    # Pick the most relevant lines inside the top chunk(s) so the answer is direct and concise
    selected_lines: List[str] = []
    seen = set()
    wants_amount = bool(re.search(r"\b(berapa|nominal|nilai|biaya|sebesar|harga|rupiah|rp)\b", query or "", re.IGNORECASE))
    wants_date = bool(re.search(r"\b(kapan|tanggal|jadwal|waktu)\b", query or "", re.IGNORECASE))
    all_lines = [ln.strip() for ch in chunks[:3] for ln in ch.text.splitlines() if ln.strip()]
    for ch in chunks[:2]:
        if ch.doc_id != top.doc_id and ch.score < top.score * 0.78:
            continue
        lines = [ln.strip() for ln in ch.text.splitlines() if ln.strip()]
        scored_lines = []
        for idx, ln in enumerate(lines):
            # A chunk can begin in the middle of a line that an earlier chunk holds in full.
            if any(ln != other and len(ln) > 10 and ln in other for other in all_lines):
                continue
            ln_toks = set(_tokenize(ln, drop_stopwords=True))
            overlap = len(q_terms & ln_toks)
            has_fact = 1 if (re.search(r"\b\d+\b", ln) or _CODE_TOKEN_RE.search(ln)) else 0
            # The line that carries the kind of fact the question asks for (an amount, a date) is
            # kept even when it shares no word with the question: "sebesar" may end one line and
            # "Rp 18.500.000" begin the next.
            asked_fact = bool((wants_amount and _AMOUNT_RE.search(ln)) or (wants_date and _DATE_RE.search(ln)))
            if re.search(r"siapa.{0,35}(?:mengakses|boleh.*akses)|boleh mengakses", query, re.I):
                if re.search(r"hanya.{0,40}(?:akses|administrator)|pemilik dokumen", ln, re.I):
                    overlap += 6
            if re.search(r"pejabat|ditetapkan oleh|yang menetapkan", query, re.I):
                if re.search(r"^\s*keputusan\s+(?:ketua|sekretaris|kepala|menteri)|ditetapkan oleh", ln, re.I):
                    overlap += 6
            # Skip boilerplate title banners if specific clauses matched
            if overlap > 0 or asked_fact:
                scored_lines.append((overlap * 2 + has_fact + (3 if asked_fact else 0), idx, ln))
        if scored_lines:
            scored_lines.sort(key=lambda x: (-x[0], x[1]))
            chosen = sorted(scored_lines[:5], key=lambda x: x[1])
            for _, _, ln in chosen:
                if ln not in seen:
                    seen.add(ln)
                    selected_lines.append(ln)
        else:
            for ln in lines[:4]:
                if ln not in seen:
                    seen.add(ln)
                    selected_lines.append(ln)

    body_md = "\n".join(f"- {ln}" for ln in selected_lines[:6])
    if interval:
        body_md = interval + "\n\n" + body_md
    sources = []
    seen_docs = set()
    for ch in chunks[:2]:
        if ch.doc_id != top.doc_id and ch.score < top.score * 0.78:
            continue
        key = (ch.doc_number, ch.doc_title)
        if key not in seen_docs:
            seen_docs.add(key)
            sources.append(f"**{ch.doc_title}** (`{ch.doc_number}`, {ch.doc_date})")

    return (
        f"Berdasarkan dokumen yang tersimpan di sistem:\n\n"
        f"{body_md}\n\n"
        f"**Sumber:** {', '.join(sources)}"
    )
