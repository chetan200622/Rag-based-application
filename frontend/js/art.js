// IntelliHR vector brand mark & small assistant badge.
export const logoMark = (id = "ihr") => `
<svg viewBox="0 0 40 40" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <defs>
    <linearGradient id="${id}-g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#f17a4a" />
      <stop offset="1" stop-color="#d94d1d" />
    </linearGradient>
  </defs>
  <rect x="2" y="2" width="36" height="36" rx="10" fill="url(#${id}-g)" />
  <circle cx="15" cy="14" r="3.5" fill="#ffffff" />
  <path d="M9.5 28c0-3.3 2.5-5.5 5.5-5.5s5.5 2.2 5.5 5.5" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round" />
  <path d="M25 12v16M25 20h6M31 12v16" stroke="#ffe6d6" stroke-width="2.4" stroke-linecap="round" />
</svg>`;
