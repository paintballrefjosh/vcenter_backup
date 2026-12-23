import React, { useState } from 'react';
import { VMBackupAssignment, BackupGroup } from '../../types';
import { X } from 'lucide-react';
import { apiError } from '../../services/api';

interface Props {
  assignment: VMBackupAssignment;
  groups: BackupGroup[];
  onClose: () => void;
  onSubmit: (assignmentId: number, groupId: number) => Promise<void>;
}

export default function EditAssignmentModal({ assignment, groups, onClose, onSubmit }: Props) {
  const [groupId, setGroupId] = useState<number | ''>('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (groupId === '') return;
    setLoading(true);
    setError('');
    try {
      await onSubmit(assignment.id, groupId);
    } catch (err: unknown) {
      setError(apiError(err, 'Failed to move the VM'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-sm shadow-2xl">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">Move to another group</h2>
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
            <label className="label">Virtual Machine</label>
            <div className="input bg-gray-800/50 text-gray-400 cursor-not-allowed select-none">
              {assignment.vm_name}
            </div>
          </div>

          <div>
            <label className="label">Backup Group</label>
            <select
              className="input"
              value={groupId}
              onChange={(e) => setGroupId(e.target.value ? parseInt(e.target.value) : '')}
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
            <button type="submit" disabled={loading || groupId === ''} className="btn-primary flex-1">
              {loading ? 'Moving...' : 'Move'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
