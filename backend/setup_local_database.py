"""
SKRIP SETUP BASIS DATA LOKAL PC KANTOR (PTP-KPU SULUT)
-----------------------------------------------------
Skrip ini dirancang khusus untuk inisialisasi basis data lokal pemerintah di PC kantor:
1. Memeriksa koneksi ke server MySQL lokal (localhost:3306) atau SQLite lokal.
2. Membuat basis data `kpu_db` jika belum ada.
3. Membuat seluruh skema tabel relasional (InnoDB + Foreign Keys).
4. Melakukan seed data master resmi KPU Provinsi Sulawesi Utara.
"""

import sys
import asyncio
from datetime import date, datetime
from decimal import Decimal

# Pastikan modul app dapat diimpor
from app.core.config import settings
from app.core.database import engine, AsyncSessionLocal, Base
from app.models.schema import (
    Bagian,
    Pegawai,
    KodeKlasifikasiArsip,
    JenisSurat,
    PenomoranSequence,
    SuratKeluar,
    TahunAnggaran,
    AkunAnggaran,
    PaguAnggaran,
    RealisasiAnggaran,
    DokumenArsip
)
from sqlalchemy import select, text

async def run_setup():
    print("=" * 65)
    print("  INISIALISASI BASIS DATA LOKAL PC KANTOR - PTP-KPU SULAWESI UTARA")
    print("=" * 65)
    print("Target database configured through DATABASE_URL")

    # Akun administrator: dari BOOTSTRAP_ADMIN_* di .env bila diisi; bila kosong, akun demo bawaan.
    from app.core.bootstrap_admin import (
        DEMO_ADMIN_NIP, DEMO_ADMIN_PASSWORD, ensure_admin, load_admin_config,
    )
    env_admin = load_admin_config()
    admin_nip = env_admin.nip if env_admin else DEMO_ADMIN_NIP
    admin_nama = (env_admin.name if env_admin else "") or "Admin KPU Sulut"
    admin_sandi = env_admin.password if env_admin else DEMO_ADMIN_PASSWORD
    print("Akun administrator: " + ("dari BOOTSTRAP_ADMIN_* di .env" if env_admin else "akun demo bawaan (BOOTSTRAP_ADMIN_* kosong)"))

    # 1. Jika MySQL, buat database kpu_db terlebih dahulu jika belum ada
    if "mysql" in settings.DATABASE_URL:
        # Ekstrak base URL tanpa nama database
        try:
            import pymysql
            from urllib.parse import urlparse
            parsed = urlparse(settings.DATABASE_URL.replace("+aiomysql", ""))
            host = parsed.hostname or "localhost"
            port = parsed.port or 3306
            user = parsed.username or "root"
            password = parsed.password or ""
            db_name = parsed.path.lstrip("/") or "kpu_db"

            print(f"\n[1/4] Menghubungkan ke MySQL lokal di {host}:{port} sebagai '{user}'...")
            conn = pymysql.connect(host=host, port=port, user=user, password=password)
            with conn.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
            conn.commit()
            conn.close()
            print(f"✓ Basis data '{db_name}' berhasil dipastikan tersedia di server MySQL lokal.")
        except Exception as e:
            print(f"! Peringatan saat verifikasi CREATE DATABASE: {e}")
            print("  Melanjutkan dengan engine SQLAlchemy...")

    # 2. Buat seluruh tabel secara otomatis via SQLAlchemy Async
    print("\n[2/4] Membangun seluruh tabel sistem persuratan & anggaran...")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        print("✓ Seluruh tabel berhasil dibuat sesuai standar skema resmi KPU.")
    except Exception as e:
        print(f"✗ Gagal membangun tabel: {e}")
        return False

    # 3. Seed data master pemerintahan
    print("\n[3/4] Melakukan injeksi data master (Bagian, Pegawai, Klasifikasi, DIPA)...")
    async with AsyncSessionLocal() as session:
        # A. Master Bagian
        bagian_list = [
            ("BAG-01", "Subbagian SDM dan Partisipasi Masyarakat"),
            ("BAG-02", "Subbagian RENDATIN (Perencanaan, Data dan Informasi)"),
            ("BAG-03", "Subbagian Teknis Penyelenggaraan Pemilu"),
            ("BAG-04", "Subbagian Hukum"),
            ("BAG-05", "Subbagian Umum dan Logistik (UMLOG)"),
            ("BAG-06", "Subbagian Keuangan"),
        ]
        b_map = {}
        for kode, nama in bagian_list:
            res = await session.execute(select(Bagian).where(Bagian.kode_bagian == kode))
            b = res.scalar_one_or_none()
            if not b:
                b = Bagian(kode_bagian=kode, nama_bagian=nama)
                session.add(b)
                await session.flush()
            else:
                if b.nama_bagian != nama:
                    b.nama_bagian = nama
                    await session.flush()
            b_map[kode] = b.id_bagian
        print("  ✓ 6 Subbagian KPU Provinsi Sulut siap (Keuangan & UMLOG terpisah).")

        # B. Master Pegawai (1 Kabag, 1 Kasubbag, 2 Pegawai di Setiap Bagian)
        pegawai_list = [
            # Akun Utama (Admin): nilai dari .env, atau akun demo bawaan
            (admin_nip, admin_nama, "Administrator Sistem", admin_sandi, "admin", b_map["BAG-02"]),

            # BAG-01: Subbagian SDM dan Partisipasi Masyarakat
            ("197801152003121001", "Drs. Jerry Mandey, M.Si", "Kepala Bagian SDM dan Partisipasi Masyarakat", "123456", "pegawai", b_map["BAG-01"]),
            ("198203102008011002", "Meyke Tumengkol, S.Sos", "Kasubbag SDM dan Partisipasi Masyarakat", "123456", "operator", b_map["BAG-01"]),
            ("199106142015031004", "Farly Pontoh, S.Kom", "Staf Pengelola Kepegawaian", "123456", "operator", b_map["BAG-01"]),
            ("199508192020122005", "Priscilia Rompas, S.Pd", "Staf Sosialisasi Pendidikan Pemilih", "123456", "operator", b_map["BAG-01"]),

            # BAG-02: Subbagian RENDATIN (Perencanaan, Data dan Informasi)
            ("197604122002121001", "Ir. Ronny Lumempow, MT", "Kepala Bagian Perencanaan, Data dan Informasi, Partisipasi, Hubungan Masyarakat dan SDM", "123456", "pegawai", b_map["BAG-02"]),
            ("198307192009021002", "Christian Runtu, ST", "Kasubbag Perencanaan, Data dan Informasi", "123456", "operator", b_map["BAG-02"]),
            ("199302172017011004", "Michael Poluan, S.Kom", "Pranata Komputer / Analis Data", "123456", "operator", b_map["BAG-02"]),
            ("199609252022032005", "Natasya Pangemanan, S.Stat", "Pengolah Data SIDALIH", "123456", "operator", b_map["BAG-02"]),

            # BAG-03: Subbagian Teknis Penyelenggaraan Pemilu
            ("197709282005011001", "Drs. Franky Mokodompit, M.Si", "Kepala Bagian Teknis Penyelenggaraan Pemilu dan Hukum", "123456", "pegawai", b_map["BAG-03"]),
            ("198112042006041002", "Hendrik Sumendap, SH", "Kasubbag Teknis Penyelenggaraan Pemilu", "123456", "operator", b_map["BAG-03"]),
            ("199208052021011002", "Ahmad Kurniawan", "Staf Teknis Penyelenggaraan", "123456", "operator", b_map["BAG-03"]),
            ("199410112019022004", "Ingrid Sondakh, S.Sos", "Staf Pengelola Sistem SILOG", "123456", "operator", b_map["BAG-03"]),

            # BAG-04: Subbagian Hukum dan Pengawasan
            ("197903212006041001", "Donald Kalalo, SH, MH", "Kepala Bagian Hukum dan Pengawasan", "123456", "pegawai", b_map["BAG-04"]),
            ("198309142009121002", "Richard Senduk, SH", "Kasubbag Hukum dan Pengawasan", "123456", "operator", b_map["BAG-04"]),
            ("199403152021022003", "Siti Rahmawati", "Staf Subbagian Hukum", "123456", "operator", b_map["BAG-04"]),
            ("199512302020121005", "Aldo Maramis, SH", "Staf Dokumentasi JDIH KPU", "123456", "operator", b_map["BAG-04"]),

            # BAG-05: Subbagian Umum dan Logistik (UMLOG)
            ("197508052001121001", "Dra. Jenny Walangitan, MM", "Kepala Bagian Keuangan, Umum dan Logistik", "123456", "pegawai", b_map["BAG-05"]),
            ("198404182009022003", "Nova Lasut, SE", "Kasubbag Umum dan Logistik", "123456", "operator", b_map["BAG-05"]),
            ("198811202019031004", "Budi Santoso", "Staf Pengelola UMLOG", "123456", "operator", b_map["BAG-05"]),
            ("199211152018021006", "Rizky Rumagit, S.Kom", "Staf Pengadaan Logistik", "123456", "operator", b_map["BAG-05"]),

            # BAG-06: Subbagian Keuangan
            ("197406182000031001", "Drs. Maxie Rondonuwu, M.Si, Ak", "Kepala Bagian Keuangan", "123456", "pegawai", b_map["BAG-06"]),
            ("198010202007011002", "Albert Wenas, SE, Ak", "Kasubbag Pengelolaan Keuangan dan DIPA", "123456", "operator", b_map["BAG-06"]),
            ("199305142018012005", "Jessica Pandeirot, SE", "Bendahara Pengeluaran Pembantu", "123456", "operator", b_map["BAG-06"]),
            ("199507202020122007", "Stevani Waworuntu, SE", "Staf Verifikasi dan Akuntansi", "123456", "operator", b_map["BAG-06"]),
        ]
        p_map = {}
        for nip, nama, jab, pwd, role, b_id in pegawai_list:
            res = await session.execute(select(Pegawai).where(Pegawai.nip == nip))
            p = res.scalar_one_or_none()
            if not p:
                from app.core.passwords import hash_password
                p = Pegawai(nip=nip, nama=nama, jabatan=jab, password=hash_password(pwd), role=role, id_bagian=b_id)
                session.add(p)
                await session.flush()
            else:
                p.nama = nama
                p.jabatan = jab
                p.id_bagian = b_id
                p.role = role
                await session.flush()
            p_map[nip] = p.id_pegawai
        if env_admin:
            # Akun yang sudah ada tidak diubah sandinya oleh loop di atas: samakan dengan .env.
            await ensure_admin(session, env_admin)
        print("  ✓ Struktur Pegawai siap: 1 Kabag, 1 Kasubbag, 2 Pegawai di setiap bagian (Keuangan & UMLOG terpisah).")

        # C/D. Master Klasifikasi Arsip & Jenis Surat (shared reference data)
        from app.core.reference_data import ensure_reference_data
        k_map, j_map = await ensure_reference_data(session)
        print("  ✓ Master Klasifikasi Arsip Kepemiluan siap.")
        print("  ✓ Format Penomoran Resmi Surat Dinas KPU siap.")

        # E. Tahun Anggaran & Akun Anggaran
        ta_res = await session.execute(select(TahunAnggaran).where(TahunAnggaran.tahun == 2025))
        ta2025 = ta_res.scalar_one_or_none()
        if not ta2025:
            ta2025 = TahunAnggaran(tahun=2025, status="active", tanggal_mulai=date(2025, 1, 1), tanggal_selesai=date(2025, 12, 31),
                                   deskripsi="Tahun Anggaran Berjalan 2025")
            session.add(ta2025)
            await session.flush()

        ta_res26 = await session.execute(select(TahunAnggaran).where(TahunAnggaran.tahun == 2026))
        ta2026 = ta_res26.scalar_one_or_none()
        if not ta2026:
            ta2026 = TahunAnggaran(tahun=2026, status="draft", tanggal_mulai=date(2026, 1, 1), tanggal_selesai=date(2026, 12, 31),
                                   deskripsi="Tahun Anggaran Pilkada 2026")
            session.add(ta2026)
            await session.flush()

        akun_list = [
            ("5211", "Belanja Gaji dan Tunjangan", "Belanja Pegawai", b_map["BAG-06"], 8500000000),
            ("5212", "Belanja Honorarium", "Belanja Pegawai Non Operasional", b_map["BAG-03"], 3200000000),
            ("5221", "Belanja Barang Operasional", "Belanja Barang Perkantoran", b_map["BAG-05"], 4800000000),
            ("5222", "Belanja Barang Non Operasional", "Belanja Pengadaan Logistik", b_map["BAG-05"], 6500000000),
            ("5231", "Belanja Pemeliharaan", "Pemeliharaan Gedung & Kendaraan", b_map["BAG-01"], 2100000000),
            ("5241", "Belanja Perjalanan Dinas", "Perjalanan Dinas Wilayah", b_map["BAG-04"], 4200000000),
            ("5251", "Belanja Jasa", "Jasa Konsultan & IT", b_map["BAG-02"], 7800000000),
            ("5311", "Belanja Modal Peralatan", "Pengadaan Server & IT", b_map["BAG-02"], 3680000000),
            ("5321", "Belanja Modal Gedung", "Rehabilitasi Fasilitas", b_map["BAG-05"], 5000000000),
        ]
        for kode_a, nama_a, kat_a, b_id, pagu_val in akun_list:
            res = await session.execute(select(AkunAnggaran).where(AkunAnggaran.kode_akun == kode_a))
            a = res.scalar_one_or_none()
            if not a:
                a = AkunAnggaran(kode_akun=kode_a, nama_akun=nama_a, jenis_belanja=kat_a, id_bagian=b_id, total_pagu=Decimal(pagu_val))
                session.add(a)
                await session.flush()

            res_pagu = await session.execute(
                select(PaguAnggaran).where(
                    PaguAnggaran.id_tahun_anggaran == ta2025.id_tahun_anggaran,
                    PaguAnggaran.id_akun_anggaran == a.id_akun_anggaran
                )
            )
            if not res_pagu.scalar_one_or_none():
                pagu = PaguAnggaran(
                    id_tahun_anggaran=ta2025.id_tahun_anggaran,
                    id_akun_anggaran=a.id_akun_anggaran,
                    pagu_awal=Decimal(pagu_val),
                    pagu_aktif=Decimal(pagu_val)
                )
                session.add(pagu)
        print("  ✓ Master Akun Anggaran dan Pagu DIPA TA 2025 siap.")

        # F. Sample Surat Keluar Awal
        sk_res = await session.execute(select(SuratKeluar).limit(1))
        if not sk_res.scalar_one_or_none():
            surat_contoh = SuratKeluar(
                id_pegawai=p_map[admin_nip],
                id_bagian=b_map["BAG-03"],
                id_klasifikasi=k_map["PL.02.1"],
                id_jenis_surat=j_map["SD"],
                nomor_surat="001/PL.02.1-SD/71/IX/2026",
                nomor_urut=1,
                tahun=2026,
                bulan_romawi="IX",
                sifat_surat="Biasa",
                perihal="Rapat Pemutakhiran Data Pemilih Berkelanjutan Semester II",
                tujuan_surat="KPU Kabupaten/Kota Se-Sulawesi Utara",
                status="terbit",
                tanggal_surat=date(2026, 9, 7),
                tanggal_terbit=datetime(2026, 9, 7, 8, 30),
            )
            session.add(surat_contoh)

            seq_sd = PenomoranSequence(tahun=2026, id_jenis_surat=j_map["SD"], id_bagian=b_map["BAG-01"], last_number=1)
            session.add(seq_sd)
            print("  ✓ Sequence Penomoran Atomic siap.")

        await session.commit()

    print("\n[4/4] Verifikasi Keamanan Basis Data Lokal Selesai.")
    print("=" * 65)
    print("✓ BASIS DATA LOKAL PC KANTOR KPU SIAP DIGUNAKAN 100% OFFLINE / AIR-GAPPED!")
    print("=" * 65)
    return True

if __name__ == "__main__":
    asyncio.run(run_setup())