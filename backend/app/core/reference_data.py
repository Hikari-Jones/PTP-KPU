"""Official reference (master) data required by the letter and archive screens.

These are not demo records: the outgoing-letter form needs at least one archive
classification code and one letter type to choose from. `ensure_reference_data`
inserts missing rows by code and never changes or deletes existing rows, so it is
safe to run on every install and upgrade.
"""
from sqlalchemy import select

from app.models.schema import Bagian, JenisSurat, KodeKlasifikasiArsip

# 6 Subbagian resmi Sekretariat KPU Provinsi Sulawesi Utara (dipetakan ke 3 Unit Bagian pada form Sign Up)
SUBBAGIAN_KPU = [
    ("BAG-01", "Subbagian SDM dan Partisipasi Masyarakat"),
    ("BAG-02", "Subbagian RENDATIN (Perencanaan, Data dan Informasi)"),
    ("BAG-03", "Subbagian Teknis Penyelenggaraan Pemilu"),
    ("BAG-04", "Subbagian Hukum"),
    ("BAG-05", "Subbagian Umum dan Logistik (UMLOG)"),
    ("BAG-06", "Subbagian Keuangan"),
]

# Tuple format:
# (kode, nama, kategori_utama, retensi_aktif_tahun, retensi_inaktif_tahun, hak_akses,
#  default_nasib_akhir, retensi_aktif_bulan, pemicu_retensi, wajib_arsip_digital_musnah)
# Mengacu pada Keputusan KPU Nomor 1257 Tahun 2024 & Lampiran PKPU Nomor 17 Tahun 2023 (JRA)
KLASIFIKASI_ARSIP = [
    # --- II. SUBSTANTIF: PERSIAPAN, PELAKSANAAN, PENYELESAIAN PEMILU/PEMILIHAN & PAW ---
    (
        "PL.01.1",
        "Persiapan Pemilu & Pembentukan Badan Penyelenggara (BA & SK Penetapan)",
        "Penyelenggaraan Pemilu",
        2, 3, "Internal", "permanen", 0, None, False,
    ),
    (
        "PL.01.2",
        "Seleksi Badan Penyelenggara Adhoc (Pengumuman, Berkas Calon & Hasil Seleksi)",
        "Penyelenggaraan Pemilu",
        1, 3, "Internal", "musnah", 0, None, False,
    ),
    (
        "PL.02.1",
        "Pemutakhiran Data Pemilih — DPS, DPTb & DPT Pemilu (BA & SK Penetapan)",
        "Penyelenggaraan Pemilu",
        2, 3, "Internal", "permanen", 0, None, False,
    ),
    (
        "PL.02.1.a",
        "Pemutakhiran Data Pemilih — DP4 & DPTHP (Musnah)",
        "Penyelenggaraan Pemilu",
        1, 2, "Internal", "musnah", 0, None, False,
    ),
    (
        "PL.02.1.b",
        "Pemutakhiran Data Pemilih Pemilihan — BA DPT & Rekapitulasi Pemilih (Pilkada)",
        "Penyelenggaraan Pemilu",
        5, 2, "Internal", "permanen", 0, None, False,
    ),
    (
        "PL.02.2",
        "Pencalonan & Penetapan Peserta Pemilu/Pemilihan (DCS, DCT, Paslon & SK)",
        "Penyelenggaraan Pemilu",
        3, 2, "Terbatas", "permanen", 0, None, False,
    ),
    (
        "PL.02.2.a",
        "Pendaftaran & Verifikasi Administrasi/Faktual Partai Politik",
        "Penyelenggaraan Pemilu",
        2, 3, "Terbatas", "musnah", 0, None, False,
    ),
    (
        "PL.02.2.b",
        "Pendaftaran & Verifikasi Calon Perseorangan DPD / Berkas Calon DPR-DPRD",
        "Penyelenggaraan Pemilu",
        1, 4, "Terbatas", "musnah", 0, None, False,
    ),
    (
        "PL.02.3",
        "Penetapan Dapil, Jadwal Kampanye & Audit Dana Kampanye",
        "Penyelenggaraan Pemilu",
        2, 3, "Publik", "permanen", 0, None, False,
    ),
    (
        "PL.02.4",
        "Hasil Rekapitulasi Suara (Kab/Kota, Provinsi, Nasional) & Form Hasil Salinan TPS (Pasal 8)",
        "Penyelenggaraan Pemilu",
        2, 0, "Publik", "permanen", 0, None, False,
    ),
    (
        "PL.02.4.a",
        "BA & Sertifikat Penghitungan/Rekapitulasi Suara TPS & PPK (Wajib Arsip Digital — Pasal 7)",
        "Penyelenggaraan Pemilu",
        2, 0, "Internal", "musnah", 0, None, True,
    ),
    (
        "PL.02.4.b",
        "Surat Suara Pemilu & Pemilihan (Terpakai / Tidak Terpakai)",
        "Penyelenggaraan Pemilu",
        0, 0, "Terbatas", "musnah", 1, "1 Bulan Setelah Pengucapan Sumpah/Janji/Pelantikan", False,
    ),
    (
        "PL.02.5",
        "Penetapan Calon Terpilih, Laporan Hasil Pemilu/Pemilihan & PAW",
        "Penyelenggaraan Pemilu",
        3, 2, "Publik", "permanen", 0, None, False,
    ),
    (
        "PL.02.6",
        "Perselisihan Hasil Pemilu/Pemilihan — Surat, Jawaban & Penanganan Sengketa",
        "Penyelenggaraan Pemilu",
        3, 2, "Rahasia", "musnah", 0, None, False,
    ),
    (
        "PL.02.6.a",
        "Salinan Putusan Lembaga Peradilan (PHPU / Sengketa Pemilu & Pemilihan)",
        "Penyelenggaraan Pemilu",
        2, 2, "Publik", "permanen", 0, None, False,
    ),
    # --- I.G, I.H, I.I, I.J & II.A.2: PARTISIPASI, HUMAS, KEPROTOKOLAN, KEPUSTAKAAN & LITBANG ---
    (
        "PP.01.1",
        "Sosialisasi & Pendidikan Pemilih (Masyarakat Umum, Pemula, Perempuan, Disabilitas)",
        "Partisipasi & Humas",
        2, 3, "Publik", "musnah", 0, None, False,
    ),
    (
        "PP.01.2",
        "Pengelolaan Rumah Pintar Pemilu, Master Publikasi, Jurnal & Riset Kepemiluan",
        "Partisipasi & Humas",
        2, 3, "Publik", "permanen", 0, None, False,
    ),
    (
        "PP.06.1",
        "Hubungan Masyarakat, Media Massa & Layanan Informasi Kelembagaan (PPID)",
        "Partisipasi & Humas",
        1, 2, "Publik", "musnah", 0, None, False,
    ),
    (
        "HM.01.1",
        "Dokumentasi & Liputan Kegiatan Pimpinan Tinggi serta Penghargaan",
        "Partisipasi & Humas",
        2, 3, "Publik", "permanen", 0, None, False,
    ),
    (
        "HM.01.2",
        "Keprotokolan, Acara Kedinasan & Pengelolaan Kepustakaan",
        "Partisipasi & Humas",
        2, 2, "Internal", "musnah", 0, None, False,
    ),
    # --- I.K & I.P: KEPEGAWAIAN & DIKLAT ---
    (
        "HR.01.2",
        "Administrasi Pegawai, Surat Tugas, Cuti, Disiplin & Pembinaan Karir",
        "SDM & Kepegawaian",
        1, 2, "Internal", "musnah", 0, "Setelah Pelaksanaan / SK Ditetapkan", False,
    ),
    (
        "SDM.02.1",
        "Berkas Perseorangan ASN (Pensiun/Berhenti) & Pengadaan/Mutasi Pegawai",
        "SDM & Kepegawaian",
        2, 8, "Terbatas", "musnah", 0,
        "2 Tahun Setelah Penetapan Pensiun/Berhenti (Permanen untuk Pejabat Eselon I / Berjasa Nasional)",
        False,
    ),
    (
        "SDM.02.2",
        "Seleksi, PAW, Pengunduran Diri, LHKPN & Berkas Perseorangan Anggota KPU",
        "SDM & Kepegawaian",
        2, 3, "Terbatas", "permanen", 0, "Setelah Diangkat / Pensiun dan Hak dan Kewajiban Berakhir", False,
    ),
    (
        "SDM.03.1",
        "Pendidikan dan Pelatihan (Diklat), Kurikulum & Sertifikasi SDM",
        "SDM & Kepegawaian",
        2, 3, "Internal", "musnah", 0, None, False,
    ),
    # --- I.B & I.F: HUKUM & PERSIDANGAN ---
    (
        "HK.01.1",
        "Keputusan KPU, KPU Provinsi, KPU Kab/Kota & Sekretaris Jenderal/Sekretaris",
        "Hukum",
        2, 3, "Publik", "permanen", 0, None, False,
    ),
    (
        "HK.01.2",
        "Peraturan KPU, Instruksi/Surat Edaran, SOP Instansional & Nota Kesepahaman (MoU)",
        "Hukum",
        2, 3, "Publik", "permanen", 0, "Setelah Tidak Berlaku", False,
    ),
    (
        "HK.02.1",
        "Penyuluhan, Sosialisasi & Pembinaan Hukum",
        "Hukum",
        1, 2, "Internal", "musnah", 0, None, False,
    ),
    (
        "HK.03.1",
        "Advokasi, Bantuan Hukum & Sengketa (PN/PT/PTUN/MA/MK/Bawaslu/DKPP)",
        "Hukum",
        2, 3, "Rahasia", "permanen", 0,
        "2 Tahun Setelah Memperoleh Putusan Berkekuatan Hukum Tetap dan Hak dan Kewajiban Berakhir",
        False,
    ),
    (
        "PS.01.1",
        "Dokumen Persidangan & Rapat (Rakor, Rapat Pimpinan, Rapat Pleno, RDP)",
        "Hukum",
        1, 2, "Internal", "permanen", 0, None, False,
    ),
    # --- I.Q: KEUANGAN ---
    (
        "KU.01.3",
        "Penyusunan RAPBN, APBN, DIPA, POK & Revisinya",
        "Keuangan",
        2, 3, "Internal", "musnah", 0, "2 Tahun Setelah Pemeriksaan (untuk DIPA/POK)", False,
    ),
    (
        "KU.02.1",
        "Dokumen Belanja Beserta Data Pendukung (Invoice, Kwitansi, SPP, BAST)",
        "Keuangan",
        5, 10, "Terbatas", "musnah", 0,
        "5 Tahun Setelah UU Pertanggungjawaban APBN Disahkan dan Tindak Lanjut Hasil Pemeriksaan Telah Selesai",
        False,
    ),
    (
        "KU.02.2",
        "Pelaksanaan Anggaran: SPP-UP/LS, Belanja Pegawai, LPJ, SSP/SSBP & Dana Hibah",
        "Keuangan",
        2, 5, "Terbatas", "musnah", 0,
        "Setelah UU Pertanggungjawaban APBN Disahkan dan Tindak Lanjut Hasil Pemeriksaan Telah Selesai",
        False,
    ),
    (
        "KU.03.1",
        "Laporan Keuangan Tahunan (LRA, Neraca, CaLK, LPE, LO) & Kebijakan Akuntansi",
        "Keuangan",
        1, 5, "Internal", "permanen", 0,
        "1 Tahun Setelah UU Pertanggungjawaban APBN Disahkan dan Tindak Lanjut Hasil Pemeriksaan Telah Selesai",
        False,
    ),
    (
        "KU.03.2",
        "Penyelesaian Kerugian Negara (Tuntutan Perbendaharaan & Tuntutan Ganti Rugi)",
        "Keuangan",
        2, 2, "Rahasia", "permanen", 0,
        "2 Tahun Setelah Mendapatkan Keputusan Berkekuatan Hukum Tetap dan Hak dan Kewajiban Berakhir",
        False,
    ),
    # --- I.A, I.C & I.L: PERENCANAAN, ORGANISASI & TI ---
    (
        "PR.01.1",
        "Renstra, Program Kerja Tahunan Lembaga, Kontrak Kinerja & Laporan Tahunan Lembaga",
        "Perencanaan & Data",
        2, 3, "Internal", "permanen", 0, "2 Tahun Setelah Tidak Berlaku (untuk Renstra)", False,
    ),
    (
        "PR.01.2",
        "Usulan Kegiatan, Laporan Berkala Unit Kerja & Evaluasi Program",
        "Perencanaan & Data",
        2, 3, "Internal", "musnah", 0, None, False,
    ),
    (
        "OT.01.1",
        "Organisasi & Ketatalaksanaan (SOTK, Uraian Jabatan, Peta Proses Bisnis, SOP, ISO)",
        "Perencanaan & Data",
        2, 5, "Internal", "permanen", 0, "Setelah Tidak Berlaku", False,
    ),
    (
        "IT.01.1",
        "Renstra/Masterplan SIM & Dokumentasi Arsitektur TI",
        "Data & Informasi",
        1, 2, "Internal", "permanen", 0, "1 Tahun Setelah Tidak Berlaku", False,
    ),
    (
        "IT.01.2",
        "Dokumentasi Implementasi Aplikasi, Migrasi Data, Hosting & Backup Digital",
        "Data & Informasi",
        1, 3, "Internal", "musnah", 0, "1 Tahun Setelah Diperbaharui (untuk Dokumentasi Implementasi)", False,
    ),
    # --- I.D, I.E, I.M, I.N & I.O: KETATAUSAHAAN, KEARSIPAN, RUMAH TANGGA, PBJ/LPSE & PENGAWASAN ---
    (
        "RT.01.1",
        "Ketatausahaan, Persuratan, Buku Agenda, Layanan & Pemeliharaan Arsip",
        "Umum & Logistik",
        1, 2, "Internal", "musnah", 0, None, False,
    ),
    (
        "RT.01.2",
        "Persetujuan JRA, Pemusnahan Arsip & Penyerahan Arsip Statis",
        "Umum & Logistik",
        2, 3, "Internal", "permanen", 0, "1 Tahun Setelah Diperbaharui (untuk Persetujuan JRA)", False,
    ),
    (
        "RT.02.1",
        "Kerumahtanggaan, Perjalanan Dinas, Pengadaan Barang/Jasa & Penatausahaan BMN",
        "Umum & Logistik",
        2, 3, "Internal", "musnah", 0, "1 Tahun Setelah Barang Tidak Dikuasai (untuk BMN)", False,
    ),
    (
        "PBJ.01.1",
        "Pengadaan Barang/Jasa & LPSE (Kebijakan, SOP, Verifikasi Penyedia & Akun LPSE)",
        "Umum & Logistik",
        2, 3, "Internal", "permanen", 0, None, False,
    ),
    (
        "PW.01.1",
        "Hasil Pengawasan (LHP BPK RI, Inspektorat, Aparat Pemeriksa Fungsional & Audit Charter)",
        "Pengawasan",
        2, 5, "Rahasia", "permanen", 0, "2 Tahun Setelah Tindak Lanjut Hasil Pemeriksaan Selesai", False,
    ),
    (
        "PW.01.2",
        "Rencana Pengawasan, Kertas Kerja Audit/Verifikasi & Evaluasi LAKIP",
        "Pengawasan",
        2, 3, "Terbatas", "musnah", 0, None, False,
    ),
]

# (kode_jenis, nama_jenis, format_nomor)
# Mengacu pada PKPU 2/2021 jo. PKPU 8/2021 tentang Tata Naskah Dinas KPU
JENIS_SURAT = [
    ("SD", "Surat Dinas", "{nomor_urut}/{kode_klasifikasi}-SD/71/{bulan_romawi}/{tahun}"),
    ("ST", "Surat Tugas", "{nomor_urut}/{kode_klasifikasi}-ST/71/{bulan_romawi}/{tahun}"),
    ("ND", "Nota Dinas", "{nomor_urut}/ND-{kode_bagian}/71/{bulan_romawi}/{tahun}"),
    ("Kpt", "Keputusan KPU", "{nomor_urut}/{kode_klasifikasi}-Kpt/71/{tahun}"),
    ("Und", "Surat Undangan", "{nomor_urut}/{kode_klasifikasi}-Und/71/{bulan_romawi}/{tahun}"),
    ("SE", "Surat Edaran", "{nomor_urut}/{kode_klasifikasi}-SE/71/{tahun}"),
    ("BA", "Berita Acara", "{nomor_urut}/{kode_klasifikasi}-BA/71/{bulan_romawi}/{tahun}"),
    ("SKet", "Surat Keterangan", "{nomor_urut}/{kode_klasifikasi}-SKet/71/{bulan_romawi}/{tahun}"),
    ("Peng", "Pengumuman", "{nomor_urut}/{kode_klasifikasi}-Peng/71/{bulan_romawi}/{tahun}"),
    ("SPPD", "Surat Perjalanan Dinas", "{nomor_urut}/{kode_klasifikasi}-SPPD/71/{bulan_romawi}/{tahun}"),
]


async def ensure_reference_data(session) -> tuple[dict, dict]:
    """Insert missing reference rows; return ({kode_klasifikasi: id}, {kode_jenis: id})."""
    klasifikasi, jenis = {}, {}
    for (
        kode,
        nama,
        kategori,
        aktif,
        inaktif,
        akses,
        nasib,
        aktif_bulan,
        pemicu,
        wajib_digital,
    ) in KLASIFIKASI_ARSIP:
        row = await session.scalar(select(KodeKlasifikasiArsip).where(KodeKlasifikasiArsip.kode_klasifikasi == kode))
        if row is None:
            row = KodeKlasifikasiArsip(
                kode_klasifikasi=kode,
                nama_klasifikasi=nama,
                kategori_utama=kategori,
                retensi_aktif_tahun=aktif,
                retensi_aktif_bulan=aktif_bulan,
                retensi_inaktif_tahun=inaktif,
                default_nasib_akhir=nasib,
                pemicu_retensi=pemicu,
                wajib_arsip_digital_musnah=wajib_digital,
                hak_akses=akses,
            )
            session.add(row)
            await session.flush()
        klasifikasi[kode] = row.id_klasifikasi
    for kode, nama, fmt in JENIS_SURAT:
        row = await session.scalar(select(JenisSurat).where(JenisSurat.kode_jenis == kode))
        if row is None:
            row = JenisSurat(kode_jenis=kode, nama_jenis=nama, format_nomor=fmt)
            session.add(row)
            await session.flush()
        jenis[kode] = row.id_jenis_surat
    return klasifikasi, jenis


async def sync_pkpu17_jra_defaults(session) -> int:
    """Align existing official seeded classifications with Lampiran PKPU 17/2023 values.

    Intended to be called explicitly during schema upgrade (`upgrade_operations.py`),
    not on every startup, so future admin customizations are preserved.
    """
    updated = 0
    for (
        kode,
        _nama,
        _kategori,
        aktif,
        inaktif,
        _akses,
        nasib,
        aktif_bulan,
        pemicu,
        wajib_digital,
    ) in KLASIFIKASI_ARSIP:
        row = await session.scalar(select(KodeKlasifikasiArsip).where(KodeKlasifikasiArsip.kode_klasifikasi == kode))
        if row is None:
            continue
        changed = False
        for attr, target in (
            ("retensi_aktif_tahun", aktif),
            ("retensi_aktif_bulan", aktif_bulan),
            ("retensi_inaktif_tahun", inaktif),
            ("default_nasib_akhir", nasib),
            ("pemicu_retensi", pemicu),
            ("wajib_arsip_digital_musnah", wajib_digital),
        ):
            if getattr(row, attr) != target:
                setattr(row, attr, target)
                changed = True
        if changed:
            updated += 1
    await session.flush()
    return updated


async def ensure_subbagian_master(session) -> dict[str, int]:
    """Insert missing official KPU Sulut Subbagian rows (BAG-01..BAG-06) idempotently."""
    bagian_map: dict[str, int] = {}
    for kode, nama in SUBBAGIAN_KPU:
        row = await session.scalar(select(Bagian).where(Bagian.kode_bagian == kode))
        if row is None:
            row = Bagian(kode_bagian=kode, nama_bagian=nama)
            session.add(row)
            await session.flush()
        bagian_map[kode] = row.id_bagian
    return bagian_map
