import io
import os
import re
import uuid
import asyncio
import base64
import hashlib
import socket
import shutil
import subprocess
import tempfile
import threading
from typing import List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import paramiko
from cryptography.fernet import Fernet, InvalidToken
from app.models.settings import BackupTarget, TargetType
from app.schemas.settings import BackupTargetRead
from app.config import settings


def _get_fernet() -> Fernet:
    key_source = settings.SECRET_KEY.encode()
    # Derive a 32-byte key and base64url-encode it for Fernet
    import hashlib
    key_bytes = hashlib.sha256(key_source).digest()
    fernet_key = base64.urlsafe_b64encode(key_bytes)
    return Fernet(fernet_key)


def encrypt_value(value: str) -> str:
    f = _get_fernet()
    return f.encrypt(value.encode()).decode()


def decrypt_value(encrypted_value: str) -> str:
    f = _get_fernet()
    try:
        return f.decrypt(encrypted_value.encode()).decode()
    except InvalidToken:
        raise ValueError("The saved password can't be read, because SECRET_KEY has changed. "
                         "Enter the password again") from None


def _smb_connect(host: str, username: str, password: str):
    """Return a connected SMBConnection or raise with a descriptive message."""
    from smb.SMBConnection import SMBConnection
    for port, direct_tcp in ((445, True), (139, False)):
        try:
            conn = SMBConnection(username, password, "vcbackup", host,
                                 use_ntlm_v2=True, is_direct_tcp=direct_tcp)
            if conn.connect(host, port, timeout=10):
                return conn
            conn.close()
        except Exception:
            continue
    raise OSError(f"Could not connect to SMB host: {host}")


def _smb_makedirs(conn, share: str, path: str) -> None:
    """Ensure every directory component of path exists on the SMB share."""
    parts = [p for p in path.strip("/").split("/") if p]
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        try:
            conn.createDirectory(share, current)
        except Exception:
            pass  # Already exists


def _validate_smb_sync(host: str, username: str, password: str, path: str) -> Tuple[bool, Optional[str]]:
    """Synchronous SMB write/read/delete test."""
    try:
        from smb.SMBConnection import SMBConnection  # noqa: F401
    except ImportError:
        return False, "pysmb is not installed"

    if not path:
        return False, "No path configured for this SMB target"

    parts = path.lstrip("/").split("/", 1)
    share = parts[0]
    subpath = "/" + parts[1] if len(parts) > 1 else "/"

    test_filename = f".vcbackup_test_{uuid.uuid4().hex}.tmp"
    test_smb_path = f"{subpath.rstrip('/')}/{test_filename}"
    test_content = b"vcbackup-write-test"

    conn = None
    try:
        conn = _smb_connect(host, username, password)

        # Ensure the destination directory exists
        _smb_makedirs(conn, share, subpath)

        # Write
        conn.storeFile(share, test_smb_path, io.BytesIO(test_content))

        # Read back and verify
        buf = io.BytesIO()
        conn.retrieveFile(share, test_smb_path, buf)
        if buf.getvalue() != test_content:
            return False, "Test file content mismatch — share may be read-only or corrupted"

        return True, None

    except OSError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)
    finally:
        if conn:
            try:
                conn.deleteFiles(share, test_smb_path)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


def _get_smb_disk_usage_sync(host: str, username: str, password: str, path: str) -> Tuple[int, int]:
    """Returns (total_bytes, used_bytes) for an SMB share via smbclient. Returns (0, 0) on failure."""
    parts = path.lstrip("/").split("/", 1)
    share = parts[0]
    creds_file = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".creds", delete=False) as f:
            f.write(f"username={username}\npassword={password}\ndomain=\n")
            creds_file = f.name
        # "dir" always prints block counts; "exit" alone may not on all servers
        result = subprocess.run(
            ["smbclient", f"//{host}/{share}", "-A", creds_file, "-c", "dir"],
            capture_output=True, text=True, timeout=20,
        )
        output = result.stdout + result.stderr
        # Matches: "  79361 blocks of size 4096. 74361 blocks available"
        # or:      "  79361 blocks of size 4096,  74361 blocks available"
        m = re.search(
            r"(\d[\d,]*)\s+blocks of size\s+(\d[\d,]*)[.,]\s*(\d[\d,]*)\s+blocks available",
            output,
        )
        if m:
            def _int(s: str) -> int:
                return int(s.replace(",", ""))
            total_blocks = _int(m.group(1))
            block_size   = _int(m.group(2))
            free_blocks  = _int(m.group(3))
            total_bytes  = total_blocks * block_size
            free_bytes   = free_blocks  * block_size
            return total_bytes, total_bytes - free_bytes
    except Exception:
        pass
    finally:
        if creds_file:
            try:
                os.unlink(creds_file)
            except OSError:
                pass
    return 0, 0


SSH_PORT = 22
IDENTITY_CHANGED = "The server's identity has changed"


def _parse_host_key(host_key: str):
    kind, data = host_key.split(" ", 1)
    return paramiko.PKey.from_type_string(kind, base64.b64decode(data))


def host_key_fingerprint(host_key: str) -> str:
    """As ssh and ssh-keygen show it."""
    digest = hashlib.sha256(base64.b64decode(host_key.split(" ", 1)[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def fetch_host_key(host: str, kind: Optional[str] = None) -> str:
    """
    The public key a server identifies itself with. Doesn't sign in. A server
    can have several; `kind` asks for that type if it has one.
    """
    sock = socket.create_connection((host, SSH_PORT), timeout=15)
    transport = paramiko.Transport(sock)
    try:
        if kind:
            options = transport.get_security_options()
            # RSA keys are used with several signature types
            wanted = [t for t in options.key_types if t == kind or (kind == "ssh-rsa" and t.startswith("rsa-"))]
            options.key_types = wanted + [t for t in options.key_types if t not in wanted]
        transport.start_client(timeout=15)
        key = transport.get_remote_server_key()
        return f"{key.get_name()} {key.get_base64()}"
    finally:
        transport.close()


class SSHTransport(paramiko.Transport):
    """
    Keys are renewed after every 512 MB. No other message may be sent meanwhile,
    and paramiko waits for the end of it. But when the server closes a channel
    just then, the thread that waits is the one that has to renew the keys, and
    after 30 seconds the connection is lost. Here it sends its message afterwards.
    """
    def __init__(self, *args, **kwargs):
        self._held_messages = []
        super().__init__(*args, **kwargs)

    def _send_user_message(self, data):
        if threading.current_thread() is self and self.active and not self.clear_to_send.is_set():
            self._held_messages.append(data)
        else:
            super()._send_user_message(data)

    def _parse_newkeys(self, m):
        super()._parse_newkeys(m)
        held, self._held_messages = self._held_messages, []
        for data in held:
            self._send_message(data)


def _ssh_connect(host: str, username: str, password: str, host_key: Optional[str]):
    """
    Return a connected paramiko SSHClient or raise with a descriptive message.
    The password is only sent to a server that has this host key.
    """
    if not host_key:
        raise OSError(f"The identity of {host} isn't known yet. It is learned when the target is next tested.")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    key = _parse_host_key(host_key)
    name = host if SSH_PORT == 22 else f"[{host}]:{SSH_PORT}"
    client.get_host_keys().add(name, key.get_name(), key)
    try:
        client.connect(host, port=SSH_PORT, username=username, password=password, timeout=15,
                       look_for_keys=False, allow_agent=False, transport_factory=SSHTransport)
    except paramiko.SSHException as e:
        client.close()
        # Also raised, as a plain SSHException, if it no longer has a key of this type
        if isinstance(e, paramiko.BadHostKeyException) or "not found in known_hosts" in str(e):
            raise OSError(
                f"{IDENTITY_CHANGED}. {host} may have been replaced or reinstalled, or another machine "
                "is answering in its place. The password was not sent. If you expected this, approve "
                "the new identity under Settings > Backup Targets.") from e
        raise
    return client


def _sftp_makedirs(sftp, path: str) -> None:
    """Ensure every component of path exists on the SFTP server."""
    parts = [p for p in path.strip("/").split("/") if p]
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        try:
            sftp.mkdir(current)
        except Exception:
            pass  # Already exists


def _sftp_rm_recursive(sftp, path: str) -> None:
    """Recursively remove a directory and its contents via SFTP."""
    import stat as _stat
    try:
        entries = sftp.listdir_attr(path)
    except FileNotFoundError:
        return
    for entry in entries:
        entry_path = f"{path.rstrip('/')}/{entry.filename}"
        if _stat.S_ISDIR(entry.st_mode):
            _sftp_rm_recursive(sftp, entry_path)
        else:
            sftp.remove(entry_path)
    sftp.rmdir(path)


def _validate_ssh_sync(host: str, username: str, password: str, path: str, host_key: Optional[str]) -> Tuple[bool, Optional[str]]:
    """SSH/SFTP write/read/delete test."""
    try:
        import paramiko  # noqa: F401
    except ImportError:
        return False, "paramiko is not installed"

    if not path:
        return False, "No path configured for this SSH target"

    test_filename = f".vcbackup_test_{uuid.uuid4().hex}.tmp"
    test_path = f"{path.rstrip('/')}/{test_filename}"
    test_content = b"vcbackup-write-test"

    client = None
    sftp = None
    try:
        client = _ssh_connect(host, username, password, host_key)
        sftp = client.open_sftp()
        _sftp_makedirs(sftp, path)
        with sftp.file(test_path, 'wb') as f:
            f.write(test_content)
        with sftp.file(test_path, 'rb') as f:
            content = f.read()
        if content != test_content:
            return False, "Test file content mismatch — remote path may be read-only"
        return True, None
    except OSError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)
    finally:
        if sftp:
            try:
                sftp.remove(test_path)
            except Exception:
                pass
            try:
                sftp.close()
            except Exception:
                pass
        if client:
            try:
                client.close()
            except Exception:
                pass


def _get_ssh_disk_usage_sync(host: str, username: str, password: str, path: str,
                             host_key: Optional[str]) -> Tuple[int, int]:
    """Returns (total_bytes, used_bytes) for a remote path via SSH df. Returns (0, 0) on failure."""
    import shlex
    client = None
    try:
        client = _ssh_connect(host, username, password, host_key)
        _, stdout, _ = client.exec_command(f"df -B1 {shlex.quote(path)}")
        output = stdout.read().decode()
        # df -B1: Filesystem  1B-blocks  Used  Available  Use%  Mountpoint
        lines = output.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[-1].split()
            if len(parts) >= 3:
                return int(parts[1]), int(parts[2])
    except Exception:
        pass
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass
    return 0, 0


class StorageService:
    async def validate_target(self, target: BackupTarget) -> Tuple[bool, Optional[str]]:
        """Write, read, and delete a test file at the destination.
        Returns (success, error_message)."""
        if target.type == TargetType.s3:
            return False, "S3 target validation is not yet supported"

        if not target.path:
            return False, "No path configured for this target"

        try:
            password = decrypt_value(target.password) if target.password else ""
        except ValueError as e:
            return False, str(e)

        if target.type == TargetType.smb:
            host = target.host or ""
            username = target.username or ""
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(
                None, lambda: _validate_smb_sync(host, username, password, target.path)
            )

        if target.type == TargetType.ssh:
            host = target.host or ""
            username = target.username or ""
            path = target.path
            loop = asyncio.get_event_loop()
            if not target.host_key:
                # First contact: from now on it has to be this server
                try:
                    target.host_key = await loop.run_in_executor(None, fetch_host_key, host)
                except Exception as e:
                    return False, f"Could not connect to {host}: {e}"
            host_key = target.host_key
            return await loop.run_in_executor(
                None, lambda: _validate_ssh_sync(host, username, password, path, host_key)
            )

        # Local / NFS — local filesystem test
        path = target.path
        test_filename = f".vcbackup_test_{uuid.uuid4().hex}.tmp"
        test_path = os.path.join(path, test_filename)
        test_content = b"vcbackup-write-test"

        try:
            if not os.path.isdir(path):
                return False, f"Path does not exist or is not a directory: {path}"

            with open(test_path, "wb") as f:
                f.write(test_content)

            with open(test_path, "rb") as f:
                if f.read() != test_content:
                    return False, "Test file content mismatch — storage may be read-only or corrupted"

            return True, None

        except PermissionError:
            return False, f"Permission denied writing to {path}"
        except OSError as e:
            return False, str(e)
        finally:
            try:
                if os.path.exists(test_path):
                    os.remove(test_path)
            except OSError:
                pass


    def _target_to_read(self, target: BackupTarget) -> BackupTargetRead:
        total_bytes = target.total_bytes or 0
        used_bytes = target.used_bytes or 0

        try:
            password = decrypt_value(target.password) if target.password else ""
            readable = True
        except ValueError:
            password, readable = "", False  # reported when the target is tested

        # Get live disk usage for active targets
        if target.is_active and target.path and target.type != TargetType.s3 and readable:
            if target.type == TargetType.smb:
                host = target.host or ""
                username = target.username or ""
                total_bytes, used_bytes = _get_smb_disk_usage_sync(host, username, password, target.path)
            elif target.type == TargetType.ssh:
                host = target.host or ""
                username = target.username or ""
                total_bytes, used_bytes = _get_ssh_disk_usage_sync(
                    host, username, password, target.path, target.host_key)
            else:
                try:
                    usage = shutil.disk_usage(target.path)
                    total_bytes = usage.total
                    used_bytes = usage.used
                except OSError:
                    pass  # Fall back to stored zeros if path is unreachable

        utilization = 0.0
        if total_bytes > 0:
            utilization = round((used_bytes / total_bytes) * 100, 2)

        return BackupTargetRead(
            id=target.id,
            name=target.name,
            type=target.type,
            path=target.path,
            host=target.host,
            username=target.username,
            is_active=target.is_active,
            total_bytes=total_bytes,
            used_bytes=used_bytes,
            utilization_percent=utilization,
            validation_error=target.validation_error,
            host_key_type=target.host_key.split(" ")[0] if target.host_key else None,
            host_key_fingerprint=host_key_fingerprint(target.host_key) if target.host_key else None,
            app_backup_at=target.app_backup_at,
            app_backup_error=target.app_backup_error,
            identity_changed=(target.validation_error or "").startswith(IDENTITY_CHANGED),
        )

    async def learn_host_keys(self, db: AsyncSession) -> None:
        """Learn the identity of SSH targets from before it was checked."""
        targets = (await db.execute(select(BackupTarget).where(
            BackupTarget.type == TargetType.ssh, BackupTarget.host_key.is_(None)))).scalars().all()
        for target in targets:
            try:
                target.host_key = await asyncio.get_running_loop().run_in_executor(
                    None, fetch_host_key, target.host or "")
                print(f"Learned the identity of {target.name}: {host_key_fingerprint(target.host_key)}")
            except Exception as e:
                print(f"Could not learn the identity of {target.name}: {e}")
        await db.commit()

    async def check_and_update_all_targets(self, db: AsyncSession) -> List[BackupTargetRead]:
        """
        Validate every non-S3 backup target by writing, reading, and deleting
        a small test file.  Updates is_active and validation_error in the DB.

        Policy:
          - Targets that pass   → is_active=True,  validation_error=None
          - Targets that fail   → is_active=False, validation_error=<reason>
          - Targets with is_active=False AND validation_error=None are assumed
            to have been manually disabled by an admin and are left untouched.
        """
        result = await db.execute(select(BackupTarget))
        targets = result.scalars().all()

        for target in targets:
            if target.type == TargetType.s3:
                continue
            # Skip targets the admin explicitly disabled (no error = manual)
            if not target.is_active and not target.validation_error:
                continue

            success, error = await self.validate_target(target)
            target.is_active = success
            target.validation_error = error if not success else None

        await db.commit()
        return [self._target_to_read(t) for t in targets]

    async def get_target_utilization(self, db: AsyncSession, target_id: int) -> Optional[BackupTargetRead]:
        result = await db.execute(select(BackupTarget).where(BackupTarget.id == target_id))
        target = result.scalar_one_or_none()
        if not target:
            return None
        return self._target_to_read(target)

    async def get_all_targets(self, db: AsyncSession) -> List[BackupTargetRead]:
        result = await db.execute(select(BackupTarget))
        targets = result.scalars().all()
        return [self._target_to_read(t) for t in targets]

storage_service = StorageService()
