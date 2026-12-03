---
name: Code Intelligence Design System
description: High-craft developer telemetry aesthetic pairing Obsidian-Slate OLED Dark and Warm Alabaster Light with IBM Plex Sans, JetBrains Mono Variable, Signal Emerald actions, and Precision Cyan focus/live indicators.
colors:
  bg-canvas: "#09090B"
  bg-panel: "#111114"
  bg-surface: "#18181B"
  fg-primary: "#F4F4F5"
  fg-secondary: "#A1A1AA"
  fg-muted: "#71717A"
  border-hairline: "#27272A"
  border-strong: "#3F3F46"
  light-bg-canvas: "#FAFAFA"
  light-bg-panel: "#FFFFFF"
  light-bg-surface: "#F4F4F5"
  light-fg-primary: "#09090B"
  light-fg-secondary: "#52525B"
  light-border-hairline: "#E4E4E7"
  primary-emerald: "#10B981"
  primary-emerald-light: "#047857"
  primary-fg-dark: "#052E16"
  accent-cyan: "#38BDF8"
  accent-cyan-light: "#0369A1"
  status-warning: "#F59E0B"
  status-error: "#EF4444"
typography:
  sans: "IBM Plex Sans"
  mono: "JetBrains Mono Variable"
  display: "IBM Plex Sans"
rounded:
  tag: "2px"
  code: "4px"
  button: "6px"
  card: "8px"
  pill: "9999px"
spacing:
  unit: "4px"
  gutter: "24px"
  panel-padding: "20px"
  header-height: "52px"
  rail-height: "40px"
components:
  - button-primary
  - button-secondary
  - button-destructive
  - badge-status
  - studio-shell
  - code-frame
  - command-palette
  - sticky-flow-footer
---

# Code Intelligence Design System

> [!NOTE]
> Phase 0 Prototypes Resolved (User-Confirmed):
> - **Login (`/login`)**: `Precision Split` — asymmetric editorial split beside one clean interactive code/diff proof frame.
> - **Workspace Shell (`/app/repositories/:id/*`)**: `IDE Activity Rail` — single consolidated `48px` top header (via portal) + `48px` vertical studio icon rail (`+92px` vertical code viewport recovery, zero duplicate `⌘K` bars).
> - **Task Lifecycle (`TaskDetail` + `RepositoryTaskStudio`)**: `Split Pipeline Rail` — sticky left stage checklist beside open `65ch` dossier and unified diff panes.
>
> **Anti-AI-Bloat Mandate**: Flat hairline panes (`border-r` / `border-b`), `92/6/2` monochrome-first discipline, zero pill/badge soup, zero nested bordered cards inside cards, and terse domain-literal copy.

## Overview

Code Intelligence uses **Minimalist Engineering Telemetry**: high-craft, un-bloated software modeled on Zed, Linear, and Raycast. Every pixel avoids SaaS AI template clichés—no glowing gradients, no colored pill tags wrapping every datum, no marketing stat walls, and no stacked card-in-card chrome.

The interface cleanly separates three operating modes:
- **Persuade** (`/login`): Precision Split hero showing literal engineering capabilities beside one interactive diff/AST frame.
- **Operate** (`/app/dashboard`, `/app/repos/*`, `/app/tasks/*`, `/app/tools`): Slim `48px` top bar + `48px` IDE Activity Rail in repos, prioritizing open full-bleed code/diff panes over chrome.
- **Read** (Plans, Explanations, Reviews): Constrained `max-w-[65ch]` prose anchored cleanly via hairlines beside citations and diffs.

## Colors

The palette follows a strict **92 / 6 / 2** restraint split (preventing neon/cyan overload across dark mode):
- **92% Monochrome Structure** — Obsidian OLED `#09090B` / `#111113` (Dark default) or crisp White/Alabaster `#FFFFFF` / `#FAFAFA` (Light), separated by subtle `1px` hairlines `#242429` / `#E4E4E7` and neutral hierarchy `#F4F4F5` / `#9F9FA8` (dark) or `#09090B` / `#52525B` (light).
- **6% Quiet Surfaces** — Secondary interactive hover/selection tint `#18181B` / `#F4F4F5` without loud blue/green fills.
- **2% Functional Accents** — **Signal Emerald** (`#10B981` with `#052E16` ink on dark; `#047857` with `#FFFFFF` ink on light) exclusively for primary conversion/approval CTAs and verified pass indicators; **Precision Cyan** (`#38BDF8` dark / `#0369A1` light) strictly for `:focus-visible` keyboard rings and thin `2px` active edge indicators (never flood panel backgrounds with cyan tints).

**Strict Palette Prohibitions**:
- **Zero violet, purple, indigo, or lavender (`#8B5CF6`, `#6366F1`, `#A855F7`)** anywhere in product surfaces, favicons, gradients, or charts.
- **WCAG AA Contrast Floor**: All body text `>= 4.5:1`; all borders, icons, and focus indicators `>= 3:1`. Never place white text directly over `#10B981`.

## Typography

- **Primary Sans**: `IBM Plex Sans` (self-hosted, crisp geometric-humanist neutrality tuned for dense dashboards and labels). Fallback: `-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`.
- **Code & Telemetry Mono**: `JetBrains Mono Variable` (self-hosted `@fontsource-variable/jetbrains-mono`, ligature-friendly clarity for paths, AST symbols, SHA hashes, diffs, and timestamps).
- **Zero External Font CDNs**: Never inject Google Fonts `<link>` tags into `index.html`; fonts load locally with immutable caching.
- **Type Scale & Disciplines**:
  - Hero Display (Login only): `clamp(2rem, 3.2vw, 3rem)` / weight `600` / tracking `-0.025em` / line-height `1.08`.
  - Page / Studio Title: `1.25rem–1.5rem` (`20–24px`) / weight `600` / tracking `-0.015em`.
  - Section Heading: `0.9375rem` (`15px`) / weight `600`.
  - Body Copy: `0.875rem–0.9375rem` (`14–15px`) / line-height `1.55`.
  - UI Micro-Labels & Tabs: `0.75rem–0.8125rem` (`12–13px`) / weight `500`.
  - **Numeric Tabular Discipline**: `font-variant-numeric: tabular-nums` is mandatory on line numbers, counters, byte sizes, durations, commit counts, and progress meters so live ticks cause zero horizontal jitter (`CLS = 0`).
  - **Readable Measure**: Narrative prose, plan summaries, and review explanations cap at `max-w-[65ch]`.

## Layout

- **4px Grid & Hairline-First Architecture**: Divide workspace panes with crisp `1px solid` full-height dividers (`border-r`, `border-b`) and open whitespace (`20px–32px`) instead of wrapping every block inside bordered `rounded-lg` cards.
- **Confirmed Navigation Architecture (Max 2 Tiers Total)**:
  - **App Shell**: Single collapsible left sidebar + single `48px` top bar (`Section Title` + single `⌘K` + `ThemeToggle` + `Sign out`).
  - **Repository Studio Workspace (`IDE Activity Rail`)**: `RepositoryStudioLayout` portals repository breadcrumb, branch switcher, and sync state directly into the `48px` top bar (eliminating stacked multi-row headers) paired with a **`48px` vertical left studio icon rail** (`Explorer`, `Chat`, `Explain`, `Bug Hunter`, `Test Studio`, `Code Review`, `Task Planner`), recovering `~90px+` of vertical code height.
- **Task Control Plane (`Split Pipeline Rail`)**: Sticky left `240px–260px` stage checklist rail paired with open `65ch` dossier and unified diff inspection panes + pinned bottom action footer.
- **Zero Pill Soup & Zero Nested Cards**: Inline metadata (file counts, branch names, durations, line ranges) renders as plain muted monospace typography (`· 42 files · main`), reserving enclosed badges strictly for async execution states.
- **Responsive Viewport & Mobile Safety**:
  - Full-height workspaces use `100dvh` (`100svh` for `/login` hero) instead of `100vh`.
  - Interactive mobile touch targets maintain `>= 44px` height/width; fixed bottom bars respect `env(safe-area-inset-bottom)`.
  - Inputs on mobile use `>= 16px` font size (`text-base sm:text-sm`) to prevent iOS Safari focus auto-zoom.

## Elevation & Depth

- **Hairline-First Hierarchy**: Communicate separation primarily through luminance shifts (`#09090B` -> `#111114` -> `#18181B`) and `1px solid var(--border-hairline)` strokes rather than murky drop shadows.
- **Floating Overlays Only**: Popovers, command palette (`⌘K`), dropdowns, and dialogs use `1px solid var(--border-strong)`, subtle backdrop blur where appropriate, and crisp crisp `0 16px 40px -12px rgba(0, 0, 0, 0.55)` elevation (no fuzzy diffuse glows).
- **Sticky Flow Actions**: Long intake or review flows pin primary progression buttons inside a docked bottom action footer (`StickyFlowFooter`) with top hairline separator and safe-area clearance.

## Shapes

- `2px` (`rounded-xs`): Micro status tags, SHA badges, line/column chips.
- `4px` (`rounded-sm`): Inputs, code blocks, inline citations, checkboxes.
- `6px` (`rounded-md`): Buttons, studio tabs, list rows, dropdown menu items.
- `8px` (`rounded-lg`): Cards, modals, dialogs, split app frames, toast items.
- `9999px` (`rounded-full`): Live status pills, prototype picker, single avatar badges.

## Components

Every interactive primitive exposes five explicit states (`default`, `hover` gated behind `@media (hover: hover) and (pointer: fine)`, `active` tactile `scale(0.98)`, `:focus-visible` `2px` Precision Cyan ring offset by `2px`, and `disabled` at `45%` opacity with `cursor-not-allowed`):

- **`button-primary`**: Signal Emerald (`#10B981` + `#052E16` ink dark / `#047857` + `#FFFFFF` ink light), `6px` radius, `36px` standard (`44px` on Login hero & mobile), `font-weight: 600`.
- **`button-secondary`**: Transparent/surface fill with `1px solid var(--border-hairline)`, subtle border brighten on hover.
- **`button-destructive`**: Outlined `#EF4444` / `#DC2626` warning text; always placed opposite primary confirmation controls and requiring deliberate confirmation for destructive task cancellation or revocation.
- **`badge-status`**: Compact `2px` or `9999px` indicator pairing `6px` status dot (never pulsing infinitely except active SSE connecting/running dot) with tabular monospace/label copy.
- **`studio-shell`**: Unified workspace frame compressing header height and routing cleanly to all 7 repository studios (`Explorer`, `Chat`, `Explain`, `Bug Hunter`, `Tests`, `Review`, `Tasks`).
- **`code-frame`**: `1px` bordered container housing file header bar (path, copy action, language badge), monospace gutter with `tabular-nums`, highlighted symbol target line (`Precision Cyan` left border indicator), and scrollable `scrollbar-gutter: stable` body.
- **`command-palette`**: Single global `⌘K` modal (`@/` cmdk pattern), never duplicated per page.
- **`sticky-flow-footer`**: Fixed/sticky bottom action bar placing cancellation left and primary CTA right.

### Frequency-Calibrated Motion Budget

| Frequency | Examples | Rule |
|---|---|---|
| High-frequency | `⌘K` open, code line selection, tab switches in Explorer, shortcut navigation | `0ms`–`80ms` linear/snap; **never sluggish spring bounce** |
| Standard transitions | Dropdowns, popovers, accordions, button press | `150ms–200ms cubic-bezier(0.22, 1, 0.36, 1)` |
| Entrances & Toasts | Dialogs, sheets, `/login` proof reveal, Sonner toast notifications | `200ms–260ms cubic-bezier(0.22, 1, 0.36, 1)` |
| Reduced Motion | `@media (prefers-reduced-motion: reduce)` | Duration `0.01ms` / transitions disabled; immediate final state |

Only composite properties (`transform`, `opacity`, `clip-path`) animate. Never transition `width`, `height`, `top`, `left`, `margin`, or `padding` on layout containers (`transition-all` is banned).

## Do's and Don'ts

- **Do**: Cite real `file:line` paths, AST symbol types, unified diff hunks, and actual API capabilities (`Tree-sitter`, `cAST`, `pgvector HNSW + FTS + RRF`, bounded `<= 3` repair).
- **Do**: Reserve `Sonner` toast feedback for explicit user-initiated async outcomes and show honest `SSE Live` vs `Polling Fallback` state.
- **Do**: Gate every hover style inside `@media (hover: hover) and (pointer: fine)` and add `touch-action: manipulation` on mobile interactive elements.
- **Don't**: Use violet, indigo, purple gradients, `transition-all`, un-tabularized live numbers, `animate-pulse` on empty chrome buttons, or nested cards inside cards.
- **Don't**: Exceed 1 primary CTA per viewport card or blend Persuade hero copy into Operate toolbars.
- **Don't**: Hardcode visual Tailwind class assertions into unit tests—test ARIA roles, semantic states, and `data-*` contracts.
