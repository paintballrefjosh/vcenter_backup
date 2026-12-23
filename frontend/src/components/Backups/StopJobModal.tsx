import { useState } from 'react';
import { BackupJob } from '../../types';
import api, { apiError } from '../../services/api';
import ConfirmDeleteModal from '../UI/ConfirmDeleteModal';

interface Props {
  job: Pick<BackupJob, 'id' | 'type' | 'status'>;
  vmName: string; // the VM being backed up, or restored into
  onClose: () => void;
  onStopped: (job: BackupJob) => void;
  onError: (message: string) => void;
}

export default function StopJobModal({ job, vmName, onClose, onStopped, onError }: Props) {
  const [loading, setLoading] = useState(false);

  const stop = async () => {
    setLoading(true);
    try {
      onStopped((await api.post<BackupJob>(`/backups/jobs/${job.id}/stop`)).data);
    } catch (e) {
      onError(apiError(e, 'Failed to stop the job'));
    }
    onClose();
  };

  const what = job.type === 'restore' ? 'restore' : 'backup';
  const message = job.status === 'pending'
    ? `Cancel the ${what} of "${vmName}"? It has not started yet.`
    : job.type === 'restore'
      ? `If its disks are already being overwritten, "${vmName}" can't be started until you restore it again. It stays powered off.`
      : `Stop backing up "${vmName}"? What was copied so far is deleted. Earlier backups are kept.`;

  return (
    <ConfirmDeleteModal
      title={job.type === 'restore' ? 'Stop Restore' : 'Stop Backup'}
      message={message}
      onConfirm={stop}
      onCancel={onClose}
      loading={loading}
      confirmLabel="Stop"
      loadingLabel="Stopping..."
    />
  );
}
