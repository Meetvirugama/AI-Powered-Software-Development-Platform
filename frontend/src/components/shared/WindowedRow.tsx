import { useEffect, useRef, useState, type ReactNode } from 'react';

const listeners = new WeakMap<Element, (entry: IntersectionObserverEntry) => void>();
let observer: IntersectionObserver | undefined;

function observe(row: HTMLElement, listener: (entry: IntersectionObserverEntry) => void) {
  observer ??= new IntersectionObserver((entries) => {
    for (const entry of entries) listeners.get(entry.target)?.(entry);
  }, { rootMargin: '160px 0px', scrollMargin: '160px 0px' });
  const activeObserver = observer;
  listeners.set(row, listener);
  activeObserver.observe(row);
  return () => {
    activeObserver.unobserve(row);
    listeners.delete(row);
  };
}

/** Retain a measured scroll footprint for offscreen rows whose content can resize. */
export function WindowedRow({
  enabled, estimatedHeight, keepMounted = false, initiallyVisible = false, children,
}: {
  enabled: boolean;
  estimatedHeight: number;
  keepMounted?: boolean;
  initiallyVisible?: boolean;
  children: () => ReactNode;
}) {
  const row = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(initiallyVisible);
  const [height, setHeight] = useState<number>();
  const [focused, setFocused] = useState(false);
  const canWindow = enabled && typeof IntersectionObserver !== 'undefined';
  const mounted = !canWindow || keepMounted || visible || focused;

  useEffect(() => {
    if (!canWindow || !row.current) return;
    return observe(row.current, (entry) => {
      if (!entry.isIntersecting && entry.boundingClientRect.height > 0) {
        setHeight(entry.boundingClientRect.height);
      }
      setVisible(entry.isIntersecting);
    });
  }, [canWindow]);

  if (!canWindow) return children();

  return (
    <div
      ref={row}
      style={mounted ? undefined : { height: height ?? estimatedHeight }}
      onFocus={() => setFocused(true)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setFocused(false);
      }}
    >
      {mounted && children()}
    </div>
  );
}
