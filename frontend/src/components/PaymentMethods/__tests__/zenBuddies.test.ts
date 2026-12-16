import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import PaymentIcon from '../Icons';
import { fiatMethods } from '../MethodList';

it('offers ZEN Buddies with an offline icon for order details', () => {
  const method = fiatMethods.find(({ name }) => name === 'ZEN Buddies');
  expect(method).toBeDefined();
  const markup = renderToStaticMarkup(createElement(PaymentIcon, { icon: method?.icon }));
  expect(markup).toContain('src="data:image/webp;base64,');
});
