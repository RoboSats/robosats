import bookSatsNow from '../bookSatsNow';

const row = { currency: 1, amount: '100', has_range: false, max_amount: null, premium: '0' };
const usd = { code: 'USD', price: 50000, min_amount: 1, max_amount: 500, max_bondless_amount: 10 };
const limits = { 1: usd };

describe('bookSatsNow', () => {
  it('does not invent a price while the currency is loading', () => {
    expect(bookSatsNow(row, undefined)).toBeNull();
    expect(bookSatsNow(row, {})).toBeNull();
    expect(bookSatsNow({ ...row, currency: 2 }, limits)).toBeNull();
    expect(bookSatsNow({ ...row, currency: null }, limits)).toBeNull();
    expect(bookSatsNow(row, limits)).toBe(200000);
  });

  it('uses the maximum of a range and accounts for the premium', () => {
    const range = { ...row, amount: '', has_range: true, max_amount: '250', premium: '25' };
    expect(bookSatsNow(range, limits)).toBe(400000);
    expect(bookSatsNow({ ...range, max_amount: null }, limits)).toBeNull();
    expect(bookSatsNow({ ...row, premium: '-20' }, limits)).toBe(250000);
  });

  it.each([0, -1, NaN, Infinity])('rejects an invalid rate of %p', (price) => {
    expect(bookSatsNow(row, { 1: { ...usd, price } })).toBeNull();
  });

  it('keeps invalid values out of numeric sorting', () => {
    expect(bookSatsNow({ ...row, premium: '-100' }, limits)).toBeNull();
    expect(bookSatsNow({ ...row, premium: 'bad' }, limits)).toBeNull();
    expect(bookSatsNow({ ...row, amount: 'bad' }, limits)).toBeNull();
  });
});
