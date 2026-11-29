import { useEffect, useState, type FormEvent } from 'react'
import { createPortal } from 'react-dom'
import {
  AlertCircle,
  CheckCircle2,
  Download,
  FileText,
  History,
  Loader2,
  Pencil,
  RotateCcw,
  Send,
  ShieldCheck,
  Trash2,
  Upload,
  X,
} from 'lucide-react'
import { request, download, message } from '../../../services/operations'
import { showToast } from '../../../services/activity'
import {
  filesApi,
  MAX_UPLOAD_SIZE_MB,
  MAX_UPLOAD_SIZE_BYTES,
  ALLOWED_UPLOAD_ACCEPT,
} from '../../../services/api'
import {
  decimalToEditableString,
  formatCurrencyInput,
  formatRupiah,
  parseCurrencyValue,
  sanitizeCurrencyInput,
} from '../../../utils/currency'
import type { RealisasiAnggaranResponse } from './types'
import { CharLimit } from '../ui/CharLimit'

type HistoryEvent = {
  id: number
  actor_id: number
  actor_nama?: string | null
  action: string
  recorded_at: string
  snapshot: Record<string, unknown>
}

type Props = {
  item: RealisasiAnggaranResponse
  userId: number
  canReview: boolean
  onSuccess: () => void
  theme?: 'light' | 'dark'
}

const ACTION_LABELS: Record<string, { label: string; tone: string }> = {
  created: {
    label: 'Dibuat',
    tone: 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-200 dark:border-slate-700',
  },
  updated: {
    label: 'Diperbarui',
    tone: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/60 dark:text-amber-300 dark:border-amber-800/60',
  },
  submitted: {
    label: 'Diajukan',
    tone: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300 dark:border-blue-800/60',
  },
  verified: {
    label: 'Terverifikasi',
    tone: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800/60',
  },
  rejected: {
    label: 'Dikembalikan',
    tone: 'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/60 dark:text-rose-300 dark:border-rose-800/60',
  },
  deleted: {
    label: 'Dihapus',
    tone: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/60 dark:text-red-300 dark:border-red-800/60',
  },
}

const STATUS_LABELS: Record<string, string> = {
  draft: 'Draft',
  submitted: 'Diajukan',
  verified: 'Terverifikasi',
  rejected: 'Dikembalikan',
}

export function BudgetActions({ item, userId, canReview, onSuccess, theme = 'light' }: Props) {
  const isDark = theme === 'dark'

  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [modalError, setModalError] = useState('')

  const [editOpen, setEditOpen] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [reviewOpen, setReviewOpen] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)

  const [note, setNote] = useState('')
  const [history, setHistory] = useState<HistoryEvent[] | null>(null)
  const [loadingHistory, setLoadingHistory] = useState(false)

  const [form, setForm] = useState({
    tanggal_transaksi: item.tanggal_transaksi,
    nomor_dokumen: item.nomor_dokumen,
    uraian_kegiatan: item.uraian_kegiatan,
    jumlah_realisasi: decimalToEditableString(item.jumlah_realisasi),
  })
  const [file, setFile] = useState<File | null>(null)

  const busy = busyAction !== null
  const own = item.id_pegawai === userId
  const hasBukti = Boolean(item.bukti_file_path?.match(/^\/api\/v1\/files\/\d+$/))

  // Keep draft edit form synchronized when item updates after refresh/edit
  useEffect(() => {
    setForm({
      tanggal_transaksi: item.tanggal_transaksi,
      nomor_dokumen: item.nomor_dokumen,
      uraian_kegiatan: item.uraian_kegiatan,
      jumlah_realisasi: decimalToEditableString(item.jumlah_realisasi),
    })
  }, [
    item.id_realisasi,
    item.tanggal_transaksi,
    item.nomor_dokumen,
    item.uraian_kegiatan,
    item.jumlah_realisasi,
  ])

  // Allow closing open modals via Escape key
  useEffect(() => {
    const anyOpen = editOpen || historyOpen || reviewOpen || deleteOpen
    if (!anyOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        setEditOpen(false)
        setHistoryOpen(false)
        setReviewOpen(false)
        setDeleteOpen(false)
        setModalError('')
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [editOpen, historyOpen, reviewOpen, deleteOpen, busy])

  const run = async (
    actionKey: string,
    work: () => Promise<unknown>,
    options: { refresh?: boolean; target?: 'inline' | 'modal'; successMsg?: string } = {},
  ) => {
    const { refresh = true, target = 'inline', successMsg } = options
    setBusyAction(actionKey)
    if (target === 'modal') setModalError('')
    else setError('')
    try {
      await work()
      if (successMsg) showToast('success', successMsg)
      if (refresh) onSuccess()
      return true
    } catch (e) {
      const msg = message(e)
      if (target === 'modal') setModalError(msg)
      else setError(msg)
      return false
    } finally {
      setBusyAction(null)
    }
  }

  const openHistory = async () => {
    setHistoryOpen(true)
    setModalError('')
    setLoadingHistory(true)
    try {
      const data = await request<HistoryEvent[]>(`/realisasi-anggaran/${item.id_realisasi}/history`)
      setHistory(data)
    } catch (e) {
      setModalError(message(e))
      setHistory([])
    } finally {
      setLoadingHistory(false)
    }
  }

  const handleDownloadBukti = () => {
    if (!item.bukti_file_path) return
    void run(
      'download',
      () => download(item.bukti_file_path!.replace('/api/v1', ''), item.bukti_file_nama || 'bukti'),
      { refresh: false },
    )
  }

  const handleSubmitDraft = () => {
    void run(
      'submit',
      () => request(`/realisasi-anggaran/${item.id_realisasi}/submit`, 'POST'),
      { successMsg: `Transaksi ${item.nomor_dokumen} berhasil diajukan untuk verifikasi.` },
    )
  }

  const handleConfirmDelete = async () => {
    const ok = await run(
      'delete',
      () => request(`/realisasi-anggaran/${item.id_realisasi}`, 'DELETE'),
      { target: 'modal', successMsg: `Draft ${item.nomor_dokumen} berhasil dihapus.` },
    )
    if (ok) setDeleteOpen(false)
  }

  const handleSaveDraft = async (e: FormEvent) => {
    e.preventDefault()
    const numJumlah = parseCurrencyValue(form.jumlah_realisasi)
    if (!Number.isFinite(numJumlah) || numJumlah <= 0) {
      setModalError('Nominal realisasi harus lebih besar dari 0.')
      return
    }
    if (!form.nomor_dokumen.trim()) {
      setModalError('Nomor dokumen wajib diisi.')
      return
    }
    if (!form.uraian_kegiatan.trim()) {
      setModalError('Uraian kegiatan wajib diisi.')
      return
    }

    const ok = await run(
      'save',
      async () => {
        const submitPut = (fileId: number | null) =>
          request(`/realisasi-anggaran/${item.id_realisasi}`, 'PUT', {
            tanggal_transaksi: form.tanggal_transaksi,
            nomor_dokumen: form.nomor_dokumen.trim(),
            uraian_kegiatan: form.uraian_kegiatan.trim(),
            jumlah_realisasi: numJumlah,
            ...(fileId ? { bukti_file_path: `/api/v1/files/${fileId}` } : {}),
          })
        return file
          ? filesApi.uploadThen(file, 'realisasi', (uploaded) => submitPut(uploaded.file_id))
          : submitPut(null)
      },
      { target: 'modal', successMsg: `Perubahan draft ${form.nomor_dokumen.trim()} berhasil disimpan.` },
    )
    if (ok) {
      setFile(null)
      setEditOpen(false)
    }
  }

  const handleReviewAction = async (kind: 'verify' | 'reject') => {
    if (kind === 'reject' && note.trim().length < 3) {
      setModalError('Alasan pengembalian wajib diisi minimal 3 karakter.')
      return
    }
    const ok = await run(
      kind,
      () =>
        request(`/realisasi-anggaran/${item.id_realisasi}/${kind}`, 'POST', {
          catatan_verifikasi: note.trim(),
        }),
      {
        target: 'modal',
        successMsg:
          kind === 'verify'
            ? `Transaksi ${item.nomor_dokumen} berhasil diverifikasi.`
            : `Transaksi ${item.nomor_dokumen} dikembalikan ke operator.`,
      },
    )
    if (ok) {
      setNote('')
      setReviewOpen(false)
    }
  }

  const btnBase =
    'inline-flex items-center justify-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold leading-none transition-all cursor-pointer active:scale-[0.98] disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap'

  const modalShellCls = `w-full rounded-2xl border shadow-2xl overflow-hidden flex flex-col max-h-[90vh] ${
    isDark
      ? 'bg-[#0b1329] border-white/15 text-white'
      : 'bg-white border-slate-200 text-slate-900'
  }`

  const modalHeaderCls = `px-5 py-4 border-b flex items-center justify-between gap-3 ${
    isDark ? 'border-white/10 bg-[#111c38]' : 'border-slate-200 bg-slate-50/90'
  }`

  const inputCls = `w-full rounded-xl border px-3 py-2 text-xs font-medium outline-none transition-colors ${
    isDark
      ? 'border-white/15 bg-[#0f172a] text-white placeholder:text-slate-500 focus:border-red-500'
      : 'border-slate-300 bg-white text-slate-900 placeholder:text-slate-400 focus:border-red-500'
  }`

  const labelCls = `text-xs font-bold ${isDark ? 'text-slate-200' : 'text-slate-700'}`

  const canUsePortal = typeof document !== 'undefined'

  return (
    <>
      <div className="inline-flex flex-col items-end gap-1.5">
        <div className="flex flex-wrap items-center justify-end gap-1.5">
          {/* Riwayat Pemeriksaan */}
          <button
            type="button"
            disabled={busy}
            onClick={() => void openHistory()}
            title="Lihat riwayat pemeriksaan transaksi"
            className={`${btnBase} ${
              isDark
                ? 'border-white/15 bg-slate-800/80 text-slate-200 hover:bg-slate-700 hover:border-white/25'
                : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-100 hover:border-slate-300 shadow-2xs'
            }`}
          >
            <History className="w-3.5 h-3.5 shrink-0 text-slate-500 dark:text-slate-400" />
            <span>Riwayat</span>
          </button>

          {/* Unduh Bukti */}
          {hasBukti && (
            <button
              type="button"
              disabled={busy}
              onClick={handleDownloadBukti}
              title={item.bukti_file_nama ? `Unduh bukti: ${item.bukti_file_nama}` : 'Unduh berkas bukti realisasi'}
              className={`${btnBase} ${
                isDark
                  ? 'border-blue-800/80 bg-blue-950/60 text-blue-300 hover:bg-blue-900/70'
                  : 'border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100'
              }`}
            >
              {busyAction === 'download' ? (
                <Loader2 className="w-3.5 h-3.5 shrink-0 animate-spin" />
              ) : (
                <Download className="w-3.5 h-3.5 shrink-0" />
              )}
              <span>Bukti</span>
            </button>
          )}

          {/* Aksi Pemilik Draft / Rejected */}
          {own && ['draft', 'rejected'].includes(item.status) && (
            <>
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  setModalError('')
                  setFile(null)
                  setEditOpen(true)
                }}
                title="Ubah rincian draft atau ganti berkas bukti"
                className={`${btnBase} ${
                  isDark
                    ? 'border-amber-800/80 bg-amber-950/60 text-amber-300 hover:bg-amber-900/70'
                    : 'border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100'
                }`}
              >
                <Pencil className="w-3.5 h-3.5 shrink-0" />
                <span>Ubah</span>
              </button>

              {item.status === 'draft' && (
                <>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={handleSubmitDraft}
                    title="Ajukan draft transaksi untuk verifikasi internal"
                    className={`${btnBase} border-red-700 bg-red-600 text-white hover:bg-red-700 shadow-xs`}
                  >
                    {busyAction === 'submit' ? (
                      <Loader2 className="w-3.5 h-3.5 shrink-0 animate-spin" />
                    ) : (
                      <Send className="w-3.5 h-3.5 shrink-0" />
                    )}
                    <span>Ajukan</span>
                  </button>

                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      setModalError('')
                      setDeleteOpen(true)
                    }}
                    title="Hapus draft realisasi"
                    className={`${btnBase} ${
                      isDark
                        ? 'border-rose-800/80 bg-rose-950/60 text-rose-300 hover:bg-rose-900/70'
                        : 'border-rose-200 bg-rose-50 text-rose-700 hover:bg-rose-100'
                    }`}
                  >
                    <Trash2 className="w-3.5 h-3.5 shrink-0" />
                    <span>Hapus</span>
                  </button>
                </>
              )}
            </>
          )}

          {/* Aksi Pemeriksa / Verifikator Internal */}
          {canReview && !own && item.status === 'submitted' && (
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                setModalError('')
                setNote('')
                setReviewOpen(true)
              }}
              title="Verifikasi atau kembalikan transaksi ke operator"
              className={`${btnBase} border-emerald-700 bg-emerald-600 text-white hover:bg-emerald-700 shadow-xs`}
            >
              <ShieldCheck className="w-3.5 h-3.5 shrink-0" />
              <span>Periksa</span>
            </button>
          )}
        </div>

        {error && (
          <p
            role="alert"
            className="max-w-xs text-right text-[11px] font-semibold text-red-600 dark:text-red-400"
          >
            {error}
          </p>
        )}
      </div>

      {/* =============================================================== */}
      {/* MODAL 1: UBAH DRAFT / GANTI BUKTI                               */}
      {/* =============================================================== */}
      {canUsePortal &&
        editOpen &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 backdrop-blur-xs p-4"
            role="dialog"
            aria-modal="true"
            aria-label="Ubah Draft Realisasi"
            onClick={(e) => {
              if (e.target === e.currentTarget && !busy) setEditOpen(false)
            }}
          >
            <div className={`${modalShellCls} max-w-lg`}>
              <div className={modalHeaderCls}>
                <div className="flex items-center gap-3 min-w-0">
                  <div className="p-2 rounded-xl bg-amber-500/15 text-amber-600 dark:text-amber-400 shrink-0">
                    <Pencil className="w-4 h-4" />
                  </div>
                  <div className="min-w-0">
                    <h3 className="text-sm font-bold truncate">Ubah Draft &amp; Berkas Bukti</h3>
                    <p className={`text-[11px] truncate ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                      Dokumen {item.nomor_dokumen} · {item.kode_akun || 'Akun Anggaran'}
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setEditOpen(false)}
                  className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
                    isDark ? 'hover:bg-slate-800 text-slate-400' : 'hover:bg-slate-200 text-slate-500'
                  }`}
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              <form onSubmit={handleSaveDraft} className="p-5 overflow-y-auto space-y-4">
                {modalError && (
                  <div
                    role="alert"
                    className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 p-3 text-xs font-semibold text-red-600 dark:text-red-400"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{modalError}</span>
                  </div>
                )}

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                  <label className="block space-y-1.5">
                    <span className={labelCls}>Tanggal Transaksi *</span>
                    <input
                      required
                      type="date"
                      className={inputCls}
                      value={form.tanggal_transaksi}
                      onChange={(e) => setForm({ ...form, tanggal_transaksi: e.target.value })}
                    />
                  </label>

                  <label className="block space-y-1.5">
                    <span className="flex items-center justify-between gap-2">
                      <span className={labelCls}>Nomor Dokumen *</span>
                      <CharLimit value={form.nomor_dokumen} max={100} />
                    </span>
                    <input
                      required
                      maxLength={100}
                      className={inputCls}
                      value={form.nomor_dokumen}
                      onChange={(e) => setForm({ ...form, nomor_dokumen: e.target.value })}
                    />
                  </label>
                </div>

                <label className="block space-y-1.5">
                  <span className="flex items-center justify-between gap-2">
                    <span className={labelCls}>Jumlah Realisasi (Rp) *</span>
                    <CharLimit value={formatCurrencyInput(form.jumlah_realisasi)} max={22} />
                  </span>
                  <input
                    required
                    type="text"
                    inputMode="decimal"
                    maxLength={22}
                    placeholder="0"
                    className={`${inputCls} font-mono font-bold text-red-600 dark:text-red-400`}
                    value={formatCurrencyInput(form.jumlah_realisasi)}
                    onChange={(e) =>
                      setForm({ ...form, jumlah_realisasi: sanitizeCurrencyInput(e.target.value) })
                    }
                  />
                  {parseCurrencyValue(form.jumlah_realisasi) > 0 && (
                    <span className={`block text-[11px] font-semibold ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                      Terbaca: {formatRupiah(form.jumlah_realisasi)}
                    </span>
                  )}
                </label>

                <label className="block space-y-1.5">
                  <span className="flex items-center justify-between gap-2">
                    <span className={labelCls}>Uraian Kegiatan *</span>
                    <CharLimit value={form.uraian_kegiatan} max={1000} />
                  </span>
                  <textarea
                    required
                    rows={3}
                    maxLength={1000}
                    className={inputCls}
                    value={form.uraian_kegiatan}
                    onChange={(e) => setForm({ ...form, uraian_kegiatan: e.target.value })}
                  />
                </label>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className={labelCls}>Ganti Berkas Bukti (Opsional)</span>
                    <span className={`text-[10px] font-semibold ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                      Maks. {MAX_UPLOAD_SIZE_MB} MB
                    </span>
                  </div>
                  <label
                    className={`flex items-center gap-3 rounded-xl border border-dashed px-3.5 py-3 text-xs transition-colors cursor-pointer ${
                      isDark
                        ? 'border-white/20 bg-slate-900/60 hover:border-red-500/60'
                        : 'border-slate-300 bg-slate-50 hover:border-red-400 hover:bg-red-50/30'
                    }`}
                  >
                    <Upload className="w-4 h-4 text-red-600 dark:text-red-400 shrink-0" />
                    <div className="min-w-0 flex-1">
                      <p className="font-semibold truncate">
                        {file
                          ? file.name
                          : item.bukti_file_nama
                          ? `Berkas saat ini: ${item.bukti_file_nama}`
                          : 'Pilih berkas bukti baru…'}
                      </p>
                      <p className={`text-[10px] mt-0.5 ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                        Format: PDF, Word, Excel, CSV, JPG, PNG · Maksimal {MAX_UPLOAD_SIZE_MB} MB
                      </p>
                    </div>
                    <input
                      type="file"
                      accept={ALLOWED_UPLOAD_ACCEPT}
                      className="sr-only"
                      onChange={(e) => {
                        const picked = e.target.files?.[0] || null
                        if (picked && picked.size > MAX_UPLOAD_SIZE_BYTES) {
                          setModalError(`Ukuran berkas melebihi batas maksimal ${MAX_UPLOAD_SIZE_MB} MB.`)
                          e.target.value = ''
                          setFile(null)
                          return
                        }
                        setModalError('')
                        setFile(picked)
                      }}
                    />
                  </label>
                </div>

                <div
                  className={`flex items-center justify-end gap-2 pt-3 border-t ${
                    isDark ? 'border-white/10' : 'border-slate-200'
                  }`}
                >
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => setEditOpen(false)}
                    className={`px-4 py-2 rounded-xl border text-xs font-bold transition-colors cursor-pointer ${
                      isDark
                        ? 'border-white/15 hover:bg-slate-800 text-slate-200'
                        : 'border-slate-300 hover:bg-slate-100 text-slate-700'
                    }`}
                  >
                    Batal
                  </button>
                  <button
                    type="submit"
                    disabled={busy}
                    className="btn-kpu-red px-4 py-2 rounded-xl text-xs font-bold text-white inline-flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
                  >
                    {busyAction === 'save' ? (
                      <>
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        <span>Menyimpan…</span>
                      </>
                    ) : (
                      <>
                        <CheckCircle2 className="w-3.5 h-3.5" />
                        <span>Simpan Perubahan</span>
                      </>
                    )}
                  </button>
                </div>
              </form>
            </div>
          </div>,
          document.body,
        )}

      {/* =============================================================== */}
      {/* MODAL 2: RIWAYAT PEMERIKSAAN                                    */}
      {/* =============================================================== */}
      {canUsePortal &&
        historyOpen &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 backdrop-blur-xs p-4"
            role="dialog"
            aria-modal="true"
            aria-label="Riwayat Pemeriksaan Transaksi"
            onClick={(e) => {
              if (e.target === e.currentTarget) setHistoryOpen(false)
            }}
          >
            <div className={`${modalShellCls} max-w-xl`}>
              <div className={modalHeaderCls}>
                <div className="flex items-center gap-3 min-w-0">
                  <div className="p-2 rounded-xl bg-red-600/15 text-red-600 dark:text-red-400 shrink-0">
                    <History className="w-4 h-4" />
                  </div>
                  <div className="min-w-0">
                    <h3 className="text-sm font-bold truncate">Riwayat Pemeriksaan Transaksi</h3>
                    <p className={`text-[11px] truncate ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                      Dokumen {item.nomor_dokumen} · {formatRupiah(item.jumlah_realisasi)}
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => setHistoryOpen(false)}
                  className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
                    isDark ? 'hover:bg-slate-800 text-slate-400' : 'hover:bg-slate-200 text-slate-500'
                  }`}
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              <div className="p-5 overflow-y-auto space-y-3">
                {modalError && (
                  <div
                    role="alert"
                    className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 p-3 text-xs font-semibold text-red-600 dark:text-red-400"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{modalError}</span>
                  </div>
                )}

                {loadingHistory ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-xs text-slate-500">
                    <Loader2 className="w-4 h-4 animate-spin text-red-600" />
                    <span>Memuat riwayat pemeriksaan…</span>
                  </div>
                ) : !history || history.length === 0 ? (
                  <div className="py-8 text-center text-xs text-slate-500">
                    Belum ada riwayat pemeriksaan tercatat untuk transaksi ini.
                  </div>
                ) : (
                  <div className="space-y-3">
                    {history.map((event) => {
                      const meta = ACTION_LABELS[event.action] || {
                        label: event.action,
                        tone: 'bg-slate-100 text-slate-700 border-slate-200 dark:bg-slate-800 dark:text-slate-200 dark:border-slate-700',
                      }
                      const snapStatus = String(event.snapshot.status || '')
                      const snapJumlah = event.snapshot.jumlah_realisasi
                      return (
                        <div
                          key={event.id}
                          className={`rounded-xl border p-3.5 text-xs space-y-2 ${
                            isDark
                              ? 'border-white/10 bg-slate-900/60'
                              : 'border-slate-200 bg-slate-50/70'
                          }`}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                              <span
                                className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-bold ${meta.tone}`}
                              >
                                {meta.label}
                              </span>
                              <span className="font-bold">
                                {event.actor_nama || `Pegawai #${event.actor_id}`}
                              </span>
                            </div>
                            <span className={`text-[11px] tabular-nums ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                              {new Date(event.recorded_at).toLocaleString('id-ID')}
                            </span>
                          </div>

                          <div
                            className={`grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 pt-2 border-t text-[11px] ${
                              isDark ? 'border-white/10 text-slate-300' : 'border-slate-200/80 text-slate-600'
                            }`}
                          >
                            <div>
                              <span className="font-semibold text-slate-500">Dokumen: </span>
                              <span className="font-semibold">{String(event.snapshot.nomor_dokumen || '—')}</span>
                            </div>
                            <div>
                              <span className="font-semibold text-slate-500">Status: </span>
                              <span className="font-semibold">{STATUS_LABELS[snapStatus] || snapStatus || '—'}</span>
                            </div>
                            <div>
                              <span className="font-semibold text-slate-500">Nominal: </span>
                              <span className="font-bold text-red-600 dark:text-red-400">
                                {snapJumlah !== undefined && snapJumlah !== null
                                  ? formatRupiah(String(snapJumlah))
                                  : 'Rp 0'}
                              </span>
                            </div>
                            <div>
                              <span className="font-semibold text-slate-500">Catatan: </span>
                              <span>{String(event.snapshot.catatan_verifikasi || '—')}</span>
                            </div>
                            <div className="sm:col-span-2">
                              <span className="font-semibold text-slate-500">Uraian: </span>
                              <span>{String(event.snapshot.uraian_kegiatan || '—')}</span>
                            </div>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>

              <div
                className={`px-5 py-3 border-t flex justify-end ${
                  isDark ? 'border-white/10 bg-[#0f172a]' : 'border-slate-200 bg-slate-50/70'
                }`}
              >
                <button
                  type="button"
                  onClick={() => setHistoryOpen(false)}
                  className={`px-4 py-1.5 rounded-xl border text-xs font-bold cursor-pointer ${
                    isDark
                      ? 'border-white/15 hover:bg-slate-800 text-slate-200'
                      : 'border-slate-300 hover:bg-slate-100 text-slate-700'
                  }`}
                >
                  Tutup
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* =============================================================== */}
      {/* MODAL 3: PEMERIKSAAN / VERIFIKASI INTERNAL                      */}
      {/* =============================================================== */}
      {canUsePortal &&
        reviewOpen &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 backdrop-blur-xs p-4"
            role="dialog"
            aria-modal="true"
            aria-label="Pemeriksaan Internal Realisasi"
            onClick={(e) => {
              if (e.target === e.currentTarget && !busy) setReviewOpen(false)
            }}
          >
            <div className={`${modalShellCls} max-w-lg`}>
              <div className={modalHeaderCls}>
                <div className="flex items-center gap-3 min-w-0">
                  <div className="p-2 rounded-xl bg-emerald-600/15 text-emerald-600 dark:text-emerald-400 shrink-0">
                    <ShieldCheck className="w-4 h-4" />
                  </div>
                  <div className="min-w-0">
                    <h3 className="text-sm font-bold truncate">Pemeriksaan Internal Transaksi</h3>
                    <p className={`text-[11px] truncate ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                      Dokumen {item.nomor_dokumen} · {item.tanggal_transaksi}
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setReviewOpen(false)}
                  className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
                    isDark ? 'hover:bg-slate-800 text-slate-400' : 'hover:bg-slate-200 text-slate-500'
                  }`}
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              <div className="p-5 overflow-y-auto space-y-4">
                {modalError && (
                  <div
                    role="alert"
                    className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 p-3 text-xs font-semibold text-red-600 dark:text-red-400"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{modalError}</span>
                  </div>
                )}

                <div
                  className={`rounded-xl border p-3.5 text-xs space-y-1.5 ${
                    isDark ? 'border-white/10 bg-slate-900/60' : 'border-slate-200 bg-slate-50'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-bold text-red-600 dark:text-red-400 flex items-center gap-1.5">
                      <FileText className="w-3.5 h-3.5" />
                      {item.nomor_dokumen}
                    </span>
                    <span className="font-black text-sm text-red-600 dark:text-red-400 tabular-nums">
                      {formatRupiah(item.jumlah_realisasi)}
                    </span>
                  </div>
                  <p className={isDark ? 'text-slate-300' : 'text-slate-700'}>
                    <span className="font-semibold">Akun:</span> {item.kode_akun} — {item.nama_akun}
                  </p>
                  <p className={isDark ? 'text-slate-300' : 'text-slate-700'}>
                    <span className="font-semibold">Uraian:</span> {item.uraian_kegiatan}
                  </p>
                  {hasBukti && (
                    <div className="pt-1.5">
                      <button
                        type="button"
                        disabled={busy}
                        onClick={handleDownloadBukti}
                        className={`${btnBase} ${
                          isDark
                            ? 'border-blue-800/80 bg-blue-950/60 text-blue-300 hover:bg-blue-900/70'
                            : 'border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100'
                        }`}
                      >
                        <Download className="w-3.5 h-3.5" />
                        <span>Unduh Berkas Bukti</span>
                      </button>
                    </div>
                  )}
                </div>

                <label className="block space-y-1.5">
                  <span className="flex items-center justify-between gap-2">
                    <span className={labelCls}>Catatan Pemeriksaan</span>
                    <CharLimit value={note} max={500} />
                  </span>
                  <textarea
                    rows={3}
                    maxLength={500}
                    className={inputCls}
                    placeholder="Catatan persetujuan (opsional) atau alasan pengembalian (wajib min. 3 karakter)…"
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                  />
                  <span className={`block text-[11px] ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
                    Tombol Kembalikan aktif setelah alasan diisi minimal 3 karakter.
                  </span>
                </label>

                <div
                  className={`flex flex-wrap items-center justify-end gap-2 pt-3 border-t ${
                    isDark ? 'border-white/10' : 'border-slate-200'
                  }`}
                >
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => setReviewOpen(false)}
                    className={`px-3.5 py-2 rounded-xl border text-xs font-bold cursor-pointer ${
                      isDark
                        ? 'border-white/15 hover:bg-slate-800 text-slate-200'
                        : 'border-slate-300 hover:bg-slate-100 text-slate-700'
                    }`}
                  >
                    Batal
                  </button>
                  <button
                    type="button"
                    disabled={busy || note.trim().length < 3}
                    onClick={() => void handleReviewAction('reject')}
                    className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-rose-600 text-xs font-bold text-white hover:bg-rose-700 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                  >
                    {busyAction === 'reject' ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <RotateCcw className="w-3.5 h-3.5" />
                    )}
                    <span>Kembalikan</span>
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleReviewAction('verify')}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-emerald-600 text-xs font-bold text-white hover:bg-emerald-700 cursor-pointer disabled:opacity-50"
                  >
                    {busyAction === 'verify' ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <CheckCircle2 className="w-3.5 h-3.5" />
                    )}
                    <span>Verifikasi Internal</span>
                  </button>
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* =============================================================== */}
      {/* MODAL 4: KONFIRMASI HAPUS DRAFT                                 */}
      {/* =============================================================== */}
      {canUsePortal &&
        deleteOpen &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 backdrop-blur-xs p-4"
            role="dialog"
            aria-modal="true"
            aria-label="Konfirmasi Hapus Draft"
            onClick={(e) => {
              if (e.target === e.currentTarget && !busy) setDeleteOpen(false)
            }}
          >
            <div className={`${modalShellCls} max-w-md`}>
              <div className={modalHeaderCls}>
                <div className="flex items-center gap-2.5">
                  <div className="p-2 rounded-xl bg-rose-500/15 text-rose-600 dark:text-rose-400">
                    <Trash2 className="w-4 h-4" />
                  </div>
                  <h3 className="text-sm font-bold">Hapus Draft Realisasi?</h3>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setDeleteOpen(false)}
                  className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
                    isDark ? 'hover:bg-slate-800 text-slate-400' : 'hover:bg-slate-200 text-slate-500'
                  }`}
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              <div className="p-5 space-y-4 text-xs">
                {modalError && (
                  <div
                    role="alert"
                    className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 p-3 font-semibold text-red-600 dark:text-red-400"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{modalError}</span>
                  </div>
                )}

                <p className={isDark ? 'text-slate-300' : 'text-slate-600'}>
                  Draft transaksi berikut akan dihapus dari daftar transaksi (jejak audit tetap tersimpan):
                </p>

                <div
                  className={`rounded-xl border p-3 space-y-1 ${
                    isDark ? 'border-white/10 bg-slate-900/60' : 'border-slate-200 bg-slate-50'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-bold text-red-600 dark:text-red-400">{item.nomor_dokumen}</span>
                    <span className="font-black tabular-nums">{formatRupiah(item.jumlah_realisasi)}</span>
                  </div>
                  <p className={`line-clamp-2 ${isDark ? 'text-slate-400' : 'text-slate-600'}`}>
                    {item.uraian_kegiatan}
                  </p>
                </div>

                <div className="flex items-center justify-end gap-2 pt-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => setDeleteOpen(false)}
                    className={`px-4 py-2 rounded-xl border font-bold cursor-pointer ${
                      isDark
                        ? 'border-white/15 hover:bg-slate-800 text-slate-200'
                        : 'border-slate-300 hover:bg-slate-100 text-slate-700'
                    }`}
                  >
                    Batal
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleConfirmDelete()}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-rose-600 font-bold text-white hover:bg-rose-700 cursor-pointer disabled:opacity-50"
                  >
                    {busyAction === 'delete' ? (
                      <>
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        <span>Menghapus…</span>
                      </>
                    ) : (
                      <>
                        <Trash2 className="w-3.5 h-3.5" />
                        <span>Ya, Hapus Draft</span>
                      </>
                    )}
                  </button>
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </>
  )
}
