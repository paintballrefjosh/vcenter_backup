import React from 'react';
import { VCenterStatus } from '../../types';
import { Server, Wifi, WifiOff } from 'lucide-react';

interface Props {
  connections: VCenterStatus[];
  loading?: boolean;
}

export default function VCenterConnections({ connections, loading }: Props) {
  if (loading) {
    return (
      <div className="card">
        <div className="skeleton h-6 w-48 mb-4" />
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          {[...Array(3)].map((_, i) => (
            <div key={i} className="skeleton h-20 w-full rounded-lg" />
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="card">
      <h3 className="text-base font-semibold text-white mb-4">vCenter Connections</h3>
      {connections.length === 0 ? (
        <p className="text-gray-500 text-sm">No vCenter servers configured.</p>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          {connections.map((conn) => (
            <div
              key={conn.id}
              className={`flex items-start gap-3 p-3 rounded-lg border ${
                conn.status === 'connected'
                  ? 'border-green-800/50 bg-green-900/20'
                  : 'border-red-800/50 bg-red-900/20'
              }`}
            >
              <div className={`mt-0.5 ${conn.status === 'connected' ? 'text-green-400' : 'text-red-400'}`}>
                <Server className="w-5 h-5" />
              </div>
              <div className="flex-1 min-w-0">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium text-white truncate">{conn.name}</span>
                  {conn.status === 'connected' ? (
                    <Wifi className="w-4 h-4 text-green-400 shrink-0" />
                  ) : (
                    <WifiOff className="w-4 h-4 text-red-400 shrink-0" />
                  )}
                </div>
                <div className="text-xs text-gray-400 truncate">{conn.host}</div>
                {conn.latency_ms !== null && conn.latency_ms !== undefined && (
                  <div className="text-xs text-gray-500 mt-0.5">{conn.latency_ms.toFixed(0)}ms</div>
                )}
                <div className={`text-xs mt-0.5 font-medium ${conn.status === 'connected' ? 'text-green-400' : 'text-red-400'}`}>
                  {conn.status === 'connected' ? 'Connected' : 'Disconnected'}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
