// Trạng thái form sống qua việc đổi tab và F5 (sessionStorage: riêng từng tab trình duyệt).

import { useCallback, useState } from "react";

function read<T>(key: string, initial: T): T {
  try {
    const raw = window.sessionStorage.getItem(key);
    return raw === null ? initial : (JSON.parse(raw) as T);
  } catch {
    return initial;
  }
}

export function usePersistentState<T>(key: string, initial: T): [T, (value: T | ((previous: T) => T)) => void] {
  const [value, setValue] = useState<T>(() => read(key, initial));
  const update = useCallback(
    (next: T | ((previous: T) => T)) => {
      setValue((previous) => {
        const resolved = typeof next === "function" ? (next as (p: T) => T)(previous) : next;
        try {
          window.sessionStorage.setItem(key, JSON.stringify(resolved));
        } catch {
          // Bộ nhớ trình duyệt đầy hoặc bị chặn: vẫn chạy, chỉ không nhớ qua F5.
        }
        return resolved;
      });
    },
    [key],
  );
  return [value, update];
}
