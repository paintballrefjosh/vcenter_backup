import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, Bell, CheckCircle2, XCircle } from 'lucide-react';
import api from '../../services/api';
import { NotificationList } from '../../types';
import { formatDistanceToNow } from '../../utils/format';

const POLL_MS = 60_000;

function LevelIcon({ level }: { level: string }) {
  if (level === 'error') return <XCircle className="w-4 h-4 text-red-400 shrink-0 mt-0.5" />;
  if (level === 'warning') return <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />;
  return <CheckCircle2 className="w-4 h-4 text-green-400 shrink-0 mt-0.5" />;
}

export default function NotificationBell() {
  const [list, setList] = useState<NotificationList>({ unread: 0, items: [] });
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const res = await api.get<NotificationList>('/notifications');
      setList(res.data);
      setFailed(false);
      return res.data;
    } catch {
      setFailed(true);
      return null;
    }
  }, []);

  useEffect(() => {
    load();
    const id = setInterval(load, POLL_MS);
    return () => clearInterval(id);
  }, [load]);

  useEffect(() => {
    if (!open) return;
    const onClick = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onClick);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onClick);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const toggle = async () => {
    if (open) { setOpen(false); return; }
    setOpen(true);
    const latest = await load();
    if (latest?.unread && latest.items.length) {
      await api.post('/notifications/read', { up_to_id: latest.items[0].id })
        .then(() => setList({ ...latest, unread: 0 }))
        .catch(() => {});
    }
  };

  return (
    <div className="relative" ref={ref}>
      <button
        onClick={toggle}
        aria-label={list.unread ? `Notifications, ${list.unread} unread` : 'Notifications'}
        aria-expanded={open}
        className="relative p-2 text-gray-400 hover:text-gray-100 rounded-lg hover:bg-gray-800 transition-colors"
      >
        <Bell className="w-5 h-5" />
        {list.unread > 0 && (
          <span className="absolute -top-0.5 -right-0.5 min-w-[1.1rem] h-[1.1rem] px-1 bg-red-500 rounded-full text-[10px] leading-[1.1rem] font-semibold text-white text-center">
            {list.unread > 99 ? '99+' : list.unread}
          </span>
        )}
      </button>

      {open && (
        <div className="absolute right-0 mt-2 w-96 max-w-[calc(100vw-2rem)] bg-gray-800 border border-gray-700 rounded-xl shadow-xl z-50">
          <div className="px-4 py-3 border-b border-gray-700 text-sm font-medium text-white">Notifications</div>
          <div className="max-h-96 overflow-y-auto divide-y divide-gray-700/60">
            {list.items.length === 0 ? (
              <p className="px-4 py-8 text-sm text-gray-500 text-center">
                {failed ? 'Could not load notifications.' : 'Nothing to report.'}
              </p>
            ) : list.items.map((n) => (
              <div key={n.id} className="flex gap-3 px-4 py-3">
                <LevelIcon level={n.level} />
                <div className="min-w-0 flex-1">
                  <div className="text-sm text-gray-100 break-words">{n.title}</div>
                  <div className="text-xs text-gray-400 mt-0.5 whitespace-pre-line break-words">{n.body}</div>
                  <div className="text-xs text-gray-500 mt-1">
                    {formatDistanceToNow(n.created_at)}{n.count > 1 && ` · happened ${n.count} times`}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
