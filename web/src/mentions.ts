// Giống src/muse/jobs.py (split_prompts) và src/muse/ui/asset_mentions.py, để bản
// xem trước trong trình duyệt khớp đúng thứ server sẽ chạy.

import type { ProjectAsset } from "./types";

const WORD = "\\p{L}\\p{N}_";
const FRAGMENT = new RegExp(`(?<![${WORD}@])@([${WORD}-]*)$`, "u");
const MENTION = new RegExp(`(?<![${WORD}@])@([${WORD}-]{1,64})`, "gu");

export const SEPARATOR_TOKENS: Record<string, string> = {
  single_newline: "\n",
  double_newline: "\n\n",
  dashes: "---",
};

export function splitPrompts(text: string, separator: string): string[] {
  const token = SEPARATOR_TOKENS[separator] ?? "\n";
  return text
    .split(token)
    .map((part) => part.trim())
    .filter(Boolean);
}

export interface Fragment {
  start: number;
  end: number;
  query: string;
}

export function mentionFragment(text: string, cursor: number): Fragment | null {
  const position = Math.max(0, Math.min(cursor, text.length));
  const match = FRAGMENT.exec(text.slice(0, position));
  if (!match) return null;
  return { start: match.index, end: position, query: match[1] };
}

export function insertMention(text: string, alias: string, cursor: number): { text: string; cursor: number } {
  const fragment = mentionFragment(text, cursor);
  if (!fragment) return { text, cursor };
  const suffix = text.slice(fragment.end);
  const spacer = /^\s/.test(suffix) ? "" : " ";
  const replacement = `@${alias.replace(/^@/, "")}${spacer}`;
  return {
    text: text.slice(0, fragment.start) + replacement + suffix,
    cursor: fragment.start + replacement.length,
  };
}

export interface ResolvedLine {
  prompt: string;
  assets: ProjectAsset[];
  error: string;
}

export function resolveLine(prompt: string, assets: ProjectAsset[] | null): ResolvedLine {
  const aliases: string[] = [];
  const seen = new Set<string>();
  for (const match of prompt.matchAll(MENTION)) {
    const key = match[1].toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      aliases.push(match[1]);
    }
  }
  if (!aliases.length) return { prompt, assets: [], error: "" };
  if (assets === null) {
    return { prompt, assets: [], error: "prompt có @mention nhưng chưa chọn project asset" };
  }
  const byAlias = new Map(assets.map((asset) => [asset.alias.toLowerCase(), asset]));
  const missing = aliases.filter((alias) => !byAlias.has(alias.toLowerCase()));
  if (missing.length) {
    return {
      prompt,
      assets: [],
      error: `không tìm thấy ${missing.map((alias) => `@${alias}`).join(", ")} trong project đang chọn`,
    };
  }
  return { prompt, assets: aliases.map((alias) => byAlias.get(alias.toLowerCase())!), error: "" };
}
