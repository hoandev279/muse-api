// Tab "Tài khoản": thẻ tổng hợp, nạp lại / account giả lập / lấy email, nhập file session,
// bảng account phân trang + sắp xếp ở server (chịu được vài nghìn account).

import {
  Alert,
  Badge,
  Box,
  Button,
  CloseButton,
  FileButton,
  Group,
  NumberInput,
  Pagination,
  Paper,
  Select,
  SimpleGrid,
  Stack,
  Table,
  Text,
  TextInput,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconAddressBook,
  IconLogout,
  IconChevronDown,
  IconChevronUp,
  IconCloudUpload,
  IconFlask,
  IconRefresh,
  IconSearch,
  IconSelector,
} from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import type { DragEvent, ReactNode } from "react";

import { ApiError, api, errorText, qs } from "../api";
import { usePersistentState } from "../draft";
import { notify, notifyError, notifyResult } from "../notify";
import { mantineColor } from "../types";

// ---- dữ liệu từ /ui-api/accounts (src/muse/web/accounts_api.py) ------------------------------

interface AccountRow {
  account: string;
  login_identity: string;
  used: number;
  quota: number;
  total: number;
  state: string;
  error: string;
  added_ts: number;
  added_label: string;
  cookie_label: string;
  state_label: string;
  state_color: string;
  // Muse không cho account này tạo video ở khu vực của nó: không nhận job video (ảnh vẫn nhận).
  video_blocked: boolean;
  video_blocked_at: string;
}

interface AccountsResponse {
  load_report: string;
  identity_status: string;
  identity_running: boolean;
  proxy_pool: string;
  demo: boolean;
  quota_per_day: number;
  rows: AccountRow[];
  total: number;
  remaining: number;
  tally: Record<string, number>;
  loaded: boolean;
}

interface ImportStatus {
  text: string;
  running: boolean;
  run_id: number;
  finished: boolean;
  clean: boolean;
  summary: string;
  total: number;
  errors: string[];
  more_errors: number;
}

type SortKey = "account" | "login_identity" | "added" | "used" | "total" | "state";

interface SortState {
  key: SortKey | "";
  desc: boolean;
}

// ---- hằng số giống tab NiceGUI cũ ------------------------------------------------------------

const FILTER_ALL = "all";
const STATE_OPTIONS = [
  { value: FILTER_ALL, label: "Tất cả trạng thái" },
  { value: "ready", label: "Sẵn sàng" },
  { value: "cooldown", label: "Tạm dừng quota" },
  { value: "expired", label: "Cookie hết hạn" },
  { value: "blocked", label: "Bị chặn" },
  { value: "video_blocked", label: "Khoá video (khu vực)" },
];
// Các thẻ là AccountState thật (mỗi account đúng một); "video_blocked" đếm chồng lên chúng.
const STATE_KEYS = ["ready", "cooldown", "expired", "blocked"];
const CARDS: { key: string; label: string; color?: string }[] = [
  { key: "total", label: "Tổng account" },
  { key: "ready", label: "Sẵn sàng", color: "green.8" },
  { key: "cooldown", label: "Tạm dừng quota", color: "orange.8" },
  { key: "expired", label: "Cookie hết hạn", color: "red.8" },
  { key: "blocked", label: "Bị chặn", color: "grape.8" },
  { key: "video_blocked", label: "Khoá video (khu vực)", color: "pink.8" },
  { key: "remaining", label: "Lượt khả dụng ước tính", color: "blue.8" },
];
const PAGE_SIZES = ["20", "50", "100", "200"];
const DEFAULT_PAGE_SIZE = 50;
const MAX_DEMO_ACCOUNTS = 5000;
const DEFAULT_DEMO_COUNT = 1000;
const SESSION_ACCEPT = ".json,.txt,.zip";
// Chia file tải lên thành nhiều lượt gửi: server giới hạn số phần của một form (1000).
const UPLOAD_CHUNK_FILES = 100;
const UPLOAD_CHUNK_BYTES = 64 * 1024 * 1024;
// Trạng thái đổi theo giờ (hết cooldown, sang ngày mới) không có sự kiện: hỏi lại thưa thưa.
const ACCOUNTS_REFETCH_MS = 60_000;

const CHECK_LOGOUT_TOOLTIP =
  "Mở Muse cho từng account đang rảnh (không gửi gì, không tốn lượt). Account nào Muse báo đã " +
  "đăng xuất (cookie hết hạn) thì xoá luôn cookie và account. Lỗi mạng tạm thời thì giữ lại.";
const IDENTITY_TOOLTIP =
  "Mở chat mới trên Muse cho từng tài khoản (không gửi gì, không tốn lượt) để đánh dấu " +
  "cookie đã bị đăng xuất. Muse không lộ email/SĐT nên cột đăng nhập vẫn trống.";
const QUOTA_HINT =
  "Quota/ngày là giới hạn app tự đặt — chưa biết hạn mức thật của Muse. Cột video chỉ đếm lượt " +
  "đã thành công; timeout không bị tính là đã dùng. Muse báo hết lượt thì app tự chuyển account. " +
  "Muse báo video không khả dụng ở khu vực của account thì app khoá video account đó (vẫn làm ảnh) " +
  "và chuyển job sang account khác.";

// ---- tiện ích nhỏ --------------------------------------------------------------------------------

function chunkFiles(files: File[]): File[][] {
  const chunks: File[][] = [];
  let current: File[] = [];
  let bytes = 0;
  for (const file of files) {
    if (current.length && (current.length >= UPLOAD_CHUNK_FILES || bytes + file.size > UPLOAD_CHUNK_BYTES)) {
      chunks.push(current);
      current = [];
      bytes = 0;
    }
    current.push(file);
    bytes += file.size;
  }
  if (current.length) chunks.push(current);
  return chunks;
}

function folderName(path: string | undefined): string {
  const parts = (path ?? "").split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || "sessions";
}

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
  align?: "left" | "center" | "right";
}) {
  const active = sort.key === sortKey;
  const Icon = active ? (sort.desc ? IconChevronDown : IconChevronUp) : IconSelector;
  const justify = align === "center" ? "center" : align === "right" ? "flex-end" : "flex-start";
  return (
    <Table.Th style={{ whiteSpace: "nowrap" }}>
      <UnstyledButton onClick={() => onSort(sortKey)} style={{ width: "100%" }}>
        <Group gap={4} wrap="nowrap" justify={justify}>
          <Text size="sm" fw={600} c={active ? "blue.7" : undefined}>
            {label}
          </Text>
          <Icon size={14} stroke={1.8} color={active ? "var(--mantine-primary-color-7)" : "var(--mantine-color-gray-5)"} />
        </Group>
      </UnstyledButton>
    </Table.Th>
  );
}

function ClearButton({ show, onClear }: { show: boolean; onClear: () => void }): ReactNode {
  return show ? <CloseButton size="sm" onClick={onClear} aria-label="Xoá" /> : null;
}

// ---- trang ---------------------------------------------------------------------------------------

export default function AccountsPage() {
  const queryClient = useQueryClient();

  const [search, setSearch] = usePersistentState("accounts.search", "");
  const [stateFilter, setStateFilter] = usePersistentState("accounts.state", FILTER_ALL);
  const [pageSize, setPageSize] = usePersistentState("accounts.size", DEFAULT_PAGE_SIZE);
  const [sort, setSort] = usePersistentState<SortState>("accounts.sort", { key: "", desc: false });
  const [page, setPage] = usePersistentState("accounts.page", 1);
  const [demoCount, setDemoCount] = usePersistentState<number | string>("accounts.demo-count", DEFAULT_DEMO_COUNT);
  const [debouncedSearch] = useDebouncedValue(search.trim(), 300);

  // Đổi bộ lọc / sắp xếp / số dòng: về trang 1 (không đụng trang đã nhớ lúc mở lại tab).
  const filterSignature = JSON.stringify([debouncedSearch, stateFilter, pageSize, sort.key, sort.desc]);
  const lastSignature = useRef(filterSignature);
  useEffect(() => {
    if (lastSignature.current === filterSignature) return;
    lastSignature.current = filterSignature;
    setPage(1);
  }, [filterSignature, setPage]);

  const accounts = useQuery({
    queryKey: ["accounts", { search: debouncedSearch, state: stateFilter, sort: sort.key, desc: sort.desc, page, size: pageSize }],
    queryFn: () =>
      api.get<AccountsResponse>(
        `/ui-api/accounts${qs({
          search: debouncedSearch,
          state: stateFilter,
          sort: sort.key,
          desc: sort.key ? sort.desc : undefined,
          page,
          size: pageSize,
        })}`,
      ),
    placeholderData: keepPreviousData,
    refetchInterval: ACCOUNTS_REFETCH_MS,
  });
  const data = accounts.data;
  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / pageSize));

  // Bộ lọc làm danh sách ngắn lại (hoặc account bị xoá): đừng đứng ở trang không còn.
  useEffect(() => {
    if (data && !accounts.isPlaceholderData && page > pages) setPage(pages);
  }, [data, accounts.isPlaceholderData, page, pages, setPage]);

  // Tên thư mục session cho dòng hướng dẫn (key riêng, không đụng cache của tab Cấu hình).
  const sessionsDir = useQuery({
    queryKey: ["settings", "sessions-dir"],
    queryFn: async () => folderName((await api.get<{ dirs?: { sessions?: string } }>("/ui-api/settings")).dirs?.sessions),
    staleTime: Infinity,
  });

  const invalidateAccounts = () => {
    queryClient.invalidateQueries({ queryKey: ["accounts"] });
    queryClient.invalidateQueries({ queryKey: ["runtime"] });
  };

  const warnOrError = (error: unknown) => {
    if (error instanceof ApiError && error.status === 409) notify(error.message, "warning");
    else notifyError(error);
  };

  const reload = useMutation({
    mutationFn: () => api.post<{ message: string; type: string }>("/ui-api/accounts/reload"),
    onSuccess: (result) => notifyResult(result),
    onError: warnOrError,
    onSettled: invalidateAccounts,
  });

  const checkLogout = useMutation({
    mutationFn: () => api.post<{ message: string; type: string }>("/ui-api/accounts/check-logout"),
    onSuccess: (result) => notifyResult(result),
    onError: warnOrError,
    onSettled: invalidateAccounts,
  });

  const demo = useMutation({
    mutationFn: (count: number) => api.post<{ message: string }>("/ui-api/accounts/demo", { count }),
    onSuccess: (result) => notify(result.message, "positive"),
    onError: warnOrError,
    onSettled: invalidateAccounts,
  });

  const identity = useMutation({
    mutationFn: () => api.post<{ started: boolean; message?: string }>("/ui-api/accounts/identity-sweep"),
    onSuccess: (result) => {
      if (!result.started) notify(result.message || "Đang chạy rồi", "warning");
    },
    onError: notifyError,
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });

  const videoLock = useMutation({
    mutationFn: (body: { account: string; blocked: boolean }) =>
      api.post<{ message: string }>("/ui-api/accounts/video-lock", body),
    onSuccess: (result) => notify(result.message, "positive"),
    onError: notifyError,
    onSettled: invalidateAccounts,
  });

  const identityRunning = Boolean(data?.identity_running) || identity.isPending;

  const startDemo = () => {
    const count = Math.round(Number(demoCount) || 1);
    demo.mutate(Math.min(MAX_DEMO_ACCOUNTS, Math.max(1, count)));
  };

  const onSort = (key: SortKey) => setSort((current) => nextSort(current, key));

  const tally = data?.tally ?? {};
  const cardValue = (key: string): number => {
    if (!data?.loaded) return 0;
    if (key === "total") return STATE_KEYS.reduce((sum, state) => sum + (tally[state] ?? 0), 0);
    if (key === "remaining") return data.remaining;
    return tally[key] ?? 0;
  };

  const rows = data?.rows ?? [];
  const firstShown = total ? (page - 1) * pageSize + 1 : 0;
  const lastShown = Math.min(total, page * pageSize);

  return (
    <Stack gap="sm">
      <SimpleGrid cols={{ base: 2, xs: 4, md: 7 }} spacing="sm">
        {CARDS.map((card) => (
          <Paper key={card.key} withBorder radius="md" py="sm" px="xs">
            <Text size="xs" c="dimmed" ta="center">
              {card.label}
            </Text>
            <Text fz={26} fw={600} ta="center" c={card.color} lh={1.3}>
              {cardValue(card.key).toLocaleString("vi-VN")}
            </Text>
          </Paper>
        ))}
      </SimpleGrid>

      <Group gap="sm" wrap="wrap" align="center">
        <TextInput
          placeholder="Lọc theo account / email..."
          value={search}
          onChange={(event) => setSearch(event.currentTarget.value)}
          leftSection={<IconSearch size={16} />}
          rightSection={<ClearButton show={Boolean(search)} onClear={() => setSearch("")} />}
          rightSectionPointerEvents="all"
          w={288}
          maw="100%"
        />
        <Select
          data={STATE_OPTIONS}
          value={stateFilter}
          onChange={(value) => setStateFilter(value ?? FILTER_ALL)}
          allowDeselect={false}
          w={208}
        />
        <Button
          variant="outline"
          leftSection={<IconRefresh size={16} />}
          loading={reload.isPending}
          onClick={() => reload.mutate()}
        >
          Nạp lại từ thư mục
        </Button>
        <Tooltip label={CHECK_LOGOUT_TOOLTIP} multiline w={320} withArrow>
          <Button
            variant="outline"
            color="red"
            leftSection={<IconLogout size={16} />}
            loading={checkLogout.isPending}
            onClick={() => {
              if (window.confirm("Kiểm tra mọi account đang rảnh và XOÁ cookie của account đã bị Muse đăng xuất?")) {
                checkLogout.mutate();
              }
            }}
          >
            Kiểm tra &amp; xoá account bị đăng xuất
          </Button>
        </Tooltip>
        <Group gap={6} wrap="nowrap">
          <NumberInput
            value={demoCount}
            onChange={setDemoCount}
            min={1}
            max={MAX_DEMO_ACCOUNTS}
            allowDecimal={false}
            allowNegative={false}
            clampBehavior="strict"
            w={104}
            aria-label="Số account giả lập"
          />
          <Button variant="outline" leftSection={<IconFlask size={16} />} loading={demo.isPending} onClick={startDemo}>
            Account giả lập
          </Button>
        </Group>
        <Tooltip label={IDENTITY_TOOLTIP} multiline w={320} withArrow>
          <Button
            variant="outline"
            leftSection={<IconAddressBook size={16} />}
            data-disabled={identityRunning || undefined}
            loading={identity.isPending}
            onClick={(event) => {
              if (identityRunning) {
                event.preventDefault();
                return;
              }
              identity.mutate();
            }}
          >
            Lấy email & kiểm tra đăng nhập
          </Button>
        </Tooltip>
        {data?.load_report && (
          <Text size="sm" c="dimmed">
            {data.load_report}
          </Text>
        )}
      </Group>

      <Stack gap={2}>
        {data?.identity_status && (
          <Text size="xs" c="gray.7">
            {data.identity_status}
          </Text>
        )}
        {data?.proxy_pool && (
          <Text size="xs" c="gray.7">
            {data.proxy_pool}
          </Text>
        )}
        <Text size="xs" c="dimmed">
          {QUOTA_HINT}
        </Text>
      </Stack>

      <ImportCard sessionsDir={sessionsDir.data ?? "sessions"} />

      {accounts.isError && (
        <Alert color="red" variant="light" py="xs">
          {errorText(accounts.error)}
        </Alert>
      )}

      <Text size="xs" c="dimmed">
        {!data ? "" : data.loaded ? `Hiện ${total.toLocaleString("vi-VN")} account khớp bộ lọc` : "Chưa nạp account nào"}
      </Text>

      <Paper withBorder radius="md" style={{ overflow: "hidden" }}>
        <Table.ScrollContainer minWidth={960} type="native">
          <Table
            striped
            highlightOnHover
            verticalSpacing={6}
            fz="sm"
            style={{ opacity: accounts.isPlaceholderData ? 0.6 : 1, transition: "opacity 120ms" }}
          >
            <Table.Thead>
              <Table.Tr>
                <SortableTh label="Account ID" sortKey="account" sort={sort} onSort={onSort} />
                <SortableTh label="Email / tài khoản đăng nhập" sortKey="login_identity" sort={sort} onSort={onSort} />
                <SortableTh label="Thêm vào hệ thống" sortKey="added" sort={sort} onSort={onSort} />
                <SortableTh label="Video đã xác nhận hôm nay" sortKey="used" sort={sort} onSort={onSort} align="center" />
                <SortableTh label="Tổng hôm nay" sortKey="total" sort={sort} onSort={onSort} align="center" />
                <SortableTh label="Trạng thái" sortKey="state" sort={sort} onSort={onSort} />
                <Table.Th style={{ whiteSpace: "nowrap" }}>Lỗi gần nhất</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((row) => (
                <AccountTableRow
                  key={row.account}
                  row={row}
                  unlocking={videoLock.isPending && videoLock.variables?.account === row.account}
                  onUnlock={() => videoLock.mutate({ account: row.account, blocked: false })}
                />
              ))}
              {!rows.length && (
                <Table.Tr>
                  <Table.Td colSpan={7}>
                    <Text size="sm" c="dimmed" ta="center" py="md">
                      {accounts.isLoading ? "Đang tải…" : "Không có account nào"}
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

function AccountTableRow({
  row,
  unlocking,
  onUnlock,
}: {
  row: AccountRow;
  unlocking: boolean;
  onUnlock: () => void;
}) {
  return (
    <Table.Tr>
      <Table.Td style={{ wordBreak: "break-all" }}>{row.account}</Table.Td>
      <Table.Td style={{ wordBreak: "break-all" }}>{row.login_identity}</Table.Td>
      <Table.Td style={{ whiteSpace: "nowrap" }}>
        <div>{row.added_label}</div>
        {row.cookie_label && (
          <Text size="xs" c="dimmed">
            cookie mới: {row.cookie_label}
          </Text>
        )}
      </Table.Td>
      <Table.Td ta="center">
        <Badge color={row.used >= row.quota ? "orange" : "green"} variant="filled" radius="sm">
          {row.used}/{row.quota}
        </Badge>
      </Table.Td>
      <Table.Td ta="center">{row.total}</Table.Td>
      <Table.Td>
        <Badge color={mantineColor(row.state_color)} variant="outline" radius="sm" style={{ textTransform: "none" }}>
          {row.state_label}
        </Badge>
        {row.state === "expired" && (
          <Text size="xs" c={row.login_identity ? "red.8" : "dimmed"} mt={2}>
            {row.login_identity
              ? `Đăng nhập lại: ${row.login_identity}`
              : "Không rõ email (chưa lấy kịp lúc cookie còn sống)"}
          </Text>
        )}
        {row.video_blocked && (
          <Group gap={6} mt={4} wrap="nowrap">
            <Tooltip
              label="Muse không cho account này tạo video ở quốc gia/khu vực của nó. Không nhận job video; job ảnh vẫn chạy."
              multiline
              w={280}
              withArrow
            >
              <Badge color="pink" variant="filled" radius="sm" style={{ textTransform: "none" }}>
                Khoá video
              </Badge>
            </Tooltip>
            <Button size="compact-xs" variant="subtle" color="pink" loading={unlocking} onClick={onUnlock}>
              Mở khoá
            </Button>
          </Group>
        )}
      </Table.Td>
      <Table.Td>
        <Text size="xs" c={row.error ? "red.8" : undefined} maw={420} style={{ wordBreak: "break-word" }}>
          {row.error}
        </Text>
      </Table.Td>
    </Table.Tr>
  );
}

// ---- nhập file session ---------------------------------------------------------------------------

function ImportCard({ sessionsDir }: { sessionsDir: string }) {
  const queryClient = useQueryClient();
  const [uploading, setUploading] = useState(false);
  const [dragging, setDragging] = useState(false);
  const resetRef = useRef<() => void>(null);

  // Luôn hỏi lại khi mở tab: dữ liệu cache có thể là đợt đang chạy lúc rời tab.
  const status = useQuery({
    queryKey: ["import-status"],
    queryFn: () => api.get<ImportStatus>("/ui-api/accounts/import-status"),
    refetchOnMount: "always",
  });

  // Một thông báo cho mỗi đợt nhập xong; đợt đã xong trước khi mở trang thì không báo lại.
  const notifiedRun = useRef<number | null>(null);
  const current = status.data;
  const fetchedAfterMount = status.isFetchedAfterMount;
  useEffect(() => {
    if (!current || !fetchedAfterMount) return;
    if (notifiedRun.current === null) {
      notifiedRun.current = current.finished ? current.run_id : 0;
      return;
    }
    if (current.finished && current.run_id && current.run_id !== notifiedRun.current) {
      notifiedRun.current = current.run_id;
      notify(`Nhập xong ${current.summary}`, current.clean ? "positive" : "warning");
    }
  }, [current, fetchedAfterMount]);

  const upload = async (files: File[]) => {
    resetRef.current?.();
    if (!files.length) return;
    setUploading(true);
    try {
      for (const chunk of chunkFiles(files)) {
        const form = new FormData();
        for (const file of chunk) form.append("files", file, file.name);
        const result = await api.post<ImportStatus>("/ui-api/accounts/import", form);
        queryClient.setQueryData(["import-status"], result);
      }
    } catch (error) {
      notifyError(error);
    } finally {
      setUploading(false);
      queryClient.invalidateQueries({ queryKey: ["import-status"] });
    }
  };

  const onDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    if (!dragging) setDragging(true);
  };

  const onDragLeave = (event: DragEvent<HTMLDivElement>) => {
    const next = event.relatedTarget as Node | null;
    if (next && event.currentTarget.contains(next)) return;
    setDragging(false);
  };

  const onDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    void upload(Array.from(event.dataTransfer.files));
  };

  const tone = !current ? undefined : !current.finished ? "gray.7" : current.clean ? "green.8" : "orange.8";
  const errorLines = current
    ? current.errors.join("\n") + (current.more_errors > 0 ? `\n…và ${current.more_errors} file lỗi khác` : "")
    : "";

  return (
    <Paper withBorder radius="md" p="sm" onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
      <Text size="sm" fw={500}>
        Nhập file session từ extension
      </Text>
      <Text size="xs" c="dimmed">
        Kéo file .json / .txt (cookies.txt hoặc chuỗi cookie) / .zip vào đây — file hợp lệ sẽ được chép vào{" "}
        {sessionsDir}/ rồi nạp ngay.
      </Text>
      <Box
        mt="xs"
        p="sm"
        style={{
          border: `1px dashed ${dragging ? "var(--mantine-primary-color-5)" : "var(--mantine-color-gray-4)"}`,
          borderRadius: "var(--mantine-radius-md)",
          background: dragging ? "var(--mantine-primary-color-0)" : "var(--mantine-color-gray-0)",
          transition: "background 120ms, border-color 120ms",
        }}
      >
        <Group gap="sm" justify="center" wrap="wrap">
          <IconCloudUpload size={22} color={dragging ? "var(--mantine-primary-color-6)" : "var(--mantine-color-gray-6)"} />
          <Text size="sm" c="dimmed">
            {dragging ? "Thả file vào đây" : "Kéo thả nhiều file vào đây hoặc"}
          </Text>
          <FileButton onChange={(files) => void upload(files)} accept={SESSION_ACCEPT} multiple resetRef={resetRef}>
            {(props) => (
              <Button {...props} size="xs" variant="light" loading={uploading}>
                Chọn file session
              </Button>
            )}
          </FileButton>
        </Group>
      </Box>
      {current?.text && (
        <Text size="xs" mt={6} c={tone}>
          {current.text}
        </Text>
      )}
      {errorLines && (
        <Text size="xs" c="red.7" style={{ whiteSpace: "pre-line" }}>
          {errorLines}
        </Text>
      )}
    </Paper>
  );
}
