'use client';

import {useMemo} from 'react';
import {useDialogForm} from '@/lib/use-dialog-form';
import {useNow} from '@/lib/use-now';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {accountApi} from '@/lib/api';
import type {Account} from '@/lib/types';
import {fmtDateTime, fmtRemain} from '@/lib/format';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

type PresetId = '1h' | '6h' | '12h' | '24h' | '3d' | '7d' | 'next_04' | 'permanent' | 'custom';
type CustomUnit = 'hours' | 'days' | 'minutes';

function secondsUntilNextFour(at: number): number {
  const now = new Date(at);
  const next = new Date(now);
  if (now.getHours() >= 4) next.setDate(next.getDate() + 1);
  next.setHours(4, 0, 0, 0);
  return Math.max(60, Math.floor((next.getTime() - now.getTime()) / 1000));
}

export function AccountCoolingDialog({
  account,
  observedAt,
  open,
  onOpenChange,
  onSuccess,
  upstreamId,
}: {
  account: Account | null;
  observedAt: number | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSuccess: () => void;
  upstreamId?: number | null;
}) {
  const t = useT();
  const {form, setForm, busy, disabled, run} = useDialogForm({
    open: open && !!account, target: JSON.stringify([account?.file, upstreamId ?? null]),
    initial: () => ({preset: '24h' as PresetId, customVal: '2', customUnit: 'hours' as CustomUnit, reason: ''}),
  });
  const {preset, customVal, customUnit, reason} = form;
  const setPreset = (value: PresetId) => setForm(previous => ({...previous, preset: value}));
  const setCustomVal = (value: string) => setForm(previous => ({...previous, customVal: value}));
  const setCustomUnit = (value: CustomUnit) => setForm(previous => ({...previous, customUnit: value}));
  const setReason = (value: string) => setForm(previous => ({...previous, reason: value}));
  const now = useNow(60_000, open && !!account);

  const targetSeconds = useMemo(() => {
    if (preset === 'permanent') return 73 * 365 * 86400;
    if (preset === '1h') return 3600;
    if (preset === '6h') return 21600;
    if (preset === '12h') return 43200;
    if (preset === '24h') return 86400;
    if (preset === '3d') return 3 * 86400;
    if (preset === '7d') return 7 * 86400;
    if (preset === 'next_04') {
      return secondsUntilNextFour(now);
    }
    if (preset === 'custom') {
      const v = Math.max(1, parseInt(customVal, 10) || 1);
      if (customUnit === 'minutes') return v * 60;
      if (customUnit === 'days') return v * 86400;
      return v * 3600;
    }
    return 86400;
  }, [preset, customVal, customUnit, now]);

  const etaText = useMemo(() => {
    if (preset === 'permanent') return t('accounts.forceCoolingPermanentETA');
    const at = now + targetSeconds * 1000;
    return fmtDateTime(at);
  }, [preset, targetSeconds, t, now]);

  const cooling = account?.cooling;
  const remaining = account?.cool_remaining_sec;
  const coolingUntil = open && cooling && observedAt !== null && typeof remaining === 'number' && remaining > 0
    ? observedAt + remaining * 1000 : null;

  const currentCoolingNotice = (() => {
    if (!cooling) return null;
    // The clock bucket may predate the latest read; never increase its remaining time.
    const secs = typeof remaining === 'number' && coolingUntil !== null
      ? Math.min(remaining, Math.max(0, Math.floor((coolingUntil - now) / 1000))) : remaining;
    if (typeof secs === 'number' && secs >= 365 * 86400 * 5) {
      return t('accounts.forceCoolingPermanentCurrent');
    }
    const left = typeof secs === 'number' && secs > 0 ? fmtRemain(secs) : '';
    const until = coolingUntil === null ? '' : fmtDateTime(coolingUntil);
    return t('accounts.forceCoolingCurrent', {left: left || '—', until: until || '—'});
  })();

  const PRESETS: {id: PresetId; label: string}[] = [
    {id: '1h', label: `1 ${t('accounts.forceCoolingUnitHours')}`},
    {id: '6h', label: `6 ${t('accounts.forceCoolingUnitHours')}`},
    {id: '12h', label: `12 ${t('accounts.forceCoolingUnitHours')}`},
    {id: '24h', label: `24 ${t('accounts.forceCoolingUnitHours')}`},
    {id: '3d', label: `3 ${t('accounts.forceCoolingUnitDays')}`},
    {id: '7d', label: `7 ${t('accounts.forceCoolingUnitDays')}`},
    {id: 'next_04', label: t('accounts.forceCoolingNext4AM')},
    {id: 'permanent', label: t('accounts.forceCoolingPermanent')},
    {id: 'custom', label: t('accounts.forceCoolingCustom')},
  ];

  async function submit() {
    await run(async current => {
      if (!account) return;
      const isPerm = preset === 'permanent';
      const res = await accountApi.forceCooling(
        account.file,
        {
          duration_seconds: isPerm ? undefined
            : preset === 'next_04' ? secondsUntilNextFour(Date.now()) : targetSeconds,
          until: isPerm ? '2099-12-31T23:59:59Z' : undefined,
          permanent: isPerm,
          reason: reason.trim() || (isPerm ? t('accounts.forceCoolingPermanentReason') : t('accounts.forceCoolingReasonPlaceholder')),
        },
        upstreamId,
      );
      if (!current()) return;
      if (res.ok === false) {
        notify.err(res.message || t('accounts.forceCoolingFail'));
        return;
      }
      notify.ok(t('accounts.forceCoolingDone'));
      onOpenChange(false);
      onSuccess();
    });
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[440px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>{t('accounts.forceCoolingTitle')}</DialogTitle>
          <DialogDescription>
            {t('accounts.forceCoolingDesc')}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="max-h-[min(640px,calc(100dvh-12rem))]">
          <div className="space-y-4 px-6 pb-2">
            {currentCoolingNotice && (
              <div className="rounded-lg border border-sky-500/30 bg-sky-500/10 p-2.5 text-xs text-sky-700 dark:text-sky-300">
                {currentCoolingNotice}
              </div>
            )}

            <div>
              <div className="mb-2 text-xs font-medium text-muted-foreground">
                {t('accounts.forceCoolingDuration')}
              </div>
              <div className="grid grid-cols-3 sm:grid-cols-4 gap-1.5">
                {PRESETS.map((p) => (
                  <Button
                    key={p.id}
                    type="button"
                    disabled={disabled}
                    size="sm"
                    variant={preset === p.id ? 'default' : 'outline'}
                    className="h-8 text-xs rounded-lg"
                    onClick={() => setPreset(p.id)}
                  >
                    {p.label}
                  </Button>
                ))}
              </div>

              {preset === 'custom' && (
                <div className="mt-2.5 flex items-center gap-2">
                  <Input
                    type="number"
                    min="1"
                    max="365"
                    value={customVal}
                    disabled={disabled}
                    onChange={(e) => setCustomVal(e.target.value)}
                    className="h-8 text-sm"
                    placeholder={t('accounts.forceCoolingCustomPlaceholder')}
                    autoFocus
                  />
                  <select
                    value={customUnit}
                    disabled={disabled}
                    onChange={(e) => setCustomUnit(e.target.value as CustomUnit)}
                    className="h-8 rounded-md border border-input bg-background px-2 text-xs"
                  >
                    <option value="hours">{t('accounts.forceCoolingUnitHours')}</option>
                    <option value="days">{t('accounts.forceCoolingUnitDays')}</option>
                    <option value="minutes">{t('accounts.forceCoolingUnitMinutes')}</option>
                  </select>
                </div>
              )}

              <div className="mt-2 text-xs text-muted-foreground">
                {t('accounts.forceCoolingETA', {time: etaText})}
              </div>
            </div>

            <div className="space-y-1">
              <label className="text-xs font-medium text-muted-foreground">
                {t('accounts.forceCoolingReason')}
              </label>
              <Input
                value={reason}
                disabled={disabled}
                onChange={(e) => setReason(e.target.value)}
                placeholder={t('accounts.forceCoolingReasonPlaceholder')}
                maxLength={50}
                className="h-8 text-sm"
              />
            </div>
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t(busy ? 'common.close' : 'common.cancel')}
          </Button>
          <Button className="rounded-full" onClick={submit} disabled={disabled}>
            {account?.cooling ? t('accounts.forceCoolingConfirmUpdate') : t('accounts.forceCoolingConfirm')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
