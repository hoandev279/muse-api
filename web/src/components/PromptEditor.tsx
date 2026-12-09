import { Badge, Card, FileButton, Group, Paper, ScrollArea, Select, Stack, Text, Textarea, Button } from "@mantine/core";
import { IconFileText } from "@tabler/icons-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api";
import { insertMention, mentionFragment, resolveLine, splitPrompts } from "../mentions";
import { notify, notifyError } from "../notify";
import { useAssetProjects, useMeta, useProjectAssets } from "../queries";
import type { ProjectAsset } from "../types";

const PREVIEW_LINES = 150;

interface Props {
  text: string;
  onText: (text: string) => void;
  separator: string;
  onSeparator: (separator: string) => void;
  projectId: string | null;
  onProject: (projectId: string | null) => void;
}

export function PromptEditor({ text, onText, separator, onSeparator, projectId, onProject }: Props) {
  const meta = useMeta();
  const projects = useAssetProjects();
  const assets = useProjectAssets(projectId);
  const area = useRef<HTMLTextAreaElement>(null);
  const [cursor, setCursor] = useState(text.length);
  const [dismissed, setDismissed] = useState<number | null>(null);
  const pendingCaret = useRef<number | null>(null);

  // Project đã chọn bị xoá: bỏ chọn để không gửi project không còn tồn tại.
  useEffect(() => {
    if (projectId && projects.data && !projects.data.some((project) => project.id === projectId)) onProject(null);
  }, [projectId, projects.data, onProject]);

  useEffect(() => {
    if (pendingCaret.current !== null && area.current) {
      area.current.focus();
      area.current.setSelectionRange(pendingCaret.current, pendingCaret.current);
      pendingCaret.current = null;
    }
  }, [text]);

  const fragment = projectId ? mentionFragment(text, cursor) : null;
  const pickerOpen = fragment !== null && dismissed !== fragment.start;
  const matches = useMemo(() => {
    if (!fragment) return [];
    const query = fragment.query.toLowerCase();
    return (assets.data ?? []).filter((asset) => asset.alias.toLowerCase().startsWith(query));
  }, [fragment, assets.data]);

  const prompts = useMemo(() => splitPrompts(text, separator), [text, separator]);
  const lines = useMemo(
    () => prompts.slice(0, PREVIEW_LINES).map((prompt) => resolveLine(prompt, projectId ? assets.data ?? [] : null)),
    [prompts, projectId, assets.data],
  );

  const choose = (asset: ProjectAsset) => {
    const result = insertMention(text, asset.alias, cursor);
    pendingCaret.current = result.cursor;
    setCursor(result.cursor);
    onText(result.text);
  };

  const loadFile = async (file: File | null) => {
    if (!file) return;
    const limit = meta.data?.limits.max_prompt_file_bytes ?? 5 * 1024 * 1024;
    if (file.size > limit) {
      notify(`${file.name}: kích thước vượt mức cho phép`, "negative");
      return;
    }
    if (!file.size) {
      notify(`${file.name}: file rỗng`, "negative");
      return;
    }
    try {
      const content = (await file.text()).replace(/^﻿/, "");
      const parsed = await api.post<{ text: string; separator: string | null }>("/ui-api/prompts/parse", {
        name: file.name,
        text: content,
      });
      onText(parsed.text);
      setCursor(parsed.text.length);
      if (parsed.separator) onSeparator(parsed.separator);
      notify(`Đã nạp ${file.name}`, "positive");
    } catch (error) {
      notifyError(error);
    }
  };

  const projectOptions = [
    { value: "", label: "Không dùng project" },
    ...(projects.data ?? []).map((project) => ({ value: project.id, label: project.name })),
  ];

  return (
    <Card withBorder>
      <Text size="sm" fw={500} mb={6}>
        Prompt
      </Text>
      <Textarea
        ref={area}
        placeholder="Mỗi dòng một prompt..."
        autosize
        minRows={8}
        maxRows={16}
        value={text}
        onChange={(event) => {
          onText(event.currentTarget.value);
          setCursor(event.currentTarget.selectionStart ?? event.currentTarget.value.length);
        }}
        onKeyUp={(event) => {
          if (event.key === "Escape" && fragment) {
            setDismissed(fragment.start);
            return;
          }
          setCursor(event.currentTarget.selectionStart ?? text.length);
        }}
        onClick={(event) => setCursor(event.currentTarget.selectionStart ?? text.length)}
        styles={{ input: { fontSize: 13 } }}
      />
      <Group grow mt="xs" gap="xs">
        <Select label="Ngăn cách" data={meta.data?.separators ?? []} value={separator} onChange={(value) => value && onSeparator(value)} allowDeselect={false} />
        <Select
          label="Project asset"
          data={projectOptions}
          value={projectId ?? ""}
          onChange={(value) => onProject(value || null)}
          allowDeselect={false}
          searchable
        />
      </Group>

      {pickerOpen && (
        <Paper withBorder mt="xs" p="xs" bg="green.0" style={{ borderColor: "var(--mantine-color-green-3)" }}>
          <Text size="xs" fw={600} c="green.8" mb={4}>
            Chọn ảnh cho @mention{fragment.query ? ` “${fragment.query}”` : ""}
          </Text>
          {assets.isError && (
            <Text size="xs" c="red">
              Không đọc được asset
            </Text>
          )}
          {!matches.length ? (
            <Text size="xs" c="dimmed">
              Không tìm thấy alias phù hợp
            </Text>
          ) : (
            <ScrollArea type="auto" offsetScrollbars>
              <Group gap="xs" wrap="nowrap">
                {matches.slice(0, 40).map((asset) => (
                  <Paper
                    key={asset.token}
                    withBorder
                    p={4}
                    w={104}
                    style={{ cursor: "pointer", flexShrink: 0 }}
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => choose(asset)}
                  >
                    <img src={asset.thumb_url} alt="" loading="lazy" style={{ width: 94, height: 94, objectFit: "cover", borderRadius: 6, display: "block" }} />
                    <Text size="xs" fw={700} c="green.8" truncate>
                      {asset.mention}
                    </Text>
                    <Text size="10px" c="dimmed" truncate title={asset.name}>
                      {asset.name}
                    </Text>
                  </Paper>
                ))}
              </Group>
            </ScrollArea>
          )}
        </Paper>
      )}

      <Group justify="space-between" mt="sm" mb={4}>
        <Text size="sm" fw={500}>
          Prompt theo từng dòng
        </Text>
        <Badge variant="light">{prompts.length} prompt</Badge>
      </Group>
      <ScrollArea.Autosize mah={300} type="auto">
        <Stack gap={8}>
          {!lines.length && (
            <Text size="sm" c="dimmed">
              Mỗi prompt sẽ hiện thành một dòng cùng ảnh @mention.
            </Text>
          )}
          {lines.map((line, position) => (
            <div key={position} className="prompt-line">
              <Group gap={6} mb={2}>
                <Badge size="xs" color="gray" variant="filled">
                  Dòng {position + 1}
                </Badge>
                {line.assets.length > 0 && (
                  <Text size="xs" c="green.8">
                    {line.assets.length} asset
                  </Text>
                )}
                {line.assets.map((asset) => (
                  <span key={asset.token} className="ref-chip">
                    <img src={asset.thumb_url} alt="" loading="lazy" />
                    {asset.mention}
                  </span>
                ))}
              </Group>
              <Text size="sm" style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                {line.prompt}
              </Text>
              {line.error && (
                <Text size="xs" c="red">
                  {line.error}
                </Text>
              )}
            </div>
          ))}
          {prompts.length > PREVIEW_LINES && (
            <Text size="xs" c="dimmed">
              …và {prompts.length - PREVIEW_LINES} prompt nữa
            </Text>
          )}
        </Stack>
      </ScrollArea.Autosize>
      <FileButton onChange={loadFile} accept=".txt,.csv">
        {(props) => (
          <Button {...props} variant="light" size="xs" mt="sm" leftSection={<IconFileText size={16} />}>
            Nạp file .txt / .csv
          </Button>
        )}
      </FileButton>
    </Card>
  );
}
