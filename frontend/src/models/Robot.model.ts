import { apiClient, type Auth } from '../services/api';
import { reviewActionContent, signAction, timedActionContent } from '../utils/actionSignature';
import type Federation from './Federation.model';

interface RobotApiResponse {
  bad_request?: string;
  nickname?: string;
  active_order_id?: number | null;
  last_order_id?: number | null;
  earned_rewards?: number;
  wants_stealth?: boolean;
  tg_enabled?: boolean;
  tg_bot_name?: string;
  tg_token?: string;
  found?: boolean;
  last_login?: string;
  public_key?: string;
  encrypted_private_key?: string;
  nostr_pubkey?: string;
  webhook_url?: string;
  webhook_enabled?: boolean;
  webhook_api_key?: string;
  nostr_forward_pubkey?: string | null;
  nostr_forward_relay?: string | null;
  nostr_forward_enabled?: boolean;
}

interface RewardApiResponse {
  successful_withdrawal?: boolean;
  bad_invoice?: string;
}

interface WebhookApiResponse {
  webhook_url: string | null;
  webhook_enabled: boolean;
  webhook_api_key: string | null;
}

interface NostrForwardSettings {
  nostr_forward_pubkey: string | null;
  nostr_forward_relay: string | null;
  nostr_forward_enabled: boolean;
}

interface ReviewApiResponse {
  token?: string;
}

class Robot {
  constructor(attributes?: object) {
    Object.assign(this, attributes);
  }

  public token?: string;
  public pubKey?: string;
  public encPrivKey?: string;
  public nostrPubKey?: string;
  public stealthInvoices: boolean = true;
  public activeOrderId?: number;
  public lastOrderId?: number;
  public earnedRewards: number = 0;
  public tgEnabled: boolean = false;
  public tgBotName: string = 'unknown';
  public tgToken: string = 'unknown';
  public loading: boolean = true;
  public found: boolean = false;
  public last_login: string = '';
  public shortAlias: string = '';
  public bitsEntropy?: number;
  public shannonEntropy?: number;
  public tokenSHA256: string = '';
  public hasEnoughEntropy: boolean = false;

  public webhookUrl: string = '';
  public webhookEnabled: boolean = false;
  public webhookApiKey: string = '';
  public nostrForwardPubkey: string = '';
  public nostrForwardRelay: string = '';
  public nostrForwardEnabled: boolean = false;

  update = (attributes: object): void => {
    Object.assign(this, attributes);
  };

  getAuthHeaders = (): Auth | null => {
    const tokenSHA256 = this.tokenSHA256 ?? '';
    const encPrivKey = this.encPrivKey ?? '';
    const pubKey = this.pubKey ?? '';
    const nostrPubkey = this.nostrPubKey ?? '';

    return {
      tokenSHA256,
      nostrPubkey,
      keys: {
        pubKey: pubKey.replace(/\r\n?/g, '\n').split('\n').join('\\'),
        encPrivKey: encPrivKey.replace(/\r\n?/g, '\n').split('\n').join('\\'),
      },
    };
  };

  fetch = async (federation: Federation): Promise<Robot | null> => {
    const authHeaders = this.getAuthHeaders();
    const coordinator = federation.getCoordinator(this.shortAlias);

    if (!coordinator) {
      // Coordinator removed from the live federation — unreachable; resolve the
      // loading state (it defaults to true and nothing else would reset it here).
      this.loading = false;
      return null;
    }

    if (!authHeaders || !this.hasEnoughEntropy) return null;

    // A coordinator without an address for the current network/origin cannot serve
    // this robot — any order ids it holds are stale (possibly fetched against the
    // wrong host by a previous bug), so clear them and resolve the loading state
    // (it defaults to true and nothing else would ever reset it here).
    if (!coordinator.url) {
      this.update({ activeOrderId: null, lastOrderId: null });
      this.loading = false;
      return this;
    }

    this.loading = true;

    await apiClient
      .get(coordinator.url, '/api/robot/', authHeaders, true)
      .then((raw) => {
        const data = raw as RobotApiResponse;
        if (data?.bad_request) {
          console.error(data?.bad_request);
          return;
        }

        this.update({
          nickname: data.nickname,
          activeOrderId: data.active_order_id ?? null,
          lastOrderId: data.last_order_id ?? null,
          earnedRewards: data.earned_rewards ?? 0,
          stealthInvoices: data.wants_stealth,
          tgEnabled: data.tg_enabled,
          tgBotName: data.tg_bot_name,
          tgToken: data.tg_token,
          found: data?.found,
          last_login: data.last_login,
          pubKey: data.public_key,
          encPrivKey: data.encrypted_private_key,
          nostrPubKey: data.nostr_pubkey,
          webhookUrl: data.webhook_url ?? '',
          webhookEnabled: data.webhook_enabled ?? false,
          webhookApiKey: data.webhook_api_key ?? '',
          nostrForwardPubkey: data.nostr_forward_pubkey ?? '',
          nostrForwardRelay: data.nostr_forward_relay ?? '',
          nostrForwardEnabled: data.nostr_forward_enabled ?? false,
        });
      })
      .catch((e) => {
        console.log(e);
      })
      .finally(() => (this.loading = false));

    return this;
  };

  fetchReward = async (
    federation: Federation,
    signedInvoice: string,
    routingBudgetPPM?: number,
  ): Promise<null | {
    bad_invoice?: string;
    successful_withdrawal?: boolean;
  }> => {
    if (!federation) return null;

    const coordinator = federation.getCoordinator(this.shortAlias);
    if (!coordinator || !coordinator.url) return {};
    const body: { invoice: string; routing_budget_ppm?: number } = {
      invoice: signedInvoice,
    };
    if (routingBudgetPPM !== undefined) {
      body.routing_budget_ppm = routingBudgetPPM;
    }
    const data = (await apiClient
      .post(
        coordinator.url,
        '/api/reward/',
        body,
        { tokenSHA256: this.tokenSHA256 },
      )
      .catch((e) => {
        console.log(e);
      })) as RewardApiResponse | undefined;
    this.earnedRewards = data?.successful_withdrawal === true ? 0 : this.earnedRewards;

    return data ?? {};
  };

  fetchStealth = async (federation: Federation, wantsStealth: boolean): Promise<void> => {
    if (!federation) return;

    const coordinator = federation.getCoordinator(this.shortAlias);
    if (!coordinator || !coordinator.url) return;
    const signature = await signAction(
      timedActionContent('stealth', this.shortAlias),
      this.encPrivKey,
      this.token,
    );
    await apiClient
      .post(
        coordinator.url,
        '/api/stealth/',
        { wantsStealth, signature },
        { tokenSHA256: this.tokenSHA256 },
      )
      .catch((e) => {
        console.log(e);
      });

    this.stealthInvoices = wantsStealth;
  };

  fetchWebhook = async (
    federation: Federation,
    settings: {
      webhook_url?: string;
      webhook_enabled?: boolean;
      webhook_api_key?: string;
    },
  ): Promise<boolean> => {
    const coordinator = federation.getCoordinator(this.shortAlias);
    if (!coordinator || !coordinator.url) return false;

    try {
      const signature = await signAction(
        timedActionContent('robot', this.shortAlias),
        this.encPrivKey,
        this.token,
      );
      const raw = await apiClient.put(
        coordinator.url,
        '/api/robot/',
        { ...settings, signature },
        {
          tokenSHA256: this.tokenSHA256,
        },
      );
      const data = raw as Partial<WebhookApiResponse> | undefined;
      if (
        !data ||
        (typeof data.webhook_url !== 'string' && data.webhook_url !== null) ||
        typeof data.webhook_enabled !== 'boolean' ||
        (typeof data.webhook_api_key !== 'string' && data.webhook_api_key !== null)
      ) {
        return false;
      }

      this.update({
        webhookUrl: data.webhook_url ?? '',
        webhookEnabled: data.webhook_enabled,
        webhookApiKey: data.webhook_api_key ?? '',
      });
      return true;
    } catch (e) {
      console.log(e);
      return false;
    }
  };

  saveNostrForward = async (
    federation: Federation,
    settings: NostrForwardSettings,
  ): Promise<boolean> => {
    const coordinator = federation.getCoordinator(this.shortAlias);
    if (!coordinator || !coordinator.url) return false;

    try {
      const signature = await signAction(
        timedActionContent('robot', this.shortAlias),
        this.encPrivKey,
        this.token,
      );
      const raw = await apiClient.put(
        coordinator.url,
        '/api/robot/',
        { ...settings, signature },
        {
          tokenSHA256: this.tokenSHA256,
        },
      );
      const data = raw as Partial<NostrForwardSettings> | undefined;
      if (
        !data ||
        (typeof data.nostr_forward_pubkey !== 'string' && data.nostr_forward_pubkey !== null) ||
        (typeof data.nostr_forward_relay !== 'string' && data.nostr_forward_relay !== null) ||
        typeof data.nostr_forward_enabled !== 'boolean'
      ) {
        return false;
      }

      this.update({
        nostrForwardPubkey: data.nostr_forward_pubkey ?? '',
        nostrForwardRelay: data.nostr_forward_relay ?? '',
        nostrForwardEnabled: data.nostr_forward_enabled,
      });
      return true;
    } catch (e) {
      console.log(e);
      return false;
    }
  };

  loadReviewToken = (
    federation: Federation,
    onDataLoad: (token: string) => void = () => {},
  ): void => {
    if (!federation) return;

    const coordinator = federation.getCoordinator(this.shortAlias);
    if (!coordinator || !coordinator.url) return;

    void signAction(reviewActionContent(this.nostrPubKey ?? ''), this.encPrivKey, this.token).then(
      (signature) => {
        apiClient
          .post(
            coordinator.url,
            '/api/review/',
            { pubkey: this.nostrPubKey, signature },
            {
              tokenSHA256: this.tokenSHA256,
            },
          )
          .then((raw) => {
            const data = raw as ReviewApiResponse | undefined;
            if (data?.token) {
              onDataLoad(data.token);
            }
          })
          .catch((e) => {
            console.log(e);
          });
      },
    );
  };
}

export default Robot;
