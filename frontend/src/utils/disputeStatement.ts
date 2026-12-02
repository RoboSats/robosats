export interface DisputeChatMessage {
  index: number;
  encryptedMessage: string;
  plainTextMessage: string;
  validSignature: boolean;
  userNick: string;
  time: string;
}

export interface BuiltDisputeStatement {
  statement: string;
  attachedMessages: number;
  droppedMessages: number;
  failedMessages: number;
}

export const DISPUTE_STATEMENT_MAX_LENGTH = 50_000;

interface BuildDisputeStatementArgs {
  statement: string;
  contactMethod?: string;
  contact?: string;
  messages?: DisputeChatMessage[];
  attachLogs: boolean;
}

const serializePayload = (statement: string, messages: DisputeChatMessage[]): string =>
  JSON.stringify({ statement, messages }, null, 2);

export function buildDisputeStatement({
  statement,
  contactMethod = '',
  contact = '',
  messages = [],
  attachLogs,
}: BuildDisputeStatementArgs): BuiltDisputeStatement {
  const statementWithContact = `${contactMethod}: ${contact} \n\n ${statement}`;

  if (!attachLogs) {
    return {
      statement: statementWithContact,
      attachedMessages: 0,
      droppedMessages: 0,
      failedMessages: 0,
    };
  }

  const usable = messages
    .filter((message) => message.plainTextMessage !== '')
    .sort((a, b) => a.index - b.index);
  const failedMessages = messages.length - usable.length;

  let kept = usable;
  let droppedMessages = 0;

  while (serializePayload(statementWithContact, kept).length > DISPUTE_STATEMENT_MAX_LENGTH) {
    if (kept.length === 0) break;
    kept = kept.slice(1);
    droppedMessages += 1;
  }

  return {
    statement: serializePayload(statementWithContact, kept),
    attachedMessages: kept.length,
    droppedMessages,
    failedMessages,
  };
}
