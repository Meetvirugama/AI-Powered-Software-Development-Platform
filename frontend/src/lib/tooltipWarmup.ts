const FIRST_OPEN_DELAY_MS = 350;
const WARMUP_COOLDOWN_MS = 450;

let isGroupWarm = false;
let cooldownTimer: ReturnType<typeof setTimeout> | null = null;

export const TOOLTIP_FIRST_OPEN_DELAY_MS = FIRST_OPEN_DELAY_MS;

export function isTooltipGroupWarm(): boolean {
  return isGroupWarm;
}

export function markTooltipGroupWarm(): void {
  if (cooldownTimer !== null) {
    clearTimeout(cooldownTimer);
    cooldownTimer = null;
  }
  isGroupWarm = true;
}

export function scheduleTooltipGroupCooldown(): void {
  if (cooldownTimer !== null) {
    clearTimeout(cooldownTimer);
  }
  cooldownTimer = setTimeout(() => {
    isGroupWarm = false;
    cooldownTimer = null;
  }, WARMUP_COOLDOWN_MS);
}

/** Reset warm-up state cleanly in isolated unit tests. */
export function resetTooltipWarmup(): void {
  if (cooldownTimer !== null) {
    clearTimeout(cooldownTimer);
    cooldownTimer = null;
  }
  isGroupWarm = false;
}
