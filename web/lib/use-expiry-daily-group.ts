'use client';

import {useSyncExternalStore} from 'react';
import {getExpiryDailyGroup, subscribeExpiryDaily} from './display-prefs';

const serverExpiryDaily = () => false;

export function useExpiryDailyGroup(): boolean {
  return useSyncExternalStore(subscribeExpiryDaily, getExpiryDailyGroup, serverExpiryDaily);
}
