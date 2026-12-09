// Tab "Proxy": pool proxy theo trang (lọc / sắp xếp ở server), thêm hàng loạt, kiểm tra
// sống/chết, bật/tắt, chuyển account sang proxy khác, xoá. URL có user/pass chỉ nằm ở server.

import {
  ActionIcon,
  Alert,
  Badge,
  Button,
  CloseButton,
  FileButton,
  Group,
  Pagination,
  Paper,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
  Textarea,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconArrowsLeftRight,
  IconBan,
  IconChevronDown,
  IconChevronUp,
  IconCircleCheck,
  IconFileText,
  IconNetwork,
  IconPlus,
  IconSearch,
  IconSelector,
  IconTrash,
} from "@tabler/icons-react";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";

import { ApiError, api, errorText, qs } from "../api";
import { useConfirm } from "../components/Confirm";
import { usePersistentState } from "../draft";
import { notify, notifyError } from "../notify";

// ---- dữ liệu từ /ui-api/proxies (src/muse/web/proxies_api.py) --------------------------------

interface ProxyRow {
  key: string;
  label: string;
  enabled: boolean;
  status: string;
  accounts: number;
  done: number;
  failed: number;
  rate: string;
  rate_value: number;
  check: string;
  check_ok: boolean | null;
  source: string;
}

interface ProxiesResponse {
  rows: ProxyRow[];
  total: number;
  summary: string;
  error: string;
  check_status: string;
  check_running: boolean;
}

type SortKey = "label" | "accounts" | "done" | "failed" | "rate";

interface SortState {
  key: SortKey | "";
  desc: boolean;
}

type Tone = "neutral" | "positive" | "warning" | "negative";

// ---- hằng số giống tab NiceGUI cũ ------------------------------------------------------------

const FILTER_ALL = "all";
const FILTERS = [
  { value: FILTER_ALL, label: "Tất cả" },
  { value: "enabled", label: "Đang dùng" },
  { value: "disabled", label: "Đã tắt" },
  { value: "bad", label: "Kiểm tra lỗi" },
  { value: "unused", label: "Chưa có account" },
];
const STATS_DAYS = 7;
const MAX_PROXY_FILE_BYTES = 2 * 1024 * 1024;
const PAGE_SIZES = ["20", "50", "100", "200"];
const DEFAULT_PAGE_SIZE = 50;
const TONE_COLORS: Record<Tone, string | undefined> = {
  neutral: undefined,
  positive: "green.8",
  warning: "orange.8",
  negative: "red.7",
};
const PLACEHOLDER =
  "Mỗi dòng một proxy, ví dụ:\n" +
  "host:port:user:pass\nuser:pass@host:port\nhttp://user:pass@host:port\n" +
  "socks5://user:pass@host:port";
const POOL_HINT =
  "Account chưa có proxy (nhập cookie không kèm proxy) tự nhận proxy đang bật có ít " +
  "account nhất. Proxy đã gán được giữ cố định cho account đó.";
const MOVE_WARNING =
  "Account sẽ đổi IP. Phần lớn account vẫn chạy tiếp, nhưng account có cookie gắn " +
  "chặt IP cũ có thể bị Muse đòi đăng nhập lại.";

// ---- tiện ích nhỏ --------------------------------------------------------------------------------

function nextSort(current: SortState, key: SortKey): SortState {
  if (current.key !== key) return { key, desc: false };
  if (!current.desc) return { key, desc: true };
  return { key: "", desc: false };
}

function SortableTh({
  label,
  sortKey,
  sort,
  onSort,
  align = "left",
}: {
  label: string;
  sortKey: SortKey;
  sort: SortState;
  onSort: (key: SortKey) => void;
  align?: "left" | "right";
}) {
  const active = sort.key === sortKey;
  const Icon = active ? (sort.desc ? IconChevronDown : IconChevronUp) : IconSelector;
  return (
    <Table.Th style={{ whiteSpace: "nowrap" }}>
      <UnstyledButton onClick={() => onSort(sortKey)} style={{ width: "100%" }}>
        <Group gap={4} wrap="nowrap" justify={align === "right" ? "flex-end" : "flex-start"}>
          <Text size="sm" fw={600} c={active ? "blue.7" : undefined}>
            {label}
          </Text>
          <Icon size={14} stroke={1.8} color={active ? "var(--mantine-primary-color-7)" : "var(--mantine-color-gray-5)"} />
        </Group>
      </UnstyledButton>
    </Table.Th>
  );
}

function checkColor(ok: boolean | null): string {
  if (ok === false) return "red.7";
  if (ok) return "green.8";
  return "dimmed";
}

function proxyPath(key: string): string {
  return `/ui-api/proxies/${encodeURIComponent(key)}`;
}

// ---- trang ---------------------------------------------------------------------------------------

export default function ProxiesPage() {
  const queryClient = useQueryClient();
  const [confirmElement, ask] = useConfirm();

  const [search, setSearch] = usePersistentState("proxies.search", "");
  const [filter, setFilter] = usePersistentState("proxies.filter", FILTER_ALL);
  const [pageSize, setPageSize] = usePersistentState("proxies.size", DEFAULT_PAGE_SIZE);
  const [sort, setSort] = usePersistentState<SortState>("proxies.sort", { key: "", desc: false });
  const [page, setPage] = usePersistentState("proxies.page", 1);
  const [debouncedSearch] = useDebouncedValue(search.trim(), 300);

  // Không nhớ vào sessionStorage: dòng proxy có user/pass.
  const [text, setText] = useState("");
  const [adding, setAdding] = useState(false);
  const [addStatus, setAddStatus] = useState<{ text: string; tone: Tone }>({ text: "", tone: "neutral" });
  const [startingCheck, setStartingCheck] = useState(false);
  // Hành động đang chạy trên một dòng: "check:<key>", "enable:<key>"...
  const [busy, setBusy] = useState<string | null>(null);
  const resetFileRef = useRef<() => void>(null);

  // Đổi bộ lọc / sắp xếp / số dòng: về trang 1 (không đụng trang đã nhớ lúc mở lại tab).
  const filterSignature = JSON.stringify([debouncedSearch, filter, pageSize, sort.key, sort.desc]);
  const lastSignature = useRef(filterSignature);
  useEffect(() => {
    if (lastSignature.current === filterSignature) return;
    lastSignature.current = filterSignature;
    setPage(1);
  }, [filterSignature, setPage]);

  const proxies = useQuery({
    queryKey: ["proxies", { search: debouncedSearch, filter, sort: sort.key, desc: sort.desc, page, size: pageSize }],
    queryFn: () =>
      api.get<ProxiesResponse>(
        `/ui-api/proxies${qs({
          search: debouncedSearch,
          filter,
          sort: sort.key,
          desc: sort.key ? sort.desc : undefined,
          page,
          size: pageSize,
        })}`,
      ),
    placeholderData: keepPreviousData,
  });
  const data = proxies.data;
  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const checkRunning = Boolean(data?.check_running);

  useEffect(() => {
    if (data && !proxies.isPlaceholderData && page > pages) setPage(pages);
  }, [data, proxies.isPlaceholderData, page, pages, setPage]);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["proxies"] });

  // ---- thêm proxy ----

  const addProxies = async (input: string, fromTextarea: boolean) => {
    if (!input.trim()) {
      setAddStatus({ text: "Chưa có dòng nào", tone: "neutral" });
      return;
    }
    setAdding(true);
    try {
      const result = await api.post<{ message: string; warning: boolean; added: number }>("/ui-api/proxies/add", {
        text: input,
      });
      setAddStatus({ text: result.message, tone: result.warning ? "warning" : "positive" });
      if (fromTextarea && result.added) setText("");
    } catch (error) {
      setAddStatus({ text: errorText(error), tone: "negative" });
    } finally {
      setAdding(false);
      refresh();
    }
  };

  const addFromFile = async (file: File | null) => {
    resetFileRef.current?.();
    if (!file) return;
    if (file.size > MAX_PROXY_FILE_BYTES) {
      setAddStatus({ text: "File quá lớn", tone: "negative" });
      return;
    }
    let content: string;
    try {
      content = await file.text();
    } catch (error) {
      setAddStatus({ text: errorText(error), tone: "negative" });
      return;
    }
    await addProxies(content, false);
  };

  // ---- kiểm tra ----

  const checkAll = async () => {
    setStartingCheck(true);
    try {
      await api.post<{ started: boolean; count?: number }>("/ui-api/proxies/check", {
        search: debouncedSearch,
        filter,
      });
    } catch (error) {
      notifyError(error);
    } finally {
      setStartingCheck(false);
      refresh();
    }
  };

  const runRowAction = async (id: string, action: () => Promise<void>) => {
    setBusy(id);
    try {
      await action();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) notify(error.message, "warning");
      else notifyError(error);
    } finally {
      setBusy(null);
      refresh();
    }
  };

  const checkOne = (row: ProxyRow) =>
    runRowAction(`check:${row.key}`, async () => {
      await api.post("/ui-api/proxies/check", { keys: [row.key] });
    });

  const setEnabled = (row: ProxyRow, enabled: boolean) =>
    runRowAction(`enabled:${row.key}`, async () => {
      await api.post(`${proxyPath(row.key)}/enabled`, { enabled });
    });

  const moveAccounts = async (row: ProxyRow) => {
    const confirmed = await ask({
      title: "Chuyển account",
      message: (
        <Stack gap="xs">
          <Text size="sm">
            Chuyển {row.accounts} account đang dùng {row.label} sang các proxy đang bật khác?
          </Text>
          <Text size="xs" c="orange.8">
            {MOVE_WARNING}
          </Text>
        </Stack>
      ),
      confirmLabel: "Chuyển",
      color: "blue",
    });
    if (!confirmed) return;
    await runRowAction(`move:${row.key}`, async () => {
      const result = await api.post<{ moved: number; message: string }>(`${proxyPath(row.key)}/move`);
      notify(result.message, result.moved > 0 ? "positive" : "warning");
    });
  };

  const removeProxy = (row: ProxyRow) =>
    runRowAction(`remove:${row.key}`, async () => {
      const result = await api.del<{ message: string }>(proxyPath(row.key));
      notify(result.message, "info");
    });

  const onSort = (key: SortKey) => setSort((current) => nextSort(current, key));

  const rows = data?.rows ?? [];
  const firstShown = total ? (page - 1) * pageSize + 1 : 0;
  const lastShown = Math.min(total, page * pageSize);

  return (
    <Stack gap="sm">
      {confirmElement}

      <Stack gap={2}>
        <Text fw={500}>{data?.summary ?? ""}</Text>
        <Text size="xs" c="dimmed">
          {POOL_HINT}
        </Text>
      </Stack>

      {data?.error && (
        <Alert color="red" variant="light" py="xs">
          {data.error}
        </Alert>
      )}
      {proxies.isError && (
        <Alert color="red" variant="light" py="xs">
          {errorText(proxies.error)}
        </Alert>
      )}

      <Paper withBorder radius="md" p="sm">
        <Text size="sm" fw={500} mb={6}>
          Thêm proxy
        </Text>
        <Textarea
          value={text}
          onChange={(event) => setText(event.currentTarget.value)}
          placeholder={PLACEHOLDER}
          autosize
          minRows={5}
          maxRows={14}
          styles={{ input: { fontFamily: "var(--mantine-font-family-monospace)", fontSize: 13 } }}
          spellCheck={false}
        />
        <Group gap="sm" mt="xs" wrap="wrap">
          <Button leftSection={<IconPlus size={16} />} loading={adding} onClick={() => void addProxies(text, true)}>
            Thêm vào pool
          </Button>
          <FileButton onChange={(file) => void addFromFile(file)} accept=".txt" resetRef={resetFileRef}>
            {(props) => (
              <Button {...props} variant="default" leftSection={<IconFileText size={16} />} disabled={adding}>
                hoặc chọn file .txt
              </Button>
            )}
          </FileButton>
        </Group>
        {addStatus.text && (
          <Text size="xs" mt={6} c={TONE_COLORS[addStatus.tone]} style={{ wordBreak: "break-word" }}>
            {addStatus.text}
          </Text>
        )}
      </Paper>

      <Group gap="sm" wrap="wrap" align="center">
        <TextInput
          placeholder="Tìm host"
          value={search}
          onChange={(event) => setSearch(event.currentTarget.value)}
          leftSection={<IconSearch size={16} />}
          rightSection={search ? <CloseButton size="sm" onClick={() => setSearch("")} aria-label="Xoá" /> : null}
          rightSectionPointerEvents="all"
          w={224}
          maw="100%"
        />
        <Select
          data={FILTERS}
          value={filter}
          onChange={(value) => setFilter(value ?? FILTER_ALL)}
          allowDeselect={false}
          w={176}
        />
        <Button
          variant="outline"
          leftSection={<IconNetwork size={16} />}
          disabled={checkRunning}
          loading={startingCheck}
          onClick={() => void checkAll()}
        >
          Kiểm tra tất cả
        </Button>
        {data?.check_status && (
          <Text size="xs" c="gray.7">
            {data.check_status}
          </Text>
        )}
      </Group>

      <Paper withBorder radius="md" style={{ overflow: "hidden" }}>
        <Table.ScrollContainer minWidth={1000} type="native">
          <Table
            striped
            highlightOnHover
            verticalSpacing={6}
            fz="sm"
            style={{ opacity: proxies.isPlaceholderData ? 0.6 : 1, transition: "opacity 120ms" }}
          >
            <Table.Thead>
              <Table.Tr>
                <SortableTh label="Proxy" sortKey="label" sort={sort} onSort={onSort} />
                <Table.Th style={{ whiteSpace: "nowrap" }}>Trạng thái</Table.Th>
                <SortableTh label="Account" sortKey="accounts" sort={sort} onSort={onSort} align="right" />
                <SortableTh label={`Xong (${STATS_DAYS} ngày)`} sortKey="done" sort={sort} onSort={onSort} align="right" />
                <SortableTh label="Lỗi" sortKey="failed" sort={sort} onSort={onSort} align="right" />
                <SortableTh label="Tỉ lệ xong" sortKey="rate" sort={sort} onSort={onSort} align="right" />
                <Table.Th style={{ whiteSpace: "nowrap" }}>Kiểm tra</Table.Th>
                <Table.Th style={{ whiteSpace: "nowrap" }}>Nguồn</Table.Th>
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((row) => (
                <Table.Tr key={row.key}>
                  <Table.Td ff="monospace" style={{ wordBreak: "break-all" }}>
                    {row.label}
                  </Table.Td>
                  <Table.Td>
                    <Badge color={row.enabled ? "green" : "gray"} variant="filled" radius="sm" style={{ textTransform: "none" }}>
                      {row.status}
                    </Badge>
                  </Table.Td>
                  <Table.Td ta="right">{row.accounts}</Table.Td>
                  <Table.Td ta="right">{row.done}</Table.Td>
                  <Table.Td ta="right">{row.failed}</Table.Td>
                  <Table.Td ta="right">{row.rate}</Table.Td>
                  <Table.Td>
                    <Text size="xs" c={checkColor(row.check_ok)}>
                      {row.check}
                    </Text>
                  </Table.Td>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>{row.source}</Table.Td>
                  <Table.Td>
                    <RowActions
                      row={row}
                      busy={busy}
                      checkRunning={checkRunning}
                      onCheck={() => void checkOne(row)}
                      onEnable={(enabled) => void setEnabled(row, enabled)}
                      onMove={() => void moveAccounts(row)}
                      onRemove={() => void removeProxy(row)}
                    />
                  </Table.Td>
                </Table.Tr>
              ))}
              {!rows.length && (
                <Table.Tr>
                  <Table.Td colSpan={9}>
                    <Text size="sm" c="dimmed" ta="center" py="md">
                      {proxies.isLoading ? "Đang tải…" : "Không có proxy nào"}
                    </Text>
                  </Table.Td>
                </Table.Tr>
              )}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </Paper>

      <Group justify="space-between" wrap="wrap" gap="sm">
        <Group gap="xs" wrap="nowrap">
          <Text size="xs" c="dimmed">
            Số dòng/trang
          </Text>
          <Select
            data={PAGE_SIZES}
            value={String(pageSize)}
            onChange={(value) => setPageSize(Number(value) || DEFAULT_PAGE_SIZE)}
            allowDeselect={false}
            size="xs"
            w={80}
          />
          <Text size="xs" c="dimmed">
            {total ? `${firstShown}–${lastShown} / ${total.toLocaleString("vi-VN")}` : ""}
          </Text>
        </Group>
        <Pagination total={pages} value={Math.min(page, pages)} onChange={setPage} size="sm" withEdges hideWithOnePage />
      </Group>
    </Stack>
  );
}

// ---- nút trên từng dòng ---------------------------------------------------------------------------

function RowAction({
  label,
  color,
  disabled = false,
  loading = false,
  onClick,
  children,
}: {
  label: string;
  color: string;
  disabled?: boolean;
  loading?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  // data-disabled thay cho disabled: nút tắt vẫn hiện tooltip giải thích vì sao.
  return (
    <Tooltip label={label} withArrow openDelay={200}>
      <ActionIcon
        variant="subtle"
        color={color}
        loading={loading}
        data-disabled={disabled || undefined}
        aria-label={label}
        onClick={(event) => {
          if (disabled) {
            event.preventDefault();
            return;
          }
          onClick();
        }}
      >
        {children}
      </ActionIcon>
    </Tooltip>
  );
}

function RowActions({
  row,
  busy,
  checkRunning,
  onCheck,
  onEnable,
  onMove,
  onRemove,
}: {
  row: ProxyRow;
  busy: string | null;
  checkRunning: boolean;
  onCheck: () => void;
  onEnable: (enabled: boolean) => void;
  onMove: () => void;
  onRemove: () => void;
}) {
  const rowBusy = busy !== null && busy.endsWith(`:${row.key}`);
  const isBusy = (action: string) => busy === `${action}:${row.key}`;
  const inUse = row.accounts > 0;
  return (
    <Group gap={2} wrap="nowrap" justify="flex-end">
      <RowAction
        label="Kiểm tra proxy này"
        color="gray"
        disabled={checkRunning || rowBusy}
        loading={isBusy("check")}
        onClick={onCheck}
      >
        <IconNetwork size={18} />
      </RowAction>
      {row.enabled ? (
        <RowAction
          label="Tắt: không gán account mới vào proxy này"
          color="orange"
          disabled={rowBusy}
          loading={isBusy("enabled")}
          onClick={() => onEnable(false)}
        >
          <IconBan size={18} />
        </RowAction>
      ) : (
        <RowAction label="Bật lại" color="green" disabled={rowBusy} loading={isBusy("enabled")} onClick={() => onEnable(true)}>
          <IconCircleCheck size={18} />
        </RowAction>
      )}
      {inUse && (
        <RowAction
          label="Chuyển các account đang dùng proxy này sang proxy khác"
          color="blue"
          disabled={rowBusy}
          loading={isBusy("move")}
          onClick={onMove}
        >
          <IconArrowsLeftRight size={18} />
        </RowAction>
      )}
      <RowAction
        label={inUse ? "Còn account dùng proxy này: chuyển account trước" : "Xoá khỏi pool"}
        color="gray"
        disabled={inUse || rowBusy}
        loading={isBusy("remove")}
        onClick={onRemove}
      >
        <IconTrash size={18} />
      </RowAction>
    </Group>
  );
}
