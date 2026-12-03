import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { BrandMark } from '../components/shared/BrandMark';
import { Login } from '../pages/Login';
import { Tooltip } from '../components/ui/Tooltip';
import { resetTooltipWarmup } from '../lib/tooltipWarmup';
import { useShake } from '../hooks/useShake';
import { useAppStore } from '../stores/useAppStore';

function ShakeHarness() {
  const { shakeClassName, triggerShake } = useShake();
  return (
    <div>
      <input aria-label="Secret input" className={shakeClassName} />
      <button type="button" onClick={triggerShake}>
        Submit invalid
      </button>
    </div>
  );
}

describe('MoonLit brand, theme switching, and reactive motion primitives', () => {
  beforeEach(() => {
    resetTooltipWarmup();
    document.documentElement.classList.remove('dark', 'theme-switching');
  });

  afterEach(() => {
    vi.useRealTimers();
    resetTooltipWarmup();
  });

  it('renders MoonLit crescent BrandMark with unique gradient IDs across multiple instances', () => {
    const { container } = render(
      <div>
        <BrandMark />
        <BrandMark />
      </div>
    );

    const gradients = Array.from(container.querySelectorAll('linearGradient')).map((g) => g.id);
    expect(gradients).toHaveLength(2);
    expect(gradients[0]).not.toBe(gradients[1]);
    expect(container.querySelectorAll('svg')).toHaveLength(2);
  });

  it('renders MoonLit wordmark and headline on Login', () => {
    render(
      <MemoryRouter initialEntries={['/login']}>
        <Login />
      </MemoryRouter>
    );

    expect(screen.getByText('MoonLit')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Continue with GitHub/i })).toBeInTheDocument();
  });

  it('adds .theme-switching and updates meta theme-color on toggleTheme', () => {
    let meta = document.querySelector('meta[name="theme-color"]');
    if (!meta) {
      meta = document.createElement('meta');
      meta.setAttribute('name', 'theme-color');
      document.head.appendChild(meta);
    }

    useAppStore.getState().setTheme('light');
    expect(document.documentElement.classList.contains('dark')).toBe(false);
    expect(document.documentElement.classList.contains('theme-switching')).toBe(true);
    expect(meta.getAttribute('content')).toBe('#FFFFFF');

    useAppStore.getState().toggleTheme();
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    expect(document.documentElement.classList.contains('theme-switching')).toBe(true);
    expect(meta.getAttribute('content')).toBe('#0A0A0A');
  });

  it('delays initial Tooltip open, then opens subsequent sibling tooltips immediately while warm', () => {
    vi.useFakeTimers();

    render(
      <div>
        <Tooltip content="Explorer Studio">
          <button type="button">Explorer</button>
        </Tooltip>
        <Tooltip content="Chat Studio">
          <button type="button">Chat</button>
        </Tooltip>
      </div>
    );

    const firstTrigger = screen.getByRole('button', { name: 'Explorer' }).parentElement!;
    const secondTrigger = screen.getByRole('button', { name: 'Chat' }).parentElement!;

    fireEvent.pointerEnter(firstTrigger);
    expect(screen.queryByRole('tooltip')).toBeNull();

    act(() => {
      vi.advanceTimersByTime(360);
    });
    expect(screen.getByRole('tooltip')).toHaveTextContent('Explorer Studio');

    fireEvent.pointerLeave(firstTrigger);
    fireEvent.pointerEnter(secondTrigger);
    expect(screen.getByText('Chat Studio')).toHaveAttribute('role', 'tooltip');
  });

  it('applies and clears ci-shake class after 380ms via useShake', () => {
    vi.useFakeTimers();
    const origRaf = window.requestAnimationFrame;
    const origCancelRaf = window.cancelAnimationFrame;
    window.requestAnimationFrame = (cb: FrameRequestCallback) => {
      cb(0);
      return 1;
    };
    window.cancelAnimationFrame = () => {};

    try {
      render(<ShakeHarness />);
      const input = screen.getByLabelText('Secret input');
      expect(input.className).not.toContain('ci-shake');

      fireEvent.click(screen.getByRole('button', { name: 'Submit invalid' }));
      expect(input.className).toContain('ci-shake');

      act(() => {
        vi.advanceTimersByTime(400);
      });
      expect(input.className).not.toContain('ci-shake');
    } finally {
      window.requestAnimationFrame = origRaf;
      window.cancelAnimationFrame = origCancelRaf;
    }
  });
});
