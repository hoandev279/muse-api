// Tab "Máy worker": duyệt máy cài MuseWorker.exe, xem tải và chỉnh số job mỗi máy
// (thay cho src/muse/ui/workers_panel.py).

import {
  Accordion,
  ActionIcon,
  Badge,
  Button,
  Card,
  Center,
  Code,
  Group,
  List,
  Loader,
  NumberInput,
  Stack,
  Switch,
  Table,
  Text,
  Tooltip,
} from "@mantine/core";
import type { NumberInputProps } from "@mantine/core";
import { IconCheck, IconHelpCircle, IconPlayerPause, IconPlayerPlay, IconTrash } from "@tabler/icons-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { ApiError, api } from "../api";
import { useConfirm } from "../components/Confirm";
import { notify, notifyError } from "../notify";

interface WorkerRow {
  id: string;
  name: string;
  status: string;
  status_color: string;
  running: number;
  max_jobs: number;
  approved: boolean;
  enabled: boolean;
  cpu: string;
  ram: string;
  commit: string;
  address: string;
  license: string;
  version: string;
  last_seen: string;
}

interface WorkersData {
  rows: WorkerRow[];
  summary: string;
  max_total: number;
  master_runs_jobs: boolean;
  public_url: string;
  max_jobs_limit: number;
  max_total_limit: number;
}

// Màu Quasar cũ (STATUS_COLORS ở workers_panel.py) -> màu Mantine.
const STATUS_COLORS: Record<string, string> = {
  green: "green",
  orange: "orange",
  blue: "blue",
  "amber-8": "yellow.8",
  "grey-6": "gray",
};

const PENDING_STATUS = "Chờ duyệt";

// Ô số chỉ gửi lên server khi rời ô hoặc bấm Enter; dữ liệu mới từ server không đè lúc đang gõ.
function CommitNumberInput({
  value,
  min,
  max,
  onCommit,
  ...rest
}: {
  value: number;
  min: number;
  max: number;
  onCommit: (value: number) => Promise<boolean>;
} & Omit<NumberInputProps, "value" | "onChange" | "onBlur" | "onFocus" | "onKeyDown" | "min" | "max">) {
  const [draft, setDraft] = useState<number | string>(value);
  const focused = useRef(false);

  useEffect(() => {
    if (!focused.current) setDraft(value);
  }, [value]);

  const commit = async () => {
    focused.current = false;
    const parsed = typeof draft === "number" ? draft : Number(draft);
    if (draft === "" || !Number.isFinite(parsed)) {
      setDraft(value);
      return;
    }
    const next = Math.min(max, Math.max(min, Math.round(parsed)));
    setDraft(next);
    if (next === value) return;
    if (!(await onCommit(next))) setDraft(value);
  };

  return (
    <NumberInput
      {...rest}
      value={draft}
      min={min}
      max={max}
      allowDecimal={false}
      allowNegative={false}
      clampBehavior="none"
      onChange={setDraft}
      onFocus={() => {
        focused.current = true;
      }}
      onBlur={() => void commit()}
      onKeyDown={(event) => {
        if (event.key === "Enter") event.currentTarget.blur();
      }}
    />
  );
}

function HelpText({ publicUrl }: { publicUrl: string }) {
  return (
    <Stack gap="xs">
      <List type="ordered" size="sm" spacing={4}>
        <List.Item>
          Chép <b>MuseWorker.exe</b> vào một thư mục trống trên máy Xeon rồi bấm đúp. Lần đầu nó tự cài chạy nền
          khi đăng nhập Windows và tải trình duyệt (cần mạng).
        </List.Item>
        <List.Item>
          Máy mới hiện ở bảng dưới với trạng thái <b>{PENDING_STATUS}</b> — bấm <b>Duyệt</b>.
        </List.Item>
        <List.Item>Chỉnh số job tối đa của từng máy ngay trong bảng (mặc định 30).</List.Item>
      </List>
      <Text size="sm">
        Máy worker kết nối tới <Code>{publicUrl || "https://muse-api..."}</Code> (sửa trong <Code>worker.toml</Code>{" "}
        cạnh file exe). Cookie và proxy chỉ nằm trong RAM của máy worker, không ghi ra đĩa — chỉ duyệt máy bạn tin.
      </Text>
    </Stack>
  );
}

export default function WorkersPage() {
  const client = useQueryClient();
  const [confirmElement, ask] = useConfirm();
  const [busy, setBusy] = useState<string | null>(null);
  const [masterPending, setMasterPending] = useState<boolean | null>(null);

  const query = useQuery({
    queryKey: ["workers"],
    queryFn: () => api.get<WorkersData>("/ui-api/workers"),
    staleTime: 0,
    retry: (count, error) => !(error instanceof ApiError && (error.status < 500 || error.status === 503)) && count < 2,
  });

  const refresh = () => client.invalidateQueries({ queryKey: ["workers"] });

  // Gọi API, báo lỗi nếu có, rồi xin lại bảng. Trả true nếu thành công.
  const call = async (request: () => Promise<unknown>, message?: string, tone: "positive" | "info" = "info") => {
    try {
      await request();
      if (message) notify(message, tone);
      return true;
    } catch (error) {
      notifyError(error);
      return false;
    } finally {
      await refresh();
    }
  };

  const rowAction = async (row: WorkerRow, request: () => Promise<unknown>, message?: string, tone?: "positive" | "info") => {
    setBusy(row.id);
    try {
      await call(request, message, tone);
    } finally {
      setBusy(null);
    }
  };

  const path = (row: WorkerRow) => `/ui-api/workers/${encodeURIComponent(row.id)}`;

  const approve = (row: WorkerRow) =>
    rowAction(
      row,
      () => api.post(`${path(row)}/approve`),
      "Đã duyệt — máy bắt đầu nhận job ở batch đang chạy hoặc batch sau",
      "positive",
    );

  const pause = (row: WorkerRow) =>
    rowAction(row, () => api.post(`${path(row)}/pause`), "Đã tạm dừng: job đang chạy trên máy này vẫn chạy nốt");

  const resume = (row: WorkerRow) => rowAction(row, () => api.post(`${path(row)}/resume`));

  const remove = async (row: WorkerRow) => {
    const ok = await ask({
      title: "Xoá máy worker",
      message: `Xoá máy ${row.name} khỏi danh sách? Muốn dùng lại phải duyệt lại.`,
      confirmLabel: "Xoá",
    });
    if (!ok) return;
    await rowAction(row, () => api.del(path(row)), "Đã xoá máy khỏi danh sách");
  };

  const setMaxJobs = (row: WorkerRow, value: number) =>
    call(() => api.put(`${path(row)}/max-jobs`, { value }));

  const setMaxTotal = (value: number) => call(() => api.put("/ui-api/workers-settings", { max_total: value }));

  const setMasterRunsJobs = async (value: boolean) => {
    setMasterPending(value);
    await call(() => api.put("/ui-api/workers-settings", { master_runs_jobs: value }));
    setMasterPending(null);
  };

  if (query.isPending) {
    return (
      <Center h={200}>
        <Loader />
      </Center>
    );
  }

  if (query.isError) {
    const error = query.error;
    if (error instanceof ApiError && error.status === 503) {
      return (
        <Text size="sm" c="dimmed">
          Chưa bật chạy nhiều máy.
        </Text>
      );
    }
    return (
      <Stack gap="xs" align="flex-start">
        <Text size="sm" c="red">
          {error instanceof Error ? error.message : String(error)}
        </Text>
        <Button size="xs" variant="default" onClick={() => void query.refetch()}>
          Thử lại
        </Button>
      </Stack>
    );
  }

  const data = query.data;
  const rows = data.rows;

  return (
    <Stack gap="md">
      {confirmElement}

      <Card withBorder padding="md">
        <Stack gap="sm">
          <Text fw={500}>{data.summary}</Text>
          <Group align="flex-end" gap="lg" wrap="wrap">
            <CommitNumberInput
              label="Giới hạn chung (mọi máy)"
              value={data.max_total}
              min={1}
              max={data.max_total_limit}
              onCommit={setMaxTotal}
              w={220}
            />
            <Switch
              label="Máy chủ cũng tạo video"
              checked={masterPending ?? data.master_runs_jobs}
              disabled={masterPending !== null}
              onChange={(event) => void setMasterRunsJobs(event.currentTarget.checked)}
              mb={8}
            />
          </Group>
          <Text size="xs" c="dimmed">
            Bật: máy chủ chạy tối đa "số job song song" ở tab Cấu hình. Tắt: máy chủ chỉ điều phối, mọi job chạy trên
            máy worker (bỏ qua account không có proxy). Muse không có link tải nên máy worker nào chạy job thì chính
            máy đó tải video rồi gửi file về máy chủ.
          </Text>
        </Stack>
      </Card>

      <Accordion variant="contained" chevronPosition="right">
        <Accordion.Item value="help">
          <Accordion.Control icon={<IconHelpCircle size={18} />}>Cách thêm máy worker</Accordion.Control>
          <Accordion.Panel>
            <HelpText publicUrl={data.public_url} />
          </Accordion.Panel>
        </Accordion.Item>
      </Accordion>

      {rows.length === 0 ? (
        <Text size="sm" c="dimmed">
          Chưa có máy worker nào kết nối.
        </Text>
      ) : (
        <Card withBorder padding={0}>
          <Table.ScrollContainer minWidth={1100}>
            <Table striped highlightOnHover verticalSpacing={6} fz="sm">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Máy</Table.Th>
                  <Table.Th>Trạng thái</Table.Th>
                  <Table.Th>Đang chạy / tối đa</Table.Th>
                  <Table.Th ta="right">CPU</Table.Th>
                  <Table.Th ta="right">RAM trống</Table.Th>
                  <Table.Th ta="right">Bộ nhớ ảo còn</Table.Th>
                  <Table.Th>IP</Table.Th>
                  <Table.Th>License</Table.Th>
                  <Table.Th>Phiên bản</Table.Th>
                  <Table.Th>Lần cuối thấy</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map((row) => {
                  const rowBusy = busy === row.id;
                  return (
                    <Table.Tr key={row.id}>
                      <Table.Td fw={500}>{row.name}</Table.Td>
                      <Table.Td>
                        <Badge color={STATUS_COLORS[row.status_color] ?? "gray"} variant="filled" tt="none">
                          {row.status}
                        </Badge>
                      </Table.Td>
                      <Table.Td>
                        <Group gap={6} wrap="nowrap">
                          <Text size="sm" className="nowrap">
                            {row.running} /
                          </Text>
                          <CommitNumberInput
                            aria-label="Số job tối đa"
                            size="xs"
                            w={76}
                            value={row.max_jobs}
                            min={1}
                            max={data.max_jobs_limit}
                            onCommit={(value) => setMaxJobs(row, value)}
                          />
                        </Group>
                      </Table.Td>
                      <Table.Td ta="right" className="nowrap">
                        {row.cpu}
                      </Table.Td>
                      <Table.Td ta="right" className="nowrap">
                        {row.ram}
                      </Table.Td>
                      <Table.Td ta="right" className="nowrap">
                        {row.commit}
                      </Table.Td>
                      <Table.Td className="nowrap">{row.address}</Table.Td>
                      <Table.Td>{row.license}</Table.Td>
                      <Table.Td>{row.version}</Table.Td>
                      <Table.Td className="nowrap">{row.last_seen}</Table.Td>
                      <Table.Td>
                        <Group gap={4} justify="flex-end" wrap="nowrap">
                          {!row.approved && (
                            <Button
                              size="xs"
                              leftSection={<IconCheck size={14} />}
                              loading={rowBusy}
                              onClick={() => void approve(row)}
                            >
                              Duyệt
                            </Button>
                          )}
                          {row.approved && row.enabled && (
                            <Tooltip label="Tạm dừng: không giao job mới cho máy này">
                              <ActionIcon
                                variant="subtle"
                                color="orange"
                                disabled={rowBusy}
                                onClick={() => void pause(row)}
                                aria-label="Tạm dừng"
                              >
                                <IconPlayerPause size={18} />
                              </ActionIcon>
                            </Tooltip>
                          )}
                          {row.approved && !row.enabled && (
                            <Tooltip label="Tiếp tục giao job">
                              <ActionIcon
                                variant="subtle"
                                color="green"
                                disabled={rowBusy}
                                onClick={() => void resume(row)}
                                aria-label="Tiếp tục"
                              >
                                <IconPlayerPlay size={18} />
                              </ActionIcon>
                            </Tooltip>
                          )}
                          <Tooltip label="Xoá máy khỏi danh sách (muốn dùng lại phải duyệt lại)">
                            <ActionIcon
                              variant="subtle"
                              color="gray"
                              disabled={rowBusy}
                              onClick={() => void remove(row)}
                              aria-label="Xoá"
                            >
                              <IconTrash size={18} />
                            </ActionIcon>
                          </Tooltip>
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </Card>
      )}
    </Stack>
  );
}
