import { useState, useEffect, useRef, useCallback } from 'react';
import api from '../services/api';
import { WsMessage } from '../types';

const CLOSE_UNAUTHORIZED = 4401;

type WsStatus = 'connecting' | 'connected' | 'disconnected' | 'error';

interface UseWebSocketReturn<T> {
  data: T | null;
  status: WsStatus;
  send: (message: object) => void;
}

export function useWebSocket<T = unknown>(endpoint: string): UseWebSocketReturn<T> {
  const [data, setData] = useState<T | null>(null);
  const [status, setStatus] = useState<WsStatus>('disconnected');
  const wsRef = useRef<WebSocket | null>(null);
  const retryCountRef = useRef(0);
  const retryTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const isMountedRef = useRef(true);

  const connect = useCallback(() => {
    if (!isMountedRef.current) return;

    setStatus('connecting');

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${protocol}//${window.location.host}${endpoint}`;
    const ws = new WebSocket(url);
    wsRef.current = ws;

    ws.onopen = () => {
      if (!isMountedRef.current) return;
      ws.send(JSON.stringify({ type: 'auth', token: localStorage.getItem('access_token') }));
    };

    ws.onmessage = (event) => {
      if (!isMountedRef.current) return;
      try {
        const message: WsMessage<T> = JSON.parse(event.data);
        // The server only sends anything once it has accepted the token
        setStatus('connected');
        retryCountRef.current = 0;
        if (message.type === 'ping') {
          ws.send(JSON.stringify({ type: 'pong' }));
          return;
        }
        if (message.data !== undefined) {
          setData(message.data);
        }
      } catch (e) {
        console.error('WebSocket parse error:', e);
      }
    };

    ws.onerror = () => {
      if (!isMountedRef.current) return;
      setStatus('error');
    };

    ws.onclose = async (event) => {
      if (!isMountedRef.current) return;
      setStatus('disconnected');
      wsRef.current = null;

      if (event.code === CLOSE_UNAUTHORIZED) {
        // Any API call renews an expired token, or sends the user to the login page
        await api.get('/auth/me').catch(() => {});
        if (!isMountedRef.current) return;
      }

      // Exponential backoff: 1s, 2s, 4s, 8s, 16s, max 30s
      const delay = Math.min(1000 * Math.pow(2, retryCountRef.current), 30000);
      retryCountRef.current += 1;

      retryTimeoutRef.current = setTimeout(() => {
        if (isMountedRef.current) {
          connect();
        }
      }, delay);
    };
  }, [endpoint]);

  const send = useCallback((message: object) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(message));
    }
  }, []);

  useEffect(() => {
    isMountedRef.current = true;
    connect();

    return () => {
      isMountedRef.current = false;
      if (retryTimeoutRef.current) {
        clearTimeout(retryTimeoutRef.current);
      }
      if (wsRef.current) {
        wsRef.current.onclose = null;
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [connect]);

  return { data, status, send };
}
