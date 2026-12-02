'use client';

import {useId} from 'react';
import {LoadError} from '@/components/common/states/LoadError';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {settingsApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {usePlatform} from '@/lib/platform-context';
import {useRealm} from '@/lib/realm-context';
import {useAsyncAll} from '@/lib/use-async-data';
import {useDialogForm} from '@/lib/use-dialog-form';

export function GatewayBodyLimitPanel() {
  const t = useT();
  const id = useId();
  const {platform} = usePlatform();
  const {realm} = useRealm();
  const {values, isInitialLoading, reload} = useAsyncAll({limit: settingsApi.gatewayBodyLimit}, [platform, realm]);
  const limit = values.limit;
  const {form, setForm, run, disabled, busy} = useDialogForm({
    open: limit != null,
    target: 'gateway-body-limit',
    initial: () => ({limit, draft: limit?.configured_mb?.toString() ?? ''}),
  });
  const selected = form.draft === '' ? null : Number(form.draft);
  const valid = selected === null || (Number.isInteger(selected) && selected >= 1
    && selected <= (form.limit?.deployment_mb ?? 0));

  return (
    <section aria-labelledby={`${id}-heading`} className="space-y-3 rounded-[20px] bg-muted px-4 py-3.5">
      <h2 id={`${id}-heading`} className="text-sm font-medium">{t('settings.gatewayBodyLimit')}</h2>
      {form.limit ? (
        <form aria-busy={busy} className="space-y-2" onSubmit={event => {
          event.preventDefault();
          if (!valid || disabled || selected === form.limit?.configured_mb) return;
          void run(async current => {
            const next = await settingsApi.saveGatewayBodyLimit(selected);
            if (current()) setForm({limit: next, draft: next.configured_mb?.toString() ?? ''});
          });
        }}>
          <p className="text-xs text-muted-foreground" role="status">
            {t('settings.gatewayBodyLimitCurrent', {size: String(form.limit.effective_mb)})}
          </p>
          <div className="flex flex-wrap items-end gap-2">
            <div className="space-y-1">
              <label htmlFor={id} className="text-xs font-medium">{t('settings.gatewayBodyLimitInput')}</label>
              <Input id={id} type="number" min={1} max={form.limit.deployment_mb} step={1}
                aria-describedby={`${id}-hint`} className="w-28 bg-background" value={form.draft}
                disabled={disabled} onChange={event => {
                  const draft = event.target.value;
                  setForm(previous => ({...previous, draft}));
                }} />
            </div>
            <Button type="submit" size="sm" disabled={disabled || !valid || selected === form.limit.configured_mb}>
              {t('common.save')}
            </Button>
          </div>
          <p id={`${id}-hint`} className="text-xs text-muted-foreground">
            {t('settings.gatewayBodyLimitHint', {size: String(form.limit.deployment_mb)})}
          </p>
        </form>
      ) : isInitialLoading ? (
        <p className="text-xs text-muted-foreground" role="status">{t('common.loading')}</p>
      ) : <LoadError onRetry={() => void reload()} />}
    </section>
  );
}
