import { useEffect, useState } from 'react';
import { BackupTarget } from '../../types';
import api, { apiError } from '../../services/api';

interface Props {
  target: BackupTarget;
  onClose: () => void;
  onApproved: (target: BackupTarget) => void;
}

/** Compares the identity (SSH host key) an SSH target has now with the approved one. */
export default function IdentityModal({ target, onClose, onApproved }: Props) {
  const [current, setCurrent] = useState<{ type: string; fingerprint: string } | null>(null);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.get(`/admin/backup-targets/${target.id}/host-key`)
      .then((r) => setCurrent(r.data))
      .catch((e) => setError(apiError(e, 'Could not read the identity of the server')));
  }, [target.id]);

  const approve = async () => {
    setSaving(true);
    try {
      onApproved((await api.post<BackupTarget>(
        `/admin/backup-targets/${target.id}/host-key`, { fingerprint: current!.fingerprint })).data);
    } catch (e) {
      setError(apiError(e, 'Could not approve the identity'));
      setSaving(false);
    }
  };

  const same = current?.fingerprint === target.host_key_fingerprint;
  const kind = (current?.type ?? target.host_key_type ?? 'ssh-ed25519').replace(/^ssh-/, '').replace(/^ecdsa-.*/, 'ecdsa');

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div role="dialog" aria-modal="true" aria-label="Server Identity" className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-lg shadow-2xl p-6 max-h-full overflow-y-auto">
        <h2 className="text-base font-semibold text-white mb-1">Identity of {target.host}</h2>
        <p className="text-sm text-gray-400 mb-4">Backups and the password are only sent to the server with the approved identity.</p>
        <dl className="space-y-3 text-sm mb-4">
          <div>
            <dt className="text-xs text-gray-500">Approved</dt>
            <dd className="font-mono text-xs text-gray-200 break-all">{target.host_key_fingerprint ?? 'None yet'}</dd>
          </div>
          <div>
            <dt className="text-xs text-gray-500">The server has now</dt>
            <dd className={`font-mono text-xs break-all ${current && !same ? 'text-red-400' : 'text-gray-200'}`}>
              {current?.fingerprint ?? (error ? 'Unknown' : 'Checking...')}
            </dd>
          </div>
        </dl>
        {current && (same ? (
          <p className="text-sm text-green-400 mb-4">They match.</p>
        ) : (
          <div className="bg-red-950/40 border border-red-800/50 rounded-lg p-3 mb-4 text-sm text-red-300 space-y-2">
            <p>
              Only approve this if you replaced or reinstalled the server. Otherwise another
              machine may be answering in its place.
            </p>
            <p>To be sure, run this on the server itself and compare:</p>
            <code className="block text-xs text-gray-200 break-all">ssh-keygen -lf /etc/ssh/ssh_host_{kind}_key.pub</code>
          </div>
        ))}
        {error && <p className="text-sm text-red-400 mb-4">{error}</p>}
        <div className="flex gap-3">
          <button onClick={onClose} className="btn-secondary flex-1">{current && !same ? 'Cancel' : 'Close'}</button>
          {current && !same && (
            <button onClick={approve} disabled={saving} className="flex-1 px-4 py-2 bg-red-600 hover:bg-red-500 text-white text-sm font-medium rounded-lg transition-colors disabled:opacity-50">
              {saving ? 'Testing...' : 'Approve New Identity'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
