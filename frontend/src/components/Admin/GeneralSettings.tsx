import React, { useState, useEffect } from 'react';
import { GeneralSetting } from '../../types';
import api from '../../services/api';
import { Pencil, Check, X } from 'lucide-react';
import Toast from '../UI/Toast';
import { useTimezone } from '../../context/TimezoneContext';

const TIMEZONES = [
  { label: '— Americas —', value: '', disabled: true },
  { label: 'US/Central (Chicago)',        value: 'America/Chicago' },
  { label: 'US/Eastern (New York)',        value: 'America/New_York' },
  { label: 'US/Mountain (Denver)',         value: 'America/Denver' },
  { label: 'US/Pacific (Los Angeles)',     value: 'America/Los_Angeles' },
  { label: 'US/Alaska (Anchorage)',        value: 'America/Anchorage' },
  { label: 'US/Hawaii (Honolulu)',         value: 'Pacific/Honolulu' },
  { label: 'Canada/Atlantic (Halifax)',    value: 'America/Halifax' },
  { label: 'Canada/Eastern (Toronto)',     value: 'America/Toronto' },
  { label: 'Canada/Pacific (Vancouver)',   value: 'America/Vancouver' },
  { label: 'Mexico/Central (Mexico City)', value: 'America/Mexico_City' },
  { label: 'Brazil (São Paulo)',           value: 'America/Sao_Paulo' },
  { label: 'Argentina (Buenos Aires)',     value: 'America/Argentina/Buenos_Aires' },
  { label: '— Europe —', value: '', disabled: true },
  { label: 'UTC',                          value: 'UTC' },
  { label: 'UK (London)',                  value: 'Europe/London' },
  { label: 'Central European (Berlin)',    value: 'Europe/Berlin' },
  { label: 'Eastern European (Helsinki)', value: 'Europe/Helsinki' },
  { label: 'Moscow',                       value: 'Europe/Moscow' },
  { label: '— Asia / Pacific —', value: '', disabled: true },
  { label: 'India (Kolkata)',              value: 'Asia/Kolkata' },
  { label: 'China (Shanghai)',             value: 'Asia/Shanghai' },
  { label: 'Japan (Tokyo)',                value: 'Asia/Tokyo' },
  { label: 'Australia/Eastern (Sydney)',   value: 'Australia/Sydney' },
  { label: 'Australia/Western (Perth)',    value: 'Australia/Perth' },
  { label: 'New Zealand (Auckland)',       value: 'Pacific/Auckland' },
];

export default function GeneralSettings() {
  const [settings, setSettings] = useState<GeneralSetting[]>([]);
  const [loading, setLoading] = useState(true);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [editValue, setEditValue] = useState('');
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);
  const { setTimezone } = useTimezone();

  useEffect(() => {
    fetchSettings();
  }, []);

  const fetchSettings = async () => {
    try {
      const res = await api.get<GeneralSetting[]>('/admin/settings');
      setSettings(res.data);
    } catch {
      setToast({ message: 'Failed to load settings', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const PASSWORD_KEYS = ['smtp_password'];

  const startEdit = (setting: GeneralSetting) => {
    setEditingKey(setting.key);
    // Don't pre-fill password fields — user must re-enter to change
    setEditValue(PASSWORD_KEYS.includes(setting.key) ? '' : (setting.value ?? ''));
  };

  const cancelEdit = () => {
    setEditingKey(null);
    setEditValue('');
  };

  const saveEdit = async (key: string) => {
    try {
      const res = await api.put<GeneralSetting>(`/admin/settings/${key}`, { value: editValue });
      setSettings(settings.map((s) => (s.key === key ? res.data : s)));
      if (key === 'timezone' && editValue) setTimezone(editValue);
      setToast({ message: 'Setting updated', type: 'success' });
      cancelEdit();
    } catch {
      setToast({ message: 'Failed to update setting', type: 'error' });
    }
  };

  if (loading) {
    return (
      <div className="space-y-2">
        {[...Array(4)].map((_, i) => (
          <div key={i} className="skeleton h-14 w-full rounded-lg" />
        ))}
      </div>
    );
  }

  return (
    <div>
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}
      {settings.length === 0 ? (
        <div className="card text-center py-12">
          <p className="text-gray-500">No settings configured yet.</p>
        </div>
      ) : (
        <div className="card divide-y divide-gray-800">
          {settings.map((setting) => (
            <div key={setting.key} className="flex items-center justify-between py-3 first:pt-0 last:pb-0">
              <div className="flex-1 min-w-0 mr-4">
                <div className="text-sm font-medium text-gray-200">{setting.key}</div>
                {setting.description && (
                  <div className="text-xs text-gray-500">{setting.description}</div>
                )}
              </div>
              {editingKey === setting.key ? (
                <div className="flex items-center gap-2">
                  {setting.key === 'timezone' ? (
                    <select
                      className="input text-sm w-64"
                      value={editValue}
                      onChange={(e) => setEditValue(e.target.value)}
                      autoFocus
                    >
                      {TIMEZONES.map((tz, i) =>
                        tz.disabled ? (
                          <option key={i} value="" disabled>{tz.label}</option>
                        ) : (
                          <option key={tz.value} value={tz.value}>{tz.label}</option>
                        )
                      )}
                    </select>
                  ) : PASSWORD_KEYS.includes(setting.key) ? (
                    <input
                      type="password"
                      className="input text-sm w-48"
                      value={editValue}
                      placeholder="Enter new password"
                      onChange={(e) => setEditValue(e.target.value)}
                      autoFocus
                    />
                  ) : (
                    <input
                      className="input text-sm w-48"
                      value={editValue}
                      onChange={(e) => setEditValue(e.target.value)}
                      autoFocus
                    />
                  )}
                  <button onClick={() => saveEdit(setting.key)} className="text-green-400 hover:text-green-300">
                    <Check className="w-5 h-5" />
                  </button>
                  <button onClick={cancelEdit} className="text-gray-400 hover:text-white">
                    <X className="w-5 h-5" />
                  </button>
                </div>
              ) : (
                <div className="flex items-center gap-2">
                  <span className="text-sm text-gray-400 font-mono">
                    {PASSWORD_KEYS.includes(setting.key)
                      ? (setting.value ? '••••••••' : '-')
                      : (setting.value ?? '-')}
                  </span>
                  <button onClick={() => startEdit(setting)} className="text-gray-500 hover:text-gray-200">
                    <Pencil className="w-4 h-4" />
                  </button>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
