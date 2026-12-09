import {
  ActionIcon,
  Badge,
  Button,
  Card,
  FileButton,
  Group,
  Image,
  Loader,
  Modal,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { IconDownload, IconPhotoPlus, IconPlus, IconTrash, IconX } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { api } from "../api";
import { useConfirm } from "../components/Confirm";
import { usePersistentState } from "../draft";
import { notify, notifyError } from "../notify";
import { useAssetProjects, useMeta, useProjectAssets } from "../queries";
import type { AssetProject, ProjectAsset } from "../types";

interface Pending {
  projectId: string;
  file: File;
  preview: string;
}

function megabytes(bytes: number): string {
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`;
}

export default function AssetsPage() {
  const client = useQueryClient();
  const meta = useMeta();
  const projects = useAssetProjects();
  const [selectedId, setSelectedId] = usePersistentState<string | null>("assets.project", null);
  const [newName, setNewName] = useState("");
  const [creating, setCreating] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [alias, setAlias] = useState("");
  const [saving, setSaving] = useState(false);
  const [preview, setPreview] = useState<ProjectAsset | null>(null);
  const [confirmElement, ask] = useConfirm();

  const list = projects.data ?? [];
  const active: AssetProject | undefined = list.find((project) => project.id === selectedId) ?? list[0];
  const assets = useProjectAssets(active?.id ?? null);
  const maxBytes = meta.data?.limits.max_asset_bytes ?? 10 * 1024 * 1024;
  const accept = (meta.data?.limits.asset_suffixes ?? [".jpg", ".jpeg", ".png", ".webp"]).join(",");

  useEffect(() => () => {
    if (pending) URL.revokeObjectURL(pending.preview);
  }, [pending]);

  const refresh = () => {
    client.invalidateQueries({ queryKey: ["asset-projects"] });
    client.invalidateQueries({ queryKey: ["assets"] });
  };

  const clearPending = () => {
    setPending(null);
    setAlias("");
  };

  const choose = (project: AssetProject) => {
    if (project.id !== active?.id) clearPending();
    setSelectedId(project.id);
  };

  const create = async () => {
    const name = newName.trim();
    if (!name) return;
    setCreating(true);
    try {
      const project = await api.post<AssetProject>("/ui-api/asset-projects", { name });
      setNewName("");
      setSelectedId(project.id);
      notify(`Đã tạo project ${project.name}`, "positive");
      refresh();
    } catch (error) {
      notifyError(error);
    } finally {
      setCreating(false);
    }
  };

  const removeProject = async (project: AssetProject) => {
    const ok = await ask({
      message: `Xóa project '${project.name}' và ${project.asset_count} asset trên server?`,
      confirmLabel: "Xóa",
    });
    if (!ok) return;
    try {
      const result = await api.del<{ removed: number }>(`/ui-api/asset-projects/${project.id}`);
      if (selectedId === project.id) setSelectedId(null);
      if (pending?.projectId === project.id) clearPending();
      notify(`Đã xóa project và ${result.removed} asset`, "positive");
      refresh();
    } catch (error) {
      notifyError(error);
    }
  };

  const pick = (file: File | null) => {
    if (!file) return;
    if (!active) {
      notify("Hãy chọn project trước", "warning");
      return;
    }
    if (file.size > maxBytes) {
      notify(`${file.name}: kích thước vượt mức cho phép`, "negative");
      return;
    }
    setPending({ projectId: active.id, file, preview: URL.createObjectURL(file) });
    setAlias(file.name.replace(/\.[^.]+$/, "").replace(/[^\p{L}\p{N}_-]+/gu, "_").slice(0, 64));
    notify("Đã chọn ảnh — nhập alias rồi bấm Lưu asset", "info");
  };

  const save = async () => {
    if (!pending) {
      notify("Hãy chọn ảnh trước", "warning");
      return;
    }
    if (pending.projectId !== active?.id) {
      notify("Project đã thay đổi; hãy chọn lại ảnh", "warning");
      return;
    }
    const cleaned = alias.trim().replace(/^@/, "");
    if (!cleaned) {
      notify("Hãy nhập alias trước khi lưu", "warning");
      return;
    }
    const form = new FormData();
    form.append("alias", cleaned);
    form.append("file", pending.file, pending.file.name);
    setSaving(true);
    try {
      const asset = await api.post<ProjectAsset>(`/ui-api/asset-projects/${pending.projectId}/assets`, form);
      clearPending();
      notify(`Đã lưu ${asset.mention}`, "positive");
      refresh();
    } catch (error) {
      notifyError(error);
    } finally {
      setSaving(false);
    }
  };

  const removeAsset = async (asset: ProjectAsset) => {
    try {
      const result = await api.del<{ removed: boolean }>(`/ui-api/assets/${asset.token}`);
      if (result.removed) notify(`Đã xóa ${asset.mention}`, "positive");
      refresh();
    } catch (error) {
      notifyError(error);
    }
  };

  const assetList = useMemo(() => assets.data ?? [], [assets.data]);

  return (
    <Stack gap="md">
      {confirmElement}
      <div>
        <Title order={3}>Assets — Project & nhân vật</Title>
        <Text size="sm" c="dimmed">
          Ảnh được lưu trên máy chạy app. Chọn project rồi dùng @alias trong từng prompt.
        </Text>
      </div>

      <Group align="flex-start" wrap="nowrap" gap="md">
        <Card withBorder w={290} style={{ flexShrink: 0 }} bg="gray.0">
          <Group justify="space-between" mb="xs">
            <Text fw={600}>Projects</Text>
            <Badge variant="light">{list.length}</Badge>
          </Group>
          <Group gap="xs" wrap="nowrap" mb="sm">
            <TextInput
              placeholder="Tên project"
              value={newName}
              maxLength={80}
              onChange={(event) => setNewName(event.currentTarget.value)}
              onKeyDown={(event) => event.key === "Enter" && create()}
              style={{ flex: 1 }}
            />
            <ActionIcon size="lg" radius="xl" onClick={create} loading={creating} aria-label="Tạo project">
              <IconPlus size={18} />
            </ActionIcon>
          </Group>
          <Stack gap={6}>
            {projects.isLoading && <Loader size="sm" />}
            {!projects.isLoading && !list.length && (
              <Text size="sm" c="dimmed" py="md" px="xs">
                Chưa có project
              </Text>
            )}
            {list.map((project) => {
              const selected = project.id === active?.id;
              return (
                <Group
                  key={project.id}
                  gap={4}
                  wrap="nowrap"
                  style={{
                    borderRadius: 8,
                    border: `1px solid ${selected ? "var(--mantine-primary-color-5)" : "var(--mantine-color-gray-3)"}`,
                    background: selected ? "var(--mantine-primary-color-0)" : "white",
                  }}
                >
                  <UnstyledButton onClick={() => choose(project)} px="sm" py={8} style={{ flex: 1, minWidth: 0 }}>
                    <Text size="sm" truncate>
                      {project.name} · {project.asset_count}
                    </Text>
                  </UnstyledButton>
                  <Tooltip label="Xóa project">
                    <ActionIcon variant="subtle" color="red" onClick={() => removeProject(project)} mr={4}>
                      <IconTrash size={16} />
                    </ActionIcon>
                  </Tooltip>
                </Group>
              );
            })}
          </Stack>
        </Card>

        <Stack style={{ flex: 1, minWidth: 0 }} gap="md">
          <Card withBorder>
            <Group justify="space-between" align="flex-start">
              <div>
                <Text fw={600} size="lg">
                  {active?.name ?? "Chưa chọn project"}
                </Text>
                <Text size="sm" c="dimmed">
                  {assetList.length} asset
                </Text>
              </div>
              <FileButton onChange={pick} accept={accept} disabled={!active}>
                {(props) => (
                  <Button {...props} leftSection={<IconPhotoPlus size={16} />} disabled={!active}>
                    Chọn JPG / PNG / WebP
                  </Button>
                )}
              </FileButton>
            </Group>
            {pending && pending.projectId === active?.id && (
              <Group mt="md" align="flex-end" wrap="nowrap" gap="md">
                <Image src={pending.preview} w={96} h={96} radius="md" fit="cover" />
                <Stack gap={6} style={{ flex: 1 }}>
                  <Text size="sm" c="dimmed">
                    {pending.file.name} · {megabytes(pending.file.size)}
                  </Text>
                  <Group gap="xs" wrap="nowrap">
                    <TextInput
                      label="Alias"
                      placeholder="Ví dụ: hero"
                      leftSection="@"
                      value={alias}
                      maxLength={meta.data?.limits.max_alias_length ?? 64}
                      onChange={(event) => setAlias(event.currentTarget.value)}
                      onKeyDown={(event) => event.key === "Enter" && save()}
                      style={{ flex: 1 }}
                      autoFocus
                    />
                    <Button variant="default" leftSection={<IconX size={16} />} onClick={clearPending} mt={24}>
                      Hủy
                    </Button>
                    <Button onClick={save} loading={saving} mt={24}>
                      Lưu asset
                    </Button>
                  </Group>
                </Stack>
              </Group>
            )}
            <Text size="xs" c="dimmed" mt="sm">
              Chọn ảnh, nhập alias rồi bấm Lưu asset. Sau đó dùng @alias trong prompt. Tối đa 10 MB/ảnh.
            </Text>
          </Card>

          {!active && !projects.isLoading && (
            <Text size="sm" c="dimmed" py="xl">
              Tạo một project để bắt đầu lưu ảnh tham chiếu.
            </Text>
          )}
          {active && assets.isLoading && <Loader />}
          {active && !assets.isLoading && !assetList.length && (
            <Text size="sm" c="dimmed" py="xl">
              Project này chưa có ảnh.
            </Text>
          )}
          <SimpleGrid cols={{ base: 2, sm: 3, md: 4, lg: 6 }} spacing="sm">
            {assetList.map((asset) => (
              <div key={asset.token} className="asset-tile">
                <img
                  src={asset.thumb_url}
                  alt={asset.mention}
                  loading="lazy"
                  decoding="async"
                  onClick={() => setPreview(asset)}
                  title="Bấm để xem ảnh lớn"
                />
                <Group justify="space-between" wrap="nowrap" px={8} py={6} gap={4}>
                  <div style={{ minWidth: 0 }}>
                    <Text size="sm" fw={600} c="blue.7" truncate>
                      {asset.mention}
                    </Text>
                    <Text size="xs" c="dimmed" truncate title={asset.name}>
                      {asset.name}
                    </Text>
                  </div>
                  <Tooltip label="Xóa">
                    <ActionIcon variant="subtle" color="red" onClick={() => removeAsset(asset)}>
                      <IconTrash size={16} />
                    </ActionIcon>
                  </Tooltip>
                </Group>
              </div>
            ))}
          </SimpleGrid>
        </Stack>
      </Group>

      <Modal opened={preview !== null} onClose={() => setPreview(null)} title={preview?.mention ?? "Xem ảnh asset"} size="xl" centered>
        {preview && (
          <Stack>
            <Image src={preview.url} fit="contain" mah="70vh" />
            <Group justify="space-between">
              <Text size="sm" c="dimmed" truncate>
                {preview.name}
              </Text>
              <Button component="a" href={preview.url} download={preview.name} variant="outline" leftSection={<IconDownload size={16} />}>
                Tải ảnh
              </Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}
