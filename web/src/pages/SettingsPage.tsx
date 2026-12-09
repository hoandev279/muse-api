// Tab "Cấu hình": chỉnh config.toml, key CloakBrowser, tài khoản đăng nhập giao diện
// (thay cho src/muse/ui/settings_panel.py).

import {
  Autocomplete,
  Badge,
  Button,
  Card,
  Center,
  CloseButton,
  Group,
  Loader,
  Modal,
  NumberInput,
  PasswordInput,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  TextInput,
  Textarea,
  defaultOptionsFilter,
  isOptionsGroup,
} from "@mantine/core";
import type { OptionsFilter, TextInputProps } from "@mantine/core";
import {
  IconBolt,
  IconBrandTelegram,
  IconCloudDownload,
  IconCopy,
  IconDeviceFloppy,
  IconKey,
  IconPassword,
  IconTrash,
  IconUser,
  IconSearch,
  IconSend,
  IconUserPlus,
} from "@tabler/icons-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import { ApiError, api, errorText } from "../api";
import { useConfirm } from "../components/Confirm";
import { notify, notifyError, notifyResult } from "../notify";

// ---- dữ liệu từ /ui-api/settings (src/muse/web/settings_api.py) ----------------------

interface SettingsValues {
  base_url: string;
  per_day: number;
  reset_hour: number;
  timezone: string;
  concurrency: number;
  per_account: number;
  poll_interval: number;
  poll_timeout: number;
  max_retries: number;
  proxy: string;
  timeout: number;
  verify_tls: boolean;
  session_api_url: string;
  session_api_count: number;
  session_api_refresh: number;
  api_enabled: boolean;
  api_host: string;
  api_port: number;
  api_public_url: string;
  client_mode: string;
  headless: boolean;
  humanize: boolean;
  geoip: boolean;
  video_template: string;
  image_template: string;
  reference_hint: string;
  max_nudges: number;
  telegram_chat_id: string;
  telegram_streak: number;
  telegram_repeat: number;
}

interface SettingsOptions {
  timezones: string[];
  api_hosts: Record<string, string>;
  client_modes: Record<string, string>;
  max_quota_per_day: number;
  max_concurrency: number;
  max_per_account: number;
  max_retries: number;
  min_api_key_length: number;
  min_refresh_minutes: number;
  max_refresh_minutes: number;
  min_password_length: number;
  max_nudges: number;
  template_fields: string[];
  telegram_streak: [number, number];
  telegram_repeat: [number, number];
}

interface LicenseInfo {
  configured: boolean;
  masked_key: string;
  text: string;
}

interface SettingsData {
  values: SettingsValues;
  secrets: { session_api_key: string; api_key: string; telegram_bot_token: string };
  telegram: { enabled: boolean; text: string; token_from_env: boolean };
  options: SettingsOptions;
  api_status: string;
  ui_public_url: string;
  dirs: { sessions: string; output: string };
  license: LicenseInfo;
}

interface LicenseResult {
  type?: string;
  message: string;
  license: LicenseInfo;
}

interface UserRow {
  username: string;
  created_at: string;
  is_me: boolean;
}

interface UsersData {
  me: string;
  users: UserRow[];
}

type Tone = "positive" | "warning" | "negative" | "info";

// Ô số khi đang gõ có thể là chuỗi (trống / dở dang) — kiểm tra lúc bấm Lưu.
type NumberKey = {
  [K in keyof SettingsValues]: SettingsValues[K] extends number ? K : never;
}[keyof SettingsValues];

type Form = {
  [K in keyof SettingsValues]: SettingsValues[K] extends number ? number | string : SettingsValues[K];
} & {
  // Trống = giữ nguyên key đang có (server không gửi key cũ xuống trang).
  session_api_key: string;
  api_key: string;
  // Trống = giữ token Telegram đang có; telegram_clear_token = xoá hẳn.
  telegram_bot_token: string;
  telegram_clear_token: boolean;
};

interface NumberSpec {
  label: string;
  min: number;
  max?: number;
  step?: number;
  integer: boolean;
}

function numberSpecs(options: SettingsOptions): Record<NumberKey, NumberSpec> {
  return {
    per_day: { label: "Video/ngày mỗi account", min: 1, max: options.max_quota_per_day, integer: true },
    reset_hour: { label: "Giờ reset quota", min: 0, max: 23, integer: true },
    concurrency: { label: "Số luồng", min: 1, max: options.max_concurrency, integer: true },
    per_account: { label: "Job song song mỗi account", min: 1, max: options.max_per_account, integer: true },
    poll_interval: { label: "Nhịp poll (giây)", min: 0.5, step: 0.5, integer: false },
    poll_timeout: { label: "Hết hạn chờ (giây)", min: 10, step: 30, integer: false },
    max_retries: { label: "Số lần thử lại", min: 0, max: options.max_retries, integer: true },
    timeout: { label: "Timeout (giây)", min: 1, step: 5, integer: false },
    session_api_count: { label: "Số lần gọi mỗi lần nạp", min: 1, max: 50, integer: true },
    session_api_refresh: {
      label: `Tự nạp lại mỗi (phút, 0 = tắt, ${options.min_refresh_minutes}–${options.max_refresh_minutes})`,
      min: 0,
      max: options.max_refresh_minutes,
      integer: true,
    },
    api_port: { label: "Cổng", min: 1, max: 65535, integer: true },
    max_nudges: { label: "Nhắn thúc tối đa (lần)", min: 0, max: options.max_nudges, integer: true },
    telegram_streak: {
      label: "Báo khi một máy lỗi liên tiếp (lần)",
      min: options.telegram_streak[0],
      max: options.telegram_streak[1],
      integer: true,
    },
    telegram_repeat: {
      label: "Còn lỗi thì nhắc lại sau (phút)",
      min: options.telegram_repeat[0],
      max: options.telegram_repeat[1],
      integer: true,
    },
  };
}

const NUMBER_KEYS: NumberKey[] = [
  "per_day",
  "reset_hour",
  "concurrency",
  "per_account",
  "poll_interval",
  "poll_timeout",
  "max_retries",
  "timeout",
  "session_api_count",
  "session_api_refresh",
  "api_port",
  "max_nudges",
  "telegram_streak",
  "telegram_repeat",
];

const RESET_HOURS = Array.from({ length: 24 }, (_, hour) => ({
  value: String(hour),
  label: `${String(hour).padStart(2, "0")}:00`,
}));

const TONE_COLORS: Record<Tone, string> = {
  positive: "green.7",
  warning: "orange.7",
  negative: "red.6",
  info: "dimmed",
};

function toneOf(type: string | undefined): Tone {
  return type === "positive" || type === "warning" || type === "negative" ? type : "info";
}

function toForm(values: SettingsValues): Form {
  return { ...values, session_api_key: "", api_key: "", telegram_bot_token: "", telegram_clear_token: false };
}

function toNumber(raw: number | string): number {
  if (typeof raw === "number") return raw;
  return raw.trim() === "" ? Number.NaN : Number(raw);
}

// Dựng body cho PUT /ui-api/settings; trả chuỗi lỗi nếu ô nào không hợp lệ.
function buildBody(form: Form, data: SettingsData, save: boolean): Record<string, unknown> | string {
  const specs = numberSpecs(data.options);
  const numbers = {} as Record<NumberKey, number>;
  for (const key of NUMBER_KEYS) {
    const spec = specs[key];
    const value = toNumber(form[key]);
    if (!Number.isFinite(value)) return `${spec.label}: chưa nhập số`;
    if (spec.integer && !Number.isInteger(value)) return `${spec.label}: phải là số nguyên`;
    if (value < spec.min || (spec.max !== undefined && value > spec.max)) {
      return spec.max !== undefined
        ? `${spec.label}: phải từ ${spec.min} đến ${spec.max}`
        : `${spec.label}: phải từ ${spec.min} trở lên`;
    }
    numbers[key] = value;
  }
  const { min_refresh_minutes: minRefresh, max_refresh_minutes: maxRefresh } = data.options;
  if (numbers.session_api_refresh !== 0 && numbers.session_api_refresh < minRefresh) {
    return `Tự nạp lại: 0 (tắt) hoặc từ ${minRefresh} đến ${maxRefresh} phút`;
  }
  if (numbers.poll_timeout <= numbers.poll_interval) return "Hết hạn chờ phải lớn hơn nhịp poll";
  if (!form.timezone.trim()) return "Chưa chọn múi giờ";
  if (!form.api_host.trim()) return "Chưa chọn ai được gọi API";
  for (const [label, value] of [
    ["Câu nhắn video", form.video_template],
    ["Câu nhắn ảnh", form.image_template],
  ] as const) {
    const problem = templateProblem(value, data.options.template_fields, true);
    if (problem) return `${label}: ${problem}`;
  }
  const hintProblem = templateProblem(form.reference_hint, ["count"], false);
  if (hintProblem) return `Câu báo ảnh tham chiếu: ${hintProblem}`;
  const telegramToken = form.telegram_bot_token.trim();
  if (telegramToken && !TELEGRAM_TOKEN_RE.test(telegramToken)) return "Bot token Telegram không đúng dạng <số>:<mã> của @BotFather";
  const chatId = form.telegram_chat_id.trim();
  if (chatId && !TELEGRAM_CHAT_RE.test(chatId)) return "chat_id Telegram phải là số (vd -1001234567890) hoặc @tên_kênh";
  const apiKey = form.api_key.trim();
  if (apiKey && apiKey.length < data.options.min_api_key_length) {
    return `API key phải dài ít nhất ${data.options.min_api_key_length} ký tự`;
  }
  return {
    save,
    base_url: form.base_url,
    per_day: numbers.per_day,
    reset_hour: numbers.reset_hour,
    timezone: form.timezone.trim(),
    concurrency: numbers.concurrency,
    per_account: numbers.per_account,
    poll_interval: numbers.poll_interval,
    poll_timeout: numbers.poll_timeout,
    max_retries: numbers.max_retries,
    proxy: form.proxy,
    timeout: numbers.timeout,
    verify_tls: form.verify_tls,
    session_api_url: form.session_api_url,
    session_api_key: form.session_api_key.trim() ? form.session_api_key : null,
    session_api_count: numbers.session_api_count,
    session_api_refresh: numbers.session_api_refresh,
    api_enabled: form.api_enabled,
    api_host: form.api_host.trim(),
    api_port: numbers.api_port,
    api_public_url: form.api_public_url,
    api_key: apiKey ? form.api_key : null,
    client_mode: form.client_mode,
    headless: form.headless,
    humanize: form.humanize,
    geoip: form.geoip,
    video_template: form.video_template,
    image_template: form.image_template,
    reference_hint: form.reference_hint,
    max_nudges: numbers.max_nudges,
    telegram_bot_token: form.telegram_clear_token ? "" : telegramToken || null,
    telegram_chat_id: chatId,
    telegram_streak: numbers.telegram_streak,
    telegram_repeat: numbers.telegram_repeat,
  };
}

const TELEGRAM_TOKEN_RE = /^\d+:[A-Za-z0-9_-]{20,}$/;
const TELEGRAM_CHAT_RE = /^(-?\d{1,20}|@[A-Za-z0-9_]{5,64})$/;

// Kiểm tra sơ mẫu câu nhắn (server kiểm lại): chỉ được dùng các {trường} cho phép.
function templateProblem(template: string, allowed: string[], needPrompt: boolean): string | null {
  if (needPrompt && !template.trim()) return "chưa nhập";
  const names = [...template.matchAll(/\{([^{}]*)\}/g)].map((match) => match[1]);
  const unknown = names.filter((name) => !allowed.includes(name));
  if (unknown.length) return `trường lạ {${unknown.join("}, {")}} — chỉ dùng {${allowed.join("}, {")}}`;
  if (needPrompt && !names.includes("prompt")) return "phải có {prompt}";
  return null;
}

// Giống secrets.token_urlsafe(32) bên Python: 32 byte ngẫu nhiên -> 43 ký tự base64 url-safe.
function newApiKey(): string {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Clipboard API chỉ có trên https/localhost; trang mở qua http thì dùng textarea + execCommand.
async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // thử cách cũ bên dưới
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "0";
  area.style.left = "0";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  }
  document.body.removeChild(area);
  return copied;
}

// Ô gợi ý cho phép tự gõ giá trị khác: khi ô đang đúng một lựa chọn thì vẫn hiện đủ danh sách.
const showAllWhenExact: OptionsFilter = (input) => {
  const exact = input.options.some((item) => !isOptionsGroup(item) && item.value === input.search);
  return exact ? input.options : defaultOptionsFilter(input);
};

function passwordLength(password: string): number {
  return [...password].length;
}

// ---- khung giao diện ---------------------------------------------------------------

function SectionCard({ title, description, children }: { title: string; description?: ReactNode; children: ReactNode }) {
  return (
    <Card withBorder padding="md">
      <Stack gap="sm">
        <div>
          <Text size="sm" fw={600}>
            {title}
          </Text>
          {description && (
            <Text size="xs" c="dimmed">
              {description}
            </Text>
          )}
        </div>
        {children}
      </Stack>
    </Card>
  );
}

function NumberField({
  spec,
  value,
  onChange,
}: {
  spec: NumberSpec;
  value: number | string;
  onChange: (value: number | string) => void;
}) {
  return (
    <NumberInput
      label={spec.label}
      value={value}
      onChange={onChange}
      min={spec.min}
      max={spec.max}
      step={spec.step ?? 1}
      allowDecimal={!spec.integer}
      allowNegative={false}
    />
  );
}

function ClearableInput({
  value,
  onValueChange,
  ...rest
}: { value: string; onValueChange: (value: string) => void } & Omit<TextInputProps, "value" | "onChange">) {
  return (
    <TextInput
      {...rest}
      value={value}
      onChange={(event) => onValueChange(event.currentTarget.value)}
      rightSectionPointerEvents="all"
      rightSection={
        value ? <CloseButton size="sm" aria-label="Xoá" onClick={() => onValueChange("")} /> : null
      }
    />
  );
}

// ---- thẻ CloakBrowser API key ---------------------------------------------------------

function LicenseCard({ initial }: { initial: LicenseInfo }) {
  const [key, setKey] = useState("");
  const [status, setStatus] = useState<{ text: string; tone: Tone } | null>(null);
  const [busy, setBusy] = useState<"save" | "sync" | "clear" | null>(null);

  const text = status?.text ?? initial.text;
  const tone = status?.tone ?? "info";

  const store = async () => {
    const value = key.trim();
    if (!value) {
      notify("Chưa nhập key", "warning");
      return;
    }
    setBusy("save");
    setStatus({ text: "Đang kiểm tra key với CloakBrowser…", tone: "info" });
    try {
      const result = await api.post<LicenseResult>("/ui-api/settings/license", { key: value });
      setKey("");
      setStatus({ text: result.message, tone: toneOf(result.type) });
      notifyResult(result);
    } catch (error) {
      setStatus({ text: errorText(error), tone: "negative" });
      notifyError(error);
    } finally {
      setBusy(null);
    }
  };

  const pullFromSync = async () => {
    setBusy("sync");
    setStatus({ text: "Đang hỏi SyncServer…", tone: "info" });
    try {
      const result = await api.post<LicenseResult>("/ui-api/settings/license/sync");
      setStatus({ text: result.message, tone: toneOf(result.type) });
      notifyResult(result);
    } catch (error) {
      setStatus({ text: errorText(error), tone: "negative" });
      notifyError(error);
    } finally {
      setBusy(null);
    }
  };

  const clear = async () => {
    setBusy("clear");
    try {
      const result = await api.del<LicenseResult>("/ui-api/settings/license");
      const nextTone: Tone = result.license.configured ? "warning" : "info";
      setStatus({ text: result.message, tone: nextTone });
      notify(result.message, nextTone);
    } catch (error) {
      notifyError(error);
    } finally {
      setBusy(null);
    }
  };

  return (
    <SectionCard
      title="CloakBrowser API key"
      description="Key được lưu trong kho riêng của CloakBrowser, không ghi vào config.toml."
    >
      <PasswordInput
        label="API key"
        placeholder="cb_..."
        value={key}
        onChange={(event) => setKey(event.currentTarget.value)}
        autoComplete="new-password"
        onKeyDown={(event) => {
          if (event.key === "Enter") void store();
        }}
      />
      <Text size="xs" c={TONE_COLORS[tone]}>
        {text}
      </Text>
      <Group gap="xs">
        <Button
          size="xs"
          leftSection={<IconKey size={14} />}
          loading={busy === "save"}
          disabled={busy !== null && busy !== "save"}
          onClick={() => void store()}
        >
          Lưu và kiểm tra key
        </Button>
        <Button
          size="xs"
          variant="outline"
          leftSection={<IconCloudDownload size={14} />}
          loading={busy === "sync"}
          disabled={busy !== null && busy !== "sync"}
          onClick={() => void pullFromSync()}
        >
          Lấy từ SyncServer
        </Button>
        <Button
          size="xs"
          variant="outline"
          color="red"
          leftSection={<IconTrash size={14} />}
          loading={busy === "clear"}
          disabled={busy !== null && busy !== "clear"}
          onClick={() => void clear()}
        >
          Xóa key
        </Button>
      </Group>
    </SectionCard>
  );
}


// ---- thẻ Telegram: báo khi Muse có vẻ đổi giao diện ------------------------------------

interface TelegramChat {
  id: string;
  name: string;
}

function TelegramCard({
  form,
  set,
  data,
  numberField,
}: {
  form: Form;
  set: <K extends keyof Form>(key: K, value: Form[K]) => void;
  data: SettingsData;
  numberField: (key: NumberKey) => ReactNode;
}) {
  const [chats, setChats] = useState<TelegramChat[] | null>(null);
  const [busy, setBusy] = useState<"chats" | "test" | null>(null);
  const probe = () => ({
    bot_token: form.telegram_clear_token ? null : form.telegram_bot_token.trim() || null,
    chat_id: form.telegram_chat_id.trim() || null,
  });

  const findChats = async () => {
    setBusy("chats");
    try {
      const result = await api.post<{ chats: TelegramChat[] }>("/ui-api/settings/telegram/chats", probe());
      setChats(result.chats);
      if (!result.chats.length) notify("Bot chưa nhận tin nào — nhắn cho bot 1 tin (hoặc thêm bot vào nhóm) rồi bấm lại", "warning");
    } catch (error) {
      notifyError(error);
    } finally {
      setBusy(null);
    }
  };

  const sendTest = async () => {
    setBusy("test");
    try {
      const result = await api.post<{ message: string }>("/ui-api/settings/telegram/test", probe());
      notify(result.message, "positive");
    } catch (error) {
      notifyError(error);
    } finally {
      setBusy(null);
    }
  };

  const masked = data.secrets.telegram_bot_token;
  return (
    <SectionCard
      title="Báo lỗi qua Telegram"
      description={
        "Nhắn Telegram khi một máy chạy job hỏng liên tiếp vì không thấy / không bấm được phần tử trên trang Muse " +
        "(ô soạn tin, tin nhắn, nút tải…) — dấu hiệu Muse đổi giao diện. Lỗi mạng, hết lượt, agent từ chối không tính; " +
        "một job xong trọn đưa bộ đếm của máy đó về 0."
      }
    >
      <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md">
        <Stack gap="xs">
          <PasswordInput
            label="Bot token (tạo bot ở @BotFather)"
            placeholder={
              form.telegram_clear_token
                ? "sẽ xoá token khi lưu"
                : masked
                  ? `giữ nguyên ${masked}`
                  : data.telegram.token_from_env
                    ? "đang dùng token từ biến môi trường"
                    : "123456789:ABC..."
            }
            value={form.telegram_bot_token}
            onChange={(event) => {
              set("telegram_bot_token", event.currentTarget.value);
              set("telegram_clear_token", false);
            }}
            autoComplete="new-password"
          />
          <Group gap="xs" align="flex-end" wrap="nowrap">
            <TextInput
              style={{ flex: 1 }}
              label="chat_id (người / nhóm / @kênh)"
              placeholder="vd 123456789 hoặc -1001234567890"
              value={form.telegram_chat_id}
              onChange={(event) => set("telegram_chat_id", event.currentTarget.value)}
            />
            <Button
              variant="outline"
              leftSection={<IconSearch size={14} />}
              loading={busy === "chats"}
              disabled={busy !== null}
              onClick={() => void findChats()}
            >
              Tìm chat
            </Button>
          </Group>
          {chats && chats.length > 0 && (
            <Group gap={6}>
              <Text size="xs" c="dimmed">
                Bấm để chọn:
              </Text>
              {chats.map((chat) => (
                <Badge
                  key={chat.id}
                  variant={form.telegram_chat_id === chat.id ? "filled" : "light"}
                  style={{ cursor: "pointer", textTransform: "none" }}
                  onClick={() => set("telegram_chat_id", chat.id)}
                >
                  {chat.name} · {chat.id}
                </Badge>
              ))}
            </Group>
          )}
        </Stack>
        <Stack gap="xs">
          {numberField("telegram_streak")}
          {numberField("telegram_repeat")}
        </Stack>
      </SimpleGrid>
      <Group gap="xs">
        <Button
          size="xs"
          leftSection={<IconSend size={14} />}
          loading={busy === "test"}
          disabled={busy !== null}
          onClick={() => void sendTest()}
        >
          Gửi tin thử
        </Button>
        {masked && !form.telegram_clear_token && (
          <Button
            size="xs"
            variant="outline"
            color="red"
            leftSection={<IconTrash size={14} />}
            onClick={() => {
              set("telegram_bot_token", "");
              set("telegram_clear_token", true);
            }}
          >
            Xoá token
          </Button>
        )}
        <Text size="xs" c={data.telegram.enabled ? "green.7" : "dimmed"}>
          <IconBrandTelegram size={13} style={{ verticalAlign: "-2px" }} /> {data.telegram.text}
        </Text>
      </Group>
      <Text size="xs" c="dimmed">
        Cách lấy: tạo bot ở @BotFather, dán token → nhắn bot 1 tin (hoặc thêm bot vào nhóm) → bấm Tìm chat, chọn chat →
        Gửi tin thử → Lưu vào config.toml.
      </Text>
    </SectionCard>
  );
}

// ---- thẻ tài khoản đăng nhập giao diện ---------------------------------------------------

function UsersCard({ minPasswordLength, publicUrl }: { minPasswordLength: number; publicUrl: string }) {
  const client = useQueryClient();
  const [confirmElement, ask] = useConfirm();
  const users = useQuery({ queryKey: ["users"], queryFn: () => api.get<UsersData>("/ui-api/users") });

  const [target, setTarget] = useState<string | null>(null);
  const [dialogPassword, setDialogPassword] = useState("");
  const [dialogConfirm, setDialogConfirm] = useState("");
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [dialogSaving, setDialogSaving] = useState(false);

  const [newUsername, setNewUsername] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newConfirm, setNewConfirm] = useState("");
  const [adding, setAdding] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);

  const refresh = () => client.invalidateQueries({ queryKey: ["users"] });

  // Lỗi kiểm tra (tên trùng, mật khẩu ngắn...) báo vàng như giao diện cũ; lỗi khác báo đỏ.
  const warnOrError = (error: unknown) => {
    if (error instanceof ApiError && error.status === 422) notify(error.message, "warning");
    else notifyError(error);
  };

  const passwordProblem = (password: string, confirm: string): string | null => {
    if (passwordLength(password) < minPasswordLength) return `Mật khẩu phải có ít nhất ${minPasswordLength} ký tự`;
    if (password !== confirm) return "Hai lần nhập mật khẩu không khớp";
    return null;
  };

  const openPasswordDialog = (username: string) => {
    setDialogPassword("");
    setDialogConfirm("");
    setDialogError(null);
    setTarget(username);
  };

  const closePasswordDialog = () => {
    if (dialogSaving) return;
    setTarget(null);
    setDialogPassword("");
    setDialogConfirm("");
    setDialogError(null);
  };

  const changePassword = async () => {
    if (!target) return;
    const problem = passwordProblem(dialogPassword, dialogConfirm);
    if (problem) {
      setDialogError(problem);
      return;
    }
    setDialogSaving(true);
    try {
      const result = await api.put<{ message: string }>(
        `/ui-api/users/${encodeURIComponent(target)}/password`,
        { password: dialogPassword },
      );
      const self = target === users.data?.me;
      notify(`${result.message}${self ? "; bạn sẽ phải đăng nhập lại" : ""}`, "positive");
      setTarget(null);
      setDialogPassword("");
      setDialogConfirm("");
      setDialogError(null);
      if (self) {
        // Đổi mật khẩu của chính mình thì phiên hiện tại hết hiệu lực.
        window.setTimeout(() => {
          window.location.href = "/login";
        }, 1500);
      }
    } catch (error) {
      setDialogError(errorText(error));
      warnOrError(error);
    } finally {
      setDialogSaving(false);
    }
  };

  const removeUser = async (username: string) => {
    const ok = await ask({
      title: "Xoá tài khoản",
      message: `Xoá tài khoản ${username}? Người này bị đăng xuất ngay.`,
      confirmLabel: "Xoá",
    });
    if (!ok) return;
    setDeleting(username);
    try {
      const result = await api.del<{ message: string }>(`/ui-api/users/${encodeURIComponent(username)}`);
      notify(result.message, "positive");
    } catch (error) {
      warnOrError(error);
    } finally {
      setDeleting(null);
      await refresh();
    }
  };

  const addUser = async () => {
    if (!newUsername.trim()) {
      notify("Chưa nhập tên đăng nhập", "warning");
      return;
    }
    const problem = passwordProblem(newPassword, newConfirm);
    if (problem) {
      notify(problem, "warning");
      return;
    }
    setAdding(true);
    try {
      const result = await api.post<{ message: string }>("/ui-api/users", {
        username: newUsername.trim(),
        password: newPassword,
      });
      setNewUsername("");
      setNewPassword("");
      setNewConfirm("");
      notify(result.message, "positive");
      await refresh();
    } catch (error) {
      warnOrError(error);
    } finally {
      setAdding(false);
    }
  };

  const list = users.data?.users ?? [];

  return (
    <SectionCard
      title="Tài khoản đăng nhập"
      description={
        `Ai mở giao diện cũng phải đăng nhập, cả trên máy này lẫn qua tên miền public` +
        `${publicUrl ? ` (${publicUrl})` : ""}. Đổi mật khẩu hoặc xoá tài khoản thì người đó bị đăng xuất.`
      }
    >
      {confirmElement}

      {users.isPending ? (
        <Loader size="sm" />
      ) : users.isError ? (
        <Text size="sm" c="red">
          {errorText(users.error)}
        </Text>
      ) : (
        <Stack gap={4}>
          {list.map((user) => (
            <Group key={user.username} gap="sm" wrap="wrap">
              <IconUser size={16} color="var(--mantine-color-gray-6)" />
              <Text size="sm" ff="monospace" miw={160}>
                {user.username}
                {user.is_me ? " (bạn)" : ""}
              </Text>
              {user.created_at && (
                <Text size="xs" c="dimmed">
                  tạo {user.created_at}
                </Text>
              )}
              <Button
                size="compact-sm"
                variant="subtle"
                leftSection={<IconPassword size={14} />}
                onClick={() => openPasswordDialog(user.username)}
              >
                Đổi mật khẩu
              </Button>
              <Button
                size="compact-sm"
                variant="subtle"
                color="red"
                leftSection={<IconTrash size={14} />}
                disabled={user.is_me || list.length === 1}
                loading={deleting === user.username}
                onClick={() => void removeUser(user.username)}
              >
                Xoá
              </Button>
            </Group>
          ))}
        </Stack>
      )}

      <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm">
        <TextInput
          label="Tên đăng nhập mới"
          value={newUsername}
          onChange={(event) => setNewUsername(event.currentTarget.value)}
          autoComplete="off"
        />
        <PasswordInput
          label={`Mật khẩu (ít nhất ${minPasswordLength} ký tự)`}
          value={newPassword}
          onChange={(event) => setNewPassword(event.currentTarget.value)}
          autoComplete="new-password"
        />
        <PasswordInput
          label="Nhập lại mật khẩu"
          value={newConfirm}
          onChange={(event) => setNewConfirm(event.currentTarget.value)}
          autoComplete="new-password"
          onKeyDown={(event) => {
            if (event.key === "Enter") void addUser();
          }}
        />
      </SimpleGrid>
      <Group>
        <Button size="xs" leftSection={<IconUserPlus size={14} />} loading={adding} onClick={() => void addUser()}>
          Thêm tài khoản
        </Button>
      </Group>

      <Modal opened={target !== null} onClose={closePasswordDialog} title={`Đổi mật khẩu: ${target ?? ""}`} centered>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void changePassword();
          }}
        >
          <Stack gap="sm">
            <PasswordInput
              label={`Mật khẩu mới (ít nhất ${minPasswordLength} ký tự)`}
              value={dialogPassword}
              onChange={(event) => setDialogPassword(event.currentTarget.value)}
              autoComplete="new-password"
              data-autofocus
            />
            <PasswordInput
              label="Nhập lại mật khẩu"
              value={dialogConfirm}
              onChange={(event) => setDialogConfirm(event.currentTarget.value)}
              autoComplete="new-password"
              error={dialogError}
            />
            {target !== null && target === users.data?.me && (
              <Text size="xs" c="orange.7">
                Đây là tài khoản của bạn: đổi xong sẽ phải đăng nhập lại.
              </Text>
            )}
            <Group justify="flex-end" gap="xs">
              <Button variant="default" onClick={closePasswordDialog} disabled={dialogSaving}>
                Huỷ
              </Button>
              <Button type="submit" leftSection={<IconDeviceFloppy size={16} />} loading={dialogSaving}>
                Lưu
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>
    </SectionCard>
  );
}

// ---- trang -----------------------------------------------------------------------

export default function SettingsPage() {
  const query = useQuery({ queryKey: ["settings"], queryFn: () => api.get<SettingsData>("/ui-api/settings") });
  const data = query.data;

  // Form chỉ lấy lại từ server lúc mới tải và sau khi lưu — refetch do server báo
  // (ví dụ trạng thái API đổi) không đè những gì người dùng đang sửa.
  const [form, setForm] = useState<Form | null>(null);
  const [baseline, setBaseline] = useState<Form | null>(null);
  const [saving, setSaving] = useState<"save" | "apply" | null>(null);
  const [status, setStatus] = useState<{ text: string; ok: boolean } | null>(null);
  const [apiKeyVisible, setApiKeyVisible] = useState(false);
  const [copying, setCopying] = useState(false);

  useEffect(() => {
    if (data && form === null) {
      const initial = toForm(data.values);
      setForm(initial);
      setBaseline(initial);
    }
  }, [data, form]);

  if (query.isError && !data) {
    return (
      <Stack gap="xs" align="flex-start">
        <Text size="sm" c="red">
          {errorText(query.error)}
        </Text>
        <Button size="xs" variant="default" onClick={() => void query.refetch()}>
          Thử lại
        </Button>
      </Stack>
    );
  }

  if (!data || !form) {
    return (
      <Center h={200}>
        <Loader />
      </Center>
    );
  }

  const options = data.options;
  const specs = numberSpecs(options);
  const dirty = baseline !== null && JSON.stringify(form) !== JSON.stringify(baseline);

  const set = <K extends keyof Form>(key: K, value: Form[K]) =>
    setForm((previous) => (previous ? { ...previous, [key]: value } : previous));

  const numberField = (key: NumberKey) => (
    <NumberField spec={specs[key]} value={form[key]} onChange={(value) => set(key, value)} />
  );

  const clientModes = Object.entries(options.client_modes).map(([value, label]) => ({ value, label }));
  if (!clientModes.some((item) => item.value === form.client_mode)) {
    clientModes.push({ value: form.client_mode, label: form.client_mode });
  }

  const apply = async (save: boolean) => {
    const body = buildBody(form, data, save);
    if (typeof body === "string") {
      setStatus({ text: `Không hợp lệ: ${body}`, ok: false });
      notify(body, "negative");
      return;
    }
    setSaving(save ? "save" : "apply");
    try {
      const result = await api.put<{ message: string }>("/ui-api/settings", body);
      setStatus({ text: result.message, ok: true });
      notify(result.message, "positive");
      const fresh = await query.refetch();
      const next = toForm(fresh.data?.values ?? data.values);
      setForm(next);
      setBaseline(next);
      setApiKeyVisible(false);
    } catch (error) {
      setStatus({ text: errorText(error), ok: false });
      notifyError(error);
    } finally {
      setSaving(null);
    }
  };

  const copyApiKey = async () => {
    let key = form.api_key.trim();
    if (!key) {
      setCopying(true);
      try {
        key = (await api.post<{ key: string }>("/ui-api/settings/api-key/reveal")).key;
      } catch (error) {
        notifyError(error);
        return;
      } finally {
        setCopying(false);
      }
    }
    if (!key) {
      notify("Chưa có key", "warning");
      return;
    }
    if (await copyText(key)) {
      notify("Đã copy key", "positive");
      return;
    }
    // Trình duyệt chặn copy: hiện key trong ô để người dùng tự copy.
    set("api_key", key);
    setApiKeyVisible(true);
    notify("Trình duyệt không cho copy tự động — key đang hiện trong ô, hãy copy tay", "warning");
  };

  const keepPlaceholder = (masked: string, empty = "") => (masked ? `giữ nguyên ${masked}` : empty);

  return (
    <Stack gap="md">
      <SimpleGrid cols={{ base: 1, md: 2, xl: 3 }} spacing="md">
        <SectionCard title="Quota" description="Số video mỗi account mỗi ngày, và lúc nào quota được reset.">
          {numberField("per_day")}
          <Select
            label="Giờ reset quota"
            data={RESET_HOURS}
            value={String(form.reset_hour)}
            onChange={(value) => value !== null && set("reset_hour", Number(value))}
            allowDeselect={false}
          />
          <Autocomplete
            label="Múi giờ"
            data={options.timezones}
            value={form.timezone}
            onChange={(value) => set("timezone", value)}
            filter={showAllWhenExact}
            description="Chọn trong danh sách hoặc gõ tên múi giờ IANA khác"
          />
          <Text size="xs" c="orange.7">
            Chưa rõ Muse reset lúc mấy giờ — chạy vài ngày rồi chỉnh lại.
          </Text>
        </SectionCard>

        <SectionCard title="Chạy" description="Số job song song và nhịp hỏi kết quả.">
          {numberField("concurrency")}
          {numberField("per_account")}
          <Text size="xs" c="dimmed" mt={-8}>
            Mỗi job một tab trong cùng cửa sổ account; máy ảo Muse tạo song song. Job được rải sang
            account đang rảnh trước, hết account rảnh mới chồng lên account đã có job. Số luồng phải
            ≥ số account × số này thì mới chạy đủ.
          </Text>
          {numberField("poll_interval")}
          {numberField("poll_timeout")}
          {numberField("max_retries")}
        </SectionCard>

        <SectionCard title="Mạng" description="Proxy dùng chung cho mọi request. Để trống nếu đi thẳng.">
          <TextInput
            label="Base URL"
            value={form.base_url}
            onChange={(event) => set("base_url", event.currentTarget.value)}
          />
          <ClearableInput
            label="Proxy"
            placeholder="http://127.0.0.1:8080"
            value={form.proxy}
            onValueChange={(value) => set("proxy", value)}
          />
          {numberField("timeout")}
          <Switch
            label="Kiểm tra chứng chỉ TLS"
            checked={form.verify_tls}
            onChange={(event) => set("verify_tls", event.currentTarget.checked)}
          />
        </SectionCard>

        <SectionCard
          title="API session"
          description={
            "Lấy cookie + proxy + user-agent từ API khi mở app, khi bấm Nạp lại và tự động theo chu kỳ bên dưới " +
            "(đợi batch đang chạy xong). Để trống URL nếu chỉ dùng file trong thư mục sessions."
          }
        >
          <ClearableInput
            label="URL"
            placeholder="http://localhost:8090/api/muse/sessions/next"
            value={form.session_api_url}
            onValueChange={(value) => set("session_api_url", value)}
          />
          <PasswordInput
            label="X-API-Key"
            placeholder={keepPlaceholder(data.secrets.session_api_key)}
            value={form.session_api_key}
            onChange={(event) => set("session_api_key", event.currentTarget.value)}
            autoComplete="new-password"
          />
          {numberField("session_api_count")}
          {numberField("session_api_refresh")}
        </SectionCard>

        <SectionCard
          title="API tạo video"
          description={
            "Cho chương trình khác gửi prompt qua HTTP. Cổng riêng, khác cổng giao diện; " +
            "mọi request đều phải gửi kèm key (header X-API-Key)."
          }
        >
          <Switch
            label="Bật API"
            checked={form.api_enabled}
            onChange={(event) => set("api_enabled", event.currentTarget.checked)}
          />
          <Autocomplete
            label="Ai được gọi"
            description={options.api_hosts[form.api_host.trim()] ?? "Địa chỉ tự nhập"}
            data={Object.keys(options.api_hosts)}
            value={form.api_host}
            onChange={(value) => set("api_host", value)}
            filter={showAllWhenExact}
            renderOption={({ option }) => <Text size="sm">{options.api_hosts[option.value] ?? option.value}</Text>}
          />
          {numberField("api_port")}
          <ClearableInput
            label="Địa chỉ public (Cloudflare Tunnel có sẵn trên máy)"
            placeholder="https://muse-api.example.com"
            value={form.api_public_url}
            onValueChange={(value) => set("api_public_url", value)}
          />
          <PasswordInput
            label={`API key (ít nhất ${options.min_api_key_length} ký tự)`}
            placeholder={keepPlaceholder(data.secrets.api_key, "Chưa có key")}
            value={form.api_key}
            onChange={(event) => set("api_key", event.currentTarget.value)}
            visible={apiKeyVisible}
            onVisibilityChange={setApiKeyVisible}
            autoComplete="new-password"
          />
          <Group gap="xs">
            <Button
              size="xs"
              variant="outline"
              leftSection={<IconKey size={14} />}
              onClick={() => {
                set("api_key", newApiKey());
                setApiKeyVisible(true);
              }}
            >
              Tạo key mới
            </Button>
            <Button
              size="xs"
              variant="outline"
              leftSection={<IconCopy size={14} />}
              loading={copying}
              onClick={() => void copyApiKey()}
            >
              Copy key
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            Đổi key/cổng xong bấm Lưu hoặc Áp dụng tạm. Máy khác gọi vào thì Windows Firewall có thể hỏi cho phép
            Python.
          </Text>
          <Text size="xs" ff="monospace">
            {data.api_status}
          </Text>
        </SectionCard>

        <SectionCard
          title="Chế độ Muse"
          description="Chạy ẩn không hiện cửa sổ; trang Muse vẫn chạy đủ trong trình duyệt nền."
        >
          <Select
            label="Client"
            data={clientModes}
            value={form.client_mode}
            onChange={(value) => value !== null && set("client_mode", value)}
            allowDeselect={false}
          />
          <Switch
            label="Ẩn cửa sổ ở chế độ debug"
            checked={form.headless}
            onChange={(event) => set("headless", event.currentTarget.checked)}
          />
          <Switch
            label="Tương tác giống người dùng (Cloak humanize)"
            checked={form.humanize}
            onChange={(event) => set("humanize", event.currentTarget.checked)}
          />
          <Switch
            label="Khớp múi giờ/ngôn ngữ theo IP thoát (proxy nếu có)"
            checked={form.geoip}
            onChange={(event) => set("geoip", event.currentTarget.checked)}
          />
        </SectionCard>

        <LicenseCard initial={data.license} />
      </SimpleGrid>

      <SectionCard
        title="Câu nhắn gửi Muse"
        description={
          "Muse không có form chọn thời lượng/tỉ lệ: mỗi job mở một đoạn chat phụ mới và gửi câu dưới đây. " +
          "App gộp thành một dòng (Enter trong ô chat Muse là gửi luôn)."
        }
      >
        <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md">
          <Textarea
            label="Câu nhắn video"
            description="Dùng {prompt} (bắt buộc), {duration} (giây), {ratio} (tỉ lệ khung hình)"
            value={form.video_template}
            onChange={(event) => set("video_template", event.currentTarget.value)}
            autosize
            minRows={3}
          />
          <Textarea
            label="Câu nhắn ảnh (thử nghiệm)"
            description="Dùng {prompt} (bắt buộc), {ratio}"
            value={form.image_template}
            onChange={(event) => set("image_template", event.currentTarget.value)}
            autosize
            minRows={3}
          />
          <Textarea
            label="Câu báo ảnh tham chiếu"
            description="Thêm vào ĐẦU câu nhắn khi job có ảnh tham chiếu. {count} = số ảnh; để trống = không thêm."
            value={form.reference_hint}
            onChange={(event) => set("reference_hint", event.currentTarget.value)}
            autosize
            minRows={2}
          />
          <Stack gap={4}>
            {numberField("max_nudges")}
            <Text size="xs" c="dimmed">
              Muse là agent nên đôi khi hỏi lại hoặc đưa phương án thay vì làm. App nhắn thúc tối đa ngần này
              lần; vẫn không có file thì job lỗi (không tự gửi lại bằng account khác để tránh tạo trùng).
            </Text>
          </Stack>
        </SimpleGrid>
      </SectionCard>

      <TelegramCard form={form} set={set} data={data} numberField={numberField} />

      <UsersCard minPasswordLength={options.min_password_length} publicUrl={data.ui_public_url} />

      <SectionCard title="Thư mục">
        <Stack gap={2}>
          <Text size="xs" ff="monospace" c="gray.7" style={{ wordBreak: "break-all" }}>
            Session: {data.dirs.sessions}
          </Text>
          <Text size="xs" ff="monospace" c="gray.7" style={{ wordBreak: "break-all" }}>
            Video ra: {data.dirs.output}
          </Text>
          <Text size="xs" c="dimmed">
            Đổi đường dẫn thì sửa trực tiếp trong config.toml.
          </Text>
        </Stack>
      </SectionCard>

      <Stack gap={6}>
        <Group gap="xs">
          <Button
            leftSection={<IconDeviceFloppy size={16} />}
            loading={saving === "save"}
            disabled={saving === "apply"}
            onClick={() => void apply(true)}
          >
            Lưu vào config.toml
          </Button>
          <Button
            variant="outline"
            leftSection={<IconBolt size={16} />}
            loading={saving === "apply"}
            disabled={saving === "save"}
            onClick={() => void apply(false)}
          >
            Áp dụng tạm
          </Button>
          {dirty && (
            <Badge color="orange" variant="light">
              Có thay đổi chưa áp dụng
            </Badge>
          )}
        </Group>
        {status && (
          <Text size="sm" c={status.ok ? "green.7" : "red.6"}>
            {status.text}
          </Text>
        )}
      </Stack>
    </Stack>
  );
}
