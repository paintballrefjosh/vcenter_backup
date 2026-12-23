import React, { useState } from 'react';
import { VMInfo, VCenterServer, BackupGroup } from '../../types';
import { X, Loader2 } from 'lucide-react';

interface Props {
  vms: VMInfo[];
  vcenterServers: VCenterServer[];
  groups: BackupGroup[];
  loadingVMs: boolean;
  onClose: () => void;
  onSubmit: (vm: VMInfo, groupId: number) => Promise<void>;
}

export default function NewBackupModal({ vms, vcenterServers, groups, loadingVMs, onClose, onSubmit }: Props) {
  const [selectedVCenterId, setSelectedVCenterId] = useState<number | ''>('');
  const [selectedVMId, setSelectedVMId] = useState('');
  const [selectedGroupId, setSelectedGroupId] = useState<number | ''>('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const filteredVMs = selectedVCenterId !== ''
    ? vms.filter((vm) => vm.vcenter_id === selectedVCenterId)
    : vms;

  const selectedVM = vms.find((vm) => vm.vm_id === selectedVMId);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedVM || selectedGroupId === '') return;
    setLoading(true);
    setError('');
    try {
      await onSubmit(selectedVM, selectedGroupId as number);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to create backup assignment');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-md shadow-2xl">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">New Backup</h2>
          <button onClick={onClose} className="text-gray-400 hover:text-white">
            <X className="w-5 h-5" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {error && (
            <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3">
              {error}
            </div>
          )}

          <div>
            <label className="label">vCenter Server</label>
            <select
              className="input"
              value={selectedVCenterId}
              onChange={(e) => {
                setSelectedVCenterId(e.target.value === '' ? '' : parseInt(e.target.value));
                setSelectedVMId('');
              }}
            >
              <option value="">All vCenters</option>
              {vcenterServers.filter((vc) => vc.is_active).map((vc) => (
                <option key={vc.id} value={vc.id}>{vc.name} ({vc.host})</option>
              ))}
            </select>
          </div>

          <div>
            <label className="label">Virtual Machine</label>
            {loadingVMs ? (
              <div className="flex items-center gap-2 text-gray-400 text-sm py-2">
                <Loader2 className="w-4 h-4 animate-spin" /> Loading VMs...
              </div>
            ) : (
              <select
                className="input"
                value={selectedVMId}
                onChange={(e) => setSelectedVMId(e.target.value)}
                required
              >
                <option value="">Select a VM...</option>
                {filteredVMs.map((vm) => (
                  <option key={vm.vm_id} value={vm.vm_id}>
                    {vm.name} — {vm.power_state}
                  </option>
                ))}
              </select>
            )}
          </div>

          <div>
            <label className="label">Backup Group</label>
            <select
              className="input"
              value={selectedGroupId}
              onChange={(e) => setSelectedGroupId(e.target.value === '' ? '' : parseInt(e.target.value))}
              required
            >
              <option value="">Select a group...</option>
              {groups.map((g) => (
                <option key={g.id} value={g.id}>{g.name}</option>
              ))}
            </select>
          </div>

          <div className="flex gap-3 pt-2">
            <button type="button" onClick={onClose} className="btn-secondary flex-1">
              Cancel
            </button>
            <button
              type="submit"
              disabled={loading || !selectedVMId || selectedGroupId === ''}
              className="btn-primary flex-1"
            >
              {loading ? 'Creating...' : 'Create Backup'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
