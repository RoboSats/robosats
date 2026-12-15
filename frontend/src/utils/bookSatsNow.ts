import { type LimitList, type PublicOrder } from '../models';

type BookAmount = Pick<PublicOrder, 'currency' | 'amount' | 'has_range' | 'max_amount' | 'premium'>;

const bookSatsNow = (row: BookAmount, limits: LimitList | undefined): number | null => {
  if (row.currency == null) return null;
  const rate = limits?.[row.currency]?.price;
  if (!rate || rate <= 0 || !Number.isFinite(rate)) return null;

  const amount = Number(row.has_range ? row.max_amount : row.amount);
  const price = rate * (1 + Number(row.premium) / 100);
  if (price <= 0 || !Number.isFinite(price)) return null;

  const sats = (100000000 * amount) / price;
  return Number.isFinite(sats) && sats > 0 ? sats : null;
};

export default bookSatsNow;
