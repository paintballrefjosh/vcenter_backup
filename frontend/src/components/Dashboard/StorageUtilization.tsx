import React from 'react';
import { BackupTarget } from '../../types';
import { HardDrive } from 'lucide-react';

interface Props {
  targets: BackupTarget[];
  loading?: boolean;
}

function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

function getUtilColor(percent: number): string {
  if (percent >= 90) return 'bg-red-500';
  if (percent >= 75) return 'bg-yellow-500';
  return 'bg-green-500';
}

const typeIcons: Record<string, string> = {
  local: 'Local',
  nfs: 'NFS',
  smb: 'SMB',
  s3: 'S3',
};

export default function StorageUtilization({ targets, loading }: Props) {
  if (loading) {
    return (
      <div className="card">
        <div className="skeleton h-6 w-48 mb-4" />
        {[...Array(3)].map((_, i) => (
          <div key={i} className="skeleton h-16 w-full mb-3 rounded-lg" />
        ))}
      </div>
    );
  }

  return (
    <div className="card">
      <h3 className="text-base font-semibold text-white mb-4">Storage Utilization</h3>
      {targets.length === 0 ? (
        <p className="text-gray-500 text-sm">No backup targets configured.</p>
      ) : (
        <div className="space-y-4">
          {targets.map((target) => (
            <div key={target.id}>
              <div className="flex items-center justify-between mb-1.5">
                <div className="flex items-center gap-2">
                  <HardDrive className="w-4 h-4 text-gray-400" />
                  <span className="text-sm font-medium text-gray-200">{target.name}</span>
                  <span className="text-xs bg-gray-800 text-gray-400 px-1.5 py-0.5 rounded">
                    {typeIcons[target.type] ?? target.type}
                  </span>
                </div>
                <span className="text-sm text-gray-400">
                  {target.utilization_percent.toFixed(1)}%
                </span>
              </div>
              <div className="w-full bg-gray-800 rounded-full h-2">
                <div
                  className={`h-2 rounded-full transition-all ${getUtilColor(target.utilization_percent)}`}
                  style={{ width: `${Math.min(target.utilization_percent, 100)}%` }}
                />
              </div>
              <div className="flex justify-between mt-1 text-xs text-gray-500">
                <span>Used: {formatBytes(target.used_bytes)}</span>
                <span>Total: {formatBytes(target.total_bytes)}</span>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
