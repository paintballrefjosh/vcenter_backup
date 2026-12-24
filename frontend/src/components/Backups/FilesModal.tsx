import { useCallback, useEffect, useState } from 'react';
import { ChevronRight, Download, File, Folder, HardDrive, Link2, Loader2, Search, X } from 'lucide-react';
import { BackupJob } from '../../types';
import api, { apiError } from '../../services/api';
import { useTimezone } from '../../context/TimezoneContext';
import { formatBytes, formatDateTime } from '../../utils/format';

interface Volume {
  id: string;
  label: string;
  size: number;
  file_system: string | null;
  mounted_at: string | null;
  note: string | null;
}

interface Entry {
  name: string;
  inode: number;
  kind: 'folder' | 'file' | 'link';
  size: number;
  modified: number | null;
  link?: string;
}

interface Place {
  name: string;
  inode: number | null;
}

interface Props {
  job: BackupJob;
  onClose: () => void;
}

// With the year, which matters for files
const fileDate = (seconds: number, timeZone: string) => new Date(seconds * 1000).toLocaleString('en-US', {
  timeZone, year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit',
});

/** Looks into the disks of a backup, to download single files and folders. */
export default function FilesModal({ job, onClose }: Props) {
  const { timezone } = useTimezone();
  const [volumes, setVolumes] = useState<Volume[] | null>(null);
  const [volume, setVolume] = useState<Volume | null>(null);
  const [path, setPath] = useState<Place[]>([]);
  const [listing, setListing] = useState<{ entries: Entry[]; total: number } | null>(null);
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [preparing, setPreparing] = useState<number | null>(null);

  const ask = useCallback(
    (body: object) => api.post(`/backups/jobs/${job.id}/browse`, body).then((r) => r.data),
    [job.id],
  );

  useEffect(() => {
    let current = true;
    ask({})
      .then((r) => { if (current) setVolumes(r.volumes); })
      .catch((e) => { if (current) setError(apiError(e, 'Could not open the backup')); })
      .finally(() => { if (current) setBusy(false); });
    return () => { current = false; };
  }, [ask]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const open = async (v: Volume, places: Place[]) => {
    setBusy(true);
    setError('');
    try {
      const r = await ask({ volume: v.id, inode: places.length ? places[places.length - 1].inode : null });
      setVolume(v);
      setPath(places);
      setListing(r);
      setFilter('');
    } catch (e) {
      setError(apiError(e, 'Could not open this folder'));
    } finally {
      setBusy(false);
    }
  };

  const download = async (entry: Entry) => {
    setPreparing(entry.inode);
    setError('');
    try {
      const r = await api.post<{ url: string }>(`/backups/jobs/${job.id}/download`, {
        volume: volume!.id,
        inode: entry.inode,
        path: [...path.map((p) => p.name), entry.name].join('/'),
        folder: entry.kind === 'folder',
      });
      // In a hidden frame, so that an error page can't replace the application
      const frame = document.createElement('iframe');
      frame.hidden = true;
      frame.onload = () => {
        const text = frame.contentDocument?.body?.innerText;
        if (!text) return;
        try { setError(JSON.parse(text).detail); } catch { setError('The download failed'); }
        frame.remove();
      };
      frame.src = r.data.url;
      document.body.appendChild(frame);
    } catch (e) {
      setError(apiError(e, 'Could not start the download'));
    } finally {
      setPreparing(null);
    }
  };

  const shown = listing?.entries.filter((e) => e.name.toLowerCase().includes(filter.toLowerCase())) ?? [];
  const crumb = 'hover:text-white transition-colors truncate max-w-[12rem]';

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div role="dialog" aria-modal="true" aria-label="Files in Backup" className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-3xl h-[80vh] shadow-2xl flex flex-col">
        <div className="flex items-start justify-between gap-4 px-6 pt-5 pb-3">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-white truncate">Files of {job.vm_name}</h2>
            <p className="text-sm text-gray-400">As of {formatDateTime(job.start_time, timezone)}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-white"><X className="w-5 h-5" /></button>
        </div>

        {(job.damage || !job.verified) && (
          <p className="mx-6 mb-3 text-sm text-amber-300 bg-amber-950/40 border border-amber-800/50 rounded-lg px-3 py-2">
            {job.damage ? 'This backup is damaged, so files from it may be too.' : 'This backup was made before backups were verified. Its files may be old or incomplete.'}
          </p>
        )}

        <div className="flex items-center gap-3 px-6 py-2 border-y border-gray-800 text-xs text-gray-400 min-h-[2.75rem]">
          <nav aria-label="Folder" className="flex items-center gap-1 flex-wrap flex-1 min-w-0">
            <button className={crumb} onClick={() => { setVolume(null); setListing(null); setPath([]); setError(''); }}>Volumes</button>
            {volume && <><ChevronRight className="w-3 h-3 shrink-0" /><button className={crumb} onClick={() => open(volume, [])}>{volume.label}</button></>}
            {path.map((p, i) => (
              <span key={i} className="flex items-center gap-1 min-w-0">
                <ChevronRight className="w-3 h-3 shrink-0" />
                <button className={crumb} onClick={() => open(volume!, path.slice(0, i + 1))}>{p.name}</button>
              </span>
            ))}
          </nav>
          {busy && <Loader2 className="w-4 h-4 animate-spin shrink-0" aria-label="Loading" />}
          {listing && (
            <label className="relative shrink-0">
              <Search className="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 text-gray-500" />
              <input value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter" aria-label="Filter this folder" className="input text-xs py-1 pl-7 w-36" />
            </label>
          )}
        </div>

        {error && <p role="alert" className="mx-6 mt-3 text-sm text-red-400">{error}</p>}

        <div className={`flex-1 overflow-y-auto px-4 py-2 ${busy ? 'opacity-60' : ''}`}>
          {!volume && volumes && (
            <ul>
              {volumes.map((v) => (
                <li key={v.id}>
                  <button
                    onClick={() => open(v, [])}
                    disabled={busy || !v.file_system}
                    className="w-full flex items-center gap-3 px-2 py-2 rounded-lg text-sm text-left text-gray-200 enabled:hover:bg-gray-800/70 disabled:text-gray-500 transition-colors"
                  >
                    <HardDrive className="w-4 h-4 shrink-0 text-gray-500" />
                    <span className="flex-1 min-w-0 truncate">
                      {v.label}
                      {v.mounted_at && <span className="text-gray-400"> · mounted at <span className="font-mono">{v.mounted_at}</span></span>}
                    </span>
                    <span className="text-xs text-gray-500 shrink-0">{v.file_system ?? v.note}</span>
                    <span className="text-xs text-gray-500 tabular-nums w-20 text-right shrink-0">{v.size > 0 ? formatBytes(v.size) : ''}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {!volumes && busy && <p className="text-sm text-gray-500 px-2 py-2">Opening the disks...</p>}
          {listing && (
            <ul>
              {shown.map((e) => {
                const Icon = e.kind === 'folder' ? Folder : e.kind === 'link' ? Link2 : File;
                return (
                  <li key={e.name} className="flex items-center gap-3 px-2 py-1 rounded-lg text-sm hover:bg-gray-800/70 focus-within:bg-gray-800/70 transition-colors">
                    <Icon className={`w-4 h-4 shrink-0 ${e.kind === 'folder' ? 'text-yellow-400/70' : 'text-gray-500'}`} />
                    {e.kind === 'folder' ? (
                      <button onClick={() => open(volume!, [...path, { name: e.name, inode: e.inode }])} disabled={busy} className="flex-1 min-w-0 truncate text-left text-gray-200 hover:text-white">
                        {e.name}
                      </button>
                    ) : (
                      <span className={`flex-1 min-w-0 truncate ${e.kind === 'link' ? 'text-gray-500' : 'text-gray-300'}`}>
                        {e.name}{e.kind === 'link' && (e.link ? ` → ${e.link}` : ' (link)')}
                      </span>
                    )}
                    <span className="text-xs text-gray-500 tabular-nums shrink-0">{e.modified ? fileDate(e.modified, timezone) : ''}</span>
                    <span className="text-xs text-gray-500 tabular-nums w-20 text-right shrink-0">{e.kind === 'file' ? formatBytes(e.size) : ''}</span>
                    {e.kind === 'link' ? <span className="w-7 shrink-0" /> : (
                      <button
                        onClick={() => download(e)}
                        disabled={preparing !== null}
                        aria-label={`Download ${e.name}${e.kind === 'folder' ? ' as ZIP' : ''}`}
                        title={e.kind === 'folder' ? 'Download as ZIP' : 'Download'}
                        className="p-1.5 shrink-0 rounded-md text-teal-300 hover:bg-teal-900/40 transition-colors disabled:opacity-50"
                      >
                        {preparing === e.inode ? <Loader2 className="w-4 h-4 animate-spin" /> : <Download className="w-4 h-4" />}
                      </button>
                    )}
                  </li>
                );
              })}
              {shown.length === 0 && !busy && <li className="text-sm text-gray-500 px-2 py-2">{filter ? 'Nothing matches the filter.' : 'This folder is empty.'}</li>}
            </ul>
          )}
          {listing && listing.total > listing.entries.length && (
            <p className="text-xs text-amber-400 px-2 py-2">Only the first {listing.entries.length} of {listing.total} entries are shown. Download the folder to get all of them.</p>
          )}
        </div>
      </div>
    </div>
  );
}
