import i18next from 'i18next';
import en from '../../../../static/locales/en.json';
import type { Favorites } from '../../../models';
import { emptyBookMessage } from '../emptyBookMessage';

const i18n = i18next.createInstance();

beforeAll(async () => {
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
});

describe('empty order book', () => {
  const fav: Favorites = { mode: 'fiat', type: 1, currency: 1, coordinator: 'any' };

  it('describes the taker action and selected currency', () => {
    expect(emptyBookMessage(fav, i18n.t)).toBe('No orders found to buy BTC for USD');
    expect(emptyBookMessage({ ...fav, type: 0, currency: 2 }, i18n.t)).toBe(
      'No orders found to sell BTC for EUR',
    );
    expect(emptyBookMessage({ ...fav, currency: 0 }, i18n.t)).toBe(
      'No orders found to buy BTC for ANY',
    );
  });

  it('falls back to the generic message for an unknown currency', () => {
    expect(emptyBookMessage({ ...fav, currency: -1 }, i18n.t)).toBe('No results found.');
  });

  it('does not suggest a fiat trade for swaps or pick a side for an unfiltered book', () => {
    expect(emptyBookMessage({ ...fav, type: null }, i18n.t)).toBe('No results found.');
    expect(emptyBookMessage({ ...fav, mode: 'swap', currency: 1000 }, i18n.t)).toBe(
      'No results found.',
    );
  });
});
