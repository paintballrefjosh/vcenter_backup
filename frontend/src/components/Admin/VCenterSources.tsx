import React, { useState, useEffect } from 'react';
import { VCenterServer, VCenterCreate } from '../../types';
import api, { apiError } from '../../services/api';
import { Plus, Pencil, Trash2, Server, Eye, EyeOff, X } from 'lucide-react';
import Toast from '../UI/Toast';
import { useTimezone } from '../../context/TimezoneContext';
import { formatDateTime } from '../../utils/format';

interface VCenterFormProps {
  server?: VCenterServer | null;
  onSubmit: (data: VCenterCreate) => Promise<void>;
  onCancel: () => void;
}

function VCenterForm({ server, onSubmit, onCancel }: VCenterFormProps) {
  const [form, setForm] = useState<VCenterCreate>({
    name: server?.name ?? '',
    host: server?.host ?? '',
    port: server?.port ?? 443,
    username: server?.username ?? '',
    password: '',
    ssl_verify: server?.ssl_verify ?? true,
    ca_certificate: server?.ca_certificate ?? '',
    is_active: server?.is_active ?? true,
  });
  const [showPwd, setShowPwd] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);
    try {
      await onSubmit(form);
    } catch (err: unknown) {
      setError(apiError(err, 'Failed to save the vCenter'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-md shadow-2xl">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">{server ? 'Edit vCenter' : 'Add vCenter Server'}</h2>
          <button onClick={onCancel} className="text-gray-400 hover:text-white"><X className="w-5 h-5" /></button>
        </div>
        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {error && <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3">{error}</div>}
          <div>
            <label className="label">Display Name</label>
            <input className="input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required />
          </div>
          <div className="grid grid-cols-3 gap-3">
            <div className="col-span-2">
              <label className="label">Hostname / IP</label>
              <input className="input" value={form.host} onChange={(e) => setForm({ ...form, host: e.target.value })} required placeholder="vcenter.example.com" />
            </div>
            <div>
              <label className="label">Port</label>
              <input type="number" className="input" value={form.port} onChange={(e) => setForm({ ...form, port: parseInt(e.target.value) })} required />
            </div>
          </div>
          <div>
            <label className="label">Username</label>
            <input className="input" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} required placeholder="administrator@vsphere.local" />
          </div>
          <div>
            <label className="label">Password</label>
            <div className="relative">
              <input
                type={showPwd ? 'text' : 'password'}
                className="input pr-10"
                value={form.password}
                onChange={(e) => setForm({ ...form, password: e.target.value })}
                required={!server}
                placeholder={server ? '(leave blank to keep)' : ''}
              />
              <button type="button" onClick={() => setShowPwd(!showPwd)} className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-200">
                {showPwd ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
            </div>
          </div>
          <div className="flex items-center gap-6">
            <label className="flex items-center gap-2 cursor-pointer">
              <input type="checkbox" checked={form.ssl_verify} onChange={(e) => setForm({ ...form, ssl_verify: e.target.checked })} className="w-4 h-4 rounded" />
              <span className="text-sm text-gray-300">Verify certificate</span>
            </label>
            <label className="flex items-center gap-2 cursor-pointer">
              <input type="checkbox" checked={form.is_active} onChange={(e) => setForm({ ...form, is_active: e.target.checked })} className="w-4 h-4 rounded" />
              <span className="text-sm text-gray-300">Active</span>
            </label>
          </div>
          {form.ssl_verify && (
            <div>
              <label className="label" htmlFor="ca-certificate">CA certificate (optional)</label>
              <textarea
                id="ca-certificate"
                className="input font-mono text-xs h-28"
                value={form.ca_certificate ?? ''}
                onChange={(e) => setForm({ ...form, ca_certificate: e.target.value })}
                placeholder="-----BEGIN CERTIFICATE-----"
                spellCheck={false}
              />
              <p className="mt-1 text-xs text-gray-500">
                Needed when vCenter uses its own certificates. Get it from "Download trusted root CA certificates" on the vCenter's home page.
              </p>
            </div>
          )}
          <div className="flex gap-3 pt-2">
            <button type="button" onClick={onCancel} className="btn-secondary flex-1">Cancel</button>
            <button type="submit" disabled={loading} className="btn-primary flex-1">{loading ? 'Saving...' : server ? 'Update' : 'Add'}</button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function VCenterSources() {
  const { timezone } = useTimezone();
  const [servers, setServers] = useState<VCenterServer[]>([]);
  const [loading, setLoading] = useState(true);
  const [showForm, setShowForm] = useState(false);
  const [editServer, setEditServer] = useState<VCenterServer | null>(null);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  useEffect(() => { fetchServers(); }, []);

  const fetchServers = async () => {
    try {
      const res = await api.get<VCenterServer[]>('/admin/vcenter-servers');
      setServers(res.data);
    } catch {
      setToast({ message: 'Failed to load vCenter servers', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const handleCreate = async (data: VCenterCreate) => {
    const res = await api.post<VCenterServer>('/admin/vcenter-servers', data);
    setServers([...servers, res.data]);
    setShowForm(false);
    setToast({ message: 'vCenter server added', type: 'success' });
  };

  const handleUpdate = async (data: VCenterCreate) => {
    if (!editServer) return;
    const res = await api.put<VCenterServer>(`/admin/vcenter-servers/${editServer.id}`, data);
    setServers(servers.map((s) => (s.id === editServer.id ? res.data : s)));
    setEditServer(null);
    setToast({ message: 'vCenter server updated', type: 'success' });
  };

  const handleDelete = async (id: number) => {
    if (!confirm('Delete this vCenter server?')) return;
    await api.delete(`/admin/vcenter-servers/${id}`);
    setServers(servers.filter((s) => s.id !== id));
    setToast({ message: 'vCenter server deleted', type: 'success' });
  };

  return (
    <div>
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}
      {(showForm || editServer) && (
        <VCenterForm
          server={editServer}
          onSubmit={editServer ? handleUpdate : handleCreate}
          onCancel={() => { setShowForm(false); setEditServer(null); }}
        />
      )}
      <div className="flex justify-between items-center mb-4">
        <h3 className="text-base font-semibold text-white">vCenter Servers</h3>
        <button onClick={() => setShowForm(true)} className="btn-primary flex items-center gap-2 text-sm">
          <Plus className="w-4 h-4" /> Add vCenter
        </button>
      </div>
      {loading ? (
        <div className="space-y-3">{[...Array(3)].map((_, i) => <div key={i} className="skeleton h-16 rounded-xl" />)}</div>
      ) : servers.length === 0 ? (
        <div className="card text-center py-12">
          <Server className="w-10 h-10 text-gray-600 mx-auto mb-2" />
          <p className="text-gray-500">No vCenter servers configured.</p>
        </div>
      ) : (
        <div className="card divide-y divide-gray-800">
          {servers.map((server) => (
            <div key={server.id} className="flex items-center justify-between py-3 first:pt-0 last:pb-0">
              <div className="flex items-center gap-3">
                <Server className="w-5 h-5 text-primary-400" />
                <div>
                  <div className="text-sm font-medium text-white">{server.name}</div>
                  <div className="text-xs text-gray-500">{server.host}:{server.port} · {server.username}</div>
                  {server.last_connected && (
                    <div className="text-xs text-gray-600">
                      Last seen: {formatDateTime(server.last_connected, timezone)}
                    </div>
                  )}
                </div>
              </div>
              <div className="flex items-center gap-3">
                <span className={`text-xs font-medium ${server.is_active ? 'text-green-400' : 'text-gray-500'}`}>
                  {server.is_active ? 'Active' : 'Inactive'}
                </span>
                <button onClick={() => setEditServer(server)} className="p-1 text-gray-500 hover:text-gray-200">
                  <Pencil className="w-4 h-4" />
                </button>
                <button onClick={() => handleDelete(server.id)} className="p-1 text-gray-500 hover:text-red-400">
                  <Trash2 className="w-4 h-4" />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
