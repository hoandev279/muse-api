import { Text } from "@mantine/core";
import { useEffect, useRef } from "react";
import { useLogs } from "../live";

export function LogView({ height = 180 }: { height?: number }) {
  const logs = useLogs();
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true);

  useEffect(() => {
    const element = box.current;
    if (element && stick.current) element.scrollTop = element.scrollHeight;
  }, [logs]);

  return (
    <div>
      <Text size="sm" fw={500} mb={4}>
        Nhật ký chạy
      </Text>
      <div
        ref={box}
        className="log-view"
        style={{ height }}
        onScroll={(event) => {
          const element = event.currentTarget;
          // Người dùng cuộn lên đọc: đừng kéo về cuối mỗi khi có dòng mới.
          stick.current = element.scrollHeight - element.scrollTop - element.clientHeight < 30;
        }}
      >
        {logs.length ? logs.map((entry) => <div key={entry.seq}>{entry.line}</div>) : "Chưa có log"}
      </div>
    </div>
  );
}
