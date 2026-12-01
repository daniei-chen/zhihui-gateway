'use client';

import {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {accountApi, errText} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {TaskRunStatus} from '@/lib/types';
import {useAuth} from '@/lib/auth-context';
import {usePlatform} from '@/lib/platform-context';
import {useRealm} from '@/lib/realm-context';

export type TaskRunMode = 'preview' | 'claim' | 'full';

interface TaskScope {
  owner: object;
  active: boolean;
  sequence: number;
  status: TaskRunStatus | null;
  error: boolean;
  timer: ReturnType<typeof setTimeout> | null;
  read: {sequence: number; controller: AbortController; promise: Promise<TaskRunStatus | null>} | null;
}

function validStatus(value: unknown): value is TaskRunStatus {
  if (!value || typeof value !== 'object') return false;
  const data = value as Record<string, unknown>;
  return typeof data.running === 'boolean' && typeof data.available === 'boolean'
    && typeof data.mode === 'string' && typeof data.target === 'string'
    && Array.isArray(data.lines) && data.lines.every(line => typeof line === 'string')
    && (data.tasks === undefined || (Array.isArray(data.tasks) && data.tasks.every(item => item
      && typeof item.code === 'string' && typeof item.line === 'string'
      && ['pending', 'claimed', 'skipped', 'failed'].includes(item.state)
      && typeof item.count === 'number')));
}

/**
 * 活动任务的状态轮询与动作（任务页的全局面板、账号页的单号弹窗共用）。
 *
 * 两处以前各写一份同样的 load / start / stop / 定时器，注释里还互相
 * 「与 XX 同一策略」—— 改一处漏一处时，两个入口的行为就会分叉。抽出这一
 * 份之后：运行中 2 秒轮询、空闲 15 秒、`onFinished` 只在「运行 → 停止」
 * 那一刻触发一次。
 *
 * @param target  `ALL`（全部账号）或单个账号 uid
 * @param enabled 弹窗关闭时传 false，停止轮询；重新打开会从当前状态继续
 * @param onFinished 一次执行结束时通知调用方（例如刷新账号列表）
 */
export function useTaskRun({
  target,
  enabled = true,
  onFinished,
}: {
  target: string;
  enabled?: boolean;
  onFinished?: () => void;
}) {
  const {t, tp} = useI18n();
  const {isAdmin, me} = useAuth();
  const {platform} = usePlatform();
  const {realm} = useRealm();
  const owner = useMemo(() => ({enabled, target, isAdmin, username: me?.username,
    role: me?.role, platform, realm}),
  [enabled, target, isAdmin, me?.username, me?.role, platform, realm]);
  const initial = () => ({owner: owner as object, status: null as TaskRunStatus | null,
    error: false, confirmFull: false});
  const [snapshot, setSnapshot] = useState(initial);
  let view = snapshot;
  if (view.owner !== owner) {
    view = initial();
    setSnapshot(view);
  }
  const [pendingAction, setPendingAction] = useState<symbol | null>(null);
  // The runner is a backend singleton: retain one command lock across target
  // changes and closing/reopening, until the original command has settled.
  const actionPending = useRef<symbol | null>(null);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const scopeRef = useRef<TaskScope>({owner, active: false, sequence: 0,
    status: null, error: false, timer: null, read: null});
  // 回调放进 ref：调用方每次渲染都可能传一个新函数，若放进 effect 依赖，
  // 轮询会被反复推倒重来（多发请求、丢失「刚刚跑完」的边沿）。
  const finishedRef = useRef(onFinished);
  useLayoutEffect(() => { finishedRef.current = onFinished; }, [onFinished]);

  const load = useCallback(function readStatus(scope: TaskScope, force = false): Promise<TaskRunStatus | null> {
    if (!scope.active || scopeRef.current !== scope) return Promise.resolve(null);
    if (!force && scope.read) return scope.read.promise;
    const sequence = ++scope.sequence;
    scope.read?.controller.abort();
    if (scope.timer !== null) clearTimeout(scope.timer);
    scope.timer = null;
    const controller = new AbortController();
    const current = () => scope.active && scopeRef.current === scope && scope.sequence === sequence;
    let response: Promise<TaskRunStatus>;
    try { response = accountApi.taskRunStatus(controller.signal); }
    catch (error) { response = Promise.reject(error); }
    const promise = Promise.resolve(response).then(value => {
      if (!validStatus(value)) throw new Error('Invalid task status');
      return value;
    }).then(value => {
      if (!current()) return null;
      const finished = scope.status?.running === true && !value.running;
      scope.status = value;
      scope.error = false;
      setSnapshot(previous => previous.owner === scope.owner ? {...previous, status: value, error: false} : previous);
      if (finished) finishedRef.current?.();
      return value;
    }, () => {
      if (current()) {
        scope.error = true;
        setSnapshot(previous => previous.owner === scope.owner ? {...previous, error: true} : previous);
      }
      return null;
    }).finally(() => {
      if (!current()) return;
      scope.read = null;
      // Every authoritative read owns the next timer, including manual reads
      // after commands. An obsolete poll cannot restore an older cadence.
      scope.timer = setTimeout(() => readStatus(scope), scope.status?.running ? 2000 : 15000);
    });
    scope.read = {sequence, controller, promise};
    return promise;
  }, []);

  useLayoutEffect(() => {
    const scope: TaskScope = {owner, active: enabled, sequence: 0,
      status: null, error: false, timer: null, read: null};
    scopeRef.current = scope;
    return () => {
      scope.active = false;
      scope.sequence++;
      scope.read?.controller.abort();
      if (scope.timer !== null) clearTimeout(scope.timer);
      scope.timer = null;
    };
  }, [owner, enabled]);
  useEffect(() => { void load(scopeRef.current); }, [owner, load]);

  const act = useCallback(async <T,>(execute: () => Promise<T>, success: (value: T) => void, start: boolean) => {
    const scope = scopeRef.current;
    if (!isAdmin || !scope.active || scope.owner !== owner || actionPending.current !== null) return;
    if (start && (!scope.status?.available || scope.error || scope.status.running)) return;
    if (!start && !scope.status?.running) return;
    const request = Symbol('task-command');
    actionPending.current = request;
    setPendingAction(request);
    const current = () => scope.active && scopeRef.current === scope;
    try {
      const result = await execute();
      if (current()) success(result);
    } catch (e) {
      if (current()) notify.err(errText(e));
    } finally {
      try {
        // Even a failed command may have reached the runner. Verify its state
        // under the current reader's authority before releasing the command.
        const observer = scopeRef.current;
        if (mounted.current && observer.active) await load(observer, true);
      } finally {
        if (actionPending.current === request) {
          actionPending.current = null;
          if (mounted.current) setPendingAction(null);
        }
      }
    }
  }, [isAdmin, owner, load]);

  const run = useCallback((mode: TaskRunMode, confirm = false) => {
    if (!target.trim() || (mode === 'full' && confirm !== true)) return Promise.resolve();
    return act(() => accountApi.taskRunStart(mode, target, confirm), result => {
      if (result.ok) notify.ok(t('tasks.runStarted'), t(`tasks.runMode_${mode}`));
      else notify.err(tp(result.message));
    }, true);
  }, [act, t, tp, target]);
  const stop = useCallback(() => act(() => accountApi.taskRunStop(), r => {
      (r.ok ? notify.ok : notify.info)(tp(r.message));
  }, false), [act, tp]);
  const retry = useCallback(() => {
    const scope = scopeRef.current;
    return scope.owner === owner ? load(scope) : Promise.resolve(null);
  }, [owner, load]);
  const setConfirmFull = useCallback((value: boolean) => {
    if (value && !isAdmin) return;
    setSnapshot(previous => previous.owner === owner ? {...previous, confirmFull: value} : previous);
  }, [owner, isAdmin]);

  const busy = pendingAction !== null;
  const ready = enabled && isAdmin && !!target.trim() && !view.error && view.status?.available === true;
  return {status: view.status, busy, run, stop, ready, retry, error: view.error,
    loading: enabled && view.status === null && !view.error,
    canStop: enabled && isAdmin && !busy && view.status?.running === true,
    confirmFull: view.confirmFull, setConfirmFull};
}
