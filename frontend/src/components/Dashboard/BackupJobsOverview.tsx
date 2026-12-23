import React from 'react';
import { Link } from 'react-router-dom';
import { BackupJob } from '../../types';
import { formatDistanceToNow } from '../../utils/format';

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '—';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  const idx = Math.min(i, sizes.length - 1);
  return `${parseFloat((bytes / Math.pow(k, idx)).toFixed(1))} ${sizes[idx]}`;
}

interface Props {
  jobs: BackupJob[];
  pendingJobs?: BackupJob[];
  loading?: boolean;
}

const statusBadge = (status: string) => {
  switch (status) {
    case 'success': return <span className="badge-success">Success</span>;
    case 'failed': return <span className="badge-error">Failed</span>;
    case 'running': return <span className="badge-info">Running</span>;
    case 'pending': return <span className="badge-neutral">Pending</span>;
    default: return <span className="badge-neutral">{status}</span>;
  }
};

const typeBadge = (type: string) => {
  return type === 'full'
    ? <span className="text-xs text-purple-400 font-medium">Full</span>
    : <span className="text-xs text-cyan-400 font-medium">Incremental</span>;
};

export default function BackupJobsOverview({ jobs, pendingJobs = [], loading }: Props) {
  if (loading) {
    return (
      <div className="card">
        <div className="skeleton h-6 w-48 mb-4" />
        {[...Array(5)].map((_, i) => (
          <div key={i} className="skeleton h-10 w-full mb-2" />
        ))}
      </div>
    );
  }

  return (
    <div className="card">
      {pendingJobs.length > 0 && (
        <div className="mb-6">
          <h3 className="text-base font-semibold text-white mb-3">
            Pending Queue
            <span className="ml-2 text-xs font-normal text-amber-400 bg-amber-400/10 px-2 py-0.5 rounded-full">
              {pendingJobs.length} waiting
            </span>
          </h3>
          <div className="space-y-1.5">
            {pendingJobs.map((job) => (
              <div
                key={job.id}
                className="flex items-center justify-between px-3 py-2 rounded-lg bg-amber-500/5 border border-amber-500/20"
              >
                <div className="flex items-center gap-3 min-w-0">
                  <span className="text-sm font-medium text-gray-200 truncate max-w-[180px]">
                    {job.vm_name}
                  </span>
                  {typeBadge(job.type)}
                </div>
                <div className="flex items-center gap-3 flex-shrink-0">
                  <span className="text-xs text-amber-400 font-medium bg-amber-400/10 px-2 py-0.5 rounded-full">
                    Pending
                  </span>
                  <span className="text-xs text-gray-500">
                    {formatDistanceToNow(job.created_at)}
                  </span>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <h3 className="text-base font-semibold text-white mb-4">Recent Backup Jobs</h3>
      {jobs.length === 0 ? (
        <p className="text-gray-500 text-sm">No backup jobs yet.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-gray-500 border-b border-gray-800">
                <th className="pb-2 pr-4">VM</th>
                <th className="pb-2 pr-4">Type</th>
                <th className="pb-2 pr-4">Status</th>
                <th className="pb-2 pr-4">Size</th>
                <th className="pb-2">Started</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-800">
              {jobs.slice(0, 10).map((job) => (
                <tr key={job.id} className="hover:bg-gray-800/30 transition-colors">
                  <td className="py-2.5 pr-4 font-medium truncate max-w-[150px]">
                    <Link
                      to={`/job-log?vm=${encodeURIComponent(job.vm_name)}`}
                      className="text-gray-200 hover:text-primary-400 transition-colors"
                    >
                      {job.vm_name}
                    </Link>
                  </td>
                  <td className="py-2.5 pr-4">{typeBadge(job.type)}</td>
                  <td className="py-2.5 pr-4">{statusBadge(job.status)}</td>
                  <td className="py-2.5 pr-4">
                    {job.status === 'success' && job.total_size_bytes > 0 ? (
                      <div>
                        <div className="text-gray-400">{formatBytes(job.total_size_bytes)}</div>
                        <div className="text-xs mt-0.5">
                          {job.size_bytes > 0
                            ? <span className="text-emerald-400">{formatBytes(job.size_bytes)} new</span>
                            : <span className="text-gray-600">deduplicated</span>}
                        </div>
                      </div>
                    ) : (
                      <span className="text-gray-400">{formatBytes(job.size_bytes)}</span>
                    )}
                  </td>
                  <td className="py-2.5 text-gray-500 text-xs">
                    {job.start_time ? formatDistanceToNow(job.start_time) : formatDistanceToNow(job.created_at)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
