'use client';

import {useDialogForm} from '@/lib/use-dialog-form';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {accountApi} from '@/lib/api';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {Input} from '@/components/ui/input';

/**
 * 账号备注的编辑弹窗（issue #67）。
 *
 * 为什么要这个东西：用手机号邀请注册的账号，昵称往往认不出是谁（`昵称-1`、
 * 空昵称之类），删号时不知道该删哪个。备注就是给账号起一个**自己记得住**的名字。
 *
 * 存法：备注存在本端库里、按 **uid** 关联（`db.account_notes`），不写进上游的
 * 账号文件——那是上游按自己 schema 读写的文件，塞自定义字段会被它覆盖。按 uid
 * 存的直接好处：临时停用（改文件名）之后备注还在。
 */
export function AccountNoteDialog({
  account,
  open,
  onOpenChange,
  onSaved,
  upstreamId,
}: {
  /** null = 未选中任何账号（弹窗关闭态） */
  account: Account | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
  /** 账号所在分组（多账号池）：备注端点按分组解析账号文件；null = 默认分组 */
  upstreamId?: number | null;
}) {
  const t = useT();
  const {form: note, setForm: setNote, busy, disabled, run} = useDialogForm({
    open: open && !!account, target: JSON.stringify([account?.file, upstreamId ?? null]),
    initial: () => account?.note ?? '',
  });

  async function save() {
    await run(async current => {
      if (!account) return;
      const r = await accountApi.setNote(account.file, note.trim(), upstreamId);
      if (!current()) return;
      notify.ok(t('accounts.noteSaved'), r.note ? r.note : t('accounts.noteCleared'));
      onOpenChange(false);
      onSaved();
    });
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[380px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>{t('accounts.noteTitle')}</DialogTitle>
          <DialogDescription>
            {t('accounts.noteDesc', {name: account?.nickname || account?.uid || ''})}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="max-h-[min(640px,calc(100dvh-12rem))]">
          <div className="px-6 pb-2">
            <Input
              value={note}
              disabled={disabled}
              onChange={(e) => setNote(e.target.value)}
              placeholder={t('accounts.notePlaceholder')}
              maxLength={100}
              autoFocus
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
                if (e.key === 'Enter') void save();
              }}
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t(busy ? 'common.close' : 'common.cancel')}
          </Button>
          <Button className="rounded-full" onClick={save} disabled={disabled}>
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
