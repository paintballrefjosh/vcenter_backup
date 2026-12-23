import asyncio
import json
from datetime import datetime, timezone
from typing import Dict, Optional
from fastapi import WebSocket


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}

    async def connect(self, websocket: WebSocket, client_id: str):
        await websocket.accept()
        self.active_connections[client_id] = websocket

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
        for client_id, ws in self.active_connections.items():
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
admin_manager = ConnectionManager()
