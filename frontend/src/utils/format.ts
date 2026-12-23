/**
 * Parse an ISO datetime string as UTC regardless of whether it carries a
 * timezone suffix. The backend serializes naive datetimes without 'Z', but
 * they are always stored in UTC. Without this, JavaScript treats them as
 * local time, causing times to appear shifted by the local UTC offset.
 */
function parseUTC(iso: string): Date {
  if (!/[Zz]$/.test(iso) && !/[+-]\d{2}:\d{2}$/.test(iso)) {
    return new Date(iso + 'Z');
  }
  return new Date(iso);
}

export function formatDistanceToNow(isoString: string): string {
  const date = parseUTC(isoString);
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  const diffSecs = Math.floor(diffMs / 1000);
  const diffMins = Math.floor(diffSecs / 60);
  const diffHours = Math.floor(diffMins / 60);
  const diffDays = Math.floor(diffHours / 24);

  if (diffSecs < 60) return 'just now';
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 30) return `${diffDays}d ago`;
  return date.toLocaleDateString();
}

export function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
}

export function formatDate(isoString: string, timezone?: string): string {
  return parseUTC(isoString).toLocaleString(undefined, {
    timeZone: timezone,
    year: 'numeric', month: 'short', day: '2-digit',
    hour: '2-digit', minute: '2-digit',
  });
}

export function formatDateTime(isoString: string | null, timezone?: string): string {
  if (!isoString) return '—';
  return parseUTC(isoString).toLocaleString(undefined, {
    timeZone: timezone,
    month: 'short', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}
