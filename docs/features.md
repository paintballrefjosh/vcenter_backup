# Feature Documentation

## Dashboard

The dashboard provides a real-time overview of your backup infrastructure, updated via WebSocket every 15 seconds.

### Stat Cards
Four summary cards at the top of the dashboard:
- **Total VMs**: Count of VMs currently assigned to backup groups
- **Active Jobs**: Backup jobs currently in `running` state
- **Failed Jobs**: Backup jobs in `failed` state
- **vCenters Online**: Live connected/total ratio for configured vCenter servers

### Backup Jobs Overview
A table showing the 10 most recent backup jobs with:
- VM name
- Backup type (Full / Incremental) with color coding
- Status badge (Success / Failed / Running / Pending)
- Size (GB)
- Time since started (relative)

### vCenter Connections
Cards per configured vCenter server showing:
- Server name and hostname
- Connection status (Connected / Disconnected) with icon
- Latency in milliseconds (when connected)
- Last connected timestamp

### Bandwidth Chart
A Recharts line chart showing upload and download throughput over the last 24 hours. Data is refreshed with each WebSocket update.

### Storage Utilization
Progress bars per backup target showing:
- Target name and type badge
- Used / total storage with color-coded progress bar (green < 75%, yellow < 90%, red >= 90%)

---

## Backups

### Backup Tree
- VMs are listed under their backup group. Groups can be collapsed, which is remembered in the browser
- Each VM shows its last good backup, and whether it is running, failed, overdue, needs checking or no longer in vCenter. Only verified backups count as good
- Search by VM or group name, or show only what needs attention
- "Not backed up" lists the VMs that are in no group
- Clicking a VM shows its backups, where an administrator can restore one, and the progress of a restore

### Backup Groups
Create and manage named backup policies:

| Field                  | Description                                      |
|------------------------|--------------------------------------------------|
| Name                   | Unique group identifier                          |
| Retention Days         | How long to keep backup files. The newest backup of each VM is always kept |
| Max Backups            | Maximum number of backup copies to retain        |
| Incremental Freq (hrs) | How often to run incremental backups             |
| Full Backup Enabled    | Toggle to enable/disable full backup schedule    |
| Full Backup Freq (days)| How often to run full backups. Counted from the last one, even if it has been deleted since |
| Backup Hours           | Hours in which scheduled backups may start, in the display timezone. Backups that are running when they end continue; ones still waiting start the next day. Backups you start yourself run at any time |
| Add New VMs            | Adds VMs that appear in vCenter from then on to this group. VMs that already existed are not added. Only one group can do this |

"Back up all" backs up every VM in a group now. It copies only changes where there is a good backup to build on, and leaves out VMs that already have a backup waiting or running.

### Changed Block Tracking
With "Changed Block Tracking" on, an incremental backup copies only the parts of each disk that changed since the previous backup. It works for local, NFS and SSH targets; on SMB every backup copies everything.

- A disk is stored as a folder of 64 MB pieces, such as `web-flat.vmdk.pieces`. A backup has every piece, so it is complete by itself. Unchanged pieces are hard links to the previous backup's, and take no extra space
- Deleting a backup never affects the others
- If vCenter can't say for certain what changed, the whole disk is copied
- Backups that share a piece share one copy of it. A full backup copies everything again, so keep periodic full backups on
- To get a disk without this application, join its pieces on the backup server:

```
cd job_123/web-flat.vmdk.pieces && cat * > /somewhere/web-flat.vmdk
```

Copying a backup folder elsewhere copies the shared pieces in full, unless the tool preserves hard links (such as `rsync -H`).

### Snapshots
Each backup copies the VM's disks from a temporary snapshot. If VMware Tools are running, the guest first writes its files to disk (quiescing). Otherwise the backup holds what the disk would after a power cut, which operating systems and databases recover from by themselves.

The latter is also used for Windows VMs where VMware makes a *writable* snapshot (VSS with `disk.EnableUUID`), because such a snapshot can't be copied as plain files.

### Damage Checks
Every backup has a list of checksums, `SHA256SUMS`, made from the data as it arrived. The application compares the stored backups with it every 7 days, or as often as `backup_check_days` in General Settings says (0 turns it off).

- All backups of a VM are checked together, and data they share is read once
- On an SSH target the server does the reading itself, at low priority. On SMB everything is read over the network
- Checks only run while no backup or restore does, and pause when one starts
- "Check for damage" under a VM's backups checks them as soon as possible
- A damaged backup is marked and reported as a Backup Problem. It no longer counts as a good backup, and the next one doesn't build on it. It can still be restored, after a warning
- Backups made before checksums existed are not checked. Neither are the parts an incremental backup reused from one of those, until the next full backup

To check a backup without this application:

```
cd job_123 && sha256sum -c SHA256SUMS
```

### VM Assignment
"Add VMs" on a group adds one or more VMs and queues their first full backup. VMs already in the group are not offered; VMs in another group are marked.

### Jobs Table
Shows all backup jobs with:
- VM name, backup type, status, size, start time
- Retry button for failed jobs (re-queues the job as pending)

### Stopping a Job
- Stopping a backup ends the copy within seconds, removes its snapshot and deletes what was copied. Until that is done the job shows "Stopping..."
- Stopping a restore while it is overwriting disks leaves the VM powered off and unusable until it is restored again

### Restore
Restores the contents of a VM's disks from a successful backup, into the original VM or another VM with matching disks.
- The backup and the VM are checked first. Nothing is changed unless every disk has a match of the same size.
- The VM must have no snapshots. It is powered off, and can be powered on again automatically once the restore succeeds.
- VM settings (CPU, memory, network) and firmware (NVRAM) settings are not changed.
- If a restore fails part-way, leave the VM off and retry the restore.
- Backups made before verification was added need extra confirmation, because their disks may hold old data.

---

### Restoring Single Files
"Files" next to a backup opens its disks. You can go through the folders and download single files, or whole folders as a ZIP. Nothing is changed, neither in the backup nor in the VM. Only administrators can do this, because a backup holds every file of the VM.

- Supported are ext2/3/4, NTFS, FAT, exFAT, HFS+ and UFS, also on LVM. ZFS, XFS, Btrfs, LVM thin volumes and encrypted disks can't be opened. Restore the whole VM for those.
- Links are shown but not downloaded. A ZIP lists what it leaves out in `_not_included.txt`.
- Files that Windows stored deduplicated, compacted or encrypted (EFS) are refused, because they would come out wrong.
- A backup isn't deleted while someone looks through it.

## Admin

### General Settings
A key/value table of application-wide settings. Click the pencil icon to edit any value inline. Settings are stored in the database and applied at runtime.

### Backup Targets
Configure where backup data is stored. Supported types:

| Type  | Required Fields           |
|-------|---------------------------|
| local | Path                      |
| nfs   | Host, Path                |
| smb   | Host, Path, Username, Password |
| s3    | Host/Endpoint, Username (Access Key), Password (Secret Key) |

Each target card shows current utilization with a color-coded progress bar. Passwords are encrypted with Fernet before being stored.

#### Identity of SSH servers
The first time the application connects to an SSH target it remembers the server's host key. From then on the password and backups are only sent to a server with that key.

If the key changes, the target is disabled and reported. "Review new identity" on the target shows the old and new fingerprints. Approve the new one only if you replaced or reinstalled the server. Changing a target's host makes the application learn the new server's key.

SMB, NFS and local targets have no such check.

#### Copies of the application's database
Once a day the application saves its own database (settings, groups, users, job history) to the `_app-database` folder of every active target. "Save now" on the target makes a copy right away. Every copy is read back before it counts, and a failure is reported.

The newest 30 copies are kept. `app_backup_keep` in General Settings changes that, 0 turns the copies off. How to restore one is in [installation.md](installation.md#restore-the-database).

The copies contain password hashes. The passwords of vCenter servers, targets and the mail server in them are encrypted with `SECRET_KEY`, which is not part of the copy. Keep your `.env` file somewhere safe too.

### Restore tests
A restore test proves that a backup really works. It restores the newest backup of a VM into a temporary VM, starts it, waits until its operating system reports through VMware Tools, and deletes it.

- The temporary VM has the same kind of hardware, at most 4 CPUs and 8 GB of memory, and no network card, so it can't get in the way of the original. The original is not touched
- Turn on `restore_test` in Settings > General for regular tests. Every `restore_test_days` days one VM is tested, always the one tested longest ago. "Test restore" under a VM on the Backups page tests it right away
- A test starts while no backup is running. Its data is read from the target and written to the VM's datastore, which must keep 10% free
- A failure is reported like a failed backup. If the application is stopped during a test, it deletes the temporary VM when it starts again
- Encrypted VMs, VMs with a virtual TPM and VMs that have a snapshot can't be tested. If the original doesn't run VMware Tools, the test can't tell whether the operating system started

### vCenter Servers
Configure VMware vCenter connections:
- Display name, hostname, port (default 443)
- Username and password (encrypted at rest)
- Certificate verification, for the connection and for copying disks, optionally with your own CA certificate
- Active/inactive toggle

### Alerts & Notifications
Problems appear under the bell in the header, with an unread count for each user. A problem that repeats stays one entry, and is emailed at most once a day until it is resolved. A backup that holds far less data than expected is kept, but reported as needing a check.

Toggle-based configuration for four alert types:

| Alert Type            | Trigger                                    |
|-----------------------|--------------------------------------------|
| Backup Complete       | Any backup job finishes successfully       |
| Backup Failed         | Any backup job fails                       |
| Storage Warning       | Target utilization exceeds threshold %     |
| vCenter Disconnected  | A vCenter server connection is lost, or a certificate is about to expire |

**Daily summary.** Once a day everyone who gets alerts by email also gets a summary: VMs without a recent backup and open problems first, then the last 24 hours and the free space. Alerts only report problems, so if the application itself stops, the missing summary is what tells you. Settings > General has a switch for it (`daily_summary`) and its time (`daily_summary_time`, in the display timezone).

A certificate is reported 30 days before it expires, again at 7 days, and when it has expired. This covers every active vCenter, whether or not "Verify certificate" is on, and a certificate you gave this application for HTTPS (from 28 days). The one it makes itself is replaced automatically. Certificates that live less than 90 days are reported later, in the last third of their lifetime.

Each alert supports:
- Enable/disable toggle
- Email recipients (comma-separated)
- Webhook URL (e.g., Slack incoming webhook)
- Threshold slider (Storage Warning only, 50-99%)

---

## Users

### User Table
Displays all users with username, email, role badge (Admin/User), active status, and creation date. Highlights the currently logged-in user.

### Create / Edit Users
Fields:
- Username (required, unique)
- Email (optional)
- Password (required on create, optional on edit)
- Admin toggle
- Active toggle

### Password Change
A dedicated modal for changing any user's password without requiring the current password (admin-only action).

### Protections
- Admins cannot delete their own account
- Non-admin users are blocked from all admin/user endpoints, and from restoring, stopping or deleting jobs and changing groups or assignments, with 403 responses
- Changing a user's password signs out their other sessions

---

## Authentication

- JWT tokens stored in `localStorage`
- Tokens expire after `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30)
- Automatic token refresh on 401 responses via axios interceptor
- If refresh fails, user is redirected to `/login`
- Login page shows default credential hint for initial setup
