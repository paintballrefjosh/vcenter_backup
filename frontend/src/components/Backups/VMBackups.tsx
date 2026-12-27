import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { FolderSearch, HardDriveDownload } from 'lucide-react';
import { BackupJob, CheckStatus, RestoreTests, VMBackupAssignment } from '../../types';
import api, { apiError } from '../../services/api';
import { useTimezone } from '../../context/TimezoneContext';
import { formatBytes, formatDateTime, formatDistanceToNow } from '../../utils/format';
import FilesModal from './FilesModal';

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
  const [checks, setChecks] = useState<CheckStatus | null>(null);
  const [checkError, setCheckError] = useState('');
  const [tests, setTests] = useState<RestoreTests | null>(null);
  const [filesOf, setFilesOf] = useState<BackupJob | null>(null);

  const load = useCallback(() => {
    api.get<BackupJob[]>('/backups/jobs', { params: { vm_name: assignment.vm_name } })
      .then((r) => {
        setJobs(r.data.filter((j) => j.vm_id === assignment.vm_id).sort((a, b) => b.id - a.id));
        setFailed(false);
      })
      .catch(() => setFailed(true));
    api.get<CheckStatus>('/backups/checks').then((r) => setChecks(r.data)).catch(() => {});
    api.get<RestoreTests>('/backups/restore-tests').then((r) => setTests(r.data)).catch(() => {});
  }, [assignment.vm_id, assignment.vm_name]);

  const check = async () => {
    setCheckError('');
    try {
      await api.post(`/backups/assignments/${assignment.id}/check`);
      load();
    } catch (e) {
      setCheckError(apiError(e, 'Could not start the check'));
    }
  };

  const testRestore = async (start: boolean) => {
    setCheckError('');
    try {
      const url = `/backups/assignments/${assignment.id}/restore-test`;
      await (start ? api.post(url) : api.delete(url));
      load();
    } catch (e) {
      setCheckError(apiError(e, start ? 'Could not start the restore test' : 'Could not stop the restore test'));
    }
  };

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
  const isThis = (vm: { vcenter_id: number; vm_id: string }) => vm.vcenter_id === assignment.vcenter_id && vm.vm_id === assignment.vm_id;
  const checking = checks?.running && isThis(checks.running) ? checks.running : null;
  const waiting = !!checks?.waiting.some(isThis);
  const testing = tests?.running?.assignment_id === assignment.id ? tests.running : null;
  const testWaiting = !!tests?.waiting.includes(assignment.id);
  const tested = tests?.results[assignment.id];
  const restore = jobs.find((j) => j.type === 'restore');

  return (
    <div className="py-1">
      {filesOf && <FilesModal job={filesOf} onClose={() => setFilesOf(null)} />}
      {restore && (
        <p className={`text-xs py-1.5 ${restore.status === 'failed' ? 'text-red-400' : restore.status === 'success' ? 'text-gray-400' : 'text-blue-400'}`}>
          {restoreText(restore)}
        </p>
      )}
      {tested && !testing && (
        <p className={`text-xs py-1.5 ${tested.ok === false ? 'text-red-400' : tested.ok ? 'text-gray-400' : 'text-amber-400'}`}
          title={formatDateTime(tested.at, timezone)}>
          Restore test {tested.ok === false ? 'failed' : tested.ok ? 'passed' : 'without a result'} {formatDistanceToNow(tested.at)}: {tested.text}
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
              : job.damage ? null : job.error_message
                ? <span className="text-amber-400" title={job.error_message}>Needs checking</span>
                : <span className="text-green-400">Verified</span>}
            {job.damage && <span className="text-red-400" title={job.damage}>Damaged</span>}
            {job.checked_at && !job.damage && (
              <span className="text-gray-500" title={formatDateTime(job.checked_at, timezone)}>checked {formatDistanceToNow(job.checked_at)}</span>
            )}
            {canRestore && (
              <button
                onClick={() => setFilesOf(job)}
                aria-label={`Files of ${assignment.vm_name} from ${formatDateTime(job.start_time, timezone)}`}
                className="ml-auto flex items-center gap-1.5 px-2 py-1 rounded-md text-gray-300 hover:bg-gray-700/60 transition-colors"
              >
                <FolderSearch className="w-3.5 h-3.5" /> Files
              </button>
            )}
            {canRestore && (
              <button
                onClick={() => onRestore(job)}
                aria-label={`Restore ${assignment.vm_name} from ${formatDateTime(job.start_time, timezone)}`}
                className="flex items-center gap-1.5 px-2 py-1 rounded-md text-teal-300 hover:bg-teal-900/40 transition-colors"
              >
                <HardDriveDownload className="w-3.5 h-3.5" /> Restore
              </button>
            )}
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5">
        {backups.length > MAX_SHOWN && <span className="text-xs text-gray-500">{backups.length - MAX_SHOWN} older not shown</span>}
        {history}
        {checking ? <span className="text-xs text-blue-400">Checking for damage, {checking.percent}%</span>
          : waiting ? <span className="text-xs text-gray-400">Check starts when no backup is running</span>
            : canRestore && backups.some((j) => j.has_checksums) && (
              <button onClick={check} className="text-xs text-primary-400 hover:text-primary-300">Check for damage</button>
            )}
        {testing || testWaiting ? (
          <>
            <span className={`text-xs ${testing ? 'text-blue-400' : 'text-gray-400'}`}>
              {testing ? `Restore test: ${testing.step}${testing.percent === null ? '' : `, ${testing.percent}%`}`
                : 'Restore test starts when no backup is running'}
            </span>
            {canRestore && <button onClick={() => testRestore(false)} className="text-xs text-primary-400 hover:text-primary-300">Stop test</button>}
          </>
        ) : canRestore && backups.length > 0 && (
          <button onClick={() => testRestore(true)} className="text-xs text-primary-400 hover:text-primary-300"
            title="Restores the newest backup into a temporary VM without a network, starts it, and deletes it again. This VM is not touched.">
            Test restore
          </button>
        )}
        {checkError && <span className="text-xs text-red-400">{checkError}</span>}
      </div>
    </div>
  );
}
