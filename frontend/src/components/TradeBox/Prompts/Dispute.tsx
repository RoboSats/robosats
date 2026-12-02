import React, { useContext, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Checkbox,
  FormControlLabel,
  Grid,
  MenuItem,
  Select,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import { LoadingButton } from '@mui/lab';
import { Contact, Order } from '../../../models';
import { UseFederationStoreType, FederationContext } from '../../../contexts/FederationContext';
import { apiClient } from '../../../services/api';
import { GarageContext, UseGarageStoreType } from '../../../contexts/GarageContext';
import { EncryptedChatMessage, ServerMessage } from '../EncryptedChat';
import { decryptMessage, signCleartextMessage } from '../../../pgp';
import { SubmitActionProps } from '../index';
import {
  DISPUTE_STATEMENT_MAX_LENGTH,
  buildDisputeStatement,
} from '../../../utils/disputeStatement';

export interface DisputeForm {
  statement: string;
  contactMethod: string;
  badContact: string;
  contact: string;
  attachLogs: boolean;
  badStatement: string;
}

export const defaultDispute: DisputeForm = {
  statement: '',
  attachLogs: false,
  contactMethod: '',
  contact: '',
  badContact: '',
  badStatement: '',
};

type ChatLogState = 'idle' | 'loading' | 'loaded' | 'failed';

const CHAT_LOG_RETRY_MS = 5000;
const CHAT_LOG_MAX_ATTEMPTS = 4;

interface DisputePromptProps {
  submitAction: (propr: SubmitActionProps) => void;
  order: Order;
  dispute: DisputeForm;
  shortAlias: string;
  setDispute: (state: DisputeForm) => void;
}

export const DisputePrompt = ({
  submitAction,
  order,
  dispute,
  shortAlias,
  setDispute,
}: DisputePromptProps): React.JSX.Element => {
  const { t } = useTranslation();
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { garage } = useContext<UseGarageStoreType>(GarageContext);

  const contactMethods: Contact = federation.getCoordinator(shortAlias)?.contact ?? {};

  const [messages, setMessages] = useState<EncryptedChatMessage[]>([]);
  const [logState, setLogState] = useState<ChatLogState>('idle');
  const [loading, setLoading] = useState<boolean>(false);
  const messagesRef = useRef<EncryptedChatMessage[]>([]);
  const retryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (retryTimerRef.current) clearTimeout(retryTimerRef.current);
    },
    [],
  );

  useEffect(() => {
    if (dispute.badStatement !== '') setLoading(false);
  }, [dispute.badStatement]);

  useEffect(() => {
    if (order.statement_submitted) setLoading(false);
  }, [order.statement_submitted]);

  const mergeMessages = (decrypted: EncryptedChatMessage[]): EncryptedChatMessage[] => {
    const merged = [...messagesRef.current];
    decrypted.forEach((message) => {
      const existing = merged.find((item) => item.index === message.index);
      if (existing != null) {
        merged[merged.indexOf(existing)] = message;
      } else {
        merged.push(message);
      }
    });
    merged.sort((a, b) => a.index - b.index);
    messagesRef.current = merged;
    setMessages(merged);
    return merged;
  };

  const decryptMessages = async (
    serverMessages: ServerMessage[],
    peerPubKey: string,
  ): Promise<{ decrypted: EncryptedChatMessage[]; failed: number }> => {
    const slot = garage.getSlot();
    const robot = slot?.getRobot(shortAlias);
    const decrypted: EncryptedChatMessage[] = [];
    let failed = 0;

    if (slot && robot) {
      for (const dataFromServer of serverMessages) {
        if (dataFromServer.message.substring(0, 27) === `-----BEGIN PGP MESSAGE-----`) {
          const senderPubKey = dataFromServer.nick === order.ur_nick ? robot.pubKey : peerPubKey;
          if (!senderPubKey || !robot.encPrivKey || !slot.token) {
            failed += 1;
            continue;
          }
          try {
            const decryptedData = await decryptMessage(
              dataFromServer.message.split('\\').join('\n'),
              senderPubKey,
              robot.encPrivKey,
              slot.token,
            );
            decrypted.push({
              index: dataFromServer.index,
              encryptedMessage: dataFromServer.message.split('\\').join('\n'),
              plainTextMessage: decryptedData.decryptedMessage,
              validSignature: decryptedData.validSignature,
              userNick: dataFromServer.nick,
              time: dataFromServer.time,
            });
          } catch {
            failed += 1;
          }
        }
      }
    }

    return { decrypted, failed };
  };

  const scheduleRetry = (attempt: number): boolean => {
    if (attempt + 1 >= CHAT_LOG_MAX_ATTEMPTS) return false;
    retryTimerRef.current = setTimeout(() => loadChatLogs(attempt + 1), CHAT_LOG_RETRY_MS);
    return true;
  };

  const loadChatLogs = (attempt = 0): void => {
    const url = federation.getCoordinator(shortAlias)?.url ?? '';
    const slot = garage.getSlot();
    const robot = slot?.ensureRobot(federation, shortAlias);

    if (!url || !slot || !robot) {
      if (!scheduleRetry(attempt)) setLogState('failed');
      return;
    }

    setLogState('loading');
    apiClient
      .get(url, `/api/chat/?order_id=${order.id}&offset=0`, {
        tokenSHA256: robot.tokenSHA256 ?? '',
      })
      .then((results: object | undefined) => {
        if (results == null) {
          if (!scheduleRetry(attempt)) setLogState('failed');
          return;
        }
        const r = results as { messages: ServerMessage[]; peer_pubkey?: string };
        const peerPubKey = (r.peer_pubkey ?? '').split('\\').join('\n');
        void decryptMessages(r.messages ?? [], peerPubKey).then(({ decrypted }) => {
          const merged = mergeMessages(decrypted);
          const peerServerMessages = (r.messages ?? []).filter(
            (dataFromServer) =>
              dataFromServer.message.substring(0, 27) === '-----BEGIN PGP MESSAGE-----' &&
              dataFromServer.nick !== order.ur_nick,
          );
          const missingPeer = peerServerMessages.filter(
            (dataFromServer) => !merged.some((message) => message.index === dataFromServer.index),
          ).length;

          if (missingPeer > 0 && peerPubKey === '' && scheduleRetry(attempt)) return;

          const usable = merged.filter((message) => message.plainTextMessage !== '').length;
          setLogState(usable > 0 ? 'loaded' : 'failed');
        });
      })
      .catch(() => {
        if (!scheduleRetry(attempt)) setLogState('failed');
      });
  };

  useEffect(() => {
    if (dispute.attachLogs && logState === 'idle') loadChatLogs();
  }, [dispute.attachLogs]);

  const submitStatement = function (): void {
    const statement = dispute.statement;
    if (!statement || statement.trim() === '' || statement.length < 100) {
      setDispute({
        ...dispute,
        badStatement: t('The statement is too short. Make sure to be thorough.'),
      });
    } else if (!dispute.contact || dispute.contact.trim() === '') {
      setDispute({ ...dispute, badContact: t('A contact method is required') });
    } else if (dispute.attachLogs && logState !== 'loaded') {
      setDispute({
        ...dispute,
        badStatement: t(
          'The chat logs could not be loaded. Uncheck "Attach chat logs" to submit the statement without them.',
        ),
      });
    } else {
      const slot = garage.getSlot();
      const robot = slot?.ensureRobot(federation, shortAlias);
      const token = slot?.token;

      if (robot?.encPrivKey == null || token == null) return;

      const built = buildDisputeStatement({
        statement,
        contactMethod: dispute.contactMethod,
        contact: dispute.contact,
        messages,
        attachLogs: dispute.attachLogs,
      });

      if (built.statement.length > DISPUTE_STATEMENT_MAX_LENGTH) {
        setDispute({
          ...dispute,
          badStatement: t(
            'The statement is too long. Statements are limited to {{max}} characters.',
            {
              max: DISPUTE_STATEMENT_MAX_LENGTH.toLocaleString('en-US'),
            },
          ),
        });
        return;
      }

      if (dispute.attachLogs && built.attachedMessages === 0) {
        setDispute({
          ...dispute,
          badStatement: t(
            'The chat logs are too large to attach. Uncheck "Attach chat logs" to submit without them.',
          ),
        });
        return;
      }

      setLoading(true);
      signCleartextMessage(built.statement, robot.encPrivKey, token)
        .then((signedStatement) => {
          submitAction({ action: 'submit_statement', statement: signedStatement });
        })
        .catch((error) => {
          setDispute({
            ...dispute,
            badStatement: error != null ? String(error) : 'PGP signing error',
          });
          setLoading(false);
        });
    }
  };

  return (
    <Grid container style={{ width: '100%', padding: 16 }} sx={{ flexDirection: 'column' }}>
      <Grid>
        <Typography variant='body2'>
          {t(
            'Please, submit your statement. Be clear and specific about what happened and provide the necessary evidence. You MUST provide a contact method: burner email, SimpleX incognito link or telegram (make sure to create a searchable username) to follow up with the dispute solver (your trade host/coordinator). Disputes are solved at the discretion of real robots (aka humans), so be as helpful as possible to ensure a fair outcome.',
          )}
        </Typography>
      </Grid>
      <Grid>
        <Grid size={12}>
          <TextField
            error={dispute.badStatement !== ''}
            helperText={dispute.badStatement}
            label={t('Submit dispute statement')}
            required
            fullWidth
            multiline
            rows={4}
            onChange={(e) => {
              setDispute({ ...dispute, statement: e.target.value });
            }}
          />
        </Grid>
        <Grid size={12}>
          <Select
            variant='standard'
            required
            fullWidth
            displayEmpty
            value={dispute.contactMethod}
            onChange={(e) => {
              setDispute({ ...dispute, contactMethod: String(e.target.value) });
            }}
            renderValue={(value: unknown) => {
              const v = value as string;
              if (!v) {
                return <span style={{ color: 'gray' }}>{t('Select a contact method')}</span>;
              }
              return v.charAt(0).toUpperCase() + v.slice(1);
            }}
          >
            <MenuItem value='' disabled>
              {t('Select a contact method')}
            </MenuItem>
            {Object.keys(contactMethods).map((contact) => {
              if (
                !(contactMethods as Record<string, string>)[contact] ||
                (contactMethods as Record<string, string>)[contact] === ''
              )
                return <></>;
              if (['pgp', 'fingerprint', 'website'].includes(contact)) return <></>;

              return (
                <MenuItem value={contact as string} key={contact}>
                  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap' }}>
                    {contact.charAt(0).toUpperCase() + contact.slice(1)}
                  </div>
                </MenuItem>
              );
            })}
            <MenuItem value={'other'} key='other'>
              <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap' }}>
                {t('Other')}
              </div>
            </MenuItem>
          </Select>
        </Grid>
        <Grid size={12}>
          <TextField
            error={dispute.badContact !== ''}
            helperText={dispute.badContact}
            fullWidth
            required
            size='small'
            onChange={(e) => {
              setDispute({ ...dispute, contact: e.target.value });
            }}
          />
        </Grid>
        <Grid>
          <Tooltip
            enterTouchDelay={0}
            placement='top'
            title={t(
              'Attaching chat logs helps the dispute resolution process and adds transparency. However, it might compromise your privacy.',
            )}
          >
            <FormControlLabel
              control={
                <Checkbox
                  checked={dispute.attachLogs}
                  onChange={(_e, attachLogs) => {
                    setDispute({ ...dispute, attachLogs });
                  }}
                />
              }
              label={t('Attach chat logs')}
            />
          </Tooltip>
        </Grid>
        {dispute.attachLogs && logState !== 'loaded' && (
          <Grid size={12}>
            <Typography
              variant='caption'
              color={logState === 'failed' ? 'error' : 'text.secondary'}
            >
              {logState === 'failed'
                ? t(
                    'The chat logs could not be loaded. Uncheck "Attach chat logs" to submit the statement without them.',
                  )
                : t('Loading chat logs...')}
            </Typography>
          </Grid>
        )}
        {dispute.attachLogs && logState === 'loaded' && messages.length > 0 && (
          <Grid size={12}>
            <Typography variant='caption'>
              {t('{{count}} chat messages will be attached', {
                count: messages.filter((message) => message.plainTextMessage !== '').length,
              })}
            </Typography>
          </Grid>
        )}
        <Grid container sx={{ width: '100%', justifyContent: 'center' }}>
          <LoadingButton
            onClick={submitStatement}
            variant='contained'
            color='primary'
            loading={loading}
            disabled={dispute.attachLogs && (logState === 'failed' || logState === 'loading')}
          >
            {t('Submit')}
          </LoadingButton>
        </Grid>
      </Grid>
    </Grid>
  );
};

export default DisputePrompt;
