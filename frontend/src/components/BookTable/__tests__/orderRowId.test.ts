import { orderRowId } from '../orderRowId';

describe('order book row identity', () => {
  it('keeps orders with the same number at different coordinators distinct', () => {
    const first = { coordinatorShortAlias: 'first', id: 45 };
    const last = { coordinatorShortAlias: 'last', id: 45 };

    expect(orderRowId(first)).not.toBe(orderRowId(last));
  });

  it('separates the alias from the order number even when the alias ends in a digit', () => {
    expect(orderRowId({ coordinatorShortAlias: 'host4', id: 5 })).not.toBe(
      orderRowId({ coordinatorShortAlias: 'host', id: 45 }),
    );
  });

  it('preserves the same row when an order’s display values change', () => {
    const order = { coordinatorShortAlias: 'first', id: 45, premium: '1.1' };
    const updated = { ...order, premium: '3.3' };

    expect(orderRowId(order)).toBe('first/45');
    expect(orderRowId(updated)).toBe(orderRowId(order));
  });
});
