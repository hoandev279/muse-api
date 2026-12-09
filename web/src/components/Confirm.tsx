import { Button, Group, Modal, Text } from "@mantine/core";
import { useCallback, useRef, useState } from "react";
import type { ReactNode } from "react";

interface Ask {
  title?: string;
  message: ReactNode;
  confirmLabel?: string;
  color?: string;
}

// const [confirmElement, ask] = useConfirm(); ... if (await ask({message: "Xoá?"})) {...}
export function useConfirm(): [ReactNode, (options: Ask) => Promise<boolean>] {
  const [current, setCurrent] = useState<Ask | null>(null);
  const resolver = useRef<((value: boolean) => void) | null>(null);

  const ask = useCallback((options: Ask) => {
    setCurrent(options);
    return new Promise<boolean>((resolve) => {
      resolver.current = resolve;
    });
  }, []);

  const close = (value: boolean) => {
    resolver.current?.(value);
    resolver.current = null;
    setCurrent(null);
  };

  const element = (
    <Modal opened={current !== null} onClose={() => close(false)} title={current?.title ?? "Xác nhận"} centered>
      {typeof current?.message === "string" ? <Text size="sm">{current.message}</Text> : current?.message}
      <Group justify="flex-end" mt="lg">
        <Button variant="default" onClick={() => close(false)}>
          Huỷ
        </Button>
        <Button color={current?.color ?? "red"} onClick={() => close(true)} data-autofocus>
          {current?.confirmLabel ?? "Đồng ý"}
        </Button>
      </Group>
    </Modal>
  );
  return [element, ask];
}
