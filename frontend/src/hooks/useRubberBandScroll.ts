import { useEffect, useRef } from 'react';
import { animate, useMotionValue } from 'motion/react';

const RESISTANCE_FACTOR = 140;
const MAX_OVERSCROLL_PX = 48;

/**
 * Adds progressive horizontal overscroll resistance past rail edges and springs back cleanly with release velocity.
 */
export function useRubberBandScroll<T extends HTMLElement = HTMLDivElement>() {
  const containerRef = useRef<T | null>(null);
  const x = useMotionValue(0);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    let dragging = false;
    let lastClientX = 0;
    let lastTimestamp = 0;
    let velocityPx = 0;
    let rawOverscroll = 0;

    function resist(delta: number): number {
      const magnitude = Math.abs(delta);
      const damped = (magnitude / (1 + magnitude / RESISTANCE_FACTOR)) * 0.6;
      return Math.sign(delta) * Math.min(MAX_OVERSCROLL_PX, damped);
    }

    function onTouchStart(e: TouchEvent) {
      if (e.touches.length !== 1) return;
      dragging = true;
      lastClientX = e.touches[0].clientX;
      lastTimestamp = performance.now();
      velocityPx = 0;
      rawOverscroll = 0;
    }

    function onTouchMove(e: TouchEvent) {
      if (!dragging || !el || e.touches.length !== 1) return;
      const now = performance.now();
      const clientX = e.touches[0].clientX;
      const dx = clientX - lastClientX;
      const dt = Math.max(1, now - lastTimestamp);
      velocityPx = (dx / dt) * 1000;
      lastClientX = clientX;
      lastTimestamp = now;

      const maxScrollLeft = Math.max(0, el.scrollWidth - el.clientWidth);
      const atStart = el.scrollLeft <= 1;
      const atEnd = el.scrollLeft >= maxScrollLeft - 1;

      if ((atStart && dx > 0) || (atEnd && dx < 0) || rawOverscroll !== 0) {
        rawOverscroll += dx;
        if (atStart && rawOverscroll < 0) rawOverscroll = 0;
        if (atEnd && rawOverscroll > 0) rawOverscroll = 0;
        x.set(resist(rawOverscroll));
      }
    }

    function releaseSpring() {
      if (!dragging) return;
      dragging = false;
      rawOverscroll = 0;
      if (x.get() !== 0) {
        animate(x, 0, {
          type: 'spring',
          duration: 0.5,
          bounce: 0,
          velocity: velocityPx,
        });
      }
    }

    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchmove', onTouchMove, { passive: true });
    el.addEventListener('touchend', releaseSpring, { passive: true });
    el.addEventListener('touchcancel', releaseSpring, { passive: true });

    return () => {
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchmove', onTouchMove);
      el.removeEventListener('touchend', releaseSpring);
      el.removeEventListener('touchcancel', releaseSpring);
    };
  }, [x]);

  return { containerRef, x };
}
