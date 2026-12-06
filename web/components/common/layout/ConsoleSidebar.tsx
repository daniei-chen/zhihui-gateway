'use client';

import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import Link from 'next/link';
import {usePathname, useRouter} from 'next/navigation';
import {ChevronLeft, ChevronRight} from 'lucide-react';
import {BrandHome} from '@/components/common/layout/BrandHome';
import {splitByGroup} from '@/lib/dock-groups';
import type {FloatingDockItem} from '@/components/ui/floating-dock';

const COLLAPSE_STORAGE_KEY = 'zhihui-gateway:sidebar-collapsed';

type Indicator = {top: number; height: number; ready: boolean};
type DragSelection = {
  pointerId: number;
  startX: number;
  startY: number;
  startHref: string;
  destinationHref: string;
  moved: boolean;
};

export function ConsoleSidebar({items}: {items: FloatingDockItem[]}) {
  const pathname = usePathname();
  const router = useRouter();
  const [collapsed, setCollapsed] = useState(false);
  const [preferencesLoaded, setPreferencesLoaded] = useState(false);
  const [previewHref, setPreviewHref] = useState<string | null>(null);
  const [indicator, setIndicator] = useState<Indicator>({top: 0, height: 40, ready: false});
  const navigationRef = useRef<HTMLElement>(null);
  const itemRefs = useRef<Record<string, HTMLAnchorElement | null>>({});
  const dragRef = useRef<DragSelection | null>(null);
  const suppressClickRef = useRef(false);

  useEffect(() => {
    const frame = window.requestAnimationFrame(() => {
      try {
        setCollapsed(window.localStorage.getItem(COLLAPSE_STORAGE_KEY) === 'true');
      } catch {
        setCollapsed(false);
      }
      setPreferencesLoaded(true);
    });
    return () => window.cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    if (!preferencesLoaded) return;
    document.documentElement.dataset.zhihuiSidebar = collapsed ? 'collapsed' : 'expanded';
    try {
      window.localStorage.setItem(COLLAPSE_STORAGE_KEY, String(collapsed));
    } catch {
      // The current window can still use its selected sidebar width.
    }
    return () => { delete document.documentElement.dataset.zhihuiSidebar; };
  }, [collapsed, preferencesLoaded]);

  const destinationItems = items.filter(item => item.href);
  const groups = splitByGroup(destinationItems);
  const actionItems = items.filter(item => !item.href);
  const currentHref = destinationItems.find(item => pathname === item.href
    || pathname.startsWith(`${item.href}/`))?.href ?? '/dashboard';
  const selectedHref = previewHref ?? currentHref;

  useLayoutEffect(() => {
    const selected = itemRefs.current[selectedHref];
    const navigation = navigationRef.current;
    if (!selected || !navigation) return;

    const bounds = selected.getBoundingClientRect();
    const container = navigation.getBoundingClientRect();
    setIndicator({top: bounds.top - container.top + navigation.scrollTop,
      height: bounds.height, ready: true});
  }, [selectedHref, collapsed]);

  function handlePointerDown(event: React.PointerEvent<HTMLAnchorElement>, href: string) {
    if (event.button !== 0 || !event.isPrimary) return;
    const link = event.currentTarget;
    link.setPointerCapture(event.pointerId);
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      startHref: href,
      destinationHref: href,
      moved: false,
    };
  }

  function handlePointerMove(event: React.PointerEvent<HTMLElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId || event.buttons !== 1) return;

    if (!drag.moved && Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < 8) return;
    drag.moved = true;

    const target = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLAnchorElement>(
      '[data-sidebar-href]',
    );
    const href = target?.dataset.sidebarHref;
    if (href) {
      drag.destinationHref = href;
      setPreviewHref(href);
    }
  }

  function finishPointerSelection(event: React.PointerEvent<HTMLElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    dragRef.current = null;

    if (drag.moved && drag.destinationHref !== drag.startHref) {
      event.preventDefault();
      router.push(drag.destinationHref);
      suppressClickRef.current = true;
      window.setTimeout(() => { suppressClickRef.current = false; }, 250);
    }
    setPreviewHref(null);
  }

  function cancelPointerSelection(event: React.PointerEvent<HTMLElement>) {
    if (dragRef.current?.pointerId !== event.pointerId) return;
    dragRef.current = null;
    setPreviewHref(null);
  }

  function handleClickCapture(event: React.MouseEvent<HTMLElement>) {
    if (!suppressClickRef.current) return;
    event.preventDefault();
    event.stopPropagation();
  }

  return (
    <aside className="zh-console-sidebar" aria-label="主导航">
      <div className="zh-console-sidebar-header">
        <BrandHome />
        <button
          type="button"
          className="zh-console-sidebar-toggle"
          aria-label={collapsed ? '展开侧边栏' : '收起侧边栏'}
          aria-expanded={!collapsed}
          title={collapsed ? '展开侧边栏' : '收起侧边栏'}
          onClick={() => setCollapsed(value => !value)}
        >
          {collapsed ? <ChevronRight size={16} /> : <ChevronLeft size={16} />}
        </button>
      </div>

      <nav
        ref={navigationRef}
        className="zh-console-sidebar-navigation"
        aria-label="控制台页面"
        onPointerMove={handlePointerMove}
        onPointerUp={finishPointerSelection}
        onPointerCancel={cancelPointerSelection}
        onClickCapture={handleClickCapture}
      >
        <span
          className={`zh-console-sidebar-indicator ${indicator.ready ? 'is-ready' : ''}`}
          style={{transform: `translateY(${indicator.top}px)`, height: indicator.height}}
          aria-hidden="true"
        />
        {groups.map(group => (
          <section className="zh-console-sidebar-group" key={group.key}>
            <h2 className="zh-console-sidebar-group-label">{group.label}</h2>
            <div className="zh-console-sidebar-items">
              {group.items.map(item => {
                const href = item.href as string;
                const selected = selectedHref === href;
                return (
                  <Link
                    key={href}
                    ref={element => { itemRefs.current[href] = element; }}
                    href={href}
                    className="zh-console-sidebar-item"
                    data-sidebar-href={href}
                    data-selected={selected ? 'true' : undefined}
                    aria-label={item.title}
                    aria-current={currentHref === href ? 'page' : undefined}
                    title={collapsed ? item.title : undefined}
                    onPointerDown={event => handlePointerDown(event, href)}
                    onLostPointerCapture={() => {
                      if (dragRef.current?.startHref === href) dragRef.current = null;
                    }}
                  >
                    <span className="zh-console-sidebar-icon">{item.icon}</span>
                    <span className="zh-console-sidebar-label">{item.title}</span>
                  </Link>
                );
              })}
            </div>
          </section>
        ))}
      </nav>

      <div className="zh-console-sidebar-actions">
        {actionItems.map(item => (
          <div className="zh-console-sidebar-action" key={item.title} title={collapsed ? item.title : undefined}>
            <span className="zh-console-sidebar-icon">{item.customComponent ?? item.icon}</span>
            <span className="zh-console-sidebar-label">{item.title}</span>
          </div>
        ))}
      </div>
    </aside>
  );
}
