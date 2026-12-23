import React, { useState, useEffect } from 'react';
import { BackupGroup, BackupGroupCreate, BackupTarget } from '../../types';
import { X } from 'lucide-react';
import { useTimezone } from '../../context/TimezoneContext';

interface Props {
  group?: BackupGroup | null;
  targets: BackupTarget[];
  onSubmit: (data: BackupGroupCreate) => Promise<void>;
  onCancel: () => void;
}

const defaultForm: BackupGroupCreate = {
  name: '',
  target_id: null,
  retention_days: 30,
  max_backups: 10,
  max_size_gb: 500,
  incremental_freq_hours: 24,
  full_backup_enabled: true,
  full_freq_days: 7,
  auto_retry: false,
  use_cbt: false,
  window_start: null,
  window_end: null,
  auto_add: false,
};

export const hourLabel = (h: number) => `${h % 12 || 12} ${h < 12 ? 'AM' : 'PM'}`;

export default function BackupGroupForm({ group, targets, onSubmit, onCancel }: Props) {
  const [form, setForm] = useState<BackupGroupCreate>(defaultForm);
  const [loading, setLoading] = useState(false);
  const { timezone } = useTimezone();
  const [error, setError] = useState('');

  useEffect(() => {
    if (group) {
      setForm({
        name: group.name,
        target_id: group.target_id,
        retention_days: group.retention_days,
        max_backups: group.max_backups,
        max_size_gb: group.max_size_gb,
        incremental_freq_hours: group.incremental_freq_hours,
        full_backup_enabled: group.full_backup_enabled,
        full_freq_days: group.full_freq_days,
        auto_retry: group.auto_retry ?? false,
        use_cbt: group.use_cbt ?? false,
        window_start: group.window_start,
        window_end: group.window_end,
        auto_add: group.auto_add,
      });
    } else {
      setForm(defaultForm);
    }
  }, [group]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);
    try {
      await onSubmit(form);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'An error occurred';
      setError(msg);
    } finally {
      setLoading(false);
    }
  };

  const activeTargets = targets.filter((t) => t.is_active);

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-md shadow-2xl max-h-full overflow-y-auto">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">
            {group ? 'Edit Backup Group' : 'Create Backup Group'}
          </h2>
          <button onClick={onCancel} className="text-gray-400 hover:text-white">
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
            <label className="label">Group Name</label>
            <input
              className="input"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              required
              placeholder="e.g. Production VMs"
            />
          </div>

          <div>
            <label className="label">Backup Destination</label>
            <select
              className="input"
              value={form.target_id ?? ''}
              onChange={(e) =>
                setForm({ ...form, target_id: e.target.value === '' ? null : parseInt(e.target.value) })
              }
            >
              <option value="">— None selected —</option>
              {activeTargets.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name} ({t.type}{t.path ? ` · ${t.path}` : ''})
                </option>
              ))}
            </select>
            {activeTargets.length === 0 && (
              <p className="text-xs text-amber-400 mt-1">
                No active destinations. Add one in Settings → Backup Targets.
              </p>
            )}
            {form.target_id === null && (
              <p className="text-xs text-gray-500 mt-1">
                Backups will fail until a destination is configured.
              </p>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">Retention (days)</label>
              <input
                type="number"
                className="input"
                value={form.retention_days}
                onChange={(e) => setForm({ ...form, retention_days: parseInt(e.target.value) })}
                min={1}
                required
              />
            </div>
            <div>
              <label className="label">Max Backups</label>
              <input
                type="number"
                className="input"
                value={form.max_backups}
                onChange={(e) => setForm({ ...form, max_backups: parseInt(e.target.value) })}
                min={1}
                required
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">Max Size (GB)</label>
              <input
                type="number"
                className="input"
                value={form.max_size_gb}
                onChange={(e) => setForm({ ...form, max_size_gb: parseFloat(e.target.value) })}
                min={1}
                step={0.5}
                required
              />
            </div>
            <div>
              <label className="label">Incremental Every (hrs)</label>
              <input
                type="number"
                className="input"
                value={form.incremental_freq_hours}
                onChange={(e) => setForm({ ...form, incremental_freq_hours: parseInt(e.target.value) })}
                min={1}
                required
              />
            </div>
          </div>

          <div className="flex items-center justify-between p-3 bg-gray-800/50 rounded-lg">
            <div>
              <div className="text-sm font-medium text-gray-200">Full Backup Enabled</div>
              <div className="text-xs text-gray-500">Run periodic full backups</div>
            </div>
            <button
              type="button"
              onClick={() => setForm({ ...form, full_backup_enabled: !form.full_backup_enabled })}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                form.full_backup_enabled ? 'bg-primary-600' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  form.full_backup_enabled ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          {form.full_backup_enabled && (
            <div>
              <label className="label">Full Backup Every (days)</label>
              <input
                type="number"
                className="input"
                value={form.full_freq_days}
                onChange={(e) => setForm({ ...form, full_freq_days: parseInt(e.target.value) })}
                min={1}
                required
              />
            </div>
          )}

          <div className="flex items-center justify-between p-3 bg-gray-800/50 rounded-lg">
            <div>
              <div className="text-sm font-medium text-gray-200">Auto-Retry on Failure</div>
              <div className="text-xs text-gray-500">Automatically retry once if a job fails</div>
            </div>
            <button
              type="button"
              onClick={() => setForm({ ...form, auto_retry: !form.auto_retry })}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                form.auto_retry ? 'bg-primary-600' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  form.auto_retry ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          <div className="flex items-center justify-between p-3 bg-gray-800/50 rounded-lg">
            <div>
              <div className="text-sm font-medium text-gray-200">Changed Block Tracking (CBT)</div>
              <div className="text-xs text-gray-500">Incremental backups copy only the parts of a disk that changed. Without it, every backup copies every disk in full.</div>
            </div>
            <button
              type="button"
              onClick={() => setForm({ ...form, use_cbt: !form.use_cbt })}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                form.use_cbt ? 'bg-primary-600' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  form.use_cbt ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          <div className="flex items-center justify-between p-3 bg-gray-800/50 rounded-lg">
            <div>
              <div className="text-sm font-medium text-gray-200">Backup Hours</div>
              <div className="text-xs text-gray-500">Start scheduled backups only at certain hours. Running ones are not cut off.</div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={form.window_start !== null}
              aria-label="Backup Hours"
              onClick={() => setForm({ ...form, ...(form.window_start === null ? { window_start: 22, window_end: 6 } : { window_start: null, window_end: null }) })}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                form.window_start !== null ? 'bg-primary-600' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  form.window_start !== null ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          {form.window_start !== null && (
            <div>
              <div className="grid grid-cols-2 gap-3">
                {([['window_start', 'From'], ['window_end', 'Until']] as const).map(([field, label]) => (
                  <div key={field}>
                    <label className="label" htmlFor={field}>{label}</label>
                    <select
                      id={field}
                      className="input"
                      value={form[field] ?? 0}
                      onChange={(e) => setForm({ ...form, [field]: parseInt(e.target.value) })}
                    >
                      {[...Array(24)].map((_, h) => <option key={h} value={h}>{hourLabel(h)}</option>)}
                    </select>
                  </div>
                ))}
              </div>
              <p className="text-xs text-gray-500 mt-1">
                {form.window_start === form.window_end ? 'The same hour twice means any time.' : `In the ${timezone} timezone.`}
              </p>
            </div>
          )}

          <div className="flex items-center justify-between p-3 bg-gray-800/50 rounded-lg">
            <div>
              <div className="text-sm font-medium text-gray-200">Add New VMs</div>
              <div className="text-xs text-gray-500">Put VMs that appear in vCenter from now on in this group. Only one group can do this.</div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={form.auto_add}
              aria-label="Add New VMs"
              onClick={() => setForm({ ...form, auto_add: !form.auto_add })}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                form.auto_add ? 'bg-primary-600' : 'bg-gray-600'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  form.auto_add ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          <div className="flex gap-3 pt-2">
            <button type="button" onClick={onCancel} className="btn-secondary flex-1">
              Cancel
            </button>
            <button type="submit" disabled={loading} className="btn-primary flex-1">
              {loading ? 'Saving...' : group ? 'Update' : 'Create'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
