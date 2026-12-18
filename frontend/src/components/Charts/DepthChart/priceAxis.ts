import { matchMedian } from '../../../utils/match';

export const priceAxis = (prices: number[]): { center: number; range: number } => {
  if (prices.length === 0) return { center: 0, range: 0 };

  const center = Math.trunc(matchMedian(prices));
  const highest = prices.reduce((a, b) => Math.max(a, b));
  return { center, range: highest - center };
};
