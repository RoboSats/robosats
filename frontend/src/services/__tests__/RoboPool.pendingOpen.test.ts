import type { Coordinator, Settings } from '../../models';
import RoboPool from '../RoboPool';
import { websocketClient } from '../Websocket';
// Goes through ../../services so jest.config.js does not map it to the Websocket mock.
import WebsocketWebClient from '../../services/Websocket/WebsocketWebClient';

jest.mock('../System', () => ({ systemClient: { setItem: jest.fn() } }));

const MINUTE = 60000;
const HOUR = 60 * MINUTE;

const downRelays = new Set<string>();
let sockets: FakeWebSocket[] = [];

class FakeWebSocket extends EventTarget {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  constructor(public readonly url: string) {
    super();
    sockets.push(this);
    setTimeout(() => {
      if (this.readyState !== FakeWebSocket.CONNECTING) return;
      if (downRelays.has(url)) {
        this.readyState = FakeWebSocket.CLOSED;
        this.dispatchEvent(new Event('error'));
      } else {
        this.readyState = FakeWebSocket.OPEN;
        this.opened = true;
        this.dispatchEvent(new Event('open'));
      }
    }, 100);
  }

  public readyState: number = FakeWebSocket.CONNECTING;
  public opened = false;
  public binaryType = 'blob';
  public send = jest.fn();

  public close = (): void => {
    if (this.readyState === FakeWebSocket.CLOSED) return;
    this.readyState = FakeWebSocket.CLOSED;
    this.dispatchEvent(new Event('close'));
  };
}

const coordinator = (url: string): Coordinator =>
  ({ getRelayUrl: () => url }) as unknown as Coordinator;

const attempts = (url: string): number => sockets.filter((socket) => socket.url === url).length;

describe('RoboPool relay that never opened', () => {
  const originalWebSocket = global.WebSocket;
  let pool: RoboPool;

  beforeEach(() => {
    jest.useFakeTimers();
    jest.spyOn(console, 'log').mockImplementation(() => {});
    jest.spyOn(console, 'error').mockImplementation(() => {});
    global.WebSocket = FakeWebSocket as unknown as typeof WebSocket;
    jest.spyOn(websocketClient, 'open').mockImplementation(new WebsocketWebClient().open);
    sockets = [];
    downRelays.clear();
    pool = new RoboPool({ network: 'mainnet' } as Settings);
  });

  afterEach(() => {
    pool.close();
    jest.clearAllTimers();
    jest.useRealTimers();
    jest.restoreAllMocks();
    global.WebSocket = originalWebSocket;
  });

  it('opens a single socket when the relay comes back after several reconnects', async () => {
    downRelays.add('wss://host');
    pool.updateRelays('host', [coordinator('wss://host')]);
    await jest.advanceTimersByTimeAsync(HOUR);
    expect(jest.mocked(websocketClient.open).mock.calls.length).toBeGreaterThan(1);

    downRelays.clear();
    await jest.advanceTimersByTimeAsync(10 * MINUTE);

    expect(sockets.filter((socket) => socket.opened)).toHaveLength(1);
    expect(pool.getConnectionStates()).toEqual({ 'wss://host': FakeWebSocket.OPEN });
  });

  it('stops retrying a relay that was failed over to a spare', async () => {
    const relays = ['wss://host', 'wss://second', 'wss://third', 'wss://fourth'];
    jest.spyOn(Math, 'random').mockReturnValueOnce(0.3).mockReturnValueOnce(0.6);
    downRelays.add('wss://second');
    pool.updateRelays('host', relays.map(coordinator));
    await jest.advanceTimersByTimeAsync(15 * MINUTE);
    expect(pool.relays).toEqual(['wss://host', 'wss://third', 'wss://fourth']);

    const before = attempts('wss://second');
    await jest.advanceTimersByTimeAsync(HOUR);

    expect(attempts('wss://second')).toBe(before);
  });

  it.each([
    ['while connecting', 50],
    ['between two attempts', MINUTE],
  ])('stops retrying after close() %s', async (_moment, delay) => {
    downRelays.add('wss://host');
    pool.updateRelays('host', [coordinator('wss://host')]);
    await jest.advanceTimersByTimeAsync(delay);
    const before = attempts('wss://host');
    expect(before).toBeGreaterThan(0);

    pool.close();
    await jest.advanceTimersByTimeAsync(HOUR);

    expect(attempts('wss://host')).toBe(before);
  });
});
