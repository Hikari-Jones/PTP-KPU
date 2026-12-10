"""Scoped question analysis for KIRANA.

The keyword routing in `kirana_queries` picks a prepared summary as soon as a question
contains a budget, letter or archive word. A question that names something specific (one
account, one transaction status, one unit, a sender, "assigned to me", a place, a category)
then received the general summary: an answer that is true, fully supported by the data it
shows, and not the answer to the question.

This module reads a question for its SCOPE before any summary is considered:

  1. `normalize`  office shorthand and typing slips are resolved ("yg", "brp", "perjadin", "dokumn").
  2. `analyse`    which record type the question is about, which restrictions it names and
                  what it wants back (a figure, a count, a list, a name, the highest or the
                  lowest, a check of a claim). No database access.
  3. `answer`     one query that applies exactly that scope, then a reply that states the
                  requested result first.

Rules the answers follow:

  * Every read goes through `kirana_db.run_query(sql, user=user)`, so the table and column
    allow-lists and the row-level permissions of the asking user stay in force.
  * Counts and totals come from COUNT and SUM in the database, never from the rows shown
    (a result is cut to 40 rows and 6000 characters).
  * A restriction the user stated (a number, a status, a sender after "dari", a date, a
    category) is a HARD filter: nothing found is reported as "not found". A keyword that was
    only inferred from the wording (a word after "surat", a possible name) is a SOFT filter:
    nothing found means the reading may be wrong, and the question is left to the model.
  * A restriction that cannot be applied reliably (a negation such as "yang tidak rahasia",
    a ranking by something that is not computed here) marks the scope `uncertain`: no answer
    is given here and no general summary replaces it.

`analyse(...).specific` tells `kirana_queries` that a general summary would answer a broader
question than the one asked. A question without a specific scope returns None from `answer`
and is handled as before.

Only values taken from the question by strict patterns are placed in SQL text, and each one
passes `_token` (letters and digits) or `_phrase` first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 1. Normalisation
# ---------------------------------------------------------------------------

_SHORTHAND = {
    "yg": "yang", "yng": "yang", "brp": "berapa", "brapa": "berapa", "tgl": "tanggal", "tggl": "tanggal",
    "thn": "tahun", "th": "tahun", "bln": "bulan", "utk": "untuk", "dgn": "dengan", "dg": "dengan",
    "blm": "belum", "blum": "belum", "udh": "sudah", "udah": "sudah", "sdh": "sudah", "dah": "sudah",
    "aj": "saja", "aja": "saja", "sapa": "siapa", "ga": "tidak", "gak": "tidak", "ngga": "tidak",
    "nggak": "tidak", "tdk": "tidak", "gk": "tidak", "gmn": "bagaimana", "gimana": "bagaimana",
    "bgmn": "bagaimana", "dr": "dari", "krn": "karena", "dlm": "dalam", "pd": "pada", "jg": "juga",
    "jml": "jumlah", "jmlh": "jumlah", "tot": "total", "trx": "transaksi", "dok": "dokumen",
    "kpd": "kepada", "tsb": "tersebut", "skrg": "sekarang", "skr": "sekarang", "org": "orang",
    "brgkt": "berangkat", "msh": "masih", "lg": "lagi", "bs": "bisa", "sy": "saya", "sya": "saya",
    "trus": "terus", "trs": "terus", "ttg": "tentang", "tp": "tapi", "sm": "sama",
    "diverif": "diverifikasi", "verif": "verifikasi", "terverif": "terverifikasi",
    "perjadin": "perjalanan dinas", "st": "surat tugas", "nd": "nota dinas", "subbag": "subbagian",
    "dmn": "di mana", "kpn": "kapan", "knp": "kenapa", "liat": "lihat", "tampilin": "tampilkan",
    "liatin": "tampilkan", "msk": "masuk", "klr": "keluar", "no": "nomor", "nmr": "nomor",
    "srt": "surat", "mn": "mana", "tlg": "tolong", "tlng": "tolong", "jd": "jadi", "apus": "hapus",
    "hps": "hapus", "utr": "utara", "sbg": "sebagai", "dri": "dari", "kab": "kabupaten",
    "bgn": "bagian", "pgw": "pegawai", "angg": "anggaran", "ank": "anggaran",
    "ap": "apa", "pj": "penanggung jawab", "rakor": "rapat koordinasi", "minut": "minahasa utara",
    "minsel": "minahasa selatan", "smua": "semua", "smw": "semua", "sbgai": "sebagai",
    "bbrp": "beberapa", "kmrn": "kemarin", "krg": "kurang", "lbh": "lebih",
    "mnrt": "menurut", "mnurut": "menurut", "psl": "pasal", "blh": "boleh", "bleh": "boleh", "tgs": "tugas",
    "ttd": "tanda tangan", "dtandatangani": "ditandatangani", "spt": "seperti", "skrng": "sekarang",
    "gmana": "bagaimana", "bgmana": "bagaimana", "ngecek": "cek",
    "byk": "banyak", "bnyk": "banyak", "tlp": "telepon", "hrs": "harus", "smpe": "sampai", "sampe": "sampai",
    "kyk": "seperti", "dlu": "dulu", "trakhir": "terakhir", "terakir": "terakhir",
    "monev": "monitoring dan evaluasi", "dispo": "disposisi", "dispossi": "disposisi", "disposis": "disposisi",
    "progrm": "program", "prog": "program", "urutin": "urutkan", "sj": "saja",
    "pnting": "penting", "bkn": "bukan", "smt": "semester", "ngupload": "mengunggah",
    "plg": "paling", "kcl": "kecil", "prnh": "pernah", "dipake": "dipakai",
}
# "tw1", "tw 2": a quarter written in shorthand.
_QUARTER_SHORT_RE = re.compile(r"\btw\s*([1-4])\b", re.IGNORECASE)
# "dimusnahin", "dihapusin": the informal -in ending of a passive verb.
_INFORMAL_IN_RE = re.compile(r"\b(di[a-z]{4,}?)in\b", re.IGNORECASE)
# "akun2", "surat2": a doubled plural typed with a digit.
_DOUBLED_RE = re.compile(r"\b(akun|surat|dokumen|pegawai|masing|transaksi|arsip|apa|siapa|mana|bagian)2\b", re.IGNORECASE)

# Words of the domain. A token that is not a known word and is one typing slip away from
# exactly one of these (a missing or extra letter, two letters swapped, dropped vowels) is
# read as that word.
_LEXICON = (
    "surat masuk keluar tugas pegawai dokumen arsip kategori anggaran realisasi pagu blokir akun transaksi "
    "revisi klasifikasi retensi operator bagian subbagian status selesai daftar tampilkan jumlah berapa siapa "
    "total terverifikasi verifikasi diverifikasi disetujui ditolak draft vital rahasia terbatas publik triwulan "
    "tahun bulan tanggal nomor pengirim perihal sifat tempat pelaksana rincian serapan belanja perjalanan dinas "
    "regulasi keputusan undangan laporan nota disposisi jabatan administrator efektif sisa diajukan dikembalikan "
    "ditugaskan menindaklanjuti ditindaklanjuti lengkap semua seluruh tertinggi terendah terbesar terkecil "
    "persentase kegiatan penerima tujuan lampiran hukum teknis keuangan logistik perencanaan modal bahan "
    "langganan listrik internet peralatan komputer supervisi koordinasi pemusnahan monitoring evaluasi "
    "program mekanisme penandatangan tembusan berkas lokasi fisik pengunggah verifikator penomoran"
).split()
_LEXICON_SET = frozenset(_LEXICON)
_COMMON_WORDS = frozenset((
    "yang dan atau di ke dari pada untuk dengan apa saja ada itu ini sudah belum tidak bukan masih akan sedang "
    "telah bisa dapat harus oleh dalam atas bawah per tiap setiap serta juga lalu terus tapi tetapi karena jika "
    "kalau bila saat sekarang kini nanti tadi kemarin besok saya kami kita anda kamu dia mereka nya mana kapan "
    "kenapa mengapa bagaimana siapa berapa tolong mohon coba dong ya kah lah pun nih sih deh kok banget sekali "
    "paling lebih kurang sama seperti antara hingga sampai sejak selama tentang terhadap kepada mengenai adalah "
    "ialah yaitu yakni tersebut para suatu satu dua tiga empat lima enam tujuh delapan sembilan sepuluh "
    "januari februari maret april mei juni juli agustus september oktober november desember kota kabupaten "
    "provinsi kpu sulawesi utara manado bitung minahasa tomohon hotel rapat data sistem info informasi cek lihat "
    "berikan sebutkan jelaskan tampilkan cari carikan temukan buat buatkan baru lama terbaru terakhir pertama "
    "awal akhir aktif inaktif besar kecil tinggi rendah banyak sedikit nilai harga biaya uang rupiah juta ribu "
    "miliar persen orang nama kode jenis tipe isi hal masa waktu hari minggu kerja kantor ketua anggota tim "
    "staf staff kepala sekretaris komisi pemilihan umum pemilu pilkada beserta termasuk kecuali selain milik "
    "punya dikelola kelola hak akses legal hold sop sk dipa pok rpd ta trx atk terima kasih menerima mengirim "
    "tahan bahas tanggap jadi hapus ubah tambah minta boleh bekerja bertugas menangani punya judul alasan").split())
_KNOWN = _LEXICON_SET | _COMMON_WORDS | frozenset(_SHORTHAND)

# A word that stands on its own. A run of letters inside a code or number ("HR.01.2-ST/71",
# "BAG-05", "TRX-2026-VER-001") is not a word and is never touched.
_STANDALONE_WORD_RE = re.compile(r"(?<![\w/.\-])[A-Za-zÀ-ÿ]+(?![\w/\-]|\.\w)")
# Real words that are one slip away from a domain word and must stay as written.
_NEVER_CORRECT = frozenset("bagan sarat surut masak dinar tegas tugu pagi batas sifat siapa tetap bahan".split())


def _skeleton(word: str) -> str:
    return re.sub(r"[aiueo]", "", word)


def _is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return all(ch in it for ch in short)


def _slip(a: str, b: str) -> Optional[str]:
    """How `a` differs from `b` when it is one typing slip away: insert, swap or substitute."""
    if a == b:
        return None
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return None
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return "substitute"
        if len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]:
            return "swap"
        return None
    if la > lb:
        a, b, la = b, a, lb
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return "insert" if a[i:] == b[i + 1:] else None


def _correct_word(word: str) -> str:
    low = word.lower()
    if len(low) < 4 or low in _KNOWN or low in _NEVER_CORRECT:
        return word
    candidates = set()
    for target in _LEXICON:
        kind = _slip(low, target) if len(low) >= 5 else None
        if kind in ("insert", "swap"):
            candidates.add(target)
        elif kind == "substitute" and len(low) >= 8 and low[0] == target[0]:
            # One wrong letter in a long word ("realisati"). In a short word a single different
            # letter usually makes another real word ("tegas", "tahan", "bahas"), so it is kept.
            candidates.add(target)
        elif (low[0] == target[0] and 1 <= len(target) - len(low) <= 3 and _skeleton(low) == _skeleton(target)
              and _is_subsequence(low, target)):
            candidates.add(target)
    return candidates.pop() if len(candidates) == 1 else word


def normalize(message: str) -> str:
    """Expand office shorthand and repair single typing slips in domain words.

    Codes, numbers, punctuation and every word that is already a known word are kept as
    written. The result is used to understand the question; the user's own wording is what
    is shown and what the model receives.
    """
    def repair(match: "re.Match[str]") -> str:
        word = match.group(0)
        low = word.lower()
        if low in _SHORTHAND:
            return _SHORTHAND[low]
        return _correct_word(word)

    def informal(match: "re.Match[str]") -> str:
        word = match.group(0)
        return word if word.lower() in _KNOWN else match.group(1) + "kan"

    text = _DOUBLED_RE.sub(lambda m: f"{m.group(1)}-{m.group(1)}", message or "")
    text = _QUARTER_SHORT_RE.sub(lambda m: f"triwulan {m.group(1)}", text)
    text = _INFORMAL_IN_RE.sub(informal, text)
    return _STANDALONE_WORD_RE.sub(repair, text)


# ---------------------------------------------------------------------------
# 2. Analysis
# ---------------------------------------------------------------------------

_MONTHS = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5, "juni": 6, "juli": 7,
           "agustus": 8, "september": 9, "oktober": 10, "november": 11, "desember": 12}
_MONTH_NAMES = {v: k.capitalize() for k, v in _MONTHS.items()}
_MONTH_ALT = "|".join(_MONTHS)
_YEAR_RE = re.compile(r"\b(20[2-3]\d)\b")
_DAY_RE = re.compile(r"\b(\d{1,2})\s+(" + _MONTH_ALT + r")(?:\s+(20[2-3]\d))?\b")
_ISO_DAY_RE = re.compile(r"(?<![\d/-])(20[2-3]\d)-(\d{2})-(\d{2})(?![\d/-])")
_SLASH_DAY_RE = re.compile(r"(?<![\d/.-])(\d{1,2})[/-](\d{1,2})[/-](20[2-3]\d)(?![\d/-])")
_MONTH_RE = re.compile(r"\b(?:bulan\s+)?(" + _MONTH_ALT + r")(?:\s+(20[2-3]\d))?\b")
_ACCOUNT_CODE_RE = re.compile(r"(?<![\d./-])(5[1-9]\d{4})(?![\d/-])")
_ANY_ACCOUNT_CODE_RE = re.compile(r"\bakun\s+(?:anggaran\s+)?(?:kode\s+|nomor\s+)?(\d{5,7})(?![\d/-])")
# A letter or document number: at least three parts joined by "/" ("405/PL.02.1-Und/7102/IV/2026",
# "BA-LH/HK.01.1/71/2025").
_NUMBER_RE = re.compile(r"(?<![\w/])([A-Za-z0-9][A-Za-z0-9.\-]*(?:/[A-Za-z0-9.\-]+){2,})")
_AGENDA_RE = re.compile(r"\b(AGD(?:-[A-Za-z0-9]+)+)\b", re.IGNORECASE)
_CODE_TOKEN_RE = re.compile(r"\b[A-Za-z]{2,}(?:-[A-Za-z0-9]+)+\b")
_CLASS_CODE_RE = re.compile(r"(?<![\w/.-])([A-Z]{2}\.\d{2}(?:\.\d{1,2})?)(?![\w/-])")

_STRONG_BUDGET_RE = re.compile(
    r"\b(pagu\w*|anggaran|realisasi\w*|terealisasi|serapan\w*|penyerapan|rpd|dipa|pok|triwulan|blokir|sp2d|spby|"
    r"sspb)\b|\bakun\s+(?:anggaran\s+)?(?:kode\s+|nomor\s+)?\d{5,7}\b|(?<![\d./-])5[1-9]\d{4}(?![\d/-])")
# Budget words other than "triwulan", which also dates a letter or a report.
_CORE_BUDGET_RE = re.compile(
    r"\b(pagu\w*|anggaran|realisasi\w*|terealisasi|serapan\w*|penyerapan|rpd|dipa|pok|blokir|sp2d|spby|sspb)\b|"
    r"\bakun\s+(?:anggaran\s+)?(?:kode\s+|nomor\s+)?\d{5,7}\b|(?<![\d./-])5[1-9]\d{4}(?![\d/-])")
_WEAK_BUDGET_RE = re.compile(
    r"\b(belanja|transaksi|terverifikasi|diverifikasi)\b|"
    r"\bakun(?:-akun)?\b(?!\s+(?:pengguna|login|user|email|anda|saya|kami|ku|kirana|sistem|pegawai|admin\w*|operator|staf|staff)\b)")
_ASSIGNMENT_RE = re.compile(r"\b(surat\s+tugas|penugasan|perjalanan\s+dinas\s+ke)\b")
_LETTER_RE = re.compile(r"\b(surat|nota\s+dinas|undangan|persuratan)\b")
_EXPLICIT_LETTER_RE = re.compile(r"\b(surat\s+(?:masuk|keluar|undangan|edaran|dinas)|nota\s+dinas|persuratan)\b")
_ARCHIVE_RE = re.compile(r"\b(arsip|dokumen|retensi|legal\s*hold|skkaad)\b")
_EMPLOYEE_RE = re.compile(
    r"\b(pegawai|staf|staff|karyawan|operator|administrator|jabatan\w*|role\w*|peran\w*|nip|bekerja|bertugas)\b")

_STOP_AFTER_NAME = frozenset((
    "tahun ta pada di ke yang untuk berapa dan atau dengan saat sekarang ini itu serta beserta apa siapa mana "
    "saja ada sudah belum masih tersebut lalu dari tidak bagaimana kapan selama per tiap setiap anggaran sisa "
    "pagu realisasi serapan total jumlah nya sih dong ya kah bulan tanggal nomor kepada oleh statusnya status "
    "sifatnya sifat tujuannya pengirimnya bertanggal berstatus bersifat dikirim ditujukan").split())
_PRONOUNS = frozenset("saya kami kita ku aku".split())
_NOT_A_UNIT = frozenset((
    "apa mana kerja lain terkait masing sendiri anda kamu ini itu tersebut tempat dari pemilik pengelola "
    "penanggung pemegang").split())
# Words that end the name of a unit ("subbagian teknis akun 521211", "bagian umum triwulan 2").
_UNIT_STOP = _STOP_AFTER_NAME | _NOT_A_UNIT | frozenset((
    "akun belanja triwulan tw transaksi surat dokumen arsip pegawai staf staff rpd blokir revisi punya memiliki "
    "mengelola menangani kelola dikelola tertinggi terendah terbesar terkecil paling bekerja bertugas siapa "
    "januari februari maret april mei juni juli agustus september oktober november desember perihal tentang "
    "mengenai terkait daftar tampilkan sebutkan berikan lihat cek rekap rincian").split())
# Words that end the name of an account ("belanja barang subbagian teknis").
_ACCOUNT_STOP = _STOP_AFTER_NAME | frozenset((
    "subbagian sub bagian unit triwulan tw milik punya dimiliki dikelola pemilik pengelola saya kami kita "
    "januari februari maret april mei juni juli agustus september oktober november desember lebih kurang "
    "tertinggi terendah terbesar terkecil paling pernah direvisi diblokir naik turun").split())
# Words that end the name of a sender or a recipient ("dari bawaslu perihal undangan").
_PARTY_STOP = _STOP_AFTER_NAME | frozenset((
    "perihal perihalnya mengenai tentang terkait soal hal berjudul bertanggal isinya isi masuk keluar "
    "apa siapa berapa kapan mana terbaru terakhir kemarin januari februari maret april mei juni juli agustus "
    "september oktober november desember segera penting biasa rahasia sangat bersifat sifat statusnya").split())
_GENERIC_PLACE = frozenset("kota kabupaten kab provinsi prov kecamatan desa kelurahan".split())
_NOT_A_PLACE = frozenset((
    "sistem arsip akun mana sana sini dalam atas bawah database aplikasi bulan tahun tanggal saya kami anda "
    "berapa siapa apa pegawai orang semua seluruh bagian subbagian luar daerah tempat lokasi tujuan sekarang "
    "depan belakang masing situ dinas surat tugas yang nya itu ini kode nomor kpu bawaslu kantor sekretariat "
    "badan pemerintah pemkab pemkot pemprov kementerian hotel gedung").split())
# Verbs that follow a record word without being a keyword of its subject ("surat tugas ... dibebankan ke").
_NOT_A_KEYWORD_RE = re.compile(
    r"^(?:di\w{3,}kan|dibuat|dikirim|diterima|ditandatangani|ditanda|dibiayai|ditujukan|dilakukan|diikuti|"
    r"berangkat|pergi|ikuti|ikut|peran|perannya|berperan|dalam|pelaksananya|pelaksana|anggotanya|milik|"
    r"punya|adakah|apakah|bolehkah|dimulai|berakhir|berlangsung|berapa|siapa|siapakah|kapan|mana|selesai|mulai|"
    r"jadwal|durasi|lama|hari|\w{3,}nya)$")
# A question that asks what something MEANS or how a procedure works, not for stored data.
_EXPLAIN_RE = re.compile(
    r"^\s*(?:tolong\s+|mohon\s+|coba\s+|bisa\s+)*(?:jelaskan|terangkan|uraikan|apa\s+(?:sih\s+)?(?:itu|arti|artinya|"
    r"pengertian|bedanya|perbedaan|beda|fungsi|fungsinya|tujuan|manfaat|kegunaan|maksud|definisi)|"
    r"apa(?:kah)?\s+yang\s+dimaksud|bagaimana\s+(?:cara|alur|proses|prosedur|mekanisme|tahapan|langkah))\b|"
    r"\b(?:itu|adalah)\s+apa(?:\s+sih|\s+ya)?\s*\??\s*$")
_DATA_REQUEST_RE = re.compile(
    r"\b(berapa|jumlah|total|daftar|tampilkan|sebutkan|rekap|siapa|mana\s+saja|apa\s+saja|terbaru|terakhir|"
    r"tertinggi|terendah|saat\s+ini|sekarang)\b")
# A document named by its type and title ("SK Tim Monitoring Pilkada 2026", "SOP Pemusnahan Arsip ...").
_TITLED_DOC_RE = re.compile(
    r"(?<![\w/])((?:SK|SOP|Berita\s+Acara|Laporan|Keputusan|Peraturan|Pedoman|Juknis|Notula|Notulen|MoU|Perjanjian)"
    r"(?:\s+(?:[A-ZÀ-Ý][\w.\-]*|\d{1,4}|dan|di|ke|dari|untuk|atas|pada|sesuai|tentang)){2,9})")
# Words that end a document title typed in lower case: what is asked about the document.
_TITLE_FIELD_STOP = frozenset((
    "yang dengan kategori kategorinya hak akses aksesnya status retensi retensinya nasib disimpan lokasi lokasinya "
    "berkas kode klasifikasi klasifikasinya kapan tanggal tanggalnya diunggah diupload diinput versi isi isinya "
    "termasuk apakah sudah masih punya milik").split())
_LOWER_TITLED_RE = re.compile(r"\b(?:sk|sop|berita\s+acara|laporan|keputusan|pedoman|juknis)\s+[a-z]+\s+[a-z]+")
_ARCHIVE_FIELD_RE = re.compile(
    r"\b(kode\s+klasifikasi\w*|klasifikasinya|nasib\s+akhir\w*|kategori(?:nya)?|hak\s+akses(?:nya)?|"
    r"status\s+retensi\w*|retensi(?:nya)?|nomor\s+dokumen(?:nya)?|tanggal\s+dokumen(?:nya)?|arsip\s+vital|"
    r"legal\s*hold|lokasi\s+(?:fisik|penyimpanan|simpan)\w*|disimpan|nomor\s+berkas\w*|no\s+berkas|pengunggah|"
    r"diunggah|diupload|versi\s+dokumen)\b")
# Facts about meetings and events that the system does not store (who attended, how many came).
_UNSTORED_ANY_RE = re.compile(
    r"\b(jumlah\s+(?:peserta|orang|undangan)\s+(?:yang\s+)?hadir|peserta\s+(?:yang\s+)?(?:hadir|datang)|"
    r"berapa\s+(?:orang|peserta)\s+(?:yang\s+)?(?:hadir|datang)|berapa\s+(?:yang\s+)?hadir|daftar\s+hadir|"
    r"kehadiran\s+(?:peserta|rapat|undangan)|absensi\s+(?:rapat|peserta|kegiatan)|siapa\s+(?:saja|aja)\s+yang\s+hadir|"
    r"yang\s+hadir\b[^?]{0,80}\b(?:siapa|berapa)|(?:siapa|berapa)\b[^?]{0,20}\byang\s+hadir)\b")
_RECORD_WORDS_RE = re.compile(r"\b(arsip|dokumen|lampiran\w*|berkas|judul|surat\s+tugas|penugasan|pelaksana)\b")
# A transaction named by its document number ("TRX-2026-VER-007").
_TX_CODE_RE = re.compile(r"\b(TRX(?:-[A-Za-z0-9]+)+)\b", re.IGNORECASE)
# The numbering format of a letter type, or the last number used.
_LETTER_FORMAT_RE = re.compile(
    r"\b(format\s+(?:penomoran|nomor(?:\s+surat)?)|pola\s+(?:penomoran|nomor)|penomoran\s+(?:surat|untuk|jenis|nota|keputusan)|"
    r"cara\s+penomoran|nomor\s+urut\s+terakhir|urutan\s+nomor|kode\s+jenis\s+surat)\b")
_LETTER_TYPE_RE = re.compile(
    r"\b(nota\s+dinas|surat\s+dinas|surat\s+tugas|surat\s+undangan|undangan|keputusan(?:\s+kpu)?|surat\s+keputusan|"
    r"ND|SD|ST|Kpt|Und)\b", re.IGNORECASE)
_NEGATORS = frozenset("tidak bukan belum selain kecuali non tanpa tak".split())
_COMPOSE_RE = re.compile(
    r"^\s*(?:tolong\s+|mohon\s+|coba\s+|bisa\s+|bantu\s+)*(?:buat(?:kan)?|susun(?:kan)?|tulis(?:kan)?|"
    r"rancang(?:kan)?|siapkan|bikin(?:kan)?|konsepkan|drafkan)\b(?!\s+(?:daftar|rekap|laporan\s+realisasi)\b)")


@dataclass
class Scope:
    text: str = ""                         # normalised, lower case
    cased: str = ""                        # normalised, original case
    domain: Optional[str] = None           # budget | assignment | letters | archive | employee | classification
    year: Optional[int] = None
    date_range: Optional[Tuple[str, str]] = None
    date_label: str = ""
    month_only: Optional[int] = None       # a month named without a year
    plain: str = ""                        # the text without codes and numbers
    wants: str = "list"                    # count | list
    premise: bool = False                  # a why-question
    claims_excess: bool = False            # ... that claims a figure exceeds its limit
    requested_amount: Optional[int] = None  # One amount explicitly charged in a retrieved document
    ranking: Optional[str] = None          # max | min
    uncertain: bool = False                # a restriction that cannot be applied reliably
    soft_tokens: List[str] = field(default_factory=list)   # inferred keywords (subject, title, purpose)
    hard_tokens: List[str] = field(default_factory=list)   # keywords after "tentang", "perihal", "berjudul"
    unit_tokens: List[str] = field(default_factory=list)
    own_unit: bool = False                 # "bagian saya"
    number: Optional[str] = None           # a full letter or document number
    number_prefix: Optional[str] = None    # "nota dinas 018"
    # budget
    account_codes: List[str] = field(default_factory=list)
    account_tokens: List[str] = field(default_factory=list)
    account_inferred: bool = False         # the account name was inferred ("belanja X"), not stated after "akun"
    account_class: Optional[str] = None    # "belanja barang": the accounts of one expenditure class
    account_groups: List[List[str]] = field(default_factory=list)   # "belanja bahan dan belanja perjalanan dinas"
    quarter_span: Optional[Tuple[int, int]] = None   # "realisasi triwulan I": transactions dated in that quarter
    visible_accounts: bool = False         # "akun saya": the accounts this user may see
    per_account: bool = False              # "per akun", "masing-masing akun", "semua akun" as a listing
    wants_owner: bool = False              # which unit an account belongs to
    compare: bool = False                  # two accounts compared
    pending_wording: bool = False          # "belum diverifikasi"
    tx_excluded: List[str] = field(default_factory=list)    # "belum ditolak": statuses left out
    tx_mechanisms: List[str] = field(default_factory=list)  # UP, TUP, GUP, LS
    tx_pay_docs: List[str] = field(default_factory=list)    # SPBy, SPP, SPM, SP2D, Kuitansi, SSPB
    tx_number: Optional[str] = None        # a transaction named by its document number (TRX-...)
    tx_person: Optional[Tuple[str, List[str]]] = None       # ("inputter" | "verifier", name tokens)
    budget_fields: List[str] = field(default_factory=list)  # nomor_sk, tanggal_sk, program, jenis_belanja ...
    without_realisation: bool = False      # accounts that have no verified realisation
    rank_quarter: bool = False             # a ranking by the plan (RPD) of a quarter
    period_quarters: Optional[Tuple[int, int]] = None   # realisation counted only within these quarters
    without_transactions: bool = False     # accounts with no transaction (of a status)
    tx_mechanisms_negated: bool = False    # "tidak lewat UP"
    tx_pay_docs_negated: bool = False      # "tidak pakai SP2D"
    pending_wording_early: bool = False
    program_tokens: List[str] = field(default_factory=list)  # "program Penyelenggaraan Pemilu" as a restriction
    tx_statuses: List[str] = field(default_factory=list)
    all_statuses: bool = False
    wants_transactions: bool = False
    wants_revisions: bool = False
    wants_difference: bool = False
    unit_ranking: bool = False
    metrics: List[str] = field(default_factory=list)
    quarters: List[int] = field(default_factory=list)
    # letters
    letter_kind: Optional[str] = None
    agenda: Optional[str] = None
    letter_statuses: List[str] = field(default_factory=list)
    letter_open: bool = False
    sender: Optional[str] = None
    recipient: Optional[str] = None
    sifat: Optional[str] = None
    assigned_to_me: bool = False
    wants_assignee: bool = False
    assignee_tokens: List[str] = field(default_factory=list)   # "ditugaskan ke Budi Santoso"
    status_claim: List[str] = field(default_factory=list)   # "sudah di-acc belum?": a status asked about, not a filter
    confirm: bool = False                  # "..., kan?": the question states facts and asks to confirm them
    wants_disposition: bool = False        # the content of a disposition
    wants_history: bool = False            # the status history of an outgoing letter
    letter_type: Optional[str] = None      # a letter type named for its numbering format
    asked: List[str] = field(default_factory=list)          # attributes the question asks for
    # assignment letters
    place_tokens: List[str] = field(default_factory=list)
    wants_basis: bool = False
    team_role: Optional[str] = None
    mine: bool = False                     # "surat tugas yang saya ikuti"
    # archive
    category_tokens: List[str] = field(default_factory=list)
    access_levels: List[str] = field(default_factory=list)
    retention: Optional[str] = None
    vital: bool = False
    legal_hold: bool = False
    class_code: Optional[str] = None
    newest: Optional[str] = None           # newest | oldest
    uploader_tokens: List[str] = field(default_factory=list)   # "arsip yang diinput Siti"
    class_name_tokens: List[str] = field(default_factory=list)  # a classification code looked up by its name
    class_rank: Optional[Tuple[str, str]] = None   # ("aktif" | "inaktif", "max" | "min") retention ranking
    # employees
    role: Optional[str] = None
    name_tokens: List[str] = field(default_factory=list)
    name_explicit: bool = False
    position_tokens: List[str] = field(default_factory=list)   # "pegawai dengan jabatan X"
    self_lookup: bool = False              # "unit kerja saya apa"
    unstored: List[str] = field(default_factory=list)
    specific: bool = False
    hard: bool = False                     # the scope rests on a stated restriction, not only on a guess


def _token(raw: str) -> str:
    """A word reduced to letters and digits, safe inside a LIKE pattern."""
    return re.sub(r"[^0-9a-z]", "", (raw or "").lower())[:30]


def _phrase(raw: str) -> str:
    """A number or phrase reduced to letters, digits, spaces and the punctuation of numbers."""
    cleaned = re.sub(r"[^0-9A-Za-zÀ-ÿ\s/.\-]", " ", raw or "")
    return " ".join(cleaned.split())[:80]


def _negated(text: str, position: int) -> bool:
    """True when one of the two words in front of `position` negates what follows, or when
    "kecuali" / "selain" / "tidak termasuk" stands at most four words before it."""
    before = re.findall(r"[a-zà-ÿ]+", text[max(0, position - 24):position])[-2:]
    if any(word in _NEGATORS for word in before):
        return True
    wider = re.findall(r"[a-zà-ÿ]+", text[max(0, position - 60):position])[-5:]
    return any(word in {"kecuali", "selain"} for word in wider) or "tidak termasuk" in " ".join(wider)


def _find(pattern: str, text: str, scope: Scope) -> bool:
    """Search for a restriction word. A negated occurrence marks the scope uncertain instead."""
    found = False
    for m in re.finditer(pattern, text):
        if _negated(text, m.start()):
            scope.uncertain = True
        else:
            found = True
    return found


def _words_after(text: str, pattern: str, limit: int = 5, stop: frozenset = _STOP_AFTER_NAME) -> List[str]:
    """Content words that follow `pattern`, up to the first word that cannot belong to a name."""
    m = re.search(pattern + r"\s+((?:[a-zà-ÿ0-9&,()\-]+\s*){1," + str(limit) + r"})", text)
    if not m:
        return []
    words: List[str] = []
    for raw in re.sub(r"[,()]", " ", m.group(1)).split():
        if raw in stop or raw.isdigit():
            break
        if raw != "dan":
            words.append(raw)
    return [w for w in (_token(w) for w in words) if len(w) >= 3]


def _month_range(month: int, year: int) -> Tuple[str, str]:
    last = 31 if month in (1, 3, 5, 7, 8, 10, 12) else 30 if month != 2 else (
        29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28)
    return f"{year}-{month:02d}-01", f"{year}-{month:02d}-{last:02d}"


def _read_dates(s: Scope, plain: str) -> None:
    """Year, and a day or a month when one is named. `plain` is the text without codes and numbers."""
    m = _YEAR_RE.search(plain)
    if m:
        s.year = int(m.group(1))
    today = date.today()

    def default_year(month: int) -> int:
        # Without a year, a month means its most recent occurrence.
        return s.year or (today.year if month <= today.month else today.year - 1)

    def one_day(year: int, month: int, day: int, label: str = "") -> None:
        try:
            date(year, month, day)
        except ValueError:
            # A date that does not exist ("31 April"): no filter can stand for it.
            s.uncertain = True
            return
        iso = f"{year}-{month:02d}-{day:02d}"
        s.date_range, s.date_label = (iso, iso), (label or iso)

    m = _ISO_DAY_RE.search(plain)
    if m:
        one_day(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return
    m = _SLASH_DAY_RE.search(plain)
    if m:
        one_day(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        return
    m = _DAY_RE.search(plain)
    if m:
        month = _MONTHS[m.group(2)]
        year = int(m.group(3)) if m.group(3) else default_year(month)
        one_day(year, month, int(m.group(1)), f"{int(m.group(1))} {_MONTH_NAMES[month]} {year}")
        return
    m = _MONTH_RE.search(plain)
    if m:
        month = _MONTHS[m.group(1)]
        year = int(m.group(2)) if m.group(2) else default_year(month)
        if not m.group(2) and not s.year:
            s.month_only = month
        s.date_range, s.date_label = _month_range(month, year), f"{_MONTH_NAMES[month]} {year}"


def _is_slash_date(value: str) -> bool:
    m = _SLASH_DAY_RE.fullmatch(value.strip(".,;:?!"))
    return bool(m) and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(1)) <= 31


def _without_numbers(text: str) -> str:
    """`text` with letter and document numbers blanked; a date written with slashes is kept."""
    return _NUMBER_RE.sub(lambda m: m.group(0) if _is_slash_date(m.group(0)) else " ", text)


def _take_words(chunk: str, stop: frozenset, limit: int = 4) -> List[str]:
    """Leading content words of `chunk`, up to the first word that cannot belong to a name."""
    words: List[str] = []
    for raw in re.sub(r"[,()?!.]", " ", chunk).split()[:limit + 2]:
        if raw in stop or raw.isdigit():
            break
        if raw != "dan":
            words.append(raw)
    return [w for w in (_token(w) for w in words) if len(w) >= 3][:limit]


def analyse(message: str, user=None) -> Scope:
    cased = normalize(message or "").strip()
    text = cased.lower()
    s = Scope(text=text, cased=cased)
    if not text or _COMPOSE_RE.search(text):
        # A request to write something (a draft letter, a nota dinas) is not a data question.
        return s

    # Identifiers first, so that the digits inside them are not read as a year or a date.
    # A date written with slashes ("12/05/2026") has the shape of a number and is not one.
    for m in _NUMBER_RE.finditer(cased):
        if not _is_slash_date(m.group(1)):
            s.number = _phrase(m.group(1)).rstrip("./-") or None
            break
    m = _AGENDA_RE.search(cased)
    if m:
        s.agenda = _phrase(m.group(1)).upper()
    plain = _CODE_TOKEN_RE.sub(" ", _without_numbers(text))
    s.plain = plain
    _read_dates(s, plain)
    m = _CLASS_CODE_RE.search(_NUMBER_RE.sub(" ", cased))
    if m:
        s.class_code = m.group(1)

    explain = _EXPLAIN_RE.search(text)
    if explain and ((re.search(r"\b(?:tujuan|maksud)\b", explain.group(0)) and re.search(
            r"\b(surat|dokumen|nota\s+dinas|penugasan|perjalanan\s+dinas)\b", text)) or (
            re.search(r"\b(?:itu|adalah)\s+apa", explain.group(0)) and re.search(
                r"\b(jabatan|nip|role|peran|bagian|status|nomor|tanggal|perihal|pengirim|kategori|kode)\w*\b", text))):
        # "Apa tujuan surat tugas ke Bitung?", "Jabatan Siti Rahmawati itu apa?": a field of a record.
        explain = None
    if explain and not (
            _DATA_REQUEST_RE.search(text) or s.number or s.agenda or s.class_code or s.year or s.date_range
            or _ACCOUNT_CODE_RE.search(text)):
        # "apa itu legal hold", "jelaskan arsip vital", "apa fungsi operator": an explanation,
        # not a listing of the records that carry the word.
        return s
    if re.search(r"^\s*(?:apakah|apa|bolehkah|haruskah|perlukah|wajibkah|bisakah|dapatkah)\b", text) and re.search(
            r"\b(harus|wajib|boleh|perlu|sebaiknya|seharusnya|diperbolehkan|diwajibkan|bolehkah|haruskah|perlukah|"
            r"wajibkah)\b", text) and not re.search(r"\b(saya|ada|sudah|belum|berapa|mana|siapa)\b", text) \
            and not (s.number or s.agenda or s.class_code):
        # "Apakah surat masuk harus didisposisi oleh ...?": a question about a rule, not about records.
        return s

    if re.search(r"\b(berapa\s+(?:jumlah|banyak)|ada\s+berapa|berapa\s+(?:surat|dokumen|arsip|pegawai|transaksi|orang)|"
                 r"jumlah(?:nya)?\b(?!\s+(?:keduanya|realisasi|pagu|total)))", text) \
            and not re.search(r"\b(daftar|tampilkan|sebutkan|apa\s+saja|mana\s+saja)\b", text):
        s.wants = "count"
    s.premise = bool(re.search(r"^\s*(mengapa|kenapa)\b|\bkok\s+(?:bisa|sudah)\b", text))
    s.claims_excess = s.premise and bool(re.search(
        r"\b(melebihi|melampaui|lebih\s+(?:besar|tinggi|banyak)\s+dari|di\s+atas\s+pagu|over|jebol)\b", text))
    if re.search(r"\b(tertinggi|terbesar|terbanyak|paling\s+(?:tinggi|besar|banyak|gede|gedhe|jumbo)|maksimum)\b", text):
        s.ranking = "max"
    elif re.search(r"\b(terendah|terkecil|tersedikit|paling\s+(?:rendah|kecil|sedikit|dikit|mini)|minimum)\b", text):
        s.ranking = "min"
    if re.search(r"\b(terbaru|paling\s+baru|terakhir|paling\s+akhir)\b", text):
        s.newest = "newest"
    elif re.search(r"\b(terlama|paling\s+lama|tertua|paling\s+awal)\b", text):
        s.newest = "oldest"

    # A unit named as a restriction ("Subbagian UMLOG"), not as a grouping ("per subbagian").
    for unit in re.finditer(
            r"(?<!per\s)(?<!tiap\s)(?<!setiap\s)(?<!semua\s)(?<!seluruh\s)(?<!berdasarkan\s)(?<!\d\s)"
            r"\b(?:subbagian|sub\s+bagian|bagian|unit(?:\s+kerja)?)\s+((?:[a-zà-ÿ0-9&,()\-]+\s*){1,5})", text):
        first = unit.group(1).split()[0].strip(",()")
        if first in _PRONOUNS:
            s.own_unit = True
            break
        tokens = _take_words(unit.group(1), _UNIT_STOP)
        if tokens:
            s.unit_tokens = tokens
            break

    strong_match = _STRONG_BUDGET_RE.search(text)
    strong_budget = bool(strong_match)
    core_budget = bool(_CORE_BUDGET_RE.search(text))
    letter_match = _EXPLICIT_LETTER_RE.search(text)
    archive_match = re.search(r"\b(arsip|dokumen\s+arsip)\b", text)
    titled = _TITLED_DOC_RE.search(_without_numbers(cased))
    archive_field = bool(_ARCHIVE_FIELD_RE.search(text))

    def led_by(match) -> bool:
        """The record word comes first and a subject cue puts the budget word inside its subject
        ("surat masuk perihal anggaran", "dokumen arsip kategori anggaran")."""
        return bool(match and strong_match and match.start() < strong_match.start() and re.search(
            r"\b(perihal|tentang|mengenai|terkait|soal|kategori|berkategori|berjudul|judul)\b",
            text[match.end():strong_match.start() + 1]))

    m = _UNSTORED_ANY_RE.search(text)
    if m and not _RECORD_WORDS_RE.search(text):
        # Meeting attendance and the like are not stored anywhere in the system.
        s.domain, s.unstored, s.specific, s.hard = "unstored", [" ".join(m.group(0).split())], True, True
        return s
    if _LETTER_FORMAT_RE.search(text):
        m = _LETTER_TYPE_RE.search(cased)
        s.domain, s.specific, s.hard = "letter_type", True, True
        s.letter_type = (m.group(1) if m else None)
        return s

    reference_words = bool(re.search(
        r"\b(kode\s+klasifikasi|klasifikasi\s+arsip|masa\s+retensi|jadwal\s+retensi|jenis\s+surat|klasifikasi)\b", text))
    if s.class_code and (reference_words or re.search(r"\bretensi\b", text)) and not strong_budget \
            and not re.search(r"\b(dokumen|arsip\s+(?:yang|dengan|apa)|daftar\s+arsip)\b", text):
        s.domain = "classification"
        s.specific = s.hard = True
        return s
    lower_titled = bool(_LOWER_TITLED_RE.search(text))
    if reference_words and not s.class_code and not titled and not lower_titled and not re.search(r"\bdokumen\b", text) \
            and re.search(r"\b(kode\s+klasifikasi|klasifikasi\s+arsip|klasifikasi)\b", text) and not strong_budget:
        # A classification code looked up by its name ("kode klasifikasi untuk pemutakhiran data
        # pemilih") or ranked by its retention ("retensi inaktif paling lama").
        m = re.search(r"\bretensi\s+(aktif|inaktif)\w*", text)
        longest = re.search(r"\b(paling\s+(?:lama|panjang)|terlama|terpanjang|tertinggi|terbesar|maksimum)\b", text)
        shortest = re.search(r"\b(paling\s+(?:singkat|pendek|cepat|sebentar)|tersingkat|terpendek|tercepat|terendah|terkecil|"
                             r"minimum)\b", text)
        if (longest or shortest) and re.search(r"\bretensi\b", text):
            s.domain, s.specific, s.hard = "classification", True, True
            s.class_rank = ((m.group(1) if m else "inaktif"), "max" if longest else "min")
            return s
        m = re.search(r"\b(?:untuk|utk|bagi|tentang|soal|mengenai|arsip|dokumen)\s+((?:[a-z0-9&\-]+\s*){1,6})", text)
        stop = _STOP_AFTER_NAME | frozenset("apa ya dong kah nya kode klasifikasi arsip dokumen".split())
        words = _take_words(m.group(1), stop, limit=5) if m else []
        if words:
            s.domain, s.specific, s.hard, s.class_name_tokens = "classification", True, True, words
            return s
        # The classification codes and the letter types are small reference tables with their own listing.
        return s
    if reference_words and not s.class_code and not titled and not lower_titled and not re.search(r"\bdokumen\b", text):
        return s

    if _TX_CODE_RE.search(cased) and not _ASSIGNMENT_RE.search(text):
        s.domain = "budget"
    elif _ASSIGNMENT_RE.search(text):
        s.domain = "assignment"
    elif led_by(letter_match):
        s.domain = "letters"
    elif led_by(archive_match):
        s.domain = "archive"
    elif (titled or _LOWER_TITLED_RE.search(text)) and archive_field and not core_budget:
        # A field of a document named by its title ("SK Tim Monitoring ... kode klasifikasinya apa").
        s.domain = "archive"
    elif strong_budget and not core_budget and (_LETTER_RE.search(text) or archive_match):
        # "triwulan" alone does not make a letter or a document a budget question
        # ("surat permohonan ATK triwulan I").
        s.domain = "letters" if _LETTER_RE.search(text) else "archive"
    elif strong_budget:
        s.domain = "budget"
    elif letter_match:
        s.domain = "letters"
    elif archive_match:
        s.domain = "archive"
    elif _WEAK_BUDGET_RE.search(text):
        s.domain = "budget"
    elif _LETTER_RE.search(text) or s.agenda:
        s.domain = "letters"
    elif _ARCHIVE_RE.search(text):
        s.domain = "archive"
    elif (_EMPLOYEE_RE.search(text) or s.unit_tokens or s.own_unit or _UNSTORED_RE.search(text)
          or re.search(r"\b(?:sub\s*bagian|bagian|unit(?:\s+kerja)?)\s+(?:apa|mana)\b", text)):
        s.domain = "employee"

    if s.domain == "budget":
        _analyse_budget(s)
    elif s.domain == "assignment":
        _analyse_assignment(s)
    elif s.domain == "letters":
        _analyse_letters(s)
    elif s.domain == "archive":
        _analyse_archive(s)
    elif s.domain == "employee":
        _analyse_employee(s)
    return s


_EXPENDITURE_CLASS = {"pegawai": "51", "barang": "52", "modal": "53"}
_NEG_BEFORE_RE = re.compile(r"\b(?:tidak|bukan|selain|kecuali|tanpa|non)\b(?:\s+[a-z]+){0,3}\s*$")
_HONORIFICS = frozenset("pak bu ibu bapak mas mbak sdr saudara saudari bpk bp".split())
# Words that end a person's name read after a verb ("dicatat sebagai ...", "diajukan melalui ...").
_NAME_STOP = frozenset((
    "sebagai melalui menggunakan memakai pakai lewat via secara dengan untuk pada di ke dari dalam atas mekanisme "
    "tahun bulan tanggal status nomor akun arsip dokumen transaksi").split())
_TX_PENDING_RE = re.compile(r"\bbelum\s+(?:di\s*)?(?:verifikasi|diverifikasi|terverifikasi|acc)\b")
_TX_STATUS_PATTERNS = (
    ("submitted", r"\b(submitted|berstatus\s+diajukan|status\s+diajukan|sudah\s+diajukan|telah\s+diajukan|"
                  r"menunggu\s+(?:di\s*)?verifikasi|belum\s+(?:di\s*)?(?:verifikasi|diverifikasi|terverifikasi|acc))\b"),
    ("draft", r"\b(draft|draf|konsep)\b"),
    ("rejected", r"\b(ditolak|rejected|dikembalikan|tertolak|penolakan)\b"),
    ("verified", r"\b(terverifikasi|diverifikasi|verified|disahkan)\b"),
)
_LETTER_STATUS_PATTERNS = (
    ("approved", r"\b(disetujui|approved|di\s*-?\s*approve|di\s*-?\s*acc)\b"),
    ("assigned", r"\b(didisposisi\w*|diteruskan|assigned|sedang\s+ditindaklanjuti|berstatus\s+ditugaskan)\b"),
    ("draft", r"\b(draft|draf|konsep)\b"),
    ("submitted", r"\b(berstatus\s+diajukan|status\s+diajukan|submitted|menunggu\s+persetujuan)\b"),
    ("revision", r"\b(direvisi|perlu\s+revisi|revision)\b"),
    ("registered", r"\b(berstatus\s+terdaftar|status\s+terdaftar|teregistrasi|registered)\b"),
    ("archived", r"\b(diarsipkan|terarsip|archived)\b"),
    ("completed", r"\b((?:sudah|telah)\s+(?:beres|selesai|tuntas|kelar|rampung|ditindaklanjuti|ditangani)|"
                  r"selesai\s+ditindaklanjuti|completed|berstatus\s+selesai|status\s+selesai|\bselesai\b|\btuntas\b)"),
)
_LETTER_OPEN_RE = re.compile(
    r"\b(belum\s+(?:beres|selesai|tuntas|kelar|rampung|(?:di\s*)?tindak\s*lanjut\w*|(?:di\s*)?proses|ditangani)|"
    r"masih\s+(?:proses|diproses|jalan|berjalan|menunggu|terbuka|nunggu)|menunggu\s+(?:di\s*)?tindak\s*lanjut\w*|"
    r"nunggu\s+ditindaklanjuti|pending|tertunda|on\s*going|outstanding)\b")
_UNSTORED_RE = re.compile(
    r"\b(gaji(?:\s+pokok)?|tunjangan|honor(?:arium)?|penghasilan|upah|alamat(?:\s+rumah)?|telepon|telp|"
    r"nomor\s+hp|nomor\s+telepon|handphone|\bhp\b|whatsapp|email|surel|tanggal\s+lahir|tempat\s+lahir|umur|usia|"
    r"pendidikan(?:\s+terakhir)?|ijazah|golongan|pangkat|cuti|absen\w*|kehadiran|presensi|rekening|npwp|"
    r"status\s+(?:kawin|perkawinan|pernikahan)|agama|golongan\s+darah)\b")
# After an explicit cue ("perihal anggaran", "tentang pagu") the word is the subject, whatever else it means.
_BUDGET_WORDS = frozenset("anggaran pagu realisasi serapan sisa total jumlah".split())
_SUBJECT_STOP = _STOP_AFTER_NAME | frozenset((
    "masuk keluar tugas terbaru terakhir tadi kemarin semua seluruh daftar saya kami nomor agenda tanpa filter "
    "lengkap semuanya terlama pertama hari minggu lalu depan baru lama apa aja saja gimana bagaimana dong ya "
    "tolong mohon coba cek lihat tampilkan sebutkan berikan cari carikan ada berapa jumlah total rekap").split())


def _analyse_budget(s: Scope) -> None:
    text = s.text
    codes = _ACCOUNT_CODE_RE.findall(text) + _ANY_ACCOUNT_CODE_RE.findall(text)
    s.account_codes = [c for c in dict.fromkeys(codes) if re.fullmatch(r"\d{5,7}", c)]
    if not s.account_codes:
        if re.search(r"\bakun(?:-akun)?\s+(?:anggaran\s+)?(?:saya|kami|kita|ku)\b", text):
            # "akun saya": the accounts this user may see. The row-level permissions are the filter.
            s.visible_accounts = True
        else:
            inferred = False
            # An account's name ends at punctuation ("akun Belanja Bahan, transaksi mana ...").
            m = re.search(r"\bakun(?!\s+anggaran\b)(?!\s+(?:admin\w*|pengguna|login|user|email|operator|pegawai)\b)"
                          r"(?:\s+anggaran)?\s+([^,.;:?!()]{1,80})", text)
            tokens = _take_words(m.group(1), _ACCOUNT_STOP, limit=5) if m else []
            if not tokens:
                tokens = _words_after(text, r"\bbelanja", limit=4, stop=_ACCOUNT_STOP)
                if tokens:
                    tokens, inferred = ["belanja"] + tokens, True
            if not tokens and re.search(r"\bperjalanan\s+dinas\b", text):
                tokens, inferred = ["perjalanan", "dinas"], True
            generic = {"apa", "mana", "saja", "anggaran", "tersebut", "ini", "itu", "tiap", "semua", "seluruh", "masing",
                       "dikelola", "milik", "berapa", "paling", "persentase", "serapannya", "tertinggi", "terendah",
                       "terbesar", "terkecil", "lain", "lainnya", "baru", "kode", "akun"}
            s.account_tokens = [t for t in tokens if t not in generic][:4]
            if s.account_tokens == ["belanja"]:
                s.account_tokens = []
            s.account_inferred = inferred and bool(s.account_tokens)
            # "belanja barang", "belanja pegawai", "belanja modal" are the expenditure classes of
            # the standard chart of accounts: the accounts whose code starts with 52, 51 and 53.
            if inferred and len(s.account_tokens) == 2 and s.account_tokens[1] in _EXPENDITURE_CLASS:
                s.account_class, s.account_tokens, s.account_inferred = s.account_tokens[1], [], False
            if inferred:
                # Two or more names ("belanja bahan dan belanja perjalanan dinas") are separate accounts.
                groups: List[List[str]] = []
                for m in re.finditer(r"\bbelanja\s+", text):
                    words = _take_words(text[m.end():m.end() + 60],
                                        _ACCOUNT_STOP | frozenset({"dan", "serta", "atau", "belanja", "vs"}), limit=3)
                    words = [w for w in words if w not in generic]
                    if words and ["belanja"] + words not in groups:
                        groups.append(["belanja"] + words)
                if len(groups) >= 2:
                    s.account_groups, s.account_tokens, s.account_class, s.account_inferred = groups[:3], [], None, True

    m = _TX_CODE_RE.search(s.cased)
    if m:
        s.tx_number = _phrase(m.group(1))
    elif s.number and re.search(r"\b(transaksi|nomor\s+dokumen|dokumen\s+(?:bayar|pembayaran)|nomor\s+sp2d)\b", text):
        s.tx_number = s.number

    s.without_realisation = bool(re.search(r"\bakun\b", text) and re.search(
        r"\b(?:belum|tidak|tanpa)\s+(?:ada\s+|punya\s+|memiliki\s+|pernah\s+)?(?:realisasi|serapan|penyerapan)\b|"
        r"\brealisasi(?:nya)?\s+(?:masih\s+)?(?:nol|kosong|0)\b", text))
    s.without_transactions = bool(not s.without_realisation and re.search(r"\bakun\b", text) and re.search(
        r"\b(?:belum|tidak|tanpa)\s+(?:ada\s+|punya\s+|memiliki\s+|pernah\s+)?transaksi\b", text))

    s.pending_wording_early = bool(_TX_PENDING_RE.search(text))
    # Statuses. A negated status ("belum ditolak", "tidak terverifikasi") is left out of the
    # statuses that count; it is not a reason to give up on the question.
    remainder = text
    for status, pattern in _TX_STATUS_PATTERNS:
        positive = negative = False
        for m in re.finditer(pattern, remainder):
            if _negated(remainder, m.start()):
                negative = True
            else:
                positive = True
        if positive:
            s.tx_statuses.append(status)
        elif negative:
            s.tx_excluded.append(status)
        remainder = re.sub(pattern, " ", remainder)
    if s.without_realisation:
        s.tx_statuses, s.tx_excluded = [], []
    elif s.without_transactions:
        s.tx_excluded = []
    elif s.pending_wording_early and s.tx_excluded:
        # "belum terverifikasi tetapi belum ditolak": every status that is not verified, minus the excluded.
        s.tx_statuses = [st for st in ("draft", "submitted", "rejected") if st not in s.tx_excluded]
    elif s.tx_excluded:
        base = s.tx_statuses or [st for st in ("draft", "submitted", "verified", "rejected")]
        s.tx_statuses = [st for st in base if st not in s.tx_excluded]
    s.pending_wording = bool(_TX_PENDING_RE.search(text))
    s.all_statuses = bool(re.search(r"\b(semua|seluruh|segala|apa\s*pun)\s+status", text))
    if re.search(r"\b(sspb|koreksi)\b", text) and not s.tx_number:
        return  # corrections have their own listing in kirana_queries

    # Payment mechanism and payment document named as a restriction.
    pay_context = re.search(r"\b(mekanisme|dibayar\w*|bayar|pembayaran|lewat|melalui|via|pakai|menggunakan|secara|"
                            r"uang\s+persediaan|langsung)\b", text)
    s.tx_mechanisms_negated = False
    tx_context = re.search(r"\b(transaksi|realisasi\w*)\b", text)
    for code, pattern in (("TUP", r"\btambahan\s+uang\s+persediaan\b|\btup\b"),
                          ("GUP", r"\bganti\s+uang\s+persediaan\b|\bgup\b"),
                          ("UP", r"(?<!tambahan\s)(?<!ganti\s)\buang\s+persediaan\b|\bup\b"),
                          ("LS", r"\b(?:pembayaran|bayar)\s+langsung\b|\bls\b")):
        m = re.search(pattern, text)
        if not m or code in s.tx_mechanisms:
            continue
        distinctive = code in ("TUP", "GUP") or " " in m.group(0) or re.search(rf"\b{code}\b", s.cased)
        if pay_context or (distinctive and tx_context):
            s.tx_mechanisms.append(code)
            if _negated(text, m.start()) or _NEG_BEFORE_RE.search(text[:m.start()]):
                s.tx_mechanisms_negated = True
    if not s.tx_number:
        for m in re.finditer(r"\b(?:dokumen|bukti|jenis\s+dokumen)\s+(?:bayar|pembayaran)?\s*(?:berupa\s+|nya\s+)?"
                             r"(spby|spp|spm|sp2d|kuitansi|kwitansi)\b|\b(?:pakai|dengan|menggunakan|berupa)\s+"
                             r"(spby|spp|spm|sp2d|kuitansi|kwitansi)\b", text):
            word = (m.group(1) or m.group(2)).replace("kwitansi", "kuitansi")
            value = {"spby": "SPBy", "spp": "SPP", "spm": "SPM", "sp2d": "SP2D", "kuitansi": "Kuitansi"}[word]
            if value not in s.tx_pay_docs:
                s.tx_pay_docs.append(value)
            if _negated(text, m.start()) or _NEG_BEFORE_RE.search(text[:m.start()]):
                s.tx_pay_docs_negated = True
    # A person who entered or verified the transactions.
    for role, cue in (("verifier", r"\b(?:diverifikasi|diverif|disahkan|di\s*-?\s*acc|diapprove)\s+(?:oleh|sama|ama)\s+"),
                      ("inputter", r"\b(?:diinput|diinputkan|dientri|dientry|dicatat|dimasukkan|diajukan|dibuat)\s+"
                                   r"(?:(?:oleh|sama|ama)\s+)?")):
        m = re.search(cue + r"((?:[a-zà-ÿ.]+\s*){1,4})", text)
        if m:
            names = []
            for raw in m.group(1).split():
                word = raw.strip(".")
                if word in _HONORIFICS and not names:
                    continue
                if word in _KNOWN or word in _PARTY_STOP or word in _NAME_STOP or len(word) < 3:
                    break
                names.append(_token(word))
            if names:
                s.tx_person = (role, names[:3])
                break

    # Fields of the ceiling or the account that are asked for.
    for key, pattern in (
            ("nomor_sk", r"\b(nomor\s+sk|no\s+sk|sk\s+dipa|nomor\s+dipa|dasar\s+(?:penetapan\s+)?pagu|"
                         r"sk\s+(?:penetapan\s+)?pagu|surat\s+keputusan\s+(?:penetapan\s+)?pagu|dasar\s+hukum\s+pagu)\b"),
            ("tanggal_sk", r"\b(tanggal\s+sk|sk\b.{0,60}\b(?:tanggal|ditetapkan|kapan)|ditetapkan\s+(?:pada\s+)?tanggal)\b"),
            ("keterangan", r"\bketerangan\s+(?:pagu|anggaran)\b"),
            ("program", r"(?<!sub\s)(?<!sub-)\bprogram(?:nya)?\b(?!\s*kerja)"),
            ("sub_program", r"\bsub\s*-?\s*program(?:nya)?\b"),
            ("jenis_belanja", r"\bjenis\s+belanja(?:nya)?\b")):
        if re.search(pattern, text) and key not in s.budget_fields:
            s.budget_fields.append(key)
    if "sub_program" in s.budget_fields and "program" in s.budget_fields and not re.search(
            r"\bprogram\b", re.sub(r"\bsub\s*-?\s*program", " ", text)):
        s.budget_fields.remove("program")
    m = re.search(r"\bprogram\s+((?:[a-z]+\s*){1,5})", text)
    if m and "program" in s.budget_fields:
        words = _take_words(m.group(1), _STOP_AFTER_NAME | frozenset({"apa", "nya", "dan", "sub", "untuk", "sama", "serta"}),
                            limit=4)
        if words and any(w not in _KNOWN for w in words):
            s.program_tokens, s.budget_fields = words, [f for f in s.budget_fields if f != "program"]
    if "nomor_sk" in s.budget_fields and "tanggal_sk" not in s.budget_fields and re.search(r"\b(tanggal|kapan)\b", text):
        s.budget_fields.append("tanggal_sk")

    realisation = bool(re.search(r"\b(realisasi\w*|terealisasi|terverifikasi|diverifikasi)\b", text))
    s.wants_transactions = (
        bool(re.search(r"\b(transaksi|nomor\s+dokumen|sp2d|spby|bukti\s+bayar)\b", text))
        or any(st in s.tx_statuses for st in ("submitted", "draft", "rejected"))
        or bool(s.tx_excluded) or bool(s.tx_mechanisms) or bool(s.tx_pay_docs) or bool(s.tx_person)
        or s.all_statuses
        or (s.date_range is not None and realisation)) and not s.without_realisation
    s.wants_revisions = bool(re.search(r"\b(?:di)?revisi(?:nya)?\b|\bpergeseran\b|\bperubahan\s+pagu\b", text)) \
        and not re.search(r"\bpagu\s+(?:awal\s+)?sebelum\s+revisi\b|\bsebelum\s+revisi\b", text)
    s.wants_difference = bool(re.search(r"\b(selisih|perbedaan|beda)\b", text))
    s.per_account = bool(
        re.search(r"\b(?:per|tiap|setiap|masing-masing|masing\s+masing)\s+akun\b", text)
        or (re.search(r"\b(?:semua|seluruh)\s+akun\b", text) and not re.search(r"\b(total|jumlah|keseluruhan)\b", text)))
    s.wants_owner = bool(
        (s.account_codes or s.account_tokens) and not s.unit_tokens and not s.own_unit
        and re.search(r"\b(milik|pemilik|dimiliki|dikelola|pengelola|punya|penanggung\s+jawab)\b", text)
        and re.search(r"\b(sub\s*bagian|bagian|unit|siapa)\b", text))
    s.compare = bool(len(s.account_codes) == 2 and re.search(
        r"\blebih\s+(?:besar|kecil|tinggi|rendah|banyak|sedikit)\b|\b(?:di)?banding\w*|\bvs\b|\bversus\b", text))

    if re.search(r"\bpagu\s+(?:awal|semula|mula)(?:nya)?\b|\bsebelum\s+revisi\b", text):
        s.metrics.append("pagu_awal")
    if re.search(r"\bpagu\s+aktif\w*\b|(?<!sisa\s)\bpagu(?:nya)?\b(?!\s+(?:awal|semula|mula|blokir|efektif|aktif))", text) \
            and not (s.ranking and re.search(r"\bpagu\s+(?:awal|semula|mula|blokir)", text)):
        s.metrics.append("pagu_aktif")
    if re.search(r"\b(?:di)?blokir(?:nya)?\b", text):
        s.metrics.append("pagu_blokir")
    if re.search(r"\bpagu\s+efektif\b", text):
        s.metrics.append("pagu_efektif")
    if realisation:
        s.metrics.append("realisasi")
    if re.search(r"\bsisa\b", text):
        s.metrics.append("sisa")
    if re.search(r"\b(serapan\w*|persen|persentase|penyerapan)\b|%", text):
        s.metrics.append("serapan")
    if re.search(r"\b(rpd|rencana\s+penarikan|triwulan|tw\s*[1-4i])", text):
        s.metrics.append("rpd")
        found: List[int] = []
        for m in re.finditer(r"\b(?:triwulan|tw)\s*(iv|iii|ii|i|[1-4])\b", text):
            value = {"i": 1, "ii": 2, "iii": 3, "iv": 4}.get(m.group(1)) or int(m.group(1))
            if value not in found:
                found.append(value)
        if len(found) == 2 and re.search(
                r"\b(?:triwulan|tw)\s*(?:iv|iii|ii|i|[1-4])\s*(?:s\.?\s*d\.?|sampai(?:\s+dengan)?|hingga|-|–)\s*", text):
            found = list(range(min(found), max(found) + 1))
        s.quarters = sorted(found)
    if s.quarters and realisation and not s.ranking and not s.date_range \
            and not re.search(r"\b(rpd|rencana|target)\b", text):
        # "realisasi triwulan I": what was realised in that quarter, not the plan for it and
        # not the figure of the whole year.
        s.quarter_span = (min(s.quarters), max(s.quarters))
        s.wants_transactions = True
        s.metrics = [m for m in s.metrics if m != "rpd"]
    # "Akun mana yang ... paling kecil, dan subbagian mana yang mengelolanya": the ranking is over
    # accounts; the unit is asked about the account found.
    ranks_accounts = bool(re.search(r"\bakun\b[^?.,]{0,40}\b(?:mana|apa)\b|\b(?:mana|apa)\b\s+(?:saja\s+)?akun\b", text))
    s.unit_ranking = bool(s.ranking and not ranks_accounts
                          and re.search(r"\b(?:sub\s*bagian|bagian|unit)\s+(?:mana|apa)\b", text))
    if s.unit_ranking:
        s.unit_tokens = []
    elif s.ranking and ranks_accounts and re.search(r"\b(?:sub\s*bagian|bagian|unit)\s+(?:mana|apa)\b", text):
        s.unit_tokens = []
    realisation_asked = bool(re.search(r"\b(realisasi\w*|terealisasi|serapan\w*|penyerapan)\b", text))
    s.rank_quarter = bool(s.ranking and "rpd" in s.metrics and s.quarters and not s.quarter_span and not realisation_asked)
    if s.ranking and s.quarters and realisation_asked and not s.quarter_span:
        # "akun dengan realisasi triwulan II terendah": realisation dated in that quarter.
        s.period_quarters = (min(s.quarters), max(s.quarters))
        s.metrics = [m for m in s.metrics if m != "rpd"]
    if (s.without_realisation or s.without_transactions) and (s.quarters or s.date_range):
        s.period_quarters = (min(s.quarters), max(s.quarters)) if s.quarters else None

    s.specific = bool(
        s.account_codes or s.account_tokens or s.account_class or s.account_groups or s.unit_tokens or s.own_unit
        or s.visible_accounts or s.quarter_span or s.tx_number or s.tx_mechanisms or s.tx_pay_docs or s.tx_person
        or s.tx_excluded or s.budget_fields or s.without_realisation or s.without_transactions or s.program_tokens
        or (s.per_account and s.metrics and not re.search(r"\b(rincian|ringkasan|rekap|rician)\b", text))
        or any(st != "verified" for st in s.tx_statuses) or s.all_statuses
        or (s.wants_transactions and (s.tx_statuses or s.date_range))
        or s.ranking or s.premise or "pagu_awal" in s.metrics or s.wants_difference or s.uncertain)
    # A plain list of revisions without any restriction stays with the general revision summary.
    if s.wants_revisions and not (s.account_codes or s.account_tokens or s.account_class or s.account_groups
                                  or s.unit_tokens
                                  or s.own_unit or s.visible_accounts or s.premise or s.ranking):
        s.specific = False
    s.hard = s.specific


def _keywords(tokens: Sequence[str]) -> List[str]:
    """Inferred keywords without the verbs and question words that are never part of a subject."""
    return [t for t in tokens if not _NOT_A_KEYWORD_RE.match(t)]


def _subject_words(s: Scope) -> None:
    """Keywords of a letter's subject: stated ("tentang X") or inferred ("surat X ...")."""
    text = s.text
    stated = _words_after(text, r"\b(?:tentang|perihal(?!nya)|mengenai|berjudul|hal|soal|terkait)", limit=6,
                          stop=_SUBJECT_STOP - _BUDGET_WORDS)
    if stated:
        s.hard_tokens = stated[:5]
        return
    inferred = _words_after(_NUMBER_RE.sub(" ", text), r"\b(?:surat(?:\s+(?:masuk|keluar))?|nota\s+dinas)",
                            limit=6, stop=_SUBJECT_STOP | _PRONOUNS | _PARTY_STOP)
    s.soft_tokens = _keywords(t for t in inferred if t not in {"surat", "nota", "dinas", "yang"})[:5]


def _analyse_letters(s: Scope) -> None:
    text = s.text
    if re.search(r"\bsurat\s+masuk\b", text):
        s.letter_kind = "masuk"
    elif re.search(r"\b(surat\s+keluar|nota\s+dinas)\b", text):
        s.letter_kind = "keluar"
    if not s.number:
        # "nota dinas 018", "surat nomor 405": the leading part of a number. A count ("10 surat
        # terakhir") or a day ("surat masuk 12 mei") is not one.
        m = re.search(r"\b(?:nota\s+dinas|nomor|no|surat\s+(?:masuk|keluar))\s+(?:nomor\s+|no\s+)?(\d{2,4})\b"
                      r"(?!\s*(?:surat|buah|lembar|terakhir|terbaru|pertama|hari|bulan|tahun|" + _MONTH_ALT + r")\b)", text)
        if m and not _YEAR_RE.fullmatch(m.group(1)):
            s.number_prefix = m.group(1)
    if _LETTER_OPEN_RE.search(text):
        s.letter_open = True
    else:
        for status, pattern in _LETTER_STATUS_PATTERNS:
            if _find(pattern, text, s) and status not in s.letter_statuses:
                s.letter_statuses.append(status)
    s.assigned_to_me = bool(re.search(
        r"\b(?:ditugaskan|didisposisi\w*|diberikan|diserahkan|dialamatkan)\s+(?:ke|kepada|untuk|pada)\s*(?:saya|ku|aku)\b|"
        r"\b(?:tugas|tanggung\s+jawab|disposisi)\s+saya\b|\bsaya\s+(?:tangani|pegang|kerjakan|tindaklanjuti)\b|"
        r"\buntuk\s+saya\b", text))
    s.wants_assignee = bool(re.search(
        r"\bsiapa\b.{0,60}\b(ditugaskan|menindaklanjuti|menangani|petugas|penanggung\s+jawab|pic|mengerjakan|pegang)\b|"
        r"\b(ditugaskan|didisposisi\w*)\s+(?:ke|kepada)\s+siapa\b|\b(petugas|penanggung\s+jawab|pic)(?:nya)?\b|"
        r"\b(?:sub\s*bagian|bagian|unit)\s+(?:mana|apa)\b.{0,40}\b(menangani|menindaklanjuti|ditugaskan|mengerjakan|"
        r"memegang|memproses)\b", text))
    # A named person the letter is assigned to ("ditugaskan ke Budi Santoso", "ditangani Siti").
    if not s.assigned_to_me:
        m = re.search(
            r"\b(?:(?:ditugaskan|didisposisi\w*|diberikan|diserahkan|dialamatkan)\s+(?:ke|kepada|untuk|pada)|"
            r"(?:ditangani|dipegang|dikerjakan|ditindaklanjuti|diproses)(?:\s+oleh)?|"
            r"(?:petugas|pic|penanggung\s+jawab)(?:nya)?(?:\s+adalah)?)\s+((?:[a-zà-ÿ.]+\s*){1,4})", text)
        if m:
            names: List[str] = []
            for raw in m.group(1).split():
                word = raw.strip(".")
                if word in _PARTY_STOP or word in _KNOWN or word in _NOT_A_UNIT:
                    break
                names.append(word)
            s.assignee_tokens = [t for t in (_token(w) for w in names) if len(t) >= 3][:3]
    if s.assignee_tokens:
        s.wants_assignee = False
        s.letter_statuses = [st for st in s.letter_statuses if st != "assigned"]
    elif not s.assigned_to_me and not s.wants_assignee and _find(r"\bditugaskan\b", text, s):
        s.letter_statuses.append("assigned")

    institution = r"(?:kpu|bawaslu|dinas|kantor|badan|sekretariat|pemerintah|pemkab|pemkot|pemprov|kementerian|polda|polres)"
    for target, cue in (("sender", r"\b(?:dari|pengirim(?:nya)?|dikirim\s+oleh|diajukan\s+oleh|dibuat\s+oleh)\s+"),
                        ("recipient", r"\b(?:kepada|ditujukan\s+ke(?:pada)?)\s+")):
        m = re.search(cue + r"((?:[A-ZÀ-Ý][\w.\-]*\s*){1,6})", s.cased)
        if not m:
            m = re.search(cue.replace("(?:", "(?i:", 1) + r"(" + institution + r"\b(?:\s+[a-zà-ÿ.\-]+){0,4})", s.cased,
                          re.IGNORECASE)
        if m:
            words = []
            for word in m.group(1).split():
                if word.lower().strip(".,?!") in _PARTY_STOP:
                    break
                words.append(word)
            value = _phrase(" ".join(words))
            if len(value) >= 3 and value.lower() not in _PRONOUNS:
                setattr(s, target, value)
    m = re.search(r"\b(?:bersifat|sifat(?:nya)?(?:\s+surat)?)\s+(sangat\s+segera|segera|penting|biasa|rahasia)\b", text)
    if m:
        s.sifat = m.group(1)
    for key, pattern in (("pengirim", r"\b(pengirim\w*|dari\s+siapa|siapa\s+yang\s+mengirim)\b"),
                         ("sifat_surat", r"\bsifat\w*\b"), ("tanggal", r"\b(tanggal\w*|kapan)\b"),
                         ("status", r"\bstatus\w*\b"), ("tujuan", r"\b(tujuan\w*|kepada\s+siapa|ke\s+mana)\b"),
                         ("perihal", r"\b(perihal\w*|tentang\s+apa)\b"), ("nomor_agenda", r"\bagenda\b"),
                         ("batas_waktu", r"\b(batas\s+waktu\w*|tenggat\w*|deadline\w*|jatuh\s+tempo)\b"),
                         ("penandatangan", r"\b(penandatangan\w*|ditandatangani\s+oleh|siapa\s+yang\s+(?:menandatangani|"
                                           r"tanda\s+tangan)|yang\s+tanda\s+tangan|tanda\s+tangan(?:nya)?\s+siapa)\b"),
                         ("tembusan", r"\btembusan\w*\b"), ("lampiran", r"\blampiran\w*\b"),
                         ("tanggal_terbit", r"\b(tanggal\s+terbit|kapan\s+(?:di)?terbit\w*|diterbitkan\s+(?:kapan|tanggal))\b")):
        if re.search(pattern, text):
            s.asked.append(key)
    if "tanggal_terbit" in s.asked and "tanggal" in s.asked:
        s.asked.remove("tanggal")
    if "batas_waktu" in s.asked and "tanggal" in s.asked and not re.search(r"\btanggal\s+(?:surat|masuk|kirim)", text):
        s.asked.remove("tanggal")

    # "Sudah di-acc belum?", "apakah sudah selesai?": the status is what is asked about the
    # letter, not a filter that would hide it when the answer is "not yet".
    status_question = bool(re.search(
        r"\b(?:sudah|udah|telah)\b[^?]{0,40}\b(?:belum|blm|atau\s+belum)\b|\b(?:apakah|apa)\s+(?:sudah|telah|masih)\b|"
        r"\bsudah\b[^?]{0,40}\b(?:ya|kah)\s*\?|\b(?:sudah|masih)\b[^?]{0,40}\?$", text))
    s.confirm = bool(re.search(r"\b(?:kan|bukan|betul|benar|bener|ya\s+kan|iya\s+kan)\s*\??\s*(?:$|[.!?]|tolong|mohon|sebutkan)",
                               text) or re.search(r"^\s*(?:apakah\s+)?(?:benar|betul|bener)\s+(?:bahwa|kalau|surat)\b", text))
    _subject_words(s)
    identified = bool(s.number or s.agenda or s.sender or s.recipient or s.hard_tokens or s.soft_tokens or s.number_prefix)
    if status_question and identified and (s.letter_statuses or s.letter_open):
        s.status_claim = list(s.letter_statuses) or ["open"]
        s.letter_statuses, s.letter_open = [], False
        if "status" not in s.asked:
            s.asked.append("status")
    s.wants_disposition = bool(not s.assigned_to_me and re.search(r"(?<!di)\bdisposisi(?:nya)?\b", text))
    if s.wants_disposition:
        s.letter_statuses = [st for st in s.letter_statuses if st != "assigned"]
    s.wants_history = bool(re.search(r"\b(riwayat\s+status|histori\w*\s+status|riwayat\s+(?:surat|persetujuan|perubahan)|"
                                     r"jejak\s+status|perubahan\s+status)\b", text))
    s.hard = bool(s.number or s.agenda or s.letter_open or s.letter_statuses or s.assigned_to_me
                  or s.wants_assignee or s.assignee_tokens or s.sender or s.recipient or s.sifat or s.date_range
                  or s.hard_tokens or s.uncertain or s.wants_disposition or s.wants_history)
    s.specific = bool(s.hard or s.number_prefix or s.soft_tokens)


def _analyse_assignment(s: Scope) -> None:
    text = s.text
    # A place is taken from "Kota X" / "Kabupaten X" (not when it is part of an institution's
    # name), or from the word right after "surat tugas ke", "berangkat ke", "tempat tugas di".
    direction = r"(?:\s+(utara|selatan|timur|barat|tengah|tenggara|raya))?"
    name = r"([a-zà-ÿ][a-zà-ÿ\-]{2,})"
    for pattern in (
        r"(?<!kpu\s)(?<!bawaslu\s)\b(?:kota|kabupaten|kecamatan|desa|kelurahan)\s+" + name + direction,
        r"\b(?:surat\s+tugas|penugasan|perjalanan\s+dinas|berangkat|pergi)\s+(?:\w+\s+)?(?:ke|menuju)\s+"
        + r"(?:(?:kota|kabupaten)\s+)?" + name + direction,
        r"\b(?:tempat\s+tugas|lokasi\s+tugas|tujuan\s+tugas)(?:nya)?\s+(?:di|ke|adalah)\s+(?:(?:kota|kabupaten)\s+)?"
        + name + direction,
    ):
        m = re.search(pattern, text)
        if m and m.group(1) not in _NOT_A_PLACE and m.group(1) not in _STOP_AFTER_NAME \
                and m.group(1) not in _GENERIC_PLACE:
            s.place_tokens = [t for t in (_token(g) for g in m.groups() if g) if len(t) >= 3]
            break
    guesses: List[str] = []
    if not s.place_tokens:
        # Words right after "surat tugas" may name the place or the purpose ("surat tugas bitung",
        # "surat tugas supervisi logistik"). They are a guess, applied as a soft filter.
        inferred = _words_after(_NUMBER_RE.sub(" ", text), r"\bsurat\s+tugas", limit=4,
                                stop=_SUBJECT_STOP | _PRONOUNS | _NOT_A_PLACE | {"ke", "di"})
        guesses += [t for t in inferred if t not in _GENERIC_PLACE]
        # The seat of an institution named as the destination ("ke KPU Kabupaten Minahasa Utara").
        m = re.search(r"\b(?:ke|menuju|di)\s+(?:kantor\s+)?(?:sekretariat\s+)?(?:kpu|bawaslu)\s+"
                      r"(?:(?:kota|kabupaten|provinsi)\s+)?" + name + direction, text)
        if m and m.group(1) not in _NOT_A_PLACE and m.group(1) not in _STOP_AFTER_NAME:
            guesses += [t for t in (_token(g) for g in m.groups() if g) if len(t) >= 3]
    # A word written with a capital that is not vocabulary may be a person on the team
    # ("peran Siti Rahmawati dalam surat tugas Bitung").
    cased_words = re.findall(r"[A-Za-zÀ-ÿ]+", _NUMBER_RE.sub(" ", s.cased))
    for position, shown in enumerate(cased_words):
        raw = shown.lower()
        if shown[0].isupper() and len(raw) >= 3 and raw not in _KNOWN and raw not in _NOT_A_PLACE and (
                position > 0 or (len(cased_words) > 1 and cased_words[1][0].isupper())):
            guesses.append(_token(raw))
    s.soft_tokens = [t for t in dict.fromkeys(_keywords(guesses))
                     if t and t not in s.place_tokens and t not in s.unit_tokens][:4]
    if not s.number:
        # "surat tugas 089": the leading part of an assignment letter's number.
        m = re.search(r"\bsurat\s+tugas\s+(?:nomor\s+|no\s+)?(\d{2,4})\b(?!\s*(?:orang|hari|bulan|tahun|buah)\b)", text)
        if m and not _YEAR_RE.fullmatch(m.group(1)):
            s.number_prefix = m.group(1)
            s.soft_tokens = [t for t in s.soft_tokens if t != m.group(1)]
    s.mine = bool(re.search(
        r"\bsaya\s+(?:ikuti|laksanakan|jalani|ikut|terlibat|berangkat|ditugaskan|menjadi\s+pelaksana)\b|"
        r"\b(?:melibatkan|menugaskan|untuk|atas\s+nama)\s+saya\b|\b(?:surat\s+tugas|penugasan)\s+saya\b", text))
    s.wants_basis = bool(re.search(r"\b(dasar(?:nya)?|didasarkan|berdasarkan\s+(?:keputusan|sk)|keputusan|"
                                   r"\bsk\b|arsip)\b", text))
    m = re.search(r"\b(ketua|anggota|koordinator|sekretaris)\b", text)
    if m:
        s.team_role = m.group(1)
    for key, pattern in (("tempat", r"\b(di\s*mana|ke\s+mana|tempat\w*|lokasi\w*|tujuan(?:nya)?)\b"),
                         ("jadwal", r"\b(kapan|tanggal\w*|jadwal\w*|berapa\s+hari|berapa\s+lama|mulai|sampai\s+kapan)\b"),
                         ("pelaksana", r"\b(siapa|pelaksana(?:nya)?|peserta|personel|tim(?:nya)?)\b"),
                         ("akun", r"\b(dibebankan|beban\s+anggaran\w*|akun|anggaran(?:nya)?|biaya(?:nya)?|dibiayai)\b"),
                         ("maksud", r"\b(maksud\w*|tujuan(?:nya)?|untuk\s+apa|dalam\s+rangka|keperluan\w*|agenda(?:nya)?)\b"),
                         ("peran", r"\b(peran\w*|sebagai\s+apa|jabatan\s+dalam\s+tim)\b"),
                         ("penandatangan", r"\b(penandatangan\w*|ditandatangani\s+oleh|siapa\b[^?]{0,30}\b(?:menandatangani|"
                                           r"tanda\s+tangan)|yang\s+tanda\s+tangan|tanda\s+tangan(?:nya)?\s+siapa)\b")):
        if re.search(pattern, text):
            s.asked.append(key)
    if "penandatangan" in s.asked and "pelaksana" in s.asked and not re.search(
            r"\b(pelaksana\w*|peserta|personel|tim(?:nya)?)\b", text):
        s.asked.remove("pelaksana")  # "siapa yang menandatangani": the signatory, not the team
    s.hard = bool(s.place_tokens or s.wants_basis or s.number or s.number_prefix or s.date_range or s.team_role
                  or s.year or s.mine or s.unit_tokens or s.wants == "count")
    s.specific = bool(s.hard or s.soft_tokens)


def _analyse_archive(s: Scope) -> None:
    text = s.text
    generic = {"dokumen", "arsip", "apa", "nya", "dengan", "nomor", "saja", "mana", "tersebut", "itu", "ini"}
    # A category may be any word, also one that is a budget or status word elsewhere ("kategori anggaran").
    s.category_tokens = [t for t in _words_after(
        text, r"\b(?:kategori|berkategori|jenis\s+arsip)", limit=3,
        stop=frozenset("apa mana yang dan atau dengan nya berapa saja ada itu ini pada di tahun serta".split()))
        if t not in generic]
    if re.search(r"\b(?:apa|apakah)\s+kategori(?:nya)?\b|\bkategori(?:nya)?\s+(?:apa|dokumen|arsip)\b", text):
        s.category_tokens = []  # the category is what is asked for, not a restriction
    # "internal" and "terbatas" are ordinary adjectives; they count as an access level only
    # next to a word that makes them one ("hak akses terbatas", "dokumen internal").
    level_context = {"akses", "bersifat", "arsip", "dokumen", "klasifikasi", "kategori", "tingkat", "level", "status",
                     "dan", "atau", "maupun", "rahasia", "yang"}
    for level, pattern in (("sangat_rahasia", r"\bsangat\s+rahasia\b"), ("rahasia", r"(?<!sangat\s)\brahasia\b"),
                           ("publik", r"\b(publik|public|terbuka\s+untuk\s+umum|(?:dilihat|diakses)\s+(?:oleh\s+)?umum|"
                                      r"bersifat\s+umum|akses\s+umum)\b")):
        if _find(pattern, text, s):
            s.access_levels.append(level)
    for level in ("terbatas", "internal"):
        for m in re.finditer(rf"\b{level}\b", text):
            before = re.findall(r"[a-zà-ÿ]+", text[max(0, m.start() - 24):m.start()])[-2:]
            if any(word in _NEGATORS for word in before):
                s.uncertain = True
            elif before and re.sub(r"nya$", "", before[-1]) in level_context and level not in s.access_levels:
                s.access_levels.append(level)
    if _find(r"\bsiap\s+(?:di)?susut\w*\b", text, s):
        s.retention = "siap_susut"
    elif _find(r"\b(inaktif|in-aktif)\b", text, s):
        s.retention = "inaktif"
    elif re.search(r"\b(?:status\s+)?retensi(?:nya)?\s+aktif\b|\bberstatus\s+aktif\b|\barsip\s+aktif\b", text):
        s.retention = "aktif"
    s.vital = _find(r"\bvital\b", text, s)
    s.legal_hold = _find(r"\blegal\s*hold\b", text, s)
    if s.unit_tokens or s.own_unit:
        s.uncertain = True  # documents are not filtered by unit here
    stated = _words_after(text, r"\b(?:tentang|perihal|mengenai|berjudul|bernama|judul|soal|terkait)", limit=6,
                          stop=_SUBJECT_STOP - _BUDGET_WORDS)
    if stated:
        s.hard_tokens = stated[:5]
    elif not (s.number or s.category_tokens or s.access_levels or s.retention or s.class_code or s.date_range):
        # "dokumen SK Tim Monitoring ...": the words after the document word may be its title.
        m = re.search(r"\b(?:dokumen(?:\s+arsip)?|arsip)\s+((?:[A-ZÀ-Ý0-9][\w.\-]*\s*){2,7})", _NUMBER_RE.sub(" ", s.cased)) \
            or _TITLED_DOC_RE.search(_NUMBER_RE.sub(" ", s.cased))
        if not m:
            # In lower case: the words after a document word or type, when one of them is not vocabulary.
            low = re.search(r"\b(?:dokumen(?:\s+arsip)?|arsip|sk|sop|berita\s+acara|laporan|keputusan|pedoman|juknis)\s+"
                            r"((?:[a-z0-9&\-]+\s*){1,8})", _NUMBER_RE.sub(" ", text))
            if low:
                words = _take_words(low.group(1), _SUBJECT_STOP | _TITLE_FIELD_STOP, limit=7)
                prefix = re.match(r"(sk|sop|berita\s+acara|laporan|keputusan|pedoman|juknis)\b", low.group(0))
                if len(words) >= 2 and (prefix or any(w not in _KNOWN and not w.isdigit() for w in words)):
                    s.soft_tokens = ([_token(prefix.group(1).split()[0])] if prefix else []) + words[:6]
        if m:
            words = [w for w in (_token(w) for w in m.group(1).split())
                     if len(w) >= 2 and w not in _STOP_AFTER_NAME and w not in {"sesuai", "atas"}]
            own = [w for w in words if w not in {"vital", "legal", "hold", "arsip", "dokumen"} and not w.isdigit()]
            # Next to "vital" or "legal hold" the words count as a title only when they name
            # a document ("Apakah SK Tim Monitoring termasuk arsip vital?").
            if len(own) >= 2 or not (s.vital or s.legal_hold):
                s.soft_tokens = words[:6]
    # A field the question asks for ("apa kode klasifikasi dokumen X", "nasib akhirnya apa").
    for key, pattern in (("kode_klasifikasi", r"\b(kode\s+klasifikasi\w*|klasifikasinya)\b"),
                         ("nasib_akhir", r"\bnasib\s+akhir\w*\b"),
                         ("kategori", r"\b(?:apa|apakah)\s+kategori(?:nya)?\b|\bkategori(?:nya)?\s+(?:apa|dokumen|arsip)\b"),
                         ("hak_akses", r"\b(hak\s+akses(?:nya)?|tingkat\s+akses(?:nya)?)\s*(?:apa|dokumen|arsip|\?|$)"),
                         ("status_retensi", r"\b(status\s+retensi\w*|retensinya)\b"),
                         ("nomor_dokumen", r"\bnomor(?:nya)?\s+dokumen(?:nya)?\b|\bnomornya\b|"
                                           r"\b(?:berapa|apa)\s+nomor(?:nya)?\b(?!\s+(?:formulir|agenda|surat|telepon|hp|berkas)\w*\b)"),
                         ("lokasi_fisik", r"\b(lokasi\s+fisik\w*|lokasi\s+(?:penyimpanan|simpan)\w*|tempat\s+(?:penyimpanan|simpan)\w*|"
                                          r"disimpan\s+di\s*(?:mana|lemari|rak|ruang)|di\s*mana\b[^?]{0,40}\bdisimpan|"
                                          r"lemari\s+(?:mana|apa)|rak\s+(?:mana|apa))\b"),
                         ("nomor_berkas", r"\b(?:nomor|no|kode)\s+berkas\w*\b|\bberkas(?:nya)?\s+(?:nomor|no)\b"),
                         ("pengunggah", r"\b(pengunggah|penginput|siapa\b[^?]{0,40}\b(?:meng)?(?:unggah|upload|input|arsipkan|"
                                        r"catat|rekam)\w*|(?:diunggah|diupload|diinput|diarsipkan)\s+oleh\s+siapa)\b"),
                         ("tanggal_retensi_aktif", r"\b(retensi\s+aktif\w*\s+(?:berakhir|habis|sampai|selesai|hingga)|"
                                                   r"(?:akhir|batas|habis)\w*\s+(?:masa\s+)?retensi\s+aktif|kapan\b[^?]{0,40}\bretensi\s+aktif|"
                                                   r"jatuh\s+tempo\s+retensi|kapan\b[^?]{0,40}\b(?:menjadi\s+)?inaktif)\b"),
                         ("tanggal_retensi_inaktif", r"\b(retensi\s+inaktif\w*\s+(?:berakhir|habis|sampai|selesai|hingga)|"
                                                     r"(?:akhir|batas|habis)\w*\s+(?:masa\s+)?retensi\s+inaktif|"
                                                     r"kapan\b[^?]{0,40}\b(?:boleh\s+)?(?:dimusnahkan|disusutkan|musnah))\b"),
                         ("event", r"\b(event|acara|kegiatan)\s*(?:nya)?\s*(?:apa|terkait)\b"),
                         ("versi_dokumen", r"\bversi(?:\s+dokumen)?(?:nya)?\b"),
                         ("tanggal_dokumen", r"\b(tanggal\w*|kapan)\b")):
        if key == "tanggal_dokumen" and any(k in s.asked for k in ("tanggal_retensi_aktif", "tanggal_retensi_inaktif")):
            continue
        if re.search(pattern, text) and not (key == "nomor_dokumen" and s.number) \
                and not (key == "tanggal_dokumen" and s.date_range) \
                and not (key == "status_retensi" and s.retention):
            s.asked.append(key)
    # The person who entered or uploaded the documents ("arsip yang diinput Siti").
    m = re.search(r"\b(?:diinput|diinputkan|diunggah|diupload|diarsipkan|dimasukkan|dicatat|ditambahkan|direkam|"
                  r"diupload)\s+(?:oleh\s+|sama\s+|ama\s+)?((?:[a-zà-ÿ.]+\s*){1,4})", text)
    if m:
        names: List[str] = []
        for raw in m.group(1).split():
            word = raw.strip(".")
            if word in _HONORIFICS and not names:
                continue
            if word in _KNOWN or word in _PARTY_STOP or word in _NAME_STOP or len(word) < 3:
                break
            names.append(_token(word))
        if names:
            s.uploader_tokens = names[:3]
            s.soft_tokens = [t for t in s.soft_tokens if t not in names]
            if s.unit_tokens == [] and s.uncertain and not (s.own_unit):
                pass
    s.hard = bool(s.number or s.category_tokens or s.access_levels or s.retention or s.vital or s.legal_hold
                  or s.class_code or s.date_range or s.hard_tokens or s.uncertain or s.uploader_tokens
                  or (s.newest and re.search(r"\bpaling\b|\bterlama\b|\btertua\b", text)))
    s.specific = bool(s.hard or s.soft_tokens)


_EMPLOYEE_WORDS = frozenset((
    "pegawai staf staff karyawan operator administrator admin jabatan jabatannya role rolenya peran perannya nip "
    "nipnya bekerja bertugas bernama nama namanya atas daftar beserta lengkap siapa punya unitnya bagiannya orang "
    "negeri sipil pns asn honorer kontrak tetap aktif").split())


def _analyse_employee(s: Scope) -> None:
    text = s.text
    s.unstored = list(dict.fromkeys(" ".join(m.group(1).split()) for m in _UNSTORED_RE.finditer(text)))
    s.self_lookup = bool(re.search(
        r"\b(?:unit\s+kerja|sub\s*bagian|bagian|jabatan|nip|role|peran)\s+(?:saya|ku|aku)\s+(?:itu\s+)?(?:apa|mana|berapa|di\s*mana)\b|"
        r"\b(?:apa|mana|berapa)\s+(?:unit\s+kerja|sub\s*bagian|bagian|jabatan|nip|role|peran)\s+(?:saya|ku|aku)\b|"
        r"\b(?:saya|aku)\s+(?:masuk|di|ada\s+di|bekerja\s+di|bertugas\s+di|ditempatkan\s+di|termasuk)\s+"
        r"(?:sub\s*bagian|bagian|unit)\s+(?:mana|apa)\b", text))
    if s.self_lookup:
        s.own_unit, s.unit_tokens = False, []
    m = re.search(r"\b(?:role|peran|hak\s+akses)(?:\s*-?\s*nya)?\s+(?:sebagai\s+|adalah\s+|itu\s+)?(admin|administrator|operator|pegawai)\b"
                  r"|\b(operator|administrator)\b|\bsebagai\s+(admin|operator)\b|\bber-?role\s+(admin|administrator|operator|pegawai)\b", text)
    if m:
        if _negated(text, m.start()):
            s.uncertain = True
        else:
            role = next(g for g in m.groups() if g)
            s.role = {"administrator": "admin", "admin": "admin", "operator": "operator", "pegawai": "pegawai"}[role]
    for key, pattern in (("jabatan", r"\bjabatan\w*\b"), ("nip", r"\bnip\w*\b"), ("role", r"\b(role\w*|peran\w*)\b"),
                         ("nama_bagian", r"\b(?:sub\s*)?bagian\s+(?:apa|mana)\b|\bdi\s+(?:sub\s*)?bagian\s+mana\b|"
                                         r"\bunit(?:\s+kerja)?\s+(?:apa|mana)\b|\b(?:unit\s+kerja|sub\s*bagian|bagian)\s+"
                                         r"(?:saya|ku|aku)\b")):
        if re.search(pattern, text) and not (key == "role" and s.role):
            s.asked.append(key)
    # A position stated as a restriction ("pegawai dengan jabatan Bendahara", "yang menjabat Kasubbag"),
    # as opposed to a question about someone's position ("jabatan Siti Rahmawati apa?").
    s.position_tokens = _words_after(
        text, r"\b(?:(?:dengan|ber|memiliki|punya)\s*jabatan(?:\s+sebagai)?|menjabat(?:\s+sebagai)?|bertugas\s+sebagai)",
        limit=3, stop=_STOP_AFTER_NAME | frozenset({"siapa", "apa", "berapa"}))[:3]
    explicit = _words_after(text, r"\b(?:bernama|atas\s+nama|nama(?:nya)?\s+(?:adalah\s+)?)", limit=3,
                            stop=_STOP_AFTER_NAME | _EMPLOYEE_WORDS)
    if s.position_tokens:
        pass
    elif explicit:
        s.name_tokens, s.name_explicit = explicit[:3], True
    else:
        # Words that are not vocabulary may be a person's name or a position ("siti rahmawati",
        # "Bendahara"). They are a guess: matched against name or position, never "not found".
        # Candidates are words written with a capital inside the sentence; in an all-lowercase
        # chat message, any unknown word, but only when the question asks for a person's attribute.
        cased_words = re.findall(r"[A-Za-zÀ-ÿ]+", _NUMBER_RE.sub(" ", s.cased))
        lowercase_chat = not any(w[0].isupper() for w in cased_words[1:])
        guess: List[str] = []
        for position, shown in enumerate(cased_words):
            raw = shown.lower()
            word = re.sub(r"(nya|kah|lah)$", "", raw) if len(raw) > 5 else raw
            capital_name = shown[0].isupper() and (
                position > 0 or (len(cased_words) > 1 and cased_words[1][0].isupper()))
            if not capital_name and not (lowercase_chat and s.asked):
                continue
            if (len(word) >= 3 and raw not in _KNOWN and word not in _KNOWN and word not in _EMPLOYEE_WORDS
                    and raw not in _EMPLOYEE_WORDS and word not in s.unit_tokens and not _UNSTORED_RE.fullmatch(raw)):
                guess.append(_token(word))
        s.soft_tokens = [g for g in dict.fromkeys(guess) if g][:3]
    if s.self_lookup:
        s.soft_tokens = []
    s.hard = bool(s.unstored or s.role or s.unit_tokens or s.own_unit or s.name_tokens or s.position_tokens
                  or s.self_lookup or s.uncertain)
    s.specific = bool(s.hard or s.soft_tokens)


# ---------------------------------------------------------------------------
# 3. Answers
# ---------------------------------------------------------------------------

_TX_LABEL = {"draft": "Draft", "submitted": "Diajukan (submitted)", "verified": "Terverifikasi (verified)",
             "rejected": "Ditolak/Dikembalikan (rejected)"}
_LETTER_LABEL = {"draft": "Draft", "submitted": "Diajukan (submitted)", "revision": "Revisi (revision)",
                 "approved": "Disetujui (approved)", "registered": "Terdaftar (registered)",
                 "assigned": "Ditugaskan (assigned)", "completed": "Selesai (completed)",
                 "archived": "Diarsipkan (archived)", "terbit": "Terbit"}
_ACCESS_NOTE = "pada data yang dapat diakses akun Anda"
_SHOW = 15            # rows shown in a table
_SHOW_ACCOUNTS = 30   # budget accounts shown in a table


def _kq():
    from app.services import kirana_queries
    return kirana_queries


def _like_all(column: str, tokens: Sequence[str]) -> List[str]:
    return [f"{column} LIKE '%{t}%'" for t in tokens if t]


def _in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


async def _fetch(sql: str, user, limit: int = _SHOW) -> Optional[Tuple[List[Dict[str, str]], bool]]:
    """Rows of `sql` (which must end without LIMIT), at most `limit`, and whether more exist."""
    res = await _kq()._run_rows(f"{sql} LIMIT {limit + 1}", user=user)
    if not res["ok"]:
        return None
    return res["rows"][:limit], (len(res["rows"]) > limit or res["truncated"])


async def _count(from_where: str, user, extra: str = "") -> Optional[Dict[str, str]]:
    """COUNT(*) (and any extra aggregate columns) over the full result, not over the rows shown."""
    res = await _kq()._run_rows(f"SELECT COUNT(*) AS jumlah{extra} {from_where}", user=user)
    if not res["ok"] or not res["rows"]:
        return None
    return res["rows"][0]


async def answer(message: str, *, user=None, history=None) -> Optional[Dict[str, Any]]:
    """Answer a question that names a specific scope, or return None."""
    if user is None:
        return None
    scope = analyse(message, user=user)
    if not scope.specific or scope.uncertain:
        return None
    if scope.domain == "budget":
        return await _answer_budget(scope, message, user, history)
    if scope.domain == "letters":
        return await _answer_letters(scope, user)
    if scope.domain == "assignment":
        return await _answer_assignment(scope, user)
    if scope.domain == "archive":
        return await _answer_archive(scope, user)
    if scope.domain == "employee":
        return await _answer_employee(scope, user)
    if scope.domain == "classification":
        return await _answer_classification(scope, user)
    if scope.domain == "letter_type":
        return await _answer_letter_type(scope, user)
    if scope.domain == "unstored":
        what = scope.unstored[0] if scope.unstored else "tersebut"
        return {"text": (f"Data {what} tidak tersimpan di sistem PTP-KPU, sehingga tidak dapat disampaikan. Sistem hanya "
                         "mencatat surat (termasuk undangan beserta tanggal dan tempat kegiatannya), surat tugas dan "
                         "pelaksananya, arsip, pegawai, serta anggaran; kehadiran peserta kegiatan tidak dicatat."),
                "used_database": False}
    return None


_LETTER_TYPE_WORDS = {"nota dinas": "nd", "surat dinas": "sd", "surat tugas": "st", "surat undangan": "und",
                      "undangan": "und", "keputusan": "kpt", "keputusan kpu": "kpt", "surat keputusan": "kpt"}


async def _answer_letter_type(s: Scope, user) -> Optional[Dict[str, Any]]:
    """The numbering format of a letter type, and the last number used where one is recorded."""
    kq = _kq()
    cond = ""
    if s.letter_type:
        word = " ".join(s.letter_type.lower().split())
        code = _LETTER_TYPE_WORDS.get(word, word)
        name = " ".join(_token(w) for w in word.split() if _token(w))
        cond = f"WHERE LOWER(j.kode_jenis) = '{_token(code)}' OR LOWER(j.nama_jenis) LIKE '%{name}%'"
    res = await kq._run_rows(
        "SELECT j.id_jenis_surat, j.kode_jenis, j.nama_jenis, COALESCE(j.format_nomor, '-') AS format_nomor "
        f"FROM jenis_surat j {cond} ORDER BY j.nama_jenis ASC LIMIT 20", user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": f"Tidak ditemukan jenis surat {s.letter_type or ''} di sistem ({_ACCESS_NOTE}).".replace("  ", " "),
                "used_database": True}
    lines: List[str] = []
    for r in res["rows"]:
        lines.append(f"Format penomoran **{kq._escape_md(r.get('nama_jenis'))}** (kode {kq._escape_md(r.get('kode_jenis'))}): "
                     f"`{r.get('format_nomor')}`.")
    if len(res["rows"]) == 1:
        lines += ["", "Bagian dalam kurung kurawal diisi otomatis: {nomor_urut} = nomor urut surat jenis ini, "
                      "{kode_bagian} = kode bagian pembuat, {kode_klasifikasi} = kode klasifikasi arsip, "
                      "{bulan_romawi} = bulan dalam angka Romawi, {tahun} = tahun surat."]
    format_lines = lines
    lines = []
    if re.search(r"\b(nomor\s+urut\s+terakhir|nomor\s+terakhir|urutan\s+nomor)\b", s.text):
        ids = [str(r.get("id_jenis_surat")) for r in res["rows"] if str(r.get("id_jenis_surat") or "").isdigit()]
        from app.core.auth import is_admin
        # The numbering counters are not filtered by the permission layer: a user who is not an
        # administrator sees only the counter of their own unit.
        own = "" if is_admin(user) else (f" AND q.id_bagian = {int(user.id_bagian)}"
                                         if getattr(user, "id_bagian", None) is not None else " AND 1 = 0")
        year_sql = f" AND q.tahun = {s.year}" if s.year else ""
        seq = await kq._run_rows(
            "SELECT q.tahun, COALESCE(b.nama_bagian, '-') AS nama_bagian, q.last_number FROM penomoran_sequence q "
            f"LEFT JOIN bagian b ON b.id_bagian = q.id_bagian WHERE q.id_jenis_surat IN ({', '.join(ids) or '0'}){own}{year_sql} "
            "ORDER BY q.tahun DESC LIMIT 20", user=user)
        if seq["ok"] and seq["rows"]:
            lines += ["", "Nomor urut terakhir yang tercatat:"] + [
                f"- {kq._escape_md(q.get('tahun'))}, {kq._escape_md(q.get('nama_bagian'))}: **{kq._escape_md(q.get('last_number'))}**"
                for q in seq["rows"]]
        elif seq["ok"]:
            # No counter is kept: the highest number among the issued letters of this type is the last one used.
            issued = await kq._run_rows(
                "SELECT k.tahun, MAX(k.nomor_urut) AS nomor_urut_terakhir, COUNT(*) AS jumlah FROM surat_keluar k "
                f"WHERE k.id_jenis_surat IN ({', '.join(ids) or '0'})"
                + (f" AND k.tahun = {s.year}" if s.year else "") + " GROUP BY k.tahun ORDER BY k.tahun DESC LIMIT 5",
                user=user)
            if issued["ok"] and issued["rows"]:
                lines += ["", f"Nomor urut terakhir menurut surat keluar yang tercatat ({_ACCESS_NOTE}):"] + [
                    f"- Tahun {kq._escape_md(q.get('tahun'))}: **{kq._escape_md(q.get('nomor_urut_terakhir'))}** "
                    f"({kq._escape_md(q.get('jumlah'))} surat)" for q in issued["rows"]]
            else:
                lines += ["", "Belum ada nomor urut yang tercatat untuk jenis surat ini"
                          + (f" pada tahun {s.year}" if s.year else "") + f" ({_ACCESS_NOTE})."]
    if lines:
        lines = [line for line in lines if line != ""] + [""] + format_lines
    else:
        lines = format_lines
    return {"text": "\n".join(lines), "used_database": True}


async def answer_for_accounts(codes: Sequence[str], message: str, *, user=None, history=None,
                              requested_amount: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Budget figures of the given account codes, with the measures the question mentions.

    Used when a document passage names the account a question is about. The codes come from
    stored document text, so only strings that are account codes are accepted.
    """
    safe = [c for c in codes if re.fullmatch(r"5[1-9]\d{4}", c or "")]
    if user is None or not safe:
        return None
    seen = analyse(message, user=user)
    scope = Scope(text=seen.text, cased=seen.cased, domain="budget", year=seen.year)
    _analyse_budget(scope)
    scope.account_codes, scope.account_tokens, scope.unit_tokens, scope.own_unit = safe, [], [], False
    scope.tx_statuses, scope.wants_transactions, scope.wants_revisions = [], False, False
    scope.ranking, scope.premise, scope.wants_difference, scope.uncertain = None, False, False, False
    scope.account_class, scope.account_inferred, scope.visible_accounts = None, False, False
    scope.account_groups, scope.quarter_span = [], None
    scope.per_account, scope.wants_owner, scope.compare, scope.claims_excess = False, False, False, False
    if len(safe) == 1:
        scope.requested_amount = requested_amount
    if not re.search(r"\b(rpd|rencana\s+penarikan)\b", scope.text):
        # "Triwulan I" in such a question dates the document; it is not a request for the plan.
        scope.metrics = [m for m in scope.metrics if m != "rpd"]
        scope.quarters = []
    return await _answer_budget(scope, message, user, history)


# --- budget ---------------------------------------------------------------

def _budget_filters(s: Scope, user, account: str = "a", unit: str = "b") -> List[str]:
    conds: List[str] = []
    if s.account_codes:
        conds.append(f"{account}.kode_akun IN ({_in_list(s.account_codes)})")
    conds += _like_all(f"{account}.nama_akun", s.account_tokens)
    if s.account_groups:
        conds.append("(" + " OR ".join(
            "(" + " AND ".join(_like_all(f"{account}.nama_akun", group)) + ")" for group in s.account_groups) + ")")
    if s.account_class in _EXPENDITURE_CLASS:
        conds.append(f"{account}.kode_akun LIKE '{_EXPENDITURE_CLASS[s.account_class]}%'")
    conds += _like_all(f"{account}.program", s.program_tokens)
    conds += _like_all(f"{unit}.nama_bagian", s.unit_tokens)
    if s.own_unit:
        own = getattr(user, "id_bagian", None)
        conds.append(f"{account}.id_bagian = {int(own)}" if own is not None else "1 = 0")
    return conds


def _scope_words(s: Scope) -> str:
    parts: List[str] = []
    if s.account_codes:
        parts.append("akun " + ", ".join(s.account_codes))
    if s.account_class in _EXPENDITURE_CLASS:
        parts.append(f"akun belanja {s.account_class} (kode {_EXPENDITURE_CLASS[s.account_class]}xxxx)")
    if s.program_tokens:
        parts.append("program \"" + " ".join(s.program_tokens) + "\"")
    if s.account_tokens:
        parts.append("akun \"" + " ".join(s.account_tokens) + "\"")
    if s.account_groups:
        parts.append("akun " + ", ".join("\"" + " ".join(group) + "\"" for group in s.account_groups))
    if s.unit_tokens:
        parts.append("unit \"" + " ".join(s.unit_tokens) + "\"")
    if s.own_unit:
        parts.append("bagian Anda")
    if s.visible_accounts and not parts:
        parts.append("akun yang dapat Anda akses")
    return " dan ".join(parts)


# measure asked for -> (column header, key of the computed fact)
_MEASURES = {
    "pagu_awal": ("Pagu Awal", "awal"), "pagu_aktif": ("Pagu Aktif", "aktif"), "pagu_blokir": ("Pagu Blokir", "blokir"),
    "pagu_efektif": ("Pagu Efektif", "efektif"), "realisasi": ("Realisasi Terverifikasi", "real"),
    "sisa": ("Sisa Efektif", "sisa"), "serapan": ("Serapan (dari pagu aktif)", "serapan"),
}
_MEASURE_ORDER = ("pagu_awal", "pagu_aktif", "pagu_blokir", "pagu_efektif", "realisasi", "sisa", "serapan")
# the figures a measure is computed from, shown next to it
_MEASURE_CONTEXT = {"sisa": ("pagu_efektif", "realisasi", "sisa"), "serapan": ("pagu_aktif", "realisasi", "serapan")}
_MEASURE_WORDS = {"pagu_awal": "pagu awal", "pagu_aktif": "pagu aktif", "pagu_blokir": "pagu blokir",
                  "pagu_efektif": "pagu efektif", "realisasi": "realisasi terverifikasi", "sisa": "sisa anggaran efektif",
                  "serapan": "serapan"}
_QUARTER_NAMES = ("I", "II", "III", "IV")


def _measure_columns(asked: Sequence[str]) -> List[str]:
    wanted: List[str] = []
    for measure in asked:
        for column in _MEASURE_CONTEXT.get(measure, (measure,)):
            if column not in wanted:
                wanted.append(column)
    return [m for m in _MEASURE_ORDER if m in wanted]


async def _answer_budget(s: Scope, message: str, user, history) -> Optional[Dict[str, Any]]:
    kq = _kq()
    if s.tx_number:
        # One transaction named by its document number: its own fields, whatever the year.
        return await _answer_transaction_record(s, user)
    year, available_years = await kq._resolve_tahun_context(s.plain or s.text, history, user)
    if year is None:
        return None
    if s.without_realisation or s.without_transactions:
        return await _answer_without_realisation(s, year, user)
    if s.budget_fields and not s.ranking:
        fields = await _answer_budget_fields(s, year, user)
        if fields is None or not (s.metrics and not s.wants_transactions and not s.wants_revisions):
            return fields
        # Figures were asked as well: they follow the fields.
        rest = await _answer_budget(replace(s, budget_fields=[]), message, user, history)
        if rest and rest.get("text"):
            fields["text"] += "\n\n" + rest["text"]
        return fields
    if s.wants_revisions and not s.wants_transactions:
        return await _answer_revisions(s, year, user)
    if s.wants_transactions:
        return await _answer_transactions(s, year, user)
    if s.unit_ranking:
        return await _answer_unit_ranking(s, year, user)

    with_plan = "rpd" in s.metrics
    realised = "COALESCE(rv.total_realisasi, 0)"
    rank_expr, rank_word, rank_key, rank_measure = (f"{realised} * 100.0 / p.pagu_aktif", "persentase serapan",
                                                    "serapan", "serapan")
    if s.rank_quarter:
        chosen = s.quarters
        rank_expr = " + ".join(f"COALESCE(p.rpd_triwulan_{q}, 0)" for q in chosen)
        rank_word = "target RPD Triwulan " + (" s.d. ".join(_QUARTER_NAMES[q - 1] for q in (chosen[0], chosen[-1]))
                                               if len(chosen) > 1 else _QUARTER_NAMES[chosen[0] - 1])
        rank_key, rank_measure = "rpd_sel", "rpd"
    elif s.ranking and "serapan" not in s.metrics:
        if "sisa" in s.metrics:
            rank_expr, rank_word, rank_key, rank_measure = (
                f"(p.pagu_aktif - COALESCE(p.pagu_blokir, 0) - {realised})", "sisa anggaran efektif", "sisa", "sisa")
        elif "realisasi" in s.metrics:
            rank_expr, rank_word, rank_key, rank_measure = realised, "realisasi terverifikasi", "real", "realisasi"
        elif "pagu_blokir" in s.metrics:
            rank_expr, rank_word, rank_key, rank_measure = "COALESCE(p.pagu_blokir, 0)", "pagu blokir", "blokir", "pagu_blokir"
        elif "pagu_awal" in s.metrics:
            rank_expr, rank_word, rank_key, rank_measure = "p.pagu_awal", "pagu awal", "awal", "pagu_awal"
        elif "pagu_aktif" in s.metrics or "pagu_efektif" in s.metrics:
            rank_expr, rank_word, rank_key, rank_measure = "p.pagu_aktif", "pagu aktif", "aktif", "pagu_aktif"
    conds = [f"p.tahun = {year}"] + _budget_filters(s, user)
    if s.ranking and rank_key == "serapan":
        conds.append("p.pagu_aktif > 0")
    period_sql, period_words = _period(s, year)
    order = (f"ORDER BY {rank_expr} {'DESC' if s.ranking == 'max' else 'ASC'}, a.kode_akun ASC"
             if s.ranking else "ORDER BY a.kode_akun ASC")
    joins = (
        "FROM pagu_anggaran p "
        "JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
        "LEFT JOIN (SELECT id_pagu, SUM(jumlah_realisasi) AS total_realisasi FROM realisasi_anggaran "
        f"WHERE status = 'verified' AND tahun = {year}{period_sql} GROUP BY id_pagu) rv ON rv.id_pagu = p.id_pagu "
        f"WHERE {' AND '.join(conds)}")
    fetched = await _fetch(
        f"SELECT {year} AS tahun_anggaran, a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, '-') AS nama_bagian, "
        "p.pagu_awal, p.pagu_aktif, COALESCE(p.pagu_blokir, 0) AS pagu_blokir, "
        "(p.pagu_aktif - COALESCE(p.pagu_blokir, 0)) AS pagu_efektif, "
        f"{realised} AS realisasi_terverifikasi"
        + (", COALESCE(p.rpd_triwulan_1, 0) AS rpd_tw1, COALESCE(p.rpd_triwulan_2, 0) AS rpd_tw2, "
           "COALESCE(p.rpd_triwulan_3, 0) AS rpd_tw3, COALESCE(p.rpd_triwulan_4, 0) AS rpd_tw4"
           if with_plan else "")
        + f" {joins} {order}", user, limit=_SHOW_ACCOUNTS)
    if fetched is None:
        return None
    rows, more = fetched
    label = f"Tahun Anggaran {year}" + (f", {period_words}" if period_words else "")
    if not rows:
        if s.account_inferred and not s.account_codes:
            return None  # the account name was a guess from the wording: the reading may be wrong
        return await _budget_not_found(s, year, label, user, available_years)

    num, rp = kq._parse_number, kq._fmt_rupiah
    facts = []
    for r in rows:
        aktif, blokir, real = num(r.get("pagu_aktif")), num(r.get("pagu_blokir")), num(r.get("realisasi_terverifikasi"))
        efektif = aktif - blokir
        facts.append({
            "kode": r.get("kode_akun"), "nama": r.get("nama_akun"), "bagian": r.get("nama_bagian"),
            "awal": num(r.get("pagu_awal")), "aktif": aktif, "blokir": blokir, "efektif": efektif, "real": real,
            "sisa": efektif - real,
            "serapan": (real * 100 / aktif) if aktif > 0 else Decimal("0"),
            "rpd": [num(r.get(f"rpd_tw{i}")) for i in range(1, 5)] if with_plan else [],
        })
        if with_plan:
            facts[-1]["rpd_sel"] = sum((facts[-1]["rpd"][q - 1] for q in (s.quarters or [1, 2, 3, 4])), Decimal("0"))

    def pct(numerator: Decimal, denominator: Decimal) -> str:
        return kq._fmt_percent(numerator, denominator)

    def describe(f: Dict[str, Any]) -> str:
        return f"{f['kode']} ({f['nama']})"

    def cell(f: Dict[str, Any], measure: str) -> str:
        return pct(f["real"], f["aktif"]) if measure == "serapan" else rp(f[_MEASURES[measure][1]])

    def table(shown: Sequence[Dict[str, Any]], columns: Sequence[str], quarters: Sequence[int] = ()) -> List[str]:
        head = ["Kode Akun", "Nama Akun", "Bagian"] + [_MEASURES[c][0] for c in columns] \
            + [f"RPD Triwulan {_QUARTER_NAMES[q - 1]}" for q in quarters]
        out = ["| " + " | ".join(head) + " |",
               "| --- | --- | --- | " + " | ".join("---:" for _ in range(len(head) - 3)) + " |" if len(head) > 3
               else "| --- | --- | --- |"]
        for f in shown:
            cells = [kq._escape_md(f["kode"]), kq._escape_md(f["nama"]), kq._escape_md(f["bagian"])]
            cells += [cell(f, c) for c in columns] + [rp(f["rpd"][q - 1]) for q in quarters]
            out.append("| " + " | ".join(cells) + " |")
        return out

    asked = [m for m in _MEASURE_ORDER if m in s.metrics]
    quarters = (s.quarters or [1, 2, 3, 4]) if with_plan else []
    lines: List[str] = []

    if s.wants_owner and not s.ranking:
        for f in facts[:5]:
            lines.append(f"Akun **{describe(f)}** dikelola oleh **{kq._escape_md(f['bagian'])}** ({label}).")
        return {"text": "\n".join(lines), "used_database": True}

    if s.compare and len(facts) == 2 and not s.ranking:
        by_code = {f["kode"]: f for f in facts}
        first = by_code.get(s.account_codes[0], facts[0])
        second = facts[1] if first is facts[0] else facts[0]
        measures = [m for m in ("sisa", "realisasi", "serapan", "pagu_aktif", "pagu_awal", "pagu_blokir", "pagu_efektif")
                    if m in s.metrics][:2] or ["sisa"]
        for measure in measures:
            key = _MEASURES[measure][1]
            a, b = first[key], second[key]
            word = "lebih besar daripada" if a > b else "lebih kecil daripada" if a < b else "sama dengan"
            shown_a, shown_b = cell(first, measure), cell(second, measure)
            gap = "" if a == b else (f"; selisihnya {abs(a - b):.2f}".replace(".", ",") + " poin persentase"
                                     if measure == "serapan" else f"; selisihnya {rp(abs(a - b))}")
            lines.append(f"{_MEASURE_WORDS[measure].capitalize()} akun **{describe(first)}** ({shown_a}) **{word}** "
                         f"{_MEASURE_WORDS[measure]} akun **{describe(second)}** ({shown_b}){gap} ({label}).")
        lines += [""] + table([first, second], _measure_columns(measures))
        return {"text": "\n".join(lines), "used_database": True}

    if s.ranking:
        which = "tertinggi" if s.ranking == "max" else "terendah"
        best = [f for f in facts if f[rank_key] == facts[0][rank_key]]

        def shown(f: Dict[str, Any]) -> str:
            owner = f", dikelola **{kq._escape_md(f['bagian'])}**"
            if rank_key == "serapan":
                return (f"**{describe(f)}**{owner}: realisasi terverifikasi {rp(f['real'])} dari pagu aktif {rp(f['aktif'])}, "
                        f"yaitu **{pct(f['real'], f['aktif'])}** dari pagu aktif ({pct(f['real'], f['efektif'])} dari pagu efektif)")
            return f"**{describe(f)}**{owner}: **{rp(f[rank_key])}**"

        narrowed = _scope_words(s)
        among = (f"pada {label}, di antara {'seluruh' if more else len(facts)} akun "
                 + (f"untuk {narrowed}" if narrowed else "yang dapat Anda akses") + ",")
        if len(best) == 1:
            lines += [f"Akun dengan {rank_word} {which} {among} adalah {shown(best[0])}.", ""]
        else:
            lines += [f"Terdapat {len(best)} akun dengan {rank_word} {which} yang sama {among} yaitu:", ""]
            lines += [f"- {shown(f)}" for f in best] + [""]
        # "urutkan": the whole order was asked for, not only the top.
        shown_count = len(facts) if re.search(r"\b(urut\w*|peringkat\w*|ranking\w*|semua\s+akun)\b", s.text) \
            else max(3, len(best))
        if rank_key == "rpd_sel":
            lines += table(facts[:shown_count], [], s.quarters)
        else:
            lines += table(facts[:shown_count], _measure_columns([rank_measure]))
        return {"text": "\n".join(lines), "used_database": True}

    if len(facts) == 1:
        f = facts[0]
        only_plan = with_plan and not asked
        wanted = asked or ([] if only_plan else ["pagu_aktif", "pagu_blokir", "realisasi", "sisa"])
        if s.claims_excess:
            exceeded = f["real"] > f["aktif"]
            verdict = ("melebihi pagu aktif" if exceeded else "**tidak melebihi** pagu aktif (masih di bawah pagu)")
            lines += [
                f"Berdasarkan data {label}, realisasi terverifikasi akun **{describe(f)}** adalah "
                f"**{rp(f['real'])}** ({pct(f['real'], f['aktif'])} dari pagu aktif **{rp(f['aktif'])}**), sehingga {verdict}. "
                f"Sisa anggaran efektif akun ini {rp(f['sisa'])}.",
                "",
                ("Sistem tidak mencatat alasan di balik angka realisasi; data di atas adalah posisi saat ini."
                 if exceeded else
                 "Pernyataan dalam pertanyaan tidak sesuai dengan data, sehingga tidak ada penyebab yang dapat dijelaskan."),
                "",
            ]
            wanted = ["pagu_aktif", "realisasi"]
        elif s.premise and "pagu_blokir" in s.metrics and f["blokir"] == 0:
            lines += [
                f"Berdasarkan data {label}, akun **{describe(f)}** **tidak memiliki pagu blokir** (pagu blokir "
                f"{rp(f['blokir'])}). Pernyataan dalam pertanyaan tidak sesuai dengan data, sehingga tidak ada penyebab "
                "yang dapat dijelaskan.",
                "",
            ]
            wanted = ["pagu_aktif", "pagu_blokir"]
        else:
            lines += [f"**Akun {describe(f)}**, {label} (bagian: {f['bagian']}):", ""]
            if s.premise:
                wanted = ["pagu_aktif", "pagu_blokir", "realisasi", "sisa", "serapan"]
        parts = {
            "pagu_awal": f"- **Pagu awal:** {rp(f['awal'])}",
            "pagu_aktif": f"- **Pagu aktif:** {rp(f['aktif'])}",
            "pagu_blokir": f"- **Pagu blokir:** {rp(f['blokir'])}",
            "pagu_efektif": f"- **Pagu efektif:** {rp(f['efektif'])}",
            # Next to the plan of one quarter the figure must not read as that quarter's realisation.
            "realisasi": (f"- **Realisasi terverifikasi:** {rp(f['real'])}"
                          + (" (seluruh tahun anggaran, bukan hanya triwulan tersebut)" if s.quarters else "")),
            "sisa": f"- **Sisa anggaran efektif:** {rp(f['sisa'])} (pagu aktif dikurangi blokir dan realisasi terverifikasi)",
            "serapan": (f"- **Serapan:** {pct(f['real'], f['aktif'])} dari pagu aktif "
                        f"({pct(f['real'], f['efektif'])} dari pagu efektif)"),
        }
        for key in _MEASURE_ORDER:
            if key in wanted or (key == "pagu_efektif" and "sisa" in wanted):
                lines.append(parts[key])
        if s.requested_amount is not None and "sisa" in wanted:
            relation = "melebihi" if s.requested_amount > f["sisa"] else "tidak melebihi"
            lines.append(f"Nilai permohonan {rp(s.requested_amount)} {relation} sisa anggaran {rp(f['sisa'])}.")
        if s.wants_difference and "pagu_awal" in s.metrics and "pagu_aktif" in s.metrics:
            change = f["aktif"] - f["awal"]
            word = "naik" if change > 0 else "turun" if change < 0 else "tidak berubah"
            lines.append(f"- **Selisih pagu aktif terhadap pagu awal:** {rp(abs(change))} ({word})")
        if f["rpd"]:
            for index, value in enumerate(f["rpd"], start=1):
                if not s.quarters or index in s.quarters:
                    lines.append(f"- **Target RPD Triwulan {_QUARTER_NAMES[index - 1]}:** {rp(value)}")
        if s.premise and not s.claims_excess and not ("pagu_blokir" in s.metrics and f["blokir"] == 0):
            lines += ["", "Sistem tidak mencatat alasan di balik angka tersebut; data di atas adalah posisi saat ini."]
        return {"text": "\n".join(lines), "used_database": True, "account_unit": f["bagian"]}

    # Several accounts: the count and the totals come from the database, the table shows the
    # measures that were asked for.
    count = len(facts)
    totals = {key: sum((f[key] for f in facts), Decimal("0")) for key in ("awal", "aktif", "blokir", "efektif", "real", "sisa")}
    plan_totals = [sum((f["rpd"][q - 1] for f in facts), Decimal("0")) for q in (1, 2, 3, 4)] if with_plan else []
    if more:
        agg = await _count(joins, user, extra=(
            ", COALESCE(SUM(p.pagu_awal), 0) AS total_awal, COALESCE(SUM(p.pagu_aktif), 0) AS total_aktif, "
            "COALESCE(SUM(COALESCE(p.pagu_blokir, 0)), 0) AS total_blokir, "
            f"COALESCE(SUM({realised}), 0) AS total_realisasi"
            + (", COALESCE(SUM(COALESCE(p.rpd_triwulan_1, 0)), 0) AS total_tw1, "
               "COALESCE(SUM(COALESCE(p.rpd_triwulan_2, 0)), 0) AS total_tw2, "
               "COALESCE(SUM(COALESCE(p.rpd_triwulan_3, 0)), 0) AS total_tw3, "
               "COALESCE(SUM(COALESCE(p.rpd_triwulan_4, 0)), 0) AS total_tw4" if with_plan else "")))
        if agg is None:
            return None
        count = int(num(agg.get("jumlah")))
        totals["awal"], totals["aktif"] = num(agg.get("total_awal")), num(agg.get("total_aktif"))
        totals["blokir"], totals["real"] = num(agg.get("total_blokir")), num(agg.get("total_realisasi"))
        totals["efektif"] = totals["aktif"] - totals["blokir"]
        totals["sisa"] = totals["efektif"] - totals["real"]
        if with_plan:
            plan_totals = [num(agg.get(f"total_tw{q}")) for q in (1, 2, 3, 4)]
    scope_words = _scope_words(s) or "seluruh akun"
    only_plan = with_plan and not asked
    names_only = not s.metrics and not re.search(r"\b(anggaran|ringkasan|rincian|detail|rekap)\b", s.text)
    if only_plan:
        columns: List[str] = []
        shown_totals = "; ".join(f"Triwulan {_QUARTER_NAMES[q - 1]} **{rp(plan_totals[q - 1])}**" for q in quarters)
        lines += [f"Target RPD per akun pada {label} untuk {scope_words} (**{count} akun**). Total: {shown_totals}.", ""]
    elif names_only:
        columns = ["pagu_aktif"]
        listed = ", ".join(f"**{describe(f)}**" for f in facts[:8]) if count <= 8 else ""
        lines += [f"Terdapat **{count} akun** untuk {scope_words} pada {label}" + (f": {listed}." if listed else "."), ""]
    else:
        columns = _measure_columns(asked) if 1 <= len(asked) <= 3 else list(_MEASURE_ORDER[:3]) + ["realisasi", "sisa", "serapan"]
        total_of = {"pagu_awal": "awal", "pagu_aktif": "aktif", "pagu_blokir": "blokir", "pagu_efektif": "efektif",
                    "realisasi": "real", "sisa": "sisa"}
        stated = [m for m in (asked if 1 <= len(asked) <= 3 else ["pagu_aktif", "realisasi", "sisa"]) if m in total_of]
        if "serapan" in asked and "realisasi" not in stated:
            stated += [m for m in ("pagu_aktif", "realisasi") if m not in stated]
        shown_totals = ", ".join(f"total {_MEASURE_WORDS[m]} **{rp(totals[total_of[m]])}**" for m in stated)
        if "serapan" in asked:
            shown_totals += f", serapan **{pct(totals['real'], totals['aktif'])}** dari pagu aktif"
        lines += [f"Terdapat **{count} akun** untuk {scope_words} pada {label}: {shown_totals}.", ""]
    lines += table(facts, columns, quarters)
    if more:
        lines += ["", f"*Tabel menampilkan {len(facts)} akun pertama; jumlah dan total di atas mencakup semuanya.*"]
    return {"text": "\n".join(lines), "used_database": True}


async def _budget_not_found(s: Scope, year: int, label: str, user, available_years) -> Dict[str, Any]:
    kq = _kq()
    what = _scope_words(s) or "kriteria tersebut"
    if s.account_codes:
        existing = await kq._run_rows(
            f"SELECT a.kode_akun, a.nama_akun FROM akun_anggaran a WHERE a.kode_akun IN ({_in_list(s.account_codes)}) LIMIT 10",
            user=user)
        if existing["ok"] and len(existing["rows"]) == len(s.account_codes):
            if available_years is None:
                available_years = await kq._fetch_available_years(user)
            return {"text": (f"Belum ada data pagu maupun realisasi untuk {what} pada **{label}** ({_ACCESS_NOTE})."
                             + kq._format_available_years_note(available_years)), "used_database": True}
    lines = [f"Tidak ditemukan data anggaran untuk {what} pada **{label}** ({_ACCESS_NOTE})."]
    listing = await _fetch(
        "SELECT a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, '-') AS nama_bagian FROM akun_anggaran a "
        "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian ORDER BY a.kode_akun ASC", user, limit=_SHOW_ACCOUNTS)
    if listing and listing[0]:
        known, more = listing
        lines += ["", "Akun anggaran yang tercatat dan dapat diakses" + (" (sebagian)" if more else "") + ":", ""]
        lines += [f"- {kq._escape_md(r.get('kode_akun'))}: {kq._escape_md(r.get('nama_akun'))} ({kq._escape_md(r.get('nama_bagian'))})"
                  for r in known]
    else:
        lines += ["", "Tidak ada akun anggaran yang dapat diakses oleh akun Anda."]
    return {"text": "\n".join(lines), "used_database": True}


async def _answer_unit_ranking(s: Scope, year: int, user) -> Optional[Dict[str, Any]]:
    """Which unit has the highest or lowest figure: totals per unit, computed in the database."""
    kq = _kq()
    measure, word = "COALESCE(SUM(COALESCE(rv.total_realisasi, 0)), 0)", "realisasi terverifikasi"
    if "sisa" in s.metrics:
        measure = "COALESCE(SUM(p.pagu_aktif - COALESCE(p.pagu_blokir, 0) - COALESCE(rv.total_realisasi, 0)), 0)"
        word = "sisa anggaran efektif"
    elif "realisasi" not in s.metrics and "serapan" not in s.metrics and (
            "pagu_aktif" in s.metrics or "pagu_efektif" in s.metrics):
        measure, word = "COALESCE(SUM(p.pagu_aktif), 0)", "pagu aktif"
    elif "serapan" in s.metrics:
        return None  # a percentage per unit is not computed here
    fetched = await _fetch(
        f"SELECT {year} AS tahun_anggaran, COALESCE(b.nama_bagian, '-') AS nama_bagian, COUNT(p.id_pagu) AS jumlah_akun, "
        f"{measure} AS nilai FROM pagu_anggaran p JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
        "LEFT JOIN (SELECT id_pagu, SUM(jumlah_realisasi) AS total_realisasi FROM realisasi_anggaran "
        f"WHERE status = 'verified' AND tahun = {year} GROUP BY id_pagu) rv ON rv.id_pagu = p.id_pagu "
        f"WHERE p.tahun = {year} GROUP BY b.id_bagian, b.nama_bagian "
        f"ORDER BY nilai {'DESC' if s.ranking == 'max' else 'ASC'}, nama_bagian ASC", user)
    if fetched is None:
        return None
    rows, _more = fetched
    if not rows:
        return {"text": f"Belum ada data anggaran pada **Tahun Anggaran {year}** ({_ACCESS_NOTE}).", "used_database": True}
    which = "tertinggi" if s.ranking == "max" else "terendah"
    top = kq._parse_number(rows[0].get("nilai"))
    if len(rows) == 1:
        # Under this user's access only one unit is visible: nothing can be ranked.
        lines = [f"Data anggaran yang dapat diakses akun Anda pada Tahun Anggaran {year} hanya mencakup satu bagian, "
                 f"**{kq._escape_md(rows[0].get('nama_bagian'))}** ({word} **{kq._fmt_rupiah(top)}**), sehingga "
                 "perbandingan antarbagian tidak dapat dilakukan dari akun ini."]
        return {"text": "\n".join(lines), "used_database": True}
    best = [r for r in rows if kq._parse_number(r.get("nilai")) == top]
    names = " dan ".join(f"**{kq._escape_md(r.get('nama_bagian'))}**" for r in best)
    lines = [f"Bagian dengan {word} {which} pada Tahun Anggaran {year}, di antara {len(rows)} bagian yang datanya dapat "
             f"Anda akses, adalah {names}: **{kq._fmt_rupiah(top)}**.", "",
             f"| Bagian | Jumlah Akun | {word.capitalize()} |", "| --- | ---: | ---: |"]
    lines += [f"| {kq._escape_md(r.get('nama_bagian'))} | {kq._escape_md(r.get('jumlah_akun'))} | "
              f"{kq._fmt_rupiah(kq._parse_number(r.get('nilai')))} |" for r in rows]
    return {"text": "\n".join(lines), "used_database": True}


async def _answer_transactions(s: Scope, year: int, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    statuses = list(s.tx_statuses)
    assumed = False
    if not statuses and not s.all_statuses and not re.search(r"\btransaksi\b", s.text) \
            and not (s.tx_mechanisms or s.tx_pay_docs or s.tx_person):
        # "realisasi bulan April" without a status means realised spending: verified transactions.
        statuses, assumed = ["verified"], True
    date_range, date_label = s.date_range, s.date_label
    if s.month_only and date_range:
        # A month named without a year belongs to the fiscal year the answer is about.
        date_range, date_label = _month_range(s.month_only, year), f"{_MONTH_NAMES[s.month_only]} {year}"
    if s.quarter_span and not date_range:
        first, last = s.quarter_span
        date_range = (f"{year}-{(first - 1) * 3 + 1:02d}-01", _month_range(last * 3, year)[1])
        date_label = "Triwulan " + (_QUARTER_NAMES[first - 1] if first == last
                                    else f"{_QUARTER_NAMES[first - 1]} s.d. {_QUARTER_NAMES[last - 1]}")
    conds = [f"r.tahun = {year}"] + _budget_filters(s, user)
    if statuses:
        conds.append(f"r.status IN ({_in_list(statuses)})")
    if date_range:
        conds.append(f"r.tanggal_transaksi >= '{date_range[0]}' AND r.tanggal_transaksi <= '{date_range[1]}'")
    extra_words: List[str] = []
    if s.tx_mechanisms:
        if s.tx_mechanisms_negated:
            conds.append(f"(r.mekanisme_bayar IS NULL OR UPPER(r.mekanisme_bayar) NOT IN ({_in_list(s.tx_mechanisms)}))")
            extra_words.append("dengan mekanisme bayar selain " + " dan ".join(s.tx_mechanisms))
        else:
            conds.append(f"UPPER(r.mekanisme_bayar) IN ({_in_list(s.tx_mechanisms)})")
            extra_words.append("dengan mekanisme bayar " + " atau ".join(s.tx_mechanisms))
    if s.tx_pay_docs:
        docs = _in_list([d.lower() for d in s.tx_pay_docs])
        if s.tx_pay_docs_negated:
            conds.append(f"(r.jenis_dokumen_bayar IS NULL OR LOWER(r.jenis_dokumen_bayar) NOT IN ({docs}))")
            extra_words.append("dengan dokumen bayar selain " + " dan ".join(s.tx_pay_docs))
        else:
            conds.append(f"LOWER(r.jenis_dokumen_bayar) IN ({docs})")
            extra_words.append("dengan dokumen bayar " + " atau ".join(s.tx_pay_docs))
    if s.tx_person:
        role, names = s.tx_person
        known = await _count("FROM pegawai pg WHERE " + " AND ".join(_like_all("pg.nama", names)), user)
        if known is None or int(kq._parse_number(known.get("jumlah"))) == 0:
            return None  # the words are not the name of anyone on record: the reading may be wrong
        column = "r.id_verifier" if role == "verifier" else "r.id_pegawai"
        conds.append(f"{column} IN (SELECT pg.id_pegawai FROM pegawai pg WHERE "
                     + " AND ".join(_like_all("pg.nama", names)) + ")")
        extra_words.append(("diverifikasi oleh " if role == "verifier" else "diinput oleh ")
                           + " ".join(n.capitalize() for n in names))
    where = " AND ".join(conds)
    joins = ("FROM realisasi_anggaran r JOIN akun_anggaran a ON a.id_akun_anggaran = r.id_akun_anggaran "
             f"LEFT JOIN bagian b ON b.id_bagian = a.id_bagian WHERE {where}")
    show_payment = bool(s.tx_mechanisms or s.tx_pay_docs or re.search(r"\b(mekanisme|dokumen\s+bayar)\b", s.text))
    totals = await kq._run_rows(
        f"SELECT {year} AS tahun_anggaran, r.status, COUNT(*) AS jumlah_transaksi, "
        f"COALESCE(SUM(r.jumlah_realisasi), 0) AS total_nilai {joins} GROUP BY r.status ORDER BY r.status ASC LIMIT 10",
        user=user)
    if not totals["ok"]:
        return None
    scope_words = _scope_words(s)
    label = f"Tahun Anggaran {year}" + (f", {date_label}" if date_label else "")
    described = " ".join(part for part in (
        ("berstatus " + ", ".join(_TX_LABEL[st] for st in statuses)) if statuses else "(semua status)",
        f"untuk {scope_words}" if scope_words else "", " ".join(extra_words)) if part)
    if not totals["rows"]:
        if s.account_inferred and not s.account_codes:
            return None
        return {"text": f"Tidak ditemukan transaksi realisasi anggaran {described} pada **{label}** ({_ACCESS_NOTE}).",
                "used_database": True}
    count = sum(int(kq._parse_number(r.get("jumlah_transaksi"))) for r in totals["rows"])
    total = sum((kq._parse_number(r.get("total_nilai")) for r in totals["rows"]), Decimal("0"))
    order = (f"r.jumlah_realisasi {'DESC' if s.ranking == 'max' else 'ASC'}, r.id_realisasi ASC" if s.ranking
             else "r.tanggal_transaksi DESC, r.id_realisasi DESC")
    fetched = await _fetch(
        "SELECT r.nomor_dokumen, r.tanggal_transaksi, a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, '-') AS nama_bagian, "
        "r.uraian_kegiatan, r.jumlah_realisasi, r.status, COALESCE(r.mekanisme_bayar, '-') AS mekanisme_bayar, "
        f"COALESCE(r.jenis_dokumen_bayar, '-') AS jenis_dokumen_bayar {joins} ORDER BY {order}", user)
    if fetched is None:
        return None
    rows, _more = fetched
    lines: List[str] = []
    if s.ranking and rows:
        first = rows[0]
        top_value = kq._parse_number(first.get("jumlah_realisasi"))
        tied = [r for r in rows if kq._parse_number(r.get("jumlah_realisasi")) == top_value]
        lines += [f"Transaksi dengan nilai {'terbesar' if s.ranking == 'max' else 'terkecil'} di antara {count} transaksi "
                  f"realisasi anggaran {described} pada {label} ({_ACCESS_NOTE}): "
                  f"**{kq._escape_md(first.get('nomor_dokumen'))}** (akun {kq._escape_md(first.get('kode_akun'))} "
                  f"{kq._escape_md(first.get('nama_akun'))}), **{kq._fmt_rupiah(top_value)}**."
                  + (f" Terdapat {len(tied)} transaksi dengan nilai yang sama." if len(tied) > 1 else "")]
        rows = rows[:max(3, len(tied))]
    else:
        lines += [
            f"Terdapat **{count} transaksi** realisasi anggaran {described} pada {label}, dengan total nilai "
            f"**{kq._fmt_rupiah(total)}**."
            + (" Tanpa status yang disebut, yang dihitung adalah realisasi yang sudah terverifikasi." if assumed else "")
            + (" Yang dihitung adalah transaksi yang sudah diajukan dan menunggu verifikasi; transaksi berstatus Draft "
               "belum diajukan dan tidak termasuk." if s.pending_wording and statuses == ["submitted"] else ""),
        ]
        if len(totals["rows"]) > 1:
            lines += [""] + [
                f"- {_TX_LABEL.get((r.get('status') or '').lower(), r.get('status'))}: {r.get('jumlah_transaksi')} transaksi, "
                f"{kq._fmt_rupiah(kq._parse_number(r.get('total_nilai')))}" for r in totals["rows"]]
    if not s.ranking and count <= 8 and rows and (s.tx_mechanisms or s.tx_pay_docs or s.tx_person or s.tx_excluded):
        # A short filtered list is named in the answer itself, not only in the table.
        lines += ["", "Nomor dokumennya: " + ", ".join(
            f"**{kq._escape_md(r.get('nomor_dokumen'))}** ({kq._fmt_rupiah(kq._parse_number(r.get('jumlah_realisasi')))})"
            for r in rows) + "."]
    lines += ["", "| No. Dokumen | Tanggal | Akun | Bagian | Uraian | Jumlah | Status |"
              + (" Mekanisme | Dokumen Bayar |" if show_payment else ""),
              "| --- | --- | --- | --- | --- | ---: | --- |" + (" --- | --- |" if show_payment else "")]
    for r in rows:
        status = (r.get("status") or "").lower()
        lines.append(
            f"| {kq._escape_md(r.get('nomor_dokumen'))} | {kq._escape_md(r.get('tanggal_transaksi'))} | "
            f"{kq._escape_md(r.get('kode_akun'))} {kq._escape_md(r.get('nama_akun'))} | {kq._escape_md(r.get('nama_bagian'))} | "
            f"{kq._escape_md(r.get('uraian_kegiatan'))[:70]} | {kq._fmt_rupiah(kq._parse_number(r.get('jumlah_realisasi')))} | "
            f"{_TX_LABEL.get(status, status)} |"
            + (f" {kq._escape_md(r.get('mekanisme_bayar'))} | {kq._escape_md(r.get('jenis_dokumen_bayar'))} |"
               if show_payment else ""))
    if count > len(rows) and not s.ranking:
        lines += ["", f"*Tabel menampilkan {len(rows)} dari {count} transaksi; jumlah dan total di atas mencakup semuanya.*"]
    return {"text": "\n".join(lines), "used_database": True}


async def _answer_revisions(s: Scope, year: int, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    conds = [f"p.tahun = {year}"] + _budget_filters(s, user)
    joins = ("FROM revisi_anggaran v JOIN pagu_anggaran p ON p.id_pagu = v.id_pagu "
             "JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
             f"LEFT JOIN bagian b ON b.id_bagian = a.id_bagian WHERE {' AND '.join(conds)}")
    fetched = await _fetch(
        "SELECT v.nomor_revisi, v.jenis_revisi, v.tanggal_revisi, a.kode_akun, a.nama_akun, "
        "COALESCE(b.nama_bagian, '-') AS nama_bagian, v.pagu_sebelum, v.pagu_sesudah, v.alasan_revisi "
        f"{joins} ORDER BY v.tanggal_revisi DESC, a.kode_akun ASC", user)
    if fetched is None:
        return None
    rows, more = fetched
    what = _scope_words(s) or "seluruh akun"
    yes_no = bool(re.search(r"^\s*(?:apakah|apa|adakah)\b|\bpernah\b", s.text)) and not re.search(
        r"\b(boleh|bisa|dapat|harus|wajib|perlu)\b", s.text)
    if not rows:
        if s.account_inferred and not s.account_codes:
            return None
        return {"text": ("Tidak. " if yes_no else "")
                + f"Tidak ditemukan revisi anggaran untuk {what} pada **Tahun Anggaran {year}** ({_ACCESS_NOTE}).",
                "used_database": True}
    count = len(rows)
    if more:
        agg = await _count(joins, user)
        if agg is None:
            return None
        count = int(kq._parse_number(agg.get("jumlah")))
    lines = [("Ya. " if yes_no else "")
             + f"Terdapat **{count} revisi anggaran** untuk {what} pada Tahun Anggaran {year}.", ""]
    for r in rows[:5]:
        before, after = kq._parse_number(r.get("pagu_sebelum")), kq._parse_number(r.get("pagu_sesudah"))
        word = "naik" if after > before else "turun" if after < before else "tidak berubah"
        lines.append(
            f"- Pagu akun **{kq._escape_md(r.get('kode_akun'))} ({kq._escape_md(r.get('nama_akun'))})** **{word}** "
            f"{kq._fmt_rupiah(abs(after - before))}: dari {kq._fmt_rupiah(before)} menjadi {kq._fmt_rupiah(after)} "
            f"(revisi {kq._escape_md(r.get('nomor_revisi'))}, {kq._escape_md(r.get('tanggal_revisi'))}).")
    lines += ["", "| Nomor Revisi | Jenis | Tanggal | Akun | Pagu Sebelum | Pagu Sesudah | Selisih | Alasan |",
              "| --- | --- | --- | --- | ---: | ---: | ---: | --- |"]
    for r in rows:
        before, after = kq._parse_number(r.get("pagu_sebelum")), kq._parse_number(r.get("pagu_sesudah"))
        lines.append(
            f"| {kq._escape_md(r.get('nomor_revisi'))} | {kq._escape_md(r.get('jenis_revisi'))} | "
            f"{kq._escape_md(r.get('tanggal_revisi'))} | {kq._escape_md(r.get('kode_akun'))} {kq._escape_md(r.get('nama_akun'))} | "
            f"{kq._fmt_rupiah(before)} | {kq._fmt_rupiah(after)} | {kq._fmt_rupiah(after - before)} | "
            f"{kq._escape_md(r.get('alasan_revisi'))[:80]} |")
    if count > len(rows):
        lines += ["", f"*Tabel menampilkan {len(rows)} dari {count} revisi.*"]
    return {"text": "\n".join(lines), "used_database": True}


# --- one transaction, fields of the ceiling, accounts without realisation ----

_TX_RECORD_FROM = (
    "FROM realisasi_anggaran r JOIN akun_anggaran a ON a.id_akun_anggaran = r.id_akun_anggaran "
    "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian LEFT JOIN pegawai pi ON pi.id_pegawai = r.id_pegawai "
    "LEFT JOIN pegawai pv ON pv.id_pegawai = r.id_verifier")
# field key -> (column alias in the query, label, words that ask for it)
_TX_RECORD_FIELDS = (
    ("diverifikasi_oleh", "diverifikasi oleh",
     r"\b(verifikator\w*|siapa\b[^?]{0,40}\b(?:mem)?verifikasi\w*|diverifikasi\s+oleh|yang\s+(?:mem)?verifikasi\w*|"
     r"disahkan\s+oleh)\b"),
    ("verified_at", "waktu verifikasi",
     r"\b(kapan\b[^?]{0,50}\b(?:di)?verifikasi\w*|tanggal\s+(?:di)?verifikasi\w*|waktu\s+verifikasi|"
     r"diverifikasi\s+(?:pada|tanggal|kapan)|verifikasi(?:nya)?\s+(?:kapan|tanggal|tgl))\b"),
    ("diinput_oleh", "diinput oleh",
     r"\b(siapa\b[^?]{0,40}\b(?:meng)?input\w*|diinput\s+oleh|penginput|yang\s+(?:meng)?input\w*|"
     r"siapa\b[^?]{0,30}\b(?:mengajukan|membuat|mencatat))\b"),
    ("mekanisme_bayar", "mekanisme bayar", r"\b(mekanisme\w*|cara\s+(?:pem)?bayar\w*|metode\s+(?:pem)?bayar\w*)\b"),
    ("jenis_dokumen_bayar", "jenis dokumen bayar", r"\b(jenis\s+dokumen|dokumen\s+(?:bayar|pembayaran)\w*)\b"),
    ("nomor_sp2d", "nomor SP2D", r"\b(?:nomor|no)\s+sp2d\b"),
    ("penerima_pembayaran", "penerima pembayaran",
     r"\b(penerima(?:\s+pembayaran)?|dibayarkan\s+(?:kepada|ke)|dibayar\s+(?:kepada|ke))\b"),
    ("potongan_pajak", "potongan pajak", r"\b(potongan(?:\s+pajak)?|pajak(?:nya)?|pph|ppn)\b"),
    ("catatan_verifikasi", "catatan verifikasi",
     r"\b(catatan(?:\s+verifikasi)?|alasan\s+(?:di)?tolak\w*|kenapa\b[^?]{0,30}\bditolak|alasan\s+penolakan|"
     r"alasan\s+dikembalikan)\b"),
    ("periode", "periode", r"\bperiode\b"),
    ("tanggal_transaksi", "tanggal transaksi", r"\b(tanggal\s+transaksi|tgl\s+transaksi)\b"),
    ("jumlah_realisasi", "nilai", r"\b(berapa\s+(?:nilai|jumlah|nominal|rupiah)|nilai(?:nya)?|nominal(?:nya)?)\b"),
    ("status", "status", r"\bstatus\w*\b"),
    ("akun", "akun", r"\b(akun\s+(?:apa|mana)|akun(?:nya)?\s*\?|dibebankan|mata\s+anggaran)\b"),
    ("uraian_kegiatan", "uraian", r"\b(uraian\w*|untuk\s+apa|keperluan\w*)\b"),
)


def _filled(value: Any) -> str:
    """A stored value as shown in a sentence; an empty one is said to be not recorded."""
    text = " ".join(str(value if value is not None else "").split())
    return "tidak tercatat" if text in {"", "-", "None", "null"} else text


def _fmt_moment(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text in {"-", "None"}:
        return "-"
    return text[:16] if len(text) > 10 else text


async def _answer_transaction_record(s: Scope, user) -> Optional[Dict[str, Any]]:
    """One realisation transaction named by its document number, with the fields asked for."""
    kq = _kq()
    number = s.tx_number or ""
    picked = await _exact_or_partial("r.nomor_dokumen", number, _TX_RECORD_FROM, [], user)
    if picked is None:
        return None
    fetched = await _fetch(
        "SELECT r.nomor_dokumen, r.tahun, r.tanggal_transaksi, a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, '-') AS nama_bagian, "
        "r.uraian_kegiatan, r.jumlah_realisasi, r.status, COALESCE(r.mekanisme_bayar, '-') AS mekanisme_bayar, "
        "COALESCE(r.jenis_dokumen_bayar, '-') AS jenis_dokumen_bayar, COALESCE(r.nomor_sp2d, '-') AS nomor_sp2d, "
        "COALESCE(r.penerima_pembayaran, '-') AS penerima_pembayaran, COALESCE(r.potongan_pajak, 0) AS potongan_pajak, "
        "COALESCE(r.periode, '-') AS periode, COALESCE(r.catatan_verifikasi, '-') AS catatan_verifikasi, r.verified_at, "
        "COALESCE(pi.nama, '-') AS diinput_oleh, COALESCE(pv.nama, '-') AS diverifikasi_oleh "
        f"{_TX_RECORD_FROM} WHERE {picked[0]} ORDER BY r.tanggal_transaksi DESC", user, limit=5)
    if fetched is None:
        return None
    rows, _more = fetched
    if not rows:
        return {"text": f"Tidak ditemukan transaksi realisasi dengan nomor dokumen {number} ({_ACCESS_NOTE}).",
                "used_database": True}
    if not picked[1]:
        lines = [f"Tidak ditemukan transaksi dengan nomor dokumen persis {number} ({_ACCESS_NOTE}).", "",
                 "Transaksi yang nomornya memuat nomor tersebut (mungkin yang dimaksud):", ""]
        lines += [f"- {kq._escape_md(r.get('nomor_dokumen'))}: {kq._escape_md(r.get('uraian_kegiatan'))}, "
                  f"{kq._fmt_rupiah(kq._parse_number(r.get('jumlah_realisasi')))}" for r in rows]
        return {"text": "\n".join(lines), "used_database": True}
    asked = [key for key, _label, pattern in _TX_RECORD_FIELDS if re.search(pattern, s.text)]
    if "diverifikasi_oleh" in asked and "verified_at" not in asked and re.search(r"\b(kapan|tanggal|tgl)\b", s.text):
        asked.append("verified_at")
    labels = {key: label for key, label, _ in _TX_RECORD_FIELDS}

    def value(r: Dict[str, str], key: str) -> str:
        if key == "verified_at":
            return _fmt_moment(r.get("verified_at"))
        if key == "jumlah_realisasi":
            return kq._fmt_rupiah(kq._parse_number(r.get("jumlah_realisasi")))
        if key == "potongan_pajak":
            return kq._fmt_rupiah(kq._parse_number(r.get("potongan_pajak")))
        if key == "status":
            status = (r.get("status") or "").lower()
            return _TX_LABEL.get(status, status)
        if key == "akun":
            return f"{r.get('kode_akun')} ({r.get('nama_akun')})"
        return _filled(r.get(key))

    lines: List[str] = []
    for r in rows:
        status = (r.get("status") or "").lower()
        head = (f"Transaksi **{kq._escape_md(r.get('nomor_dokumen'))}** (akun {kq._escape_md(r.get('kode_akun'))} "
                f"{kq._escape_md(r.get('nama_akun'))}, {kq._fmt_rupiah(kq._parse_number(r.get('jumlah_realisasi')))})")
        if asked:
            parts = []
            for key in asked:
                if key in {"diverifikasi_oleh", "verified_at"} and status != "verified" and value(r, key) == "-":
                    parts.append(f"{labels[key]}: belum ada, karena transaksi ini berstatus "
                                 f"**{_TX_LABEL.get(status, status)}**")
                else:
                    parts.append(f"{labels[key]} **{kq._escape_md(value(r, key))}**")
            lines.append(head + ": " + "; ".join(dict.fromkeys(parts)) + ".")
        else:
            lines.append(head + f": status **{_TX_LABEL.get(status, status)}**.")
        lines += ["", "| Kolom | Nilai |", "| --- | --- |"]
        for key, label in (("tanggal_transaksi", "Tanggal transaksi"), ("akun", "Akun"), ("uraian_kegiatan", "Uraian"),
                           ("jumlah_realisasi", "Nilai"), ("status", "Status"), ("mekanisme_bayar", "Mekanisme bayar"),
                           ("jenis_dokumen_bayar", "Jenis dokumen bayar"), ("nomor_sp2d", "Nomor SP2D"),
                           ("penerima_pembayaran", "Penerima pembayaran"), ("potongan_pajak", "Potongan pajak"),
                           ("periode", "Periode"), ("diinput_oleh", "Diinput oleh"),
                           ("diverifikasi_oleh", "Diverifikasi oleh"), ("verified_at", "Waktu verifikasi"),
                           ("catatan_verifikasi", "Catatan verifikasi")):
            lines.append(f"| {label} | {kq._escape_md(value(r, key))} |")
        lines.append("")
    return {"text": "\n".join(lines).rstrip(), "used_database": True}


def _period(s: Scope, year: int) -> Tuple[str, str]:
    """A date condition on realisasi_anggaran (unqualified columns) and its words, for a quarter or a month."""
    if s.period_quarters:
        first, last = s.period_quarters
        start, end = f"{year}-{(first - 1) * 3 + 1:02d}-01", _month_range(last * 3, year)[1]
        words = "Triwulan " + (_QUARTER_NAMES[first - 1] if first == last
                               else f"{_QUARTER_NAMES[first - 1]} s.d. {_QUARTER_NAMES[last - 1]}")
        return f" AND tanggal_transaksi >= '{start}' AND tanggal_transaksi <= '{end}'", words
    if s.date_range and (s.without_realisation or s.without_transactions):
        start, end = s.date_range
        if s.month_only:
            start, end = _month_range(s.month_only, year)
        return f" AND tanggal_transaksi >= '{start}' AND tanggal_transaksi <= '{end}'", s.date_label
    return "", ""


_BUDGET_FIELD_LABELS = {"nomor_sk": "nomor SK", "tanggal_sk": "tanggal SK", "keterangan": "keterangan pagu",
                        "program": "program", "sub_program": "sub program", "jenis_belanja": "jenis belanja"}


async def _answer_budget_fields(s: Scope, year: int, user) -> Optional[Dict[str, Any]]:
    """Fields of the ceilings (decree number and date) or of the accounts (programme, type of spending)."""
    kq = _kq()
    conds = [f"p.tahun = {year}"] + _budget_filters(s, user)
    fetched = await _fetch(
        f"SELECT {year} AS tahun_anggaran, a.kode_akun, a.nama_akun, COALESCE(b.nama_bagian, '-') AS nama_bagian, "
        "COALESCE(p.nomor_sk, '-') AS nomor_sk, p.tanggal_sk, COALESCE(p.keterangan, '-') AS keterangan, "
        "COALESCE(a.program, '-') AS program, COALESCE(a.sub_program, '-') AS sub_program, "
        "COALESCE(a.jenis_belanja, '-') AS jenis_belanja "
        "FROM pagu_anggaran p JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        f"LEFT JOIN bagian b ON b.id_bagian = a.id_bagian WHERE {' AND '.join(conds)} ORDER BY a.kode_akun ASC",
        user, limit=_SHOW_ACCOUNTS)
    if fetched is None:
        return None
    rows, more = fetched
    label = f"Tahun Anggaran {year}"
    what = _scope_words(s)
    if not rows:
        return {"text": f"Tidak ditemukan data pagu {('untuk ' + what + ' ') if what else ''}pada **{label}** "
                        f"({_ACCESS_NOTE}).", "used_database": True}
    fields = list(s.budget_fields)

    def value(r: Dict[str, str], key: str) -> str:
        if key == "tanggal_sk":
            return str(r.get("tanggal_sk") or "-")[:10]
        return str(r.get(key) or "-")

    lines: List[str] = []
    same = {key: len({value(r, key) for r in rows}) == 1 for key in fields}
    subject = (f"Pagu {what} pada {label}" if what else f"Pagu {label} ({len(rows)}{'+' if more else ''} akun)")
    shared = [key for key in fields if same[key]]
    if shared:
        first = rows[0]
        if set(shared) & {"nomor_sk", "tanggal_sk"} and set(shared) <= {"nomor_sk", "tanggal_sk"}:
            sentence = f"{subject} ditetapkan dengan SK **{kq._escape_md(value(first, 'nomor_sk'))}**" \
                if "nomor_sk" in shared else f"{subject} ditetapkan"
            if "tanggal_sk" in shared:
                sentence += f" tanggal **{kq._escape_md(value(first, 'tanggal_sk'))}**"
            lines.append(sentence + ".")
        else:
            lines.append(f"{subject}: " + "; ".join(
                f"{_BUDGET_FIELD_LABELS[key]} **{kq._escape_md(value(first, key))}**" for key in shared) + ".")
    differing = [key for key in fields if not same[key]]
    if differing or len(rows) > 1:
        if differing:
            lines += ([""] if lines else []) + [
                ", ".join(_BUDGET_FIELD_LABELS[k] for k in differing).capitalize() + " berbeda per akun:"]
        columns = fields
        lines += ["", "| Kode Akun | Nama Akun | Bagian | " + " | ".join(_BUDGET_FIELD_LABELS[k].capitalize() for k in columns) + " |",
                  "| --- | --- | --- | " + " | ".join("---" for _ in columns) + " |"]
        for r in rows:
            lines.append(f"| {kq._escape_md(r.get('kode_akun'))} | {kq._escape_md(r.get('nama_akun'))} | "
                         f"{kq._escape_md(r.get('nama_bagian'))} | "
                         + " | ".join(kq._escape_md(value(r, k)) for k in columns) + " |")
    return {"text": "\n".join(line for line in lines).strip(), "used_database": True}


async def _answer_without_realisation(s: Scope, year: int, user) -> Optional[Dict[str, Any]]:
    """Accounts with no verified realisation (or with no transaction of a status) in the year or a
    period of it, and the transactions they do have, counted per status in the database."""
    kq = _kq()
    period_sql, period_words = _period(s, year)
    label = f"Tahun Anggaran {year}" + (f", {period_words}" if period_words else "")
    if s.without_transactions:
        statuses = [st for st in s.tx_statuses]
        status_sql = f" AND status IN ({_in_list(statuses)})" if statuses else ""
        missing_words = ("transaksi berstatus " + ", ".join(_TX_LABEL[st] for st in statuses)) if statuses \
            else "transaksi sama sekali"
    else:
        status_sql, missing_words = " AND status = 'verified'", "realisasi terverifikasi"
    conds = [f"p.tahun = {year}"] + _budget_filters(s, user) + ["COALESCE(rv.jumlah, 0) = 0"]
    fetched = await _fetch(
        f"SELECT {year} AS tahun_anggaran, a.id_akun_anggaran, a.kode_akun, a.nama_akun, "
        "COALESCE(b.nama_bagian, '-') AS nama_bagian, p.pagu_aktif "
        "FROM pagu_anggaran p JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
        "LEFT JOIN bagian b ON b.id_bagian = a.id_bagian "
        "LEFT JOIN (SELECT id_pagu, COUNT(*) AS jumlah FROM realisasi_anggaran "
        f"WHERE tahun = {year}{status_sql}{period_sql} GROUP BY id_pagu) rv ON rv.id_pagu = p.id_pagu "
        f"WHERE {' AND '.join(conds)} ORDER BY a.kode_akun ASC", user, limit=_SHOW_ACCOUNTS)
    if fetched is None:
        return None
    rows, more = fetched
    yes_no = bool(re.search(r"\b(ada|adakah|apakah|masih)\b", s.text))
    scope_words = _scope_words(s)
    if not rows:
        return {"text": ("Tidak. " if yes_no else "")
                + f"Setiap akun {('untuk ' + scope_words + ' ') if scope_words else ''}pada {label} sudah memiliki "
                  f"{missing_words.replace(' sama sekali', '')} ({_ACCESS_NOTE}).", "used_database": True}
    ids = [str(r.get("id_akun_anggaran")) for r in rows if str(r.get("id_akun_anggaran") or "").isdigit()]
    by_account: Dict[str, List[Dict[str, str]]] = {}
    complete = True
    if ids:
        # Counted per account and status in the database, so that no transaction is missed.
        tx = await kq._run_rows(
            "SELECT r.id_akun_anggaran, r.status, COUNT(*) AS jumlah, COALESCE(SUM(r.jumlah_realisasi), 0) AS total, "
            "MIN(r.nomor_dokumen) AS contoh FROM realisasi_anggaran r "
            f"WHERE r.tahun = {year} AND r.id_akun_anggaran IN ({', '.join(ids)}){period_sql.replace('tanggal_transaksi', 'r.tanggal_transaksi')} "
            "GROUP BY r.id_akun_anggaran, r.status ORDER BY r.id_akun_anggaran ASC, r.status ASC", user=user)
        if tx["ok"]:
            complete = not tx["truncated"]
            for t in tx["rows"]:
                by_account.setdefault(str(t.get("id_akun_anggaran")), []).append(t)
        else:
            complete = False
    lines = [("Ya. " if yes_no else "")
             + f"Terdapat **{len(rows)}{'+' if more else ''} akun** tanpa {missing_words} pada {label} ({_ACCESS_NOTE}):", ""]
    for r in rows:
        found = by_account.get(str(r.get("id_akun_anggaran")), [])
        if found:
            parts = []
            for t in found:
                count = int(kq._parse_number(t.get("jumlah")))
                example = f" ({kq._escape_md(t.get('contoh'))})" if count == 1 else ""
                parts.append(f"{count} berstatus **{_TX_LABEL.get((t.get('status') or '').lower(), t.get('status'))}**"
                             f"{example}, {kq._fmt_rupiah(kq._parse_number(t.get('total')))}")
            detail = "transaksi lain yang ada: " + "; ".join(parts)
        elif complete:
            detail = "tidak ada transaksi apa pun" + (f" pada {period_words}" if period_words else "")
        else:
            detail = "transaksi lainnya tidak dapat dihitung"
        lines.append(f"- **{kq._escape_md(r.get('kode_akun'))} ({kq._escape_md(r.get('nama_akun'))})**, "
                     f"{kq._escape_md(r.get('nama_bagian'))}, pagu aktif {kq._fmt_rupiah(kq._parse_number(r.get('pagu_aktif')))}; "
                     f"{detail}.")
    return {"text": "\n".join(lines), "used_database": True}


# --- shared lookups -------------------------------------------------------

async def _exact_or_partial(column: str, value: str, from_sql: str, base_conds: Sequence[str],
                            user) -> Optional[Tuple[str, bool]]:
    """A condition for a number: an exact match when one exists, otherwise a partial match.

    "1/KPU/2026" must not return "11/KPU/2026" when the exact number is on record.
    """
    exact = f"LOWER({column}) = '{value.lower()}'"
    found = await _count(f"{from_sql} WHERE {' AND '.join(list(base_conds) + [exact])}", user)
    if found is None:
        return None
    if int(_kq()._parse_number(found.get("jumlah"))) > 0:
        return exact, True
    return f"{column} LIKE '%{value}%'", False


async def _matching_tokens(tokens: Sequence[str], cond_for, from_sql: str, base_conds: Sequence[str],
                           user) -> Optional[List[str]]:
    """The inferred keywords that match at least one visible row on their own."""
    kept: List[str] = []
    for token in tokens:
        found = await _count(f"{from_sql} WHERE {' AND '.join(list(base_conds) + [cond_for(token)])}", user)
        if found is None:
            return None
        if int(_kq()._parse_number(found.get("jumlah"))) > 0:
            kept.append(token)
    return kept


def _quoted(tokens: Sequence[str]) -> str:
    return "\"" + " ".join(tokens) + "\""


# --- letters --------------------------------------------------------------

_LETTER_COLUMNS = (
    "SELECT w.kind, COALESCE(w.number, '-') AS nomor, COALESCE(w.nomor_agenda, '-') AS nomor_agenda, w.date AS tanggal, "
    "w.subject AS perihal, w.sender AS pengirim, w.recipient AS tujuan, COALESCE(w.sifat_surat, '-') AS sifat_surat, "
    "w.batas_waktu, w.status, COALESCE(p.nama, '-') AS petugas, COALESCE(b.nama_bagian, '-') AS bagian_petugas ")
_LETTER_FROM = ("FROM workflow_letter w LEFT JOIN pegawai p ON p.id_pegawai = w.assignee_id "
                "LEFT JOIN bagian b ON b.id_bagian = p.id_bagian ")
_ASKED_WORDS = {"pengirim": "pengirim", "sifat_surat": "sifat", "tanggal": "tanggal", "status": "status",
                "tujuan": "tujuan", "perihal": "perihal", "nomor_agenda": "nomor agenda", "batas_waktu": "batas waktu"}
# Fields that only an issued outgoing letter (surat_keluar) has.
_ISSUED_ONLY = ("penandatangan", "tembusan", "lampiran", "tanggal_terbit")
_PARTY_GENERIC = frozenset("kota kabupaten kab provinsi prov dan".split())
_OUTGOING_LABEL = {"draft": "Draft", "menunggu_persetujuan": "Menunggu persetujuan", "revisi": "Revisi",
                   "disetujui": "Disetujui", "terbit": "Terbit", "diarsipkan": "Diarsipkan"}
# What a status asked about ("sudah di-acc belum?") means for the stored statuses.
_STATUS_REACHED = {
    "approved": {"approved", "registered", "archived"},
    "completed": {"completed", "archived"},
    "archived": {"archived"},
    "assigned": {"assigned", "completed", "archived"},
    "registered": {"registered", "assigned", "completed", "archived"},
    "submitted": {"submitted"},
    "draft": {"draft"},
    "revision": {"revision"},
    "open": {"draft", "submitted", "revision", "registered", "assigned"},
}
_STATUS_ASKED_WORDS = {"approved": "disetujui", "completed": "selesai", "archived": "diarsipkan", "assigned": "ditugaskan",
                       "registered": "terdaftar", "submitted": "diajukan", "draft": "masih draft", "revision": "direvisi",
                       "open": "belum selesai"}


def _letter_table(rows: List[Dict[str, str]]) -> List[str]:
    kq = _kq()
    lines = ["| Jenis | Nomor | No. Agenda | Tanggal | Perihal | Pengirim | Tujuan | Sifat | Status | Petugas |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        status = (r.get("status") or "").lower()
        lines.append(
            f"| {'Masuk' if (r.get('kind') or '').lower() == 'masuk' else 'Keluar'} | {kq._escape_md(r.get('nomor'))} | "
            f"{kq._escape_md(r.get('nomor_agenda'))} | {kq._escape_md(r.get('tanggal'))} | {kq._escape_md(r.get('perihal'))} | "
            f"{kq._escape_md(r.get('pengirim'))} | {kq._escape_md(r.get('tujuan'))} | {kq._escape_md(r.get('sifat_surat'))} | "
            f"{_LETTER_LABEL.get(status, status)} | {kq._escape_md(r.get('petugas'))} |")
    return lines


def _name_words(name: str) -> frozenset:
    """The words of a sender's or recipient's name, without "kota", "kabupaten" and the like."""
    return frozenset(w for w in re.split(r"[^0-9a-zà-ÿ]+", (name or "").lower())
                     if len(w) >= 2 and w not in _PARTY_GENERIC)


async def _party_condition(column: str, value: str, user) -> Optional[Tuple[List[str], List[str]]]:
    """Conditions for a sender or recipient named in the question, and the names when it is ambiguous.

    The name is matched exactly first ("KPU Kabupaten Minahasa" is not "KPU Kabupaten Minahasa
    Utara"). A shorter form ("KPU Minahasa") is matched by its words; when several different
    names then fit, the one made of exactly those words is taken, and when none is, the names
    are returned so that the answer can say the name fits more than one.
    """
    kq = _kq()
    safe = _phrase(value).lower().replace("'", "")
    exact = f"LOWER(TRIM({column})) = '{safe}'"
    found = await _count(f"FROM workflow_letter w WHERE {exact}", user)
    if found is None:
        return None
    if int(kq._parse_number(found.get("jumlah"))) > 0:
        return [exact], []
    asked = _name_words(value)
    like = _like_all(column, sorted(t for t in (_token(w) for w in asked) if len(t) >= 3))
    if not like:
        return [exact], []
    names = await kq._run_rows(
        # Grouped on the folded name, so that spelling variants of one sender are one candidate
        # in MySQL and in SQLite alike.
        f"SELECT MIN({column}) AS nama, COUNT(*) AS jumlah FROM workflow_letter w WHERE {' AND '.join(like)} "
        f"GROUP BY LOWER(TRIM({column})) ORDER BY nama ASC LIMIT 12", user=user)
    if not names["ok"]:
        return None
    # Every word of the name asked for, short ones included ("KPU RI"), must be a word of the
    # stored name; a pattern match alone would take "ri" from inside another word.
    candidates = [r for r in names["rows"] if asked <= _name_words(r.get("nama") or "")]
    if not candidates:
        return ["1 = 0"], []
    ambiguous: List[str] = []
    if len(candidates) > 1:
        same = [r for r in candidates if _name_words(r.get("nama") or "") == asked]
        if len(same) == 1:
            candidates = same
        else:
            ambiguous = [f"{kq._escape_md(r.get('nama'))} ({r.get('jumlah')} surat)" for r in candidates]
    literals = [(r.get("nama") or "").strip().lower() for r in candidates]
    if all(re.fullmatch(r"[0-9a-zà-ÿ\s/.\-(),&]+", name) for name in literals):
        cond = f"LOWER(TRIM({column})) IN ({_in_list(literals)})"
        check = await _count(f"FROM workflow_letter w WHERE {cond}", user)
        if check is not None and int(kq._parse_number(check.get("jumlah"))) > 0:
            return [cond], ambiguous
    # The stored name cannot be used as a literal (unusual characters, or spacing that differs
    # from what was read back): its words are matched and the words of the other names excluded.
    chosen = set().union(*[_name_words(name) for name in literals])
    others = {w for r in names["rows"] if r not in candidates for w in _name_words(r.get("nama") or "")} - chosen
    return like + [f"{column} NOT LIKE '%{t}%'" for t in sorted(_token(w) for w in others) if len(t) >= 3], ambiguous


def _status_verdict(status: str, claim: List[str], kind: str = "") -> str:
    """The answer to "sudah X belum?" for a letter with `status`."""
    label = _LETTER_LABEL.get(status, status)
    wanted = [c for c in claim if c in _STATUS_REACHED]
    if not wanted:
        return ""
    if kind == "masuk" and wanted == ["approved"]:
        # An incoming letter is registered and assigned; it is not approved.
        return (f"**Surat masuk tidak melalui persetujuan**; statusnya {label}"
                + (" (sudah selesai)." if status in {"completed", "archived"} else " (belum selesai)."))
    reached = any(status in _STATUS_REACHED[c] for c in wanted)
    words = " atau ".join(_STATUS_ASKED_WORDS[c] for c in wanted)
    if reached:
        return f"**Ya, sudah {words}**: statusnya {label}." if wanted != ["open"] else \
            f"**Ya, belum selesai**: statusnya {label}."
    if wanted == ["open"]:
        return f"**Tidak, sudah selesai**: statusnya {label}."
    if set(wanted) <= {"draft", "submitted", "revision"}:
        return f"**Tidak, bukan {words.replace('masih ', '')}**: statusnya {label}."
    return f"**Belum {words}**: statusnya {label}."


def _letter_sentence(r: Dict[str, str], s: Scope, asked: Sequence[str]) -> str:
    """One letter, the fields the question asks for, and a check of what the question claims."""
    kq = _kq()
    status = (r.get("status") or "").lower()
    verdict = _status_verdict(status, s.status_claim, (r.get("kind") or "").lower()) if s.status_claim else ""
    facts = "; ".join(f"{_ASKED_WORDS[a]} **{kq._escape_md(_filled(r.get(a)))}**"
                      for a in asked if a in _ASKED_WORDS and a != "status")
    status_part = f"status **{_LETTER_LABEL.get(status, status)}**"
    if verdict:
        body = verdict + (f" {facts[:1].upper()}{facts[1:]}." if facts else "")
    elif facts:
        # What was asked comes first; the status follows as context.
        body = f"{facts}; {status_part}."
    else:
        body = f"{status_part}."
    sentence = f"Surat **{kq._escape_md(r.get('nomor'))}** ({kq._escape_md(r.get('perihal'))}): {body}"
    if s.wants_assignee or "petugas" in s.text or s.confirm:
        sentence += (f" Ditugaskan kepada **{kq._escape_md(r.get('petugas'))}** ({kq._escape_md(r.get('bagian_petugas'))})."
                     if (r.get("petugas") or "-") != "-" else " Belum ditugaskan kepada pegawai mana pun.")
    if s.letter_open and status in {"completed", "archived", "approved"}:
        sentence += " Surat ini sudah selesai, bukan belum ditindaklanjuti."
    elif s.letter_statuses and status not in s.letter_statuses:
        sentence += f" Statusnya bukan {', '.join(_LETTER_LABEL[w] for w in s.letter_statuses)}."
    return sentence


async def _letter_extras(s: Scope, rows: List[Dict[str, str]], user) -> List[str]:
    """Dispositions and status history of the letters found, when the question asks for them."""
    kq = _kq()
    if not (s.wants_disposition or s.wants_history):
        return []
    numbers = [n for n in dict.fromkeys(_phrase(r.get("nomor") or "") for r in rows[:5]) if n and n != "-"]
    lines: List[str] = []
    for number in numbers:
        safe = number.lower()
        if s.wants_disposition:
            res = await kq._run_rows(
                "SELECT d.tanggal_disposisi, COALESCE(pg.nama, '-') AS penerima, d.instruksi FROM disposisi d "
                "JOIN surat_keluar k ON k.id_surat_keluar = d.id_surat_keluar LEFT JOIN pegawai pg ON pg.id_pegawai = d.id_pegawai "
                f"WHERE LOWER(k.nomor_surat) = '{safe}' ORDER BY d.tanggal_disposisi ASC LIMIT 10", user=user)
            if not res["ok"]:
                return []
            if res["rows"]:
                lines += [f"Disposisi untuk surat **{kq._escape_md(number)}**:"] + [
                    f"- {kq._escape_md(d.get('tanggal_disposisi'))}, kepada **{kq._escape_md(d.get('penerima'))}**: "
                    f"{kq._escape_md(d.get('instruksi'))}" for d in res["rows"]]
            else:
                lines.append(f"**Tidak ada disposisi yang tercatat** untuk surat {kq._escape_md(number)} ({_ACCESS_NOTE}), "
                             "sehingga isi disposisinya tidak dapat disampaikan.")
        if s.wants_history:
            res = await kq._run_rows(
                "SELECT rs.waktu, rs.status_lama, rs.status_baru, COALESCE(pg.nama, '-') AS oleh, rs.catatan "
                "FROM riwayat_status_surat rs JOIN surat_keluar k ON k.id_surat_keluar = rs.id_surat_keluar "
                f"LEFT JOIN pegawai pg ON pg.id_pegawai = rs.id_pegawai WHERE LOWER(k.nomor_surat) = '{safe}' "
                "ORDER BY rs.waktu ASC LIMIT 20", user=user)
            if not res["ok"]:
                return []
            if res["rows"]:
                lines += [f"Riwayat status surat **{kq._escape_md(number)}**:"] + [
                    f"- {_fmt_moment(h.get('waktu'))}: {kq._escape_md(h.get('status_lama'))} menjadi "
                    f"**{kq._escape_md(h.get('status_baru'))}** oleh {kq._escape_md(h.get('oleh'))}" for h in res["rows"]]
            else:
                lines.append(f"**Tidak ada riwayat perubahan status yang tercatat** untuk surat {kq._escape_md(number)} "
                             f"({_ACCESS_NOTE}).")
    return lines


async def _answer_letters(s: Scope, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    kind_word = {"masuk": "surat masuk", "keluar": "surat keluar"}.get(s.letter_kind or "", "surat")

    # A letter named by its number or agenda number is looked up by that alone. A status the
    # question mentions is then compared with the letter's status instead of hiding the letter.
    if s.number or s.agenda:
        if s.number and any(a in s.asked for a in _ISSUED_ONLY):
            issued = await _answer_issued_letter(s, user)
            if issued is not None and not issued["text"].startswith("Tidak ditemukan"):
                return issued
        exact = True
        if s.number:
            picked = await _exact_or_partial("w.number", s.number, "FROM workflow_letter w", [], user)
            if picked is None:
                return None
            cond, exact = picked
        else:
            cond = f"w.nomor_agenda = '{s.agenda}'"
        named = f"nomor {s.number}" if s.number else f"nomor agenda {s.agenda}"
        fetched = await _fetch(f"{_LETTER_COLUMNS}{_LETTER_FROM}WHERE {cond} ORDER BY w.date DESC, w.id DESC", user, limit=5)
        if fetched is None:
            return None
        rows, _more = fetched
        if not rows and s.number:
            return await _answer_issued_letter(s, user)
        if not rows:
            return {"text": f"Tidak ditemukan surat dengan {named} ({_ACCESS_NOTE}).", "used_database": True}
        if not exact:
            # A letter whose number merely contains the one asked for is named, not answered for.
            lines = [f"Tidak ditemukan surat dengan nomor persis {s.number} ({_ACCESS_NOTE}).", "",
                     "Surat yang nomornya memuat nomor tersebut (mungkin yang dimaksud):", ""]
            return {"text": "\n".join(lines + _letter_table(rows)), "used_database": True}
        extras = await _letter_extras(s, rows, user)
        asked = [a for a in s.asked if a != "status"] or (
            ["pengirim", "tanggal"] if not (s.wants_assignee or s.wants_disposition or s.wants_history) else [])
        lines = extras + ([""] if extras else []) + [_letter_sentence(r, s, asked) for r in rows]
        return {"text": "\n".join(lines + [""] + _letter_table(rows)), "used_database": True}

    ident: List[str] = []     # what identifies the letter (kind, sender, subject, date)
    claims: List[str] = []    # what the question states about it (status, handler, urgency)
    criteria: List[str] = []
    claim_words: List[str] = []
    if s.letter_kind:
        ident.append(f"w.kind = '{s.letter_kind}'")
    if s.number_prefix:
        ident.append(f"w.number LIKE '{s.number_prefix}/%'")
        criteria.append(f"nomornya diawali {s.number_prefix}")
    if s.letter_open:
        claims.append("w.status NOT IN ('completed', 'archived', 'approved')")
        claim_words.append("belum selesai ditindaklanjuti")
    elif s.letter_statuses:
        claims.append(f"w.status IN ({_in_list(s.letter_statuses)})")
        claim_words.append("berstatus " + ", ".join(_LETTER_LABEL[st] for st in s.letter_statuses))
    if s.assigned_to_me:
        claims.append(f"w.assignee_id = {int(user.id_pegawai)}")
        claim_words.append("ditugaskan kepada Anda")
        if re.search(r"\b(saat\s+ini|sekarang|sedang|masih)\b", s.text) and not s.letter_statuses and not s.letter_open:
            claims.append("w.status NOT IN ('completed', 'archived')")
            claim_words.append("belum selesai")
    if s.assignee_tokens:
        claims += _like_all("p.nama", s.assignee_tokens)
        claim_words.append("ditugaskan kepada " + " ".join(t.capitalize() for t in s.assignee_tokens))
    if s.sifat:
        claims.append(f"LOWER(TRIM(w.sifat_surat)) = '{' '.join(_token(w) for w in s.sifat.split())}'")
        claim_words.append(f"bersifat {s.sifat}")
    if s.date_range:
        ident.append(f"w.date >= '{s.date_range[0]}' AND w.date <= '{s.date_range[1]}'")
        criteria.append(f"bertanggal {s.date_label}")
    elif s.year:
        ident.append(f"w.date >= '{s.year}-01-01' AND w.date <= '{s.year}-12-31'")
        criteria.append(f"tahun {s.year}")
    if s.hard_tokens:
        ident += _like_all("w.subject", s.hard_tokens)
        criteria.append("perihal memuat " + _quoted(s.hard_tokens))

    ambiguous: List[str] = []
    for column, value, word in (("w.sender", s.sender, "pengirim"), ("w.recipient", s.recipient, "tujuan")):
        if value:
            resolved = await _party_condition(column, value, user)
            if resolved is None:
                return None
            ident += resolved[0]
            ambiguous += resolved[1]
            criteria.append(f"{word} {value}")
    criteria = claim_words + criteria
    conds = ident + claims

    def soft_cond(token: str) -> str:
        return f"(w.subject LIKE '%{token}%' OR w.sender LIKE '%{token}%')"

    async def run(tokens: Sequence[str], base: Sequence[str]) -> Optional[Tuple[List[Dict[str, str]], bool, str]]:
        where = " AND ".join(list(base) + [soft_cond(t) for t in tokens])
        where_sql = f"WHERE {where} " if where else ""
        fetched = await _fetch(f"{_LETTER_COLUMNS}{_LETTER_FROM}{where_sql}ORDER BY w.date DESC, w.id DESC", user)
        if fetched is None:
            return None
        return fetched[0], fetched[1], where_sql

    used = list(s.soft_tokens)
    dropped: List[str] = []
    result = await run(used, conds)
    if result is not None and not result[0] and used:
        # No letter carries all inferred keywords. The ones that occur in no visible letter
        # at all are named as not found; the answer then rests on the ones that do occur.
        kept = await _matching_tokens(used, soft_cond, _LETTER_FROM.rstrip(), conds, user)
        if kept is None:
            return None
        if kept and len(kept) < len(used):
            dropped, used = [t for t in used if t not in kept], kept
            result = await run(used, conds)
    if result is None:
        return None
    rows, more, where_sql = result
    described = kind_word + (" yang " + ", ".join(criteria) if criteria else "")
    identified = bool(s.sender or s.recipient or s.hard_tokens or used or s.number_prefix or s.date_range or s.year)
    # Only a question that states its facts and asks to confirm them ("..., kan?", "benarkah ...")
    # gets the actual state instead; a plain search with no match is "not found".
    if not rows and claims and identified and (s.confirm or re.search(r"^\s*(?:apakah|benarkah|betulkah)\b", s.text)):
        # The letter the question describes exists, but not as the question states it ("masih
        # belum selesai dan ditangani Ahmad, kan?"). Its actual state is the answer.
        actual = await run(used, ident)
        if actual is None:
            return None
        if actual[0]:
            found = actual[0]
            lines = [f"**Tidak sesuai.** Tidak ada {kind_word} yang {', '.join(claim_words)}"
                     + (f" dengan {', '.join(criteria[len(claim_words):])}" if criteria[len(claim_words):] else "")
                     + f" ({_ACCESS_NOTE}). Yang tercatat:", ""]
            for r in found[:5]:
                status = (r.get("status") or "").lower()
                handler = ((f"ditugaskan kepada **{kq._escape_md(r.get('petugas'))}** ({kq._escape_md(r.get('bagian_petugas'))})")
                           if (r.get("petugas") or "-") != "-" else "belum ditugaskan kepada pegawai mana pun")
                lines.append(f"- Surat **{kq._escape_md(r.get('nomor'))}** ({kq._escape_md(r.get('perihal'))}) dari "
                             f"{kq._escape_md(r.get('pengirim'))}: status **{_LETTER_LABEL.get(status, status)}**, {handler}, "
                             f"sifat {kq._escape_md(r.get('sifat_surat'))}.")
            return {"text": "\n".join(lines + [""] + _letter_table(found[:5])), "used_database": True}
    if not rows and s.number_prefix and not s.soft_tokens:
        issued = await _fetch(f"SELECT k.nomor_surat FROM surat_keluar k WHERE k.nomor_surat LIKE '{s.number_prefix}/%' "
                              "ORDER BY k.tanggal_surat DESC", user, limit=3)
        if issued and len(issued[0]) == 1:
            return await _answer_issued_letter(replace(s, number=_phrase(issued[0][0].get("nomor_surat") or "")), user)
    if not rows:
        if s.soft_tokens:
            return {"text": (f"Tidak ditemukan {described}{' dan' if criteria else ' yang'} perihal atau pengirimnya memuat "
                             f"{_quoted(s.soft_tokens)} ({_ACCESS_NOTE}). Jika yang dimaksud bukan perihal atau pengirim "
                             "surat, mohon perjelas pertanyaannya."), "used_database": True}
        return {"text": f"Tidak ditemukan {described} ({_ACCESS_NOTE}).", "used_database": True}
    count = len(rows)
    if more or s.wants == "count":
        agg = await _count(f"{_LETTER_FROM}{where_sql}", user)
        if agg is None:
            return None
        count = int(kq._parse_number(agg.get("jumlah")))

    stated_criteria = bool(criteria)
    if used:
        criteria.append("perihal atau pengirimnya memuat " + _quoted(used))
    count_sentence = f"Terdapat **{count} {kind_word}**" + (" yang " + ", ".join(criteria) if criteria else "") + "."
    lines: List[str] = []
    quarter_dropped = bool(dropped) and all(re.fullmatch(r"(?:triwulan|tw)?\d?|i{1,3}|iv", t) for t in dropped)
    if dropped and not quarter_dropped:
        # The question is not answered from letters that only share some of its words.
        lines = [f"Tidak ditemukan {described}{' dan' if stated_criteria else ' yang'} perihal atau pengirimnya memuat "
                 f"{_quoted(s.soft_tokens)} ({_ACCESS_NOTE}): kata {_quoted(dropped)} tidak ada pada surat mana pun.",
                 "", f"Surat lain yang memuat {_quoted(used)} (mungkin bukan yang dimaksud):", ""]
        return {"text": "\n".join(lines + _letter_table(rows[:5])), "used_database": True}
    if ambiguous and len({(r.get("pengirim") or "").strip().lower() for r in rows}) <= 1:
        ambiguous = []
    if ambiguous:
        lines += [f"Nama yang disebut cocok dengan lebih dari satu pihak: {'; '.join(ambiguous)}. Sebutkan nama "
                  "lengkapnya untuk hasil yang tepat. Surat dari semua pihak tersebut:", ""]
    extras = await _letter_extras(s, rows, user)
    if extras:
        lines += extras + [""]
    if s.wants == "count":
        lines.append(count_sentence)
    if s.wants_assignee:
        for r in rows[:5]:
            if (r.get("petugas") or "-") == "-":
                lines.append(f"Surat **{kq._escape_md(r.get('nomor'))}** ({kq._escape_md(r.get('perihal'))}) belum "
                             "ditugaskan kepada pegawai mana pun.")
            else:
                lines.append(
                    f"Surat **{kq._escape_md(r.get('nomor'))}** ({kq._escape_md(r.get('perihal'))}) dari "
                    f"{kq._escape_md(r.get('pengirim'))} ditugaskan kepada **{kq._escape_md(r.get('petugas'))}** dari "
                    f"**{kq._escape_md(r.get('bagian_petugas'))}**.")
    elif (s.asked or s.status_claim or s.confirm) and count <= 3:
        for r in rows:
            lines.append(_letter_sentence(r, s, s.asked))
    elif s.wants != "count" and not extras:
        lines.append(count_sentence)
    lines += [""] + _letter_table(rows)
    if count > len(rows):
        lines += ["", f"*Tabel menampilkan {len(rows)} surat terbaru dari {count}.*"]
    return {"text": "\n".join(lines).strip(), "used_database": True}


async def _answer_issued_letter(s: Scope, user) -> Optional[Dict[str, Any]]:
    """A number that is not in the letter workflow may be an issued outgoing letter (surat_keluar)."""
    kq = _kq()
    picked = await _exact_or_partial("k.nomor_surat", s.number or "", "FROM surat_keluar k", [], user)
    if picked is None:
        return None
    fetched = await _fetch(
        "SELECT k.nomor_surat, k.tanggal_surat, k.perihal, k.tujuan_surat, COALESCE(k.sifat_surat, '-') AS sifat_surat, "
        "k.status, COALESCE(j.nama_jenis, '-') AS jenis_surat, COALESCE(k.penandatangan_nama, '-') AS penandatangan, "
        "COALESCE(k.penandatangan_jabatan, '-') AS jabatan_penandatangan, COALESCE(k.tembusan, '-') AS tembusan, "
        "COALESCE(k.lampiran, '-') AS lampiran, k.tanggal_terbit FROM surat_keluar k "
        f"LEFT JOIN jenis_surat j ON j.id_jenis_surat = k.id_jenis_surat WHERE {picked[0]} "
        "ORDER BY k.tanggal_surat DESC", user, limit=5)
    if fetched is None:
        return None
    rows, _more = fetched
    if not rows:
        return {"text": f"Tidak ditemukan surat dengan nomor {s.number} ({_ACCESS_NOTE}).", "used_database": True}
    if not picked[1]:
        lines = [f"Tidak ditemukan surat dengan nomor persis {s.number} ({_ACCESS_NOTE}).", "",
                 "Surat keluar yang nomornya memuat nomor tersebut (mungkin yang dimaksud):", ""]
        lines += [f"- {kq._escape_md(r.get('nomor_surat'))}: {kq._escape_md(r.get('perihal'))}" for r in rows]
        return {"text": "\n".join(lines), "used_database": True}
    lines = []
    for r in rows:
        status = (r.get("status") or "").lower()
        status_word = _OUTGOING_LABEL.get(status, _LETTER_LABEL.get(status, status))
        asked = [a for a in s.asked if a in _ISSUED_ONLY]
        lead = ""
        if asked:
            signer = _filled(r.get("penandatangan"))
            words = {"penandatangan": lambda: (f"ditandatangani oleh **{kq._escape_md(signer)}** "
                                               f"({kq._escape_md(_filled(r.get('jabatan_penandatangan')))})"
                                               if signer != "tidak tercatat" else "penandatangan **tidak tercatat**"),
                     "tembusan": lambda: f"tembusan **{kq._escape_md(_filled(r.get('tembusan')))}**",
                     "lampiran": lambda: f"lampiran **{kq._escape_md(_filled(r.get('lampiran')))}**",
                     "tanggal_terbit": lambda: f"diterbitkan **{_fmt_moment(r.get('tanggal_terbit'))}**"}
            lead = "; ".join(words[a]() for a in asked) + ". "
        lines.append(
            f"Surat keluar **{kq._escape_md(r.get('nomor_surat'))}** ({kq._escape_md(r.get('jenis_surat'))}): {lead}perihal "
            f"**{kq._escape_md(r.get('perihal'))}**; tujuan **{kq._escape_md(r.get('tujuan_surat'))}**; tanggal "
            f"**{kq._escape_md(r.get('tanggal_surat'))}**; sifat {kq._escape_md(r.get('sifat_surat'))}; status "
            f"**{status_word}**.")
    extras = await _letter_extras(s, [{"nomor": r.get("nomor_surat")} for r in rows], user)
    return {"text": "\n".join(extras + ([""] if extras else []) + lines), "used_database": True}


# --- assignment letters ---------------------------------------------------

async def _answer_assignment(s: Scope, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    conds: List[str] = []
    criteria: List[str] = []
    if s.number_prefix and not s.number:
        conds.append(f"st.nomor_tugas LIKE '{s.number_prefix}/%'")
        criteria.append(f"nomor diawali {s.number_prefix}")
    if s.number:
        picked = await _exact_or_partial("st.nomor_tugas", s.number, "FROM surat_tugas st", [], user)
        if picked is None:
            return None
        if not picked[1]:
            # No assignment letter has exactly this number. One whose number merely contains
            # it ("9/..." inside "089/...") is named, not answered for.
            near = await _fetch("SELECT st.nomor_tugas, st.tempat_tugas, st.tanggal_mulai, st.tanggal_selesai "
                                f"FROM surat_tugas st WHERE {picked[0]} ORDER BY st.tanggal_mulai DESC", user, limit=5)
            if near is None:
                return None
            lines = [f"Tidak ditemukan surat tugas dengan nomor persis {s.number} ({_ACCESS_NOTE})."]
            if near[0]:
                lines += ["", "Surat tugas yang nomornya memuat nomor tersebut (mungkin yang dimaksud):", ""]
                lines += [f"- {kq._escape_md(r.get('nomor_tugas'))}: {kq._escape_md(r.get('tempat_tugas'))}, "
                          f"{kq._escape_md(r.get('tanggal_mulai'))} s.d. {kq._escape_md(r.get('tanggal_selesai'))}"
                          for r in near[0]]
            return {"text": "\n".join(lines), "used_database": True}
        conds.append(picked[0])
        criteria.append(f"nomor {s.number}")
    if s.place_tokens:
        conds += _like_all("st.tempat_tugas", s.place_tokens)
        criteria.append("tempat tugas " + " ".join(t.capitalize() for t in s.place_tokens))
    if s.date_range:
        conds.append(f"st.tanggal_mulai <= '{s.date_range[1]}' AND st.tanggal_selesai >= '{s.date_range[0]}'")
        criteria.append(f"pada {s.date_label}")
    elif s.year:
        conds.append(f"st.tanggal_mulai >= '{s.year}-01-01' AND st.tanggal_mulai <= '{s.year}-12-31'")
        criteria.append(f"tahun {s.year}")
    if s.mine:
        conds.append("st.id_surat_tugas IN (SELECT sp.id_surat_tugas FROM surat_tugas_pelaksana sp "
                     f"WHERE sp.id_pegawai = {int(user.id_pegawai)})")
        criteria.append("Anda sebagai pelaksana")
    if s.unit_tokens:
        # "pegawai Subbagian Hukum yang ditugaskan": assignment letters with a team member of that unit.
        conds.append("st.id_surat_tugas IN (SELECT sp.id_surat_tugas FROM surat_tugas_pelaksana sp "
                     "JOIN pegawai pg ON pg.id_pegawai = sp.id_pegawai JOIN bagian bg ON bg.id_bagian = pg.id_bagian WHERE "
                     + " AND ".join(_like_all("bg.nama_bagian", s.unit_tokens)) + ")")
        criteria.append("pelaksana dari bagian " + _quoted(s.unit_tokens))

    def soft_cond(token: str) -> str:
        # An inferred keyword may be the place, the purpose or a person on the team.
        return (f"(st.tempat_tugas LIKE '%{token}%' OR st.maksud_tugas LIKE '%{token}%' OR st.id_surat_tugas IN "
                "(SELECT sp.id_surat_tugas FROM surat_tugas_pelaksana sp JOIN pegawai pg ON pg.id_pegawai = sp.id_pegawai "
                f"WHERE pg.nama LIKE '%{token}%'))")

    select = (
        "SELECT st.id_surat_tugas, st.nomor_tugas, st.maksud_tugas, st.tempat_tugas, st.tanggal_mulai, st.tanggal_selesai, "
        "COALESCE(st.dasar_tugas, '-') AS dasar_tugas, COALESCE(st.beban_anggaran, '-') AS beban_anggaran, "
        "COALESCE(a.kode_akun, '-') AS kode_akun, COALESCE(a.nama_akun, '-') AS nama_akun, "
        "k.penandatangan_nama, k.penandatangan_jabatan ")
    joins = ("FROM surat_tugas st LEFT JOIN pagu_anggaran p ON p.id_pagu = st.id_pagu "
             "LEFT JOIN akun_anggaran a ON a.id_akun_anggaran = p.id_akun_anggaran "
             "LEFT JOIN surat_keluar k ON k.id_surat_keluar = st.id_surat_keluar ")
    show = 8

    async def run(tokens: Sequence[str]):
        where = " AND ".join(conds + [soft_cond(t) for t in tokens])
        where_sql = f"WHERE {where} " if where else ""
        fetched = await _fetch(f"{select}{joins}{where_sql}ORDER BY st.tanggal_mulai DESC, st.id_surat_tugas DESC",
                               user, limit=show)
        return None if fetched is None else (fetched[0], fetched[1], where_sql)

    used = list(s.soft_tokens)
    dropped: List[str] = []
    result = await run(used)
    if result is not None and not result[0] and used:
        kept = await _matching_tokens(used, soft_cond, "FROM surat_tugas st", conds, user)
        if kept is None:
            return None
        if kept and len(kept) < len(used):
            dropped, used = [t for t in used if t not in kept], kept
            result = await run(used)
    if result is None:
        return None
    rows, more, where_sql = result
    if not rows:
        what = " dan ".join(criteria)
        if s.soft_tokens:
            lines = [f"Tidak ditemukan surat tugas{' dengan ' + what + ' dan' if what else ''} yang tempat, maksud, atau "
                     f"pelaksananya memuat {_quoted(s.soft_tokens)} ({_ACCESS_NOTE})."]
        else:
            lines = [f"Tidak ditemukan surat tugas dengan {what or 'kriteria tersebut'} ({_ACCESS_NOTE})."]
        if conds or s.soft_tokens:
            others = await _fetch(
                "SELECT st.nomor_tugas, st.tempat_tugas, st.tanggal_mulai, st.tanggal_selesai FROM surat_tugas st "
                "ORDER BY st.tanggal_mulai DESC", user, limit=8)
            if others and others[0]:
                lines += ["", "Surat tugas terbaru yang tercatat dan dapat diakses:", ""]
                lines += [f"- {kq._escape_md(r.get('nomor_tugas'))}: {kq._escape_md(r.get('tempat_tugas'))}, "
                          f"{kq._escape_md(r.get('tanggal_mulai'))} s.d. {kq._escape_md(r.get('tanggal_selesai'))}"
                          for r in others[0]]
        return {"text": "\n".join(lines), "used_database": True}
    count = len(rows)
    if more or s.wants == "count":
        agg = await _count(f"{joins}{where_sql}", user)
        if agg is None:
            return None
        count = int(kq._parse_number(agg.get("jumlah")))

    ids = [str(r.get("id_surat_tugas")) for r in rows if str(r.get("id_surat_tugas") or "").isdigit()]
    people: Dict[str, List[Tuple[str, str]]] = {}
    units: Dict[str, List[Tuple[str, str, str]]] = {}
    staff_complete = True
    if ids:
        staff = await kq._run_rows(
            "SELECT sp.id_surat_tugas, p.nama, COALESCE(sp.peran_tugas, 'Pelaksana') AS peran_tugas, "
            "COALESCE(bg.nama_bagian, '-') AS nama_bagian "
            "FROM surat_tugas_pelaksana sp JOIN pegawai p ON p.id_pegawai = sp.id_pegawai "
            "LEFT JOIN bagian bg ON bg.id_bagian = p.id_bagian "
            f"WHERE sp.id_surat_tugas IN ({', '.join(ids)}) ORDER BY sp.id_surat_tugas ASC, sp.id_pelaksana ASC LIMIT 41",
            user=user)
        if staff["ok"]:
            staff_complete = not (staff["truncated"] or len(staff["rows"]) > 40)
            for r in staff["rows"][:40]:
                people.setdefault(str(r.get("id_surat_tugas")), []).append(
                    (kq._escape_md(r.get("nama")), kq._escape_md(r.get("peran_tugas"))))
                units.setdefault(str(r.get("id_surat_tugas")), []).append(
                    (kq._escape_md(r.get("nama")), kq._escape_md(r.get("peran_tugas")), str(r.get("nama_bagian") or "-")))

    if used:
        criteria.append("tempat, maksud, atau pelaksananya memuat " + _quoted(used))
    lines: List[str] = []
    if dropped:
        # The question is not answered from assignment letters that only share some of its words.
        what = " dan ".join(criteria[:-1])
        lines = [f"Tidak ditemukan surat tugas{' dengan ' + what + ' dan' if what else ''} yang tempat, maksud, atau "
                 f"pelaksananya memuat {_quoted(s.soft_tokens)} ({_ACCESS_NOTE}): kata {_quoted(dropped)} tidak ada pada "
                 "surat tugas mana pun.", "", f"Surat tugas lain yang memuat {_quoted(used)} (mungkin bukan yang dimaksud):", ""]
        lines += [f"- {kq._escape_md(r.get('nomor_tugas'))}: {kq._escape_md(r.get('tempat_tugas'))}, "
                  f"{kq._escape_md(r.get('tanggal_mulai'))} s.d. {kq._escape_md(r.get('tanggal_selesai'))}" for r in rows[:5]]
        return {"text": "\n".join(lines), "used_database": True}
    people_count = bool(re.search(r"\bberapa\s+(?:orang|pegawai|pelaksana|peserta|personel)\b", s.text))
    if (s.wants == "count" and not (people_count and count == 1)) or count > 1:
        lines += [f"Terdapat **{count} surat tugas**" + (f" dengan {' dan '.join(criteria)}" if criteria else "") + ".", ""]
    for r in rows:
        sid = str(r.get("id_surat_tugas"))
        staff_here = people.get(sid, [])
        number = kq._escape_md(r.get("nomor_tugas"))
        account = (f"{kq._escape_md(r.get('kode_akun'))} ({kq._escape_md(r.get('nama_akun'))})"
                   if (r.get("kode_akun") or "-") != "-" else kq._escape_md(r.get("beban_anggaran")))
        shown_staff = "; ".join(f"{name} ({role})" for name, role in staff_here) or (
            "-" if staff_complete else "(tidak termuat)")
        # What the question asks about this letter is stated first; the full record follows.
        direct: List[str] = []
        named = [(name, role) for name, role in staff_here
                 if any(token in name.lower() for token in used)] if used else []
        if named and ("peran" in s.asked or s.team_role is None):
            direct += [f"Peran **{name}** pada Surat Tugas {number}: **{role}**." for name, role in named]
        if s.unit_tokens:
            members = [(name, role, unit) for name, role, unit in units.get(sid, [])
                       if all(t in _token(unit) or t in unit.lower() for t in s.unit_tokens)]
            direct += [f"**{name}** ({kq._escape_md(unit)}) ditugaskan pada Surat Tugas {number} sebagai **{role}**."
                       for name, role, unit in members]
        if s.team_role:
            holders = [name for name, role in staff_here if s.team_role in role.lower()]
            if holders:
                direct.append(f"{s.team_role.capitalize()} pada Surat Tugas {number}: **{', '.join(holders)}**.")
        if re.search(r"\bberapa\s+(?:orang|pegawai|pelaksana|peserta|personel)\b", s.text):
            direct.append(f"Surat Tugas {number} melibatkan **{len(staff_here)} orang** pelaksana"
                          + (f": {shown_staff}." if staff_here else "."))
        if "penandatangan" in s.asked:
            signer = _filled(r.get("penandatangan_nama"))
            direct.append(f"Penandatangan Surat Tugas {number}: **{kq._escape_md(signer)}**"
                          + (f" ({kq._escape_md(_filled(r.get('penandatangan_jabatan')))})" if signer != "tidak tercatat" else "")
                          + ".")
        if count == 1:
            if "tempat" in s.asked:
                direct.append(f"Tempat tugas Surat Tugas {number}: **{kq._escape_md(r.get('tempat_tugas'))}**.")
            if "jadwal" in s.asked:
                direct.append(f"Jadwal Surat Tugas {number}: **{kq._escape_md(r.get('tanggal_mulai'))} s.d. "
                              f"{kq._escape_md(r.get('tanggal_selesai'))}**.")
            if "akun" in s.asked:
                direct.append(f"Surat Tugas {number} dibebankan pada akun **{account}**.")
            if "pelaksana" in s.asked and not named and not s.team_role:
                direct.append(f"Pelaksana Surat Tugas {number}: **{shown_staff}**.")
            if "maksud" in s.asked:
                direct.append(f"Maksud tugas Surat Tugas {number}: **{kq._escape_md(r.get('maksud_tugas'))}**.")
        if direct:
            lines += direct + [""]
        lines += [
            f"**Surat Tugas {number}**",
            f"- **Tempat tugas:** {kq._escape_md(r.get('tempat_tugas'))}",
            f"- **Jadwal:** {kq._escape_md(r.get('tanggal_mulai'))} s.d. {kq._escape_md(r.get('tanggal_selesai'))}",
            f"- **Pelaksana:** {shown_staff}",
            f"- **Maksud tugas:** {kq._escape_md(r.get('maksud_tugas'))}",
            f"- **Dasar tugas:** {kq._escape_md(r.get('dasar_tugas'))}",
            f"- **Beban anggaran:** akun {account}",
            "",
        ]
    if count > len(rows):
        lines += [f"*Menampilkan {len(rows)} surat tugas terbaru dari {count}.*", ""]
    if s.wants_basis:
        numbers: List[str] = []
        for r in rows:
            for m in _NUMBER_RE.finditer(r.get("dasar_tugas") or ""):
                number = _phrase(m.group(1)).rstrip("./-")
                if number and number not in numbers:
                    numbers.append(number)
        if numbers:
            docs = await kq._run_rows(
                "SELECT d.nomor_dokumen, d.nama_dokumen, d.kategori, d.tanggal_dokumen, d.hak_akses, d.arsip_vital, d.legal_hold "
                f"FROM dokumen_arsip d WHERE d.nomor_dokumen IN ({_in_list(numbers[:5])}) LIMIT 10", user=user)
            if docs["ok"] and docs["rows"]:
                for d in docs["rows"]:
                    vital = "**termasuk arsip vital**" if str(d.get("arsip_vital")).strip() in {"1", "True", "true"} \
                        else "bukan arsip vital"
                    lines.append(
                        f"Dokumen dasar **{kq._escape_md(d.get('nomor_dokumen'))}** tersimpan di arsip sebagai "
                        f"**{kq._escape_md(d.get('nama_dokumen'))}** (kategori {kq._escape_md(d.get('kategori'))}, "
                        f"tanggal {kq._escape_md(d.get('tanggal_dokumen'))}) dan {vital}.")
            else:
                lines.append(f"Dokumen dasar {', '.join(numbers[:5])} tidak ditemukan di arsip {_ACCESS_NOTE}.")
    return {"text": "\n".join(lines).rstrip(), "used_database": True}


# --- archive --------------------------------------------------------------

_ARCHIVE_FIELD_LABELS = {
    "kode_klasifikasi": "kode klasifikasi", "nasib_akhir": "nasib akhir", "kategori": "kategori",
    "hak_akses": "hak akses", "status_retensi": "status retensi", "nomor_dokumen": "nomor dokumen",
    "tanggal_dokumen": "tanggal dokumen", "lokasi_fisik": "lokasi fisik", "nomor_berkas": "nomor berkas",
    "pengunggah": "diinput oleh", "tanggal_retensi_aktif": "retensi aktif berakhir",
    "tanggal_retensi_inaktif": "retensi inaktif berakhir", "event": "kegiatan (event)", "versi_dokumen": "versi dokumen",
}
# Fields that are often written only inside the document's text.
_TEXT_FALLBACK_FIELDS = ("lokasi_fisik", "nomor_berkas")
_FIELD_TEXT_WORDS = {"lokasi_fisik": ("lokasi", "lemari", "rak ", "ruang arsip", "disimpan"),
                     "nomor_berkas": ("berkas",),
                     "alasan_legal_hold": ("alasan", "sengketa", "putusan", "menunggu", "perkara", "inkrah")}
_FIELD_TEXT_LABELS = {"lokasi_fisik": "lokasi fisik", "nomor_berkas": "nomor berkas", "alasan_legal_hold": "alasan legal hold"}


async def _field_from_text(keys: Sequence[str], number: str, user) -> List[str]:
    """Lines of one document's own text that state the given fields (the user's access applies)."""
    from app.services import kirana_doc_rag
    kq = _kq()
    words = " dan ".join(_FIELD_TEXT_LABELS[k] for k in keys)
    chunks = await kirana_doc_rag.retrieve_chunks(f"{words} {number}", user=user, top_k=60, min_score=0.0,
                                                  relative_floor=0.0)
    chunks = [c for c in chunks if (c.doc_number or "").strip().lower() == number.lower()]
    if not chunks:
        return []
    hits: List[str] = []
    for c in sorted(chunks, key=lambda c: c.chunk_index):
        for line in c.text.splitlines():
            low = line.lower()
            if any(w in low for k in keys for w in _FIELD_TEXT_WORDS[k]) and line.strip() not in hits:
                hits.append(line.strip())
    if not hits:
        return ["", f"Isi dokumen tersebut juga tidak menyebutkan {words}."]
    return (["", "Isi dokumen tersebut menyebutkan:", ""] + [f"- {kq._escape_md(h)}" for h in hits[:6]]
            + ["", f"*Sumber: {kq._escape_md(chunks[0].doc_title)} (`{kq._escape_md(chunks[0].doc_number)}`)*"])


async def _answer_archive(s: Scope, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    live = "(d.status_hapus = 0 OR d.status_hapus IS NULL)"
    conds = [live]
    criteria: List[str] = []
    by_number = bool(s.number)
    asked_flags: List[str] = []
    if by_number:
        # A document named by its number is looked up by that alone; what the question says
        # about it (vital, legal hold, access level) is then read off the document.
        picked = await _exact_or_partial("d.nomor_dokumen", s.number or "", "FROM dokumen_arsip d", [live], user)
        if picked is None:
            return None
        if not picked[1]:
            # No document has exactly this number. One whose number merely contains it
            # ("42/..." inside "142/...") is named, not answered for.
            near = await _fetch("SELECT d.nomor_dokumen, d.nama_dokumen FROM dokumen_arsip d "
                                f"WHERE {live} AND {picked[0]} ORDER BY d.tanggal_dokumen DESC", user, limit=5)
            if near is None:
                return None
            lines = [f"Tidak ditemukan dokumen arsip dengan nomor persis {s.number} ({_ACCESS_NOTE})."]
            if near[0]:
                lines += ["", "Dokumen yang nomornya memuat nomor tersebut (mungkin yang dimaksud):", ""]
                lines += [f"- `{kq._escape_md(r.get('nomor_dokumen'))}`: {kq._escape_md(r.get('nama_dokumen'))}" for r in near[0]]
            return {"text": "\n".join(lines), "used_database": True}
        conds.append(picked[0])
        criteria.append(f"nomor {s.number}")
        s = Scope(text=s.text, cased=s.cased, domain=s.domain, number=s.number, wants=s.wants, asked=list(s.asked))
    elif s.soft_tokens and (s.vital or s.legal_hold):
        # "Apakah SK Tim Monitoring termasuk arsip vital?": the flag is what is asked about the
        # named document, not a restriction.
        asked_flags = [flag for flag, on in (("arsip vital", s.vital), ("legal hold", s.legal_hold)) if on]
        s = Scope(text=s.text, cased=s.cased, domain=s.domain, wants=s.wants, asked=list(s.asked),
                  soft_tokens=list(s.soft_tokens), newest=s.newest)
    if s.category_tokens:
        conds += _like_all("d.kategori", s.category_tokens)
        criteria.append("kategori " + _quoted(s.category_tokens))
    if s.access_levels:
        conds.append(f"d.hak_akses IN ({_in_list(s.access_levels)})")
        criteria.append("hak akses " + " atau ".join(a.replace("_", " ") for a in s.access_levels))
    if s.retention:
        conds.append(f"d.status_retensi = '{s.retention}'")
        criteria.append("status retensi " + s.retention.replace("_", " "))
    if s.vital:
        conds.append("d.arsip_vital = 1")
        criteria.append("arsip vital")
    if s.legal_hold:
        conds.append("d.legal_hold = 1")
        criteria.append("legal hold")
    if s.class_code and not s.number:
        conds.append(f"k.kode_klasifikasi = '{_phrase(s.class_code)}'")
        criteria.append(f"kode klasifikasi {s.class_code}")
    if s.date_range:
        conds.append(f"d.tanggal_dokumen >= '{s.date_range[0]}' AND d.tanggal_dokumen <= '{s.date_range[1]}'")
        criteria.append(f"bertanggal {s.date_label}")
    if s.hard_tokens:
        conds += _like_all("d.nama_dokumen", s.hard_tokens)
        criteria.append("judul memuat " + _quoted(s.hard_tokens))
    if s.uploader_tokens:
        conds.append("d.id_pegawai IN (SELECT pg.id_pegawai FROM pegawai pg WHERE "
                     + " AND ".join(_like_all("pg.nama", s.uploader_tokens)) + ")")
        criteria.append("pengunggah " + " ".join(t.capitalize() for t in s.uploader_tokens))
    joins = ("FROM dokumen_arsip d LEFT JOIN kode_klasifikasi_arsip k ON k.id_klasifikasi = d.id_klasifikasi "
             "LEFT JOIN pegawai pu ON pu.id_pegawai = d.id_pegawai ")
    direction = "ASC" if s.newest == "oldest" else "DESC"
    columns = (
        "SELECT d.nomor_dokumen, d.nama_dokumen, d.kategori, d.tanggal_dokumen, d.hak_akses, d.status_retensi, "
        "d.nasib_akhir, d.arsip_vital, d.legal_hold, COALESCE(k.kode_klasifikasi, '-') AS kode_klasifikasi, "
        "COALESCE(k.nama_klasifikasi, '-') AS nama_klasifikasi, d.lokasi_fisik, d.nomor_berkas, "
        "COALESCE(pu.nama, '-') AS pengunggah, d.tanggal_retensi_aktif, d.tanggal_retensi_inaktif, "
        "COALESCE(d.event, '-') AS event, d.versi_dokumen ")

    async def run(tokens: Sequence[str]):
        where_sql = f"WHERE {' AND '.join(conds + _like_all('d.nama_dokumen', tokens))} "
        fetched = await _fetch(f"{columns}{joins}{where_sql}ORDER BY d.tanggal_dokumen {direction}, d.id_dokumen {direction}",
                               user)
        return None if fetched is None else (fetched[0], fetched[1], where_sql)

    result = await run(s.soft_tokens)
    if result is None:
        return None
    rows, more, where_sql = result
    described = "dokumen arsip" + (" dengan " + ", ".join(criteria) if criteria else "")
    if not rows:
        if s.soft_tokens:
            # A title that matches no document: said plainly, with the nearest titles. A named
            # document is never replaced by another one that shares a few words with it.
            lines = [f"Tidak ditemukan {described}{' dan' if criteria else ' yang'} judulnya memuat "
                     f"{_quoted(s.soft_tokens)} ({_ACCESS_NOTE})."]
            kept = await _matching_tokens(s.soft_tokens, lambda t: f"d.nama_dokumen LIKE '%{t}%'",
                                          "FROM dokumen_arsip d", [live], user)
            common = {"arsip", "dokumen", "berita", "acara", "laporan", "surat", "tahun", "keputusan", "tentang"}
            distinctive = [t for t in (kept or []) if not t.isdigit() and len(t) >= 4 and t not in common]
            if len(distinctive) >= 2:
                near = await _fetch(
                    "SELECT d.nomor_dokumen, d.nama_dokumen FROM dokumen_arsip d WHERE " + live + " AND "
                    + " AND ".join(_like_all("d.nama_dokumen", distinctive)) + " ORDER BY d.tanggal_dokumen DESC", user, limit=3)
                if near and near[0]:
                    lines += ["", "Dokumen dengan judul yang mirip (bukan dokumen yang ditanyakan):", ""]
                    lines += [f"- {kq._escape_md(r.get('nama_dokumen'))} (`{kq._escape_md(r.get('nomor_dokumen'))}`)"
                              for r in near[0]]
            return {"text": "\n".join(lines), "used_database": True}
        return {"text": f"Tidak ditemukan {described} ({_ACCESS_NOTE}).", "used_database": True}
    count = len(rows)
    if more or s.wants == "count":
        agg = await _count(f"{joins}{where_sql}", user)
        if agg is None:
            return None
        count = int(kq._parse_number(agg.get("jumlah")))

    def flag(value: Any) -> str:
        return "Ya" if str(value).strip() in {"1", "True", "true"} else "Tidak"

    def field_value(r: Dict[str, str], key: str) -> str:
        if key in _TEXT_FALLBACK_FIELDS or key.startswith("tanggal_retensi"):
            raw = str(r.get(key) or "").strip()
            return f"**{kq._escape_md(raw[:10] if key.startswith('tanggal') else raw)}**" if raw not in {"", "-", "None"} \
                else "tidak diisi pada data arsip"
        if key == "kode_klasifikasi":
            name = kq._escape_md(r.get("nama_klasifikasi"))
            return f"**{kq._escape_md(r.get('kode_klasifikasi'))}**" + (f" ({name})" if name not in {"-", ""} else "")
        return f"**{kq._escape_md(r.get(key))}**"

    if s.soft_tokens:
        criteria.append("judul memuat " + _quoted(s.soft_tokens))
        described = "dokumen arsip dengan " + ", ".join(criteria)
    single_newest = bool(s.newest and re.search(r"\bpaling\b|\bterlama\b|\btertua\b", s.text))
    lines: List[str] = []
    if s.wants == "count":
        lines += [f"Terdapat **{count} {described}**.", ""]
    if single_newest:
        r = rows[0]
        lines += [f"Dokumen arsip {'terlama' if s.newest == 'oldest' else 'terbaru'}"
                  + (" dengan " + ", ".join(criteria) if criteria else "")
                  + f" adalah **{kq._escape_md(r.get('nama_dokumen'))}** (`{kq._escape_md(r.get('nomor_dokumen'))}`), "
                    f"tanggal **{kq._escape_md(r.get('tanggal_dokumen'))}**.", ""]
        rows = rows[:5]
    elif count <= 3 and (s.asked or asked_flags):
        for r in rows:
            parts = [f"{_ARCHIVE_FIELD_LABELS[key]} {field_value(r, key)}" for key in s.asked]
            parts += [f"{name} **{flag(r.get('arsip_vital' if name == 'arsip vital' else 'legal_hold'))}**"
                      for name in asked_flags]
            lines.append(f"Dokumen arsip **{kq._escape_md(r.get('nama_dokumen'))}** (`{kq._escape_md(r.get('nomor_dokumen'))}`): "
                         + "; ".join(parts) + ".")
            missing = [key for key in s.asked if key in _TEXT_FALLBACK_FIELDS
                       and str(r.get(key) or "").strip() in {"", "-", "None"}]
            number = _phrase(r.get("nomor_dokumen") or "")
            if missing and number and count == 1:
                # The field is empty in the archive record; the document's own text may state it.
                lines += await _field_from_text(missing, number, user)
        lines.append("")
    elif count <= 3 and re.search(r"\balasan\w*\b", s.text) and re.search(r"\blegal\s*hold\b", s.text) and rows:
        # The reason of a legal hold is not shown from the record; the document's own text may give it.
        r = rows[0]
        lines.append(f"Dokumen arsip **{kq._escape_md(r.get('nama_dokumen'))}** (`{kq._escape_md(r.get('nomor_dokumen'))}`): "
                     f"legal hold **{flag(r.get('legal_hold'))}**.")
        number = _phrase(r.get("nomor_dokumen") or "")
        found = await _field_from_text(["alasan_legal_hold"], number, user) if number and count == 1 else []
        lines += found or ["", "Alasan legal hold tidak ditampilkan melalui asisten ini; lihat modul Arsip."]
        lines.append("")
    elif count == 1:
        r = rows[0]
        lines += [f"Dokumen arsip **{kq._escape_md(r.get('nama_dokumen'))}** (`{kq._escape_md(r.get('nomor_dokumen'))}`): "
                  f"kategori **{kq._escape_md(r.get('kategori'))}**; tanggal **{kq._escape_md(r.get('tanggal_dokumen'))}**; "
                  f"hak akses **{kq._escape_md(r.get('hak_akses'))}**; status retensi **{kq._escape_md(r.get('status_retensi'))}**; "
                  f"nasib akhir **{kq._escape_md(r.get('nasib_akhir'))}**; "
                  f"arsip vital **{flag(r.get('arsip_vital'))}**; legal hold **{flag(r.get('legal_hold'))}**; "
                  f"kode klasifikasi **{kq._escape_md(r.get('kode_klasifikasi'))}**.", ""]
    elif s.wants != "count":
        lines += [f"Terdapat **{count} {described}**.", ""]
    if count <= 3 and re.search(r"\balasan\w*\b", s.text) and re.search(r"\blegal\s*hold\b", s.text) \
            and not any("legal hold" in line.lower() and "alasan" in line.lower() for line in lines) \
            and not any(line.startswith("Isi dokumen tersebut menyebutkan") for line in lines):
        lines += ["Alasan legal hold tidak ditampilkan melalui asisten ini; lihat modul Arsip.", ""]
    lines += [
        "| Nomor Dokumen | Nama Dokumen | Kategori | Tanggal | Hak Akses | Status Retensi | Nasib Akhir | Arsip Vital | Legal Hold | Klasifikasi |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            f"| {kq._escape_md(r.get('nomor_dokumen'))} | {kq._escape_md(r.get('nama_dokumen'))} | "
            f"{kq._escape_md(r.get('kategori'))} | {kq._escape_md(r.get('tanggal_dokumen'))} | {kq._escape_md(r.get('hak_akses'))} | "
            f"{kq._escape_md(r.get('status_retensi'))} | {kq._escape_md(r.get('nasib_akhir'))} | {flag(r.get('arsip_vital'))} | "
            f"{flag(r.get('legal_hold'))} | {kq._escape_md(r.get('kode_klasifikasi'))} |")
    if count > len(rows) and not single_newest:
        lines += ["", f"*Tabel menampilkan {len(rows)} dokumen terbaru dari {count}.*"]
    return {"text": "\n".join(lines), "used_database": True}


async def _answer_classification(s: Scope, user) -> Optional[Dict[str, Any]]:
    """An archive classification code by its code or by its name, or the codes ranked by retention."""
    kq = _kq()
    columns = ("SELECT kode_klasifikasi, nama_klasifikasi, kategori_utama, retensi_aktif_tahun, retensi_aktif_bulan, "
               "retensi_inaktif_tahun, default_nasib_akhir, hak_akses FROM kode_klasifikasi_arsip ")
    if s.class_rank:
        which, direction = s.class_rank
        column = "retensi_aktif_tahun" if which == "aktif" else "retensi_inaktif_tahun"
        res = await kq._run_rows(f"{columns}ORDER BY {column} {'DESC' if direction == 'max' else 'ASC'}, kode_klasifikasi ASC "
                                 "LIMIT 40", user=user)
        if not res["ok"] or not res["rows"]:
            return None
        top = kq._parse_number(res["rows"][0].get(column))
        best = [r for r in res["rows"] if kq._parse_number(r.get(column)) == top]
        word = "paling lama" if direction == "max" else "paling singkat"
        lines = [f"Kode klasifikasi dengan retensi {which} {word} ({kq._escape_md(top)} tahun): "
                 + "; ".join(f"**{kq._escape_md(r.get('kode_klasifikasi'))}** ({kq._escape_md(r.get('nama_klasifikasi'))})"
                             for r in best) + ".", "",
                 "| Kode | Nama | Retensi Aktif (tahun) | Retensi Inaktif (tahun) | Nasib Akhir |", "| --- | --- | ---: | ---: | --- |"]
        lines += [f"| {kq._escape_md(r.get('kode_klasifikasi'))} | {kq._escape_md(r.get('nama_klasifikasi'))} | "
                  f"{kq._escape_md(r.get('retensi_aktif_tahun'))} | {kq._escape_md(r.get('retensi_inaktif_tahun'))} | "
                  f"{kq._escape_md(r.get('default_nasib_akhir'))} |" for r in res["rows"][:10]]
        return {"text": "\n".join(lines), "used_database": True}
    if s.class_name_tokens:
        where = " AND ".join(f"(LOWER(nama_klasifikasi) LIKE '%{t}%' OR LOWER(kategori_utama) LIKE '%{t}%')"
                             for t in s.class_name_tokens)
        res = await kq._run_rows(f"{columns}WHERE {where} ORDER BY kode_klasifikasi ASC LIMIT 10", user=user)
        if not res["ok"]:
            return None
        if not res["rows"]:
            return {"text": f"Tidak ditemukan kode klasifikasi arsip untuk {_quoted(s.class_name_tokens)}.",
                    "used_database": True}
        if len(res["rows"]) > 1:
            return {"text": "Kode klasifikasi yang cocok: " + "; ".join(
                f"**{kq._escape_md(r.get('kode_klasifikasi'))}** ({kq._escape_md(r.get('nama_klasifikasi'))})"
                for r in res["rows"]) + ".", "used_database": True}
    else:
        res = await kq._run_rows(f"{columns}WHERE kode_klasifikasi = '{_phrase(s.class_code or '')}' LIMIT 5", user=user)
    if not res["ok"]:
        return None
    if not res["rows"]:
        return {"text": f"Tidak ditemukan kode klasifikasi arsip {s.class_code}.", "used_database": True}
    r = res["rows"][0]
    months = str(r.get("retensi_aktif_bulan") or "0").strip()
    active = f"{r.get('retensi_aktif_tahun')} tahun" + (f" {months} bulan" if months not in {"0", "-", ""} else "")
    return {"text": (
        f"Kode klasifikasi **{kq._escape_md(r.get('kode_klasifikasi'))}** adalah **{kq._escape_md(r.get('nama_klasifikasi'))}** "
        f"(kategori utama {kq._escape_md(r.get('kategori_utama'))}).\n\n"
        f"- **Retensi aktif:** {active}\n"
        f"- **Retensi inaktif:** {r.get('retensi_inaktif_tahun')} tahun\n"
        f"- **Nasib akhir:** {kq._escape_md(r.get('default_nasib_akhir'))}\n"
        f"- **Hak akses:** {kq._escape_md(r.get('hak_akses'))}"), "used_database": True}


# --- employees ------------------------------------------------------------

_ROLE_VALUES = {"admin": ("admin", "administrator"), "operator": ("operator",), "pegawai": ("pegawai",)}


async def _answer_employee(s: Scope, user) -> Optional[Dict[str, Any]]:
    kq = _kq()
    if s.unstored:
        fields = ", ".join(s.unstored[:-1]) + (" dan " if len(s.unstored) > 1 else "") + s.unstored[-1]
        return {
            "text": (f"Sistem PTP-KPU tidak menyimpan data {fields}, sehingga informasi tersebut tidak tersedia. "
                     "Data pegawai yang tercatat hanya nama, NIP, jabatan, peran (role) dan bagian."),
            "used_database": False,
        }
    conds: List[str] = []
    criteria: List[str] = []
    if s.self_lookup:
        conds.append(f"p.id_pegawai = {int(user.id_pegawai)}")
        criteria.append("akun Anda")
    if s.role:
        conds.append(f"LOWER(p.role) IN ({_in_list(_ROLE_VALUES[s.role])})")
        criteria.append(f"peran (role) {s.role.capitalize()}")
    if s.unit_tokens:
        conds += _like_all("b.nama_bagian", s.unit_tokens)
        criteria.append("bagian " + _quoted(s.unit_tokens))
    if s.own_unit:
        own = getattr(user, "id_bagian", None)
        conds.append(f"p.id_bagian = {int(own)}" if own is not None else "1 = 0")
        criteria.append("bagian Anda")
    if s.position_tokens:
        conds += _like_all("p.jabatan", s.position_tokens)
        criteria.append("jabatan memuat " + _quoted(s.position_tokens))
    if s.name_tokens:
        conds += _like_all("p.nama", s.name_tokens)
        criteria.append("nama \"" + " ".join(t.capitalize() for t in s.name_tokens) + "\"")
    # Inferred words may be a name or a position; either may match.
    soft_conds = [f"(p.nama LIKE '%{t}%' OR p.jabatan LIKE '%{t}%')" for t in s.soft_tokens]
    joins = "FROM pegawai p LEFT JOIN bagian b ON b.id_bagian = p.id_bagian "
    where = " AND ".join(conds + soft_conds)
    where_sql = f"WHERE {where} " if where else ""
    fetched = await _fetch(
        "SELECT p.nama, p.nip, p.jabatan, p.role, COALESCE(b.nama_bagian, '-') AS nama_bagian "
        f"{joins}{where_sql}ORDER BY p.nama ASC", user)
    if fetched is None:
        return None
    rows, more = fetched
    described = "pegawai" + (" dengan " + ", ".join(criteria) if criteria else "")
    near_note = ""
    guessed = list(s.name_tokens or s.soft_tokens)
    if not rows and len(guessed) >= 2 and not (s.role or s.unit_tokens or s.own_unit or s.position_tokens):
        # A name with a typing slip ("budi santso"): the employee whose name holds the most of the
        # words, when exactly one does, is taken and the answer says so.
        found = await _fetch(
            "SELECT p.nama, p.nip, p.jabatan, p.role, COALESCE(b.nama_bagian, '-') AS nama_bagian "
            f"{joins}WHERE " + " OR ".join(f"p.nama LIKE '%{t}%'" for t in guessed) + " ORDER BY p.nama ASC", user, limit=10)
        if found and found[0]:
            def score(r: Dict[str, str]) -> int:
                name = (r.get("nama") or "").lower()
                return sum(1 for t in guessed if t in name or any(_slip(t, w) for w in re.findall(r"[a-z]+", name)))
            ranked = sorted(found[0], key=score, reverse=True)
            top = score(ranked[0])
            if top >= len(guessed) - 1 and top >= 1 and (len(ranked) == 1 or score(ranked[1]) < top):
                rows, more = [ranked[0]], False
                near_note = (f"Tidak ada pegawai bernama persis \"{' '.join(guessed)}\"; nama yang paling mendekati "
                             f"adalah **{kq._escape_md(ranked[0].get('nama'))}**.")
    if not rows:
        if s.soft_tokens:
            return None  # an inferred name or position matched nothing: the reading may be wrong
        return {"text": f"Tidak ditemukan {described} ({_ACCESS_NOTE}).", "used_database": True}
    count = len(rows)
    if more or s.wants == "count":
        agg = await _count(f"{joins}{where_sql}", user)
        if agg is None:
            return None
        count = int(kq._parse_number(agg.get("jumlah")))
    labels = {"jabatan": "jabatan", "nip": "NIP", "role": "peran (role)", "nama_bagian": "bagian"}
    lines: List[str] = []
    if s.wants == "count":
        lines.append(f"Terdapat **{count} {described}**.")
    elif count <= 3 and s.asked:
        lines += [f"**{kq._escape_md(r.get('nama'))}**: "
                  + "; ".join(f"{labels[a]} **{kq._escape_md(r.get(a))}**" for a in s.asked) + "." for r in rows]
    elif s.self_lookup:
        r = rows[0]
        lines.append(f"Akun Anda tercatat atas nama **{kq._escape_md(r.get('nama'))}**: jabatan "
                     f"**{kq._escape_md(r.get('jabatan'))}**; bagian **{kq._escape_md(r.get('nama_bagian'))}**; peran (role) "
                     f"**{kq._escape_md(r.get('role'))}**.")
    else:
        lines.append(f"Terdapat **{count} {described}**.")
    lines += ["", "| Nama | NIP | Jabatan | Peran (Role) | Bagian |", "| --- | --- | --- | --- | --- |"]
    for r in rows:
        lines.append(f"| {kq._escape_md(r.get('nama'))} | {kq._escape_md(r.get('nip'))} | {kq._escape_md(r.get('jabatan'))} | "
                     f"{kq._escape_md(r.get('role'))} | {kq._escape_md(r.get('nama_bagian'))} |")
    if count > len(rows):
        lines += ["", f"*Tabel menampilkan {len(rows)} dari {count} pegawai.*"]
    if near_note:
        lines = [near_note, ""] + lines
    return {"text": "\n".join(lines), "used_database": True}


# ---------------------------------------------------------------------------
# 4. Checks used by kirana_queries
# ---------------------------------------------------------------------------

_NAMED_CODE_RE = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9][A-Za-z0-9.\-]*(?:/[A-Za-z0-9.\-]+){2,}|[A-Z]{2,}(?:-[A-Z0-9]+){2,}|5[1-9]\d{4})(?![\w/-])")


def named_codes(message: str) -> List[str]:
    """Account codes and letter, document or transaction numbers the question mentions."""
    return list(dict.fromkeys(m.group(1) for m in _NAMED_CODE_RE.finditer(message or "")))


def answer_covers_question(message: str, answer_text: str) -> bool:
    """False when a prepared summary does not mention a code or number the question names.

    A general summary that never mentions the account code or the document number the user
    asked about is an answer to another question. It is then not used.
    """
    low = (answer_text or "").lower()
    return all(code.lower() in low for code in named_codes(message))
