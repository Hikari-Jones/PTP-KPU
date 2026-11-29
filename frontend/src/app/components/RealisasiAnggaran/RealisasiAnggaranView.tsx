import { showToast } from "../../../services/activity"
import { useState, useEffect, useRef } from "react"
import {
  TrendingUp,
  FileText,
  Filter,
  Search,
  Plus,
  FileSpreadsheet,
  Wallet,
  Layers,
  PieChart,
  FileCheck,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  RefreshCw,
  AlertCircle,
  Download,
  Edit2,
  Trash2,
  RotateCcw,
  ShieldCheck,
  History,
  X,
} from "lucide-react"
import { Card, CardContent, CardHeader, CardTitle } from "../ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../ui/table"
import { Badge } from "../ui/badge"
import { CharLimit } from "../ui/CharLimit"
import type {
  TahunAnggaranResponse,
  BagianResponse,
  AkunAnggaranResponse,
  RealisasiAnggaranResponse,
  DashboardSummaryResponse,
  MonthlyReportResponse,
  TriwulanRpdResponse,
  FinancialAuditLogItem,
  HistoricalReportVersionItem,
} from "./types"
import { TambahRealisasiModal } from "./TambahRealisasiModal"
import { EditRealisasiModal } from "./EditRealisasiModal"
import { BudgetActions } from "./BudgetActions"
import { request } from "../../../services/operations"
import { saveCsv } from "../../../services/csv"
import { useAuth } from "../../context/AuthContext"
import {
  tahunAnggaranApi,
  bagianApi,
  akunAnggaranApi,
  realisasiAnggaranApi,
  dashboardAnggaranApi
} from "../../../services/api"
import { exportRealisasiAnggaranToExcel } from "../../../services/excelReport"
import { formatCurrencyInput, parseCurrencyValue, sanitizeCurrencyInput } from "../../../utils/currency"

export type RealisasiSubTab = "ringkasan" | "transaksi" | "laporan" | "verifikasi" | "audit"

interface Props {
  theme: "light" | "dark"
  subTab?: RealisasiSubTab
  onNavigate?: (tab: string) => void
}

const MONTH_NAMES = [
  "Januari", "Februari", "Maret", "April", "Mei", "Juni",
  "Juli", "Agustus", "September", "Oktober", "November", "Desember"
]

export function RealisasiAnggaranView({ theme, subTab = "ringkasan", onNavigate }: Props) {
  const isDark = theme === "dark"
  const auth = useAuth()
  const readOnly = !auth.canEdit("anggaran")

  // Subbagian RENDATIN privilege check:
  // Only users affiliated with Subbagian RENDATIN (BAG-02) have permission to Edit and Delete realization transactions.
  const isRendatin = !!(
    auth.currentUser?.subbagian && (
      auth.currentUser.subbagian.toUpperCase().includes("BAG-02") ||
      auth.currentUser.subbagian.toLowerCase().includes("rendatin") ||
      auth.currentUser.subbagian.toLowerCase().includes("perencanaan")
    )
  )

  const [editingItem, setEditingItem] = useState<RealisasiAnggaranResponse | null>(null)
  const [isDeleting, setIsDeleting] = useState<number | null>(null)

  // Master Filter Options
  const [tahunList, setTahunList] = useState<TahunAnggaranResponse[]>([])
  const [bagianList, setBagianList] = useState<BagianResponse[]>([])
  const [akunList, setAkunList] = useState<AkunAnggaranResponse[]>([])

  // Global Filter Selections
  const [selectedTahunId, setSelectedTahunId] = useState<number | null>(null)
  const [selectedBagianId, setSelectedBagianId] = useState<number | null>(null)
  const [selectedAkunId, setSelectedAkunId] = useState<number | null>(null)
  const [selectedBulan, setSelectedBulan] = useState<number | null>(null)
  // Transactions list: filter by whether an evidence document (bukti) is attached
  const [selectedBukti, setSelectedBukti] = useState<"" | "ada" | "tanpa">("")
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch, setDebouncedSearch] = useState("")
  const [page, setPage] = useState(0)
  const [total, setTotal] = useState(0)
  const [capabilities, setCapabilities] = useState({ user_id: 0, can_review: false })
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedSearch(searchQuery.trim()), 350)
    return () => clearTimeout(timer)
  }, [searchQuery])

  // Server-side Data
  const [summary, setSummary] = useState<DashboardSummaryResponse | null>(null)
  const [triwulanRpd, setTriwulanRpd] = useState<TriwulanRpdResponse | null>(null)
  const [auditLogs, setAuditLogs] = useState<FinancialAuditLogItem[]>([])
  const [reportVersions, setReportVersions] = useState<HistoricalReportVersionItem[]>([])
  const [publishPeriode, setPublishPeriode] = useState("Triwulan I")
  const [publishAlasan, setPublishAlasan] = useState("")
  const [publishing, setPublishing] = useState(false)
  const [koreksiTarget, setKoreksiTarget] = useState<RealisasiAnggaranResponse | null>(null)
  const [koreksiNomor, setKoreksiNomor] = useState("")
  const [koreksiTanggal, setKoreksiTanggal] = useState(new Date().toLocaleDateString("en-CA"))
  const [koreksiNominal, setKoreksiNominal] = useState("")
  const [koreksiAlasan, setKoreksiAlasan] = useState("")
  const [savingKoreksi, setSavingKoreksi] = useState(false)
  const [realisasiList, setRealisasiList] = useState<RealisasiAnggaranResponse[]>([])
  const [report, setReport] = useState<MonthlyReportResponse | null>(null)
  const [loading, setLoading] = useState<boolean>(true)
  const [error, setError] = useState<string | null>(null)
  const [isExportingExcel, setIsExportingExcel] = useState(false)

  // Modals
  const [isFormOpen, setIsFormOpen] = useState(false)


  // Request race protection
  const reqIdRef = useRef<number>(0)

  // Init Master Data
  useEffect(() => {
    let isMounted = true
    const initMaster = async () => {
      try {
        const [taRes, bagRes, akunRes, caps] = await Promise.all([
          tahunAnggaranApi.getAll({ limit: 100 }),
          bagianApi.getAll({ limit: 100 }),
          akunAnggaranApi.getAll({ status: "active", limit: 500 }).catch(() => ({ total: 0, items: [] as AkunAnggaranResponse[] })),
          request<{user_id: number; can_review: boolean}>("/realisasi-anggaran/capabilities").catch(() => ({ user_id: 0, can_review: false })),
        ])

        if (!isMounted) return
        setCapabilities(caps)
        setTahunList(taRes.items)
        setBagianList(bagRes)
        setAkunList(akunRes.items)

        const activeTa = taRes.items.find((item) => item.status === "active")
        if (activeTa) {
          setSelectedTahunId(activeTa.id_tahun_anggaran)
        } else if (taRes.items.length > 0) {
          setSelectedTahunId(taRes.items[0].id_tahun_anggaran)
        }
      } catch (err: any) {
        if (isMounted) setError("Gagal memuat master referensi")
      }
    }

    initMaster()
    return () => {
      isMounted = false
    }
  }, [])

  // Fetch Data Server-side
  const refetchData = async () => {
    const currentReqId = ++reqIdRef.current
    setLoading(true)
    setError(null)

    try {
      const [sumRes, realRes, repRes, rpdRes, auditRes, verRes] = await Promise.all([
        subTab === "ringkasan" ? dashboardAnggaranApi.getSummary({
          id_tahun_anggaran: selectedTahunId ?? undefined,
          id_bagian: selectedBagianId ?? undefined,
          id_akun_anggaran: selectedAkunId ?? undefined,
          bulan: selectedBulan ?? undefined,
        }) : Promise.resolve(null),
        ["transaksi", "verifikasi"].includes(subTab) ? realisasiAnggaranApi.getAll({
          id_tahun_anggaran: selectedTahunId ?? undefined,
          id_bagian: selectedBagianId ?? undefined,
          id_akun_anggaran: selectedAkunId ?? undefined,
          bulan: selectedBulan ?? undefined,
          search: debouncedSearch || undefined,
          has_bukti: selectedBukti === "" ? undefined : selectedBukti === "ada",
          skip: page * 50, limit: 50,
        }) : Promise.resolve(null),
        subTab === "laporan" ? dashboardAnggaranApi.getMonthlyReport({
          id_tahun_anggaran: selectedTahunId ?? undefined,
          id_bagian: selectedBagianId ?? undefined,
          id_akun_anggaran: selectedAkunId ?? undefined,
        }) : Promise.resolve(null),
        subTab === "ringkasan" ? dashboardAnggaranApi.getTriwulanRpd({
          id_tahun_anggaran: selectedTahunId ?? undefined,
          id_bagian: selectedBagianId ?? undefined,
        }).catch(() => null) : Promise.resolve(null),
        subTab === "audit" ? dashboardAnggaranApi.getAuditLogs({
          id_tahun_anggaran: selectedTahunId ?? undefined,
          limit: 100,
        }).catch(() => ({ total: 0, items: [] as FinancialAuditLogItem[] })) : Promise.resolve(null),
        subTab === "audit" && selectedTahunId ? dashboardAnggaranApi.getVersions(selectedTahunId).catch(() => []) : Promise.resolve(null),
      ])

      if (currentReqId === reqIdRef.current) {
        setSummary(sumRes)
        setTriwulanRpd(rpdRes)
        setAuditLogs(auditRes?.items || [])
        setReportVersions(verRes || [])
        setRealisasiList(realRes?.items || [])
        setTotal(realRes?.total || 0)
        setReport(repRes)
        setLoading(false)
      }
    } catch (err: any) {
      if (currentReqId === reqIdRef.current) {
        setError(err.message || "Gagal memuat data dari backend")
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    refetchData()
    return () => { reqIdRef.current++ }
  }, [selectedTahunId, selectedBagianId, selectedAkunId, selectedBulan, selectedBukti, debouncedSearch, page, subTab])

  // Formatting helpers
  const formatMiliar = (val: number | string) => {
    const num = Number(val) || 0
    return (num / 1_000_000_000).toFixed(2)
  }

  const formatRupiah = (val: number | string) => {
    const num = Number(val) || 0
    return `Rp ${new Intl.NumberFormat("id-ID").format(Math.round(num))}`
  }

  const formatShortDate = (isoDate: string) => {
    if (!isoDate) return "—"
    const parts = isoDate.split("-").map(Number)
    if (parts.length === 3 && parts[0] > 1900 && parts[1] >= 1 && parts[1] <= 12 && parts[2] >= 1 && parts[2] <= 31) {
      const dt = new Date(parts[0], parts[1] - 1, parts[2])
      return dt.toLocaleDateString("id-ID", { day: "2-digit", month: "short", year: "numeric" })
    }
    return isoDate
  }

  const renderStatusBadge = (status: RealisasiAnggaranResponse["status"]) => {
    const config: Record<
      RealisasiAnggaranResponse["status"],
      { label: string; dot: string; cls: string }
    > = {
      draft: {
        label: "Draft",
        dot: "bg-slate-400",
        cls: isDark
          ? "border-slate-700 bg-slate-800/90 text-slate-200"
          : "border-slate-200 bg-slate-100 text-slate-700",
      },
      submitted: {
        label: "Diajukan",
        dot: "bg-amber-500",
        cls: isDark
          ? "border-amber-800/80 bg-amber-950/60 text-amber-300"
          : "border-amber-200 bg-amber-50 text-amber-700",
      },
      verified: {
        label: "Terverifikasi",
        dot: "bg-emerald-500",
        cls: isDark
          ? "border-emerald-800/80 bg-emerald-950/60 text-emerald-300"
          : "border-emerald-200 bg-emerald-50 text-emerald-700",
      },
      rejected: {
        label: "Dikembalikan",
        dot: "bg-rose-500",
        cls: isDark
          ? "border-rose-800/80 bg-rose-950/60 text-rose-300"
          : "border-rose-200 bg-rose-50 text-rose-700",
      },
    }
    const meta = config[status] || config.draft
    return (
      <span
        className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-bold leading-none whitespace-nowrap ${meta.cls}`}
      >
        <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${meta.dot}`} />
        {meta.label}
      </span>
    )
  }

  const currentTa = tahunList.find((t) => t.id_tahun_anggaran === selectedTahunId)
  const displayYear = summary?.tahun ?? currentTa?.tahun ?? new Date().getFullYear()

  // Monthly recap with adaptive Juta / Miliar Y-axis scale
  const monthlyRecap = summary?.monthly_recap || []
  const maxMonthlyRealisasi = Math.max(
    ...monthlyRecap.map((m) => Number(m.total_realisasi_verified) || 0),
    1
  )
  const useJutaScale = maxMonthlyRealisasi < 1_000_000_000
  const scaleDivisor = useJutaScale ? 1_000_000 : 1_000_000_000
  const scaleUnit = useJutaScale ? "Jt" : "M"
  const chartMaxUnit = Math.max(Math.ceil((maxMonthlyRealisasi / scaleDivisor) * 1.2), 1)

  const selectClass = `rounded-xl border px-3 py-2 text-xs font-bold outline-none cursor-pointer transition-colors ${
    isDark
      ? "bg-[#0f172a] border-white/10 text-white focus:border-red-500"
      : "bg-white border-slate-300 text-slate-900 focus:border-red-500"
  }`

  const pageTitle = {
    ringkasan: "Dashboard Realisasi Anggaran",
    transaksi: "Daftar Transaksi Realisasi",
    laporan: "Laporan Realisasi Bulanan",
    verifikasi: "Verifikasi & Audit Realisasi",
    audit: "Audit Keuangan & Versi Laporan Historis",
  }

  const handlePublishVersion = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!selectedTahunId) return
    setPublishing(true)
    try {
      await dashboardAnggaranApi.publishVersion({
        id_tahun_anggaran: selectedTahunId,
        periode_laporan: publishPeriode,
        alasan: publishAlasan.trim() || undefined,
      })
      showToast("success", `Snapshot laporan ${publishPeriode} berhasil diterbitkan.`)
      setPublishAlasan("")
      await refetchData()
    } catch (err: any) {
      showToast("error", err.message || "Gagal menerbitkan versi laporan")
    } finally {
      setPublishing(false)
    }
  }

  const handleSubmitKoreksi = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!koreksiTarget) return
    const nominal = parseCurrencyValue(koreksiNominal)
    if (nominal <= 0) {
      showToast("error", "Nominal koreksi/SSPB harus lebih besar dari 0.")
      return
    }
    setSavingKoreksi(true)
    try {
      await realisasiAnggaranApi.createKoreksi(koreksiTarget.id_realisasi, {
        nomor_dokumen: koreksiNomor.trim(),
        tanggal_transaksi: koreksiTanggal,
        nominal_koreksi: nominal,
        alasan: koreksiAlasan.trim(),
      })
      showToast("success", `Koreksi/SSPB ${koreksiNomor.trim()} berhasil dicatat.`)
      setKoreksiTarget(null)
      setKoreksiNomor("")
      setKoreksiNominal("")
      setKoreksiAlasan("")
      await refetchData()
    } catch (err: any) {
      showToast("error", err.message || "Gagal mencatat koreksi/SSPB")
    } finally {
      setSavingKoreksi(false)
    }
  }

  // Full-dataset export to Excel handler with auto-batch pagination
  const handleExportFullExcel = async () => {
    setIsExportingExcel(true)
    try {
      // 1. Fetch complete transaction dataset across all pages (batch size 500)
      const allTransactions = await realisasiAnggaranApi.getAllPages({
        id_tahun_anggaran: selectedTahunId ?? undefined,
        id_bagian: selectedBagianId ?? undefined,
        id_akun_anggaran: selectedAkunId ?? undefined,
        bulan: selectedBulan ?? undefined,
        search: searchQuery.trim() || undefined,
        status: "verified",
      })

      // 2. Fetch full-year monthly report for MAK breakdown matrix
      const fullMonthlyRes = await dashboardAnggaranApi.getMonthlyReport({
        id_tahun_anggaran: selectedTahunId ?? undefined,
        id_bagian: selectedBagianId ?? undefined,
        id_akun_anggaran: selectedAkunId ?? undefined,
      }).catch(() => null)

      // 3. Resolve active filter names
      const selectedBagian = bagianList.find((b) => b.id_bagian === selectedBagianId)
      const selectedAkun = akunList.find((a) => a.id_akun_anggaran === selectedAkunId)

      await exportRealisasiAnggaranToExcel({
        tahun: Number(displayYear),
        bulan: selectedBulan,
        namaBulan: selectedBulan ? MONTH_NAMES[selectedBulan - 1] : null,
        namaBagian: selectedBagian?.nama_bagian || null,
        kodeAkun: selectedAkun ? `${selectedAkun.kode_akun} - ${selectedAkun.nama_akun}` : null,
        summary: summary,
        monthlyReport: fullMonthlyRes || report,
        transactions: allTransactions,
      })
    } catch (err: any) {
      showToast("error", "Gagal mengunduh laporan Excel: " + (err.message || "Terjadi kesalahan sistem"))
    } finally {
      setIsExportingExcel(false)
    }
  }

  // Handle delete action (RENDATIN only)
  const handleDeleteTransaction = async (item: RealisasiAnggaranResponse) => {
    if (!window.confirm(`Yakin ingin menghapus transaksi realisasi ${item.nomor_dokumen} sebesar ${formatRupiah(item.jumlah_realisasi)}?\n\nSaldo pagu yang terikat akan otomatis dikembalikan.`)) {
      return
    }

    setIsDeleting(item.id_realisasi)
    try {
      await realisasiAnggaranApi.delete(item.id_realisasi)
      await refetchData()
    } catch {
      // The global notification already shows the server's reason for the failed delete.
    } finally {
      setIsDeleting(null)
    }
  }

  // Export the complete server aggregate, independent of the current page.
  const exportReport = async () => {
    try {
      const data = await dashboardAnggaranApi.getMonthlyReport({
        id_tahun_anggaran: selectedTahunId ?? undefined,
        id_bagian: selectedBagianId ?? undefined, id_akun_anggaran: selectedAkunId ?? undefined })
      const months = ['januari','februari','maret','april','mei','juni','juli','agustus','september','oktober','november','desember'] as const
      saveCsv(`Realisasi_Bulanan_${data.tahun || 'semua'}.csv`, [
        ['Kode', 'Akun', 'Bagian', 'Pagu', ...MONTH_NAMES, 'Realisasi terverifikasi', 'Sisa'],
        ...data.rows.map(row => [row.kode_akun, row.nama_akun, row.nama_bagian, formatRupiah(row.pagu),
          ...months.map(month => formatRupiah(row[month])), formatRupiah(row.total_realisasi), formatRupiah(row.sisa_anggaran)]),
        ['TOTAL', '', '', formatRupiah(data.total.pagu), ...months.map(month => formatRupiah(data.total[month])), formatRupiah(data.total.total_realisasi), formatRupiah(data.total.sisa_anggaran)]
      ])
    } catch (e) { setError(e instanceof Error ? e.message : 'Ekspor gagal') }
  }

  return (
    <div className="space-y-6 animate-in fade-in duration-200">
      {/* Dynamic Header & Actions */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div>
          <p className="mb-1 text-[10px] font-bold uppercase tracking-[0.18em] text-red-600 dark:text-red-400">
            Realisasi Anggaran TA {displayYear}
          </p>
          <h1 className={`text-xl font-bold tracking-tight my-0 ${isDark ? "text-white" : "text-black"}`}>
            {pageTitle[subTab]}
          </h1>
          <p className={`text-xs mt-1 font-medium ${isDark ? "text-gray-300" : "text-slate-700"}`}>
            Portal Pemantauan & Pemeriksaan Internal Anggaran PTP KPU Provinsi Sulawesi Utara
          </p>
        </div>

        {/* Global Action Buttons */}
        <div className="flex flex-wrap items-center gap-2">
          {!readOnly && (
            <button
              type="button"
              onClick={() => setIsFormOpen(true)}
              className="btn-kpu-red px-4 py-2 text-white font-bold text-xs rounded-xl flex items-center gap-2 cursor-pointer transition-all active:scale-95"
            >
              <Plus className="w-4 h-4" />
              <span>Tambah Realisasi</span>
            </button>
          )}

          <button
            type="button"
            onClick={handleExportFullExcel}
            disabled={isExportingExcel || loading}
            className="btn-kpu-red px-4 py-2 text-white font-bold text-xs rounded-xl flex items-center gap-2 cursor-pointer transition-all active:scale-95 disabled:opacity-50"
            title="Download Workbook Excel (.xlsx) dengan 3 Sheet Terstruktur"
          >
            <Download className={`w-4 h-4 ${isExportingExcel ? "animate-bounce" : ""}`} />
            <span>{isExportingExcel ? "Membuat Excel..." : "Export Excel (.xlsx)"}</span>
          </button>

          <button
            type="button"
            onClick={exportReport}
            className={`px-4 py-2 rounded-xl border text-xs font-bold flex items-center gap-2 cursor-pointer transition-all active:scale-95 shadow-xs ${
              isDark
                ? "border-slate-700 bg-slate-900 text-white hover:bg-slate-800"
                : "border-slate-300 bg-white text-black hover:bg-slate-50"
            }`}
          >
            <FileSpreadsheet className="w-4 h-4 text-red-600" />
            <span>Laporan CSV</span>
          </button>
        </div>
      </div>

      {/* Global Filter Bar (Server-side parameters) */}
      <div
        className={`p-4 rounded-2xl border flex flex-wrap items-center justify-between gap-3 ${
          isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"
        } backdrop-blur-md shadow-lg`}
      >
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-1.5 font-bold text-red-600 text-xs">
            <Filter className="w-3.5 h-3.5" />
            <span>Filter Server:</span>
          </div>

          {/* TA Selector */}
          <select
            value={selectedTahunId ?? ""}
            onChange={(e) => {
              setPage(0)
              setSelectedTahunId(e.target.value ? Number(e.target.value) : null)
              setSelectedAkunId(null)
            }}
            className={selectClass}
            aria-label="Filter Tahun"
          >
            {tahunList.map((t) => (
              <option key={t.id_tahun_anggaran} value={t.id_tahun_anggaran}>
                TA {t.tahun} ({t.status})
              </option>
            ))}
          </select>

          {/* Bagian Selector */}
          <select
            value={selectedBagianId ?? ""}
            onChange={(e) => {
              setPage(0)
              setSelectedBagianId(e.target.value ? Number(e.target.value) : null)
              setSelectedAkunId(null)
            }}
            className={selectClass}
            aria-label="Filter Bagian"
          >
            <option value="">Semua Bagian</option>
            {bagianList.map((b) => (
              <option key={b.id_bagian} value={b.id_bagian}>
                {b.nama_bagian}
              </option>
            ))}
          </select>

          {/* Akun MAK Selector */}
          <select
            value={selectedAkunId ?? ""}
            onChange={(e) => { setPage(0); setSelectedAkunId(e.target.value ? Number(e.target.value) : null) }}
            className={`${selectClass} max-w-xs truncate`}
            aria-label="Filter Akun"
          >
            <option value="">Semua Akun MAK</option>
            {akunList.map((a) => (
              <option key={a.id_akun_anggaran} value={a.id_akun_anggaran}>
                {a.kode_akun} - {a.nama_akun}
              </option>
            ))}
          </select>

          {/* Bulan Selector (1-12) Server-side */}
          <select
            value={selectedBulan ?? ""}
            onChange={(e) => { setPage(0); setSelectedBulan(e.target.value ? Number(e.target.value) : null) }}
            className={selectClass}
            aria-label="Filter Bulan"
          >
            <option value="">Semua Bulan (1–12)</option>
            {MONTH_NAMES.map((name, idx) => (
              <option key={idx + 1} value={idx + 1}>
                Bulan {idx + 1} - {name}
              </option>
            ))}
          </select>

          {/* Bukti dokumen & Search (transaction lists only) */}
          {["transaksi", "verifikasi"].includes(subTab) && (
            <>
              <select
                value={selectedBukti}
                onChange={(e) => { setPage(0); setSelectedBukti(e.target.value as "" | "ada" | "tanpa") }}
                className={selectClass}
                aria-label="Filter Bukti Dokumen"
              >
                <option value="">Semua Bukti Dokumen</option>
                <option value="ada">Ada Bukti Dokumen</option>
                <option value="tanpa">Belum Ada Bukti</option>
              </select>
              <div className="min-w-[200px] flex-1 space-y-1">
                <div className="relative">
                  <Search className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
                  <input
                    type="text"
                    maxLength={150}
                    aria-label="Cari transaksi realisasi"
                    value={searchQuery}
                    onChange={(e) => { setPage(0); setSearchQuery(e.target.value) }}
                    placeholder="Cari no. dokumen, uraian, atau MAK..."
                    className={`${selectClass} w-full pl-8 cursor-text font-medium`}
                  />
                </div>
                <div className="flex justify-end">
                  <CharLimit value={searchQuery} max={150} />
                </div>
              </div>
            </>
          )}
        </div>
      </div>

      {error && (
        <div className="p-3.5 rounded-xl border border-red-500/30 bg-red-500/10 text-red-500 text-xs font-semibold flex items-center justify-between">
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
          <button type="button" onClick={refetchData} className="underline text-xs font-bold cursor-pointer">
            Coba Lagi
          </button>
        </div>
      )}

      {/* ========================================================================= */}
      {/* 1. RINGKASAN SUBTAB (MACRO METRICS & MONTHLY TREND) */}
      {/* ========================================================================= */}
      {(subTab === "ringkasan" || !subTab) && (
        <div className="space-y-6">
          {/* 4 Metric Cards */}
          <div className="grid grid-cols-1 sm:grid-cols-2 2xl:grid-cols-4 gap-4">
            {/* Total Pagu */}
            <Card className={`relative overflow-hidden transition-all ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <div className="absolute top-0 left-0 w-1.5 h-full bg-red-600"></div>
              <CardContent className={`m-3 ml-4 p-4 rounded-xl border flex items-center justify-between min-h-[118px] ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                <div className="flex-1 flex flex-col justify-center min-w-0 pr-2">
                  <p className={`text-[11px] font-extrabold tracking-wider uppercase ${isDark ? "text-gray-300" : "text-slate-800"}`}>
                    TOTAL PAGU ANGGARAN
                  </p>
                  <h2 className={`text-2xl font-black mt-1 truncate ${isDark ? "text-white" : "text-black"}`}>
                    Rp {formatMiliar(summary?.total_pagu_aktif ?? 0)} M
                  </h2>
                  <p className={`text-[10px] font-bold mt-1 truncate ${isDark ? "text-gray-400" : "text-slate-600"}`}>
                    {formatRupiah(summary?.total_pagu_aktif ?? 0)}
                    {Number(summary?.total_pagu_blokir ?? 0) > 0 && ` (Blokir ${formatRupiah(summary?.total_pagu_blokir ?? 0)})`}
                  </p>
                </div>
                <div className="w-14 h-14 rounded-2xl bg-red-600 text-white flex items-center justify-center shrink-0 shadow-xs">
                  <Wallet className="w-6 h-6" />
                </div>
              </CardContent>
            </Card>

            {/* Total Realisasi */}
            <Card className={`relative overflow-hidden transition-all ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <div className="absolute top-0 left-0 w-1.5 h-full bg-red-600"></div>
              <CardContent className={`m-3 ml-4 p-4 rounded-xl border flex items-center justify-between min-h-[118px] ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                <div className="flex-1 flex flex-col justify-center min-w-0 pr-2">
                  <p className={`text-[11px] font-extrabold tracking-wider uppercase ${isDark ? "text-gray-300" : "text-slate-800"}`}>
                    TOTAL REALISASI VERIFIED
                  </p>
                  <h2 className={`text-2xl font-black mt-1 truncate ${isDark ? "text-white" : "text-black"}`}>
                    Rp {formatMiliar(summary?.total_realisasi_verified ?? 0)} M
                  </h2>
                  <p className={`text-[10px] font-bold flex items-center gap-1 mt-1 ${isDark ? "text-gray-400" : "text-slate-600"}`}>
                    <TrendingUp className="w-3.5 h-3.5 text-red-500" />
                    <span>{summary?.total_transaksi_verified ?? 0} Transaksi Terverifikasi</span>
                  </p>
                </div>
                <div className="w-14 h-14 rounded-2xl bg-red-600 text-white flex items-center justify-center shrink-0 shadow-xs">
                  <FileCheck className="w-6 h-6" />
                </div>
              </CardContent>
            </Card>

            {/* Sisa Anggaran */}
            <Card className={`relative overflow-hidden transition-all ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <div className="absolute top-0 left-0 w-1.5 h-full bg-red-600"></div>
              <CardContent className={`m-3 ml-4 p-4 rounded-xl border flex items-center justify-between min-h-[118px] ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                <div className="flex-1 flex flex-col justify-center min-w-0 pr-2">
                  <p className={`text-[11px] font-extrabold tracking-wider uppercase ${isDark ? "text-gray-300" : "text-slate-800"}`}>
                    SISA ANGGARAN
                  </p>
                  <h2 className={`text-2xl font-black mt-1 truncate ${isDark ? "text-white" : "text-black"}`}>
                    Rp {formatMiliar(summary?.total_sisa_anggaran ?? 0)} M
                  </h2>
                  <p className={`text-[10px] font-bold mt-1 truncate ${isDark ? "text-gray-400" : "text-slate-600"}`}>
                    {formatRupiah(summary?.total_sisa_anggaran ?? 0)}
                  </p>
                </div>
                <div className="w-14 h-14 rounded-2xl bg-red-600 text-white flex items-center justify-center shrink-0 shadow-xs">
                  <Layers className="w-6 h-6" />
                </div>
              </CardContent>
            </Card>

            {/* Persentase Realisasi */}
            <Card className={`relative overflow-hidden transition-all ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <div className="absolute top-0 left-0 w-1.5 h-full bg-red-600"></div>
              <CardContent className={`m-3 ml-4 p-4 rounded-xl border flex flex-col justify-center gap-3 min-h-[118px] ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                <div className="pt-1">
                  <p className={`text-[11px] font-extrabold tracking-wider uppercase ${isDark ? "text-gray-300" : "text-slate-800"}`}>
                    PERSENTASE PENYERAPAN
                  </p>
                  <div className="flex items-baseline justify-between mt-1">
                    <h2 className={`text-2xl font-black tracking-tight ${isDark ? "text-white" : "text-black"}`}>
                      {(summary?.persentase_serapan ?? 0).toFixed(2)}%
                    </h2>
                    <span className={`text-[10px] font-bold ${isDark ? "text-gray-400" : "text-slate-600"}`}>
                      TA {displayYear}
                    </span>
                  </div>
                </div>

                <div className="w-full bg-slate-200 dark:bg-slate-800 h-2 rounded-full overflow-hidden">
                  <div
                    className="h-full rounded-full bg-red-600 transition-all duration-500"
                    style={{ width: `${Math.min(100, summary?.persentase_serapan ?? 0)}%` }}
                  ></div>
                </div>
              </CardContent>
            </Card>
          </div>

          {/* Tren Realisasi Bulanan (Monthly Recap 12 Bulan) */}
          <Card className={`min-w-0 overflow-hidden flex flex-col ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
            <CardHeader className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pb-3 border-b border-slate-200 dark:border-slate-800">
              <div className="min-w-0">
                <CardTitle className={`text-base font-bold my-0 ${isDark ? "text-white" : "text-black"}`}>
                  Tren Realisasi Bulanan (Recap 12 Bulan)
                </CardTitle>
                <div className={`flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] mt-2 font-semibold ${isDark ? "text-gray-300" : "text-slate-600"}`}>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2.5 w-2.5 rounded-sm bg-gradient-to-t from-red-700 to-red-500" />
                    Realisasi terverifikasi
                  </span>
                </div>
              </div>
              <span className="shrink-0 rounded-lg border border-red-500/20 bg-red-600/10 px-3 py-1.5 text-xs font-bold text-red-600 dark:text-red-300">
                TA {displayYear}
              </span>
            </CardHeader>
            <CardContent className="pt-5 flex-1 flex flex-col gap-4 min-h-0">
              <div className={`relative flex-1 min-h-[320px] w-full overflow-hidden border rounded-xl ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                <div className={`absolute left-3 top-7 bottom-11 w-10 flex flex-col justify-between text-[9px] font-semibold ${isDark ? "text-slate-500" : "text-slate-400"}`}>
                  {[
                    `${chartMaxUnit} ${scaleUnit}`,
                    `${(chartMaxUnit * 0.75).toFixed(1)} ${scaleUnit}`,
                    `${(chartMaxUnit * 0.5).toFixed(1)} ${scaleUnit}`,
                    `${(chartMaxUnit * 0.25).toFixed(1)} ${scaleUnit}`,
                    "0",
                  ].map((label) => (
                    <span key={label}>{label}</span>
                  ))}
                </div>

                <div className="absolute left-14 right-4 top-7 bottom-11">
                  {[0, 25, 50, 75, 100].map((position) => (
                    <div
                      key={position}
                      className={`absolute left-0 right-0 border-t ${isDark ? "border-white/[0.07]" : "border-slate-200"}`}
                      style={{ top: `${position}%` }}
                    />
                  ))}

                  <div className="relative z-10 grid h-full grid-cols-12 items-end gap-1.5 sm:gap-2.5">
                    {monthlyRecap.map((item) => {
                      const realisasiNum = Number(item.total_realisasi_verified) || 0
                      const realisasiUnit = realisasiNum / scaleDivisor
                      const heightPct = Math.min((realisasiUnit / chartMaxUnit) * 100, 100)
                      const hasValue = realisasiNum > 0

                      return (
                        <div key={item.bulan} className="group relative flex h-full min-w-0 items-end justify-center">
                          <div
                            style={{ height: hasValue ? `${Math.max(6, heightPct)}%` : "4px" }}
                            className={`relative w-full max-w-8 rounded-t-md transition-all duration-200 ${
                              hasValue
                                ? "bg-gradient-to-t from-red-800 via-red-700 to-red-500 shadow-[0_0_18px_rgba(220,38,38,0.15)] group-hover:brightness-110"
                                : isDark
                                ? "bg-slate-700/60"
                                : "bg-slate-300"
                            }`}
                          >
                            {hasValue && (
                              <div className="pointer-events-none absolute -top-12 left-1/2 z-30 -translate-x-1/2 whitespace-nowrap rounded-md bg-slate-950 px-2 py-1 text-[9px] font-bold text-white opacity-0 shadow-lg transition-opacity group-hover:opacity-100 flex flex-col items-center">
                                <span>{item.nama_bulan}</span>
                                <span className="text-red-400">Rp {realisasiUnit.toFixed(2)} {scaleUnit}</span>
                              </div>
                            )}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </div>

                <div className="absolute bottom-3 left-14 right-4 grid grid-cols-12 gap-1.5 sm:gap-2.5">
                  {monthlyRecap.map((item) => (
                    <span
                      key={item.bulan}
                      className={`truncate text-center text-[9px] sm:text-[10px] font-bold ${
                        isDark ? "text-gray-300" : "text-slate-700"
                      }`}
                    >
                      {item.nama_bulan.substring(0, 3)}
                    </span>
                  ))}
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Pemantauan RPD Halaman III DIPA per Triwulan */}
          {triwulanRpd && triwulanRpd.triwulan.length > 0 && (
            <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <CardHeader className="pb-3 border-b border-slate-200 dark:border-slate-800 flex flex-row items-center justify-between">
                <div>
                  <CardTitle className={`text-sm font-bold my-0 ${isDark ? "text-white" : "text-black"}`}>
                    Target RPD Halaman III DIPA vs Realisasi per Triwulan (IKPA)
                  </CardTitle>
                  <p className="text-[11px] text-slate-500 mt-0.5">
                    Pagu Efektif: {formatRupiah(triwulanRpd.total_pagu_efektif)} · Pagu Blokir: {formatRupiah(triwulanRpd.total_pagu_blokir)}
                  </p>
                </div>
              </CardHeader>
              <CardContent className="pt-4 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                {triwulanRpd.triwulan.map((q) => (
                  <div key={q.triwulan} className={`rounded-xl border p-3.5 text-xs space-y-1.5 ${isDark ? "bg-[#111827]/60 border-white/10" : "bg-slate-50 border-slate-200"}`}>
                    <p className="font-bold text-red-600 dark:text-red-400">{q.label}</p>
                    <div className="flex justify-between">
                      <span className="text-slate-500">Target RPD</span>
                      <span className="font-semibold">{formatRupiah(q.target_rpd)}</span>
                    </div>
                    <div className="flex justify-between">
                      <span className="text-slate-500">Realisasi</span>
                      <span className="font-bold">{formatRupiah(q.realisasi_verified)}</span>
                    </div>
                    <div className="flex justify-between pt-1 border-t border-slate-200/70 dark:border-white/10">
                      <span className="text-slate-500">Deviasi</span>
                      <span className={`font-bold ${q.deviasi >= 0 ? "text-emerald-500" : "text-amber-500"}`}>
                        {q.deviasi_persen.toFixed(1)}%
                      </span>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}
        </div>
      )}

      {/* ========================================================================= */}
      {/* 2. TRANSAKSI SUBTAB (DIRECT REALISASI RESULTS) */}
      {/* ========================================================================= */}
      {subTab === "transaksi" && (
        <div className="space-y-6">
          <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/95 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl overflow-hidden`}>
            <CardHeader className={`px-5 py-4 border-b flex-row flex-wrap items-center justify-between space-y-0 gap-3 ${isDark ? "border-white/10 bg-[#0f172a]/50" : "border-slate-200 bg-slate-50/70"}`}>
              <div>
                <CardTitle className={`text-base font-bold my-0 ${isDark ? "text-white" : "text-slate-900"}`}>
                  Daftar Transaksi Realisasi
                </CardTitle>
                <p className={`text-xs mt-0.5 font-medium ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                  Tahun Anggaran {displayYear} · Riwayat pencatatan, pengajuan, dan verifikasi belanja
                </p>
              </div>
              <span
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-bold ${
                  isDark
                    ? "border-red-500/30 bg-red-950/50 text-red-300"
                    : "border-red-200 bg-red-50 text-red-700"
                }`}
              >
                <FileText className="w-3.5 h-3.5" />
                {total} Transaksi
              </span>
            </CardHeader>
            <CardContent className="p-0">
              <div className="overflow-x-auto">
                <table className="w-full min-w-[980px] border-collapse text-left">
                  <thead>
                    <tr
                      className={`border-b text-[11px] font-extrabold uppercase tracking-wider ${
                        isDark
                          ? "border-white/15 bg-[#0a0e1a] text-slate-300"
                          : "border-slate-200 bg-slate-100/90 text-slate-600"
                      }`}
                    >
                      <th className="px-4 py-3.5 whitespace-nowrap">No. Dokumen</th>
                      <th className="px-4 py-3.5 whitespace-nowrap">Tanggal</th>
                      <th className="px-4 py-3.5">Akun Anggaran</th>
                      <th className="px-4 py-3.5">Bagian</th>
                      <th className="px-4 py-3.5">Uraian Kegiatan</th>
                      <th className="px-4 py-3.5 text-right whitespace-nowrap">Jumlah (Rp)</th>
                      <th className="px-4 py-3.5 text-center whitespace-nowrap">Status</th>
                      <th className="px-4 py-3.5 text-right whitespace-nowrap">Aksi</th>
                    </tr>
                  </thead>
                  <tbody className={`divide-y ${isDark ? "divide-white/10" : "divide-slate-200/80"}`}>
                    {loading ? (
                      <tr>
                        <td colSpan={8} className="px-4 py-10 text-center text-xs font-medium text-slate-500">
                          Memuat transaksi realisasi...
                        </td>
                      </tr>
                    ) : realisasiList.length === 0 ? (
                      <tr>
                        <td colSpan={8} className="px-4 py-10 text-center text-xs font-medium text-slate-500">
                          Tidak ada transaksi realisasi sesuai filter yang dipilih.
                        </td>
                      </tr>
                    ) : (
                      realisasiList.map((item) => (
                        <tr
                          key={item.id_realisasi}
                          className={`transition-colors ${
                            isDark ? "hover:bg-white/[0.03]" : "hover:bg-slate-50/90"
                          }`}
                        >
                          <td className="px-4 py-3.5 align-middle whitespace-nowrap">
                            <span className="text-xs font-bold text-red-600 dark:text-red-400 block">
                              {item.nomor_dokumen}
                            </span>
                            <div className="mt-1 flex items-center gap-1">
                              <span
                                className={`inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                                  isDark
                                    ? "bg-slate-800 text-slate-300"
                                    : "bg-slate-100 text-slate-600"
                                }`}
                              >
                                {item.mekanisme_bayar || "LS"} · {item.jenis_dokumen_bayar || "SP2D"}
                              </span>
                              {item.is_koreksi && (
                                <span
                                  className={`inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-bold ${
                                    isDark
                                      ? "bg-amber-950/70 text-amber-300"
                                      : "bg-amber-100 text-amber-800"
                                  }`}
                                >
                                  SSPB
                                </span>
                              )}
                            </div>
                          </td>
                          <td
                            title={item.tanggal_transaksi}
                            className={`px-4 py-3.5 align-middle text-xs font-semibold whitespace-nowrap tabular-nums ${
                              isDark ? "text-slate-300" : "text-slate-700"
                            }`}
                          >
                            {formatShortDate(item.tanggal_transaksi)}
                          </td>
                          <td className="px-4 py-3.5 align-middle max-w-[200px]">
                            <span className={`text-xs font-bold block ${isDark ? "text-white" : "text-slate-900"}`}>
                              {item.kode_akun}
                            </span>
                            <span
                              title={item.nama_akun || ""}
                              className={`text-[11px] font-medium line-clamp-2 ${isDark ? "text-slate-400" : "text-slate-600"}`}
                            >
                              {item.nama_akun}
                            </span>
                          </td>
                          <td className={`px-4 py-3.5 align-middle text-xs font-semibold max-w-[160px] ${isDark ? "text-slate-200" : "text-slate-800"}`}>
                            <span className="line-clamp-2">{item.nama_bagian || "Umum"}</span>
                          </td>
                          <td className="px-4 py-3.5 align-middle max-w-[260px]">
                            <p
                              title={item.uraian_kegiatan}
                              className={`text-xs font-semibold line-clamp-2 ${isDark ? "text-white" : "text-slate-900"}`}
                            >
                              {item.uraian_kegiatan}
                            </p>
                            {item.status === "rejected" && item.catatan_verifikasi && (
                              <p
                                title={item.catatan_verifikasi}
                                className="mt-1 text-[11px] font-medium text-rose-600 dark:text-rose-400 line-clamp-1"
                              >
                                Catatan: {item.catatan_verifikasi}
                              </p>
                            )}
                          </td>
                          <td className="px-4 py-3.5 align-middle text-xs font-black text-red-600 dark:text-red-400 text-right whitespace-nowrap tabular-nums">
                            {formatRupiah(item.jumlah_realisasi)}
                          </td>
                          <td className="px-4 py-3.5 align-middle text-center whitespace-nowrap">
                            {renderStatusBadge(item.status)}
                          </td>
                          <td className="px-4 py-3.5 align-middle text-right">
                            <div className="flex flex-wrap items-center justify-end gap-1.5">
                              <BudgetActions
                                item={item}
                                userId={capabilities.user_id}
                                canReview={capabilities.can_review}
                                onSuccess={refetchData}
                                theme={theme}
                              />
                              {isRendatin && item.status === "verified" && (
                                <>
                                  <button
                                    type="button"
                                    onClick={() => setEditingItem(item)}
                                    className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold leading-none transition-all cursor-pointer active:scale-[0.98] whitespace-nowrap ${
                                      isDark
                                        ? "border-blue-800/80 bg-blue-950/60 text-blue-300 hover:bg-blue-900/70"
                                        : "border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100"
                                    }`}
                                    title="Koreksi Transaksi Verified (RENDATIN)"
                                  >
                                    <Edit2 className="w-3.5 h-3.5" />
                                    <span>Koreksi</span>
                                  </button>
                                  {!item.is_koreksi && (
                                    <button
                                      type="button"
                                      onClick={() => {
                                        setKoreksiTarget(item)
                                        setKoreksiNomor(`SSPB-${item.id_realisasi}-${displayYear}`)
                                        setKoreksiNominal("")
                                        setKoreksiAlasan("")
                                      }}
                                      className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold leading-none transition-all cursor-pointer active:scale-[0.98] whitespace-nowrap ${
                                        isDark
                                          ? "border-amber-800/80 bg-amber-950/60 text-amber-300 hover:bg-amber-900/70"
                                          : "border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100"
                                      }`}
                                      title="Catat Koreksi / SSPB Pengembalian Belanja"
                                    >
                                      <RotateCcw className="w-3.5 h-3.5" />
                                      <span>SSPB</span>
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    onClick={() => handleDeleteTransaction(item)}
                                    disabled={isDeleting === item.id_realisasi}
                                    className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold leading-none transition-all disabled:opacity-50 cursor-pointer active:scale-[0.98] whitespace-nowrap ${
                                      isDark
                                        ? "border-rose-800/80 bg-rose-950/60 text-rose-300 hover:bg-rose-900/70"
                                        : "border-rose-200 bg-rose-50 text-rose-700 hover:bg-rose-100"
                                    }`}
                                    title="Hapus Transaksi Verified (RENDATIN)"
                                  >
                                    <Trash2 className={`w-3.5 h-3.5 ${isDeleting === item.id_realisasi ? "animate-spin" : ""}`} />
                                    <span>Hapus</span>
                                  </button>
                                </>
                              )}
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* ========================================================================= */}
      {/* 3. LAPORAN SUBTAB (12-MONTH MATRIX FROM BACKEND) */}
      {/* ========================================================================= */}
      {subTab === "laporan" && (
        <div className="space-y-6">
          <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
            <CardHeader className="p-5 pb-4 flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-slate-200 dark:border-slate-800">
              <div>
                <CardTitle className={`text-base font-bold my-0 ${isDark ? "text-white" : "text-black"}`}>
                  Laporan Realisasi Bulanan (TA {report?.tahun ?? displayYear})
                </CardTitle>
                <p className={`text-xs mt-1 font-medium ${isDark ? "text-gray-300" : "text-slate-700"}`}>
                  Agregasi realisasi terverifikasi selama 12 bulan; ekspor mencakup seluruh akun sesuai filter tahun, bagian, dan akun.
                </p>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleExportFullExcel}
                  disabled={isExportingExcel || loading}
                  className="btn-kpu-red px-4 py-2 text-white font-bold text-xs rounded-xl flex items-center gap-2 cursor-pointer transition-all active:scale-95 disabled:opacity-50"
                  title="Download Workbook Excel (.xlsx) dengan 3 Sheet Terstruktur"
                >
                  <Download className={`w-4 h-4 ${isExportingExcel ? "animate-bounce" : ""}`} />
                  <span>{isExportingExcel ? "Membuat Excel..." : "Unduh Excel (.xlsx)"}</span>
                </button>
                <button
                  type="button"
                  onClick={exportReport}
                  className={`px-4 py-2 border text-xs font-bold rounded-xl flex items-center gap-2 cursor-pointer transition-all active:scale-95 ${
                    isDark ? "border-slate-700 bg-slate-900 text-white" : "border-slate-300 bg-white text-black"
                  }`}
                >
                  <FileSpreadsheet className="w-4 h-4 text-red-600" />
                  <span>Unduh CSV</span>
                </button>
              </div>
            </CardHeader>
            <CardContent className="p-0">
              <div className="overflow-x-auto">
                <Table className="min-w-[1200px]">
                  <TableHeader>
                    <TableRow className={isDark ? "border-b border-white/20 bg-[#0a0e1a]" : "border-b border-slate-200 bg-slate-100"}>
                      <TableHead className={`text-[11px] font-extrabold ${isDark ? "text-white" : "text-black"}`}>KODE AKUN</TableHead>
                      <TableHead className={`text-[11px] font-extrabold ${isDark ? "text-white" : "text-black"}`}>NAMA AKUN</TableHead>
                      <TableHead className={`text-[11px] font-extrabold ${isDark ? "text-white" : "text-black"}`}>BAGIAN</TableHead>
                      <TableHead className={`text-[11px] font-extrabold text-right ${isDark ? "text-white" : "text-black"}`}>PAGU (RP)</TableHead>
                      <TableHead className={`text-[11px] font-extrabold text-right ${isDark ? "text-white" : "text-black"}`}>REALISASI (RP)</TableHead>
                      <TableHead className={`text-[11px] font-extrabold text-right ${isDark ? "text-white" : "text-black"}`}>SISA (RP)</TableHead>
                      <TableHead className={`text-[11px] font-extrabold text-right ${isDark ? "text-white" : "text-black"}`}>%</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {report?.rows.map((row) => (
                      <TableRow key={row.id_akun_anggaran} className={isDark ? "border-b border-white/10" : "border-b border-slate-100"}>
                        <TableCell className="text-xs font-bold text-red-600 dark:text-red-400">{row.kode_akun}</TableCell>
                        <TableCell className={`text-xs font-bold ${isDark ? "text-white" : "text-black"}`}>{row.nama_akun}</TableCell>
                        <TableCell className={`text-xs font-bold ${isDark ? "text-gray-300" : "text-slate-800"}`}>{row.nama_bagian || "Umum"}</TableCell>
                        <TableCell className={`text-xs font-bold text-right ${isDark ? "text-gray-200" : "text-black"}`}>{formatRupiah(row.pagu)}</TableCell>
                        <TableCell className="text-xs font-black text-red-600 dark:text-red-400 text-right">{formatRupiah(row.total_realisasi)}</TableCell>
                        <TableCell className={`text-xs font-bold text-right ${isDark ? "text-gray-300" : "text-slate-800"}`}>{formatRupiah(row.sisa_anggaran)}</TableCell>
                        <TableCell className="text-xs font-black text-red-600 dark:text-red-400 text-right">{row.persentase_realisasi.toFixed(2)}%</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* ========================================================================= */}
      {/* 4. VERIFIKASI SUBTAB */}
      {/* ========================================================================= */}
      {subTab === "verifikasi" && (
        <div className="space-y-6">
          <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/95 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl overflow-hidden`}>
            <CardHeader className={`px-5 py-4 border-b flex-row flex-wrap items-center justify-between space-y-0 gap-3 ${isDark ? "border-white/10 bg-[#0f172a]/50" : "border-slate-200 bg-slate-50/70"}`}>
              <div>
                <CardTitle className={`text-base font-bold my-0 ${isDark ? "text-white" : "text-slate-900"}`}>
                  Pemeriksaan Internal Realisasi Keuangan
                </CardTitle>
                <p className={`text-xs mt-0.5 font-medium ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                  Pemeriksa harus memiliki penugasan aktif dan berbeda dari operator pembuat.
                </p>
              </div>
              <span
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-bold ${
                  isDark
                    ? "border-amber-500/30 bg-amber-950/50 text-amber-300"
                    : "border-amber-200 bg-amber-50 text-amber-700"
                }`}
              >
                <ShieldCheck className="w-3.5 h-3.5" />
                {total} Transaksi
              </span>
            </CardHeader>
            <CardContent className="p-0">
              <div className="overflow-x-auto">
                <table className="w-full min-w-[860px] border-collapse text-left">
                  <thead>
                    <tr
                      className={`border-b text-[11px] font-extrabold uppercase tracking-wider ${
                        isDark
                          ? "border-white/15 bg-[#0a0e1a] text-slate-300"
                          : "border-slate-200 bg-slate-100/90 text-slate-600"
                      }`}
                    >
                      <th className="px-4 py-3.5 whitespace-nowrap">No. Dokumen</th>
                      <th className="px-4 py-3.5 whitespace-nowrap">Tanggal &amp; Akun</th>
                      <th className="px-4 py-3.5">Uraian Kegiatan</th>
                      <th className="px-4 py-3.5 text-right whitespace-nowrap">Jumlah (Rp)</th>
                      <th className="px-4 py-3.5">Status &amp; Catatan</th>
                      <th className="px-4 py-3.5 text-right whitespace-nowrap">Aksi</th>
                    </tr>
                  </thead>
                  <tbody className={`divide-y ${isDark ? "divide-white/10" : "divide-slate-200/80"}`}>
                    {loading ? (
                      <tr>
                        <td colSpan={6} className="px-4 py-10 text-center text-xs font-medium text-slate-500">
                          Memuat daftar pemeriksaan transaksi...
                        </td>
                      </tr>
                    ) : realisasiList.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="px-4 py-10 text-center text-xs font-medium text-slate-500">
                          Belum ada transaksi realisasi untuk diperiksa pada filter ini.
                        </td>
                      </tr>
                    ) : (
                      realisasiList.map((t) => (
                        <tr
                          key={t.id_realisasi}
                          className={`transition-colors ${
                            isDark ? "hover:bg-white/[0.03]" : "hover:bg-slate-50/90"
                          }`}
                        >
                          <td className="px-4 py-3.5 align-middle text-xs font-bold text-red-600 dark:text-red-400 whitespace-nowrap">
                            {t.nomor_dokumen}
                            <span className={`block text-[10px] font-medium mt-0.5 ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                              {t.nama_bagian || "Umum"}
                            </span>
                          </td>
                          <td className="px-4 py-3.5 align-middle text-xs whitespace-nowrap">
                            <span className={`font-semibold block tabular-nums ${isDark ? "text-slate-200" : "text-slate-800"}`}>
                              {formatShortDate(t.tanggal_transaksi)}
                            </span>
                            <span className={`text-[11px] ${isDark ? "text-slate-400" : "text-slate-500"}`}>
                              {t.kode_akun}
                            </span>
                          </td>
                          <td className="px-4 py-3.5 align-middle max-w-[260px]">
                            <p
                              title={t.uraian_kegiatan}
                              className={`text-xs font-semibold line-clamp-2 ${isDark ? "text-white" : "text-slate-900"}`}
                            >
                              {t.uraian_kegiatan}
                            </p>
                          </td>
                          <td className="px-4 py-3.5 align-middle text-xs font-black text-red-600 dark:text-red-400 text-right whitespace-nowrap tabular-nums">
                            {formatRupiah(t.jumlah_realisasi)}
                          </td>
                          <td className="px-4 py-3.5 align-middle max-w-[220px]">
                            <div className="space-y-1">
                              {renderStatusBadge(t.status)}
                              <p
                                title={t.catatan_verifikasi || ""}
                                className={`text-[11px] line-clamp-2 ${isDark ? "text-slate-400" : "text-slate-500"}`}
                              >
                                {t.catatan_verifikasi || "Belum ada catatan pemeriksaan"}
                              </p>
                            </div>
                          </td>
                          <td className="px-4 py-3.5 align-middle text-right">
                            <BudgetActions
                              item={t}
                              userId={capabilities.user_id}
                              canReview={capabilities.can_review}
                              onSuccess={refetchData}
                              theme={theme}
                            />
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* ========================================================================= */}
      {/* 5. AUDIT KEUANGAN & VERSI LAPORAN HISTORIS */}
      {/* ========================================================================= */}
      {subTab === "audit" && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 xl:grid-cols-3 gap-6">
            <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <CardHeader className="pb-3 border-b border-slate-200 dark:border-slate-800">
                <CardTitle className={`text-sm font-bold my-0 flex items-center gap-2 ${isDark ? "text-white" : "text-black"}`}>
                  <History className="w-4 h-4 text-red-600" /> Terbitkan Snapshot Versi Laporan
                </CardTitle>
              </CardHeader>
              <CardContent className="pt-4">
                <form onSubmit={handlePublishVersion} className="space-y-3 text-xs">
                  <div className="space-y-1">
                    <label className="font-bold block">Periode Laporan</label>
                    <select className={`${selectClass} w-full`} value={publishPeriode} onChange={(e) => setPublishPeriode(e.target.value)}>
                      <option value="Triwulan I">Triwulan I</option>
                      <option value="Triwulan II">Triwulan II</option>
                      <option value="Triwulan III">Triwulan III</option>
                      <option value="Triwulan IV">Triwulan IV</option>
                      <option value="Semester I">Semester I</option>
                      <option value="Tahunan">Tahunan (Audited)</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <label className="font-bold block">Catatan / Alasan Penerbitan</label>
                      <CharLimit value={publishAlasan} max={500} />
                    </div>
                    <textarea
                      rows={2}
                      maxLength={500}
                      value={publishAlasan}
                      onChange={(e) => setPublishAlasan(e.target.value)}
                      placeholder="Contoh: Rilis resmi laporan triwulan pasca rekonsiliasi SAKTI"
                      className={`${selectClass} w-full cursor-text font-medium`}
                    />
                  </div>
                  <button type="submit" disabled={publishing || !selectedTahunId} className="btn-kpu-red w-full py-2 text-white font-bold rounded-xl cursor-pointer disabled:opacity-40">
                    {publishing ? "Menerbitkan..." : "Terbitkan Versi Laporan"}
                  </button>
                </form>
              </CardContent>
            </Card>

            <Card className={`xl:col-span-2 ${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl`}>
              <CardHeader className="pb-3 border-b border-slate-200 dark:border-slate-800">
                <CardTitle className={`text-sm font-bold my-0 ${isDark ? "text-white" : "text-black"}`}>
                  Versi Laporan Historis Terbit ({reportVersions.length})
                </CardTitle>
              </CardHeader>
              <CardContent className="p-0">
                <Table>
                  <TableHeader>
                    <TableRow className={isDark ? "border-b border-white/20 bg-[#0a0e1a]" : "border-b border-slate-200 bg-slate-100"}>
                      <TableHead className="text-[11px] font-extrabold">VERSI</TableHead>
                      <TableHead className="text-[11px] font-extrabold">PERIODE</TableHead>
                      <TableHead className="text-[11px] font-extrabold">PENERBIT</TableHead>
                      <TableHead className="text-[11px] font-extrabold">WAKTU TERBIT</TableHead>
                      <TableHead className="text-[11px] font-extrabold">CATATAN</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {reportVersions.length === 0 ? (
                      <TableRow><TableCell colSpan={5} className="text-center py-6 text-xs text-slate-500">Belum ada versi laporan yang diterbitkan untuk tahun ini.</TableCell></TableRow>
                    ) : reportVersions.map((v) => (
                      <TableRow key={v.id_version}>
                        <TableCell className="text-xs font-mono font-bold text-red-600 dark:text-red-400">v{v.nomor_versi}</TableCell>
                        <TableCell className="text-xs font-bold">{v.periode_laporan}</TableCell>
                        <TableCell className="text-xs">{v.nama_penerbit || "-"}</TableCell>
                        <TableCell className="text-xs whitespace-nowrap">{new Date(v.waktu_terbit).toLocaleString("id-ID")}</TableCell>
                        <TableCell className="text-xs text-slate-500">{v.alasan_koreksi || "-"}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          </div>

          <Card className={`${isDark ? "bg-[#1e293b]/70 border-white/10" : "bg-white/85 border-slate-200"} backdrop-blur-md shadow-lg rounded-2xl overflow-hidden`}>
            <CardHeader className="pb-3 border-b border-slate-200 dark:border-slate-800">
              <CardTitle className={`text-sm font-bold my-0 flex items-center gap-2 ${isDark ? "text-white" : "text-black"}`}>
                <ShieldCheck className="w-4 h-4 text-red-600" /> Jejak Audit Keuangan Immutable ({auditLogs.length})
              </CardTitle>
            </CardHeader>
            <CardContent className="p-0">
              <Table>
                <TableHeader>
                  <TableRow className={isDark ? "border-b border-white/20 bg-[#0a0e1a]" : "border-b border-slate-200 bg-slate-100"}>
                    <TableHead className="text-[11px] font-extrabold">WAKTU</TableHead>
                    <TableHead className="text-[11px] font-extrabold">AKSI</TableHead>
                    <TableHead className="text-[11px] font-extrabold">TABEL / ID</TableHead>
                    <TableHead className="text-[11px] font-extrabold">PELAKSANA</TableHead>
                    <TableHead className="text-[11px] font-extrabold">ALASAN / RINGKASAN</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {auditLogs.length === 0 ? (
                    <TableRow><TableCell colSpan={5} className="text-center py-6 text-xs text-slate-500">Belum ada catatan audit keuangan.</TableCell></TableRow>
                  ) : auditLogs.map((log) => (
                    <TableRow key={log.id_log}>
                      <TableCell className="text-xs whitespace-nowrap">{log.waktu_aksi ? new Date(log.waktu_aksi).toLocaleString("id-ID") : "-"}</TableCell>
                      <TableCell className="text-xs"><Badge variant="outline">{log.aksi}</Badge></TableCell>
                      <TableCell className="text-xs font-mono">{log.nama_tabel} #{log.id_entitas}</TableCell>
                      <TableCell className="text-xs font-semibold">{log.nama_pegawai || "-"}</TableCell>
                      <TableCell className="text-xs text-slate-500 max-w-md truncate" title={log.alasan || ""}>{log.alasan || "-"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        </div>
      )}

      {/* MODAL KOREKSI / SSPB */}
      {koreksiTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" role="dialog" aria-modal="true">
          <form
            onSubmit={handleSubmitKoreksi}
            className={`w-full max-w-md rounded-2xl border p-5 space-y-4 shadow-2xl text-xs ${isDark ? "bg-[#0f172a] border-white/10 text-white" : "bg-white border-slate-200 text-slate-900"}`}
          >
            <div className="flex items-center justify-between border-b pb-3 border-slate-200 dark:border-white/10">
              <div>
                <p className="text-[10px] font-bold uppercase tracking-wider text-red-600">SSPB / Pengembalian Belanja</p>
                <h3 className="text-sm font-bold">Koreksi atas {koreksiTarget.nomor_dokumen}</h3>
              </div>
              <button type="button" onClick={() => setKoreksiTarget(null)} className="p-1 rounded-lg hover:bg-slate-200 dark:hover:bg-slate-800 cursor-pointer">
                <X className="w-4 h-4" />
              </button>
            </div>
            <p className="text-[11px] text-slate-500">
              Nominal transaksi asal: <strong>{formatRupiah(koreksiTarget.jumlah_realisasi)}</strong>. Transaksi koreksi akan dicatat sebagai pengurang permanen (SSPB) tanpa menghapus riwayat asli.
            </p>
            <div className="grid grid-cols-2 gap-3">
              <label className="space-y-1 font-bold">
                <span className="flex items-center justify-between gap-2">
                  <span>No. Dokumen SSPB *</span>
                  <CharLimit value={koreksiNomor} max={100} />
                </span>
                <input required maxLength={100} value={koreksiNomor} onChange={(e) => setKoreksiNomor(e.target.value)} className={`${selectClass} w-full cursor-text`} />
              </label>
              <label className="space-y-1 font-bold">
                Tanggal SSPB *
                <input required type="date" value={koreksiTanggal} onChange={(e) => setKoreksiTanggal(e.target.value)} className={`${selectClass} w-full`} />
              </label>
            </div>
            <label className="block space-y-1 font-bold">
              <span className="flex items-center justify-between gap-2">
                <span>Nominal Pengembalian (Rp) *</span>
                <CharLimit value={formatCurrencyInput(koreksiNominal)} max={22} />
              </span>
              <input
                required
                type="text"
                inputMode="decimal"
                maxLength={22}
                value={formatCurrencyInput(koreksiNominal)}
                onChange={(e) => setKoreksiNominal(sanitizeCurrencyInput(e.target.value))}
                placeholder="0"
                className={`${selectClass} w-full font-mono cursor-text`}
              />
            </label>
            <label className="block space-y-1 font-bold">
              <span className="flex items-center justify-between gap-2">
                <span>Alasan Koreksi / SSPB *</span>
                <CharLimit value={koreksiAlasan} max={1000} />
              </span>
              <textarea required minLength={5} maxLength={1000} rows={3} value={koreksiAlasan} onChange={(e) => setKoreksiAlasan(e.target.value)} placeholder="Contoh: Setoran sisa perjalanan dinas ke kas negara melalui SSPB" className={`${selectClass} w-full cursor-text font-medium`} />
            </label>
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setKoreksiTarget(null)} className="px-4 py-2 rounded-xl border border-slate-300 dark:border-white/10 font-bold cursor-pointer">Batal</button>
              <button type="submit" disabled={savingKoreksi} className="btn-kpu-red px-4 py-2 rounded-xl text-white font-bold cursor-pointer disabled:opacity-40">
                {savingKoreksi ? "Menyimpan..." : "Simpan SSPB"}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Modals */}
      <TambahRealisasiModal
        isOpen={isFormOpen}
        onClose={() => setIsFormOpen(false)}
        onSuccess={refetchData}
        theme={theme}
      />

      <EditRealisasiModal
        isOpen={!!editingItem}
        onClose={() => setEditingItem(null)}
        onSuccess={refetchData}
        transaksi={editingItem}
        theme={theme}
      />

      {["transaksi", "verifikasi"].includes(subTab) && (
        <nav
          aria-label="Halaman transaksi"
          className={`flex flex-wrap items-center justify-between gap-3 rounded-2xl border px-4 py-3 text-xs ${
            isDark
              ? "border-white/10 bg-[#1e293b]/70 text-slate-300"
              : "border-slate-200 bg-white/90 text-slate-600 shadow-xs"
          }`}
        >
          <span className="font-semibold">
            Halaman <strong className={isDark ? "text-white" : "text-slate-900"}>{page + 1}</strong> dari{" "}
            <strong className={isDark ? "text-white" : "text-slate-900"}>{Math.max(1, Math.ceil(total / 50))}</strong> ·{" "}
            {total} transaksi
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={page === 0 || loading}
              onClick={() => setPage(page - 1)}
              className={`inline-flex items-center gap-1 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                isDark
                  ? "border-white/15 bg-slate-800/80 text-slate-200 hover:bg-slate-700"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-100"
              }`}
            >
              <ChevronLeft className="w-3.5 h-3.5" />
              <span>Sebelumnya</span>
            </button>
            <button
              type="button"
              disabled={(page + 1) * 50 >= total || loading}
              onClick={() => setPage(page + 1)}
              className={`inline-flex items-center gap-1 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                isDark
                  ? "border-white/15 bg-slate-800/80 text-slate-200 hover:bg-slate-700"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-100"
              }`}
            >
              <span>Berikutnya</span>
              <ChevronRight className="w-3.5 h-3.5" />
            </button>
          </div>
        </nav>
      )}

    </div>
  )
}
