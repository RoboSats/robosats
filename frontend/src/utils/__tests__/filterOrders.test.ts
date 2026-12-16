import filterOrders from '../filterOrders';
import type { Federation, Favorites, PublicOrder } from '../../models';

const makeOrder = (overrides: Partial<PublicOrder>): PublicOrder =>
  ({
    id: 1,
    type: 0,
    currency: 1,
    amount: '100',
    min_amount: '100',
    max_amount: '100',
    premium: '0',
    payment_method: ['Advcash'],
    coordinatorShortAlias: 'test',
    ...overrides,
  }) as unknown as PublicOrder;

const makeFederation = (orders: PublicOrder[]): Federation =>
  ({
    getCoordinators: () => [{ shortAlias: 'test', enabled: true }],
    getCoordinator: () => ({ shortAlias: 'test', enabled: true, federated: true }),
    book: orders.reduce<Record<number, PublicOrder>>((acc, order, index) => {
      acc[index] = order;
      return acc;
    }, {}),
  }) as unknown as Federation;

const makeFilter = (overrides: Partial<Favorites>): Favorites =>
  ({
    mode: 'fiat',
    type: 0,
    currency: 1,
    coordinator: 'any',
    ...overrides,
  }) as unknown as Favorites;

const LN_CURRENCY = 1000;

describe('filterOrders — fiat vs swap book mode', () => {
  const fiatOrder = makeOrder({ id: 1, type: 0, currency: 1 });
  const swapOutOrder = makeOrder({ id: 2, type: 0, currency: LN_CURRENCY });
  const swapInOrder = makeOrder({ id: 3, type: 1, currency: LN_CURRENCY });

  it('fiat mode returns only fiat orders', () => {
    const result = filterOrders({
      federation: makeFederation([fiatOrder, swapOutOrder, swapInOrder]),
      baseFilter: makeFilter({ mode: 'fiat', type: 0 }),
    });

    expect(result.map((o) => o.id)).toEqual([1]);
  });

  it('swap mode with type 0 returns only swap-out orders, never fiat sell orders', () => {
    const result = filterOrders({
      federation: makeFederation([fiatOrder, swapOutOrder, swapInOrder]),
      baseFilter: makeFilter({ mode: 'swap', type: 0 }),
    });

    expect(result.map((o) => o.id)).toEqual([2]);
  });

  it('swap mode with type 1 returns only swap-in orders', () => {
    const result = filterOrders({
      federation: makeFederation([fiatOrder, swapOutOrder, swapInOrder]),
      baseFilter: makeFilter({ mode: 'swap', type: 1 }),
    });

    expect(result.map((o) => o.id)).toEqual([3]);
  });

  it('an empty book stays empty instead of falling back to every order', () => {
    const result = filterOrders({
      federation: makeFederation([fiatOrder]),
      baseFilter: makeFilter({ mode: 'swap', type: 0 }),
    });

    expect(result).toEqual([]);
  });
});
