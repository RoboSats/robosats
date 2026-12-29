import type { TFunction } from 'i18next';
import type { Favorites } from '../../models';
import currencies from '../../utils/currencies';

export function emptyBookMessage({ mode, type, currency }: Favorites, t: TFunction): string {
  if (mode === 'swap' || type === null) return t('No results found.');

  const currencyCode = currency === 0 ? t('ANY') : currencies[currency];
  if (!currencyCode) return t('No results found.');

  return type === 0
    ? t('No orders found to sell BTC for {{currencyCode}}', { currencyCode })
    : t('No orders found to buy BTC for {{currencyCode}}', { currencyCode });
}
