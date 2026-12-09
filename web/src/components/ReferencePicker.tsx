import { Badge, Button, Card, FileButton, Group, Modal, SegmentedControl, Select, SimpleGrid, Stack, Text, Tooltip } from "@mantine/core";
import { IconArrowLeft, IconArrowRight, IconCrop, IconPhotoPlus, IconPhotoSearch, IconUpload, IconX } from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";

import { api } from "../api";
import { notify, notifyError } from "../notify";
import { useAssetProjects, useMeta, useProjectAssets } from "../queries";
import type { ProjectAsset, ReferenceItem } from "../types";
import { ReferenceEditor } from "./ReferenceEditor";

interface Props {
  items: ReferenceItem[];
  onItems: (items: ReferenceItem[]) => void;
  defaultProjectId: string | null;
  mode: ReferenceMode;
  onMode: (mode: ReferenceMode) => void;
  // Các dòng prompt hiện có (ghép theo dòng: dòng i đi với ảnh i).
  prompts: string[];
  // Tỉ lệ video đang chọn: khung cắt mặc định khi sửa ảnh.
  jobRatio: string;
}

function AssetDialog({
  opened,
  onClose,
  items,
  onAdd,
  defaultProjectId,
}: {
  opened: boolean;
  onClose: () => void;
  items: ReferenceItem[];
  onAdd: (assets: ProjectAsset[]) => void;
  defaultProjectId: string | null;
}) {
  const projects = useAssetProjects();
  const list = projects.data ?? [];
  const [projectId, setProjectId] = useState<string | null>(null);
  const current = projectId ?? (list.some((p) => p.id === defaultProjectId) ? defaultProjectId : list[0]?.id ?? null);
  const assets = useProjectAssets(opened ? current : null);
  const [picked, setPicked] = useState<Map<string, ProjectAsset>>(new Map());
  const taken = new Set(items.map((item) => item.token));

  const toggle = (asset: ProjectAsset) =>
    setPicked((previous) => {
      const next = new Map(previous);
      if (next.has(asset.token)) next.delete(asset.token);
      else next.set(asset.token, asset);
      return next;
    });

  const close = () => {
    setPicked(new Map());
    setProjectId(null);
    onClose();
  };

  return (
    <Modal opened={opened} onClose={close} title="Chọn ảnh từ Assets" size="xl" centered>
      {!list.length ? (
        <Text c="dimmed">Chưa có project nào trong tab Assets</Text>
      ) : (
        <Stack>
          <Select
            label="Project"
            data={list.map((project) => ({ value: project.id, label: `${project.name} (${project.asset_count} ảnh)` }))}
            value={current}
            onChange={setProjectId}
            allowDeselect={false}
            searchable
          />
          {assets.data && !assets.data.length && <Text c="dimmed">Project này chưa có ảnh</Text>}
          <SimpleGrid cols={{ base: 3, sm: 4, md: 5 }} spacing="xs" mah="55vh" style={{ overflowY: "auto" }}>
            {(assets.data ?? []).map((asset) => {
              const isTaken = taken.has(asset.token);
              return (
                <Tooltip key={asset.token} label={asset.name}>
                  <div
                    className={`asset-tile${picked.has(asset.token) ? " picked" : ""}${isTaken ? " taken" : ""}`}
                    onClick={() => !isTaken && toggle(asset)}
                  >
                    <img src={asset.thumb_url} alt="" loading="lazy" />
                    <Text size="xs" fw={600} c="green.8" px={6} py={4} truncate>
                      {isTaken ? "Đã thêm" : asset.mention}
                    </Text>
                  </div>
                </Tooltip>
              );
            })}
          </SimpleGrid>
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Hủy
            </Button>
            <Button
              leftSection={<IconPhotoPlus size={16} />}
              disabled={!picked.size}
              onClick={() => {
                onAdd([...picked.values()]);
                close();
              }}
            >
              Thêm {picked.size} ảnh
            </Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}

export type ReferenceMode = "shared" | "paired";

// Ảnh dán từ clipboard thường tên "image.png": đặt tên riêng cho dễ nhận trong khay.
function pastedName(file: File, position: number): string {
  const extension = file.type === "image/jpeg" ? "jpg" : file.type === "image/webp" ? "webp" : "png";
  const stamp = new Date().toISOString().slice(11, 19).replace(/:/g, "");
  return `dan-anh-${stamp}${position ? `-${position + 1}` : ""}.${extension}`;
}

const PASTE_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);

export function ReferencePicker({ items, onItems, defaultProjectId, mode, onMode, prompts, jobRatio }: Props) {
  const meta = useMeta();
  const [dialog, setDialog] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [editing, setEditing] = useState<ReferenceItem | null>(null);
  const paired = mode === "paired";
  const sharedMax = meta.data?.limits.max_reference_files ?? 8;
  const max = paired ? meta.data?.limits.max_paired_references ?? 200 : sharedMax;
  const maxBytes = meta.data?.limits.max_reference_bytes ?? 10 * 1024 * 1024;

  const addAssets = (assets: ProjectAsset[]) => {
    const room = Math.max(0, max - items.length);
    const fresh = assets.filter((asset) => !items.some((item) => item.token === asset.token));
    const added = fresh.slice(0, room).map<ReferenceItem>((asset) => ({
      source: "asset",
      token: asset.token,
      name: asset.name,
      url: asset.thumb_url,
      label: asset.mention,
    }));
    onItems([...items, ...added]);
    if (fresh.length > room) notify(`Chỉ nhận tối đa ${max} ảnh tham chiếu`, "warning");
    if (added.length) notify(`Đã thêm ${added.length} ảnh từ Assets`, "positive");
  };

  const upload = async (files: File[], fromClipboard = false) => {
    if (!files.length) return;
    const room = Math.max(0, max - items.length);
    if (!room) {
      notify(`Khay đã đủ ${max} ảnh`, "warning");
      return;
    }
    const tooBig = files.filter((file) => file.size > maxBytes);
    if (tooBig.length) notify(`Ảnh bị từ chối: tối đa ${max} ảnh, mỗi ảnh không quá 10 MB`, "negative");
    const accepted = files.filter((file) => file.size <= maxBytes);
    if (!accepted.length) return;
    const form = new FormData();
    accepted.slice(0, room).forEach((file) => form.append("files", file, file.name));
    form.append("existing", String(items.length));
    form.append("mode", mode);
    setUploading(true);
    try {
      const result = await api.post<{ assets: { token: string; name: string; url: string }[]; errors: string[] }>(
        "/ui-api/references",
        form,
      );
      result.errors.forEach((error) => notify(`Không nhận ảnh: ${error}`, "negative"));
      if (result.assets.length) {
        onItems([
          ...items,
          ...result.assets.map<ReferenceItem>((asset) => ({ source: "upload", token: asset.token, name: asset.name, url: asset.url, label: asset.name })),
        ]);
        notify(`Đã thêm ${result.assets.length} ảnh tham chiếu${fromClipboard ? " (dán từ clipboard)" : ""}`, "positive");
      }
    } catch (error) {
      notifyError(error);
    } finally {
      setUploading(false);
    }
  };

  // Ctrl+V ảnh ở bất kỳ đâu trên trang Tạo. Đang gõ trong ô chữ mà clipboard có cả chữ thì để dán chữ.
  const uploadRef = useRef(upload);
  uploadRef.current = upload;
  useEffect(() => {
    const onPaste = (event: ClipboardEvent) => {
      const data = event.clipboardData;
      const files = [...(data?.files ?? [])].filter((file) => PASTE_TYPES.has(file.type));
      if (!files.length) return;
      const target = event.target as HTMLElement | null;
      const typing = Boolean(target && (target.tagName === "TEXTAREA" || target.tagName === "INPUT" || target.isContentEditable));
      if (typing && data?.getData("text/plain")) return;
      event.preventDefault();
      const named = files.map((file, position) => new File([file], pastedName(file, position), { type: file.type }));
      void uploadRef.current(named, true);
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, []);

  const remove = (item: ReferenceItem) => {
    onItems(items.filter((other) => other.token !== item.token));
    // Ảnh tải lên tạm: server tự giữ lại nếu job đã gửi còn dùng nó.
    if (item.source === "upload") api.del(`/ui-api/references/${item.token}`).catch(() => undefined);
  };

  const move = (position: number, delta: number) => {
    const target = position + delta;
    if (target < 0 || target >= items.length) return;
    const next = [...items];
    [next[position], next[target]] = [next[target], next[position]];
    onItems(next);
  };

  const replaceEdited = (old: ReferenceItem, fresh: ReferenceItem) => {
    onItems(items.map((item) => (item.token === old.token ? fresh : item)));
    if (old.source === "upload") api.del(`/ui-api/references/${old.token}`).catch(() => undefined);
    setEditing(null);
    notify("Đã thay bằng ảnh đã sửa", "positive");
  };

  const mismatch = paired && items.length > 0 && items.length !== prompts.length;
  const tooManyShared = !paired && items.length > sharedMax;

  return (
    <Card withBorder>
      <Group justify="space-between" mb={4} wrap="nowrap">
        <Text size="sm" fw={500}>
          Ảnh tham chiếu
        </Text>
        <Group gap={6} wrap="nowrap">
          <SegmentedControl
            size="xs"
            value={mode}
            onChange={(value) => onMode(value as ReferenceMode)}
            data={[
              { value: "shared", label: "Dùng chung" },
              { value: "paired", label: "Ghép theo dòng" },
            ]}
          />
          <Badge variant="light" color={mismatch || tooManyShared ? "orange" : undefined}>
            {items.length}/{paired ? prompts.length || "?" : max}
          </Badge>
        </Group>
      </Group>
      <Text size="xs" c="dimmed" mb="xs">
        {paired
          ? "Dòng prompt thứ i đi với ảnh thứ i (số ảnh phải bằng số dòng). "
          : `Mọi prompt dùng cả khay (tối đa ${sharedMax} ảnh). `}
        JPG, PNG hoặc WebP: tải lên, chọn từ Assets hoặc dán (Ctrl+V). Không dùng ảnh người thật nếu chưa có quyền.
      </Text>
      {mismatch && (
        <Text size="xs" c="orange.8" mb="xs">
          Đang có {prompts.length} dòng prompt nhưng {items.length} ảnh — thêm/bớt cho bằng nhau.
        </Text>
      )}
      {tooManyShared && (
        <Text size="xs" c="orange.8" mb="xs">
          Dùng chung chỉ nhận {sharedMax} ảnh mỗi job — bỏ bớt hoặc chuyển sang Ghép theo dòng.
        </Text>
      )}
      {!items.length ? (
        <Text size="sm" c="dimmed" mb="xs">
          Chưa chọn ảnh
        </Text>
      ) : (
        <SimpleGrid cols={4} spacing={6} mb="xs" mah={paired ? 420 : undefined} style={paired ? { overflowY: "auto" } : undefined}>
          {items.map((item, position) => (
            <div key={item.token} className="asset-tile">
              {paired && (
                <Tooltip label={prompts[position] ?? "Chưa có dòng prompt tương ứng"} multiline maw={320}>
                  <Badge className="tile-line" size="xs" color={prompts[position] ? "blue" : "orange"}>
                    Dòng {position + 1}
                  </Badge>
                </Tooltip>
              )}
              <img src={item.url} alt="" title={`${item.name} — bấm để sửa`} onClick={() => setEditing(item)} />
              <Group justify="space-between" wrap="nowrap" gap={2} px={4} py={2}>
                <Text size="xs" fw={item.source === "asset" ? 700 : 400} c={item.source === "asset" ? "green.8" : undefined} truncate title={item.name}>
                  {item.label}
                </Text>
                <Group gap={2} wrap="nowrap">
                  {paired && position > 0 && (
                    <Tooltip label="Lên trước">
                      <IconArrowLeft size={14} style={{ cursor: "pointer", flexShrink: 0 }} onClick={() => move(position, -1)} />
                    </Tooltip>
                  )}
                  {paired && position < items.length - 1 && (
                    <Tooltip label="Xuống sau">
                      <IconArrowRight size={14} style={{ cursor: "pointer", flexShrink: 0 }} onClick={() => move(position, 1)} />
                    </Tooltip>
                  )}
                  <Tooltip label="Sửa ảnh (cắt, xoay, lật)">
                    <IconCrop size={14} style={{ cursor: "pointer", flexShrink: 0 }} onClick={() => setEditing(item)} />
                  </Tooltip>
                  <Tooltip label="Bỏ">
                    <IconX size={14} style={{ cursor: "pointer", flexShrink: 0 }} onClick={() => remove(item)} />
                  </Tooltip>
                </Group>
              </Group>
            </div>
          ))}
        </SimpleGrid>
      )}
      <Group gap="xs">
        <Button variant="outline" size="xs" leftSection={<IconPhotoSearch size={16} />} onClick={() => setDialog(true)} disabled={items.length >= max}>
          Chọn từ Assets
        </Button>
        <FileButton onChange={(files) => void upload(files)} accept=".jpg,.jpeg,.png,.webp" multiple>
          {(props) => (
            <Button {...props} variant="outline" size="xs" leftSection={<IconUpload size={16} />} loading={uploading} disabled={items.length >= max}>
              Chọn ảnh tham chiếu
            </Button>
          )}
        </FileButton>
      </Group>
      <AssetDialog opened={dialog} onClose={() => setDialog(false)} items={items} onAdd={addAssets} defaultProjectId={defaultProjectId} />
      <ReferenceEditor
        item={editing}
        jobRatio={jobRatio}
        others={Math.max(0, items.length - 1)}
        mode={mode}
        onClose={() => setEditing(null)}
        onSaved={replaceEdited}
      />
    </Card>
  );
}
