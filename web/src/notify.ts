import { notifications } from "@mantine/notifications";
import { errorText } from "./api";

type Tone = "positive" | "warning" | "negative" | "info";

const COLORS: Record<Tone, string> = {
  positive: "green",
  warning: "orange",
  negative: "red",
  info: "blue",
};

export function notify(message: string, tone: Tone = "info"): void {
  notifications.show({ message, color: COLORS[tone], autoClose: tone === "negative" ? 8000 : 4000 });
}

export function notifyError(error: unknown): void {
  notify(errorText(error), "negative");
}

// Server trả {message, type} theo kiểu cũ của NiceGUI (positive / warning / negative).
export function notifyResult(result: { message?: string; type?: string }): void {
  if (!result.message) return;
  const tone = (result.type as Tone) in COLORS ? (result.type as Tone) : "positive";
  notify(result.message, tone);
}
