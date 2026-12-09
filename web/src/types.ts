// Kiểu dữ liệu trả về từ /ui-api (khớp src/muse/web/*.py).

export interface Option {
  value: string;
  label: string;
}

export interface StatusOption extends Option {
  color: string;
}

export interface Meta {
  kinds: Option[];
  video_models: Option[];
  image_models: Option[];
  durations: Record<string, number[]>;
  video_ratios: Option[];
  image_ratios: Option[];
  separators: Option[];
  periods: Option[];
  statuses: StatusOption[];
  defaults: {
    kind: string;
    video_model: string;
    image_model: string;
    duration: number;
    video_ratio: string;
    image_ratio: string;
  };
  limits: {
    max_reference_files: number;
    max_paired_references: number;
    max_reference_bytes: number;
    max_asset_bytes: number;
    max_alias_length: number;
    asset_suffixes: string[];
    session_suffixes: string[];
    max_session_bytes: number;
    prompt_suffixes: string[];
    max_prompt_file_bytes: number;
  };
  muse: {
    video_template: string;
    image_template: string;
    max_nudges: number;
    reference_hint: string;
    base_url: string;
  };
}

export interface Runtime {
  mode: string;
  mode_label: string;
  accounts: number;
  pool_loaded: boolean;
  remaining_quota: number;
  threads: number;
  quota_per_day: number;
  running: boolean;
  busy: boolean;
  deleting: boolean;
  maintenance: boolean;
  queued: number;
}

export interface ReferenceImage {
  label: string;
  url: string;
}

export interface JobRow {
  index: number;
  thumb: string;
  video: string;
  images: string[];
  kind: string;
  kind_label: string;
  account: string;
  machine: string;
  status: string;
  status_group: string;
  status_color: string;
  status_value: string;
  muse_id: string;
  muse_id_full: string;
  muse_thread: string;
  started_at: string;
  finished_at: string;
  model: string;
  reference_images: ReferenceImage[];
  prompt: string;
  duration: number;
  ratio: string;
  attempts: number;
  error: string;
}

export interface JobPage {
  rows: JobRow[];
  total: number;
  page: number;
  size: number;
}

export interface StatsRow {
  bucket: string;
  total: number;
  done: number;
  failed: number;
  skipped: number;
  rate: string;
}

export interface JobStats {
  counts: { status: string; label: string; color: string; count: number }[];
  success_text: string;
  bucket_label: string;
  buckets: StatsRow[];
  machines: StatsRow[];
}

export interface AssetProject {
  id: string;
  name: string;
  asset_count: number;
}

export interface ProjectAsset {
  token: string;
  project_id: string;
  alias: string;
  mention: string;
  name: string;
  url: string;
  thumb_url: string;
}

// Ảnh tham chiếu dùng chung cho cả batch: tải lên tạm hoặc chọn từ Assets.
export interface ReferenceItem {
  source: "upload" | "asset";
  token: string;
  name: string;
  url: string;
  label: string;
}

// Màu kiểu Quasar của server (grey-6, deep-purple...) → màu Mantine.
export function mantineColor(color: string): string {
  const base = color.replace(/-\d+$/, "");
  const table: Record<string, string> = {
    grey: "gray",
    "blue-grey": "gray",
    "deep-purple": "violet",
    purple: "grape",
    amber: "yellow",
    negative: "red",
    positive: "green",
  };
  return table[base] ?? base;
}
