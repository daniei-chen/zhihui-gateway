'use client';

import {AlertTriangle} from 'lucide-react';
import {usePlatformEnabled} from '@/components/common/states/PlatformDisabledPanel';
import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';

/**
 * 「当前平台未启用」横幅。
 *
 * 背景：平台切换器的四个 pill 是**无条件显示**的（既有设计，平台选择是纯客户端
 * 状态），而 `QTG_DOUBAOWORK_ENGINE` 默认是 `off`。没有这条提示，用户切到豆包工作
 * 只会看到一片空账号池，第一反应是「账号全丢了」——而事实是「引擎没挂」。
 *
 * 判据来自 `/api/platforms` 的 `enabled`（机器可读的布尔值），不是去解析中文
 * `note`：后者既脆弱又不可翻译。
 */
export function PlatformDisabledNotice({className}: {className?: string}) {
  const t = useT();
  const {enabled, note} = usePlatformEnabled();
  if (enabled !== false) return null;
  return (
    <div
      role="status"
      className={cn(
        'flex items-start gap-2 rounded-[16px] border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-[11px] leading-5 text-amber-700 dark:text-amber-300',
        className,
      )}
    >
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span>{note || t('platform.disabledNotice')}</span>
    </div>
  );
}
