import { useState, useEffect } from "react"
import { CheckCircle2, FileText, Upload, Sparkles, Loader2, AlertCircle, X } from "lucide-react"
import { Card, CardContent } from "../ui/card"
import { Button } from "../ui/button"
import { Input } from "../ui/input"
import { CharLimit } from "../ui/CharLimit"
import { ReadOnlyFieldset } from "../ui/read-only"
import { useAuth } from "../../context/AuthContext"
import {
  paguAnggaranApi,
  realisasiAnggaranApi,
  tahunAnggaranApi,
  filesApi,
  MAX_UPLOAD_SIZE_MB,
  MAX_UPLOAD_SIZE_BYTES,
  ALLOWED_UPLOAD_ACCEPT,
} from "../../../services/api"
import {
  formatCurrencyInput,
  formatRupiah,
  parseCurrencyValue,
  sanitizeCurrencyInput,
} from "../../../utils/currency"
import type { PaguAnggaranResponse, TahunAnggaranResponse, FileUploadResponse } from "./types"

export function InputRealisasiView({ theme }: { theme: "light" | "dark" }) {
  const isDark = theme === "dark"
  const readOnly = !useAuth().canEdit("anggaran")

  const [activeTahun, setActiveTahun] = useState<TahunAnggaranResponse | null>(null)
  const [paguList, setPaguList] = useState<PaguAnggaranResponse[]>([])
  const [selectedPaguId, setSelectedPaguId] = useState<number | null>(null)

  const [tanggal, setTanggal] = useState(new Date().toLocaleDateString("en-CA"))
  const [nomorDokumen, setNomorDokumen] = useState(
    ""
  )
  const [uraian, setUraian] = useState("")
  const [jumlah, setJumlah] = useState("")
  const [mekanismeBayar, setMekanismeBayar] = useState<"UP" | "TUP" | "GUP" | "LS">("LS")
  const [jenisDokumenBayar, setJenisDokumenBayar] = useState<"SPBy" | "SPP" | "SPM" | "SP2D" | "Kuitansi">("SP2D")
  const [nomorSp2d, setNomorSp2d] = useState("")
  const [penerimaPembayaran, setPenerimaPembayaran] = useState("")
  const [potonganPajak, setPotonganPajak] = useState("")

  const handleJumlahChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setJumlah(sanitizeCurrencyInput(e.target.value))
  }
  const [periode, setPeriode] = useState(new Date().toLocaleDateString("id-ID", { month: "long", year: "numeric" }))
  const [fileName, setFileName] = useState("")
  const [selectedFile, setSelectedFile] = useState<File | null>(null)
  const [uploadedFileData, setUploadedFileData] = useState<FileUploadResponse | null>(null)
  const [isUploading, setIsUploading] = useState<boolean>(false)
  const [uploadError, setUploadError] = useState<string | null>(null)

  const [loading, setLoading] = useState<boolean>(true)
  const [isSubmitting, setIsSubmitting] = useState<boolean>(false)
  const [message, setMessage] = useState<{ type: "success" | "error"; text: string } | null>(null)

  // Fetch active Tahun Anggaran and Paguary from backend
  useEffect(() => {
    let isMounted = true
    const initData = async () => {
      setLoading(true)
      try {
        const taRes = await tahunAnggaranApi.getAll({ status: "active", limit: 1 })
        // Fall back to scanning all years if the status filter finds nothing (e.g. legacy labels).
        let active = taRes.items[0] || null
        if (!active) {
          const all = await tahunAnggaranApi.getAll({ limit: 100 }).catch(() => ({ total: 0, items: [] as typeof taRes.items }))
          active = all.items.find((t) => ["active", "aktif"].includes(String(t.status).trim().toLowerCase())) || null
        }
        if (!isMounted) return
        setActiveTahun(active)

        if (active) {
          const paguRes = await paguAnggaranApi.getAll({
            id_tahun_anggaran: active.id_tahun_anggaran,
            limit: 500,
          })
          if (!isMounted) return
          setPaguList(paguRes.items)
          if (paguRes.items.length > 0) {
            setSelectedPaguId(paguRes.items[0].id_pagu)
          }
        }
      } catch (err: any) {
        if (isMounted) {
          setMessage({
            type: "error",
            text: err.message || "Gagal memuat alokasi pagu anggaran aktif dari server",
          })
        }
      } finally {
        if (isMounted) setLoading(false)
      }
    }

    initData()
    return () => {
      isMounted = false
    }
  }, [])

  const selectedPagu = paguList.find((p) => p.id_pagu === selectedPaguId)
  const remaining = selectedPagu ? Number(selectedPagu.sisa_anggaran) || 0 : 0
  const numericAmount = parseCurrencyValue(jumlah)
  const numericPajak = parseCurrencyValue(potonganPajak)
  const numericNetto = Math.max(0, numericAmount - numericPajak)
  const isOverBudget = Boolean(selectedPagu && numericAmount > remaining)

  const inputClass = `w-full rounded-xl border px-3 py-2.5 text-xs font-semibold outline-none transition-colors ${
    isDark
      ? "bg-[#0f172a] border-white/10 text-white placeholder:text-slate-500 focus:border-red-500"
      : "bg-white border-slate-300 text-slate-900 placeholder:text-slate-400 focus:border-red-500"
  }`

  const handleFileSelect = async (e: React.ChangeEvent<HTMLInputElement>) => {
    setUploadError(null)
    if (!e.target.files || !e.target.files[0]) return

    const file = e.target.files[0]
    const allowed = [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".jpg", ".jpeg", ".png"]
    const ext = "." + file.name.split(".").pop()?.toLowerCase()

    if (!allowed.includes(ext)) {
      setUploadError("Format berkas tidak didukung. Harap pilih PDF, Word, Excel, CSV, atau Gambar.")
      return
    }

    if (file.size > MAX_UPLOAD_SIZE_BYTES) {
      setUploadError(`Ukuran berkas melebihi batas maksimal ${MAX_UPLOAD_SIZE_MB} MB.`)
      e.target.value = ""
      return
    }

    // Replacing the file: discard the previous, now unused, upload.
    if (uploadedFileData) void filesApi.discard(uploadedFileData.file_id)
    setUploadedFileData(null)
    setSelectedFile(file)
    setFileName(file.name)
    setIsUploading(true)

    try {
      const uploadRes = await filesApi.upload(file, "realisasi")
      setUploadedFileData(uploadRes)
    } catch (err: any) {
      setUploadError(err.message || "Gagal mengunggah berkas ke server.")
    } finally {
      setIsUploading(false)
    }
  }

  const handleHapusFile = () => {
    // The upload is not referenced by any transaction yet; remove it from the server.
    if (uploadedFileData) void filesApi.discard(uploadedFileData.file_id)
    setSelectedFile(null)
    setFileName("")
    setUploadedFileData(null)
    setUploadError(null)
  }

  const handleSimpanDraft = async () => {
    setMessage(null)

    if (isUploading) {
      setMessage({ type: "error", text: "Mohon tunggu hingga proses unggah berkas selesai." })
      return
    }

    if (uploadError) {
      setMessage({ type: "error", text: "Unggah berkas gagal. Harap perbaiki atau hapus berkas sebelum menyimpan." })
      return
    }

    if (!selectedPaguId) {
      setMessage({ type: "error", text: "Silakan pilih Pagu Anggaran terlebih dahulu." })
      return
    }

    if (!tanggal || !nomorDokumen.trim() || !uraian.trim() || numericAmount <= 0) {
      setMessage({ type: "error", text: "Lengkapi seluruh kolom formulir transaksi sebelum menyimpan realisasi." })
      return
    }

    if (isOverBudget) {
      setMessage({ type: "error", text: "Jumlah realisasi melebihi sisa anggaran pagu yang dipilih." })
      return
    }

    if (numericPajak >= numericAmount) {
      setMessage({ type: "error", text: "Potongan pajak harus lebih kecil dari nominal bruto realisasi." })
      return
    }

    setIsSubmitting(true)
    try {
      const res = await realisasiAnggaranApi.createDraft({
        id_pagu: selectedPaguId,
        tanggal_transaksi: tanggal,
        nomor_dokumen: nomorDokumen.trim(),
        uraian_kegiatan: uraian.trim(),
        jumlah_realisasi: numericAmount,
        mekanisme_bayar: mekanismeBayar,
        jenis_dokumen_bayar: jenisDokumenBayar,
        nomor_sp2d: nomorSp2d.trim() || null,
        penerima_pembayaran: penerimaPembayaran.trim() || null,
        potongan_pajak: numericPajak,
        periode,
        bukti_file_path: uploadedFileData ? `/api/v1/files/${uploadedFileData.file_id}` : null,
        bukti_file_nama: uploadedFileData ? uploadedFileData.filename : null,
        bukti_file_ukuran: uploadedFileData ? uploadedFileData.size : null,
        bukti_file_mime: uploadedFileData ? uploadedFileData.mime_type : null,
      })

      setMessage({
        type: "success",
        text: `Draft realisasi ${res.nomor_dokumen} berhasil disimpan (Status: ${res.status}). Ajukan transaksi pada menu Daftar Transaksi untuk pemeriksaan terpisah.`,
      })

      // Reset form
      setNomorDokumen("")
      setUraian("")
      setJumlah("")
      setNomorSp2d("")
      setPenerimaPembayaran("")
      setPotonganPajak("")
      setFileName("")
      setSelectedFile(null)
      setUploadedFileData(null)
      setUploadError(null)

      // Reload pagu to update remaining budget
      if (activeTahun) {
        const paguRes = await paguAnggaranApi.getAll({
          id_tahun_anggaran: activeTahun.id_tahun_anggaran,
          limit: 500,
        })
        setPaguList(paguRes.items)
      }
    } catch (err: any) {
      setMessage({
        type: "error",
        text: err.message || "Gagal memproses realisasi anggaran pada server",
      })
    } finally {
      setIsSubmitting(false)
    }
  }

  return (
    <div className="space-y-6 animate-in fade-in duration-200">
      <div>
        <p className="mb-1 text-[10px] font-bold uppercase tracking-[0.18em] text-red-600 dark:text-red-400">
          Realisasi Anggaran
        </p>
        <h1 className={`m-0 text-xl font-bold tracking-tight ${isDark ? "text-white" : "text-black"}`}>
          Input Transaksi
        </h1>
        <p className={`mt-1 text-xs font-medium ${isDark ? "text-gray-300" : "text-slate-700"}`}>
          Draft → Pengajuan → Pemeriksaan terpisah • TA {activeTahun?.tahun ?? "Aktif"}
        </p>
      </div>

      <ReadOnlyFieldset readOnly={readOnly}>
      <Card
        className={`overflow-hidden rounded-2xl border shadow-lg ${
          isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white border-slate-200"
        } backdrop-blur-md`}
      >
        <CardContent className="p-6 sm:p-7 space-y-6 text-xs">
          {message && (
            <div
              className={`p-3.5 rounded-xl border flex items-center gap-2 text-xs font-semibold ${
                message.type === "success"
                  ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-600 dark:text-emerald-400"
                  : "bg-red-500/10 border-red-500/30 text-red-600 dark:text-red-400"
              }`}
            >
              {message.type === "success" ? (
                <CheckCircle2 className="w-4 h-4 shrink-0" />
              ) : (
                <AlertCircle className="w-4 h-4 shrink-0" />
              )}
              <span>{message.text}</span>
            </div>
          )}

          {/* Baris 1: Tanggal Transaksi & Nomor Dokumen */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
            <div className="space-y-1.5">
              <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                Tanggal Transaksi <span className="text-red-500">*</span>
              </label>
              <Input
                type="date"
                value={tanggal}
                onChange={(e) => setTanggal(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Nomor Dokumen / SPD <span className="text-red-500">*</span>
                </label>
                <CharLimit value={nomorDokumen} max={100} />
              </div>
              <Input
                type="text"
                maxLength={100}
                placeholder="Contoh: 001/SPD/KPU-SULUT/XI/2026"
                value={nomorDokumen}
                onChange={(e) => setNomorDokumen(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>
          </div>

          {/* Baris 2: Alokasi Pagu Anggaran & Periode Anggaran */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
            <div className="space-y-1.5">
              <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                Pilih Alokasi Pagu Anggaran <span className="text-red-500">*</span>
              </label>
              {loading ? (
                <div className="p-2.5 text-xs text-slate-500 flex items-center gap-2">
                  <Loader2 className="w-4 h-4 animate-spin text-red-500" />
                  <span>Memuat daftar pagu aktif...</span>
                </div>
              ) : paguList.length === 0 ? (
                <div className="p-2.5 text-xs text-red-500 font-semibold border rounded-xl border-red-500/20 bg-red-500/5">
                  Tidak ada pagu aktif ditemukan. Pastikan Tahun Anggaran aktif telah memiliki alokasi Pagu.
                </div>
              ) : (
                <select
                  value={selectedPaguId ?? ""}
                  onChange={(e) => setSelectedPaguId(Number(e.target.value))}
                  disabled={isSubmitting}
                  className={`${inputClass} font-mono cursor-pointer`}
                >
                  {paguList.map((p) => (
                    <option key={p.id_pagu} value={p.id_pagu}>
                      {p.kode_akun} - {p.nama_akun} ({p.nama_bagian || "Umum"}) — Sisa: {formatRupiah(Number(p.sisa_anggaran) || 0)}
                    </option>
                  ))}
                </select>
              )}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Periode Anggaran <span className="text-red-500">*</span>
                </label>
                <CharLimit value={periode} max={100} />
              </div>
              <Input
                type="text"
                maxLength={100}
                value={periode}
                onChange={(e) => setPeriode(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>
          </div>

          {selectedPagu && (
            <div className={`p-4 rounded-xl border flex flex-col sm:flex-row sm:items-center justify-between gap-3 ${
              isDark ? "bg-[#11192b] border-red-600/30" : "bg-red-50/50 border-red-200"
            }`}>
              <div>
                <p className="text-[10px] uppercase font-bold text-red-600 dark:text-red-400">Informasi Pagu Terpilih</p>
                <p className="font-bold text-sm my-0.5">{selectedPagu.nama_akun}</p>
                <span className="text-[11px] text-slate-400">Bagian: {selectedPagu.nama_bagian || "Umum"}</span>
              </div>
              <div className="sm:text-right">
                <p className="text-[11px] text-slate-500">Pagu Aktif: {formatRupiah(Number(selectedPagu.pagu_aktif) || 0)}</p>
                <p className="text-sm font-black text-red-600 dark:text-red-400">
                  Sisa: {formatRupiah(remaining)}
                </p>
              </div>
            </div>
          )}

          {/* Baris 3: Uraian Transaksi Belanja & Nominal Realisasi */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Uraian Transaksi Belanja <span className="text-red-500">*</span>
                </label>
                <CharLimit value={uraian} max={1000} />
              </div>
              <Input
                type="text"
                maxLength={1000}
                placeholder="Contoh: Belanja Operasional Rapat Evaluasi Anggaran"
                value={uraian}
                onChange={(e) => setUraian(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Nominal Realisasi (Rp) <span className="text-red-500">*</span>
                </label>
                <div className="flex items-center gap-2">
                  {isOverBudget && (
                    <span className="text-[10px] font-bold text-red-600 dark:text-red-400 animate-pulse">
                      Nominal melebihi sisa anggaran!
                    </span>
                  )}
                  <CharLimit value={formatCurrencyInput(jumlah)} max={22} />
                </div>
              </div>
              <Input
                type="text"
                inputMode="decimal"
                maxLength={22}
                placeholder="0"
                value={formatCurrencyInput(jumlah)}
                onChange={handleJumlahChange}
                disabled={isSubmitting}
                className={`${inputClass} font-mono ${isOverBudget ? "border-red-500 text-red-500" : ""}`}
              />
            </div>
          </div>

          {/* Baris 3b: Mekanisme Pembayaran, Rantai Dokumen & Pajak (PMK 62/2023) */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
            <div className="space-y-1.5">
              <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                Mekanisme Bayar
              </label>
              <select
                value={mekanismeBayar}
                onChange={(e) => setMekanismeBayar(e.target.value as "UP" | "TUP" | "GUP" | "LS")}
                disabled={isSubmitting}
                className={inputClass}
              >
                <option value="LS">LS (Langsung)</option>
                <option value="UP">UP (Uang Persediaan)</option>
                <option value="TUP">TUP (Tambahan UP)</option>
                <option value="GUP">GUP (Ganti UP)</option>
              </select>
            </div>
            <div className="space-y-1.5">
              <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                Jenis Dokumen
              </label>
              <select
                value={jenisDokumenBayar}
                onChange={(e) => setJenisDokumenBayar(e.target.value as "SPBy" | "SPP" | "SPM" | "SP2D" | "Kuitansi")}
                disabled={isSubmitting}
                className={inputClass}
              >
                <option value="SP2D">SP2D</option>
                <option value="SPM">SPM</option>
                <option value="SPP">SPP</option>
                <option value="SPBy">SPBy</option>
                <option value="Kuitansi">Kuitansi</option>
              </select>
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Nomor SP2D (Opsional)
                </label>
                <CharLimit value={nomorSp2d} max={100} />
              </div>
              <Input
                type="text"
                maxLength={100}
                placeholder="No. SP2D KPPN"
                value={nomorSp2d}
                onChange={(e) => setNomorSp2d(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Penerima / Rekanan
                </label>
                <CharLimit value={penerimaPembayaran} max={255} />
              </div>
              <Input
                type="text"
                maxLength={255}
                placeholder="Nama penyedia / bendahara"
                value={penerimaPembayaran}
                onChange={(e) => setPenerimaPembayaran(e.target.value)}
                disabled={isSubmitting}
                className={inputClass}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                  Potongan Pajak (Rp)
                </label>
                <CharLimit value={formatCurrencyInput(potonganPajak)} max={22} />
              </div>
              <Input
                type="text"
                inputMode="decimal"
                maxLength={22}
                placeholder="0"
                value={formatCurrencyInput(potonganPajak)}
                onChange={(e) => setPotonganPajak(sanitizeCurrencyInput(e.target.value))}
                disabled={isSubmitting}
                className={`${inputClass} font-mono`}
              />
              {numericAmount > 0 && (
                <p className="text-[10px] font-bold text-slate-500">
                  Netto dibayarkan: {formatRupiah(numericNetto)}
                </p>
              )}
            </div>
          </div>

          {/* Baris 4: Lampiran Bukti Transaksi */}
          <div className="space-y-1.5 pt-1">
            <div className="flex items-center justify-between gap-2">
              <label className={`font-bold block ${isDark ? "text-gray-200" : "text-slate-800"}`}>
                Lampiran Bukti Transaksi (Kuitansi / SPJ / Nota)
              </label>
              <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-400">
                Maks. {MAX_UPLOAD_SIZE_MB} MB
              </span>
            </div>
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-3">
                <input
                  type="file"
                  id="input-bukti-file"
                  className="hidden"
                  accept={ALLOWED_UPLOAD_ACCEPT}
                  onChange={handleFileSelect}
                  disabled={isSubmitting || isUploading}
                />
                <label
                  htmlFor="input-bukti-file"
                  className={`px-3.5 py-2 rounded-xl border flex items-center gap-2 font-bold text-xs cursor-pointer transition-all active:scale-95 shadow-2xs ${
                    isDark
                      ? "bg-[#0f172a] border-white/10 hover:bg-slate-800 text-slate-200"
                      : "bg-slate-50 border-slate-300 hover:bg-slate-100 text-slate-700"
                  }`}
                >
                  {isUploading ? (
                    <Loader2 className="w-4 h-4 animate-spin text-red-500" />
                  ) : (
                    <Upload className="w-4 h-4 text-red-500" />
                  )}
                  <span>{isUploading ? "Mengunggah..." : "Pilih Berkas Bukti"}</span>
                </label>

                {fileName ? (
                  <div className="flex items-center gap-2 flex-1 min-w-0">
                    <span className="truncate text-xs font-mono font-semibold text-red-600 dark:text-red-400">
                      {fileName}
                    </span>
                    {uploadedFileData && (
                      <span className="text-[10px] font-bold px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/20 whitespace-nowrap">
                        ✓ Terunggah ({Math.round(uploadedFileData.size / 1024)} KB)
                      </span>
                    )}
                    <button
                      type="button"
                      onClick={handleHapusFile}
                      disabled={isSubmitting || isUploading}
                      className="p-1 rounded-lg text-slate-400 hover:text-red-500 cursor-pointer"
                      title="Hapus berkas"
                    >
                      <X className="w-4 h-4" />
                    </button>
                  </div>
                ) : (
                  <span className={`text-[11px] ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                    PDF, DOCX, XLSX, JPG, PNG (Maks. {MAX_UPLOAD_SIZE_MB} MB)
                  </span>
                )}
              </div>

              {uploadError && (
                <p className="text-[11px] text-red-500 font-semibold flex items-center gap-1.5 mt-1">
                  <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                  <span>{uploadError}</span>
                </p>
              )}
            </div>
          </div>

          {/* Baris Tombol Aksi */}
          <div className="pt-4 border-t border-slate-200/60 dark:border-white/10 flex justify-end">
            <Button
              type="button"
              disabled={readOnly || isSubmitting || isOverBudget || !selectedPaguId}
              onClick={handleSimpanDraft}
              className="btn-kpu-red px-6 py-2.5 text-white font-bold text-xs rounded-xl flex items-center gap-2 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed transition-all active:scale-95 shadow-md"
            >
              {isSubmitting ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin" />
                  <span>Memproses Realisasi...</span>
                </>
              ) : (
                <>
                  <Sparkles className="w-4 h-4" />
                  <span>Simpan Draft</span>
                </>
              )}
            </Button>
          </div>
        </CardContent>
      </Card>
      </ReadOnlyFieldset>
    </div>
  )
}
