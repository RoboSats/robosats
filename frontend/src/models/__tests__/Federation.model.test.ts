import defaultFederation from '../../../static/federation.json';
import {
  websocketClient,
  WebsocketState,
  type WebsocketConnection,
} from '../../services/__mocks__/Websocket';
import Federation from '../Federation.model';
import type { Settings } from '../Settings.model';

jest.mock('latlon-geohash', () => ({}));
jest.mock('../../i18n/Web', () => ({}));
jest.mock('../../pgp', () => ({}));
jest.mock('../../utils/getHost', () => ({
  __esModule: true,
  default: () => 'robosats.example',
}));
jest.mock('../../services/System', () => ({ systemClient: { setItem: jest.fn() } }));

const coordinatorPubkey = Object.values(defaultFederation)[0].nostrHexPubkey;

function relayHarness() {
  const listeners = {
    open: [] as Array<() => void>,
    close: [] as Array<() => void>,
    message: [] as Array<(event: unknown) => void>,
  };
  let state = WebsocketState.OPEN;

  const connection: WebsocketConnection = {
    send: jest.fn(),
    close: jest.fn(),
    getReadyState: () => state,
    onMessage: (callback) => listeners.message.push(callback),
    onOpen: (callback) => listeners.open.push(callback),
    onClose: (callback) => listeners.close.push(callback),
    onError: () => {},
  };

  const receive = (...message: unknown[]): void =>
    listeners.message.forEach((cb) => cb({ data: JSON.stringify(message) }));

  const orderEvent = (dTag: string): object => ({
    pubkey: coordinatorPubkey,
    kind: 38383,
    tags: [
      ['d', dTag],
      ['s', 'pending'],
      ['network', 'mainnet'],
      ['y', 'robosats'],
      ['f', 'USD'],
    ],
  });

  return {
    connection,
    open: () => {
      state = WebsocketState.OPEN;
      listeners.open.forEach((cb) => cb());
    },
    drop: () => {
      state = WebsocketState.CLOSED;
      listeners.close.forEach((cb) => cb());
    },
    sendBook: (...dTags: string[]) => {
      dTags.forEach((dTag) => receive('EVENT', 'subscribeBook', orderEvent(dTag)));
      receive('EOSE', 'subscribeBook');
    },
  };
}

describe('Federation nostr book when a relay opens', () => {
  let federation: Federation;
  let relayA: ReturnType<typeof relayHarness>;
  let relayB: ReturnType<typeof relayHarness>;
  let openRelayB: () => Promise<void>;

  const bookOrders = (): string[] =>
    Object.keys(federation.book)
      .filter((dTag) => federation.book[dTag])
      .sort();

  beforeAll(() => {
    Object.defineProperty(window, 'location', { value: new URL('https://robosats.example') });
  });

  beforeEach(async () => {
    jest.useFakeTimers();
    jest.spyOn(console, 'log').mockImplementation(() => {});
    relayA = relayHarness();
    relayB = relayHarness();
    openRelayB = async () => {};
    jest.spyOn(websocketClient, 'open').mockImplementation((url) =>
      url === 'wss://a'
        ? Promise.resolve(relayA.connection)
        : new Promise((resolve) => {
            openRelayB = async () => {
              resolve(relayB.connection);
              await Promise.resolve();
            };
          }),
    );

    federation = new Federation(
      'clearnet',
      { network: 'mainnet', connection: 'nostr' } as Settings,
      'https://robosats.example',
    );
    federation.roboPool.connect(['wss://a', 'wss://b']);
    federation.loadBookNostr(false);
    await Promise.resolve();
    relayA.sendBook('both', 'onlyA');
  });

  afterEach(() => {
    federation.roboPool.close();
    jest.clearAllTimers();
    jest.useRealTimers();
    jest.restoreAllMocks();
  });

  it('keeps the orders of a relay that opened first when a second one opens', async () => {
    expect(bookOrders()).toEqual(['both', 'onlyA']);

    await openRelayB();
    expect(bookOrders()).toEqual(['both', 'onlyA']);

    relayB.sendBook('both', 'onlyB');
    expect(bookOrders()).toEqual(['both', 'onlyA', 'onlyB']);
  });

  it('keeps the orders of a connected relay when another one reconnects', async () => {
    await openRelayB();
    relayB.sendBook('both');

    relayB.drop();
    relayB.open();
    expect(bookOrders()).toEqual(['both', 'onlyA']);

    relayB.sendBook('both');
    expect(bookOrders()).toEqual(['both', 'onlyA']);
  });

  it('drops an order closed while the only relay holding it was down', async () => {
    await openRelayB();
    relayB.sendBook('both', 'onlyB');

    relayB.drop();
    relayB.open();
    relayB.sendBook('both');

    expect(bookOrders()).toEqual(['both', 'onlyA']);
  });

  it('drops the orders of relays that are still down when another one reconnects', async () => {
    await openRelayB();
    relayB.sendBook('both', 'onlyB');

    relayA.drop();
    relayB.drop();
    relayA.open();
    expect(bookOrders()).toEqual([]);

    relayA.sendBook('onlyA');
    expect(bookOrders()).toEqual(['onlyA']);
  });
});
