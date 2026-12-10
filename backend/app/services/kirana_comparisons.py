"""Resolve comparisons with independent operands through KIRANA's scoped SQL runner."""
import re
from datetime import date

from app.services import kirana_plan as kp
from app.services import kirana_doc_rag as rag


def reply(text, source="akun"):
    return {"route": source, "text": text, "used_database": True}


async def select(user, name, columns, filters):
    source = kp.SOURCES[name]
    plan = kp.check_plan(source, kp._plan(columns, filters))
    where = kp._where(source, plan["filters"], await kp.asker_profile(user))
    sql = f"WITH v AS ({source.body}) SELECT {', '.join(columns)} FROM v{where}"
    result = await kp._run(sql, user)
    if not result.get("ok") or result.get("truncated") or len(result["rows"]) >= 40:
        return None
    return result["rows"]


def compare(a, b, ratio=False):
    (left, x), (right, y) = a, b
    text = f"{left} sebesar {kp._rupiah(x)} dan {right} sebesar {kp._rupiah(y)}."
    if ratio:
        if not y:
            return text + " Persentase tidak dapat dihitung karena pembaginya nol."
        return text + f" Persentase {left} terhadap {right} adalah **{100*x/y:.2f}%**.".replace(".", ",", 1)
    if x == y:
        return text + " Keduanya sama besar (selisih Rp 0)."
    return text + f" {left if x > y else right} lebih besar. Selisihnya **{kp._rupiah(abs(x-y))}**."


def quarters(q):
    labels = {"i":1, "ii":2, "iii":3, "iv":4, "pertama":1, "kedua":2, "ketiga":3, "keempat":4}
    return list(dict.fromkeys(labels.get(t, int(t) if t.isdigit() else None) for t in
                re.findall(r"\b(?:triwulan|tw|q)\s*([1-4]|iv|i{1,3}|pertama|kedua|ketiga|keempat)\b", q)))


async def budget(q, user):
    if not re.search(r"\b(?:rpd|pagu|realisasi|transaksi|trx|anggaran|akun|submitted)\b", q):
        return None
    if re.search(r"\b(?:kecuali|selain|antara|sampai|hingga|sejak|per akun|per subbagian)\b", q):
        return None
    year = kp._year_in(q)
    months = {kp._MONTHS[w] for w in re.findall(r"[a-z]+",q) if w in kp._MONTHS}
    if re.search(r"\b\d{1,2} (?:%s)\b" % "|".join(kp._MONTHS),q) or re.search(r"\b(?:minggu|kemarin|hari ini|semester|tahun lalu|triwulan lalu)\b",q):
        return None
    if len(months) > 1 or len(set(re.findall(r"\b20\d\d\b", q))) > 1:
        return None
    scope = []
    codes = re.findall(r"\b\d{6}\b", q)
    if codes:
        scope.extend(("kode_akun", "=", c) for c in codes)
    own = re.search(r"\b(?:akun|subbag(?:ian)?) (?:sy|saya)\b", q)
    if own:
        unit = (await kp.asker_profile(user)).get("subbagian")
        if not unit:
            return None
        scope.append(("subbagian", "=", unit))
    elif re.search(r"\b(?:subbag\w*|umlog|rendatin|teknis|hukum|sdm)\b", q):
        return None
    filters = [("tahun","=",year), *scope]
    if "pagu" in q and re.search(r"\b(?:tidak|belum|tanpa) (?:pernah )?(?:direvisi|revisi)\b", q):
        rows = await select(user, "akun", ["kode_akun","nama_akun","pagu_aktif"], filters+[("jumlah_revisi","=","0")])
        if rows:
            total = sum(kp._num(r["pagu_aktif"]) or 0 for r in rows)
            return reply(f"Akun tanpa revisi pada {year}. Total pagu aktif **{kp._rupiah(total)}**.\n\n"+
                         kp._table(kp.SOURCES["akun"], list(rows[0]), rows, totals=False))
        return None
    if not re.search(r"selisih|beda|kenaikan|penurunan|persentase|rasio|berapa persen|lebih besar", q):
        return None
    ratio = bool(re.search(r"persen|rasio", q))
    period = f"{year}-{next(iter(months)):02}" if months else year
    tx = [("tanggal_transaksi","=",period), *scope]
    status = {"draf":"draf", "draft":"draf", "diajukan":"diajukan", "pengajuan":"diajukan",
              "submitted":"diajukan", "verified":"terverifikasi", "terverifikasi":"terverifikasi",
              "rejected":"ditolak", "ditolak":"ditolak"}
    stages = list(dict.fromkeys(status[w] for w in re.findall(r"\w+", q) if w in status))
    if len(stages)==2 and not re.search(r"belum|bukan|tidak|pagu|rpd|mekanisme|sp2d|spby|triwulan|tanggal|(?:akun )?(?:listrik|komputer|bahan|perjalanan)", q):
        if ratio and not re.search(r"\b(?:terhadap|dibandingkan dengan|dibanding|dari)\b",q):
            return None
        values=[]
        for stage in stages:
            rows = await select(user, "transaksi", ["jumlah"], tx+[("status","=",stage)])
            if not rows:
                return None
            values.append(("Transaksi "+stage, sum(kp._num(r["jumlah"]) or 0 for r in rows)))
        return reply(f"Periode {period}, sesuai hak akses. "+compare(*values, ratio), "transaksi")
    if "pagu blokir" in q and stages==["terverifikasi"] and months and "seluruh akun" in q:
        accounts=await select(user, "akun", ["pagu_blokir"], filters)
        posted=await select(user,"transaksi",["jumlah"],tx+[("status","=","terverifikasi")])
        if accounts and posted:
            return reply(compare((f"Pagu blokir {year}",sum(kp._num(r["pagu_blokir"]) or 0 for r in accounts)),
                                 (f"Realisasi terverifikasi {period}",sum(kp._num(r["jumlah"]) or 0 for r in posted)),ratio))
    qs = quarters(q)
    if not qs or "rpd" not in q or months or ratio:
        return None
    cols=[f"rpd_triwulan_{n}" for n in qs]
    if len(qs)==2 and (own or codes or re.search(r"(?:seluruh|semua) akun",q)):
        rows=await select(user,"akun",cols,filters)
        if rows:
            a,b=[(f"RPD triwulan {n}", sum(kp._num(r[c]) or 0 for r in rows)) for n,c in zip(qs,cols)]
            answer=compare(a,b)
            if re.search(r"di bawah|lebih (?:kecil|rendah)",q):
                answer=("Ya. " if a[1]<b[1] else "Tidak. ")+answer
            return reply(f"Tahun {year}. "+answer)
    if len(qs)==1:
        pair = re.search(r"\bakun ([a-z0-9]+) (?:sm|sama|dan|dengan|vs) ([a-z0-9]+)\b",q)
        if not pair or codes:
            return None
        values=[]
        for name in pair.groups():
            rows=await select(user,"akun",["nama_akun",cols[0]],filters+[("nama_akun","contains",name)])
            if not rows or len(rows)!=1:
                return None
            values.append((rows[0]["nama_akun"],kp._num(rows[0][cols[0]]) or 0))
        if values[0][0]!=values[1][0]:
            return reply(f"RPD triwulan {qs[0]} tahun {year}. "+compare(*values))


async def records(q,user):
    job = re.search(r"\b(?:job(?:nya)?|jabatan(?:nya)?)\s+((?:staf|staff|kepala|operator|admin\w*) [a-z ]+?)(?: itu | terdaftar| siapa| apa|[?,.]|$)",q)
    if job and re.search(r"kode bag|peran|nama|nm lengkap",q) and not re.search(r"\bnip\b|kecuali|selain",q):
        title = re.sub(r"\bsubbag\b","subbagian",job[1].replace("staff ","staf "))
        rows=await select(user,"pegawai",["nama","jabatan","subbagian","kode_bagian","peran_sistem"],[("jabatan","contains",title)])
        if rows:
            return reply(kp._table(kp.SOURCES["pegawai"],list(rows[0]),rows,totals=False),"pegawai")
    if "arsip" in q and "kategori" in q and "klasifikasi" in q and re.search(r"ditetapkan|tertanggal|tanggal dokumen",q):
        span=kp._date_inside(q,q)
        if span and span[0]==span[1]:
            rows=await select(user,"dokumen_arsip",["nama_dokumen","tanggal_dokumen","kode_klasifikasi","kategori"],
                              [("tanggal_dokumen","=",span[0])])
            if rows:
                return reply(kp._table(kp.SOURCES["dokumen_arsip"],list(rows[0]),rows,totals=False),"dokumen_arsip")
    destination=re.search(r"\b(?:bertugas ke |(?:surat|srt) tugas (?:ke )?)([a-z]+)\b",q)
    if destination and re.search(r"\b(?:no|nomor) urut\b",q) and "klas" in q:
        result=await kp._run("SELECT s.nomor_urut AS urutan, k.kode_klasifikasi AS klasifikasi "
                             "FROM surat_tugas st JOIN surat_keluar s ON s.id_surat_keluar=st.id_surat_keluar "
                             "JOIN kode_klasifikasi_arsip k ON k.id_klasifikasi=s.id_klasifikasi "
                             f"WHERE LOWER(st.tempat_tugas) LIKE '%{destination[1]}%'",user)
        if result.get("ok") and len(result["rows"])==1:
            r=result["rows"][0]
            return reply(f"Nomor urut {r['urutan']}, kode klasifikasi {r['klasifikasi']}.","surat_tugas")
    if destination and "legal hold" in q and "unggah" in q and not re.search(r"tidak|belum|tanpa",q):
        result=await kp._run("SELECT DISTINCT pe.nama AS nama, sp.peran_tugas AS peran FROM surat_tugas_pelaksana sp "
                             "JOIN surat_tugas st ON st.id_surat_tugas=sp.id_surat_tugas "
                             "JOIN pegawai pe ON pe.id_pegawai=sp.id_pegawai "
                             "JOIN dokumen_arsip d ON d.id_pegawai=sp.id_pegawai "
                             f"WHERE LOWER(st.tempat_tugas) LIKE '%{destination[1]}%' "
                             "AND d.legal_hold=1 AND COALESCE(d.status_hapus,0)=0",user)
        if result.get("ok") and result["rows"]:
            return reply("Pelaksana yang mengunggah arsip berstatus legal hold:\n"+
                         "\n".join(f"- {kp._md(r['nama'])} ({kp._md(r['peran'])})" for r in result["rows"]),"pelaksana_tugas")


async def documents(q,user):
    if re.search(r"selisih|jarak|berapa hari",q) and re.search(r"rapat|pertemuan",q) and re.search(r"sampai|antara|hingga",q):
        chunks=await rag.retrieve_chunks(q,user=user,top_k=20,min_score=0.0,relative_floor=0.0)
        related=[c for c in chunks if len(set(rag._tokenize(c.doc_title)) & set(rag._tokenize(q)))>=2]
        if len({(c.source_type,c.doc_id) for c in related})==2:
            interval=rag._event_interval(q,related)
            if interval:
                return reply(interval,"kutipan_teks")
    if "profil" in q and re.search(r"surel|e-?mail",q) and "saya" in q:
        return {"route":"pegawai","text":"Alamat surel tidak tersedia dalam data profil pegawai yang dapat dibaca KIRANA.","used_database":False}
    if "kuitansi" in q or ("berita acara" in q and "hasil rapat" in q):
        kind="kuitansi" if "kuitansi" in q else "berita acara"
        if re.search(r"nomor|di mana",q):
            found=[]
            for source,col in (("dokumen_arsip","nama_dokumen"),("surat","perihal")):
                rows=await select(user,source,[col],[(col,"contains",kind)])
                if rows is None:
                    return None
                found.extend(r[col] for r in rows)
            terms=set(rag._tokenize(q))-set(kind.split())
            if not any(terms.intersection(rag._tokenize(title)) for title in found):
                return reply(f"Tidak ditemukan judul arsip atau perihal surat yang cocok dengan {kind} tersebut dalam data yang dapat Anda akses. Nomornya belum dapat dipastikan.","dokumen_arsip")
    note_gap="nota" in q and "revisi" in q and "hari" in q
    if not (note_gap or re.search(r"c\.q\.|harga satuan|tautan|link zoom|wakil ketua|(?:ttd|tanda tangan) siapa",q)):
        return None
    if "undangan" in q:
        title=r"undangan"
    elif "nota" in q:
        title=r"nota|permohonan"
    elif "sop" in q:
        title=r"sop"
    elif "surat tugas" in q:
        # Roles are stored in the assignment table even if the attachment isn't indexed.
        if "wakil ketua" in q:
            place=re.search(r"\b(?:supervisi|ke) ([a-z]+)\b",q)
            if place:
                rows=await select(user,"pelaksana_tugas",["nomor_tugas","nama_pelaksana","peran"],[("tempat","contains",place[1])])
                if rows and len({r["nomor_tugas"] for r in rows})==1:
                    deputy=[r for r in rows if "wakil ketua" in r["peran"].lower()]
                    info=", ".join(kp._md(r["nama_pelaksana"]) for r in deputy) if deputy else "tidak tercatat"
                    return reply(f"Surat tugas {kp._md(rows[0]['nomor_tugas'])}. Wakil ketua {info}. Peran yang tercatat: "+
                                 ", ".join(kp._md(r["peran"]) for r in rows)+".","pelaksana_tugas")
        return None
    else:
        return None
    chunks=await rag.retrieve_chunks(q,user=user,top_k=20,min_score=0.0,relative_floor=0.0)
    prefix=re.search(r"\b(?:undangan|nota|sop) (?:nomor )?(\d+)\b",q)
    matches={}
    for c in chunks:
        if not re.search(title,c.doc_title,re.I):
            continue
        if prefix and c.doc_number.split("/")[0]!=prefix[1]:
            continue
        terms=set(rag._tokenize(q))-{"undangan","nota","sop","permohonan","tahun"}
        if not prefix and not any(t in c.doc_title.lower() for t in terms if len(t)>=3):
            continue
        matches.setdefault((c.source_type,c.doc_id),[]).append(c)
    if len(matches)!=1:
        return None
    parts=sorted(next(iter(matches.values())),key=lambda c:c.chunk_index)
    doc=parts[0]
    content="\n".join(c.text for c in parts)
    src=f"\n\nSumber: {kp._md(doc.doc_title)} ({kp._md(doc.doc_number)})."
    if note_gap:
        codes=set(re.findall(r"\bakun\s+(\d{6})\b",content,re.I))
        if len(codes)==1 and re.fullmatch(r"\d{4}-\d\d-\d\d",doc.doc_date[:10]):
            code=next(iter(codes))
            filters=[("kode_akun","=",code),("tahun","=",doc.doc_date[:4])]
            if "dipa" in q:
                filters.append(("jenis_revisi","=","DIPA"))
            rows=await select(user,"revisi",["tanggal_revisi","nomor_revisi"],filters)
            if rows and len(rows)==1:
                start=date.fromisoformat(doc.doc_date[:10])
                end=date.fromisoformat(rows[0]["tanggal_revisi"][:10])
                return reply(f"Selisihnya **{abs((end-start).days)} hari kalender**. Nota bertanggal {start}, revisi akun {code} ({kp._md(rows[0]['nomor_revisi'])}) bertanggal {end}."+src,"revisi")
    elif "harga satuan" in q and not re.search(r"harga satuan|per (?:buah|unit)|/unit",content,re.I):
        return reply("Harga satuan tidak dirinci dalam kutipan nota yang ditemukan."+src,"kutipan_teks")
    elif re.search(r"tautan|link zoom",q) and not re.search(r"https?://|zoom\.|www\.",content,re.I):
        return reply("Undangan ditemukan, tetapi tautan rapat daring tidak tercantum dalam kutipan yang tersedia."+src,"kutipan_teks")
    elif "c.q." in q or "sop" in q:
        pattern=r"c\.q\.|dilaksanakan|berlangsung|bertempat" if "c.q." in q else r"sejak .*tanda tangan"
        lines=list(dict.fromkeys(x.strip() for x in content.splitlines() if re.search(pattern,x,re.I)))
        if lines:
            return reply("\n".join("- "+kp._md(x) for x in lines)+src,"kutipan_teks")


async def resolve(message,user):
    q=" ".join(message.lower().split())
    for handler in (budget,records,documents):
        try:
            result=await handler(q,user)
        except kp.PlanError:
            return None
        if result:
            return result
