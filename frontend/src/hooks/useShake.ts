import { useCallback, useEffect, useRef, useState } from 'react';

const SHAKE_DURATION_MS = 380;

/**
 * Triggers a 360ms GPU-composited horizontal error shake on invalid submissions or form errors.
 */
export function useShake(initialShaking = false) {
  const [isShaking, setIsShaking] = useState(initialShaking);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const rafRef = useRef<number | null>(null);

  const clearTimers = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (rafRef.current !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
  }, []);

  const triggerShake = useCallback(() => {
    clearTimers();
    setIsShaking(false);
    const arm = () => {
      setIsShaking(true);
      timerRef.current = setTimeout(() => {
        setIsShaking(false);
        timerRef.current = null;
      }, SHAKE_DURATION_MS);
    };

    if (typeof requestAnimationFrame === 'function') {
      rafRef.current = requestAnimationFrame(() => {
        rafRef.current = null;
        arm();
      });
    } else {
      arm();
    }
  }, [clearTimers]);

  useEffect(() => clearTimers, [clearTimers]);

  return {
    isShaking,
    shakeClassName: isShaking ? 'ci-shake' : '',
    triggerShake,
  };
}
