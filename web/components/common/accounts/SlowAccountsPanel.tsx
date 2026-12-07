'use client';

import {useState} from 'react';
import {LoadError} from '@/components/common/states/LoadError';
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '@/components/ui/table';
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '@/components/ui/select';
import {accountApi, type SlowAccountMetrics} from '@/lib/api';
import {fmtLatency, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {Realm} from '@/lib/realm-context';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';

const EMPTY_ITEMS: SlowAccountMetrics[] = [];

export function SlowAccountsPanel({
  upstreamId,
  realm,
}: {
  upstreamId: number | null;
  realm: Realm;
}) {
  const t = useT();
  const [hours, setHours] = useState(24);
  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload, refresh} = useAsyncAll(
    {slow: () => accountApi.slow(hours, realm, upstreamId)},
    [upstreamId, realm],
    [hours],
  );
  const data = values.slow;
  const items = data?.items ?? EMPTY_ITEMS;

  useHeartbeat(refresh, 60000);

  return (
    <section aria-busy={isRefreshing} className="space-y-3 rounded-[20px] bg-muted p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1">
          <h2 className="text-sm font-medium">{t('accounts.slowTitle')}</h2>
          <p className="text-xs text-muted-foreground">
            {t('accounts.slowDescription', {minimum: String(data?.minimum_samples ?? 20)})}
          </p>
        </div>
        <Select value={String(hours)} onValueChange={value => setHours(Number(value))}>
          <SelectTrigger className="h-8 w-[150px] bg-background" aria-label={t('accounts.slowRange')}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="1">{t('accounts.slowLastHour')}</SelectItem>
            <SelectItem value="24">{t('accounts.slowLastDay')}</SelectItem>
            <SelectItem value="168">{t('accounts.slowLastWeek')}</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {isInitialLoading ? (
        <p className="py-4 text-center text-xs text-muted-foreground" role="status">
          {t('common.loading')}
        </p>
      ) : isInitialFailed ? (
        <LoadError onRetry={() => void reload()} />
      ) : (
        <div className="space-y-3">
          {'slow' in errors && <LoadError onRetry={() => void reload()} />}
          {!data?.available ? (
            <p className="py-4 text-center text-xs text-muted-foreground">
              {t('accounts.slowUnavailable')}
            </p>
          ) : items.length === 0 ? (
            <p className="py-4 text-center text-xs text-muted-foreground">
              {t('accounts.slowEmpty', {minimum: String(data.minimum_samples)})}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-3 text-[11px] text-muted-foreground">{t('logs.colAccount')}</TableHead>
                  <TableHead className="text-right text-[11px] text-muted-foreground">{t('accounts.slowSamples')}</TableHead>
                  <TableHead className="text-right text-[11px] text-muted-foreground">p50</TableHead>
                  <TableHead className="text-right text-[11px] text-muted-foreground">p95</TableHead>
                  <TableHead className="text-right text-[11px] text-muted-foreground">p99</TableHead>
                  <TableHead className="pr-3 text-right text-[11px] text-muted-foreground">{t('accounts.slowMax')}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map(item => (
                  <TableRow key={item.uid8}>
                    <TableCell className="pl-3">
                      <span>{item.nickname}</span>
                      <span className="ml-1 font-mono text-[11px] text-muted-foreground">{item.uid8}</span>
                    </TableCell>
                    <TableCell className="text-right tabular-nums">{fmtNumber(item.samples)}</TableCell>
                    <TableCell className="text-right tabular-nums">{fmtLatency(item.p50_ms)}</TableCell>
                    <TableCell className="text-right tabular-nums">{fmtLatency(item.p95_ms)}</TableCell>
                    <TableCell className="text-right font-medium tabular-nums">{fmtLatency(item.p99_ms)}</TableCell>
                    <TableCell className="pr-3 text-right tabular-nums">{fmtLatency(item.max_ms)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      )}
    </section>
  );
}
