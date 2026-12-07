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

export function GatewayFirstByteTimeoutPanel() {
  const t = useT();
  const id = useId();
  const {platform} = usePlatform();
  const {realm} = useRealm();
  const {values, isInitialLoading, reload} = useAsyncAll(
    {timeout: settingsApi.gatewayFirstByteTimeout},
    [platform, realm],
  );
  const timeout = values.timeout;
  const {form, setForm, run, disabled, busy} = useDialogForm({
    open: timeout != null,
    target: 'gateway-first-byte-timeout',
    initial: () => ({
      timeout,
      draft: timeout?.configured_seconds?.toString() ?? '',
    }),
  });
  const selected = form.draft === '' ? null : Number(form.draft);
  const valid = selected === null || (Number.isInteger(selected)
    && selected >= (form.timeout?.minimum_seconds ?? 0)
    && selected <= (form.timeout?.maximum_seconds ?? 0));

  return (
    <section aria-labelledby={`${id}-heading`} className="space-y-3 rounded-[20px] bg-muted px-4 py-3.5">
      <h2 id={`${id}-heading`} className="text-sm font-medium">
        {t('settings.gatewayFirstByteTimeout')}
      </h2>
      {form.timeout ? (
        <form aria-busy={busy} className="space-y-2" onSubmit={event => {
          event.preventDefault();
          if (!valid || disabled || selected === form.timeout?.configured_seconds) return;
          void run(async current => {
            const next = await settingsApi.saveGatewayFirstByteTimeout(selected);
            if (current()) {
              setForm({timeout: next, draft: next.configured_seconds?.toString() ?? ''});
            }
          });
        }}>
          <p className="text-xs text-muted-foreground" role="status">
            {t('settings.gatewayFirstByteTimeoutCurrent', {
              seconds: String(form.timeout.effective_seconds),
            })}
          </p>
          <div className="flex flex-wrap items-end gap-2">
            <div className="space-y-1">
              <label htmlFor={id} className="text-xs font-medium">
                {t('settings.gatewayFirstByteTimeoutInput')}
              </label>
              <Input
                id={id}
                type="number"
                min={form.timeout.minimum_seconds}
                max={form.timeout.maximum_seconds}
                step={1}
                aria-describedby={`${id}-hint`}
                className="w-32 bg-background"
                value={form.draft}
                disabled={disabled}
                onChange={event => {
                  const draft = event.target.value;
                  setForm(previous => ({...previous, draft}));
                }}
              />
            </div>
            <Button type="submit" size="sm" disabled={disabled || !valid
              || selected === form.timeout.configured_seconds}>
              {t('common.save')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">
            {t('settings.gatewayFirstByteTimeoutDeployment', {
              seconds: String(form.timeout.deployment_seconds),
            })}
          </p>
          <p id={`${id}-hint`} className="text-xs text-muted-foreground">
            {t('settings.gatewayFirstByteTimeoutHint', {
              minimum: String(form.timeout.minimum_seconds),
              maximum: String(form.timeout.maximum_seconds),
            })}
          </p>
        </form>
      ) : isInitialLoading ? (
        <p className="text-xs text-muted-foreground" role="status">{t('common.loading')}</p>
      ) : <LoadError onRetry={() => void reload()} />}
    </section>
  );
}
