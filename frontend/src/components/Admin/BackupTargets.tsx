import React, { useState, useEffect } from 'react';
import { BackupTarget, BackupTargetCreate, TargetType } from '../../types';
import api, { apiError } from '../../services/api';
import { Database, Fingerprint,
  Plus, Pencil, Trash2, HardDrive, Cloud, Server, Folder, Terminal,
  X, RefreshCw, AlertCircle, ChevronRight, ChevronLeft,
  FolderOpen, Loader2,
} from 'lucide-react';
import IdentityModal from './IdentityModal';
import { formatDistanceToNow } from '../../utils/format';
import Toast from '../UI/Toast';

const typeIcon = (type: TargetType) => {
  switch (type) {
    case 'local': return <Folder className="w-5 h-5" />;
    case 'nfs': return <Server className="w-5 h-5" />;
    case 'smb': return <Server className="w-5 h-5" />;
    case 's3': return <Cloud className="w-5 h-5" />;
    case 'ssh': return <Terminal className="w-5 h-5" />;
    default: return <HardDrive className="w-5 h-5" />;
  }
};

const typeColors: Record<TargetType, string> = {
  local: 'text-blue-400',
  nfs: 'text-purple-400',
  smb: 'text-yellow-400',
  s3: 'text-green-400',
  ssh: 'text-cyan-400',
};

function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

interface BrowseEntry {
  name: string;
  path: string;
}

interface BrowseResult {
  current_path: string;
  parent_path: string | null;
  entries: BrowseEntry[];
}

interface DirectoryBrowserProps {
  type: TargetType;
  host: string;
  username: string;
  password: string;
  onSelect: (path: string) => void;
}

function DirectoryBrowser({ type, host, username, password, onSelect }: DirectoryBrowserProps) {
  const [result, setResult] = useState<BrowseResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [currentPath, setCurrentPath] = useState('');

  const browse = async (path: string) => {
    setLoading(true);
    setError('');
    try {
      const res = await api.post<BrowseResult>('/admin/backup-targets/browse', {
        type,
        host: host || undefined,
        username: username || undefined,
        password: password || undefined,
        path,
      });
      setResult(res.data);
      setCurrentPath(path);
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setError(msg || 'Failed to browse');
    } finally {
      setLoading(false);
    }
  };

  // Auto-browse on first mount
  useEffect(() => {
    browse('');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const breadcrumbs = () => {
    if (!result) return null;
    if (type === 'nfs') return <span className="text-xs text-gray-400">NFS Exports on {host}</span>;
    if (!currentPath) return <span className="text-xs text-gray-400">{type === 'smb' ? 'Shares' : '/'}</span>;
    if (type === 'ssh' && !currentPath) return <span className="text-xs text-gray-400">/</span>;
    const parts = currentPath.replace(/^\//, '').split('/').filter(Boolean);
    return (
      <div className="flex items-center gap-1 text-xs text-gray-400 flex-wrap">
        <button
          onClick={() => browse('')}
          className="hover:text-white transition-colors"
        >
          {type === 'smb' ? 'Shares' : '/'}
        </button>
        {parts.map((part, i) => {
          const pathTo = (type === 'local' || type === 'ssh')
            ? '/' + parts.slice(0, i + 1).join('/')
            : parts.slice(0, i + 1).join('/');
          return (
            <React.Fragment key={i}>
              <ChevronRight className="w-3 h-3 shrink-0" />
              <button onClick={() => browse(pathTo)} className="hover:text-white transition-colors truncate max-w-[120px]">
                {part}
              </button>
            </React.Fragment>
          );
        })}
      </div>
    );
  };

  // For local/SSH: use absolute path. For SMB: use "ShareName/subpath" as-is.
  // For NFS: entries are absolute export paths — handled inline.
  const displayPath = (type === 'local' || type === 'ssh')
    ? (currentPath || '/')
    : currentPath || '';

  return (
    <div className="mt-2 border border-gray-700 rounded-lg overflow-hidden bg-gray-950">
      {/* Toolbar */}
      <div className="flex items-center justify-between px-3 py-2 border-b border-gray-800 bg-gray-900">
        <div className="flex items-center gap-2 min-w-0">
          <FolderOpen className="w-4 h-4 text-yellow-400 shrink-0" />
          {breadcrumbs()}
        </div>
        <div className="flex items-center gap-2 shrink-0 ml-2">
          {result?.parent_path !== undefined && result.parent_path !== null && (
            <button
              onClick={() => browse(result.parent_path!)}
              className="text-gray-400 hover:text-white p-1 transition-colors"
              title="Go up"
            >
              <ChevronLeft className="w-4 h-4" />
            </button>
          )}
          <button
            onClick={() => browse(currentPath)}
            className="text-gray-400 hover:text-white p-1 transition-colors"
            title="Refresh"
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {/* Select current directory button */}
      {displayPath && type !== 'nfs' && (
        <div className="px-3 py-1.5 border-b border-gray-800 bg-gray-900/50">
          <button
            onClick={() => onSelect(displayPath)}
            className="text-xs text-indigo-400 hover:text-indigo-300 transition-colors font-mono"
          >
            Select: {displayPath}
          </button>
        </div>
      )}

      {/* Content */}
      <div className="max-h-48 overflow-y-auto">
        {loading ? (
          <div className="flex items-center justify-center py-6 text-gray-500">
            <Loader2 className="w-4 h-4 animate-spin mr-2" />
            <span className="text-sm">Loading...</span>
          </div>
        ) : error ? (
          <div className="flex items-start gap-2 p-3 text-xs text-red-400">
            <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>{error}</span>
          </div>
        ) : !result || result.entries.length === 0 ? (
          <div className="text-center py-6 text-xs text-gray-600">No directories found</div>
        ) : (
          <ul>
            {result.entries.map((entry) => (
              <li key={entry.path}>
                <button
                  onClick={() => {
                    if (type === 'nfs') {
                      onSelect(entry.path);
                    } else {
                      browse(entry.path);
                    }
                  }}
                  className="w-full flex items-center gap-2 px-3 py-2 text-sm text-gray-300 hover:bg-gray-800 hover:text-white transition-colors text-left"
                >
                  {type === 'nfs' ? (
                    <Server className="w-3.5 h-3.5 text-purple-400 shrink-0" />
                  ) : type === 'ssh' ? (
                    <Folder className="w-3.5 h-3.5 text-cyan-400/70 shrink-0" />
                  ) : (
                    <Folder className="w-3.5 h-3.5 text-yellow-400/70 shrink-0" />
                  )}
                  <span className="truncate font-mono text-xs">{entry.name}</span>
                  {type !== 'nfs' && <ChevronRight className="w-3 h-3 text-gray-600 ml-auto shrink-0" />}
                  {type === 'nfs' && <span className="ml-auto text-xs text-indigo-400 shrink-0">Select</span>}
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

interface TargetFormProps {
  target?: BackupTarget | null;
  onSubmit: (data: BackupTargetCreate) => Promise<void>;
  onCancel: () => void;
}

function TargetForm({ target, onSubmit, onCancel }: TargetFormProps) {
  const [form, setForm] = useState<BackupTargetCreate>({
    name: target?.name ?? '',
    type: target?.type ?? 'local',
    path: target?.path ?? '',
    host: target?.host ?? '',
    username: target?.username ?? '',
    password: '',
    is_active: target?.is_active ?? true,
  });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [showBrowser, setShowBrowser] = useState(false);

  // Reset browser when type/host/credentials change meaningfully
  const canBrowse = form.type !== 's3' && (
    form.type === 'local' ||
    (form.type === 'nfs' && !!form.host) ||
    (form.type === 'smb' && !!form.host) ||
    (form.type === 'ssh' && !!form.host)
  );

  const handleTypeChange = (newType: TargetType) => {
    setForm({ ...form, type: newType, path: '', host: '', username: '', password: '' });
    setShowBrowser(false);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);
    try {
      await onSubmit(form);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'An error occurred');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4 overflow-y-auto">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-md shadow-2xl my-4">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">
            {target ? 'Edit Backup Target' : 'Add Backup Target'}
          </h2>
          <button onClick={onCancel} className="text-gray-400 hover:text-white">
            <X className="w-5 h-5" />
          </button>
        </div>
        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {error && (
            <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3">{error}</div>
          )}
          <div>
            <label className="label">Name</label>
            <input className="input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required />
          </div>
          <div>
            <label className="label">Type</label>
            <select className="input" value={form.type} onChange={(e) => handleTypeChange(e.target.value as TargetType)}>
              <option value="local">Local</option>
              <option value="nfs">NFS</option>
              <option value="smb">SMB</option>
              <option value="s3">S3</option>
              <option value="ssh">SSH/SCP</option>
            </select>
          </div>

          {/* Host — NFS / SMB / S3 / SSH */}
          {(form.type === 'nfs' || form.type === 'smb' || form.type === 's3' || form.type === 'ssh') && (
            <div>
              <label className="label">{form.type === 's3' ? 'Bucket/Endpoint' : 'Host'}</label>
              <input
                className="input"
                value={form.host ?? ''}
                onChange={(e) => { setForm({ ...form, host: e.target.value }); setShowBrowser(false); }}
                placeholder={form.type === 'nfs' ? '192.168.1.10' : form.type === 'smb' ? 'nas.local' : form.type === 'ssh' ? '192.168.1.10' : 's3.amazonaws.com'}
              />
            </div>
          )}

          {/* Credentials — SMB / S3 / SSH */}
          {(form.type === 'smb' || form.type === 's3' || form.type === 'ssh') && (
            <>
              <div>
                <label className="label">{form.type === 's3' ? 'Access Key' : 'Username'}</label>
                <input
                  className="input"
                  value={form.username ?? ''}
                  onChange={(e) => { setForm({ ...form, username: e.target.value }); setShowBrowser(false); }}
                />
              </div>
              <div>
                <label className="label">
                  {form.type === 's3' ? 'Secret Key' : 'Password'}
                  {target && <span className="ml-2 text-xs font-normal text-gray-500">(leave blank to keep current)</span>}
                </label>
                <input
                  type="password"
                  className="input"
                  value={form.password ?? ''}
                  placeholder={target ? '••••••••' : ''}
                  onChange={(e) => { setForm({ ...form, password: e.target.value }); setShowBrowser(false); }}
                />
              </div>
            </>
          )}

          {/* Path — Local / NFS / SMB / SSH */}
          {(form.type === 'local' || form.type === 'nfs' || form.type === 'smb' || form.type === 'ssh') && (
            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="label mb-0">
                  {form.type === 'local' ? 'Path' : form.type === 'nfs' ? 'Export Path' : form.type === 'ssh' ? 'Remote Path' : 'Share Path'}
                </label>
                {canBrowse && (
                  <button
                    type="button"
                    onClick={() => setShowBrowser(!showBrowser)}
                    className="flex items-center gap-1 text-xs text-indigo-400 hover:text-indigo-300 transition-colors"
                  >
                    <FolderOpen className="w-3.5 h-3.5" />
                    {showBrowser ? 'Hide browser' : 'Browse'}
                  </button>
                )}
              </div>
              <input
                className="input font-mono text-sm"
                value={form.path ?? ''}
                onChange={(e) => setForm({ ...form, path: e.target.value })}
                placeholder={form.type === 'local' ? '/mnt/backups' : form.type === 'nfs' ? '/export/backups' : form.type === 'ssh' ? '/home/backups' : '/Backups'}
              />
              {showBrowser && canBrowse && (
                <DirectoryBrowser
                  type={form.type}
                  host={form.host ?? ''}
                  username={form.username ?? ''}
                  password={form.password ?? ''}
                  onSelect={(path) => {
                    setForm({ ...form, path });
                    setShowBrowser(false);
                  }}
                />
              )}
            </div>
          )}

          <div className="flex gap-3 pt-2">
            <button type="button" onClick={onCancel} className="btn-secondary flex-1">Cancel</button>
            <button type="submit" disabled={loading} className="btn-primary flex-1">
              {loading ? (target ? 'Saving...' : 'Adding & testing...') : target ? 'Update' : 'Add'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function BackupTargets() {
  const [targets, setTargets] = useState<BackupTarget[]>([]);
  const [loading, setLoading] = useState(true);
  const [showForm, setShowForm] = useState(false);
  const [savingDb, setSavingDb] = useState<number | null>(null);
  const [identityOf, setIdentityOf] = useState<BackupTarget | null>(null);
  const [editTarget, setEditTarget] = useState<BackupTarget | null>(null);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  useEffect(() => { fetchTargets(); }, []);

  const fetchTargets = async () => {
    try {
      const res = await api.get<BackupTarget[]>('/admin/backup-targets');
      setTargets(res.data);
    } catch {
      setToast({ message: 'Failed to load targets', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const handleCreate = async (data: BackupTargetCreate) => {
    const res = await api.post<BackupTarget>('/admin/backup-targets', data);
    setTargets([...targets, res.data]);
    setShowForm(false);
    if (res.data.is_active) {
      setToast({ message: 'Target added and validated successfully', type: 'success' });
    } else {
      setToast({ message: `Target added but validation failed: ${res.data.validation_error}`, type: 'error' });
    }
  };

  const saveDatabase = async (id: number) => {
    setSavingDb(id);
    try {
      const res = await api.post<BackupTarget>(`/admin/backup-targets/${id}/app-backup`);
      setTargets((prev) => prev.map((t) => (t.id === id ? res.data : t)));
      setToast({ message: 'Application database saved', type: 'success' });
    } catch (e) {
      setToast({ message: `Not saved: ${apiError(e, 'unknown error')}`, type: 'error' });
      fetchTargets();
    } finally {
      setSavingDb(null);
    }
  };

  const handleRevalidate = async (id: number) => {
    try {
      const res = await api.post<BackupTarget>(`/admin/backup-targets/${id}/validate`);
      setTargets(targets.map((t) => (t.id === id ? res.data : t)));
      if (res.data.is_active) {
        setToast({ message: 'Validation passed — target is now active', type: 'success' });
      } else {
        setToast({ message: `Validation failed: ${res.data.validation_error}`, type: 'error' });
      }
    } catch {
      setToast({ message: 'Failed to run validation', type: 'error' });
    }
  };

  const handleUpdate = async (data: BackupTargetCreate) => {
    if (!editTarget) return;
    const res = await api.put<BackupTarget>(`/admin/backup-targets/${editTarget.id}`, data);
    setTargets(targets.map((t) => (t.id === editTarget.id ? res.data : t)));
    setEditTarget(null);
    setToast({ message: 'Target updated', type: 'success' });
  };

  const handleDelete = async (id: number) => {
    if (!confirm('Delete this backup target?')) return;
    await api.delete(`/admin/backup-targets/${id}`);
    setTargets(targets.filter((t) => t.id !== id));
    setToast({ message: 'Target deleted', type: 'success' });
  };

  return (
    <div>
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}
      {identityOf && (
        <IdentityModal
          target={identityOf}
          onClose={() => setIdentityOf(null)}
          onApproved={(updated) => {
            setTargets((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
            setIdentityOf(null);
            setToast(updated.is_active
              ? { message: 'New identity approved, target is active', type: 'success' }
              : { message: `Identity approved, but the target failed its test: ${updated.validation_error}`, type: 'error' });
          }}
        />
      )}
      {(showForm || editTarget) && (
        <TargetForm
          target={editTarget}
          onSubmit={editTarget ? handleUpdate : handleCreate}
          onCancel={() => { setShowForm(false); setEditTarget(null); }}
        />
      )}

      <div className="flex justify-between items-center mb-4">
        <h3 className="text-base font-semibold text-white">Backup Targets</h3>
        <button onClick={() => setShowForm(true)} className="btn-primary flex items-center gap-2 text-sm">
          <Plus className="w-4 h-4" /> Add Target
        </button>
      </div>

      {loading ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {[...Array(3)].map((_, i) => <div key={i} className="skeleton h-36 rounded-xl" />)}
        </div>
      ) : targets.length === 0 ? (
        <div className="card text-center py-12">
          <HardDrive className="w-10 h-10 text-gray-600 mx-auto mb-2" />
          <p className="text-gray-500">No backup targets configured.</p>
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {targets.map((target) => (
            <div key={target.id} className="card">
              <div className="flex items-start justify-between mb-3">
                <div className="flex items-center gap-2">
                  <span className={typeColors[target.type] ?? 'text-gray-400'}>
                    {typeIcon(target.type)}
                  </span>
                  <div>
                    <div className="text-sm font-semibold text-white">{target.name}</div>
                    <div className="text-xs text-gray-500 uppercase">{target.type}</div>
                  </div>
                </div>
                <div className="flex gap-1">
                  <button onClick={() => setEditTarget(target)} className="p-1 text-gray-500 hover:text-gray-200">
                    <Pencil className="w-4 h-4" />
                  </button>
                  <button onClick={() => handleDelete(target.id)} className="p-1 text-gray-500 hover:text-red-400">
                    <Trash2 className="w-4 h-4" />
                  </button>
                </div>
              </div>
              {target.path && <div className="text-xs text-gray-400 mb-2 font-mono truncate">{target.path}</div>}
              <div className="mt-2">
                <div className="flex justify-between text-xs text-gray-500 mb-1">
                  <span>{formatBytes(target.used_bytes)} used</span>
                  <span>{target.utilization_percent.toFixed(1)}%</span>
                </div>
                <div className="w-full bg-gray-800 rounded-full h-1.5">
                  <div
                    className={`h-1.5 rounded-full ${target.utilization_percent >= 90 ? 'bg-red-500' : target.utilization_percent >= 75 ? 'bg-yellow-500' : 'bg-green-500'}`}
                    style={{ width: `${Math.min(target.utilization_percent, 100)}%` }}
                  />
                </div>
                <div className="text-xs text-gray-600 mt-1">Total: {formatBytes(target.total_bytes)}</div>
              </div>
              {target.validation_error && (
                <div className="mt-3 flex items-start gap-2 text-xs text-red-400 bg-red-900/20 border border-red-800/50 rounded-lg p-2">
                  <AlertCircle className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                  <span className="break-words min-w-0">{target.validation_error}</span>
                </div>
              )}
              {target.type === 'ssh' && (
                <button
                  onClick={() => setIdentityOf(target)}
                  className={`mt-2 flex items-center gap-1.5 max-w-full text-xs transition-colors ${
                    target.identity_changed ? 'text-red-400 hover:text-red-300 font-medium' : 'text-gray-500 hover:text-gray-300'}`}
                >
                  <Fingerprint className="w-3.5 h-3.5 shrink-0" />
                  <span className="truncate">{target.identity_changed ? 'Review new identity' : target.host_key_fingerprint ?? 'Identity not known yet'}</span>
                </button>
              )}
              {target.type !== 's3' && (
                <div className="mt-2 flex items-center justify-between gap-2 text-xs">
                  <span
                    className={`flex items-center gap-1.5 min-w-0 ${target.app_backup_error ? 'text-red-400' : 'text-gray-500'}`}
                    title={target.app_backup_error ?? "A daily copy of this application's own settings and job history"}
                  >
                    <Database className="w-3.5 h-3.5 shrink-0" />
                    <span className="truncate">
                      {target.app_backup_error ? 'App database not saved, last copy ' : 'App database saved '}
                      {target.app_backup_at ? formatDistanceToNow(target.app_backup_at) : 'never'}
                    </span>
                  </span>
                  {target.is_active && (
                    <button
                      onClick={() => saveDatabase(target.id)}
                      disabled={savingDb !== null}
                      className="shrink-0 text-gray-400 hover:text-white transition-colors disabled:opacity-50"
                    >
                      {savingDb === target.id ? 'Saving...' : 'Save now'}
                    </button>
                  )}
                </div>
              )}
              <div className="mt-2 flex items-center justify-between">
                <span className={`text-xs font-medium ${target.is_active ? 'text-green-400' : 'text-red-400'}`}>
                  {target.is_active ? 'Active' : 'Validation failed'}
                </span>
                {!target.is_active && (
                  <button
                    onClick={() => handleRevalidate(target.id)}
                    className="flex items-center gap-1 text-xs text-gray-400 hover:text-white transition-colors"
                    title="Retry validation"
                  >
                    <RefreshCw className="w-3 h-3" /> Retest
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
