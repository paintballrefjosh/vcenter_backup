// ---- Users ----
export interface User {
  id: number;
  username: string;
  email: string | null;
  is_active: boolean;
  is_admin: boolean;
  created_at: string;
}

export interface Token {
  access_token: string;
  refresh_token: string;
  token_type: string;
}

export interface LoginRequest {
  username: string;
  password: string;
}

// ---- vCenter ----
export interface VCenterServer {
  id: number;
  name: string;
  host: string;
  port: number;
  username: string;
  ssl_verify: boolean;
  ca_certificate: string | null;
  is_active: boolean;
  last_connected: string | null;
  created_at: string;
}

export interface VCenterCreate {
  name: string;
  host: string;
  port: number;
  username: string;
  password: string;
  ssl_verify: boolean;
  ca_certificate: string | null;
  is_active: boolean;
}

export interface VCenterStatus {
  id: number;
  name: string;
  host: string;
  status: 'connected' | 'disconnected';
  latency_ms: number | null;
  last_connected: string | null;
}

export interface VMInfo {
  vm_id: string;
  name: string;
  power_state: string;
  memory_mb: number;
  cpu_count: number;
  vcenter_id: number;
  vcenter_name: string;
}

// ---- Backup ----
export type JobStatus = 'pending' | 'running' | 'success' | 'failed';
export type JobType = 'full' | 'incremental' | 'restore';

export interface BackupGroup {
  id: number;
  name: string;
  target_id: number | null;
  retention_days: number;
  max_backups: number;
  incremental_freq_hours: number;
  full_backup_enabled: boolean;
  full_freq_days: number;
  auto_retry: boolean;
  use_cbt: boolean;
  window_start: number | null;
  window_end: number | null;
  auto_add: boolean;
  created_at: string;
}

export interface BackupGroupCreate {
  name: string;
  target_id: number | null;
  retention_days: number;
  max_backups: number;
  incremental_freq_hours: number;
  full_backup_enabled: boolean;
  full_freq_days: number;
  auto_retry: boolean;
  use_cbt: boolean;
  window_start: number | null;
  window_end: number | null;
  auto_add: boolean;
}

export interface BackupJob {
  id: number;
  group_id: number | null;
  vm_name: string;
  vm_id: string;
  vcenter_id: number | null;
  status: JobStatus;
  start_time: string | null;
  end_time: string | null;
  size_bytes: number;
  total_size_bytes: number;
  type: JobType;
  error_message: string | null;
  progress_message: string | null;
  speed_samples: string | null;
  source_job_id: number | null;
  retry_count: number;
  cbt_change_ids: string | null;
  parent_job_id: number | null;
  verified: boolean;
  restore_vm_name: string | null;
  restore_datastore: string | null;
  restore_power_on: boolean;
  has_checksums: boolean;
  checked_at: string | null;
  damage: string | null;
  stop_requested: boolean;
  created_at: string;
}

export interface BackupFileEntry {
  name: string;
  size_bytes: number;
  is_dir: boolean;
}

export interface VMBackupAssignment {
  id: number;
  vm_id: string;
  vm_name: string;
  vcenter_id: number;
  group_id: number;
  created_at: string;
}

export interface BackupOverview {
  total_vms: number;
  active_jobs: number;
  failed_jobs: number;
  success_jobs: number;
  pending_jobs: number;
  recent_jobs: BackupJob[];
  pending_jobs_list: BackupJob[];
}

// ---- Settings ----
export type TargetType = 'local' | 'nfs' | 'smb' | 's3' | 'ssh';
export type AlertType = 'backup_complete' | 'backup_failed' | 'storage_warning' | 'vcenter_disconnected';

export interface GeneralSetting {
  id: number;
  key: string;
  value: string | null;
  description: string | null;
}

export interface BackupTarget {
  id: number;
  name: string;
  type: TargetType;
  path: string | null;
  host: string | null;
  username: string | null;
  is_active: boolean;
  total_bytes: number;
  used_bytes: number;
  utilization_percent: number;
  validation_error: string | null;
  host_key_type: string | null;
  host_key_fingerprint: string | null;
  identity_changed: boolean;
  app_backup_at: string | null;
  app_backup_error: string | null;
}

export interface BackupTargetCreate {
  name: string;
  type: TargetType;
  path?: string;
  host?: string;
  username?: string;
  password?: string;
  is_active: boolean;
}

export interface AlertConfig {
  id: number;
  type: AlertType;
  enabled: boolean;
  email_recipients: string | null;
  webhook_url: string | null;
  threshold_percent: number;
}

export interface NotificationList {
  unread: number;
  items: {
    id: number;
    level: 'error' | 'warning' | 'info';
    title: string;
    body: string;
    count: number;
    created_at: string;
  }[];
}

// ---- WebSocket ----
export interface WsMessage<T = unknown> {
  type: string;
  data: T;
  timestamp: string;
}

export interface DashboardUpdate {
  overview: BackupOverview;
  vcenter_connections: VCenterStatus[];
  storage: BackupTarget[];
  bandwidth: { data: BandwidthPoint[] };
}

export interface VMHealth {
  assignment_id: number;
  vm_id: string;
  vm_name: string;
  group_name: string;
  last_backup_time: string | null;
  hours_since: number | null;
  expected_freq_hours: number;
  is_overdue: boolean;
  last_backup_bytes: number | null;
  latest_job: {
    id: number;
    status: JobStatus;
    type: JobType;
    size_bytes: number;
    total_size_bytes: number;
    error_message: string | null;
    stop_requested: boolean;
    waiting_for_hours: boolean;
  } | null;
}

export interface BandwidthPoint {
  timestamp: string;
  upload_mbps: number;
  download_mbps: number;
}

// ---- Damage checks ----
interface CheckedVM { vcenter_id: number; vm_id: string }
export interface CheckStatus {
  running: (CheckedVM & { percent: number }) | null;
  waiting: CheckedVM[];
}

// ---- Restore tests ----
export interface RestoreTests {
  running: { assignment_id: number; step: string; percent: number | null } | null;
  waiting: number[];
  results: Record<string, { at: string; ok: boolean | null; text: string | null }>;
}
