'use client';

import {useLayoutEffect, useMemo, useRef, useState, type SetStateAction} from 'react';
import {useAuth} from '@/lib/auth-context';
import {usePlatform} from '@/lib/platform-context';
import {useRealm} from '@/lib/realm-context';
import {errText} from '@/lib/api';
import {notify} from '@/lib/toast';

/** Own a dialog draft and its writes for one committed target and identity. */
export function useDialogForm<T>({open, target, initial}: {
  open: boolean;
  target: string;
  initial: () => T;
}) {
  const {isAdmin, me} = useAuth();
  const {platform} = usePlatform();
  const {realm} = useRealm();
  const owner = useMemo(() => ({open, target, isAdmin, username: me?.username,
    role: me?.role, platform, realm}),
  [open, target, isAdmin, me?.username, me?.role, platform, realm]);
  const createView = () => ({owner, form: initial(), request: null as symbol | null});
  const [view, setView] = useState(createView);
  let state = view;
  if (state.owner !== owner) {
    state = createView();
    setView(state);
  }

  const lifecycle = useRef({owner, active: false, request: null as symbol | null});
  useLayoutEffect(() => {
    const scope = {owner, active: open && isAdmin, request: null as symbol | null};
    lifecycle.current = scope;
    return () => { scope.active = false; };
  }, [owner, open, isAdmin]);

  function setForm(next: SetStateAction<T>) {
    if (!open || !isAdmin) return;
    setView(value => value.owner === owner ? {...value,
      form: typeof next === 'function' ? (next as (previous: T) => T)(value.form) : next,
    } : value);
  }

  async function run(action: (current: () => boolean) => Promise<void>) {
    const scope = lifecycle.current;
    if (!scope.active || scope.owner !== owner || scope.request !== null) return;
    const request = Symbol('dialog-write');
    scope.request = request;
    setView(value => value.owner === owner ? {...value, request} : value);
    const current = () => scope.active && lifecycle.current === scope && scope.request === request;
    try {
      await action(current);
    } catch (error) {
      if (current()) notify.err(errText(error));
    } finally {
      if (current()) {
        scope.request = null;
        setView(value => value.owner === owner && value.request === request
          ? {...value, request: null} : value);
      }
    }
  }

  const busy = state.request !== null;
  return {owner, form: state.form, setForm, run, busy, disabled: busy || !open || !isAdmin};
}
