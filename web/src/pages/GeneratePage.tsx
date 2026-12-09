import { Button, Card, Grid, Group, Select, Stack, Text } from "@mantine/core";
import { IconPlayerPlayFilled, IconPlayerStopFilled } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { api } from "../api";
import { LogView } from "../components/LogView";
import { PromptEditor } from "../components/PromptEditor";
import { ReferencePicker, type ReferenceMode } from "../components/ReferencePicker";
import { ResultsPanel } from "../components/ResultsPanel";
import { usePersistentState } from "../draft";
import { splitPrompts } from "../mentions";
import { notify, notifyError } from "../notify";
import { useMeta, useRuntime } from "../queries";
import type { Meta, ReferenceItem } from "../types";

interface Params {
  kind: string;
  model: string;
  duration: number;
  ratio: string;
}

function defaults(meta: Meta | undefined): Params {
  const base = meta?.defaults;
  return {
    kind: base?.kind ?? "video",
    model: base?.video_model ?? "muse-video",
    duration: base?.duration ?? 10,
    ratio: base?.video_ratio ?? "9:16",
  };
}

function durationsFor(meta: Meta | undefined, model: string): number[] {
  const table = meta?.durations ?? {};
  return table[model] ?? table[meta?.defaults.video_model ?? ""] ?? [5, 10, 15];
}

// Câu nhắn mẫu app sẽ gửi agent Muse (mẫu thật nằm ở [muse] trong config.toml).
function messageHint(meta: Meta | undefined, params: Params, references: number): string {
  const template = params.kind === "image" ? meta?.muse.image_template : meta?.muse.video_template;
  if (!template) return "";
  let sample = template
    .replace("{prompt}", "<prompt>")
    .replace("{duration}", String(params.duration))
    .replace("{ratio}", params.ratio);
  // Có ảnh tham chiếu: app gắn ảnh vào ô soạn và mở đầu bằng [muse] reference_hint.
  const referenceHint = meta?.muse.reference_hint ?? "";
  if (references > 0 && referenceHint) sample = `${referenceHint.replace("{count}", String(references))} ${sample}`;
  return `Mỗi job mở một đoạn chat phụ mới trên Muse và gửi: “${sample}”`;
}

export default function GeneratePage() {
  const client = useQueryClient();
  const meta = useMeta();
  const runtime = useRuntime();
  const prefix = "gen.normal";
  const [text, setText] = usePersistentState(`${prefix}.text`, "");
  const [separator, setSeparator] = usePersistentState(`${prefix}.separator`, "single_newline");
  const [projectId, setProjectId] = usePersistentState<string | null>("gen.project", null);
  const [references, setReferences] = usePersistentState<ReferenceItem[]>(`${prefix}.references`, []);
  const [referenceMode, setReferenceMode] = usePersistentState<ReferenceMode>(`${prefix}.referenceMode`, "shared");
  const prompts = useMemo(() => splitPrompts(text, separator), [text, separator]);
  const [params, setParams] = usePersistentState<Params | null>(`${prefix}.params`, null);
  const [starting, setStarting] = useState(false);
  const [stopping, setStopping] = useState(false);

  // Lần đầu (chưa có bản nháp): lấy mặc định từ server.
  useEffect(() => {
    if (!params && meta.data) setParams(defaults(meta.data));
  }, [params, meta.data, setParams]);

  const current = params ?? defaults(meta.data);
  const isImage = current.kind === "image";
  const durations = durationsFor(meta.data, current.model);

  const update = useCallback((patch: Partial<Params>) => setParams((previous) => ({ ...(previous ?? defaults(meta.data)), ...patch })), [setParams, meta.data]);

  const changeKind = (kind: string) => {
    const base = meta.data?.defaults;
    if (kind === "image") {
      update({ kind, model: base?.image_model ?? "muse-image", ratio: base?.image_ratio ?? "1:1" });
    } else {
      const model = base?.video_model ?? "muse-video";
      const allowed = durationsFor(meta.data, model);
      update({
        kind,
        model,
        ratio: base?.video_ratio ?? "9:16",
        duration: allowed.includes(current.duration) ? current.duration : allowed.includes(10) ? 10 : allowed[0],
      });
    }
  };

  const changeModel = (model: string) => {
    const allowed = durationsFor(meta.data, model);
    update({ model, duration: allowed.includes(current.duration) ? current.duration : allowed.includes(10) ? 10 : allowed[0] });
  };

  // Bản nháp cũ có thời lượng không còn hợp lệ thì kéo về giá trị hợp lệ.
  useEffect(() => {
    if (meta.data && !isImage && !durations.includes(current.duration)) {
      update({ duration: durations.includes(10) ? 10 : durations[0] });
    }
  }, [meta.data, isImage, durations, current.duration, update]);

  const modelOptions = isImage ? meta.data?.image_models ?? [] : meta.data?.video_models ?? [];
  const ratioOptions = isImage ? meta.data?.image_ratios ?? [] : meta.data?.video_ratios ?? [];

  const hint = useMemo(() => {
    // Ghép theo dòng: mỗi job chỉ mang 1 ảnh của dòng mình.
    const perJob = referenceMode === "paired" ? Math.min(references.length, 1) : references.length;
    const message = messageHint(meta.data, current, perJob);
    if (isImage) return `${message} — ảnh bằng Muse đang thử nghiệm; app tải mọi ảnh Muse gửi trong chat.`;
    return `${message} — clip dài Muse tự tạo nhiều đoạn rồi ghép, mất lâu hơn.`;
  }, [meta.data, current, isImage, references.length, referenceMode]);

  const runtimeLabel = useMemo(() => {
    const data = runtime.data;
    if (!data) return "";
    if (!data.pool_loaded) return "Chưa có account — sang tab Tài khoản để nạp";
    const mode = data.mode_label;
    const quota =
      data.mode === "demo"
        ? "không trừ quota"
        : `ước tính còn ${data.remaining_quota} lượt video; quota ảnh theo phản hồi Muse`;
    return `${mode} · ${data.accounts} account · ${quota} · ${data.threads} luồng`;
  }, [runtime.data]);

  const start = async () => {
    setStarting(true);
    try {
      const result = await api.post<{ created: number[] }>("/ui-api/jobs/start", {
        text,
        separator,
        kind: current.kind,
        model: current.model,
        duration: current.duration,
        ratio: current.ratio,
        project_id: projectId,
        references: references.map((item) => ({ source: item.source, token: item.token })),
        reference_mode: referenceMode,
      });
      notify(`Đã thêm ${result.created.length} job`, "positive");
      client.invalidateQueries({ queryKey: ["jobs"] });
      client.invalidateQueries({ queryKey: ["job-stats"] });
      client.invalidateQueries({ queryKey: ["runtime"] });
    } catch (error) {
      notifyError(error);
    } finally {
      setStarting(false);
    }
  };

  const stop = async () => {
    setStopping(true);
    try {
      const result = await api.post<{ stopping: boolean; skipped: number }>("/ui-api/jobs/stop");
      notify(result.stopping || result.skipped ? "Đang dừng..." : "Không có batch nào đang chạy", "warning");
      client.invalidateQueries({ queryKey: ["runtime"] });
    } catch (error) {
      notifyError(error);
    } finally {
      setStopping(false);
    }
  };

  const canStop = Boolean(runtime.data?.running || runtime.data?.queued);

  return (
    <Grid gutter="md">
      <Grid.Col span={{ base: 12, lg: 4 }}>
        <Stack gap="md">
          <PromptEditor
            text={text}
            onText={setText}
            separator={separator}
            onSeparator={setSeparator}
            projectId={projectId}
            onProject={setProjectId}
          />
          <ReferencePicker
            items={references}
            onItems={setReferences}
            defaultProjectId={projectId}
            mode={referenceMode}
            onMode={setReferenceMode}
            prompts={prompts}
            jobRatio={current.ratio}
          />
          <Card withBorder>
            <Text size="sm" fw={500} mb={6}>
              Thông số tạo
            </Text>
            <Stack gap="xs">
              <Group grow gap="xs">
                <Select label="Loại nội dung" data={meta.data?.kinds ?? []} value={current.kind} onChange={(value) => value && changeKind(value)} allowDeselect={false} />
                <Select label="Model" data={modelOptions} value={current.model} onChange={(value) => value && changeModel(value)} allowDeselect={false} disabled={modelOptions.length < 2} />
              </Group>
              <Group grow gap="xs">
                {!isImage && (
                  <Select
                    label="Thời lượng"
                    data={durations.map((value) => ({ value: String(value), label: `${value}s` }))}
                    value={String(current.duration)}
                    onChange={(value) => value && update({ duration: Number(value) })}
                    allowDeselect={false}
                  />
                )}
                <Select label="Tỷ lệ" data={ratioOptions} value={current.ratio} onChange={(value) => value && update({ ratio: value })} allowDeselect={false} />
              </Group>
              <Text size="xs" c="dimmed">
                {hint}
              </Text>
              <Text size="xs" c="blue.8">
                {runtimeLabel}
              </Text>
            </Stack>
            <Group mt="md" gap="xs">
              <Button leftSection={<IconPlayerPlayFilled size={16} />} onClick={start} loading={starting} disabled={!text.trim()}>
                Bắt đầu
              </Button>
              <Button variant="outline" color="red" leftSection={<IconPlayerStopFilled size={16} />} onClick={stop} loading={stopping} disabled={!canStop}>
                Dừng
              </Button>
            </Group>
          </Card>
        </Stack>
      </Grid.Col>
      <Grid.Col span={{ base: 12, lg: 8 }}>
        <Stack gap="md">
          <ResultsPanel />
          <LogView height={200} />
        </Stack>
      </Grid.Col>
    </Grid>
  );
}
