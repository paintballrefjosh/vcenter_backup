import React, { useState, useEffect } from 'react';
import { AlertConfig, AlertType } from '../../types';
import api from '../../services/api';
import { Bell, BellOff } from 'lucide-react';
import Toast from '../UI/Toast';

const alertLabels: Record<AlertType, { title: string; description: string }> = {
  backup_complete: { title: 'Backup Complete', description: 'Notify when a backup job finishes successfully' },
  backup_failed: { title: 'Backup Problems', description: 'Notify when a backup or restore fails, or a backup looks too small or is damaged' },
  storage_warning: { title: 'Storage Warning', description: 'Notify when a backup target is almost full or unavailable' },
  vcenter_disconnected: { title: 'vCenter Disconnected', description: 'Notify when a vCenter connection is lost, or a certificate is about to expire' },
};

export default function AlertsConfig() {
  const [alerts, setAlerts] = useState<AlertConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState<number | null>(null);
  const [testing, setTesting] = useState<number | null>(null);
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null);

  useEffect(() => { fetchAlerts(); }, []);

  const fetchAlerts = async () => {
    try {
      const res = await api.get<AlertConfig[]>('/admin/alerts');
      setAlerts(res.data);
    } catch {
      setToast({ message: 'Failed to load alert configs', type: 'error' });
    } finally {
      setLoading(false);
    }
  };

  const updateAlert = async (alert: AlertConfig, updates: Partial<AlertConfig>) => {
    setSaving(alert.id);
    try {
      const res = await api.put<AlertConfig>(`/admin/alerts/${alert.id}`, updates);
      setAlerts(alerts.map((a) => (a.id === alert.id ? res.data : a)));
      setToast({ message: 'Alert config saved', type: 'success' });
    } catch {
      setToast({ message: 'Failed to save alert config', type: 'error' });
    } finally {
      setSaving(null);
    }
  };

  const sendTest = async (alert: AlertConfig) => {
    setTesting(alert.id);
    try {
      await api.post(`/admin/alerts/${alert.id}/test`);
      setToast({ message: 'Test alert sent', type: 'success' });
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setToast({ message: detail ?? 'Failed to send test alert', type: 'error' });
    } finally {
      setTesting(null);
    }
  };

  if (loading) {
    return <div className="space-y-4">{[...Array(4)].map((_, i) => <div key={i} className="skeleton h-32 rounded-xl" />)}</div>;
  }

  return (
    <div>
      {toast && <Toast message={toast.message} type={toast.type} onClose={() => setToast(null)} />}
      <p className="text-sm text-gray-500 mb-4">
        Problems always appear under the bell. Add an email address or webhook to hear about them elsewhere too.
        Email also needs the SMTP settings on the General tab. A problem that keeps repeating is sent once a day.
      </p>
      <div className="space-y-4">
        {alerts.map((alert) => {
          const meta = alertLabels[alert.type] ?? { title: alert.type, description: '' };
          return (
            <div key={alert.id} className={`card border ${alert.enabled ? 'border-gray-700' : 'border-gray-800 opacity-70'}`}>
              <div className="flex items-start justify-between mb-4">
                <div className="flex items-center gap-3">
                  {alert.enabled ? (
                    <Bell className="w-5 h-5 text-primary-400" />
                  ) : (
                    <BellOff className="w-5 h-5 text-gray-500" />
                  )}
                  <div>
                    <div className="text-sm font-semibold text-white">{meta.title}</div>
                    <div className="text-xs text-gray-500">{meta.description}</div>
                  </div>
                </div>
                <button
                  onClick={() => updateAlert(alert, { enabled: !alert.enabled })}
                  disabled={saving === alert.id}
                  className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${alert.enabled ? 'bg-primary-600' : 'bg-gray-600'}`}
                >
                  <span className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${alert.enabled ? 'translate-x-6' : 'translate-x-1'}`} />
                </button>
              </div>

              {alert.enabled && (
                <div className="space-y-3">
                  <div>
                    <label className="label">Email Recipients (comma-separated)</label>
                    <input
                      className="input text-sm"
                      defaultValue={alert.email_recipients ?? ''}
                      placeholder="ops@company.com, alerts@company.com"
                      onBlur={(e) => {
                        if (e.target.value !== (alert.email_recipients ?? '')) {
                          updateAlert(alert, { email_recipients: e.target.value });
                        }
                      }}
                    />
                  </div>
                  <div>
                    <label className="label">Webhook URL</label>
                    <input
                      className="input text-sm"
                      defaultValue={alert.webhook_url ?? ''}
                      placeholder="https://hooks.slack.com/..."
                      onBlur={(e) => {
                        if (e.target.value !== (alert.webhook_url ?? '')) {
                          updateAlert(alert, { webhook_url: e.target.value });
                        }
                      }}
                    />
                  </div>
                  {alert.type === 'storage_warning' && (
                    <div>
                      <label className="label">Threshold: {alert.threshold_percent}%</label>
                      <input
                        type="range"
                        min={50}
                        max={99}
                        value={alert.threshold_percent}
                        onChange={(e) => {
                          const val = parseInt(e.target.value);
                          setAlerts(alerts.map((a) => (a.id === alert.id ? { ...a, threshold_percent: val } : a)));
                        }}
                        onPointerUp={(e) => updateAlert(alert, { threshold_percent: parseInt(e.currentTarget.value) })}
                        onKeyUp={(e) => updateAlert(alert, { threshold_percent: parseInt(e.currentTarget.value) })}
                        className="w-full accent-primary-500"
                      />
                      <div className="flex justify-between text-xs text-gray-500 mt-1">
                        <span>50%</span><span>99%</span>
                      </div>
                    </div>
                  )}
                  <button
                    onClick={() => sendTest(alert)}
                    disabled={testing === alert.id || (!alert.email_recipients && !alert.webhook_url)}
                    className="px-3 py-1.5 text-xs rounded-lg bg-gray-800 text-gray-300 hover:bg-gray-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                  >
                    {testing === alert.id ? 'Sending...' : 'Send test'}
                  </button>
                </div>
              )}
            </div>
          );
        })}
        {alerts.length === 0 && (
          <div className="card text-center py-12">
            <Bell className="w-10 h-10 text-gray-600 mx-auto mb-2" />
            <p className="text-gray-500">No alert configurations found.</p>
          </div>
        )}
      </div>
    </div>
  );
}
