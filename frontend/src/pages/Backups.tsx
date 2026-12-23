import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  BackupGroup, BackupGroupCreate, BackupJob, BackupTarget, VMBackupAssignment, VMHealth, VMInfo,
} from '../types';
import api, { apiError } from '../services/api';
import { useAuth } from '../hooks/useAuth';
import { formatBytes, formatDistanceToNow } from '../utils/format';
import BackupGroupForm, { hourLabel } from '../components/Backups/BackupGroupForm';
import AddVMsModal, { isSystemVM, vmKey } from '../components/Backups/AddVMsModal';
import StopJobModal from '../components/Backups/StopJobModal';
import RestoreModal from '../components/Backups/RestoreModal';
import VMBackups from '../components/Backups/VMBackups';
import EditAssignmentModal from '../components/Backups/EditAssignmentModal';
import ConfirmDeleteModal from '../components/UI/ConfirmDeleteModal';
import Toast from '../components/UI/Toast';
import {
  AlertTriangle, Archive, ArrowRightLeft, CheckCircle2, ChevronRight, Clock, Loader2,
  OctagonX, Pencil, Play, Plus, Search, ShieldOff, Trash2, XCircle,
} from 'lucide-react';

const POLL_MS = 10_000;
const COLLAPSED_KEY = 'backups-collapsed';
const UNPROTECTED = 'unprotected';

// Shows which row the buttons act on, for the mouse and the keyboard
const HIGHLIGHT = 'transition-colors hover:bg-gray-800/70 focus-within:bg-gray-800/70';
const ROW = `flex items-center gap-3 py-2 pl-4 pr-2 border-l border-gray-800 hover:border-primary-500 focus-within:border-primary-500 rounded-r-lg ${HIGHLIGHT}`;

type State = 'ok' | 'warning' | 'failed' | 'running' | 'pending';

interface Row {
  assignment: VMBackupAssignment;
  health?: VMHealth;
  state: State;
  text: string;
  detail?: string;
}

function describe(health: VMHealth | undefined, missing: boolean): Pick<Row, 'state' | 'text' | 'detail'> {
  const job = health?.latest_job;
  const last = health?.last_backup_time ? `Last good backup ${formatDistanceToNow(health.last_backup_time)}` : 'No good backup yet';
  if (job?.status === 'running') {
    if (job.stop_requested) return { state: 'running', text: 'Stopping' };
    const percent = job.total_size_bytes > 0 ? Math.min(100, Math.floor((job.size_bytes / job.total_size_bytes) * 100)) : null;
    return { state: 'running', text: percent === null ? 'Backing up' : `Backing up, ${percent}%` };
  }
  if (job?.status === 'pending') return { state: 'pending', text: job.waiting_for_hours ? 'Waiting for backup hours' : 'Waiting to start' };
  if (missing) return { state: 'failed', text: `Not found in vCenter · ${last}` };
  if (job?.status === 'failed') return { state: 'failed', text: `Last attempt failed · ${last}`, detail: job.error_message ?? undefined };
  if (!health) return { state: 'pending', text: '' };
  if (!health.last_backup_time) return { state: 'warning', text: last };
  if (health.is_overdue) return { state: 'warning', text: `Overdue · ${last}` };
  if (job?.error_message) return { state: 'warning', text: `Needs checking · ${last}`, detail: job.error_message };
  return { state: 'ok', text: last };
}

function StateIcon({ state }: { state: State }) {
  const base = 'w-4 h-4 shrink-0';
  switch (state) {
    case 'ok':      return <CheckCircle2 className={`${base} text-green-400`} aria-label="OK" />;
    case 'failed':  return <XCircle className={`${base} text-red-400`} aria-label="Failed" />;
    case 'running': return <Loader2 className={`${base} text-blue-400 animate-spin`} aria-label="Running" />;
    case 'pending': return <Clock className={`${base} text-gray-400`} aria-label="Waiting" />;
    default:        return <AlertTriangle className={`${base} text-amber-400`} aria-label="Warning" />;
  }
}

function IconButton({ label, onClick, hover, children }: {
  label: string; onClick: () => void; hover: string; children: React.ReactNode;
}) {
  return (
    <button
      onClick={onClick}
      title={label}
      aria-label={label}
      className={`p-1.5 text-gray-500 ${hover} hover:bg-gray-700 rounded transition-colors`}
    >
      {children}
    </button>
  );
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
const needsAttention = (r: Row) => r.state === 'warning' || r.state === 'failed';

function schedule(group: BackupGroup): string {
  const every = group.incremental_freq_hours;
  const parts = [every % 24 === 0 ? (every === 24 ? 'Daily' : `Every ${every / 24} days`) : `Every ${every}h`];
  if (group.full_backup_enabled) parts.push(`full every ${plural(group.full_freq_days, 'day')}`);
  if (group.window_start !== null && group.window_end !== null && group.window_start !== group.window_end) {
    parts.push(`${hourLabel(group.window_start)} to ${hourLabel(group.window_end)}`);
  }
  parts.push(`keeps ${group.max_backups} for ${plural(group.retention_days, 'day')}`);
  return parts.join(', ');
}

function loadCollapsed(): Set<string> {
  try {
    return new Set(JSON.parse(localStorage.getItem(COLLAPSED_KEY) ?? '[]'));
  } catch {
    return new Set();
  }
}

export default function Backups() {
  const isAdmin = !!useAuth().user?.is_admin;
  const [vms, setVMs] = useState<VMInfo[]>([]);
  const [loadingVMs, setLoadingVMs] = useState(true);
  const [groups, setGroups] = useState<BackupGroup[]>([]);
  const [assignments, setAssignments] = useState<VMBackupAssignment[]>([]);
  const [targets, setTargets] = useState<BackupTarget[]>([]);
  const [health, setHealth] = useState<VMHealth[]>([]);
  const [loading, setLoading] = useState(true);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  const [search, setSearch] = useState('');
  const [onlyProblems, setOnlyProblems] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(loadCollapsed);

  const [openVMs, setOpenVMs] = useState<Set<number>>(new Set()); // assignments showing their backups
  const [backupsVersion, setBackupsVersion] = useState(0);

  // Dialogs
  const [runningGroup, setRunningGroup] = useState<BackupGroup | null>(null);
  const [stopping, setStopping] = useState<Row | null>(null);
  const [restoring, setRestoring] = useState<BackupJob | null>(null);
  const [adding, setAdding] = useState<{ group: BackupGroup | null; vm?: VMInfo } | null>(null);
  const [groupForm, setGroupForm] = useState<{ group: BackupGroup | null } | null>(null);
  const [moving, setMoving] = useState<VMBackupAssignment | null>(null);
  const [removing, setRemoving] = useState<VMBackupAssignment | null>(null);
  const [deletingGroup, setDeletingGroup] = useState<BackupGroup | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);

  const refreshHealth = useCallback(
    () => api.get<VMHealth[]>('/dashboard/vm-health').then((r) => setHealth(r.data)).catch(() => {}), []);

  useEffect(() => {
    Promise.all([
      api.get<BackupGroup[]>('/backups/groups'),
      api.get<VMBackupAssignment[]>('/backups/assignments'),
      api.get<BackupTarget[]>(isAdmin ? '/admin/backup-targets' : '/dashboard/storage'),
      api.get<VMHealth[]>('/dashboard/vm-health'),
    ])
      .then(([g, a, t, h]) => {
        setGroups(g.data);
        setAssignments(a.data);
        setTargets(t.data);
        setHealth(h.data);
      })
      .catch(() => setToast({ message: 'Failed to load backup data', type: 'error' }))
      .finally(() => setLoading(false));

    // Asks vCenter, which can be slow, so the rest of the page doesn't wait for it
    api.get<VMInfo[]>('/backups/vms')
      .then((r) => setVMs(r.data))
      .catch(() => {})
      .finally(() => setLoadingVMs(false));

    const id = setInterval(() => { if (!document.hidden) refreshHealth(); }, POLL_MS);
    return () => clearInterval(id);
  }, [isAdmin, refreshHealth]);

  // ── Tree contents ────────────────────────────────────────────────────────────

  const term = search.trim().toLowerCase();
  const filtering = !!term || onlyProblems;

  const tree = useMemo(() => {
    const healthById = new Map(health.map((h) => [h.assignment_id, h]));
    const known = new Set(vms.map(vmKey));
    const readable = new Set(vms.map((vm) => vm.vcenter_id)); // vCenters that returned VMs
    return [...groups]
      .sort((a, b) => a.name.localeCompare(b.name))
      .map((group) => ({
        group,
        rows: assignments
          .filter((a) => a.group_id === group.id)
          .sort((a, b) => a.vm_name.localeCompare(b.vm_name))
          .map((assignment): Row => {
            const h = healthById.get(assignment.id);
            const missing = readable.has(assignment.vcenter_id) && !known.has(vmKey(assignment));
            return { assignment, health: h, ...describe(h, missing) };
          }),
      }));
  }, [groups, assignments, health, vms]);

  const unprotected = useMemo(() => {
    const assigned = new Set(assignments.map(vmKey));
    return vms
      .filter((vm) => !assigned.has(vmKey(vm)) && !isSystemVM(vm))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [vms, assignments]);

  const visibleRows = (group: BackupGroup, rows: Row[]) => rows.filter((r) =>
    (!onlyProblems || needsAttention(r)) &&
    (!term || r.assignment.vm_name.toLowerCase().includes(term) || group.name.toLowerCase().includes(term)));
  const visibleTree = tree
    .map((t) => ({ ...t, shown: visibleRows(t.group, t.rows) }))
    .filter((t) => !filtering || t.shown.length > 0);
  const visibleUnprotected = unprotected.filter((vm) => vm.name.toLowerCase().includes(term));
  const problems = tree.reduce((n, t) => n + t.rows.filter(needsAttention).length, 0);

  // Filtering opens every group, so that no match stays hidden
  const isOpen = (key: string) => filtering || !collapsed.has(key);
  const saveCollapsed = (next: Set<string>) => {
    setCollapsed(next);
    localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...next]));
  };
  const toggle = (key: string) => {
    if (filtering) return;
    const next = new Set(collapsed);
    if (!next.delete(key)) next.add(key);
    saveCollapsed(next);
  };
  const toggleVM = (id: number) => setOpenVMs((prev) => {
    const next = new Set(prev);
    if (!next.delete(id)) next.add(id);
    return next;
  });
  const keys = [...groups.map((g) => String(g.id)), UNPROTECTED];
  const allCollapsed = keys.every((k) => collapsed.has(k));

  // ── Actions ──────────────────────────────────────────────────────────────────

  const addVMs = async (selected: VMInfo[], group: BackupGroup) => {
    const added: VMBackupAssignment[] = [];
    const failed: string[] = [];
    for (const vm of selected) {
      try {
        const res = await api.post<VMBackupAssignment>('/backups/assignments', {
          vm_id: vm.vm_id, vm_name: vm.name, vcenter_id: vm.vcenter_id, group_id: group.id,
        });
        added.push(res.data);
      } catch {
        failed.push(vm.name);
      }
    }
    if (added.length) {
      setAssignments((prev) => [...prev, ...added]);
      setToast({ message: `${plural(added.length, 'VM')} added to ${group.name}`, type: 'success' });
      refreshHealth();
    }
    return failed;
  };

  const runNow = async (assignment: VMBackupAssignment) => {
    try {
      await api.post(`/backups/assignments/${assignment.id}/run`);
      setToast({ message: `Backup queued for ${assignment.vm_name}`, type: 'success' });
      refreshHealth();
    } catch (err) {
      setToast({ message: apiError(err, 'Failed to queue backup'), type: 'error' });
    }
  };

  const runGroup = async (group: BackupGroup) => {
    setRunningGroup(null);
    try {
      const { queued, skipped } = (await api.post<{ queued: number; skipped: number }>(`/backups/groups/${group.id}/run`)).data;
      const already = skipped ? `, ${skipped} already waiting or running` : '';
      setToast({ message: `${plural(queued, 'backup')} queued${already}`, type: 'success' });
      refreshHealth();
    } catch (err) {
      setToast({ message: apiError(err, 'Failed to queue the backups'), type: 'error' });
    }
  };

  const move = async (assignmentId: number, groupId: number) => {
    const res = await api.put<VMBackupAssignment>(`/backups/assignments/${assignmentId}`, { group_id: groupId });
    setAssignments((prev) => prev.map((a) => (a.id === assignmentId ? res.data : a)));
    setMoving(null);
    setToast({ message: `${res.data.vm_name} moved`, type: 'success' });
    refreshHealth();
  };

  const saveGroup = async (data: BackupGroupCreate) => {
    const existing = groupForm?.group;
    try {
      const res = existing
        ? await api.put<BackupGroup>(`/backups/groups/${existing.id}`, data)
        : await api.post<BackupGroup>('/backups/groups', data);
      setGroups((prev) => {
        // Only one group takes new VMs
        const others = res.data.auto_add ? prev.map((g) => ({ ...g, auto_add: false })) : prev;
        return existing ? others.map((g) => (g.id === existing.id ? res.data : g)) : [...others, res.data];
      });
    } catch (err) {
      throw new Error(apiError(err, 'Failed to save the group'));
    }
    setGroupForm(null);
    setToast({ message: existing ? 'Group updated' : 'Group created', type: 'success' });
  };

  const confirmDelete = async (url: string, message: string, done: () => void) => {
    setDeleteLoading(true);
    try {
      await api.delete(url);
      done();
      setToast({ message, type: 'success' });
    } catch (err) {
      setToast({ message: apiError(err, 'Failed to delete'), type: 'error' });
    } finally {
      setDeleteLoading(false);
    }
  };

  // ── Page ─────────────────────────────────────────────────────────────────────

  const chevron = (open: boolean) => (
    <ChevronRight className={`w-4 h-4 text-gray-500 shrink-0 transition-transform ${open ? 'rotate-90' : ''}`} />
  );

  return (
    <div className="space-y-6">
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}

      {adding && (
        <AddVMsModal
          group={adding.group}
          preselected={adding.vm}
          groups={groups}
          vms={vms}
          assignments={assignments}
          loadingVMs={loadingVMs}
          onClose={() => setAdding(null)}
          onSubmit={addVMs}
        />
      )}
      {runningGroup && (
        <ConfirmDeleteModal
          title="Back Up Group"
          message={`Back up every VM in "${runningGroup.name}" now? VMs that are already waiting or running are left out.`}
          onConfirm={() => runGroup(runningGroup)}
          onCancel={() => setRunningGroup(null)}
          loading={false}
          confirmLabel="Back Up"
          danger={false}
        />
      )}
      {stopping?.health?.latest_job && (
        <StopJobModal
          job={stopping.health.latest_job}
          vmName={stopping.assignment.vm_name}
          onClose={() => setStopping(null)}
          onStopped={refreshHealth}
          onError={(message) => setToast({ message, type: 'error' })}
        />
      )}
      {restoring && (
        <RestoreModal
          job={restoring}
          onClose={() => setRestoring(null)}
          onQueued={(target) => {
            setRestoring(null);
            setBackupsVersion((v) => v + 1);
            setToast({ message: `Restore queued for ${target}`, type: 'success' });
          }}
        />
      )}
      {groupForm && (
        <BackupGroupForm
          group={groupForm.group}
          targets={targets}
          onSubmit={saveGroup}
          onCancel={() => setGroupForm(null)}
        />
      )}
      {moving && (
        <EditAssignmentModal
          assignment={moving}
          groups={groups.filter((g) => !assignments.some((a) => a.group_id === g.id && vmKey(a) === vmKey(moving)))}
          onClose={() => setMoving(null)}
          onSubmit={move}
        />
      )}
      {removing && (
        <ConfirmDeleteModal
          title="Remove VM from group"
          message={`Stop backing up "${removing.vm_name}" in this group? Its existing backups are kept.`}
          onConfirm={() => confirmDelete(`/backups/assignments/${removing.id}`, `${removing.vm_name} removed`, () => {
            setAssignments((prev) => prev.filter((a) => a.id !== removing.id));
            setRemoving(null);
          })}
          onCancel={() => setRemoving(null)}
          loading={deleteLoading}
          confirmLabel="Remove"
        />
      )}
      {deletingGroup && (
        <ConfirmDeleteModal
          title="Delete Backup Group"
          message={`Delete the group "${deletingGroup.name}"? Its ${plural(assignments.filter((a) => a.group_id === deletingGroup.id).length, 'VM')} will no longer be backed up by it.`}
          onConfirm={() => confirmDelete(`/backups/groups/${deletingGroup.id}`, 'Group deleted', () => {
            setGroups((prev) => prev.filter((g) => g.id !== deletingGroup.id));
            setAssignments((prev) => prev.filter((a) => a.group_id !== deletingGroup.id));
            setDeletingGroup(null);
          })}
          onCancel={() => setDeletingGroup(null)}
          loading={deleteLoading}
        />
      )}

      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-white">Backups</h1>
          <p className="text-gray-500 text-sm">Which VMs are backed up, and how</p>
        </div>
        {isAdmin && (
          <button onClick={() => setGroupForm({ group: null })} className="btn-primary flex items-center gap-2 text-sm">
            <Plus className="w-4 h-4" /> New Group
          </button>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <div className="relative flex-1 min-w-[14rem] max-w-md">
          <Search className="w-4 h-4 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            className="input pl-9"
            placeholder="Search VMs and groups"
            aria-label="Search VMs and groups"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <button
          onClick={() => setOnlyProblems(!onlyProblems)}
          aria-pressed={onlyProblems}
          className={`flex items-center gap-2 px-3 py-2 text-sm rounded-lg border transition-colors ${
            onlyProblems ? 'border-amber-600 bg-amber-900/30 text-amber-300' : 'border-gray-700 text-gray-300 hover:bg-gray-800'
          }`}
        >
          <AlertTriangle className="w-4 h-4" /> Needs attention ({problems})
        </button>
        <button
          onClick={() => saveCollapsed(new Set(allCollapsed ? [] : keys))}
          disabled={filtering}
          className="px-3 py-2 text-sm text-gray-400 hover:text-gray-200 disabled:opacity-40 transition-colors"
        >
          {allCollapsed ? 'Expand all' : 'Collapse all'}
        </button>
      </div>

      {loading ? (
        <div className="space-y-3">{[...Array(3)].map((_, i) => <div key={i} className="skeleton h-16 rounded-xl" />)}</div>
      ) : (
        <div className="space-y-3">
          {groups.length === 0 && (
            <div className="card text-center py-12">
              <Archive className="w-10 h-10 text-gray-700 mx-auto mb-3" />
              <p className="text-gray-500 text-sm">No backup groups yet. A group sets the schedule and destination for its VMs.</p>
            </div>
          )}

          {visibleTree.map(({ group, rows, shown }) => {
            const open = isOpen(String(group.id));
            const bad = rows.filter(needsAttention).length;
            const running = rows.filter((r) => r.state === 'running').length;
            const target = targets.find((t) => t.id === group.target_id);
            return (
              <section key={group.id} className="card !p-0">
                <div className={`flex items-center gap-2 px-4 py-3 rounded-t-xl ${open ? '' : 'rounded-b-xl'} ${HIGHLIGHT}`}>
                  <button
                    onClick={() => toggle(String(group.id))}
                    aria-expanded={open}
                    className="flex items-center gap-3 min-w-0 flex-1 text-left"
                  >
                    {chevron(open)}
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                        <span className="text-sm font-semibold text-white truncate">{group.name}</span>
                        <span className="text-xs text-gray-400">{plural(rows.length, 'VM')}</span>
                        {group.auto_add && <span className="text-xs text-gray-400">takes new VMs</span>}
                        {running > 0 && <span className="text-xs text-blue-400">{running} running</span>}
                        {bad > 0 && <span className="text-xs text-amber-400">{bad} need{bad === 1 ? 's' : ''} attention</span>}
                      </div>
                      <div className="text-xs text-gray-500 mt-0.5 truncate">
                        {schedule(group)}
                        {target ? `, to ${target.name}` : <span className="text-amber-500">, no destination set</span>}
                      </div>
                    </div>
                  </button>
                  {isAdmin && (
                    <div className="flex items-center gap-1 shrink-0">
                      {rows.length > 0 && (
                        <button
                          onClick={() => setRunningGroup(group)}
                          className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-gray-300 bg-gray-800 hover:bg-gray-700 rounded-lg transition-colors"
                        >
                          <Play className="w-3.5 h-3.5" /> Back up all
                        </button>
                      )}
                      <button
                        onClick={() => setAdding({ group })}
                        className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-gray-300 bg-gray-800 hover:bg-gray-700 rounded-lg transition-colors"
                      >
                        <Plus className="w-3.5 h-3.5" /> Add VMs
                      </button>
                      <IconButton label={`Edit group ${group.name}`} onClick={() => setGroupForm({ group })} hover="hover:text-gray-200">
                        <Pencil className="w-3.5 h-3.5" />
                      </IconButton>
                      <IconButton label={`Delete group ${group.name}`} onClick={() => setDeletingGroup(group)} hover="hover:text-red-400">
                        <Trash2 className="w-3.5 h-3.5" />
                      </IconButton>
                    </div>
                  )}
                </div>

                {open && (
                  <ul className="border-t border-gray-800 pl-6 pr-2 py-1">
                    {shown.length === 0 && <li className="py-3 pl-4 text-sm text-gray-500">No VMs in this group yet.</li>}
                    {shown.map((row) => {
                      const { assignment, health: h, state, text, detail } = row;
                      const active = h?.latest_job?.status === 'running' || h?.latest_job?.status === 'pending';
                      return (
                      <li key={assignment.id}>
                        <div className={ROW}>
                          <button
                            onClick={() => toggleVM(assignment.id)}
                            aria-expanded={openVMs.has(assignment.id)}
                            title="Show backups"
                            className="flex items-center gap-3 min-w-0 flex-1 text-left"
                          >
                            {chevron(openVMs.has(assignment.id))}
                            <StateIcon state={state} />
                            <span className="min-w-0">
                              <span className="block text-sm text-gray-100 break-words">{assignment.vm_name}</span>
                              {detail && <span className="block text-xs text-gray-500 truncate" title={detail}>{detail}</span>}
                            </span>
                          </button>
                          <div className={`text-xs text-right shrink-0 ${
                            state === 'failed' ? 'text-red-400' : state === 'warning' ? 'text-amber-400'
                              : state === 'running' ? 'text-blue-400' : 'text-gray-400'}`}
                          >
                            {text}
                            {state === 'ok' && !!h?.last_backup_bytes && (
                              <span className="text-gray-500"> · {formatBytes(h.last_backup_bytes)} copied</span>
                            )}
                          </div>
                          <div className="flex gap-1 shrink-0">
                            {isAdmin && active && !h?.latest_job?.stop_requested && (
                              <IconButton label={`Stop the backup of ${assignment.vm_name}`} onClick={() => setStopping(row)} hover="hover:text-red-400">
                                <OctagonX className="w-3.5 h-3.5" />
                              </IconButton>
                            )}
                            {(!active || h?.latest_job?.waiting_for_hours) && (
                              <IconButton label={`Back up ${assignment.vm_name} now`} onClick={() => runNow(assignment)} hover="hover:text-green-400">
                                <Play className="w-3.5 h-3.5" />
                              </IconButton>
                            )}
                            {isAdmin && groups.length > 1 && (
                              <IconButton label={`Move ${assignment.vm_name} to another group`} onClick={() => setMoving(assignment)} hover="hover:text-gray-200">
                                <ArrowRightLeft className="w-3.5 h-3.5" />
                              </IconButton>
                            )}
                            {isAdmin && (
                              <IconButton label={`Remove ${assignment.vm_name} from group`} onClick={() => setRemoving(assignment)} hover="hover:text-red-400">
                                <Trash2 className="w-3.5 h-3.5" />
                              </IconButton>
                            )}
                          </div>
                        </div>
                        {openVMs.has(assignment.id) && (
                          <div className="border-l border-gray-800 pl-[4.25rem] pr-2">
                            <VMBackups
                              assignment={assignment}
                              canRestore={isAdmin}
                              onRestore={setRestoring}
                              refresh={backupsVersion}
                            />
                          </div>
                        )}
                      </li>
                      );
                    })}
                  </ul>
                )}
              </section>
            );
          })}

          {!onlyProblems && visibleUnprotected.length > 0 && (
            <section className="card !p-0 border-dashed">
              <button
                onClick={() => toggle(UNPROTECTED)}
                aria-expanded={isOpen(UNPROTECTED)}
                className={`flex items-center gap-3 w-full px-4 py-3 text-left rounded-t-xl ${isOpen(UNPROTECTED) ? '' : 'rounded-b-xl'} ${HIGHLIGHT}`}
              >
                {chevron(isOpen(UNPROTECTED))}
                <ShieldOff className="w-4 h-4 text-gray-400 shrink-0" />
                <span className="text-sm font-semibold text-white">Not backed up</span>
                <span className="text-xs text-gray-400">{plural(unprotected.length, 'VM')} in no group</span>
              </button>
              {isOpen(UNPROTECTED) && (
                <ul className="border-t border-gray-800 pl-6 pr-2 py-1">
                  {visibleUnprotected.map((vm) => (
                    <li key={vmKey(vm)} className={ROW}>
                      <span className="text-sm text-gray-300 flex-1 min-w-0 break-words">{vm.name}</span>
                      {vm.power_state !== 'poweredOn' && <span className="text-xs text-gray-500">powered off</span>}
                      {isAdmin && groups.length > 0 && (
                        <button
                          onClick={() => setAdding({ group: null, vm })}
                          aria-label={`Add ${vm.name} to a group`}
                          className="text-xs text-primary-400 hover:text-primary-300 transition-colors"
                        >
                          Add to group
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}

          {filtering && visibleTree.length === 0 && (onlyProblems || visibleUnprotected.length === 0) && (
            <p className="text-sm text-gray-500 text-center py-8">
              {onlyProblems && !term ? 'Nothing needs attention.' : 'Nothing matches.'}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
