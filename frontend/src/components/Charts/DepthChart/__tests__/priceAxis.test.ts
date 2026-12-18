import { priceAxis } from '../priceAxis';

describe('depth chart price axis', () => {
  it('centers a VND book above the signed 32-bit limit', () => {
    expect(priceAxis([2_550_000_000, 2_450_000_000, 2_500_000_000])).toEqual({
      center: 2_500_000_000,
      range: 50_000_000,
    });
  });

  it('preserves an even median exactly at the signed boundary', () => {
    expect(priceAxis([2_147_483_647, 2_147_483_649])).toEqual({ center: 2_147_483_648, range: 1 });
  });

  it('keeps truncating fractional centers toward zero', () => {
    expect(priceAxis([98.5, 101])).toEqual({ center: 99, range: 2 });
  });

  it('uses a finite initial scale before the first orders arrive', () => {
    expect(priceAxis([])).toEqual({ center: 0, range: 0 });
  });
});
