import { Button, Group, Image, Modal, ScrollArea, Stack, Text } from "@mantine/core";
import { IconDownload } from "@tabler/icons-react";
import { useEffect, useState } from "react";

export interface PreviewTarget {
  title: string;
  video?: string;
  images?: string[];
}

export function PreviewModal({ target, onClose }: { target: PreviewTarget | null; onClose: () => void }) {
  const [selected, setSelected] = useState(0);
  useEffect(() => setSelected(0), [target]);
  const images = target?.images ?? [];
  const current = images[selected];

  return (
    <Modal opened={target !== null} onClose={onClose} title={target?.title} size="80rem" centered>
      {target?.video && (
        <video src={target.video} controls autoPlay style={{ width: "100%", maxHeight: "75vh", background: "black" }} />
      )}
      {!target?.video && images.length > 0 && (
        <Group align="flex-start" wrap="nowrap" gap="md">
          {images.length > 1 && (
            <ScrollArea h="72vh" w={150}>
              <Stack gap="xs">
                {images.map((url, index) => (
                  <Image
                    key={url}
                    src={url}
                    w={136}
                    fit="contain"
                    radius="sm"
                    style={{ cursor: "pointer", outline: index === selected ? "2px solid var(--mantine-primary-color-6)" : "none" }}
                    onClick={() => setSelected(index)}
                  />
                ))}
              </Stack>
            </ScrollArea>
          )}
          <Stack style={{ flex: 1, minWidth: 0 }} gap="xs">
            <Image src={current} fit="contain" mah="72vh" radius="sm" />
            <Group justify="space-between">
              <Text size="sm" c="dimmed">
                Ảnh {selected + 1}/{images.length} · bản gốc
              </Text>
              <Button
                component="a"
                href={current}
                download={current?.split("/").pop()}
                variant="outline"
                leftSection={<IconDownload size={16} />}
              >
                Tải ảnh gốc
              </Button>
            </Group>
          </Stack>
        </Group>
      )}
    </Modal>
  );
}
