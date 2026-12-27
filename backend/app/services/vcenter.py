import socket
import ssl
import time
import asyncio
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from app.models.vcenter import VCenterServer
from app.schemas.vcenter import VCenterStatus, VMInfo
from app.services.storage import decrypt_value

try:
    from pyVim.connect import SmartConnect, Disconnect
    from pyVmomi import vim
    PYVMOMI_AVAILABLE = True
except ImportError:
    PYVMOMI_AVAILABLE = False


# Name of the VMs that services/restore_test.py makes and deletes again
TEST_VM_PREFIX = "vcbackup-restore-test-"


def ssl_context(verify: bool, ca_certificate: Optional[str] = None) -> ssl.SSLContext:
    """
    For every connection to a vCenter. With `verify`, its certificate must be
    signed by a well-known CA or by `ca_certificate` (PEM). Raises ValueError if
    that can't be read.
    """
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    elif ca_certificate and ca_certificate.strip():
        try:
            context.load_verify_locations(cadata=ca_certificate)
        except (ssl.SSLError, ValueError):
            raise ValueError(
                "The CA certificate can't be read. Paste it as text, including the "
                "BEGIN CERTIFICATE and END CERTIFICATE lines.")
    return context


def check_certificate(host: str, port: int, ca_certificate: Optional[str]) -> None:
    """
    Raises ValueError if the certificate a vCenter presents fails the check. A
    server that can't be reached passes: that says nothing about its certificate.
    """
    context = ssl_context(True, ca_certificate)
    try:
        with socket.create_connection((host, port), timeout=10) as sock:
            with context.wrap_socket(sock, server_hostname=host):
                pass
    except ssl.SSLCertVerificationError as e:
        raise ValueError(f"The certificate of {host} was not accepted: {e.verify_message}")
    except OSError:
        pass


class VCenterService:
    def __init__(self):
        self._connections: Dict[int, Any] = {}

    async def connect(self, server: VCenterServer) -> Optional[Any]:
        if not PYVMOMI_AVAILABLE:
            return None
        try:
            password = decrypt_value(server.password)
            context = ssl_context(server.ssl_verify, server.ca_certificate)
            loop = asyncio.get_event_loop()
            si = await loop.run_in_executor(
                None,
                lambda: SmartConnect(
                    host=server.host,
                    user=server.username,
                    pwd=password,
                    port=server.port,
                    sslContext=context,
                )
            )
            self._connections[server.id] = si
            return si
        except Exception as e:
            print(f"Failed to connect to vCenter {server.host}: {e}")
            return None

    def forget(self, server_id: int) -> None:
        """
        Stop using a cached connection because the server's settings changed. It
        isn't logged out: a running job may still be using it.
        """
        self._connections.pop(server_id, None)

    async def disconnect(self, server_id: int):
        if not PYVMOMI_AVAILABLE:
            return
        si = self._connections.pop(server_id, None)
        if si:
            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, lambda: Disconnect(si))
            except Exception:
                pass

    async def _live_connection(self, server: VCenterServer) -> Optional[Any]:
        """The cached connection if vCenter still answers on it, else a new one."""
        si = self._connections.get(server.id)
        if si:
            try:
                loop = asyncio.get_running_loop()
                await asyncio.wait_for(loop.run_in_executor(None, si.CurrentTime), 15)
                return si
            except Exception:
                # Expired session or vCenter is down; a running job may have
                # replaced the connection in the meantime, so only drop this one
                if self._connections.get(server.id) is si:
                    del self._connections[server.id]
        return await self.connect(server)

    async def get_vms(self, server: VCenterServer) -> List[VMInfo]:
        if not PYVMOMI_AVAILABLE:
            return []
        si = await self._live_connection(server)
        if not si:
            return []
        try:
            loop = asyncio.get_event_loop()
            vms = await loop.run_in_executor(None, lambda: self._collect_vms(si, server))
            return vms
        except Exception as e:
            print(f"Error fetching VMs from {server.host}: {e}")
            return []

    def _collect_vms(self, si: Any, server: VCenterServer) -> List[VMInfo]:
        content = si.RetrieveContent()
        container = content.viewManager.CreateContainerView(
            content.rootFolder, [vim.VirtualMachine], True
        )
        vms = []
        for vm in container.view:
            try:
                summary = vm.summary
                config = summary.config
                runtime = summary.runtime
                if (config.name or "").startswith(TEST_VM_PREFIX):
                    continue
                vms.append(VMInfo(
                    vm_id=config.uuid or str(vm._moId),
                    name=config.name,
                    power_state=str(runtime.powerState),
                    memory_mb=config.memorySizeMB or 0,
                    cpu_count=config.numCpu or 0,
                    vcenter_id=server.id,
                    vcenter_name=server.name,
                    is_template=bool(config.template),
                ))
            except Exception:
                continue
        container.Destroy()
        return vms

    async def get_connection_status(self, server: VCenterServer) -> VCenterStatus:
        if not PYVMOMI_AVAILABLE:
            return VCenterStatus(
                id=server.id,
                name=server.name,
                host=server.host,
                status="disconnected",
                latency_ms=None,
                last_connected=server.last_connected,
            )
        start = time.monotonic()
        si = await self._live_connection(server)
        if si:
            latency_ms = (time.monotonic() - start) * 1000
            return VCenterStatus(
                id=server.id,
                name=server.name,
                host=server.host,
                status="connected",
                latency_ms=round(latency_ms, 2),
                last_connected=datetime.now(timezone.utc),
            )
        return VCenterStatus(
            id=server.id,
            name=server.name,
            host=server.host,
            status="disconnected",
            latency_ms=None,
            last_connected=server.last_connected,
        )

    async def get_all_connections(self, db: AsyncSession) -> List[VCenterStatus]:
        result = await db.execute(select(VCenterServer).where(VCenterServer.is_active == True))
        servers = result.scalars().all()
        statuses = [await self.get_connection_status(server) for server in servers]
        # Every open dashboard does this at the same time. In a transaction that
        # has already read the row, MariaDB refuses to update it when another
        # changed it since, so do it in a new one.
        await db.commit()
        for status in statuses:
            if status.status == "connected":
                await db.execute(
                    update(VCenterServer).where(VCenterServer.id == status.id)
                    .values(last_connected=status.last_connected)
                    .execution_options(synchronize_session=False))
                await db.commit()
        return statuses


vcenter_service = VCenterService()
