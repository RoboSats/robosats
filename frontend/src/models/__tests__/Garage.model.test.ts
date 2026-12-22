import { nip59, type Event } from 'nostr-tools';
import Garage from '../Garage.model';
import GarageKey from '../GarageKey.model';
import Slot from '../Slot.model';
import Order from '../Order.model';
import type Federation from '../Federation.model';
import { apiClient } from '../../services/api';
import { systemClient } from '../../services/System';

jest.mock('../../services/System', () => ({
  systemClient: { getItem: jest.fn(), setItem: jest.fn(), deleteItem: jest.fn() },
}));
jest.mock('../../pgp', () => ({
  genKey: jest
    .fn()
    .mockResolvedValue({ publicKeyArmored: 'public', encryptedPrivateKeyArmored: 'encrypted' }),
}));

const key = 'robo180cvv07tjdrrgpa0j7j7tmnyl2yr6yr7l8j4s3evf6u64th6gkwsg9czpj';
const federation = {
  getCoordinatorsAlias: () => ['test'],
  getCoordinator: () => ({ shortAlias: 'test', url: 'https://test.example' }),
  roboPool: { sendEvent: jest.fn() },
} as unknown as Federation;

async function garageWithSlot() {
  const garage = new Garage();
  await garage.waitForSlotsLoaded();
  garage.setMode('garageKey');
  garage.setGarageKey(new GarageKey(key));
  const token = garage.garageKey!.getCurrentRobotToken();
  const slot = new Slot(token, ['test'], {}, jest.fn());
  garage.slots[token] = slot;
  garage.currentSlot = token;
  await Promise.resolve();
  jest.mocked(slot.onSlotUpdate).mockClear();
  return { garage, slot };
}

beforeEach(() => {
  jest.clearAllMocks();
  jest.mocked(systemClient.getItem).mockReset().mockResolvedValue(undefined);
  jest.spyOn(console, 'log').mockImplementation(() => {});
});

afterEach(() => jest.restoreAllMocks());

it('notifies completion for an empty robot without repeatedly fetching it', async () => {
  const { slot } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });
  await slot.fetchRobot(federation);
  expect(slot.loading).toBe(false);
  expect(slot.onSlotUpdate).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledTimes(1);
});

it('clears activeOrder and treats robot as unused when pre-taker TakeOrder expires', async () => {
  const { slot, garage } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get');

  get.mockResolvedValueOnce({ earned_rewards: 0, active_order_id: 42 });
  await slot.fetchRobot(federation);
  expect(slot.activeOrder?.id).toBe(42);
  expect(slot.lastOrder).toBeNull();
  expect(slot.isReusable()).toBe(false);
  expect(garage.isCurrentSlotUsed()).toBe(false);

  get.mockResolvedValueOnce({ earned_rewards: 0 });
  await slot.fetchRobot(federation);
  expect(slot.activeOrder).toBeNull();
  expect(slot.lastOrder).toBeNull();
  expect(slot.isReusable()).toBe(true);
  expect(garage.isCurrentSlotUsed()).toBe(false);
});

it.each([4, 5, 12, 14, 17, 18])(
  'reconciles terminal status %s once and preserves renewal eligibility',
  async (status) => {
    const { slot } = await garageWithSlot();
    slot.activeOrder = new Order({ id: 1, shortAlias: 'test', maker: 1, status: 9 });
    expect(slot.isReusable()).toBe(false);
    jest.spyOn(apiClient, 'get').mockResolvedValue({ status });
    await slot.fetchActiveOrder(federation);
    expect(slot.activeOrder).toBeNull();
    expect(slot.lastOrder?.status).toBe(status);
    expect(slot.isReusable()).toBe([4, 5].includes(status));
    slot.updateSlotFromOrder(slot.lastOrder);
    expect(slot.onSlotUpdate).toHaveBeenCalledTimes(1);
  },
);

it.each([13, 15, 16])('keeps unsettled status %s active', async (status) => {
  const { slot } = await garageWithSlot();
  slot.activeOrder = new Order({ id: 1, shortAlias: 'test', maker: 1, status: 9 });
  jest.spyOn(apiClient, 'get').mockResolvedValue({ status });
  await slot.fetchActiveOrder(federation);
  expect(slot.activeOrder?.status).toBe(status);
  expect(slot.isReusable()).toBe(false);
});

it('advances a persisted completed account but respects manual navigation', async () => {
  const { garage, slot } = await garageWithSlot();
  slot.activeOrder = new Order({ id: 1, shortAlias: 'test', maker: 1, status: 14 });
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });
  garage.manualNavigationActive = true;
  expect((await garage.ensureReusableSlot(federation)).reason).toBe('manual_navigation');
  garage.resetManualNavigation();
  const result = await garage.ensureReusableSlot(federation);
  expect(result).toMatchObject({ switched: true, fromIndex: 0, toIndex: 1 });
  expect(garage.getSlot()?.token).toBe(garage.garageKey!.deriveRobotToken(1));
  expect(slot.activeOrder).toBeNull();
  expect(slot.isReusable()).toBe(false);
});

it('fails safely after 100 used accounts instead of selecting an unchecked account', async () => {
  const { garage, slot } = await garageWithSlot();
  slot.lastOrder = new Order({ id: 1, maker: 1, status: 14 });
  slot.lastOrderStatusKnown = true;
  for (let i = 0; i <= 100; i++) garage.slots[garage.garageKey!.deriveRobotToken(i)] = slot;
  await expect(garage.findNextUnusedAccount(federation)).rejects.toThrow('No unused account');
  expect(garage.getCurrentAccountIndex()).toBe(0);
});

it.each([undefined, { bad_request: 'rejected' }])(
  'does not publish or discard order history when creation fails (%j)',
  async (response) => {
    const { garage, slot } = await garageWithSlot();
    slot.lastOrder = new Order({ id: 3, maker: 1, status: 5 });
    jest.spyOn(apiClient, 'post').mockResolvedValue(response);
    await garage.makeOrderWithRecovery(federation, { shortAlias: 'test' });
    expect(federation.roboPool.sendEvent).not.toHaveBeenCalled();
    expect(slot.activeOrder).toBeNull();
    expect(slot.lastOrder?.id).toBe(3);
  },
);

it('publishes the creating account even if navigation changes during the request', async () => {
  const { garage, slot } = await garageWithSlot();
  const secret = garage.garageKey!.nostrSecKey;
  jest.spyOn(apiClient, 'post').mockImplementation(async () => {
    garage.garageKey!.setAccountIndex(8);
    return { id: 4, maker: 1 };
  });
  await garage.makeOrderWithRecovery(federation, { shortAlias: 'test' });
  expect(slot.activeOrder?.id).toBe(4);
  const event = jest.mocked(federation.roboPool.sendEvent).mock.calls[0][0];
  expect((nip59.unwrapEvent(event, secret) as Event).tags).toContainEqual(['account', '0']);
});

it('keeps the requested legacy default and loads saved mode without overwriting pending slots', async () => {
  let finishSlots!: (value: string) => void;
  const slots = new Promise<string>((resolve) => {
    finishSlots = resolve;
  });
  const token = new GarageKey(key).getCurrentRobotToken();
  jest.mocked(systemClient.getItem).mockImplementation(async (name) => {
    if (name === 'garage_slots') return slots;
    if (name === 'garage_mode') return 'garageKey';
    return undefined;
  });
  const garage = new Garage();
  const updated = jest.fn();
  garage.registerHook('onSlotUpdate', updated);
  expect(garage.mode).toBe('legacy');
  await Promise.resolve();
  expect(systemClient.setItem).not.toHaveBeenCalled();
  finishSlots(JSON.stringify({ [token]: { token, robots: { test: {} } } }));
  await garage.loadMode();
  expect(garage.mode).toBe('garageKey');
  expect(garage.getSlot(token)?.token).toBe(token);
  expect(updated).toHaveBeenCalled();
  const saves = jest
    .mocked(systemClient.setItem)
    .mock.calls.filter(([name]) => name === 'garage_slots');
  expect(JSON.parse(saves[saves.length - 1][1])[token].token).toBe(token);
});

it('loads a recovered account only once and selects cached accounts before the refresh completes', async () => {
  const { garage } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });
  await garage.createRobotFromGarageKey(federation, 1);
  expect(get).toHaveBeenCalledTimes(1);
  const accountOne = garage.getSlot();
  await garage.createRobotFromGarageKey(federation, 0);
  let finish: (value: object) => void = () => {};
  let started: () => void = () => {};
  const requestStarted = new Promise<void>((resolve) => {
    started = resolve;
  });
  get.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
        started();
      }),
  );
  const switching = garage.createRobotFromGarageKey(federation, 1);
  await requestStarted;
  expect(garage.getSlot()).toBe(accountOne);
  finish({ earned_rewards: 0 });
  await switching;
});

it('activeOrder takes priority over lastOrder when the robot reports both', async () => {
  const { slot } = await garageWithSlot();
  jest
    .spyOn(apiClient, 'get')
    .mockResolvedValue({ earned_rewards: 0, active_order_id: 7, last_order_id: 3 });
  await slot.fetchRobot(federation);
  expect(slot.activeOrder?.id).toBe(7);
  expect(slot.lastOrder?.id).toBe(3);
});

it('does not update lastOrder when robot reports the same id for both active and last order', async () => {
  const { slot } = await garageWithSlot();
  jest
    .spyOn(apiClient, 'get')
    .mockResolvedValue({ earned_rewards: 0, active_order_id: 9, last_order_id: 9 });
  await slot.fetchRobot(federation);
  expect(slot.activeOrder?.id).toBe(9);
  expect(slot.lastOrder).toBeNull();
});

it('activeOrder from coordinator A is not cleared by a no-active-order response from coordinator B', async () => {
  const twoCoordFederation = {
    getCoordinatorsAlias: () => ['coordA', 'coordB'],
    getCoordinator: (alias: string) => ({ shortAlias: alias, url: `https://${alias}.example` }),
    roboPool: { sendEvent: jest.fn() },
  } as unknown as Federation;

  const garage = new Garage();
  await garage.waitForSlotsLoaded();
  garage.setMode('garageKey');
  garage.setGarageKey(new GarageKey(key));
  const token = garage.garageKey!.getCurrentRobotToken();
  const slot = new Slot(token, ['coordA', 'coordB'], {}, jest.fn());
  garage.slots[token] = slot;
  garage.currentSlot = token;
  await Promise.resolve();
  jest.mocked(slot.onSlotUpdate).mockClear();

  const get = jest.spyOn(apiClient, 'get');
  get.mockImplementation(async (url: string) => {
    if ((url as string).includes('coordA')) return { earned_rewards: 0, active_order_id: 5 };
    return { earned_rewards: 0, last_order_id: 3 };
  });

  await slot.fetchRobot(twoCoordFederation);

  expect(slot.activeOrder?.id).toBe(5);
  expect(slot.activeOrder?.shortAlias).toBe('coordA');
  expect(slot.lastOrder?.id).toBe(3);
});

it('generateRobot creates a garageKey and uses account #0 when starting from legacy mode', async () => {
  const garage = new Garage();
  await garage.waitForSlotsLoaded();
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });

  expect(garage.getMode()).toBe('legacy');
  expect(garage.getGarageKey()).toBeNull();

  await garage.generateRobot(federation);

  expect(garage.getMode()).toBe('garageKey');
  const garageKey = garage.getGarageKey();
  expect(garageKey).not.toBeNull();
  expect(garageKey!.currentAccountIndex).toBe(0);

  const expectedToken = garageKey!.deriveRobotToken(0);
  expect(garage.currentSlot).toBe(expectedToken);
  expect(garage.getSlot()?.token).toBe(expectedToken);
});

it('generateRobot reuses an existing garageKey and does not overwrite it', async () => {
  const garage = new Garage();
  await garage.waitForSlotsLoaded();
  garage.setMode('garageKey');
  garage.setGarageKey(new GarageKey(key));
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });

  const originalKey = garage.getGarageKey();
  await garage.generateRobot(federation);

  expect(garage.getGarageKey()).toBe(originalKey);
  expect(garage.currentSlot).toBe(originalKey!.deriveRobotToken(originalKey!.currentAccountIndex));
});

it('createRobotFromGarageKey stamps accountIndex on the slot', async () => {
  const { garage } = await garageWithSlot();
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });
  await garage.createRobotFromGarageKey(federation, 3);
  expect(garage.getSlot()?.accountIndex).toBe(3);
  expect(garage.garageKey!.currentAccountIndex).toBe(3);
});

it('setCurrentSlot syncs garageKey account index to the slot accountIndex', async () => {
  const { garage } = await garageWithSlot();
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });

  await garage.createRobotFromGarageKey(federation, 2);
  const tokenTwo = garage.garageKey!.deriveRobotToken(2);
  expect(garage.garageKey!.currentAccountIndex).toBe(2);

  await garage.createRobotFromGarageKey(federation, 0);
  expect(garage.garageKey!.currentAccountIndex).toBe(0);

  garage.setCurrentSlot(tokenTwo);
  expect(garage.garageKey!.currentAccountIndex).toBe(2);
});

it('setCurrentSlot does not change account index for slots without an accountIndex', async () => {
  const { garage } = await garageWithSlot();
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });

  await garage.createRobotFromGarageKey(federation, 5);
  expect(garage.garageKey!.currentAccountIndex).toBe(5);

  const legacyToken = 'some-legacy-token-without-account-index';
  garage.slots[legacyToken] = new Slot(legacyToken, ['test'], {}, jest.fn());

  garage.setCurrentSlot(legacyToken);
  expect(garage.garageKey!.currentAccountIndex).toBe(5);
});

it('findNextUnusedAccount fetches a loading slot before judging it and finds it unused', async () => {
  const { garage } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get');

  get.mockResolvedValueOnce({ earned_rewards: 0, last_order_id: 10 });
  get.mockResolvedValueOnce({ status: 5, maker: 1, is_participant: true });
  await garage.createRobotFromGarageKey(federation, 1);

  const slotOne = garage.getSlot(garage.garageKey!.deriveRobotToken(1))!;
  expect(slotOne.isReusable()).toBe(true);

  slotOne.loading = true;
  get.mockResolvedValue({ earned_rewards: 0 });

  const nextIndex = await garage.findNextUnusedAccount(federation, 1);
  expect(nextIndex).toBe(1);
  expect(slotOne.loading).toBe(false);
});

it('findNextUnusedAccount skips a loading slot that turns out to be used', async () => {
  const { garage } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get');

  get.mockResolvedValueOnce({ earned_rewards: 0 });
  await garage.createRobotFromGarageKey(federation, 1);

  const slotOne = garage.getSlot(garage.garageKey!.deriveRobotToken(1))!;
  slotOne.loading = true;
  slotOne.lastOrder = new Order({ id: 10, maker: 1 });
  slotOne.lastOrderStatusKnown = false;

  get.mockResolvedValueOnce({ earned_rewards: 0, last_order_id: 10 });
  get.mockResolvedValueOnce({ status: 9, maker: 1, is_participant: true });

  const nextIndex = await garage.findNextUnusedAccount(federation, 1);
  expect(nextIndex).toBe(2);
});

it('the exact reported scenario: order goes to #1 not #2 when user is put back on #0 after auto-switch', async () => {
  const { garage, slot: slotZero } = await garageWithSlot();
  const get = jest.spyOn(apiClient, 'get');

  slotZero.lastOrder = new Order({ id: 1, shortAlias: 'test', maker: 1, status: 14 });
  slotZero.lastOrderStatusKnown = true;

  get.mockResolvedValue({ earned_rewards: 0 });
  garage.resetManualNavigation();
  const switchResult = await garage.ensureReusableSlot(federation, { source: 'auto' });
  expect(switchResult).toMatchObject({ switched: true, fromIndex: 0, toIndex: 1 });
  const tokenOne = garage.garageKey!.deriveRobotToken(1);
  expect(garage.getSlot()?.token).toBe(tokenOne);
  expect(garage.garageKey!.currentAccountIndex).toBe(1);
  expect(garage.getSlot()?.accountIndex).toBe(1);

  garage.setCurrentSlot(garage.garageKey!.deriveRobotToken(0));
  expect(garage.garageKey!.currentAccountIndex).toBe(0);

  const nextIndex = await garage.findNextUnusedAccount(
    federation,
    garage.getCurrentAccountIndex() + 1,
  );
  expect(nextIndex).toBe(1);
});

it('ensureRobot reuses the existing per-coordinator robot', async () => {
  const { slot } = await garageWithSlot();
  const robot = slot.ensureRobot(federation, 'test');
  expect(robot).toBe(slot.robots['test']);
  expect(slot.robots['test'].shortAlias).toBe('test');
});

it('ensureRobot creates a robot for a coordinator the slot has none for', async () => {
  const { slot } = await garageWithSlot();
  jest.spyOn(apiClient, 'get').mockResolvedValue({ earned_rewards: 0 });

  const created = slot.ensureRobot(federation, 'other');

  expect(slot.robots['other']).toBe(created);
  expect(created?.token).toBe(slot.token);
  expect(created?.tokenSHA256).toBe(slot.robots['test'].tokenSHA256);
  expect(created?.encPrivKey).toBe(slot.robots['test'].encPrivKey);
  expect(slot.robots['other'].shortAlias).toBe('other');
});

it('ensureRobot returns null when the slot has no default robot with a token', async () => {
  const { slot } = await garageWithSlot();
  slot.robots['test'].token = undefined;
  expect(slot.ensureRobot(federation, 'other')).toBeNull();
});
