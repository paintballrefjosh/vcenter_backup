import asyncio
import json
from datetime import datetime, timezone
from typing import Dict, Optional
from fastapi import WebSocket
from app.database import AsyncSessionLocal
from app.services.auth import user_from_token

AUTH_TIMEOUT = 10
CLOSE_UNAUTHORIZED = 4401


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}

    async def connect(self, websocket: WebSocket, client_id: str) -> Optional[str]:
        """
        Accept a connection and wait for its first message, which must be
        {"type": "auth", "token": "<access token>"}. The token isn't taken from
        the URL because URLs end up in logs.

        Returns the token, or None if the connection was refused and closed.
        """
        await websocket.accept()
        try:
            msg = json.loads(await asyncio.wait_for(websocket.receive_text(), AUTH_TIMEOUT))
            token = msg["token"] if msg.get("type") == "auth" else None
        except Exception:
            token = None
        if not isinstance(token, str) or not await self._valid(token):
            await self.refuse(websocket, client_id)
            return None
        self.active_connections[client_id] = websocket
        return token

    @staticmethod
    async def _valid(token: str) -> bool:
        async with AsyncSessionLocal() as db:
            return await user_from_token(db, token, "access") is not None

    async def still_allowed(self, websocket: WebSocket, client_id: str, token: str) -> bool:
        """
        Check again on an open connection. Closes it once the token has expired
        or been revoked; the page then reconnects with a fresh one.
        """
        if await self._valid(token):
            return True
        await self.refuse(websocket, client_id)
        return False

    async def refuse(self, websocket: WebSocket, client_id: str) -> None:
        self.disconnect(client_id)
        try:
            await websocket.close(code=CLOSE_UNAUTHORIZED)
        except Exception:
            pass

    def disconnect(self, client_id: str):
        self.active_connections.pop(client_id, None)

    def _build_message(self, message_type: str, data: dict) -> str:
        return json.dumps({
            "type": message_type,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    async def broadcast(self, message_type: str, data: dict):
        if not self.active_connections:
            return
        message = self._build_message(message_type, data)
        disconnected = []
        for client_id, ws in list(self.active_connections.items()):
            try:
                await ws.send_text(message)
            except Exception:
                disconnected.append(client_id)
        for client_id in disconnected:
            self.disconnect(client_id)

    async def send_to_client(self, client_id: str, message_type: str, data: dict):
        ws = self.active_connections.get(client_id)
        if ws:
            message = self._build_message(message_type, data)
            try:
                await ws.send_text(message)
            except Exception:
                self.disconnect(client_id)

    async def send_ping(self, client_id: str):
        ws = self.active_connections.get(client_id)
        if ws:
            try:
                await ws.send_text(json.dumps({"type": "ping", "timestamp": datetime.now(timezone.utc).isoformat()}))
            except Exception:
                self.disconnect(client_id)


dashboard_manager = ConnectionManager()
backup_manager = ConnectionManager()
