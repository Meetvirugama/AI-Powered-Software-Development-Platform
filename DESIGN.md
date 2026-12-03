---
name: MoonLit Design System
description: De-slopped engineering workspace built on Obsidian dark (#0A0A0A) and Pure White light (#FFFFFF) surfaces with MoonLit Ember (#EA580C / #FB923C / #FFEDD5) accents, Warm Cream (#FFF7ED) / Stone (#292524) ink, IBM Plex Sans, JetBrains Mono Variable, and reactive composite motion.
colors:
  bg-canvas: "#0A0A0A"
  bg-panel: "#131211"
  bg-surface: "#1C1917"
  fg-primary: "#FFF7ED"
  fg-secondary: "#B8ADA3"
  border-hairline: "rgba(255, 247, 237, 0.12)"
  light-bg-canvas: "#FFFFFF"
  light-bg-panel: "#FFFFFF"
  light-bg-surface: "#FFEDD5"
  light-fg-primary: "#292524"
  light-fg-secondary: "#655E58"
  light-border-hairline: "#E5E2DF"
  accent-primary: "#EA580C"
  accent-secondary-dark: "#FB923C"
  accent-secondary-light: "#FFEDD5"
  accent-ink-dark: "#0A0A0A"
  accent-ink-light: "#0A0A0A"
  status-warning: "#D97706"
  status-error: "#DC2626"
typography:
  sans: "IBM Plex Sans"
  mono: "JetBrains Mono Variable"
  display: "IBM Plex Sans"
rounded:
  tag: "4px"
  code: "6px"
  button: "6px"
  card: "8px"
  panel: "12px"
spacing:
  unit: "4px"
  gutter: "24px"
  panel-padding: "24px"
  header-height: "48px"
  rail-width: "48px"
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

# MoonLit Design System

> [!NOTE]
> Phase 0 Prototypes Resolved (User-Confirmed):
> - **Login (`/login`)**: `Precision Split` — asymmetric editorial split beside one clean interactive code/diff proof frame.
> - **Workspace Shell (`/app/repositories/:id/*`)**: `IDE Activity Rail` — single consolidated `48px` top header (via portal) + `48px` vertical studio icon rail (`+92px` vertical code viewport recovery, zero duplicate `⌘K` bars).
> - **Task Lifecycle (`TaskDetail` + `RepositoryTaskStudio`)**: `Split Pipeline Rail` — sticky left stage checklist beside open `65ch` dossier and unified diff panes.
>
> **Anti-AI-Bloat Mandate**: Flat hairline panes (`border-r` / `border-b`), `92/6/2` monochrome-first discipline, zero pill/badge soup, zero nested bordered cards inside cards, and terse domain-literal copy.

## Overview

MoonLit uses **Minimalist Engineering Telemetry**: high-craft, un-bloated software modeled on Zed, Linear, and Raycast. Every pixel avoids SaaS AI template clichés—no glowing gradients, no colored pill tags wrapping every datum, no marketing stat walls, and no stacked card-in-card chrome.

The interface cleanly separates three operating modes:
- **Persuade** (`/login`): Precision Split hero showing literal engineering capabilities beside one interactive diff/AST frame.
- **Operate** (`/app/dashboard`, `/app/repos/*`, `/app/tasks/*`, `/app/tools`): Slim `48px` top bar + `48px` IDE Activity Rail in repos, prioritizing open full-bleed code/diff panes over chrome.
- **Read** (Plans, Explanations, Reviews): Constrained `max-w-[65ch]` prose anchored cleanly via hairlines beside citations and diffs.

## Colors

The palette follows a strict **92 / 6 / 2** restraint split based on **Obsidian Dark (`#0A0A0A`)** and **Pure White (`#FFFFFF`)**, accented with warm ember orange:
- **92% Neutral Structure** — Pure Obsidian `#0A0A0A` / `#131211` (Dark) or Crisp White `#FFFFFF` (Light), separated by subtle `1px` hairlines (`rgba(255, 247, 237, 0.12)` dark / `#E5E2DF` light) and warm cream (`#FFF7ED` dark) or stone charcoal (`#292524` light) ink.
- **6% Quiet Surfaces** — Subtle lifted surfaces `#1C1917` (dark) and warm peach-tint `#FFEDD5` (light secondary accent / hover wash).
- **2% MoonLit Ember Accents** — Primary **`#EA580C`** (`--cta` / `--signal`, paired with `#0A0A0A` ink for `5.57:1` WCAG AA CTA contrast) and Dark Secondary **`#FB923C`** (`--signal-secondary` on dark for `9.0:1` AAA contrast highlights/icons) or Light Secondary **`#FFEDD5`** (`--signal-secondary` on light). Zero violet, indigo, or cold blue accents.

**Strict Palette Prohibitions**:
- **Zero violet, purple, indigo, or lavender (`#8B5CF6`, `#6366F1`, `#A855F7`)** anywhere in product surfaces, favicons, gradients, or charts.
- **WCAG AA Contrast Floor**: All body text `>= 4.5:1`; all borders, icons, and focus indicators `>= 3:1`. Place dark `#0A0A0A` ink over `#EA580C` CTA fills (`5.57:1`).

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

Every interactive primitive exposes five explicit states (`default`, `hover` gated behind `@media (hover: hover) and (pointer: fine)`, `active` tactile `scale: 0.97` with `transition: scale 150ms ease-out`, `:focus-visible` `2px` MoonLit Ember `#EA580C` ring offset by `2px`, and `disabled` at `45%` opacity with `cursor-not-allowed`):

- **`button-primary`**: MoonLit Ember (`#EA580C` fill with `#0A0A0A` ink), `6px` radius, `36px` standard (`44px` on Login hero & mobile), `font-weight: 600`.
- **`button-secondary`**: Transparent/surface fill with `1px solid var(--border)`, warm hover (`#FFEDD5` light / `#1C1917` dark).
- **`button-destructive`**: Outlined `#EF4444` / `#DC2626` warning text; always placed opposite primary confirmation controls and requiring deliberate confirmation for destructive task cancellation or revocation.
- **`badge-status`**: Compact `2px` or `9999px` indicator pairing `6px` status dot with tabular monospace copy.
- **`studio-shell`**: Unified workspace frame compressing header height and routing cleanly to all 7 repository studios (`Explorer`, `Chat`, `Explain`, `Bug Hunter`, `Tests`, `Review`, `Tasks`).
- **`code-frame`**: `1px` bordered container housing file header bar (path, copy action, language badge), monospace gutter with `tabular-nums`, highlighted symbol target line (`#EA580C` / `#FB923C` accent border indicator), and scrollable `scrollbar-gutter: stable` body.
- **`command-palette`**: Single global `⌘K` modal (`@/` cmdk pattern), never duplicated per page, entering from `scale(0.97)` + `opacity: 0`.
- **`sticky-flow-footer`**: Fixed/sticky bottom action bar placing cancellation left and primary CTA right.

### Frequency-Calibrated Reactive Motion System

| Interaction | Rule |
|---|---|
| Entrances | Start from `scale: 0.97` with `opacity: 0` (never `scale: 0`) |
| Buttons | `scale: 0.97` while pressed (`button:active { scale: 0.97; }`, `transition: scale 150ms ease-out`) |
| Validation / Form Errors | Horizontal shake (`translateX` `0 → -10 → 10 → -6 → 6 → -3 → 0px` over `360ms`) + `border-destructive` |
| Steppers & Tabs | Directional horizontal slide (`x: ±20 → 0`, `transform` only) based on travel direction |
| Accordions | `:root { interpolate-size: allow-keywords; }` for smooth `height: auto` native disclosure motion |
| Positioning | Animate `transform` and `opacity` only—never `top` or `left` |
| Theme Switches | Suppress transitions during mode flip via `.theme-switching * { transition: none !important; }` |
| Tooltips | Delay only the first tooltip (`350ms`); once warm, subsequent sibling tooltips open instantly |
| Drags & Carousels | Release handoff uses velocity-preserving spring (`duration: 0.5, bounce: 0, velocity`); overscroll rails apply rubber-band resistance then spring back |
| Reduced Motion | `@media (prefers-reduced-motion: reduce)` reduces transitions to `0.01ms` |

## Do's and Don'ts

- **Do**: Cite real `file:line` paths, AST symbol types, unified diff hunks, and actual API capabilities (`Tree-sitter`, `cAST`, `pgvector HNSW + FTS + RRF`, bounded `<= 3` repair).
- **Do**: Reserve `Sonner` toast feedback for explicit user-initiated async outcomes and show honest `SSE Live` vs `Polling Fallback` state.
- **Do**: Gate every hover style inside `@media (hover: hover) and (pointer: fine)` and add `touch-action: manipulation` on mobile interactive elements.
- **Don't**: Use violet, indigo, purple gradients, `transition-all`, un-tabularized live numbers, `animate-pulse` on empty chrome buttons, or nested cards inside cards.
- **Don't**: Exceed 1 primary CTA per viewport card or blend Persuade hero copy into Operate toolbars.
- **Don't**: Hardcode visual Tailwind class assertions into unit tests—test ARIA roles, semantic states, and `data-*` contracts.
