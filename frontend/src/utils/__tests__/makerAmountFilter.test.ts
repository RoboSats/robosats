import type { Federation, PublicOrder } from '../../models';
import filterOrders from '../filterOrders';

function offer(id: number, amount: string, min?: string, max?: string): PublicOrder {
  return {
    id,
    amount,
    min_amount: min ?? null,
    max_amount: max ?? null,
    has_range: amount === '',
    type: 0,
    currency: 1,
    coordinatorShortAlias: 'local',
  } as PublicOrder;
}

const coordinator = { shortAlias: 'local', enabled: true, federated: true };
const federation = {
  book: {
    exact: offer(1, '10'),
    inside: offer(2, '150'),
    overlap: offer(3, '', '330', '350'),
    outside: offer(4, '341'),
  },
  getCoordinators: () => [coordinator],
  getCoordinator: () => coordinator,
} as unknown as Federation;

function matches(isRange: boolean, amount: number | null) {
  return filterOrders({
    federation,
    baseFilter: { currency: 1, type: 0, mode: 'fiat', coordinator: 'robosats' },
    amountFilter: { isRange, amount, minAmount: 100, maxAmount: 200, threshold: 0.7 },
  }).map((order) => order.id);
}

describe('maker preview amount matching', () => {
  it('uses both range endpoints when no exact amount has been entered', () => {
    expect(matches(true, null)).toEqual([2, 3]);
  });

  it('uses only the active inputs when switching back and forth', () => {
    expect(matches(false, 10)).toEqual([1]);
    expect(matches(true, 10)).toEqual([2, 3]);
    expect(matches(false, 10)).toEqual([1]);
  });

  it('does not reuse hidden bounds when the exact amount is empty', () => {
    expect(matches(false, null)).toEqual([]);
  });
});
