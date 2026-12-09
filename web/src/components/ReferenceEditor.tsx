// Sửa ảnh tham chiếu trước khi gửi Muse: cắt đúng tỉ lệ video, xoay, lật.
// Muse lấy ảnh tham chiếu làm KHUNG ĐẦU của video (đo thật 19/10) nên ảnh lệch tỉ lệ sẽ bị cắt/viền.

import { ActionIcon, Button, Group, Loader, Modal, SegmentedControl, Slider, Stack, Text, Tooltip } from "@mantine/core";
import { IconFlipHorizontal, IconFlipVertical, IconRefresh, IconRotate2, IconRotateClockwise2 } from "@tabler/icons-react";
import { useEffect, useState } from "react";
import Cropper, { type Area } from "react-easy-crop";

import { api } from "../api";
import { notifyError } from "../notify";
import type { ReferenceItem } from "../types";

// Ảnh ra không quá cạnh này (Muse nhận ≤10 MB mỗi ảnh).
const MAX_SIDE = 4096;
const RATIOS = ["9:16", "16:9", "1:1", "4:3", "3:4"];

interface Transform {
  rotation: number; // 0 / 90 / 180 / 270
  flipH: boolean;
  flipV: boolean;
}

const NO_TRANSFORM: Transform = { rotation: 0, flipH: false, flipV: false };

function ratioValue(ratio: string): number | null {
  const [w, h] = ratio.split(":").map(Number);
  return w > 0 && h > 0 ? w / h : null;
}

// Ảnh trong Assets: khay giữ ảnh thu nhỏ, sửa thì lấy bản gốc.
export function originalUrl(item: ReferenceItem): string {
  return item.source === "asset" ? `/asset-preview/${encodeURIComponent(item.token)}` : item.url;
}

function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error("Không đọc được ảnh"));
    image.src = src;
  });
}

function toBlob(canvas: HTMLCanvasElement, type: string): Promise<Blob> {
  return new Promise((resolve, reject) =>
    canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("Không xuất được ảnh"))), type, 0.92),
  );
}

// Vẽ ảnh đã xoay/lật ra canvas mới (bộ cắt làm việc trên ảnh này).
function transformed(image: HTMLImageElement, transform: Transform): HTMLCanvasElement {
  const quarter = transform.rotation % 180 !== 0;
  const canvas = document.createElement("canvas");
  canvas.width = quarter ? image.naturalHeight : image.naturalWidth;
  canvas.height = quarter ? image.naturalWidth : image.naturalHeight;
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Trình duyệt không vẽ được ảnh");
  context.translate(canvas.width / 2, canvas.height / 2);
  context.rotate((transform.rotation * Math.PI) / 180);
  context.scale(transform.flipH ? -1 : 1, transform.flipV ? -1 : 1);
  context.drawImage(image, -image.naturalWidth / 2, -image.naturalHeight / 2);
  return canvas;
}

function cropped(source: HTMLCanvasElement, area: Area): HTMLCanvasElement {
  const scale = Math.min(1, MAX_SIDE / Math.max(area.width, area.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(area.width * scale));
  canvas.height = Math.max(1, Math.round(area.height * scale));
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Trình duyệt không vẽ được ảnh");
  context.imageSmoothingQuality = "high";
  context.drawImage(source, area.x, area.y, area.width, area.height, 0, 0, canvas.width, canvas.height);
  return canvas;
}

interface Props {
  item: ReferenceItem | null;
  jobRatio: string;
  // Số ảnh còn lại trong khay (không tính ảnh đang sửa) + chế độ khay: để server tính chỗ trống.
  others: number;
  mode: string;
  onClose: () => void;
  onSaved: (old: ReferenceItem, fresh: ReferenceItem) => void;
}

export function ReferenceEditor({ item, jobRatio, others, mode, onClose, onSaved }: Props) {
  const [image, setImage] = useState<HTMLImageElement | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [transform, setTransform] = useState<Transform>(NO_TRANSFORM);
  const [source, setSource] = useState<{ canvas: HTMLCanvasElement; url: string } | null>(null);
  const [ratio, setRatio] = useState(jobRatio);
  const [crop, setCrop] = useState({ x: 0, y: 0 });
  const [zoom, setZoom] = useState(1);
  const [area, setArea] = useState<Area | null>(null);
  const [saving, setSaving] = useState(false);

  // Mở ảnh mới: tải bản gốc, về trạng thái ban đầu, khung cắt theo tỉ lệ video đang chọn.
  useEffect(() => {
    setImage(null);
    setFailed(null);
    setTransform(NO_TRANSFORM);
    setRatio(RATIOS.includes(jobRatio) ? jobRatio : "orig");
    setZoom(1);
    setCrop({ x: 0, y: 0 });
    if (!item) return;
    let cancelled = false;
    let objectUrl = "";
    (async () => {
      try {
        const response = await fetch(originalUrl(item), { credentials: "same-origin" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        objectUrl = URL.createObjectURL(await response.blob());
        const loaded = await loadImage(objectUrl);
        if (!cancelled) setImage(loaded);
      } catch (error) {
        if (!cancelled) setFailed(error instanceof Error ? error.message : String(error));
      }
    })();
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [item, jobRatio]);

  // Xoay/lật đổi ảnh nguồn của bộ cắt.
  useEffect(() => {
    if (!image) {
      setSource(null);
      return;
    }
    let url = "";
    let cancelled = false;
    const canvas = transformed(image, transform);
    toBlob(canvas, "image/png").then((blob) => {
      if (cancelled) return;
      url = URL.createObjectURL(blob);
      setSource({ canvas, url });
    }, (error) => setFailed(String(error)));
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [image, transform]);

  const aspect = ratio === "orig" && source ? source.canvas.width / source.canvas.height : ratioValue(ratio) ?? 1;

  const save = async () => {
    if (!item || !source || !area) return;
    setSaving(true);
    try {
      const type = item.name.toLowerCase().endsWith(".png") ? "image/png" : "image/jpeg";
      const blob = await toBlob(cropped(source.canvas, area), type);
      const stem = item.name.replace(/\.[^.]+$/, "").replace(/-sua$/, "") || "anh";
      const name = `${stem}-sua.${type === "image/png" ? "png" : "jpg"}`;
      const form = new FormData();
      form.append("files", new File([blob], name, { type }));
      form.append("existing", String(others));
      form.append("mode", mode);
      const result = await api.post<{ assets: { token: string; name: string; url: string }[]; errors: string[] }>(
        "/ui-api/references",
        form,
      );
      const saved = result.assets[0];
      if (!saved) throw new Error(result.errors[0] ?? "Server không nhận ảnh đã sửa");
      onSaved(item, { source: "upload", token: saved.token, name: saved.name, url: saved.url, label: saved.name });
    } catch (error) {
      notifyError(error);
    } finally {
      setSaving(false);
    }
  };

  const turn = (delta: number) => setTransform((previous) => ({ ...previous, rotation: (previous.rotation + delta + 360) % 360 }));
  const ratioOptions = [
    ...RATIOS.map((value) => ({ value, label: value === jobRatio ? `${value} (video)` : value })),
    { value: "orig", label: "Gốc" },
  ];

  return (
    <Modal opened={item !== null} onClose={onClose} title={item ? `Sửa ảnh tham chiếu — ${item.name}` : ""} size="xl" centered>
      <Stack gap="sm">
        <div style={{ position: "relative", height: "58vh", background: "#1f2937", borderRadius: 8, overflow: "hidden" }}>
          {source ? (
            <Cropper
              image={source.url}
              crop={crop}
              zoom={zoom}
              aspect={aspect}
              onCropChange={setCrop}
              onZoomChange={setZoom}
              onCropComplete={(_, pixels) => setArea(pixels)}
              showGrid
            />
          ) : (
            <Group justify="center" h="100%">
              {failed ? <Text c="red.3">Không mở được ảnh: {failed}</Text> : <Loader color="gray" />}
            </Group>
          )}
        </div>
        <Group justify="space-between" wrap="wrap" gap="xs">
          <SegmentedControl size="xs" data={ratioOptions} value={ratio} onChange={setRatio} />
          <Group gap={4}>
            <Tooltip label="Xoay trái">
              <ActionIcon variant="default" onClick={() => turn(-90)} aria-label="Xoay trái">
                <IconRotate2 size={16} />
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Xoay phải">
              <ActionIcon variant="default" onClick={() => turn(90)} aria-label="Xoay phải">
                <IconRotateClockwise2 size={16} />
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Lật ngang">
              <ActionIcon variant={transform.flipH ? "filled" : "default"} onClick={() => setTransform((p) => ({ ...p, flipH: !p.flipH }))} aria-label="Lật ngang">
                <IconFlipVertical size={16} />
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Lật dọc">
              <ActionIcon variant={transform.flipV ? "filled" : "default"} onClick={() => setTransform((p) => ({ ...p, flipV: !p.flipV }))} aria-label="Lật dọc">
                <IconFlipHorizontal size={16} />
              </ActionIcon>
            </Tooltip>
            <Tooltip label="Về ảnh gốc">
              <ActionIcon
                variant="default"
                onClick={() => {
                  setTransform(NO_TRANSFORM);
                  setZoom(1);
                  setCrop({ x: 0, y: 0 });
                }}
                aria-label="Về ảnh gốc"
              >
                <IconRefresh size={16} />
              </ActionIcon>
            </Tooltip>
          </Group>
        </Group>
        <Group gap="xs" wrap="nowrap">
          <Text size="xs" c="dimmed" w={70}>
            Phóng to
          </Text>
          <Slider style={{ flex: 1 }} min={1} max={4} step={0.01} value={zoom} onChange={setZoom} label={(value) => `${value.toFixed(1)}×`} />
        </Group>
        <Text size="xs" c="dimmed">
          Kéo ảnh để chọn vùng, cuộn chuột để phóng. Muse lấy ảnh tham chiếu làm khung đầu của video, nên cắt đúng tỉ lệ
          video ({jobRatio}) để khỏi bị cắt hoặc có viền.
        </Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose} disabled={saving}>
            Hủy
          </Button>
          <Button onClick={() => void save()} loading={saving} disabled={!area || !source}>
            Dùng ảnh đã sửa
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
