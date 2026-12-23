import React, { useState, useEffect } from 'react';
import { User } from '../types';
import api from '../services/api';
import UserForm from '../components/Users/UserForm';
import Toast from '../components/UI/Toast';
import { Plus, Pencil, Trash2, Key, Shield, ShieldOff, UserCheck, UserX } from 'lucide-react';
import { formatDate } from '../utils/format';
import { useAuth } from '../hooks/useAuth';
import { useTimezone } from '../context/TimezoneContext';
import { X } from 'lucide-react';

interface PasswordModalProps {
  user: User;
  onSubmit: (password: string) => Promise<void>;
  onCancel: () => void;
}

function PasswordModal({ user, onSubmit, onCancel }: PasswordModalProps) {
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (password.length < 4) {
      setError('Password must be at least 4 characters');
      return;
    }
    setLoading(true);
    try {
      await onSubmit(password);
    } catch {
      setError('Failed to update password');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-sm shadow-2xl">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800">
          <h2 className="text-lg font-semibold text-white">Change Password</h2>
          <button onClick={onCancel} className="text-gray-400 hover:text-white"><X className="w-5 h-5" /></button>
        </div>
        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          <p className="text-sm text-gray-400">Setting new password for <span className="text-white font-medium">{user.username}</span></p>
          {error && <div className="text-sm text-red-400 bg-red-900/20 border border-red-800 rounded-lg p-3">{error}</div>}
          <div>
            <label className="label">New Password</label>
            <input type="password" className="input" value={password} onChange={(e) => setPassword(e.target.value)} autoFocus required />
          </div>
          <div className="flex gap-3">
            <button type="button" onClick={onCancel} className="btn-secondary flex-1">Cancel</button>
            <button type="submit" disabled={loading} className="btn-primary flex-1">{loading ? 'Saving...' : 'Update'}</button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function Users() {
  const { user: currentUser } = useAuth();
  const { timezone } = useTimezone();
  const [users, setUsers] = useState<User[]>([]);
  const [loading, setLoading] = useState(true);
  const [showForm, setShowForm] = useState(false);
  const [editUser, setEditUser] = useState<User | null>(null);
  const [passwordUser, setPasswordUser] = useState<User | null>(null);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  useEffect(() => { fetchUsers(); }, []);

  const fetchUsers = async () => {
    try {
      const res = await api.get<User[]>('/users');
      setUsers(res.data);
    } catch {
      setToast({ message: 'Failed to load users', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const handleCreate = async (data: { username: string; email: string; password: string; is_admin: boolean; is_active: boolean }) => {
    const res = await api.post<User>('/users', data);
    setUsers([...users, res.data]);
    setShowForm(false);
    setToast({ message: 'User created', type: 'success' });
  };

  const handleUpdate = async (data: { username: string; email: string; password: string; is_admin: boolean; is_active: boolean }) => {
    if (!editUser) return;
    const updateData: Record<string, unknown> = {
      username: data.username,
      email: data.email,
      is_admin: data.is_admin,
      is_active: data.is_active,
    };
    const res = await api.put<User>(`/users/${editUser.id}`, updateData);
    if (data.password) {
      await api.put(`/users/${editUser.id}/password`, { password: data.password });
    }
    setUsers(users.map((u) => (u.id === editUser.id ? res.data : u)));
    setEditUser(null);
    setToast({ message: 'User updated', type: 'success' });
  };

  const handleDelete = async (id: number) => {
    if (!confirm('Delete this user?')) return;
    await api.delete(`/users/${id}`);
    setUsers(users.filter((u) => u.id !== id));
    setToast({ message: 'User deleted', type: 'success' });
  };

  const handlePasswordChange = async (password: string) => {
    if (!passwordUser) return;
    await api.put(`/users/${passwordUser.id}/password`, { password });
    setPasswordUser(null);
    setToast({ message: 'Password updated', type: 'success' });
  };

  return (
    <div className="space-y-6">
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}
      {(showForm || editUser) && (
        <UserForm
          user={editUser}
          onSubmit={editUser ? handleUpdate : handleCreate}
          onCancel={() => { setShowForm(false); setEditUser(null); }}
        />
      )}
      {passwordUser && (
        <PasswordModal
          user={passwordUser}
          onSubmit={handlePasswordChange}
          onCancel={() => setPasswordUser(null)}
        />
      )}

      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-white">Users</h1>
          <p className="text-gray-500 text-sm">Manage user accounts and permissions</p>
        </div>
        <button onClick={() => setShowForm(true)} className="btn-primary flex items-center gap-2 text-sm">
          <Plus className="w-4 h-4" /> Add User
        </button>
      </div>

      {loading ? (
        <div className="space-y-2">{[...Array(3)].map((_, i) => <div key={i} className="skeleton h-16 rounded-xl" />)}</div>
      ) : (
        <div className="card">
          {users.length === 0 ? (
            <p className="text-gray-500 text-sm text-center py-8">No users found.</p>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-gray-500 border-b border-gray-800">
                  <th className="pb-3 pr-4">User</th>
                  <th className="pb-3 pr-4">Email</th>
                  <th className="pb-3 pr-4">Role</th>
                  <th className="pb-3 pr-4">Status</th>
                  <th className="pb-3 pr-4">Created</th>
                  <th className="pb-3">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-800">
                {users.map((user) => (
                  <tr key={user.id} className="hover:bg-gray-800/30">
                    <td className="py-3 pr-4">
                      <div className="flex items-center gap-3">
                        <div className="w-8 h-8 rounded-full bg-primary-600 flex items-center justify-center text-white text-xs font-bold shrink-0">
                          {user.username[0].toUpperCase()}
                        </div>
                        <div>
                          <div className="font-medium text-gray-200">{user.username}</div>
                          {user.id === currentUser?.id && (
                            <div className="text-xs text-primary-400">You</div>
                          )}
                        </div>
                      </div>
                    </td>
                    <td className="py-3 pr-4 text-gray-400">{user.email ?? '-'}</td>
                    <td className="py-3 pr-4">
                      {user.is_admin ? (
                        <div className="flex items-center gap-1 text-primary-400">
                          <Shield className="w-4 h-4" />
                          <span className="text-xs font-medium">Admin</span>
                        </div>
                      ) : (
                        <div className="flex items-center gap-1 text-gray-500">
                          <ShieldOff className="w-4 h-4" />
                          <span className="text-xs">User</span>
                        </div>
                      )}
                    </td>
                    <td className="py-3 pr-4">
                      {user.is_active ? (
                        <div className="flex items-center gap-1 text-green-400">
                          <UserCheck className="w-4 h-4" />
                          <span className="text-xs font-medium">Active</span>
                        </div>
                      ) : (
                        <div className="flex items-center gap-1 text-gray-500">
                          <UserX className="w-4 h-4" />
                          <span className="text-xs">Inactive</span>
                        </div>
                      )}
                    </td>
                    <td className="py-3 pr-4 text-gray-500 text-xs">{formatDate(user.created_at, timezone)}</td>
                    <td className="py-3">
                      <div className="flex items-center gap-1">
                        <button onClick={() => setEditUser(user)} className="p-1.5 text-gray-500 hover:text-gray-200 rounded">
                          <Pencil className="w-3.5 h-3.5" />
                        </button>
                        <button onClick={() => setPasswordUser(user)} className="p-1.5 text-gray-500 hover:text-primary-400 rounded">
                          <Key className="w-3.5 h-3.5" />
                        </button>
                        {user.id !== currentUser?.id && (
                          <button onClick={() => handleDelete(user.id)} className="p-1.5 text-gray-500 hover:text-red-400 rounded">
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}
