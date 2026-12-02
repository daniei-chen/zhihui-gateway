'use client';

import {useEffect, useLayoutEffect, useRef} from 'react';

/**
 * 心跳刷新：页面停留期间按固定间隔重新拉取数据。
 *
 * 有了它就不需要页面上再放一个「刷新」按钮——浏览器自带的刷新也能用。
 * 两个细节：
 *  - 标签页不可见时跳过刷新（浏览器本来也会把定时器节流到约 1 次/分钟，
 *    与其让它零星触发，不如明确跳过）；
 *  - 重新切回该标签页时立即刷新一次，避免看到切走之前的旧数据。
 */
export function useHeartbeat(fn: () => unknown | Promise<unknown>, ms: number) {
  // Publish only committed callbacks. A suspended/abandoned render must not
  // change the callback used by the still-visible page's timer.
  const ref = useRef(fn);
  useLayoutEffect(() => { ref.current = fn; }, [fn]);

  useEffect(() => {
    let busy = false;
    let alive = true;
    const tick = () => {
      if (!alive || document.hidden || busy) return;
      busy = true;
      void Promise.resolve().then(() => { if (alive) return ref.current(); }).catch(() => {
        // Data hooks own visible error state; the timer must remain recoverable.
      }).finally(() => { busy = false; });
    };
    const timer = window.setInterval(tick, ms);
    document.addEventListener('visibilitychange', tick);
    return () => {
      alive = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [ms]);
}
