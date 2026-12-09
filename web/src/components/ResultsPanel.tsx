import {
  Accordion,
  ActionIcon,
  Anchor,
  Badge,
  Button,
  Card,
  Checkbox,
  Group,
  MultiSelect,
  Pagination,
  Paper,
  RangeSlider,
  Select,
  SimpleGrid,
  Stack,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { DatePickerInput } from "@mantine/dates";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconChartBar,
  IconCopy,
  IconEye,
  IconMovie,
  IconPhoto,
  IconPlayerPlay,
  IconRefresh,
  IconReplace,
  IconSearch,
  IconTrash,
} from "@tabler/icons-react";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { useEffect, useMemo, useState } from "react";

import { api, qs } from "../api";
import { usePersistentState } from "../draft";
import { notify, notifyError } from "../notify";
import { useMeta, useRuntime } from "../queries";
import { mantineColor, type JobPage, type JobRow, type JobStats, type StatsRow } from "../types";
import { useConfirm } from "./Confirm";
import { PreviewModal, type PreviewTarget } from "./PreviewModal";

const PAGE_SIZES = ["50", "100", "200", "500"];
const COPY_SEPARATOR = "\n\n---\n\n";

interface Filters {
  period: string;
  dateFrom: string | null;
  dateTo: string | null;
  hours: [number, number];
  statuses: string[];
  search: string;
}

const DEFAULT_FILTERS: Filters = {
  period: "all",
  dateFrom: null,
  dateTo: null,
  hours: [0, 24],
  statuses: [],
  search: "",
};

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // http (không phải https/localhost) không có clipboard API: dùng cách cũ.
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  }
}

function StatsTable({ label, rows }: { label: string; rows: StatsRow[] }) {
  return (
    <Table.ScrollContainer minWidth={420}>
      <Table striped withTableBorder fz="sm">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{label}</Table.Th>
            <Table.Th ta="right">Tổng</Table.Th>
            <Table.Th ta="right">Hoàn thành</Table.Th>
            <Table.Th ta="right">Lỗi</Table.Th>
            <Table.Th ta="right">Bỏ qua</Table.Th>
            <Table.Th ta="right">Tỉ lệ hoàn thành</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((row) => (
            <Table.Tr key={row.bucket}>
              <Table.Td>{row.bucket}</Table.Td>
              <Table.Td ta="right">{row.total}</Table.Td>
              <Table.Td ta="right">{row.done}</Table.Td>
              <Table.Td ta="right">{row.failed}</Table.Td>
              <Table.Td ta="right">{row.skipped}</Table.Td>
              <Table.Td ta="right">{row.rate}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

export function ResultsPanel() {
  const client = useQueryClient();
  const meta = useMeta();
  const runtime = useRuntime();
  const [filters, setFilters] = usePersistentState<Filters>("results.filters", DEFAULT_FILTERS);
  const [size, setSize] = usePersistentState<string>("results.size", "50");
  const [page, setPage] = useState(1);
  const [searchInput, setSearchInput] = useState(filters.search);
  const [debouncedSearch] = useDebouncedValue(searchInput, 350);
  const [selected, setSelected] = useState<Map<number, JobRow>>(new Map());
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [confirmElement, ask] = useConfirm();

  useEffect(() => {
    if (debouncedSearch !== filters.search) setFilters((current) => ({ ...current, search: debouncedSearch }));
  }, [debouncedSearch, filters.search, setFilters]);

  const params = useMemo(
    () => ({
      period: filters.period,
      date_from: filters.period === "custom" ? filters.dateFrom : null,
      date_to: filters.period === "custom" ? filters.dateTo ?? filters.dateFrom : null,
      hour_from: filters.hours[0],
      hour_to: filters.hours[1],
      status: filters.statuses,
      search: filters.search,
    }),
    [filters],
  );

  // Đổi bộ lọc: về trang 1 và bỏ chọn (hàng đã chọn có thể không còn trong khoảng mới).
  useEffect(() => {
    setPage(1);
    setSelected(new Map());
  }, [params, size]);

  const jobs = useQuery({
    queryKey: ["jobs", params, page, size],
    queryFn: () => api.get<JobPage>(`/ui-api/jobs${qs({ ...params, page, size })}`),
    placeholderData: keepPreviousData,
  });
  const stats = useQuery({
    queryKey: ["job-stats", params],
    queryFn: () => api.get<JobStats>(`/ui-api/jobs/stats${qs(params)}`),
    placeholderData: keepPreviousData,
  });

  const rows = jobs.data?.rows ?? [];
  const total = jobs.data?.total ?? 0;
  const pageSize = Number(size);
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const indexes = [...selected.keys()];
  const running = runtime.data?.running ?? false;

  const refresh = () => {
    client.invalidateQueries({ queryKey: ["jobs"] });
    client.invalidateQueries({ queryKey: ["job-stats"] });
    client.invalidateQueries({ queryKey: ["runtime"] });
  };

  const toggle = (row: JobRow) =>
    setSelected((current) => {
      const next = new Map(current);
      if (next.has(row.index)) next.delete(row.index);
      else next.set(row.index, row);
      return next;
    });

  const allOnPage = rows.length > 0 && rows.every((row) => selected.has(row.index));
  const someOnPage = rows.some((row) => selected.has(row.index));
  const toggleAll = () =>
    setSelected((current) => {
      const next = new Map(current);
      if (allOnPage) rows.forEach((row) => next.delete(row.index));
      else rows.forEach((row) => next.set(row.index, row));
      return next;
    });

  const show = (row: JobRow) => {
    if (row.kind === "image" && row.images.length) {
      setPreview({ title: `Ảnh #${row.index}`, images: row.images });
    } else if (row.video) {
      setPreview({ title: `Video #${row.index}`, video: row.video });
    } else {
      notify("Hàng này chưa có kết quả", "warning");
    }
  };

  const run = async (name: string, action: () => Promise<void>) => {
    setBusyAction(name);
    try {
      await action();
    } catch (error) {
      notifyError(error);
    } finally {
      setBusyAction(null);
    }
  };

  const retryErrors = () =>
    run("retry", async () => {
      const ok = await ask({
        message: "Chạy lại mọi job Lỗi / Bỏ qua trong khoảng thời gian đang lọc?",
        confirmLabel: "Thử lại",
        color: "blue",
      });
      if (!ok) return;
      const result = await api.post<{ queued: number }>("/ui-api/jobs/retry", {
        filter: {
          period: params.period,
          date_from: params.date_from,
          date_to: params.date_to,
          hour_from: params.hour_from,
          hour_to: params.hour_to,
          search: params.search,
        },
      });
      notify(`Đã xếp ${result.queued} job chạy lại`, "positive");
      refresh();
    });

  const rerunSelected = () =>
    run("rerun", async () => {
      if (!indexes.length) {
        notify("Hãy chọn ít nhất một hàng", "warning");
        return;
      }
      const result = await api.post<{ queued: number }>("/ui-api/jobs/retry", { indexes });
      notify(`Đã xếp ${result.queued} job chạy lại`, "positive");
      setSelected(new Map());
      refresh();
    });

  const previewSelected = () => {
    if (selected.size !== 1) {
      notify("Chọn đúng một kết quả để xem", "warning");
      return;
    }
    show([...selected.values()][0]);
  };

  const copyPrompts = (wanted: number[]) =>
    run("copy", async () => {
      if (!wanted.length) {
        notify("Hãy chọn ít nhất một hàng", "warning");
        return;
      }
      const result = await api.post<{ prompts: { index: number; prompt: string }[] }>("/ui-api/jobs/prompts", {
        indexes: wanted,
      });
      const texts = result.prompts.map((item) => item.prompt);
      if (!(await copyText(texts.join(COPY_SEPARATOR)))) {
        notify("Trình duyệt không cho copy; hãy thử lại", "negative");
      } else if (texts.length === 1) {
        notify(`Đã copy prompt #${result.prompts[0].index}`, "positive");
      } else {
        notify(`Đã copy ${texts.length} prompt (cách nhau bằng ---)`, "positive");
      }
    });

  const merge = () =>
    run("merge", async () => {
      const result = await api.post<{ name: string; url: string }>("/ui-api/jobs/merge", { indexes });
      notify(`Đã nối: ${result.name}`, "positive");
      setPreview({ title: "Video #đã nối", video: result.url });
    });

  const remove = () =>
    run("delete", async () => {
      if (!indexes.length) {
        notify("Hãy chọn kết quả cần xóa", "warning");
        return;
      }
      const ok = await ask({
        message: `Xóa ${indexes.length} kết quả đã chọn và file media tương ứng?`,
        confirmLabel: "Xóa",
      });
      if (!ok) return;
      const result = await api.post<{ removed: number; files: number }>("/ui-api/jobs/delete", { indexes });
      setSelected(new Map());
      notify(`Đã xóa ${result.removed} hàng và ${result.files} file`, "positive");
      refresh();
    });

  const first = total ? (page - 1) * pageSize + 1 : 0;
  const last = Math.min(total, page * pageSize);
  const statusOptions = (meta.data?.statuses ?? []).map((item) => ({ value: item.value, label: item.label }));

  return (
    <Stack gap="sm">
      {confirmElement}
      <Group gap="xs">
        <Button variant="outline" size="xs" leftSection={<IconRefresh size={16} />} onClick={retryErrors} loading={busyAction === "retry"}>
          Thử lại lỗi
        </Button>
        <Button variant="outline" size="xs" leftSection={<IconReplace size={16} />} onClick={rerunSelected} loading={busyAction === "rerun"}>
          Tạo lại đã chọn
        </Button>
        <Button variant="outline" size="xs" leftSection={<IconEye size={16} />} onClick={previewSelected}>
          Xem kết quả
        </Button>
        <Button variant="outline" size="xs" leftSection={<IconCopy size={16} />} onClick={() => copyPrompts(indexes.sort((a, b) => a - b))} loading={busyAction === "copy"}>
          Copy prompt
        </Button>
        <Button variant="outline" size="xs" leftSection={<IconMovie size={16} />} onClick={merge} loading={busyAction === "merge"}>
          Nối video
        </Button>
        <Tooltip label="Không thể xóa khi batch đang chạy" disabled={!running}>
          <Button
            variant="outline"
            color="red"
            size="xs"
            leftSection={<IconTrash size={16} />}
            onClick={remove}
            loading={busyAction === "delete"}
            disabled={running}
          >
            Xóa kết quả
          </Button>
        </Tooltip>
        {selected.size > 0 && (
          <Text size="sm" c="dimmed">
            Đã chọn {selected.size}{" "}
            <Text span c="blue" style={{ cursor: "pointer" }} onClick={() => setSelected(new Map())}>
              (bỏ chọn)
            </Text>
          </Text>
        )}
      </Group>

      <SimpleGrid cols={5} spacing="xs">
        {(stats.data?.counts ?? []).map((item) => (
          <Paper key={item.status} withBorder p="xs" radius="md">
            <Text size="xs" c="dimmed">
              {item.label}
            </Text>
            <Text fw={700} size="xl" c={mantineColor(item.color)}>
              {item.count}
            </Text>
          </Paper>
        ))}
      </SimpleGrid>
      <Text size="sm" c="dimmed">
        {stats.data?.success_text ?? ""}
      </Text>

      <Group gap="sm" align="flex-end" wrap="wrap">
        <Select
          label="Thời gian"
          data={meta.data?.periods ?? []}
          value={filters.period}
          onChange={(value) => value && setFilters((current) => ({ ...current, period: value }))}
          w={160}
          allowDeselect={false}
        />
        {filters.period === "custom" && (
          <DatePickerInput
            type="range"
            label="Từ ngày – đến ngày"
            valueFormat="DD/MM/YYYY"
            value={[filters.dateFrom, filters.dateTo]}
            onChange={([from, to]) =>
              setFilters((current) => ({
                ...current,
                dateFrom: from ? dayjs(from).format("YYYY-MM-DD") : null,
                dateTo: to ? dayjs(to).format("YYYY-MM-DD") : null,
              }))
            }
            allowSingleDateInRange
            w={240}
          />
        )}
        <div style={{ width: 220 }}>
          <Text size="sm" fw={500} mb={6}>
            Khung giờ {String(filters.hours[0]).padStart(2, "0")}:00–{String(filters.hours[1]).padStart(2, "0")}:00
          </Text>
          <RangeSlider
            min={0}
            max={24}
            step={1}
            minRange={1}
            value={filters.hours}
            onChangeEnd={(value) => setFilters((current) => ({ ...current, hours: value }))}
            label={(value) => `${String(value).padStart(2, "0")}:00`}
            marks={[{ value: 0 }, { value: 6 }, { value: 12 }, { value: 18 }, { value: 24 }]}
          />
        </div>
        <MultiSelect
          label="Trạng thái"
          data={statusOptions}
          value={filters.statuses}
          onChange={(value) => setFilters((current) => ({ ...current, statuses: value }))}
          placeholder="Tất cả"
          clearable
          w={220}
        />
        <TextInput
          label="Tìm"
          placeholder="Prompt, account, máy, #STT"
          leftSection={<IconSearch size={16} />}
          value={searchInput}
          onChange={(event) => setSearchInput(event.currentTarget.value)}
          w={220}
        />
        <Select label="Mỗi trang" data={PAGE_SIZES} value={size} onChange={(value) => value && setSize(value)} w={100} allowDeselect={false} />
      </Group>

      <Accordion variant="contained" chevronPosition="left">
        <Accordion.Item value="stats">
          <Accordion.Control icon={<IconChartBar size={16} />}>Thống kê theo ngày / giờ</Accordion.Control>
          <Accordion.Panel>
            <Stack gap="sm">
              <StatsTable label={stats.data?.bucket_label ?? "Ngày"} rows={stats.data?.buckets ?? []} />
              {(stats.data?.machines.length ?? 0) > 0 && <StatsTable label="Máy" rows={stats.data?.machines ?? []} />}
            </Stack>
          </Accordion.Panel>
        </Accordion.Item>
      </Accordion>

      <Card withBorder p={0}>
        <Table.ScrollContainer minWidth={1300} h="52vh" type="native">
          <Table stickyHeader striped highlightOnHover fz="sm" verticalSpacing={4}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox checked={allOnPage} indeterminate={someOnPage && !allOnPage} onChange={toggleAll} aria-label="Chọn cả trang" />
                </Table.Th>
                <Table.Th w={56}>STT</Table.Th>
                <Table.Th w={60} className="nowrap">Kết quả</Table.Th>
                <Table.Th>Loại</Table.Th>
                <Table.Th>Account</Table.Th>
                <Table.Th>Máy</Table.Th>
                <Table.Th className="nowrap" miw={120}>Trạng thái</Table.Th>
                <Table.Th className="nowrap">Muse ID</Table.Th>
                <Table.Th className="nowrap">Bắt đầu</Table.Th>
                <Table.Th className="nowrap">Kết thúc</Table.Th>
                <Table.Th>Model</Table.Th>
                <Table.Th>Ảnh tham chiếu</Table.Th>
                <Table.Th>Prompt</Table.Th>
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((row) => (
                <Table.Tr key={row.index} bg={selected.has(row.index) ? "var(--mantine-primary-color-0)" : undefined}>
                  <Table.Td>
                    <Checkbox checked={selected.has(row.index)} onChange={() => toggle(row)} aria-label={`Chọn #${row.index}`} />
                  </Table.Td>
                  <Table.Td>{row.index}</Table.Td>
                  <Table.Td>
                    {row.thumb ? (
                      <img className="thumb-cell" src={row.thumb} alt="" loading="lazy" onClick={() => show(row)} />
                    ) : (
                      <div className="thumb-cell" />
                    )}
                  </Table.Td>
                  <Table.Td>{row.kind_label}</Table.Td>
                  <Table.Td className="nowrap">{row.account}</Table.Td>
                  <Table.Td className="nowrap">{row.machine}</Table.Td>
                  <Table.Td>
                    <Badge color={mantineColor(row.status_color)} variant="filled" size="sm" maw="none" style={{ overflow: "visible" }}>
                      {row.status}
                    </Badge>
                    {row.error && (
                      <Text size="xs" c="red.7" lineClamp={3} maw={260} title={row.error}>
                        {row.error}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td className="nowrap">
                    <Tooltip
                      label={row.muse_thread ? `Mở đoạn chat Muse ${row.muse_thread} (cần đăng nhập đúng account)` : row.muse_id_full}
                      disabled={!row.muse_id_full}
                    >
                      {row.muse_thread ? (
                        <Anchor
                          size="sm"
                          href={`${meta.data?.muse.base_url ?? "https://muse.ai"}/thread/${encodeURIComponent(row.muse_thread)}`}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {row.muse_id}
                        </Anchor>
                      ) : (
                        <span>{row.muse_id}</span>
                      )}
                    </Tooltip>
                  </Table.Td>
                  <Table.Td className="nowrap">{row.started_at}</Table.Td>
                  <Table.Td className="nowrap">{row.finished_at}</Table.Td>
                  <Table.Td className="nowrap">{row.model}</Table.Td>
                  <Table.Td>
                    {row.reference_images.length ? (
                      <div className="ref-strip">
                        {row.reference_images.map((image, position) => (
                          <Tooltip key={`${image.label}-${position}`} label={image.label}>
                            <span className="ref-chip">
                              {image.url ? <img src={image.url} alt="" loading="lazy" /> : <IconPhoto size={18} />}
                              <span style={{ maxWidth: 86, overflow: "hidden", textOverflow: "ellipsis" }}>{image.label}</span>
                            </span>
                          </Tooltip>
                        ))}
                      </div>
                    ) : (
                      "—"
                    )}
                  </Table.Td>
                  <Table.Td style={{ minWidth: 260 }}>{row.prompt}</Table.Td>
                  <Table.Td>
                    <Group gap={2} wrap="nowrap" justify="flex-end">
                      <Tooltip label="Copy prompt">
                        <ActionIcon variant="subtle" onClick={() => copyPrompts([row.index])}>
                          <IconCopy size={16} />
                        </ActionIcon>
                      </Tooltip>
                      {(row.video || row.images.length > 0) && (
                        <Tooltip label="Xem kết quả">
                          <ActionIcon variant="subtle" onClick={() => show(row)}>
                            {row.kind === "image" ? <IconPhoto size={16} /> : <IconPlayerPlay size={16} />}
                          </ActionIcon>
                        </Tooltip>
                      )}
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
              {!rows.length && (
                <Table.Tr>
                  <Table.Td colSpan={14}>
                    <Text c="dimmed" ta="center" py="lg">
                      {jobs.isLoading ? "Đang tải…" : "Không có kết quả nào trong khoảng này"}
                    </Text>
                  </Table.Td>
                </Table.Tr>
              )}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </Card>
      <Group justify="space-between">
        <Text size="sm" c="dimmed">
          {total ? `Đang hiện ${first}–${last} / ${total} kết quả` : "0 kết quả"}
        </Text>
        <Pagination total={pages} value={page} onChange={setPage} size="sm" siblings={1} />
      </Group>
      <PreviewModal target={preview} onClose={() => setPreview(null)} />
    </Stack>
  );
}
