import { useState } from 'react';
import { HardDriveDownload } from 'lucide-react';
import { BackupJob } from '../../types';
import api, { apiError } from '../../services/api';
import { useTimezone } from '../../context/TimezoneContext';
import { formatDateTime } from '../../utils/format';

interface Props {
  job: BackupJob; // the backup to restore
  onClose: () => void;
  onQueued: (targetVm: string) => void;
}

export default function RestoreModal({ job, onClose, onQueued }: Props) {
  const { timezone } = useTimezone();
  const [altVm, setAltVm] = useState('');
  const [powerOn, setPowerOn] = useState(false);
  const [oldOk, setOldOk] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const needsOk = !job.verified || !!job.damage;
  const target = altVm.trim() || job.vm_name;

  const restore = async () => {
    setSaving(true);
    setError('');
    try {
      await api.post<BackupJob>(`/backups/jobs/${job.id}/restore`, {
        restore_vm_name: altVm.trim() || null,
        allow_unverified: oldOk,
        power_on: powerOn,
      });
      onQueued(target);
    } catch (e) {
      setError(apiError(e, 'Restore failed'));
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Restore VM from Backup"
        className="bg-gray-900 border border-gray-700 rounded-xl p-6 max-w-md w-full mx-4 shadow-2xl"
      >
        <div className="flex items-start gap-3 mb-4">
          <HardDriveDownload className="w-6 h-6 text-teal-400 shrink-0 mt-0.5" />
          <div>
            <h2 className="text-white font-semibold text-base">Restore VM from Backup?</h2>
            <p className="text-gray-400 text-sm mt-1">
              Restoring <span className="text-white font-medium">{job.vm_name}</span> from
              the backup of {formatDateTime(job.start_time, timezone)} (job #{job.id}).
            </p>
          </div>
        </div>
        <div className="bg-red-950/40 border border-red-800/50 rounded-lg p-3 mb-4 text-sm text-red-300">
          <strong className="text-red-400">Warning:</strong> <strong>{target}</strong> will be powered off and its disk contents will be <strong>permanently overwritten</strong>. This cannot be undone.
        </div>
        {error && (
          <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3 mb-4">{error}</div>
        )}
        <div className="space-y-3 mb-5">
          <div>
            <label className="label" htmlFor="restore-vm">Alternate VM Name <span className="text-gray-600 font-normal">(optional)</span></label>
            <input
              id="restore-vm"
              className="input"
              placeholder={job.vm_name}
              value={altVm}
              onChange={(e) => setAltVm(e.target.value)}
            />
            <p className="text-xs text-gray-500 mt-1">Leave blank to restore to the original VM.</p>
          </div>
          <label className="flex items-start gap-2 text-sm text-gray-300 cursor-pointer">
            <input type="checkbox" className="mt-1" checked={powerOn} onChange={(e) => setPowerOn(e.target.checked)} />
            <span>
              Power on the VM when the restore finishes
              {altVm.trim() && (
                <span className="block text-xs text-amber-300 mt-0.5">
                  The restored VM will use the original's IP address and hostname. Make sure they can't conflict.
                </span>
              )}
            </span>
          </label>
          {needsOk && (
            <label className="flex items-start gap-2 p-3 rounded-lg bg-amber-950/30 border border-amber-800/40 text-xs text-amber-300 cursor-pointer">
              <input type="checkbox" className="mt-0.5" checked={oldOk} onChange={(e) => setOldOk(e.target.checked)} />
              <span>
                {job.damage
                  ? `This backup is damaged on the backup target (${job.damage}). The restored VM may not start or may have lost data. Pick another backup if you can. Restore it anyway.`
                  : 'This backup was made before backups were verified. Its disks may be much older than its date, and restoring it could roll the VM back months. Restore it anyway.'}
              </span>
            </label>
          )}
        </div>
        <div className="flex gap-3 justify-end">
          <button
            onClick={onClose}
            className="px-4 py-2 text-sm rounded-lg bg-gray-800 text-gray-300 hover:bg-gray-700 transition-colors"
          >
            Cancel
          </button>
          <button
            onClick={restore}
            disabled={saving || (needsOk && !oldOk)}
            className="disabled:opacity-40 disabled:cursor-not-allowed px-4 py-2 text-sm rounded-lg bg-teal-700 text-white hover:bg-teal-600 transition-colors font-medium"
          >
            {saving ? 'Starting...' : 'Restore VM'}
          </button>
        </div>
      </div>
    </div>
  );
}
