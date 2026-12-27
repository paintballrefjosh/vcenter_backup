import React, { useState, useEffect } from 'react';
import { AlertConfig, GeneralSetting } from '../../types';
import api from '../../services/api';
import { Pencil, Check, X, Send } from 'lucide-react';
import Toast from '../UI/Toast';
import { useTimezone } from '../../context/TimezoneContext';
import { useAuth } from '../../hooks/useAuth';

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

/** Sends a message with the saved settings, by default to whoever gets the alerts. */
function TestEmail({ editing }: { editing: boolean }) {
  const { user } = useAuth();
  const [to, setTo] = useState('');
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    api.get<AlertConfig[]>('/admin/alerts')
      .then((res) => res.data.find((a) => a.email_recipients)?.email_recipients)
      .catch(() => undefined)
      .then((address) => setTo((typed) => typed || address || user?.email || ''));
  }, [user?.email]);

  const send = async (e: React.FormEvent) => {
    e.preventDefault();
    setSending(true);
    setResult(null);
    try {
      await api.post('/admin/settings/test-email', { to });
      setResult({ ok: true, text: `The mail server accepted the message to ${to}. Check that it arrived, also in the spam folder.` });
    } catch (err: any) {
      const detail = err.response?.data?.detail;
      setResult({ ok: false, text: typeof detail === 'string' ? `Not sent: ${detail}` : err.response?.status === 422 ? 'Enter a valid email address.' : 'Could not send the test email.' });
    } finally {
      setSending(false);
    }
  };

  return (
    <form onSubmit={send} className="py-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <label htmlFor="test-email" className="text-sm font-medium text-gray-200">Test email</label>
          <div className="text-xs text-gray-500">
            {editing ? 'Save or cancel your change first' : 'Sends a message with the saved smtp settings above'}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <input
            id="test-email"
            className="input text-sm w-64"
            value={to}
            placeholder="you@example.com"
            onChange={(e) => setTo(e.target.value)}
          />
          <button type="submit" disabled={sending || editing || !to.trim()} className="btn-secondary text-sm whitespace-nowrap flex items-center gap-2 disabled:opacity-50">
            <Send className="w-4 h-4" />
            {sending ? 'Sending...' : 'Send test email'}
          </button>
        </div>
      </div>
      <p role="status" className={`text-sm break-words ${result ? 'mt-2' : ''} ${result?.ok ? 'text-green-400' : 'text-red-400'}`}>
        {result?.text}
      </p>
    </form>
  );
}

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
      // Keep the email settings together, also ones a later version added
      const first = res.data.findIndex((s) => s.key.startsWith('smtp_'));
      const rank = (s: GeneralSetting, i: number) => (s.key.startsWith('smtp_') ? first : i);
      setSettings(res.data.map((s, i) => ({ s, r: rank(s, i) })).sort((a, b) => a.r - b.r).map(({ s }) => s));
    } catch {
      setToast({ message: 'Failed to load settings', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const PASSWORD_KEYS = ['smtp_password'];
  const SWITCH_KEYS = ['smtp_verify_certificate', 'daily_summary', 'restore_test'];
  const lastSmtp = settings.filter((s) => s.key.startsWith('smtp_')).pop()?.key;

  const startEdit = (setting: GeneralSetting) => {
    setEditingKey(setting.key);
    // Don't pre-fill password fields — user must re-enter to change
    setEditValue(PASSWORD_KEYS.includes(setting.key) ? '' : (setting.value ?? ''));
  };

  const cancelEdit = () => {
    setEditingKey(null);
    setEditValue('');
  };

  const toggle = async ({ key, value }: GeneralSetting) => {
    try {
      const res = await api.put<GeneralSetting>(`/admin/settings/${key}`, { value: value === 'false' ? 'true' : 'false' });
      setSettings((all) => all.map((s) => (s.key === key ? res.data : s)));
      setToast({ message: 'Setting updated', type: 'success' });
    } catch {
      setToast({ message: 'Failed to update setting', type: 'error' });
    }
  };

  const saveEdit = async (key: string) => {
    try {
      const res = await api.put<GeneralSetting>(`/admin/settings/${key}`, { value: editValue });
      setSettings(settings.map((s) => (s.key === key ? res.data : s)));
      if (key === 'timezone' && editValue) setTimezone(editValue);
      setToast({ message: 'Setting updated', type: 'success' });
      cancelEdit();
    } catch (err: any) {
      const detail = err.response?.data?.detail;
      setToast({ message: typeof detail === 'string' ? detail : 'Failed to update setting', type: 'error' });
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
            <React.Fragment key={setting.key}>
            <div className="flex items-center justify-between py-3 first:pt-0 last:pb-0">
              <div className="flex-1 min-w-0 mr-4">
                <div className="text-sm font-medium text-gray-200">{setting.key}</div>
                {setting.description && (
                  <div className="text-xs text-gray-500">{setting.description}</div>
                )}
              </div>
              {SWITCH_KEYS.includes(setting.key) ? (
                <button
                  type="button"
                  role="switch"
                  aria-checked={setting.value !== 'false'}
                  aria-label={setting.key}
                  onClick={() => toggle(setting)}
                  className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors ${
                    setting.value !== 'false' ? 'bg-primary-600' : 'bg-gray-600'
                  }`}
                >
                  <span
                    className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                      setting.value !== 'false' ? 'translate-x-6' : 'translate-x-1'
                    }`}
                  />
                </button>
              ) : editingKey === setting.key ? (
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
                      type={setting.key === 'daily_summary_time' ? 'time' : 'text'}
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
            {setting.key === lastSmtp && <TestEmail editing={!!editingKey?.startsWith('smtp_')} />}
            </React.Fragment>
          ))}
        </div>
      )}
    </div>
  );
}
