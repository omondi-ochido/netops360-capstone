---
name: netops-ui-polish
description: Audits and refines NetOps360 React + Tailwind UI components for enterprise NOC clarity, high contrast, and mobile/tablet/desktop responsiveness.
---
# NetOps360 UI Design Standards
- **Never** run shell commands (`run_shell_command` is prohibited).
- **Color & Contrast:** Crisp dark slate text (`#0f172a` / `#1e293b`) on white/light-slate cards (`#ffffff` / `#f8fafc`) with `#e2e8f0` borders, dark navy sidebar (`#0f172a`), and high-contrast status pills (Online: `#dcfce7`/`#166534`, Offline: `#fee2e2`/`#991b1b`).
- **Responsive Breakpoints:** Mobile-first (`< 640px`), tablet (`640px–1024px`), desktop (`>= 1024px`) with `grid-cols-1 sm:grid-cols-2 xl:grid-cols-4` KPI grids, `overflow-x-auto` tables, and `min-h-[40px]` touch targets.
