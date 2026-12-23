import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { HardDriveDownload } from 'lucide-react';
import { BackupJob, VMBackupAssignment } from '../../types';
import api from '../../services/api';
import { useTimezone } from '../../context/TimezoneContext';
import { formatBytes, formatDateTime, formatDistanceToNow } from '../../utils/format';

const POLL_MS = 10_000;
const MAX_SHOWN = 10;

interface Props {
  assignment: VMBackupAssignment;
  canRestore: boolean;
  onRestore: (job: BackupJob) => void;
  refresh: number; // changing it reloads the list
}

function restoreText(job: BackupJob): string {
  const into = job.restore_vm_name ? ` into ${job.restore_vm_name}` : '';
  if (job.status === 'pending') return `Restore${into} is waiting to start`;
  if (job.status === 'failed') return `Last restore${into} failed: ${job.error_message ?? 'unknown error'}`;
  if (job.status === 'success') return `Restored${into} ${job.end_time ? formatDistanceToNow(job.end_time) : ''}`;
  const percent = job.total_size_bytes > 0 ? `, ${Math.min(100, Math.floor((job.size_bytes / job.total_size_bytes) * 100))}%` : '';
  return `Restoring${into}${percent}`;
}

/** The backups of one VM, newest first, and its latest restore. */
export default function VMBackups({ assignment, canRestore, onRestore, refresh }: Props) {
  const { timezone } = useTimezone();
  const [jobs, setJobs] = useState<BackupJob[] | null>(null);
  const [failed, setFailed] = useState(false);

  const load = useCallback(() => {
    api.get<BackupJob[]>('/backups/jobs', { params: { vm_name: assignment.vm_name } })
      .then((r) => {
        setJobs(r.data.filter((j) => j.vm_id === assignment.vm_id).sort((a, b) => b.id - a.id));
        setFailed(false);
      })
      .catch(() => setFailed(true));
  }, [assignment.vm_id, assignment.vm_name]);

  useEffect(() => {
    load();
    const id = setInterval(() => { if (!document.hidden) load(); }, POLL_MS);
    return () => clearInterval(id);
  }, [load, refresh]);

  const history = (
    <Link to={`/job-log?vm=${encodeURIComponent(assignment.vm_name)}`} className="text-xs text-primary-400 hover:text-primary-300">
      Full history
    </Link>
  );

  if (!jobs) return <p className="text-xs text-gray-500 py-2">{failed ? 'Could not load the backups.' : 'Loading backups...'}</p>;

  const backups = jobs.filter((j) => j.type !== 'restore' && j.status === 'success');
  const restore = jobs.find((j) => j.type === 'restore');

  return (
    <div className="py-1">
      {restore && (
        <p className={`text-xs py-1.5 ${restore.status === 'failed' ? 'text-red-400' : restore.status === 'success' ? 'text-gray-400' : 'text-blue-400'}`}>
          {restoreText(restore)}
        </p>
      )}
      {backups.length === 0 && <p className="text-xs text-gray-500 py-1.5">There are no backups to restore yet.</p>}
      <ul>
        {backups.slice(0, MAX_SHOWN).map((job) => (
          <li key={job.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-2 py-1.5 -mx-2 rounded-lg text-xs transition-colors hover:bg-gray-800/70 focus-within:bg-gray-800/70">
            <span className="text-gray-200 tabular-nums">{formatDateTime(job.start_time, timezone)}</span>
            <span className="text-gray-500">{job.type === 'full' ? 'Full' : 'Incremental'}</span>
            <span className="text-gray-500 tabular-nums">{formatBytes(job.total_size_bytes || job.size_bytes)}</span>
            {!job.verified
              ? <span className="text-amber-400" title="Made before backups were verified. It may hold old data or none.">Unverified</span>
              : job.error_message
                ? <span className="text-amber-400" title={job.error_message}>Needs checking</span>
                : <span className="text-green-400">Verified</span>}
            {canRestore && (
              <button
                onClick={() => onRestore(job)}
                aria-label={`Restore ${assignment.vm_name} from ${formatDateTime(job.start_time, timezone)}`}
                className="ml-auto flex items-center gap-1.5 px-2 py-1 rounded-md text-teal-300 hover:bg-teal-900/40 transition-colors"
              >
                <HardDriveDownload className="w-3.5 h-3.5" /> Restore
              </button>
            )}
          </li>
        ))}
      </ul>
      <div className="flex items-center gap-3 py-1.5">
        {backups.length > MAX_SHOWN && <span className="text-xs text-gray-500">{backups.length - MAX_SHOWN} older not shown</span>}
        {history}
      </div>
    </div>
  );
}
