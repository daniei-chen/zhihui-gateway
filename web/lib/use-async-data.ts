'use client';

import {useCallback, useLayoutEffect, useRef, useState} from 'react';
import {asyncFlags, depMode, shareJson, splitSettled, type DepPrints, type FetchMode} from '@/lib/async-state';

/** 字段名 → 取数函数 */
export type AsyncFetchers<T> = {[K in keyof T]: () => Promise<T[K]>};

interface ReadSnapshot<T> {
  scope: DepPrints;
  values: Partial<T>;
  errors: Partial<Record<keyof T, unknown>>;
  pending: boolean;
}

export interface AsyncAllState<T> {
  /**
   * 已成功取到的字段。
   *
   * 刷新时某个字段失败，它**保留上一次的值**——那份数据仍然是对的，只是可能
   * 不是最新的。清成空会让整块内容凭空消失，比显示旧值更糟。
   */
  values: Partial<T>;
  /** 失败的字段 → 原因。成功的字段不会出现在这里，可用来数「有几项没刷上」 */
  errors: Partial<Record<keyof T, unknown>>;
  /** 首屏未就绪（还没拿到任何数据）→ 该显示骨架 */
  isInitialLoading: boolean;
  /** 首屏彻底失败（一个字段都没成功）→ 该显示错误态与「重试」 */
  isInitialFailed: boolean;
  /** 已有数据、后台正在刷新 → 内容保持不变，仅用于 aria-busy 这类轻提示 */
  isRefreshing: boolean;
  /**
   * 重新拉取一次（保留现有数据）。
   *
   * **返回本次刷新是否全部成功**，并在这次请求落地后才 resolve。需要它的场景是
   * 「先做一个写操作、再刷新列表」——密钥页建完密钥后要能区分「创建失败」与
   * 「建好了但列表没刷上」，后者绝不能报成前者（用户会以为没建成功、再点一次，
   * 于是建出重复密钥）。
   *
   * 不需要这个信息的调用方照旧忽略返回值即可（`onRetry={reload}`）。
   * 定时刷新使用 `refresh`，避免反复废弃仍在进行的慢请求。
   */
  reload: () => Promise<boolean>;
  /** Background refresh joins an existing request instead of superseding it. */
  refresh: () => Promise<boolean>;
}

/**
 * 并发取多个字段，并把「首屏」与「后台刷新」两种状态区分开。
 *
 * 为什么需要它：这几页都是「进页面就并发拉几份数据 + 心跳定时重拉」，而原先
 * 每页各写一遍 `Promise.allSettled` + 若干个 useState，于是各自漏掉同一批东西
 * ——没有加载态（首屏把「还没取到」显示成「暂无数据」）、没有错误态（失败只弹
 * 一个几秒后消失的 toast）、切换版本时旧数据仍留在屏幕上（标题已经改成国际版，
 * 数字还是国内版的）。把这段逻辑收成一个 hook，各页只需声明「我要哪几份数据」。
 *
 * 状态怎么推导、为什么这么推导，都在 lib/async-state.ts 里（纯函数，可单独测）。
 *
 * @param fetchers 字段名 → 取数函数。可以内联写箭头函数，不必用 useMemo 包。
 * @param deps     数据上下文（例如 [realm]）。**变了就重取，且先清空旧数据**：
 *                 旧数据属于旧上下文，留着会显示成新上下文的数字。
 * @param refreshDeps 同一上下文里的查询范围（例如翻页用的 [page]）。**变了只重取，
 *                 不清空**——现有内容留在屏幕上直到新数据到达。翻页是高频操作，
 *                 清空会让每翻一页闪一次骨架。
 */
export function useAsyncAll<T extends Record<string, unknown>>(
  fetchers: AsyncFetchers<T>,
  deps: readonly unknown[] = [],
  refreshDeps: readonly unknown[] = [],
  options: {enabled?: boolean; progressive?: boolean} = {},
): AsyncAllState<T> {
  const enabled = options.enabled !== false;
  const depsKey = JSON.stringify(deps);
  const refreshKey = JSON.stringify(refreshDeps);
  const [snapshot, setSnapshot] = useState<ReadSnapshot<T>>(() => ({
    scope: {context: depsKey, query: refreshKey}, values: {}, errors: {}, pending: true,
  }));
  let view = snapshot;
  const contextChanged = snapshot.scope.context !== depsKey;
  if (contextChanged || snapshot.scope.query !== refreshKey) {
    // The old data must disappear in the same render as its old context.
    view = {
      scope: {context: depsKey, query: refreshKey},
      values: contextChanged ? {} : snapshot.values,
      errors: contextChanged ? {} : snapshot.errors,
      pending: true,
    };
    setSnapshot(view);
  }
  const {scope, values, errors, pending} = view;

  /**
   * 请求序号：只让**最新一次**发起的请求写状态。
   *
   * 两种会撞车的情形：
   *  · 切换版本（deps 变化）——旧版本的请求可能后到，把新版本的数据覆盖掉，
   *    界面上就出现「标题写着国际版、数字还是国内版」；
   *  · 心跳与手动重试交叠——先发的慢、后发的快，先发的那份回来时反而成了最新。
   * 每次发起自增，回来时对不上就整包丢弃。
   */
  const seq = useRef(0);
  const active = useRef<{sequence: number; promise: Promise<boolean>} | null>(null);

  /**
   * fetchers 每次渲染都是新对象（调用方写的是内联箭头函数），不能进依赖数组；
   * 用 ref 取最新的一份，`run` 才能保持稳定。同 lib/use-heartbeat.ts 的做法。
   */
  const ref = useRef(fetchers);
  const enabledRef = useRef(enabled);
  const progressiveRef = useRef(options.progressive === true);
  const scopeRef = useRef(scope);
  useLayoutEffect(() => {
    ref.current = fetchers;
    enabledRef.current = enabled;
    progressiveRef.current = options.progressive === true;
    scopeRef.current = scope;
  }, [fetchers, enabled, options.progressive, scope]);

  const fetchSnapshot = useCallback((mode: FetchMode): Promise<boolean> => {
    const mine = ++seq.current;
    const owner = scopeRef.current;
    const publish = (update: (previous: ReadSnapshot<T>) => ReadSnapshot<T>) => {
      if (mine === seq.current) {
        setSnapshot(previous => previous.scope === owner ? update(previous) : previous);
      }
    };

    const keys = Object.keys(ref.current) as (keyof T)[];
    // Publish each field as it settles; billing or a slow pool cannot hold the
    // already-ready cards hostage. The generation fence applies to every write.
    const currentFetchers = ref.current;
    const progressive = progressiveRef.current;
    const results = keys.map((key) => Promise.resolve().then(currentFetchers[key]).then(value => {
      if (progressive) publish(previous => {
        const errors = {...previous.errors};
        delete errors[key];
        return {...previous, errors, values: shareJson(previous.values, {...previous.values, [key]: value})};
      });
      return {status: 'fulfilled' as const, value};
    }, error => {
      if (progressive) publish(previous => ({...previous, errors: {...previous.errors, [key]: error}}));
      return {status: 'rejected' as const, reason: error};
    }));
    const promise = Promise.all(results).then((settled) => {
      // 过期响应：整包丢弃。这里**返回 true 而不是 false**——这一次的成败已经
      // 不作数了（更新的那次请求才是权威），而返回 false 会让调用方凭空报一次
      // 失败（「建好了但刷新失败」这种提示会误弹）。宁可不说，也不要误报。
      if (mine !== seq.current) return true;

      const fresh = splitSettled(keys as string[], settled);
      publish(previous => {
        if (progressive) return {...previous, pending: false};
        const values = mode === 'initial' ? fresh.values
          : shareJson(previous.values, {...previous.values, ...fresh.values});
        return {...previous, values: values as Partial<T>,
          errors: fresh.errors as Partial<Record<keyof T, unknown>>, pending: false};
      });
      // 只要还有字段没取到就算「没全部成功」。调用方据此决定要不要提示用户。
      return Object.keys(fresh.errors).length === 0;
    }).finally(() => {
      if (active.current?.sequence === mine) active.current = null;
    });
    active.current = {sequence: mine, promise};
    return promise;
  }, []);

  /**
   * 上一次的依赖指纹。`context` 初值取 null，于是首屏一定算出 'initial'——
   * 不需要在挂载时额外补一次请求；`query` 初值取当前值，挂载时不该因为
   * 「查询范围从无到有」而多打一次。
   *
   * 两种依赖的区别与「同时变化时听谁的」，都在 lib/async-state.ts 的 depMode 里
   * （纯函数，可单独测）。
   */
  const prints = useRef<DepPrints>({context: null, query: refreshKey});
  const interrupted = useRef(false);

  useLayoutEffect(() => () => {
    // Invalidate unmounted scopes, including React Strict Mode's effect replay.
    enabledRef.current = false;
    seq.current += 1;
    active.current = null;
    prints.current.context = null;
  }, []);

  useLayoutEffect(() => {
    if (!enabled) {
      interrupted.current ||= active.current !== null;
      seq.current += 1;
      active.current = null;
      return;
    }
    const next: DepPrints = {context: depsKey, query: refreshKey};
    // Pausing a completed scope must not reload it and erase unsaved form edits.
    // An interrupted request still needs replacement when the scope resumes.
    const mode = depMode(prints.current, next, interrupted.current);
    interrupted.current = false;
    prints.current = next;
    // 首屏这次不需要知道成败（成败已由 isInitialLoading / isInitialFailed 表达），
    // 显式 void 掉，表明不是漏写了 await。
    if (mode) void fetchSnapshot(mode);
  }, [depsKey, refreshKey, enabled, fetchSnapshot]);

  const run = useCallback((background: boolean) => {
    if (!enabledRef.current) return Promise.resolve(true);
    if (background && active.current?.sequence === seq.current) return active.current.promise;
    const owner = scopeRef.current;
    setSnapshot(previous => previous.scope === owner && !previous.pending
      ? {...previous, pending: true} : previous);
    return fetchSnapshot('refresh');
  }, [fetchSnapshot]);
  const reload = useCallback(() => run(false), [run]);
  const refresh = useCallback(() => run(true), [run]);

  return {
    values,
    errors,
    ...asyncFlags(values, errors, enabled && pending),
    reload,
    refresh,
  };
}
