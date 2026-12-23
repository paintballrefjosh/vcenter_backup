import React, { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useWebSocket } from '../hooks/useWebSocket';
import { DashboardUpdate, BackupOverview, VCenterStatus, BackupTarget, VMHealth } from '../types';
import BackupJobsOverview from '../components/Dashboard/BackupJobsOverview';
import VCenterConnections from '../components/Dashboard/VCenterConnections';
import StorageUtilization from '../components/Dashboard/StorageUtilization';
import api from '../services/api';
import { Server, Activity, XCircle, HardDrive, AlertTriangle } from 'lucide-react';

interface StatCardProps {
  title: string;
  value: number | string;
  icon: React.ElementType;
  color: string;
  loading?: boolean;
}

function StatCard({ title, value, icon: Icon, color, loading }: StatCardProps) {
  if (loading) {
    return (
      <div className="card">
        <div className="skeleton h-4 w-24 mb-3" />
        <div className="skeleton h-8 w-16" />
      </div>
    );
  }

  return (
    <div className="card flex items-center gap-4">
      <div className={`p-3 rounded-xl ${color}`}>
        <Icon className="w-6 h-6 text-white" />
      </div>
      <div>
        <div className="text-2xl font-bold text-white">{value}</div>
        <div className="text-sm text-gray-400">{title}</div>
      </div>
    </div>
  );
}

function VMHealthWidget({ health, loading }: { health: VMHealth[]; loading: boolean }) {
  const overdue = health.filter((v) => v.is_overdue);

  if (loading) {
    return (
      <div className="card">
        <div className="skeleton h-4 w-32 mb-3" />
        <div className="space-y-2">
          {[...Array(2)].map((_, i) => <div key={i} className="skeleton h-10 rounded" />)}
        </div>
      </div>
    );
  }

  return (
    <div className="card">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-base font-semibold text-white">VM Health</h3>
        <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${
          overdue.length > 0
            ? 'bg-amber-900/40 text-amber-400 border border-amber-700'
            : 'bg-emerald-900/40 text-emerald-400 border border-emerald-700'
        }`}>
          {overdue.length === 0 ? 'All current' : `${overdue.length} overdue`}
        </span>
      </div>

      {health.length === 0 ? (
        <p className="text-xs text-gray-500 text-center py-4">No VMs configured for backup.</p>
      ) : overdue.length === 0 ? (
        <p className="text-xs text-gray-500 text-center py-4">All {health.length} VMs backed up on schedule.</p>
      ) : (
        <div className="space-y-2">
          {overdue.map((vm) => (
            <div key={vm.vm_id} className="flex items-start gap-2 p-2 rounded bg-amber-950/30 border border-amber-800/40">
              <AlertTriangle className="w-3.5 h-3.5 text-amber-400 shrink-0 mt-0.5" />
              <div className="min-w-0 flex-1">
                <Link
                  to={`/job-log?vm=${encodeURIComponent(vm.vm_name)}`}
                  className="text-xs font-medium text-amber-300 hover:text-amber-200 truncate block"
                >
                  {vm.vm_name}
                </Link>
                <div className="text-xs text-gray-500 mt-0.5">
                  {vm.last_backup_time
                    ? `Last: ${Math.round(vm.hours_since!)}h ago · every ${vm.expected_freq_hours}h`
                    : `Never backed up · every ${vm.expected_freq_hours}h`}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default function Dashboard() {
  const { data: wsData, status } = useWebSocket<DashboardUpdate>('/ws/dashboard');
  const [overview, setOverview] = useState<BackupOverview | null>(null);
  const [connections, setConnections] = useState<VCenterStatus[]>([]);
  const [targets, setTargets] = useState<BackupTarget[]>([]);
  const [vmHealth, setVmHealth] = useState<VMHealth[]>([]);
  const [initialLoading, setInitialLoading] = useState(true);

  const fetchAll = useCallback(async () => {
    try {
      const [overviewRes, connectionsRes, targetsRes, healthRes] = await Promise.all([
        api.get<BackupOverview>('/dashboard/overview'),
        api.get<VCenterStatus[]>('/dashboard/vcenter-connections'),
        api.get<BackupTarget[]>('/dashboard/storage'),
        api.get<VMHealth[]>('/dashboard/vm-health'),
      ]);
      setOverview(overviewRes.data);
      setConnections(connectionsRes.data);
      setTargets(targetsRes.data);
      setVmHealth(healthRes.data);
    } catch (e) {
      console.error('Dashboard fetch error:', e);
    } finally {
      setInitialLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  // Without the live connection, ask instead
  useEffect(() => {
    if (status === 'connected') return;
    const interval = setInterval(() => { if (!document.hidden) fetchAll(); }, 15_000);
    return () => clearInterval(interval);
  }, [status === 'connected', fetchAll]); // eslint-disable-line react-hooks/exhaustive-deps

  // VM health isn't part of the live updates: load it again when a job starts or
  // ends, and now and then because backups become overdue as time passes
  const jobCounts = overview && [overview.active_jobs, overview.pending_jobs, overview.success_jobs, overview.failed_jobs].join();
  useEffect(() => {
    if (!jobCounts) return;
    const refresh = () => api.get<VMHealth[]>('/dashboard/vm-health').then((r) => setVmHealth(r.data)).catch(() => {});
    refresh();
    const interval = setInterval(refresh, 300_000);
    return () => clearInterval(interval);
  }, [jobCounts]);

  // WebSocket updates
  useEffect(() => {
    if (wsData) {
      setOverview(wsData.overview);
      setConnections(wsData.vcenter_connections);
      setTargets(wsData.storage);
    }
  }, [wsData]);

  const connectedVCenters = connections.filter((c) => c.status === 'connected').length;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-white">Dashboard</h1>
          <p className="text-gray-500 text-sm">Real-time backup infrastructure overview</p>
        </div>
        <div className={`flex items-center gap-2 text-xs px-3 py-1.5 rounded-full border ${
          status === 'connected'
            ? 'border-green-700 bg-green-900/20 text-green-400'
            : 'border-gray-700 bg-gray-800 text-gray-400'
        }`}>
          <span className={`w-2 h-2 rounded-full ${status === 'connected' ? 'bg-green-400 animate-pulse' : 'bg-gray-500'}`} />
          {status === 'connected' ? 'Live' : 'Connecting...'}
        </div>
      </div>

      {/* Stat Cards */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <StatCard
          title="Total VMs"
          value={overview?.total_vms ?? 0}
          icon={Server}
          color="bg-blue-600"
          loading={initialLoading}
        />
        <StatCard
          title="Active Jobs"
          value={overview?.active_jobs ?? 0}
          icon={Activity}
          color="bg-emerald-600"
          loading={initialLoading}
        />
        <StatCard
          title="Failed Jobs"
          value={overview?.failed_jobs ?? 0}
          icon={XCircle}
          color="bg-red-600"
          loading={initialLoading}
        />
        <StatCard
          title="vCenters Online"
          value={`${connectedVCenters}/${connections.length}`}
          icon={HardDrive}
          color="bg-purple-600"
          loading={initialLoading}
        />
      </div>

      {/* Main Grid */}
      <div className="grid grid-cols-1 xl:grid-cols-3 gap-6">
        {/* Recent Jobs - full width on md, 2/3 on xl */}
        <div className="xl:col-span-2">
          <BackupJobsOverview
            jobs={overview?.recent_jobs ?? []}
            pendingJobs={overview?.pending_jobs_list ?? []}
            loading={initialLoading}
          />
        </div>

        {/* vCenter Connections + Storage + VM Health */}
        <div className="space-y-6">
          <VCenterConnections
            connections={connections}
            loading={initialLoading}
          />
          <StorageUtilization targets={targets} loading={initialLoading} />
          <VMHealthWidget health={vmHealth} loading={initialLoading} />
        </div>
      </div>
    </div>
  );
}
