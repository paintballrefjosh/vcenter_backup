import React, { useState, useEffect } from 'react';
import {
  VMInfo,
  BackupGroup,
  BackupGroupCreate,
  BackupJob,
  VMBackupAssignment,
  VCenterServer,
  BackupTarget,
  VMHealth,
} from '../types';
import api from '../services/api';
import { useAuth } from '../hooks/useAuth';
import BackupGroupForm from '../components/Backups/BackupGroupForm';
import NewBackupModal from '../components/Backups/NewBackupModal';
import EditAssignmentModal from '../components/Backups/EditAssignmentModal';
import ConfirmDeleteModal from '../components/UI/ConfirmDeleteModal';
import Toast from '../components/UI/Toast';
import {
  Plus, Pencil, Trash2, Server, Archive,
  CheckCircle2, XCircle, Clock, Loader2, Play, AlertTriangle,
} from 'lucide-react';

function LastJobIcon({ status }: { status: string }) {
  switch (status) {
    case 'success': return <CheckCircle2 className="w-3.5 h-3.5 text-green-400 shrink-0" />;
    case 'failed':  return <XCircle className="w-3.5 h-3.5 text-red-400 shrink-0" />;
    case 'running': return <Loader2 className="w-3.5 h-3.5 text-blue-400 animate-spin shrink-0" />;
    case 'pending': return <Clock className="w-3.5 h-3.5 text-amber-400 shrink-0" />;
    default:        return null;
  }
}

export default function Backups() {
  const isAdmin = !!useAuth().user?.is_admin;
  const [vms, setVMs] = useState<VMInfo[]>([]);
  const [groups, setGroups] = useState<BackupGroup[]>([]);
  const [jobs, setJobs] = useState<BackupJob[]>([]);
  const [assignments, setAssignments] = useState<VMBackupAssignment[]>([]);
  const [vcenterServers, setVCenterServers] = useState<VCenterServer[]>([]);
  const [targets, setTargets] = useState<BackupTarget[]>([]);
  const [vmHealth, setVmHealth] = useState<VMHealth[]>([]);
  const [loading, setLoading] = useState(true);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  // Modal visibility
  const [showNewBackup, setShowNewBackup] = useState(false);
  const [showGroupForm, setShowGroupForm] = useState(false);
  const [editGroup, setEditGroup] = useState<BackupGroup | null>(null);
  const [editAssignment, setEditAssignment] = useState<VMBackupAssignment | null>(null);
  const [deleteAssignment, setDeleteAssignment] = useState<VMBackupAssignment | null>(null);
  const [deleteGroup, setDeleteGroup] = useState<BackupGroup | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);

  useEffect(() => { fetchAll(); }, []);

  const fetchAll = async () => {
    try {
      const [vmsRes, groupsRes, jobsRes, assignRes, vcRes, targetsRes, healthRes] = await Promise.all([
        api.get<VMInfo[]>('/backups/vms'),
        api.get<BackupGroup[]>('/backups/groups'),
        api.get<BackupJob[]>('/backups/jobs'),
        api.get<VMBackupAssignment[]>('/backups/assignments'),
        isAdmin ? api.get<VCenterServer[]>('/admin/vcenter-servers') : { data: [] as VCenterServer[] },
        isAdmin ? api.get<BackupTarget[]>('/admin/backup-targets') : api.get<BackupTarget[]>('/dashboard/storage'),
        api.get<VMHealth[]>('/dashboard/vm-health'),
      ]);
      setVMs(vmsRes.data);
      setGroups(groupsRes.data);
      setJobs(jobsRes.data);
      setAssignments(assignRes.data);
      setVCenterServers(vcRes.data);
      setTargets(targetsRes.data);
      setVmHealth(healthRes.data);
    } catch {
      setToast({ message: 'Failed to load backup data', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const lastJobFor = (assignment: VMBackupAssignment): BackupJob | undefined =>
    jobs
      .filter((j) => j.vm_id === assignment.vm_id && j.group_id === assignment.group_id)
      .sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime())[0];

  // ── Assignments ──────────────────────────────────────────────────────────────

  const handleNewBackup = async (vm: VMInfo, groupId: number) => {
    const existing = assignments.find((a) => a.vm_id === vm.vm_id && a.group_id === groupId);
    if (existing) throw new Error('This VM is already assigned to that backup group');
    const res = await api.post<VMBackupAssignment>('/backups/assignments', {
      vm_id: vm.vm_id,
      vm_name: vm.name,
      vcenter_id: vm.vcenter_id,
      group_id: groupId,
    });
    setAssignments((prev) => [...prev, res.data]);
    setShowNewBackup(false);
    setToast({ message: `${vm.name} added to backup group`, type: 'success' });
    // Refresh jobs shortly to capture the triggered backup job
    setTimeout(() => api.get<BackupJob[]>('/backups/jobs').then((r) => setJobs(r.data)), 1500);
  };

  const handleRunNow = async (assignment: VMBackupAssignment) => {
    try {
      await api.post<BackupJob>(`/backups/assignments/${assignment.id}/run`);
      setToast({ message: `Backup queued for ${assignment.vm_name}`, type: 'success' });
      setTimeout(() => api.get<BackupJob[]>('/backups/jobs').then((r) => setJobs(r.data)), 800);
    } catch {
      setToast({ message: 'Failed to queue backup', type: 'error' });
    }
  };

  const handleEditAssignment = async (assignmentId: number, groupId: number) => {
    const res = await api.put<VMBackupAssignment>(`/backups/assignments/${assignmentId}`, { group_id: groupId });
    setAssignments((prev) => prev.map((a) => (a.id === assignmentId ? res.data : a)));
    setEditAssignment(null);
    setToast({ message: 'Backup assignment updated', type: 'success' });
  };

  const handleDeleteAssignment = async () => {
    if (!deleteAssignment) return;
    setDeleteLoading(true);
    try {
      await api.delete(`/backups/assignments/${deleteAssignment.id}`);
      setAssignments((prev) => prev.filter((a) => a.id !== deleteAssignment.id));
      setDeleteAssignment(null);
      setToast({ message: 'VM removed from backups', type: 'success' });
    } catch {
      setToast({ message: 'Failed to remove assignment', type: 'error' });
    } finally {
      setDeleteLoading(false);
    }
  };

  // ── Backup Groups ─────────────────────────────────────────────────────────────

  const handleCreateGroup = async (data: BackupGroupCreate) => {
    const res = await api.post<BackupGroup>('/backups/groups', data);
    setGroups((prev) => [...prev, res.data]);
    setShowGroupForm(false);
    setToast({ message: 'Backup group created', type: 'success' });
  };

  const handleUpdateGroup = async (data: BackupGroupCreate) => {
    if (!editGroup) return;
    const res = await api.put<BackupGroup>(`/backups/groups/${editGroup.id}`, data);
    setGroups((prev) => prev.map((g) => (g.id === editGroup.id ? res.data : g)));
    setEditGroup(null);
    setToast({ message: 'Backup group updated', type: 'success' });
  };

  const handleDeleteGroup = async () => {
    if (!deleteGroup) return;
    setDeleteLoading(true);
    try {
      await api.delete(`/backups/groups/${deleteGroup.id}`);
      setGroups((prev) => prev.filter((g) => g.id !== deleteGroup.id));
      setDeleteGroup(null);
      setToast({ message: 'Backup group deleted', type: 'success' });
    } catch {
      setToast({ message: 'Failed to delete group', type: 'error' });
    } finally {
      setDeleteLoading(false);
    }
  };

  return (
    <div className="space-y-6">
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}

      {/* ── Modals ── */}
      {showNewBackup && (
        <NewBackupModal
          vms={vms}
          vcenterServers={vcenterServers}
          groups={groups}
          loadingVMs={loading}
          onClose={() => setShowNewBackup(false)}
          onSubmit={handleNewBackup}
        />
      )}
      {(showGroupForm || editGroup) && (
        <BackupGroupForm
          group={editGroup}
          targets={targets}
          onSubmit={editGroup ? handleUpdateGroup : handleCreateGroup}
          onCancel={() => { setShowGroupForm(false); setEditGroup(null); }}
        />
      )}
      {editAssignment && (
        <EditAssignmentModal
          assignment={editAssignment}
          groups={groups}
          onClose={() => setEditAssignment(null)}
          onSubmit={handleEditAssignment}
        />
      )}
      {deleteAssignment && (
        <ConfirmDeleteModal
          title="Remove VM from Backups"
          message={`Remove "${deleteAssignment.vm_name}" from its backup group? Existing backup data will not be deleted.`}
          onConfirm={handleDeleteAssignment}
          onCancel={() => setDeleteAssignment(null)}
          loading={deleteLoading}
          confirmLabel="Remove"
        />
      )}
      {deleteGroup && (
        <ConfirmDeleteModal
          title="Delete Backup Group"
          message={`Delete the group "${deleteGroup.name}"? All VM assignments in this group will be removed.`}
          onConfirm={handleDeleteGroup}
          onCancel={() => setDeleteGroup(null)}
          loading={deleteLoading}
        />
      )}

      {/* ── Header ── */}
      <div>
        <h1 className="text-xl font-bold text-white">Backups</h1>
        <p className="text-gray-500 text-sm">Manage VMs and backup groups</p>
      </div>

      {/* ── Two-pane layout ── */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6" style={{ minHeight: '420px' }}>

        {/* Left: Configured backups (assignments) */}
        <div className="card flex flex-col">
          <div className="flex items-center justify-between mb-3">
            <div className="flex items-center gap-2">
              <h3 className="text-base font-semibold text-white">Configured Backups</h3>
              <span className="text-xs text-gray-500">
                {assignments.length} VM{assignments.length !== 1 ? 's' : ''}
              </span>
            </div>
            {isAdmin && (<button onClick={() => setShowNewBackup(true)} className="btn-primary flex items-center gap-2 text-sm">
              <Plus className="w-4 h-4" /> New Backup
            </button>)}
          </div>

          {loading ? (
            <div className="flex-1 space-y-2">
              {[...Array(4)].map((_, i) => <div key={i} className="skeleton h-14 rounded-lg" />)}
            </div>
          ) : assignments.length === 0 ? (
            <div className="flex-1 flex flex-col items-center justify-center text-center py-12">
              <Server className="w-10 h-10 text-gray-700 mb-3" />
              <p className="text-gray-500 text-sm">No VMs configured for backup.</p>
              {isAdmin && (<button
                onClick={() => setShowNewBackup(true)}
                className="mt-3 text-sm text-primary-400 hover:text-primary-300 transition-colors"
              >
                + Add your first VM
              </button>)}
            </div>
          ) : (
            <div className="flex-1 overflow-y-auto space-y-2">
              {assignments.map((assignment) => {
                const group = groups.find((g) => g.id === assignment.group_id);
                const vc = vcenterServers.find((v) => v.id === assignment.vcenter_id);
                const lastJob = lastJobFor(assignment);
                const health = vmHealth.find((h) => h.vm_id === assignment.vm_id);
                return (
                  <div
                    key={assignment.id}
                    className={`flex items-center justify-between p-3 rounded-lg border transition-colors ${
                      health?.is_overdue
                        ? 'border-amber-800/60 hover:border-amber-700'
                        : 'border-gray-800 hover:border-gray-700'
                    }`}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      {health?.is_overdue
                        ? <AlertTriangle className="w-3.5 h-3.5 text-amber-400 shrink-0" />
                        : lastJob && <LastJobIcon status={lastJob.status} />
                      }
                      <div className="min-w-0">
                        <div className="text-sm font-medium text-white truncate">{assignment.vm_name}</div>
                        <div className="text-xs text-gray-500 truncate mt-0.5">
                          {vc?.name ?? vms.find((v) => v.vm_id === assignment.vm_id)?.vcenter_name ?? 'Unknown vCenter'}
                          {group && (
                            <>
                              <span className="mx-1 text-gray-700">·</span>
                              <span>{group.name}</span>
                            </>
                          )}
                          {health && (
                            <>
                              <span className="mx-1 text-gray-700">·</span>
                              <span className={health.is_overdue ? 'text-amber-500' : 'text-gray-500'}>
                                {health.last_backup_time
                                  ? `${Math.round(health.hours_since!)}h ago`
                                  : 'never backed up'}
                              </span>
                            </>
                          )}
                        </div>
                      </div>
                    </div>
                    <div className="flex gap-1 shrink-0 ml-2">
                      <button
                        onClick={() => handleRunNow(assignment)}
                        className="p-1.5 text-gray-500 hover:text-green-400 hover:bg-gray-800 rounded transition-colors"
                        title="Run backup now"
                      >
                        <Play className="w-3.5 h-3.5" />
                      </button>
                      {isAdmin && (<button
                        onClick={() => setEditAssignment(assignment)}
                        className="p-1.5 text-gray-500 hover:text-gray-200 hover:bg-gray-800 rounded transition-colors"
                        title="Edit"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                      </button>)}
                      {isAdmin && (<button
                        onClick={() => setDeleteAssignment(assignment)}
                        className="p-1.5 text-gray-500 hover:text-red-400 hover:bg-gray-800 rounded transition-colors"
                        title="Remove"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>)}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Right: Backup Groups */}
        <div className="card flex flex-col">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-base font-semibold text-white">Backup Groups</h3>
            {isAdmin && (<button
              onClick={() => setShowGroupForm(true)}
              className="btn-primary flex items-center gap-2 text-sm"
            >
              <Plus className="w-4 h-4" /> New Group
            </button>)}
          </div>

          <div className="flex-1 overflow-y-auto space-y-2">
            {loading ? (
              [...Array(3)].map((_, i) => <div key={i} className="skeleton h-14 rounded-lg" />)
            ) : groups.length === 0 ? (
              <div className="flex-1 flex flex-col items-center justify-center text-center py-12">
                <Archive className="w-10 h-10 text-gray-700 mb-3" />
                <p className="text-gray-500 text-sm">No backup groups yet.</p>
                {isAdmin && (<button
                  onClick={() => setShowGroupForm(true)}
                  className="mt-3 text-sm text-primary-400 hover:text-primary-300 transition-colors"
                >
                  + Create your first group
                </button>)}
              </div>
            ) : (
              groups.map((group) => {
                const assignedCount = assignments.filter((a) => a.group_id === group.id).length;
                const groupTarget = targets.find((t) => t.id === group.target_id);
                return (
                  <div
                    key={group.id}
                    className="flex items-center justify-between p-3 rounded-lg border border-gray-800 hover:border-gray-700 transition-colors"
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      <Archive className="w-4 h-4 text-primary-400 shrink-0" />
                      <div className="min-w-0">
                        <div className="text-sm font-medium text-white truncate">{group.name}</div>
                        <div className="text-xs text-gray-500">
                          {assignedCount} VM{assignedCount !== 1 ? 's' : ''} · {group.retention_days}d retention · {group.max_size_gb}GB max
                          {groupTarget
                            ? <span> · <span className="text-primary-500">{groupTarget.name}</span></span>
                            : <span className="text-amber-600"> · no destination</span>
                          }
                        </div>
                      </div>
                    </div>
                    <div className="flex gap-1 shrink-0">
                      {isAdmin && (<button
                        onClick={() => setEditGroup(group)}
                        className="p-1.5 text-gray-500 hover:text-gray-200 hover:bg-gray-800 rounded transition-colors"
                        title="Edit"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                      </button>)}
                      {isAdmin && (<button
                        onClick={() => setDeleteGroup(group)}
                        className="p-1.5 text-gray-500 hover:text-red-400 hover:bg-gray-800 rounded transition-colors"
                        title="Delete"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>)}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
