import React, { useEffect, useState, useCallback } from 'react';
import { BackupJob, JobStatus, BackupFileEntry } from '../types';
import { useWebSocket } from '../hooks/useWebSocket';
import { useSearchParams } from 'react-router-dom';
import api from '../services/api';
import { RefreshCw, AlertCircle, WifiOff, Loader2, OctagonX, Trash2, RotateCcw, Minimize2, HardDriveDownload, Search, X, Download, FolderOpen, File } from 'lucide-react';
import Toast from '../components/UI/Toast';
import { formatDateTime } from '../utils/format';
import { useTimezone } from '../context/TimezoneContext';
import { useAuth } from '../hooks/useAuth';

function formatSpeed(bps: number): string {
  if (bps <= 0) return '—';
  const k = 1024;
  const sizes = ['B/s', 'KB/s', 'MB/s', 'GB/s'];
  const i = Math.min(Math.floor(Math.log(bps) / Math.log(k)), sizes.length - 1);
  return `${parseFloat((bps / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

function parseSpeedSamples(raw: string | null): number[] {
  if (!raw) return [];
  try {
    const pairs: [number, number][] = JSON.parse(raw);
    const speeds: number[] = [];
    for (let i = 1; i < pairs.length; i++) {
      const dt = pairs[i][0] - pairs[i - 1][0];
      const db = pairs[i][1] - pairs[i - 1][1];
      speeds.push(dt > 0 ? Math.max(0, db / dt) : 0);
    }
    return speeds;
  } catch {
    return [];
  }
}

function SpeedSparkline({ speeds }: { speeds: number[] }) {
  if (speeds.length < 2) return null;
  const max = Math.max(...speeds, 1);
  const W = 72, H = 20;
  const pts = speeds.map((s, i) => {
    const x = (i / (speeds.length - 1)) * W;
    const y = H - (s / max) * H;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  return (
    <svg width={W} height={H} className="overflow-visible">
      <polyline points={pts} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes === 0) return '—';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

function formatDuration(start: string | null, end: string | null): string {
  if (!start) return '—';
  const endTime = end ? new Date(end).getTime() : Date.now();
  const ms = endTime - new Date(start).getTime();
  if (ms < 0) return '—';
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

const statusStyles: Record<JobStatus, string> = {
  pending:  'bg-amber-900/40 text-amber-300 border border-amber-700/50',
  running:  'bg-blue-900/40 text-blue-300 border border-blue-700/50',
  success:  'bg-green-900/40 text-green-300 border border-green-700/50',
  failed:   'bg-red-900/40 text-red-300 border border-red-700/50',
};

const statusLabel: Record<JobStatus, string> = {
  pending: 'Pending',
  running: 'Running',
  success: 'Success',
  failed:  'Failed',
};

const typeStyles: Record<string, string> = {
  full:        'bg-purple-900/40 text-purple-300 border border-purple-700/50',
  incremental: 'bg-gray-800 text-gray-400 border border-gray-700',
  restore:     'bg-teal-900/40 text-teal-300 border border-teal-700/50',
};

interface WsBackupPayload {
  jobs?: BackupJob[];
  overview?: { recent_jobs?: BackupJob[] };
}

function mergeJobs(prev: BackupJob[], incoming: BackupJob[]): BackupJob[] {
  const map = new Map(prev.map((j) => [j.id, j]));
  for (const j of incoming) map.set(j.id, j);
  return Array.from(map.values()).sort(
    (a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
  );
}

export default function JobLog() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [jobs, setJobs] = useState<BackupJob[]>([]);
  const [loading, setLoading] = useState(true);
  const [statusFilter, setStatusFilter] = useState<JobStatus | 'all'>('all');
  const [typeFilter, setTypeFilter] = useState<'all' | 'full' | 'incremental' | 'restore'>('all');
  const [vmSearch, setVmSearch] = useState(searchParams.get('vm') ?? '');
  const [actionLoading, setActionLoading] = useState<Record<number, string>>({});
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [tick, setTick] = useState(0);
  const PAGE_SIZE = 100;
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);
  const [restoreConfirm, setRestoreConfirm] = useState<BackupJob | null>(null);
  const [restoreAltVm, setRestoreAltVm] = useState('');
  const [restorePowerOn, setRestorePowerOn] = useState(false);
  const [restoreOldOk, setRestoreOldOk] = useState(false);
  const [filesBrowse, setFilesBrowse] = useState<{ job: BackupJob; files: BackupFileEntry[] | null } | null>(null);
  const [filesLoading, setFilesLoading] = useState(false);
  const { timezone } = useTimezone();
  const isAdmin = !!useAuth().user?.is_admin;

  const { data: wsData, status: wsStatus } = useWebSocket<WsBackupPayload>('/ws/backups');

  const fetchJobs = useCallback(async (vm?: string) => {
    try {
      const params = new URLSearchParams();
      if (vm) params.set('vm_name', vm);
      else { params.set('limit', String(PAGE_SIZE)); params.set('offset', '0'); }
      const res = await api.get<BackupJob[]>(`/backups/jobs?${params}`);
      setJobs(res.data);
      setHasMore(!vm && res.data.length === PAGE_SIZE);
    } finally {
      setLoading(false);
    }
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const loadMore = async () => {
    setLoadingMore(true);
    try {
      const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(jobs.length) });
      if (vmSearch.trim()) params.set('vm_name', vmSearch.trim());
      const res = await api.get<BackupJob[]>(`/backups/jobs?${params}`);
      setJobs((prev) => [...prev, ...res.data]);
      setHasMore(res.data.length === PAGE_SIZE);
    } finally {
      setLoadingMore(false);
    }
  };

  // Initial load — if a vm param is in the URL, fetch that VM's full history
  useEffect(() => {
    const initialVm = searchParams.get('vm') ?? '';
    fetchJobs(initialVm || undefined);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!wsData) return;
    const incoming: BackupJob[] = (wsData.jobs && wsData.jobs.length >= 0)
      ? wsData.jobs
      : (wsData.overview?.recent_jobs ?? []);
    if (!incoming.length) return;

    if (vmSearch.trim()) {
      // VM filter is active — only merge jobs that match; never replace the full history
      setJobs((prev) => mergeJobs(prev, incoming.filter(
        (j) => j.vm_name.toLowerCase().includes(vmSearch.trim().toLowerCase())
      )));
    } else {
      setJobs(incoming);
    }
  }, [wsData]); // eslint-disable-line react-hooks/exhaustive-deps

  // Tick every second for running job durations
  useEffect(() => {
    const id = setInterval(() => setTick((t) => t + 1), 1000);
    return () => clearInterval(id);
  }, []);
  void tick;

  const setJobAction = (id: number, action: string) =>
    setActionLoading((prev) => ({ ...prev, [id]: action }));
  const clearJobAction = (id: number) =>
    setActionLoading((prev) => { const n = { ...prev }; delete n[id]; return n; });

  const handleStop = async (job: BackupJob) => {
    setJobAction(job.id, 'stop');
    try {
      const res = await api.post<BackupJob>(`/backups/jobs/${job.id}/stop`);
      setJobs((prev) => prev.map((j) => (j.id === job.id ? res.data : j)));
    } finally {
      clearJobAction(job.id);
    }
  };

  const handleDelete = async (job: BackupJob) => {
    if (!confirm(`Delete job #${job.id} for ${job.vm_name}?`)) return;
    setJobAction(job.id, 'delete');
    try {
      await api.delete(`/backups/jobs/${job.id}`);
      setJobs((prev) => prev.filter((j) => j.id !== job.id));
    } finally {
      clearJobAction(job.id);
    }
  };

  const handleCompact = async (job: BackupJob) => {
    setJobAction(job.id, 'compact');
    try {
      const res = await api.post<{ bytes_saved: number; files_processed: number }>(
        `/backups/jobs/${job.id}/compact`
      );
      const saved = res.data.bytes_saved;
      setToast({
        message: saved > 0
          ? `Compacted job #${job.id}: freed ${formatBytes(saved)} across ${res.data.files_processed} file(s)`
          : `Job #${job.id} already sparse — no additional space freed`,
        type: 'success',
      });
    } catch (e: unknown) {
      const msg = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? 'Compaction failed';
      setToast({ message: msg, type: 'error' });
    } finally {
      clearJobAction(job.id);
    }
  };

  const handleRestore = async (job: BackupJob) => {
    const altVm = restoreAltVm.trim();
    setRestoreConfirm(null);
    setRestoreAltVm('');
    setRestoreOldOk(false);
    setRestorePowerOn(false);
    setJobAction(job.id, 'restore');
    try {
      await api.post<BackupJob>(`/backups/jobs/${job.id}/restore`, {
        restore_vm_name: altVm || null,
        allow_unverified: restoreOldOk,
        power_on: restorePowerOn,
      });
      const target = altVm || job.vm_name;
      setToast({ message: `Restore job queued for ${target}`, type: 'success' });
      await fetchJobs();
    } catch (e: unknown) {
      const msg = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? 'Restore failed';
      setToast({ message: msg, type: 'error' });
    } finally {
      clearJobAction(job.id);
    }
  };

  const handleRetry = async (job: BackupJob) => {
    setJobAction(job.id, 'retry');
    try {
      const res = await api.post<BackupJob>(`/backups/jobs/${job.id}/retry`);
      setJobs((prev) => prev.map((j) => (j.id === job.id ? res.data : j)));
    } finally {
      clearJobAction(job.id);
    }
  };

  const exportCSV = () => {
    const header = ['ID', 'VM', 'Type', 'Status', 'Start', 'End', 'Duration', 'Size (bytes)', 'Total Size (bytes)', 'Error'];
    const rows = prefiltered.map((j) => [
      j.id,
      j.vm_name,
      j.type,
      j.status,
      j.start_time ?? '',
      j.end_time ?? '',
      j.start_time && j.end_time
        ? String(Math.round((new Date(j.end_time).getTime() - new Date(j.start_time).getTime()) / 1000)) + 's'
        : '',
      j.size_bytes,
      j.total_size_bytes,
      (j.error_message ?? '').replace(/"/g, '""'),
    ].map((v) => `"${v}"`).join(','));
    const csv = [header.join(','), ...rows].join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `job-log-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const browseFiles = async (job: BackupJob) => {
    setFilesBrowse({ job, files: null });
    setFilesLoading(true);
    try {
      const res = await api.get<BackupFileEntry[]>(`/backups/jobs/${job.id}/files`);
      setFilesBrowse({ job, files: res.data });
    } catch {
      setFilesBrowse({ job, files: [] });
    } finally {
      setFilesLoading(false);
    }
  };

  const vmSearchLower = vmSearch.trim().toLowerCase();
  const prefiltered = jobs
    .filter((j) => statusFilter === 'all' || j.status === statusFilter)
    .filter((j) => typeFilter === 'all' || j.type === typeFilter)
    .filter((j) => !vmSearchLower || j.vm_name.toLowerCase().includes(vmSearchLower));

  const counts = {
    all:     jobs.length,
    pending: jobs.filter((j) => j.status === 'pending').length,
    running: jobs.filter((j) => j.status === 'running').length,
    success: jobs.filter((j) => j.status === 'success').length,
    failed:  jobs.filter((j) => j.status === 'failed').length,
  };

  const typeCounts = {
    all:         jobs.length,
    full:        jobs.filter((j) => j.type === 'full').length,
    incremental: jobs.filter((j) => j.type === 'incremental').length,
    restore:     jobs.filter((j) => j.type === 'restore').length,
  };

  // Keep ?vm= in sync and re-fetch whenever the VM filter changes
  const handleVmSearch = (val: string) => {
    setVmSearch(val);
    if (val.trim()) {
      setSearchParams({ vm: val.trim() }, { replace: true });
      fetchJobs(val.trim());
    } else {
      setSearchParams({}, { replace: true });
      fetchJobs();
    }
  };

  const connectionIndicator = () => {
    switch (wsStatus) {
      case 'connected':
        return (
          <span className="flex items-center gap-1.5 text-xs text-green-400">
            <span className="relative flex h-2 w-2">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-75" />
              <span className="relative inline-flex rounded-full h-2 w-2 bg-green-400" />
            </span>
            Live
          </span>
        );
      case 'connecting':
        return (
          <span className="flex items-center gap-1.5 text-xs text-amber-400">
            <Loader2 className="w-3 h-3 animate-spin" />
            Connecting
          </span>
        );
      default:
        return (
          <span className="flex items-center gap-1.5 text-xs text-gray-500">
            <WifiOff className="w-3 h-3" />
            Disconnected
          </span>
        );
    }
  };

  return (
    <div className="space-y-6">
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}

      {/* Restore confirmation modal */}
      {restoreConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm">
          <div className="bg-gray-900 border border-gray-700 rounded-xl p-6 max-w-md w-full mx-4 shadow-2xl">
            <div className="flex items-start gap-3 mb-4">
              <HardDriveDownload className="w-6 h-6 text-teal-400 shrink-0 mt-0.5" />
              <div>
                <h2 className="text-white font-semibold text-base">Restore VM from Backup?</h2>
                <p className="text-gray-400 text-sm mt-1">
                  Restoring <span className="text-white font-medium">{restoreConfirm.vm_name}</span> from job #{restoreConfirm.id}.
                </p>
              </div>
            </div>
            <div className="bg-red-950/40 border border-red-800/50 rounded-lg p-3 mb-4 text-sm text-red-300">
              <strong className="text-red-400">Warning:</strong> The target VM will be powered off and its disk contents will be <strong>permanently overwritten</strong>. This cannot be undone.
            </div>
            <div className="space-y-3 mb-5">
              <div>
                <label className="label">Alternate VM Name <span className="text-gray-600 font-normal">(optional)</span></label>
                <input
                  className="input"
                  placeholder={restoreConfirm.vm_name}
                  value={restoreAltVm}
                  onChange={(e) => setRestoreAltVm(e.target.value)}
                />
                <p className="text-xs text-gray-500 mt-1">Leave blank to restore to the original VM.</p>
              </div>
              <label className="flex items-start gap-2 text-sm text-gray-300 cursor-pointer">
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={restorePowerOn}
                  onChange={(e) => setRestorePowerOn(e.target.checked)}
                />
                <span>
                  Power on the VM when the restore finishes
                  {restoreAltVm.trim() && (
                    <span className="block text-xs text-amber-300 mt-0.5">
                      The restored VM will use the original's IP address and hostname. Make sure they can't conflict.
                    </span>
                  )}
                </span>
              </label>
              {!restoreConfirm.verified && (
                <label className="flex items-start gap-2 p-3 rounded-lg bg-amber-950/30 border border-amber-800/40 text-xs text-amber-300 cursor-pointer">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    checked={restoreOldOk}
                    onChange={(e) => setRestoreOldOk(e.target.checked)}
                  />
                  <span>
                    This backup was made before backups were verified. Its disks may be much older
                    than its date, and restoring it could roll the VM back months. Restore it anyway.
                  </span>
                </label>
              )}
            </div>
            <div className="flex gap-3 justify-end">
              <button
                onClick={() => { setRestoreConfirm(null); setRestoreAltVm(''); setRestoreOldOk(false); setRestorePowerOn(false); }}
                className="px-4 py-2 text-sm rounded-lg bg-gray-800 text-gray-300 hover:bg-gray-700 transition-colors"
              >
                Cancel
              </button>
              <button
                onClick={() => handleRestore(restoreConfirm)}
                disabled={!restoreConfirm.verified && !restoreOldOk}
                className="disabled:opacity-40 disabled:cursor-not-allowed px-4 py-2 text-sm rounded-lg bg-teal-700 text-white hover:bg-teal-600 transition-colors font-medium"
              >
                Restore VM
              </button>
            </div>
          </div>
        </div>
      )}
      {/* File browser modal */}
      {filesBrowse && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm">
          <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-lg mx-4 shadow-2xl">
            <div className="flex items-center justify-between px-5 py-4 border-b border-gray-800">
              <div className="flex items-center gap-2">
                <FolderOpen className="w-5 h-5 text-yellow-400" />
                <div>
                  <div className="text-sm font-semibold text-white">Backup Files — {filesBrowse.job.vm_name}</div>
                  <div className="text-xs text-gray-500">Job #{filesBrowse.job.id} · {filesBrowse.job.type}</div>
                </div>
              </div>
              <button onClick={() => setFilesBrowse(null)} className="text-gray-400 hover:text-white">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="max-h-96 overflow-y-auto">
              {filesLoading ? (
                <div className="flex items-center justify-center py-10 text-gray-500">
                  <Loader2 className="w-5 h-5 animate-spin mr-2" /> Loading...
                </div>
              ) : !filesBrowse.files || filesBrowse.files.length === 0 ? (
                <div className="text-center py-10 text-gray-500 text-sm">
                  No files found — backup directory may be on an unsupported target type or not accessible.
                </div>
              ) : (
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-gray-800 text-xs text-gray-500 uppercase">
                      <th className="px-4 py-2 text-left font-medium">Name</th>
                      <th className="px-4 py-2 text-right font-medium">Size</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-800/50">
                    {filesBrowse.files.map((f) => (
                      <tr key={f.name} className="hover:bg-gray-800/30">
                        <td className="px-4 py-2 flex items-center gap-2">
                          {f.is_dir
                            ? <FolderOpen className="w-3.5 h-3.5 text-yellow-400/70 shrink-0" />
                            : <File className="w-3.5 h-3.5 text-gray-500 shrink-0" />}
                          <span className="font-mono text-xs text-gray-300 truncate">{f.name}</span>
                        </td>
                        <td className="px-4 py-2 text-right font-mono text-xs text-gray-400">
                          {f.is_dir ? '—' : formatBytes(f.size_bytes)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
            <div className="px-5 py-3 border-t border-gray-800 text-xs text-gray-600">
              {filesBrowse.files ? `${filesBrowse.files.length} item${filesBrowse.files.length !== 1 ? 's' : ''}` : ''}
            </div>
          </div>
        </div>
      )}

      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-white">Job Log</h1>
          <p className="text-gray-500 text-sm">History of all backup jobs</p>
        </div>
        <div className="flex items-center gap-4">
          {connectionIndicator()}
          <button
            onClick={exportCSV}
            disabled={prefiltered.length === 0}
            className="flex items-center gap-2 text-sm text-gray-400 hover:text-white transition-colors disabled:opacity-40"
            title="Export current view as CSV"
          >
            <Download className="w-4 h-4" /> Export
          </button>
          <button
            onClick={() => fetchJobs(vmSearch.trim() || undefined)}
            className="flex items-center gap-2 text-sm text-gray-400 hover:text-white transition-colors"
          >
            <RefreshCw className="w-4 h-4" /> Refresh
          </button>
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-col sm:flex-row gap-3">
        {/* VM search */}
        <div className="relative flex-1 max-w-xs">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-gray-500 pointer-events-none" />
          <input
            type="text"
            placeholder="Search VMs..."
            value={vmSearch}
            onChange={(e) => handleVmSearch(e.target.value)}
            className="input pl-8 pr-8 text-sm w-full"
          />
          {vmSearch && (
            <button
              onClick={() => handleVmSearch('')}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-500 hover:text-white"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          )}
        </div>

        <div className="flex flex-wrap gap-2 items-center">
          {/* Status pills */}
          <div className="flex gap-1">
            {(['all', 'pending', 'running', 'success', 'failed'] as const).map((s) => (
              <button
                key={s}
                onClick={() => setStatusFilter(s)}
                className={`px-2.5 py-1 rounded-full text-xs font-medium transition-colors ${
                  statusFilter === s ? 'bg-primary-600 text-white' : 'bg-gray-800 text-gray-400 hover:text-white'
                }`}
              >
                {s === 'all' ? 'All' : statusLabel[s]}
                <span className="ml-1 opacity-70">{counts[s]}</span>
              </button>
            ))}
          </div>

          <div className="w-px h-4 bg-gray-700 hidden sm:block" />

          {/* Type pills */}
          <div className="flex gap-1">
            {(['all', 'full', 'incremental', 'restore'] as const).map((t) => (
              <button
                key={t}
                onClick={() => setTypeFilter(t)}
                className={`px-2.5 py-1 rounded-full text-xs font-medium transition-colors capitalize ${
                  typeFilter === t ? 'bg-primary-600 text-white' : 'bg-gray-800 text-gray-400 hover:text-white'
                }`}
              >
                {t === 'all' ? 'All types' : t}
                <span className="ml-1 opacity-70">{typeCounts[t]}</span>
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Table */}
      <div className="card overflow-hidden p-0">
        {loading ? (
          <div className="p-6 space-y-3">
            {[...Array(5)].map((_, i) => <div key={i} className="skeleton h-10 rounded-lg" />)}
          </div>
        ) : prefiltered.length === 0 ? (
          <div className="py-16 text-center text-gray-500">No jobs match the current filters.</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-800 text-left text-xs text-gray-500 uppercase tracking-wide">
                  <th className="px-4 py-3 font-medium">VM</th>
                  <th className="px-4 py-3 font-medium">Type</th>
                  <th className="px-4 py-3 font-medium">Status</th>
                  <th className="px-4 py-3 font-medium">Start</th>
                  <th className="px-4 py-3 font-medium">Duration</th>
                  <th className="px-4 py-3 font-medium">Size</th>
                  <th className="px-4 py-3 font-medium"></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-800/60">
                {prefiltered.map((job) => {
                  const busy = actionLoading[job.id];
                  const isActive = job.status === 'running' || job.status === 'pending';
                  return (
                    <React.Fragment key={job.id}>
                      <tr className={`transition-colors ${job.status === 'running' ? 'bg-blue-950/20' : 'hover:bg-gray-800/30'}`}>
                        <td className="px-4 py-3 font-medium text-white">
                          <button
                            onClick={() => handleVmSearch(job.vm_name)}
                            className="hover:text-primary-400 transition-colors text-left"
                            title="Filter by this VM"
                          >
                            {job.vm_name}
                          </button>
                        </td>
                        <td className="px-4 py-3">
                          <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${typeStyles[job.type] ?? ''}`}>
                            {job.type}
                          </span>
                          {job.retry_count > 0 && (
                            <span className="ml-1 px-1.5 py-0.5 rounded text-xs font-medium bg-amber-900/40 text-amber-400 border border-amber-700/50">
                              retry
                            </span>
                          )}
                        </td>
                        <td className="px-4 py-3">
                          {(() => {
                            const msgLines = (job.progress_message || '').split('\n');
                            const mainMsg = msgLines[0];
                            const serverLine = msgLines.find(l => l.startsWith('server:'));
                            const folderLine = msgLines.find(l => l.startsWith('folder:'));
                            const serverVal = serverLine ? serverLine.slice(7) : null;
                            const folderVal = folderLine ? folderLine.slice(7) : null;
                            const speeds = parseSpeedSamples(job.speed_samples);
                            const currentSpeed = speeds.length > 0 ? speeds[speeds.length - 1] : 0;
                            const showProgress = job.status === 'running' && job.total_size_bytes > 0;
                            return (
                              <div className="flex items-start justify-between gap-3">
                                {/* Left: badge + text messages */}
                                <div className="min-w-0">
                                  <span className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-xs font-medium ${statusStyles[job.status]}`}>
                                    {job.status === 'running' && (
                                      <span className="relative flex h-1.5 w-1.5">
                                        <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
                                        <span className="relative inline-flex rounded-full h-1.5 w-1.5 bg-blue-400" />
                                      </span>
                                    )}
                                    {statusLabel[job.status]}
                                  </span>
                                  {mainMsg && (job.status === 'running' || job.status === 'pending') && (
                                    <div className="flex items-center gap-1.5 mt-1">
                                      <Loader2 className="w-3 h-3 text-blue-400 animate-spin shrink-0" />
                                      <span className="text-xs text-blue-300/80">{mainMsg}</span>
                                    </div>
                                  )}
                                  {serverVal && (
                                    <div className="mt-0.5 text-xs text-gray-500 pl-4.5">
                                      <span className="text-gray-600">Backup server:</span> {serverVal}
                                    </div>
                                  )}
                                  {folderVal && (
                                    <div className="mt-0.5 text-xs text-gray-500 pl-4.5 break-all">
                                      <span className="text-gray-600">Backup folder:</span> {folderVal}
                                    </div>
                                  )}
                                  {job.progress_message && job.status === 'failed' && (
                                    <div className="mt-1 text-xs text-gray-500">
                                      Failed at: {mainMsg}
                                    </div>
                                  )}
                                </div>
                                {/* Right: progress bar + sparkline */}
                                {showProgress && (
                                  <div className="shrink-0 w-40 text-right">
                                    <div className="flex justify-between text-xs text-gray-500 mb-0.5">
                                      <span>{formatBytes(job.size_bytes)}</span>
                                      <span>{Math.min(100, Math.round((job.size_bytes / job.total_size_bytes) * 100))}%</span>
                                    </div>
                                    <div className="w-full bg-gray-800 rounded-full h-1.5">
                                      <div
                                        className="h-1.5 rounded-full bg-blue-500 transition-all duration-1000"
                                        style={{ width: `${Math.min(100, (job.size_bytes / job.total_size_bytes) * 100)}%` }}
                                      />
                                    </div>
                                    <div className="text-xs text-gray-600 mt-0.5">of {formatBytes(job.total_size_bytes)}</div>
                                    {speeds.length >= 2 && (
                                      <div className="mt-1.5 flex items-center justify-end gap-2">
                                        <span className="text-blue-400/70"><SpeedSparkline speeds={speeds} /></span>
                                        <span className="text-xs text-blue-300/80 tabular-nums">{formatSpeed(currentSpeed)}</span>
                                      </div>
                                    )}
                                  </div>
                                )}
                              </div>
                            );
                          })()}
                        </td>
                        <td className="px-4 py-3 text-gray-400 tabular-nums">
                          {formatDateTime(job.start_time, timezone)}
                        </td>
                        <td className="px-4 py-3 text-gray-400 tabular-nums">
                          {formatDuration(job.start_time, job.end_time)}
                        </td>
                        <td className="px-4 py-3 tabular-nums">
                          {job.status === 'success' && job.total_size_bytes > 0 ? (
                            <div>
                              <div className="text-gray-300">{formatBytes(job.total_size_bytes)}</div>
                              <div className="text-xs mt-0.5">
                                {job.size_bytes > 0
                                  ? <span className="text-emerald-400">{formatBytes(job.size_bytes)} new</span>
                                  : <span className="text-gray-600">deduplicated</span>}
                              </div>
                            </div>
                          ) : job.total_size_bytes > 0 ? (
                            <span className="text-gray-400">{formatBytes(job.size_bytes)} <span className="text-gray-600">/ {formatBytes(job.total_size_bytes)}</span></span>
                          ) : (
                            <span className="text-gray-400">{formatBytes(job.size_bytes)}</span>
                          )}
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-1 justify-end">
                            {isAdmin && isActive && (
                              <button
                                onClick={() => handleStop(job)}
                                disabled={!!busy}
                                title="Stop job"
                                className="p-1.5 rounded text-red-500 hover:text-red-400 hover:bg-red-900/20 transition-colors disabled:opacity-40"
                              >
                                {busy === 'stop'
                                  ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                  : <OctagonX className="w-3.5 h-3.5" />
                                }
                              </button>
                            )}
                            {job.status === 'failed' && (isAdmin || job.type !== 'restore') && (
                              <button
                                onClick={() => handleRetry(job)}
                                disabled={!!busy}
                                title="Retry job"
                                className="p-1.5 rounded text-amber-500 hover:text-amber-400 hover:bg-amber-900/20 transition-colors disabled:opacity-40"
                              >
                                {busy === 'retry'
                                  ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                  : <RotateCcw className="w-3.5 h-3.5" />
                                }
                              </button>
                            )}
                            {isAdmin && job.status === 'success' && (
                              <button
                                onClick={() => handleCompact(job)}
                                disabled={!!busy}
                                title="Compact: punch holes over zero blocks to reclaim disk space"
                                className="p-1.5 rounded text-gray-500 hover:text-cyan-400 hover:bg-cyan-900/20 transition-colors disabled:opacity-40"
                              >
                                {busy === 'compact'
                                  ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                  : <Minimize2 className="w-3.5 h-3.5" />
                                }
                              </button>
                            )}
                            {job.status === 'success' && (
                              <button
                                onClick={() => browseFiles(job)}
                                disabled={!!busy}
                                title="Browse backup files"
                                className="p-1.5 rounded text-gray-500 hover:text-yellow-400 hover:bg-yellow-900/20 transition-colors disabled:opacity-40"
                              >
                                <FolderOpen className="w-3.5 h-3.5" />
                              </button>
                            )}
                            {isAdmin && job.status === 'success' && job.type !== 'restore' && (
                              <button
                                onClick={() => setRestoreConfirm(job)}
                                disabled={!!busy}
                                title="Restore VM from this backup"
                                className="p-1.5 rounded text-gray-500 hover:text-teal-400 hover:bg-teal-900/20 transition-colors disabled:opacity-40"
                              >
                                {busy === 'restore'
                                  ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                  : <HardDriveDownload className="w-3.5 h-3.5" />
                                }
                              </button>
                            )}
                            {isAdmin && !isActive && (
                              <button
                                onClick={() => handleDelete(job)}
                                disabled={!!busy}
                                title="Delete job record"
                                className="p-1.5 rounded text-red-500 hover:text-red-400 hover:bg-red-900/20 transition-colors disabled:opacity-40"
                              >
                                {busy === 'delete'
                                  ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                  : <Trash2 className="w-3.5 h-3.5" />
                                }
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                      {job.error_message && (
                        <tr className="bg-red-950/20">
                          <td colSpan={7} className="px-4 pb-3 pt-0">
                            <div className="flex items-start gap-2 text-xs text-red-400">
                              <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                              {job.error_message}
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {hasMore && (
          <div className="px-4 py-3 border-t border-gray-800 text-center">
            <button
              onClick={loadMore}
              disabled={loadingMore}
              className="text-sm text-gray-400 hover:text-white transition-colors disabled:opacity-50 flex items-center gap-2 mx-auto"
            >
              {loadingMore
                ? <><Loader2 className="w-4 h-4 animate-spin" /> Loading...</>
                : `Load more (showing ${jobs.length})`
              }
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
