import { useMemo, useState } from 'react';
import { BackupGroup, VMBackupAssignment, VMInfo } from '../../types';
import { Loader2, Search, X } from 'lucide-react';

interface Props {
  group: BackupGroup | null; // null: the user picks one
  groups: BackupGroup[];
  vms: VMInfo[];
  assignments: VMBackupAssignment[];
  preselected?: VMInfo;
  loadingVMs: boolean;
  onClose: () => void;
  /** Adds the VMs. Resolves to the names that could not be added. */
  onSubmit: (vms: VMInfo[], group: BackupGroup) => Promise<string[]>;
}

export const vmKey = (vm: { vcenter_id: number; vm_id: string }) => `${vm.vcenter_id}:${vm.vm_id}`;

/** vCenter's own helper VMs, which it recreates by itself */
export const isSystemVM = (vm: VMInfo) => vm.name.startsWith('vCLS');

export default function AddVMsModal({
  group, groups, vms, assignments, preselected, loadingVMs, onClose, onSubmit,
}: Props) {
  const [groupId, setGroupId] = useState<number | null>(group?.id ?? (groups.length === 1 ? groups[0].id : null));
  const [selected, setSelected] = useState<Set<string>>(new Set(preselected ? [vmKey(preselected)] : []));
  const [search, setSearch] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const target = groups.find((g) => g.id === groupId) ?? null;

  // VMs already in this group are left out; the ones in other groups say so
  const available = useMemo(() => {
    const inGroup = new Set(assignments.filter((a) => a.group_id === groupId).map(vmKey));
    return vms
      .filter((vm) => !inGroup.has(vmKey(vm)) && !isSystemVM(vm))
      .map((vm) => ({
        vm,
        otherGroups: assignments
          .filter((a) => vmKey(a) === vmKey(vm))
          .map((a) => groups.find((g) => g.id === a.group_id)?.name)
          .filter(Boolean)
          .join(', '),
      }))
      .sort((a, b) => Number(!!a.otherGroups) - Number(!!b.otherGroups) || a.vm.name.localeCompare(b.vm.name));
  }, [vms, assignments, groups, groupId]);

  const term = search.trim().toLowerCase();
  const shown = available.filter(({ vm }) => vm.name.toLowerCase().includes(term));
  const chosen = available.filter(({ vm }) => selected.has(vmKey(vm))).map(({ vm }) => vm);
  const severalVCenters = new Set(vms.map((vm) => vm.vcenter_id)).size > 1;

  const toggle = (vm: VMInfo) => setSelected((prev) => {
    const next = new Set(prev);
    if (!next.delete(vmKey(vm))) next.add(vmKey(vm));
    return next;
  });

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!target || chosen.length === 0) return;
    setSaving(true);
    setError('');
    const failed = await onSubmit(chosen, target);
    setSaving(false);
    if (failed.length) setError(`Could not add: ${failed.join(', ')}`);
    else onClose();
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <form
        onSubmit={submit}
        role="dialog"
        aria-modal="true"
        aria-label="Add VMs"
        className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-lg shadow-2xl flex flex-col max-h-[85vh]"
      >
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">{group ? `Add VMs to ${group.name}` : 'Add VMs'}</h2>
          <button type="button" onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-white">
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="px-6 pt-4 space-y-3">
          {error && (
            <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3">{error}</div>
          )}
          {!group && (
            <div>
              <label className="label" htmlFor="add-group">Backup group</label>
              <select
                id="add-group"
                className="input"
                value={groupId ?? ''}
                onChange={(e) => setGroupId(e.target.value ? parseInt(e.target.value) : null)}
              >
                <option value="">Select a group...</option>
                {groups.map((g) => <option key={g.id} value={g.id}>{g.name}</option>)}
              </select>
            </div>
          )}
          <div className="relative">
            <Search className="w-4 h-4 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              autoFocus
              className="input pl-9"
              placeholder="Search VMs"
              aria-label="Search VMs"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-6 py-3 min-h-[8rem]">
          {loadingVMs ? (
            <div className="flex items-center gap-2 text-gray-400 text-sm py-2">
              <Loader2 className="w-4 h-4 animate-spin" /> Loading VMs from vCenter...
            </div>
          ) : shown.length === 0 ? (
            <p className="text-sm text-gray-500 py-2">
              {vms.length === 0 ? 'No VMs could be read from vCenter.'
                : term ? 'No VM matches your search.' : 'Every VM is already in this group.'}
            </p>
          ) : shown.map(({ vm, otherGroups }) => (
            <label key={vmKey(vm)} className="flex items-center gap-3 px-2 py-2 rounded-lg hover:bg-gray-800 cursor-pointer">
              <input
                type="checkbox"
                className="w-4 h-4 accent-primary-500 shrink-0"
                checked={selected.has(vmKey(vm))}
                onChange={() => toggle(vm)}
              />
              <span className="text-sm text-gray-200 truncate flex-1">{vm.name}</span>
              <span className="text-xs text-gray-500 shrink-0">
                {[otherGroups && `in ${otherGroups}`, severalVCenters && vm.vcenter_name,
                  vm.power_state !== 'poweredOn' && 'powered off'].filter(Boolean).join(' · ')}
              </span>
            </label>
          ))}
        </div>

        <div className="px-6 py-4 border-t border-gray-800">
          <p className="text-xs text-gray-500 mb-3">The first full backup of each VM is queued right away.</p>
          <div className="flex gap-3">
            <button type="button" onClick={onClose} className="btn-secondary flex-1">Cancel</button>
            <button type="submit" disabled={saving || !target || chosen.length === 0} className="btn-primary flex-1">
              {saving ? 'Adding...' : chosen.length ? `Add ${chosen.length} VM${chosen.length > 1 ? 's' : ''}` : 'Add VMs'}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
