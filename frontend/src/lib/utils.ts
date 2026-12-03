import { clsx, type ClassValue } from "clsx"
import { twMerge } from "tailwind-merge"
import type { TaskDetailResponse, TaskEvent } from "../types/task"
import { getSafeExternalUrl } from "./safeUrl"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/**
 * GitHub App integration configuration and helper functions.
 */
export function getGitHubAppInstallationUrl(): string {
  // A configured URL is used only if it is a safe absolute https URL; anything else falls back.
  const customUrl = getSafeExternalUrl(import.meta.env.VITE_GITHUB_APP_INSTALLATION_URL)
  if (customUrl) {
    return customUrl
  }

  const rawSlug = String(import.meta.env.VITE_GITHUB_APP_SLUG || "").trim()
  // GitHub App slugs are lowercase letters, digits and hyphens; reject anything that could alter the path.
  const appSlug = /^[a-z0-9-]+$/i.test(rawSlug) ? rawSlug : "ai-dev-platform-local"
  return `https://github.com/apps/${encodeURIComponent(appSlug)}/installations/new`
}

/**
 * Resolves the decision's associated plan version using explicit precedence:
 * 1. event.details.plan_version
 * 2. task.approved_plan_version
 * 3. task.plan_version
 */
export function getDecisionPlanVersion(evt: TaskEvent, task: TaskDetailResponse): number | string {
  const detailVersion = evt.details?.plan_version
  if (typeof detailVersion === "number" && !Number.isNaN(detailVersion)) {
    return detailVersion
  }
  if (typeof detailVersion === "string" && detailVersion.trim() !== "") {
    const parsed = Number(detailVersion)
    if (!Number.isNaN(parsed)) {
      return parsed
    }
  }
  if (typeof task.approved_plan_version === "number") {
    return task.approved_plan_version
  }
  return task.plan_version
}

/** Turn an API enum like "IN_USE" or "RUNNING" into readable sentence case ("In use", "Running"). */
export function humanizeEnum(value: string | null | undefined): string {
  if (!value) return '';
  const words = value.replace(/[_-]+/g, ' ').trim().toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
