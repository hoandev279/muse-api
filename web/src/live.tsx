// Một WebSocket cho cả trang: server báo "chủ đề nào vừa đổi" + log mới.
// Trang chỉ xin lại dữ liệu đang hiện (TanStack Query bỏ qua truy vấn của tab ẩn
// tới khi tab đó mở lại), nên tab ẩn không tốn gì.

import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useRef, useState, useSyncExternalStore } from "react";
import type { ReactNode } from "react";

export const TOPIC_QUERIES: Record<string, QueryKey[]> = {
  jobs: [["jobs"], ["job-stats"]],
  runtime: [["runtime"]],
  accounts: [["accounts"], ["runtime"]],
  imports: [["import-status"], ["accounts"]],
  proxies: [["proxies"]],
  workers: [["workers"], ["runtime"]],
  assets: [["asset-projects"], ["assets"]],
  settings: [["settings"], ["runtime"], ["meta"]],
};

export interface LogLine {
  seq: number;
  line: string;
}

const MAX_LINES = 800;

class LogStore {
  private lines: LogLine[] = [];
  private lastSeq = 0;
  private listeners = new Set<() => void>();

  add(entries: LogLine[]): void {
    const fresh = entries.filter((entry) => entry.seq > this.lastSeq);
    if (!fresh.length) return;
    this.lastSeq = fresh[fresh.length - 1].seq;
    this.lines = [...this.lines, ...fresh].slice(-MAX_LINES);
    this.listeners.forEach((listener) => listener());
  }

  clear(): void {
    this.lines = [];
    this.listeners.forEach((listener) => listener());
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  snapshot = (): LogLine[] => this.lines;
}

export const logStore = new LogStore();

export function useLogs(): LogLine[] {
  return useSyncExternalStore(logStore.subscribe, logStore.snapshot);
}

type Status = "connecting" | "open" | "closed";
const LiveContext = createContext<Status>("connecting");

export function useLiveStatus(): Status {
  return useContext(LiveContext);
}

export function LiveProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const [status, setStatus] = useState<Status>("connecting");
  const retry = useRef(0);

  useEffect(() => {
    let socket: WebSocket | null = null;
    let timer: number | undefined;
    let stopped = false;
    let pinger: number | undefined;

    const connect = () => {
      const scheme = window.location.protocol === "https:" ? "wss" : "ws";
      socket = new WebSocket(`${scheme}://${window.location.host}/ui-api/live`);
      setStatus("connecting");
      socket.onopen = () => {
        retry.current = 0;
        setStatus("open");
        // Vừa nối lại: dữ liệu có thể đã đổi trong lúc mất kết nối.
        client.invalidateQueries();
        pinger = window.setInterval(() => socket?.readyState === 1 && socket.send("ping"), 25000);
      };
      socket.onmessage = (event) => {
        let message: { type?: string; topics?: string[]; logs?: LogLine[] };
        try {
          message = JSON.parse(String(event.data));
        } catch {
          return;
        }
        if (message.logs?.length) logStore.add(message.logs);
        for (const topic of message.topics ?? []) {
          for (const key of TOPIC_QUERIES[topic] ?? []) client.invalidateQueries({ queryKey: key });
        }
      };
      socket.onclose = () => {
        window.clearInterval(pinger);
        if (stopped) return;
        setStatus("closed");
        const delay = Math.min(10000, 500 * 2 ** retry.current++);
        timer = window.setTimeout(connect, delay);
      };
    };

    connect();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      window.clearInterval(pinger);
      socket?.close();
    };
  }, [client]);

  return <LiveContext.Provider value={status}>{children}</LiveContext.Provider>;
}
