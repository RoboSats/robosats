import {
  DISPUTE_STATEMENT_MAX_LENGTH,
  buildDisputeStatement,
  type DisputeChatMessage,
} from '../disputeStatement';

const LONG_STATEMENT =
  'I am the maker and the taker never sent the fiat. I have chat evidence attached ' +
  'and my contact method is a SimpleX incognito link below. Please review the trade.';

const makeMessage = (index: number, size: number, nick = 'peerNick'): DisputeChatMessage => ({
  index,
  encryptedMessage: `-----BEGIN PGP MESSAGE-----\n${'a'.repeat(size)}\n-----END PGP MESSAGE-----`,
  plainTextMessage: `message number ${index} ${'x'.repeat(size)}`,
  validSignature: true,
  userNick: nick,
  time: '2026-11-29 00:00:00',
});

describe('buildDisputeStatement', () => {
  it('prepends the contact method without attaching logs', () => {
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contactMethod: 'simplex',
      contact: 'https://simplex.example/link',
      attachLogs: false,
    });

    expect(built.statement).toBe(`simplex: https://simplex.example/link \n\n ${LONG_STATEMENT}`);
    expect(built.attachedMessages).toBe(0);
    expect(built.droppedMessages).toBe(0);
    expect(built.failedMessages).toBe(0);
  });

  it('attaches chat logs as a JSON payload with both plaintext and ciphertext', () => {
    const messages = [makeMessage(1, 10), makeMessage(2, 10, 'urNick')];
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contactMethod: 'simplex',
      contact: 'https://simplex.example/link',
      messages,
      attachLogs: true,
    });

    const payload = JSON.parse(built.statement);
    expect(payload.statement).toBe(`simplex: https://simplex.example/link \n\n ${LONG_STATEMENT}`);
    expect(payload.messages).toHaveLength(2);
    expect(payload.messages[0].encryptedMessage).toMatch(/^-----BEGIN PGP MESSAGE-----/);
    expect(payload.messages[1].plainTextMessage).toContain('message number 2');
    expect(built.attachedMessages).toBe(2);
    expect(built.droppedMessages).toBe(0);
    expect(built.failedMessages).toBe(0);
  });

  it('omits messages whose decryption failed and counts them', () => {
    const failed = { ...makeMessage(1, 5), plainTextMessage: '', validSignature: false };
    const messages = [failed, makeMessage(2, 5)];
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contact: 'contact',
      messages,
      attachLogs: true,
    });

    expect(built.attachedMessages).toBe(1);
    expect(built.failedMessages).toBe(1);
    const payload = JSON.parse(built.statement);
    expect(payload.messages[0].index).toBe(2);
  });

  it('orders messages by index regardless of input order', () => {
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contact: 'contact',
      messages: [makeMessage(3, 5), makeMessage(1, 5), makeMessage(2, 5)],
      attachLogs: true,
    });

    const indexes = JSON.parse(built.statement).messages.map(
      (message: DisputeChatMessage) => message.index,
    );
    expect(indexes).toEqual([1, 2, 3]);
  });

  it('drops the oldest messages first until the payload fits the backend limit', () => {
    const messages = [1, 2, 3, 4, 5].map((index) => makeMessage(index, 20_000));
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contact: 'contact',
      messages,
      attachLogs: true,
    });

    expect(built.statement.length).toBeLessThanOrEqual(DISPUTE_STATEMENT_MAX_LENGTH);
    expect(built.droppedMessages).toBeGreaterThan(0);
    expect(built.attachedMessages + built.droppedMessages).toBe(messages.length);
    expect(built.failedMessages).toBe(0);
    const indexes = JSON.parse(built.statement).messages.map(
      (message: DisputeChatMessage) => message.index,
    );
    expect(indexes).toEqual([5]);
  });

  it('reports zero attached messages when even the newest message cannot fit', () => {
    const messages = [makeMessage(1, DISPUTE_STATEMENT_MAX_LENGTH)];
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contact: 'contact',
      messages,
      attachLogs: true,
    });

    expect(built.attachedMessages).toBe(0);
    expect(built.droppedMessages).toBe(1);
    expect(built.statement.length).toBeLessThanOrEqual(DISPUTE_STATEMENT_MAX_LENGTH);
    expect(JSON.parse(built.statement).messages).toHaveLength(0);
  });

  it('keeps an oversized statement over the limit even after dropping every message', () => {
    const built = buildDisputeStatement({
      statement: 'x'.repeat(DISPUTE_STATEMENT_MAX_LENGTH),
      contact: 'contact',
      messages: [makeMessage(1, 100)],
      attachLogs: true,
    });

    expect(built.statement.length).toBeGreaterThan(DISPUTE_STATEMENT_MAX_LENGTH);
    expect(built.attachedMessages).toBe(0);
    expect(built.droppedMessages).toBe(1);
    expect(JSON.parse(built.statement).messages).toHaveLength(0);
  });

  it('keeps payloads under the backend limit untouched', () => {
    const messages = [makeMessage(1, 100)];
    const built = buildDisputeStatement({
      statement: LONG_STATEMENT,
      contact: 'contact',
      messages,
      attachLogs: true,
    });

    expect(built.droppedMessages).toBe(0);
    expect(built.statement.length).toBeLessThanOrEqual(DISPUTE_STATEMENT_MAX_LENGTH);
    expect(DISPUTE_STATEMENT_MAX_LENGTH).toBe(50_000);
  });
});
