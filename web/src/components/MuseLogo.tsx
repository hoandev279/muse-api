import { useId } from "react";

/** Logo Muse: chữ M trên nền gradient tím → hồng, kèm tia sáng. Cùng hình với favicon.svg. */
export default function MuseLogo({ size = 32 }: { size?: number }) {
  const gradient = `muse-logo-${useId().replace(/:/g, "")}`;
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" role="img" aria-label="Muse" style={{ display: "block", flexShrink: 0 }}>
      <defs>
        <linearGradient id={gradient} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#8b5cf6" />
          <stop offset="1" stopColor="#ec4899" />
        </linearGradient>
      </defs>
      <rect width="64" height="64" rx="16" fill={`url(#${gradient})`} />
      <path
        d="M16 47V25l16 14 16-14v22"
        fill="none"
        stroke="#fff"
        strokeWidth="6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path d="M50 7l1.9 4.6L56.5 13.5l-4.6 1.9L50 20l-1.9-4.6-4.6-1.9 4.6-1.9z" fill="#fff" />
    </svg>
  );
}
