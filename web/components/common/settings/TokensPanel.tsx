'use client';

import {useLayoutEffect, useMemo, useRef, useState} from 'react';
import {KeyRound, Plus, Trash2} from 'lucide-react';
import {errText, tokenApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {fmtDateTime} from '@/lib/format';
import {useAsyncAll} from '@/lib/use-async-data';
import type {CreatedApiToken} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {CopyButton} from '@/components/ui/copy-button';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

type TokenForm = {
  name: string;
  scope: 'readonly' | 'admin';
  expires: 'never' | '30' | '90' | '365';
};

function newTokenView(owner: object) {
  return {owner, form: {name: '', scope: 'readonly', expires: 'never'} as TokenForm,
    created: null as CreatedApiToken | null, pending: null as symbol | null};
}

/**
 * 管理面「访问令牌」面板（见 docs/api-tokens.md）。
 *
 * 与「API 密钥」页的区别：密钥是发给**下游调模型**的网关凭据；令牌是给
 * **脚本 / CI 免登录调管理接口**用的。两者都只在创建时显示一次明文。
 *
 * 注意这里刻意**不做**成「令牌能管令牌」——创建 / 停用 / 删除令牌都必须用
 * 会话登录（服务端 `require_session_admin`），所以本页只有登录用户看得到。
 */
export function TokensPanel() {
  const {t} = useI18n();
  const {isAdmin, me} = useAuth();
  const owner = useMemo(() => ({isAdmin, username: me?.username, role: me?.role}),
    [isAdmin, me?.username, me?.role]);
  const [view, setView] = useState(() => newTokenView(owner));
  let state = view;
  if (state.owner !== owner) {
    state = newTokenView(owner);
    setView(state);
  }
  const {form, created} = state;
  const busy = state.pending !== null;
  const lifecycle = useRef({owner, active: false, request: null as symbol | null});
  useLayoutEffect(() => {
    const scope = {owner, active: true, request: null as symbol | null};
    lifecycle.current = scope;
    return () => { scope.active = false; };
  }, [owner]);

  const {values, errors, isInitialLoading, isRefreshing, reload} = useAsyncAll(
    {tokens: tokenApi.list}, [isAdmin, me?.username, me?.role]);
  const tokens = values.tokens ?? [];
  const readFailed = 'tokens' in errors;

  function setForm(next: TokenForm) {
    setView(current => current.owner === owner ? {...current, form: next} : current);
  }

  // The ref rejects duplicate clicks in the same turn. Ownership also fences
  // secrets, notifications and finalizers after a permission or user change.
  async function write(action: (current: () => boolean) => Promise<void>) {
    const scope = lifecycle.current;
    if (!isAdmin || !scope.active || scope.owner !== owner || scope.request !== null) return;
    const request = Symbol('token-write');
    scope.request = request;
    setView(current => current.owner === owner ? {...current, pending: request} : current);
    const current = () => scope.active && lifecycle.current === scope && scope.request === request;
    try {
      await action(current);
    } catch (e) {
      if (current()) notify.err(errText(e));
    } finally {
      if (current()) {
        scope.request = null;
        setView(value => value.owner === owner && value.pending === request
          ? {...value, pending: null} : value);
      }
    }
  }

  return (
    <div className="space-y-4" aria-busy={isInitialLoading || isRefreshing}>
      {/* ── 新建 ── */}
      {isAdmin && <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 text-sm font-medium">{t('settings.tokensNew')}</div>
        <div className="mb-3 text-[11px] text-muted-foreground">{t('settings.tokensNewDesc')}</div>
        <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-4">
          <div className="space-y-1.5">
            <Label htmlFor="management-token-name" className="text-[11px] text-muted-foreground">{t('settings.tokensName')}</Label>
            <Input
              id="management-token-name"
              value={form.name}
              disabled={busy}
              onChange={(e) => setForm({...form, name: e.target.value})}
              className="bg-background"
            />
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('settings.tokensScope')}</Label>
            <Select
              value={form.scope}
              disabled={busy}
              onValueChange={(v) => setForm({...form, scope: v as 'readonly' | 'admin'})}
            >
              <SelectTrigger className="bg-background" aria-label={t('settings.tokensScope')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="readonly">{t('settings.tokensScopeReadonly')}</SelectItem>
                <SelectItem value="admin">{t('settings.tokensScopeAdmin')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('settings.tokensExpires')}</Label>
            <Select
              value={form.expires}
              disabled={busy}
              onValueChange={(v) => setForm({...form, expires: v as 'never' | '30' | '90' | '365'})}
            >
              <SelectTrigger className="bg-background" aria-label={t('settings.tokensExpires')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="never">{t('settings.tokensExpiresNever')}</SelectItem>
                <SelectItem value="30">{t('settings.tokensExpires30')}</SelectItem>
                <SelectItem value="90">{t('settings.tokensExpires90')}</SelectItem>
                <SelectItem value="365">{t('settings.tokensExpires365')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <Button
            className="rounded-full"
            disabled={busy}
            onClick={() => write(async current => {
              if (!form.name.trim()) {
                notify.err(t('settings.tokensNameRequired'));
                return;
              }
              const r = await tokenApi.create({
                name: form.name.trim(),
                scope: form.scope,
                // 「永不」传 null；其余按天数换算成绝对到期时刻
                expires_at:
                  form.expires === 'never'
                    ? null
                    : Math.floor(Date.now() / 1000) + Number(form.expires) * 86400,
              });
              if (!current()) return;
              setView(value => value.owner === owner
                ? {...value, created: r, form: newTokenView(owner).form} : value);
              notify.ok(t('settings.tokensCreated'));
              await reload();
            })}
          >
            <Plus />
            {t('keys.create')}
          </Button>
        </div>
      </div>}

      {/* ── 明文（仅此一次）── */}
      {isAdmin && created && (
        <div className="rounded-[20px] border border-amber-500/40 bg-amber-500/5 p-4">
          <div className="mb-1 text-sm font-medium">{t('settings.tokensCreated')}</div>
          <div className="mb-2 text-[11px] text-muted-foreground">
            {t('settings.tokensCreatedDesc')}
          </div>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded-lg bg-background px-3 py-2 font-mono text-xs">
              {created.token}
            </code>
            <CopyButton value={created.token} label={t('settings.tokensCopy')} />
            <Button
              variant="ghost"
              size="sm"
              className="rounded-full text-xs"
              onClick={() => setView(value => value.owner === owner ? {...value, created: null} : value)}
            >
              {t('common.close')}
            </Button>
          </div>
        </div>
      )}

      <div className="rounded-[20px] bg-muted p-4 text-[11px] text-muted-foreground">
        {t('settings.tokensSessionOnlyHint')}
      </div>

      {/* ── 列表 ── */}
      <div className="overflow-hidden rounded-[20px] bg-muted">
        <Table>
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              <TableHead className="pl-4 text-[11px] text-muted-foreground">
                {t('settings.tokensColName')}
              </TableHead>
              <TableHead className="text-[11px] text-muted-foreground">
                {t('settings.tokensColPrefix')}
              </TableHead>
              <TableHead className="text-[11px] text-muted-foreground">
                {t('settings.tokensColScope')}
              </TableHead>
              <TableHead className="text-[11px] text-muted-foreground">
                {t('settings.tokensColExpires')}
              </TableHead>
              <TableHead className="text-[11px] text-muted-foreground">
                {t('settings.tokensColLastUsed')}
              </TableHead>
              {isAdmin && <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">
                {t('accounts.colActions')}
              </TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {tokens.map((tk) => (
              <TableRow key={tk.id} className="border-b border-border/40">
                <TableCell className="pl-4 text-sm font-medium">{tk.name}</TableCell>
                <TableCell className="font-mono text-xs text-muted-foreground">
                  {tk.prefix}…
                </TableCell>
                <TableCell>
                  <Badge
                    variant={tk.scope === 'admin' ? 'default' : 'secondary'}
                    className="rounded-full"
                  >
                    {tk.scope === 'admin'
                      ? t('settings.tokensScopeAdmin')
                      : t('settings.tokensScopeReadonly')}
                  </Badge>
                  {!tk.enabled && (
                    <Badge variant="secondary" className="ml-1 rounded-full">
                      {t('settings.tokensDisable')}
                    </Badge>
                  )}
                </TableCell>
                <TableCell className="text-xs text-muted-foreground">
                  {tk.expires_at
                    ? fmtDateTime(tk.expires_at)
                    : t('settings.tokensExpiresNever')}
                </TableCell>
                <TableCell className="text-xs text-muted-foreground">
                  {tk.last_used_at
                    ? `${fmtDateTime(tk.last_used_at)}${
                        tk.last_used_ip ? ` · ${tk.last_used_ip}` : ''
                      }`
                    : t('settings.tokensNeverUsed')}
                </TableCell>
                {isAdmin && <TableCell className="pr-4 text-right">
                  <div className="flex justify-end gap-1">
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-7 rounded-full text-xs"
                      disabled={busy}
                      onClick={() => write(async current => {
                        await tokenApi.update(tk.id, {enabled: !tk.enabled});
                        if (current()) await reload();
                      })}
                    >
                      {tk.enabled ? t('settings.tokensDisable') : t('settings.tokensEnable')}
                    </Button>
                    <ConfirmDialog
                      title={t('settings.tokensDeleteTitle', {name: tk.name})}
                      description={t('settings.tokensDeleteDesc')}
                      confirmText={t('keys.delete')}
                      destructive
                      onConfirm={() => write(async current => {
                        await tokenApi.remove(tk.id);
                        if (!current()) return;
                        notify.ok(t('keys.deleted'));
                        await reload();
                      })}
                      trigger={
                        <Button
                          variant="ghost"
                          size="icon"
                          // 纯图标按钮的可访问名称（K38）：否则读屏只有「按钮」
                          aria-label={t('common.delete')}
                          title={t('common.delete')}
                          disabled={busy}
                          className="h-7 w-7 rounded-md text-red-500 hover:text-red-600"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      }
                    />
                  </div>
                </TableCell>}
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {isInitialLoading && <div role="status" aria-label={t('common.loading')} className="p-4">
          <SkeletonBar className="h-16 w-full" />
        </div>}
        {readFailed && <LoadError variant={values.tokens === undefined ? 'page' : 'inline'} onRetry={reload} />}
        {values.tokens !== undefined && !readFailed && !tokens.length && (
          <EmptyState
            icon={KeyRound}
            title={t('settings.tokensEmpty')}
            description={t('settings.tokensEmptyDesc')}
            className="flex flex-col items-center justify-center py-12 text-center"
          />
        )}
      </div>
    </div>
  );
}
