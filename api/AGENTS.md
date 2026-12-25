# /api — Django REST API (agent reference)

Core backend app: trade state machine, Lightning orchestration, notifications, Nostr, admin.
Child docs (load on demand): `api/models/AGENTS.md`, `api/lightning/AGENTS.md`,
`api/management/commands/AGENTS.md`, `api/nick_generator/AGENTS.md`, `api/tests/AGENTS.md`,
`api/migrations/AGENTS.md`.

## File → role
| File | Role |
|---|---|
| `logics.py` | `Logics` — all trade-state mutation, fee/bond math. Called from `views.py`, never reverse |
| `views.py` | DRF ViewSets, thin — delegate to `Logics`, inject `TAK` pseudo-status |
| `serializers.py` | Validation, incl. `UpdateOrderSerializer.action` dispatch |
| `tasks.py` | Celery tasks |
| `notifications.py` | `Notifications` — multi-channel fan-out |
| `nostr.py` | `Nostr` — order events (kind 38383) + encrypted DMs |
| `admin.py` | Django admin, incl. fund-moving dispute-resolution actions |
| `utils.py` | Price aggregation, base91, PGP clearsign validation, LNURL-pay / Lightning Address resolution (`resolve_lightning_address`) |
| `mempool.py` | mempool.space fee fetch with hard subprocess deadline (Django-free module for `spawn`) |
| `errors.py` | `new_error(code)` — decade-coded error responses |
| `oas_schemas.py` | drf-spectacular overrides, reads live settings at import |

## Endpoints (`urls.py`)
| Endpoint | Method | View | Notes |
|---|---|---|---|
| `/api/schema/` | GET | `SpectacularAPIView` | OpenAPI schema |
| `/api/` | GET | `SpectacularRedocView` | Redoc UI |
| `/api/make/` | POST | `MakerView` | Create order, returns maker bond invoice |
| `/api/order/` | GET/POST | `OrderView` | GET reads state; POST is single dispatch (below) |
| `/api/robot/` | GET/PUT | `RobotView` | Robot profile/settings |
| `/api/book/` | GET | `BookView` | Public order book |
| `/api/info/` | GET | `InfoView` | Coordinator info: version, fees, limits, `devfund` |
| `/api/price/` | GET | `PriceView` | Current market rates |
| `/api/limits/` | GET | `LimitView` | Min/max order size per currency |
| `/api/reward/` | POST | `RewardView` | Claim `earned_rewards` via invoice |
| `/api/historical/` | GET | `HistoricalView` | Aggregated trade volume history |
| `/api/ticks/` | GET | `TickView` | `MarketTick` history |
| `/api/stealth/` | POST | `StealthView` | Toggle stealth invoice descriptions — POST-only |
| `/api/chat/` | GET/POST | `chat.views.ChatView` | Owned by `chat/`, mounted here |
| `/api/notifications/` | GET | `NotificationsView` | In-app notifications |
| `/api/review/` | POST | `ReviewView` | Nostr-signed proof-of-trade token for coordinator rating |

`GET /api/info/` exposes `devfund` (percentage, `DEVFUND` × 100) — the coordinator's real
DevFund donation. Public, additive field; used by the frontend to live-overlay the
federation lottery weight (`donatesToDevFund`) with the coordinator's actual value,
falling back to `frontend/static/federation.json` when `/api/info/` is unreachable.

No `shortAlias` param exists on `/api/order/` — do not invent one. **`POST /api/order/`**
dispatches on `UpdateOrderSerializer.action`: `pause, take, update_invoice, update_address,
submit_statement, dispute, cancel, confirm, undo_confirm, rate_platform`. Optional
`cancel_status` is an optimistic-concurrency guard — `Logics.cancel_order` rejects if
`order.status != cancel_status`.

## Signed actions — bearer = read credential, PGP = write credential

The `tokenSHA256` bearer header is derived only from the token and is identical across all
coordinators, so a coordinator (or anyone who steals the header) can replay it at any other
coordinator and act there as the robot (GHSA-22q8-9ghc-jg3h). Reads can stay bearer-
authenticated; every **state-changing** request additionally requires a cleartext PGP
signature (`signature` body field) made with the robot's private key, verified against
`robot.public_key` via `api/utils.py` helpers. An attacker holding only the auth headers
(`pub_key` + `enc_priv_key`) cannot sign — the token (passphrase) is the missing secret.

Wire format (byte-exact; mirrored in `frontend/src/utils/actionSignature.ts`):

| Request                        | Signed content                            | Window |
| ------------------------------ | ----------------------------------------- | ------ |
| `POST /api/order/` (all actions) | `{action}:{order_id}:{shortAlias}`        | none   |
| `POST /api/make/`              | `make:{shortAlias}:{unix_ts}`             | ±300 s |
| `POST /api/stealth/`           | `stealth:{shortAlias}:{unix_ts}`          | ±300 s |
| `PUT /api/robot/`              | `robot:{shortAlias}:{unix_ts}`            | ±300 s |
| `POST /api/review/`            | `review:{pubkey}`                         | none (idempotent, binds write-once nostr pubkey) |

- `{shortAlias}` is `get_federation_short_alias()` (never raw `COORDINATOR_ALIAS`), the
  same value the frontend signs with.
- Every signed content carries the coordinator alias, so a signature captured at one
  coordinator cannot be replayed at another. `validate_signed_action_timestamp` builds
  the expected alias itself from `get_federation_short_alias()` — a mismatch rejects
  with **error 1061** (distinct from 1048 malformed / 1060 clock skew; a replayed
  signature is neither).
- `submit_statement` carries two signatures: the action signature above **and** the
  `statement` field is itself a cleartext-signed payload (invoice pattern) — the view
  extracts the text with `verify_signed_message` before `Logics.dispute_statement`.
  `verify_signed_message` undoes the RFC4880 dash-escaping (`"- "` prefix) openpgp.js/gpg
  apply to cleartext lines starting with `-` — attached dispute chat logs (JSON with
  embedded `PGP MESSAGE` armor) are full of such lines, and the coordinator must receive
  the payload byte-faithful to what the client signed. Two more byte-level details are
  load-bearing in `verify_signed_message`: the signed message is handed to gpg as
  **UTF-8 bytes** (python-gnupg 0.5.7 re-encodes `str` inputs with its latin-1 default,
  so any non-ASCII statement — accents, emoji, guaranteed in attached chat logs — hashed
  different bytes than openpgp.js signed and failed with error 1048), and the extracted
  cleartext has its RFC4880 CRLF line endings normalized back to LF before
  dash-unescape (openpgp.js emits the armor body with CRLF; without normalization the
  stored statement kept stray `\r` and no longer matched the client-built JSON).
- `update_invoice`/`update_address` keep their pre-existing per-payload signature checks,
  now alongside the uniform action signature.
- `validate_action_signature(user, expected_content, signature)` and
  `validate_signed_action_timestamp(user, action, signature)` return `(True, None)` or
  `(False, new_error(1048))`. Timestamped actions must be within
  `ACTION_SIGNATURE_WINDOW` (300 s) of server time; `review` is exempt (idempotent,
  binds the write-once nostr pubkey). Both helpers fetch the Robot row with
  `Robot.objects.get(user=user)` instead of `user.robot`: accessing the reverse
  relation caches the instance on `request.user` for the whole request, so a
  mid-request penalty mutation (`kick_taker` on pretaker cancel) would be invisible
  to `is_penalized` when the view builds its GET response afterwards.
- Validation runs before any mutation — on `take`, before the `transaction.atomic`
  `select_for_update` block.
- `REQUIRE_SIGNED_ACTIONS` (default `true`) is a temporary escape hatch for coordinators
  mid-upgrade: `false` restores the pre-hardening behaviour for outdated desktop/Android
  clients. Never deploy it permanently — with it off, a stolen bearer can settle escrow.

## Order state machine
19 statuses in `api/models/order.py` — see `api/models/AGENTS.md` for the full enum, expiry
reasons, `t_to_expire` table.

```
WFB(0) → PUB(1) ⇄ PAU(2)
PUB(1) --[take]--> WF2(6) --[finalize_contract]-->  (TakeOrder row; TAK never persisted)
WF2(6) → [WFE(7) xor WFI(8)] → CHA(9) ⇄ FSE(10) → PAY(13) → SUC(14)
                                            ↘ DIS(11) → WFR(16) → MLD(17) / TLD(18)
Side statuses: UCA(4) unilateral cancel, EXP(5) timeout, CCA(12) collaborative cancel,
FAI(15) LN routing failure (retryable back to PAY).
```

**`TAK(3)` never persisted** — real transition is `PUB → WF2` (`Logics.finalize_contract`,
via `follow_invoices.py` on taker-bond lock); `views.py` injects `TAK` only when a live
`TakeOrder` row exists (view-layer projection). Only **escrow settlement** (`settle_escrow`
via `confirm_fiat`) is irreversible; `PAU ⇄ PUB`, `FSE → CHA` (`undo_confirm_fiat_sent`),
`FAI → PAY` (retry) are reversible. `SUC`/`FAI` decided in node layer, not `logics.py`.
`maker_wins`→`TLD`, `taker_wins`→`MLD`, both reachable directly from `DIS`/`WFR` via admin.

## Bond mechanics
3 hold invoices (`LNPayment.Types.HOLD`) per trade: **maker bond** (`MAKEBOND`, before
`PUB`), **taker bond** (`TAKEBOND`, locking drives `WF2`), **trade escrow** (`TRESCROW`,
seller's full amount, settled in `confirm_fiat`). `bond_size`: per-order `Decimal`, default
`settings.DEFAULT_BOND_SIZE`, clamped `MIN_BOND_SIZE`/`MAX_BOND_SIZE`, % of `last_satoshis`.
Losing robot's bond is **settled** to coordinator; counterparty compensated via
`add_slashed_rewards` (split rationale, fee splits, proceeds math: see Product intent below
and `api/models/AGENTS.md`'s **Trade economics**).

## Logics — key methods (`logics.py`)
- `take()` / `kick_taker()` — pre-take `TakeOrder` lifecycle; `kick_taker` sets
  `PENALTY_TIMEOUT` (anti-DDoS, see Product intent)
- `finalize_contract(take_order)` — taker bond locked → contract final, `last_satoshis` frozen
- `gen_maker_hold_invoice()` / `gen_taker_hold_invoice()` / `gen_escrow_hold_invoice()`
- `settle_escrow()`/`return_escrow()`/`cancel_escrow()`/`settle_bond()`/`return_bond()`/
  `cancel_bond()` — escrow/bond outcome primitives (mostly bare functions, no `cls`/`self`)
- `pay_buyer(order)` — flips payout to `FLIGHT` (LN) or `QUEUE` (swap); send happens in
  `follow_invoices.py`
- `confirm_fiat()` / `undo_confirm_fiat_sent()` — fiat-sent state, drives escrow settlement.
  After `settle_escrow`, `wait_htlc_settled` polls `double_check_htlc_is_settled`
  (env `HTLC_SETTLED_CHECK_ATTEMPTS` × `HTLC_SETTLED_CHECK_INTERVAL`, default 30 × 0.2 s,
  about 6 s) because
  since LND v0.22 `SettleInvoice` returns while the invoice is `PENDING_SETTLE` (reported
  as `ACCEPTED` unless `invoices.usestatuspendingsettle` is set); it only reads `SETTLED`
  once the HTLC is irrevocably settled with the peer. If the window passes, the order
  stays in `FSE` with the escrow `SETLED` in the database; a repeated seller confirmation
  does not call `SettleInvoice` again, and `follow_invoices.py`'s
  `finish_settled_escrows()` finishes it when the node reports `SETTLED`. Both paths go
  through `finish_seller_confirmation()`, which locks the order row and re-checks status
  (`FSE`, or `CHA` for an order "undo fiat sent" moved back after the escrow was settled,
  moved to `FSE` first), so bonds are returned and the buyer paid once. It returns the
  bonds only if the buyer can be paid (on-chain payout still `VALID`) and returns
  `pay_buyer`'s result. The buyer cannot undo "fiat sent" once
  the escrow is settled (error 1031). `reward_source_problem` uses the same
  `wait_htlc_settled` for the slashed bond, which `add_slashed_rewards` checks right after
  `settle_bond`. A `SETLED` escrow is not proof the sats arrived: since LND v0.22 it ends
  `CANCELED` if collection fails after the preimage was released.
  `escrow_collection_problem(order, wait=False)` (module level) asks the node and is the
  gate for buyer payouts (`payout_problem`), on-chain payouts (`send_onchain_payments`) and
  the admin dispute actions
- `cancel_order()` / `collaborative_cancel()` — branches per status; post-escrow
  collaborative cancel is **always free** (see Product intent — `oas_schemas.py`'s "future
  cost" text is stale). No collaborative cancel once the escrow is `SETLED` (it can't be
  returned)
- `open_dispute()` / `dispute_statement()` — dispute flow; every timeout-dispute settles
  escrow and both bonds to the coordinator immediately (full custody path, no auto-resolution;
  char limits for statements: see Traps). Runs under the order row lock. If the seller
  already settled the escrow: when the node reports it `SETTLED` the trade is finished
  instead (`finish_seller_confirmation`, returns 1013); otherwise the dispute opens, both
  bonds are still settled (`settle_hold_for_dispute`, which treats "invoice already
  settled" as settled and "invoice already canceled" as returned) and the log records
  what the node reports for the escrow
- `order_expires()` — general timeout handler, branches per status; CHA/FSE timeout
  **auto-opens a dispute** (see Product intent). It cancels the on-chain payout first,
  except in CHA/FSE, where it does so only once the dispute is open (`open_dispute` may
  finish the trade and pay it instead)
- `hold_invoice_state(lnpayment, wait=False)` (module level) — what the node holds of a
  hold invoice: `settled`, `returned` (`CANCELED`, or returned in the database) or
  `pending`; used by the admin dispute actions
- `calc_sats()` / `satoshis_now()` / `price_and_premium_now()` — fiat↔sats conversion
- `compute_cltv_expiry_blocks()`, `create_onchain_payment()`/`update_address()` — on-chain
  swap setup (see `api/lightning/AGENTS.md` + Product intent)
- `compute_proceeds()`, `add_slashed_rewards()`, `withdraw_rewards()`, `summarize_trade()` —
  trade economics, documented in `api/models/AGENTS.md`

## Celery (`tasks.py`) + beat (`robosats/celery/__init__.py`)
| Beat key | Task name | Schedule | Owner |
|---|---|---|---|
| `cache-market-prices` | `cache_external_market_prices` (fn `cache_market`) | 60s | api |
| `users-cleansing` | `users_cleansing` | daily `crontab(0,0)` | api |
| `lnpayments-cleansing` | `payments_cleansing` | daily `crontab(0,0)` | api |
| `chatrooms-cleansing` | `chatrooms_cleansing` | daily `crontab(0,0)` | `chat/` |
| `do-accounting` | `do_accounting` | daily `crontab(23,59)` | `control/` |
| `compute-node-balance` | `compute_node_balance` | 60 min | `control/` |

`cache_market`'s registered name differs from its fn name (`cache_market`) — search by
registered name. `users_cleansing` deletes robots +12h old, never traded, no rewards/TG/
webhook/nostr_forward (see Product intent — ephemeral robots). On-demand (no beat entry):
`follow_send_payment` (dispatched by `follow_invoices.py`), `send_devfund_donation`,
`send_community_donation`, `nostr_send_order_event`/`nostr_send_notification_event`
(both registered `name=""`), `nostr_send_forward_notification_event` (registered
`name="nostr_send_forward_notification_event"`), `send_notification`
(message-name router only).

`send_devfund_donation` computes the community split first: if both `DEVFUND_COMMUNITY`
(fraction 0–1, default `0`) and `DEVFUND_COMMUNITY_ADDRESS` (Lightning Address
`user@domain`) are set, `int(total_donation × DEVFUND_COMMUNITY)` sats are peeled off and
`send_community_donation.delay(...)` is dispatched in parallel; the remainder goes to the
devfund keysend as usual.  `send_community_donation` resolves the Lightning Address via
LNURL-pay (`api.utils.resolve_lightning_address`) and pays the resulting BOLT11 invoice
with `LNNode.pay_invoice`, recording an `LNPayment` with concept `COMDONAT` (6).  Any
failure in the community task (bad address, LNURL error, routing failure) is logged to the
order and the task returns `False` silently — it never affects the devfund payment.

## Notifications (`notifications.py`)
`send_notification` (`tasks.py`) is a pure message-name → `Notifications` method router.
Fan-out (in-app record, Telegram, Nostr DM, Nostr forward DM, `.onion` webhook) happens in
`Notifications.send_message`, called per event — except `welcome` (Telegram only; see
Traps for a dispatch bug). Message types: `welcome`, `order_published`,
`order_taken_confirmed`, `fiat_exchange_starts`, `new_chat_message`, `trade_successful`,
`dispute_opened`, `collaborative_cancelled`, `lightning_failed`, `order_expired_untaken`,
`public_order_cancelled`, `coordinator_cancelled`, `dispute_closed`. `new_chat_message`
throttles on `CHAT_NOTIFICATION_TIMEGAP` min (env, default 5) since the prior chatroom
message — except the first message, which always notifies. Webhooks restricted to `.onion` via `Robot.is_valid_onion_url` (`@staticmethod`, not a
model constraint). Nostr forward DMs require both a valid hex or npub pubkey and a `ws`/
`wss` `.onion` relay URL validated by `Robot.is_valid_onion_relay_url`; the serializer
normalises the pubkey to canonical 32-byte hex before storage.
Telegram descriptions embed `Notifications.order_url(order)` —
`http://{HOST_NAME}/order/{shortAlias}/{order.id}` where `shortAlias` comes from
`get_federation_short_alias()` (`api/utils.py`): `COORDINATOR_ALIAS` (normalized:
lowercased, spaces stripped) matched against each federation entry's key, `identifier`
and `longAlias` → entry `shortAlias`. Document loading mirrors `_load_federation_doc`
(`views.py`): `FEDERATION_JSON_PATH` if set, bundled `api/federation.json` as fallback,
raw-alias fallback if nothing resolves.
Never emit `COORDINATOR_ALIAS` raw in order URLs/tags — it can diverge from the
federation `shortAlias` (e.g. `templeofsats` vs `temple`) and the frontend cannot route it.

## Nostr (`nostr.py`)
Order events (kind 38383), NIP-69 tags: `d, name, k, f, s, amt, fa, pm, premium, source,
expiration, y, network, layer, bond, z` (+`g` only if lat/long set). `get_status_tag` is
binary: `"pending"` only if `status==PUB`, else `"success"`. No order-id tag on the order
event — `d` is `md5(COORDINATOR_ALIAS+order.id)` as UUID (DM event does carry `order_id`).
The DM `order_id` tag and the `source` tag use `get_federation_short_alias()` (see
Notifications above); `d` and `y` keep raw `COORDINATOR_ALIAS`.
Password orders (`order.password is not None`) skipped before construction (see Product
intent). DMs via `send_private_msg`; signs with `NOSTR_NSEC`; publishes to one self-hosted
strfry relay (`STRFRY_HOST`/`STRFRY_PORT`) over plain `ws://`.

## Admin actions (`admin.py`) — move real funds, bypass `Logics`
`OrderAdmin.actions`: `cancel_public_order`, `maker_wins`, `taker_wins`,
`return_everything`, `successful_trade`, `return_collected`, `compute_median_trade_time` —
all credit `Robot.earned_rewards` directly, bypassing every `Logics` guard except one: the
four classic dispute actions refuse (message, no change) while the node does not show the
trade escrow and both bonds `SETTLED` (`escrow_collection_problem` / `hold_invoice_state`,
`wait=True`). `return_collected` closes such a dispute once nothing is pending: it credits
back to its sender only what the node collected, records the rest as returned, and moves
the order to CCA (dispute payout intent: see
Product intent). Field-level breakdown in `api/models/AGENTS.md`'s **Admin actions**.
`TokenProxy` admin (`ETokenAdmin`) exposes robot DRF auth tokens in `list_display`.

## Cross-app boundaries
`robosats/middleware.py` runs before every view: validates base91 token header, on first
sight **auto-creates `User`+`Robot`**, nickname via `NickGenerator` (see
`api/nick_generator/AGENTS.md`). `api/` never creates a Robot directly. `chat/` owns
`/api/chat/` + `chatrooms_cleansing`. `control/` owns `BalanceLog` + `do_accounting`/
`compute_node_balance`.

## Supporting modules
`utils.py`: `get_exchange_rates` — median across `MARKET_PRICE_APIS` (env), skips
`bitpay.com`/`criptoya.com` under `USE_TOR`, excludes `ARS` from blockchain.info; also
`base91_to_hex`/`hex_to_base91`, `validate_pgp_keys`/`verify_signed_message`,
`get_minning_fee` (mempool.space → fallback `LNNode.estimate_fee`). `mempool.py`:
`get_minning_fee`'s fetch runs in a spawned child with a hard `MEMPOOL_TIMEOUT` (default
10s) deadline against `MEMPOOL_API_URL` (default `https://mempool.space`, `.onion` configurable) —
kept Django-free so the spawned child never imports the model registry.
`errors.py`:
decade→field — 1000s→`bad_request` (default, incl. unlisted 6000s/7000s), 2000s→
`bad_statement`, 3000s→`bad_invoice`, 4000s→`bad_address`, 5000s→`bad_summary`.
`oas_schemas.py` reads bond/duration settings at **import time** — needs app reload on change.

## Redis response caching (`views.py`)
Public reads cached in Redis (`CACHES` default → `REDIS_URL`): `BookView` key `book:{currency}:{type}`
TTL 10s (`BOOK_CACHE_TTL`, only HTTP 200 cached — 404 "no orders" is not), `InfoView` key `info`
TTL 30s (`INFO_CACHE_TTL`), `PriceView` key `price` TTL 30s (`PRICE_CACHE_TTL`). No manual
invalidation — short TTLs suffice; book staleness is invisible to clients because frontends
update the live book via Nostr kind 38383, not `/api/book/`. `BookView` parses `currency`/`type`
via `parse_int_param` (`api/utils.py`, shared with `chat/`) **before** the cache key is built —
non-integer input gets 400/1057 and never reaches Redis as a key. Query-param error codes:
1057 (book currency/type), 1058 (make: unknown currency id), 6004 (chat: order_id/offset);
order `order_id` parse failures reuse 1042.

## `/api/review/` — coordinator rating token
`ReviewView.post(request)`:
1. Validates `{ pubkey }` via `ReviewSerializer`.
2. Finds `last_order = Order.objects.filter(maker=user | taker=user).last()` (highest pk).
3. Requires `last_order.status ∈ {SUC, MLD, TLD}` — error 1052 otherwise.
4. Binds `robot.nostr_pubkey = pubkey` on first call (write-once); mismatch → error 1052.
5. Returns `{ pubkey, token: Nostr.sign_message(f"{pubkey}{last_order.id}") }`.
   `Nostr.sign_message` schnorr-signs with `NOSTR_NSEC`, returns hex signature string.

The frontend (`Successful.tsx`) uses `token` as the `sig` tag in a kind 31986 Nostr event.
`verifyCoordinatorToken` on the client reconstructs the message as
`UTF8("${event.pubkey}${orderId}")` and verifies the schnorr signature against the
coordinator's Nostr pubkey.

**Losing a trade (MLD/TLD) does not block review** — intentional. Coordinator
attestation proves the trade happened, not who won; a losing trader can still rate
the coordinator's service.

**`robot.nostr_pubkey` is write-once via this endpoint** — a robot that calls
`/api/review/` once cannot rotate its Nostr pubkey. The field is also set via
`PUT /api/robot/` but the ReviewView check only trusts the first value.

## Product intent (business rationale, not just mechanics)
Collaborative cancel post-escrow is **intentionally free, permanently** —
`oas_schemas.py`'s "future cost" text is stale/aspirational, not a roadmap item. Slashed-
bond split (`SLASHED_BOND_REWARD_SPLIT`, default 0.5) compensates the waiting robot for
wasted time; coordinator keeps the rest for dispute/operational overhead. Dispute winner is
made **whole** (own bond + escrow/payout); loser only forfeits funds — `num_disputes` is the
only intended reputation signal, no separate penalty field is expected. Password-protected
orders are private, direct P2P trades shared out-of-band (link+password) — never meant to
reach the book/federation. On-chain swap payout is a **per-coordinator opt-in** feature
(`DISABLE_ONCHAIN` default on); its fee curve deliberately **rises as on-chain liquidity
drops**, protecting the node wallet from drain. Robot identities are **deliberately
ephemeral/disposable** (one robot per trade, privacy-by-design) — `users_cleansing` reaping
abandoned empties is intended, not a bug. `PENALTY_TIMEOUT` (`kick_taker`) exists to protect
order-book/LN-node availability against takers locking orders without committing a bond —
anti-DDoS, not a reputation flag. Auto-opening a dispute on CHA/FSE timeout (instead of
auto-cancel) is a deliberate pro-safety default favoring human/coordinator review over
automatic resolution once funds sit in escrow.

**Dispute custody model** — opening a dispute is an immediate, irrevocable custody
transfer: the trade escrow **and both bonds** are settled to the coordinator at dispute
open (not at resolution). This happens at `open_dispute()` regardless of who triggered
it (user action or CHA/FSE timeout). Rationale: disputes can take an unbounded amount of
time, and unresolved HTLCs risk channel force-closures. Post-dispute, all user funds are a
**pure coordinator IOU** — the winner is paid out only via `earned_rewards` →
`withdraw_rewards` (winner submits a new invoice for escrow + bond value). The payout path
is deliberately flat (no on-chain fallback, no alternative route for dispute winners): this
prevents coordinator fund-drain exploits via forced routing failures. When routing fails
on a large dispute payout, the user must contact the coordinator directly — the coordinator
has full robot history and resolves it manually.

**Dispute resolution has no time limit.** The 1-day `DIS` status expiry is an activity
guard on the dispute itself, not an SLA for coordinator resolution. Federation trust rests
on careful, unhurried dispute adjudication — disputes are never auto-rushed or auto-resolved
against a user's favour once the coordinator has taken custody.

**No automatic dispute resolution.** Chat now runs over Nostr; the coordinator's
`chat.models.Message` table is no longer a reliable record of who participated. Deciding
a winner based on coordinator-side message counts would punish a robot that wrote in chat
via Nostr but whose message was not stored locally. `automatic_dispute_resolution` has
been removed. Every dispute opened by a CHA/FSE timeout follows the same full custody
path as a user-triggered dispute: escrow and both bonds are settled to the coordinator,
the order moves to `DIS`, and the coordinator resolves it manually via the admin.

## Traps
Both nostr Celery tasks registered with empty `name=""`. `send_telegram_message` retries
unbounded (`while True`/`except: pass`). `send_notification` routes
`"taker_expired_b4bond"` to a non-existent method → `AttributeError` if triggered.
`send_notification(message="welcome")` passes an `Order` but `Notifications.welcome`
expects a `User` — likely dead/broken path. `dispute_statement` enforces **100–50,000
chars** (errors 2001/2000) — narrower than `oas_schemas.py`'s "100–5000" and the
serializer's `max_length=500_000`; `logics.py` is authoritative. `update_invoice`'s error
3001 text claims "3 failed attempts" but code only checks `payout.status == EXPIRE`.
`OnchainPayment.Status.CONFI` defined but never assigned (see on-chain swap gap below). `successful_trade` **overwrites**
(not adds to) `earned_rewards` and also calls `Logics.pay_buyer` — unlike the other
credit-only admin actions. Several `Logics` methods are plain functions with no `self`/
`cls` (`is_buyer`, `is_seller`, `calc_sats`, `settle_bond`, `dispute_statement`) — adding
one breaks call sites. `chat/urls.py` is dead — `/api/chat/` mounts from `api/urls.py`.
`Order.log()` gated by `DISABLE_ORDER_LOGS` — code default `True` vs `.env-sample`'s
`False` disagree. `ReviewView` returns error 1052 for two distinct failure modes (no
completed order AND pubkey mismatch) — clients cannot distinguish them. `Nostr.sign_message`
signs the raw UTF-8 bytes `f"{pubkey}{last_order.id}"` (not a 32-byte hash); the frontend's
`verifyCoordinatorToken` must use the same raw bytes — any hash/encode change to one side
silently breaks verification on the other. `Order.objects.filter(...).last()` in
`ReviewView` uses the **highest pk** (default ordering), not the most recently active order;
a robot whose latest-by-pk order is not `SUC/MLD/TLD` will be blocked even if an earlier
order was successful. `PriceView` returns an **object** keyed by currency code, but its
generated OpenAPI schema (`serializer_class`) declares `type: array` — so `assertResponse`/
schema validation on `/api/price/` always fails; don't add it back to tests.
`rate_platform` (`Logics.rate_platform`) blindly overwrites `Robot.platform_rating` on every
call — there is **no one-rating-per-order guard**. `Order` carries two dead boolean fields
`maker_platform_rated`/`taker_platform_rated` that were designed to enforce this constraint
but are **never read or written anywhere in the codebase** (only defined in the model and
migrations). In practice the blast radius is small because robots are ephemeral (one per
trade), but a robot can re-rate arbitrarily and the latest write wins.

## Constraints
Never settle `trade_escrow` before `order.is_fiat_sent` is confirmed by the buyer. Never
call node gRPC directly — always go through `LNNode` (`api/lightning/`). Don't assume `TAK`
is ever a DB row. Admin dispute actions bypass `Logics` and move real funds — review as
carefully as `Logics` itself. Never add an `Order.Status` member without a `t_to_expire`
entry. Don't add a cost to collaborative cancel, or a loser-penalty field to disputes beyond
`num_disputes`, without confirming the product intent above first.

**Do not** re-credit rewards — a user able to force repeated
exceptions could restore rewards they already received (exploit).

## Rules

- Always update or create tests covering any change in the same branch (see root `AGENTS.md` Testing section for the full policy and coverage-floor ratchet rule).

### Testing — which suite to use

| Change type | Suite | Location |
|---|---|---|
| `Logics` math, fees, bond/payout calculation | Unit (mocked) | `api/tests/` |
| `utils.py` helpers, serializer validation, task logic, notifications, Nostr event construction | Unit (mocked) | `api/tests/` |
| Endpoint behaviour, HTTP status codes, response schema | Integration | `/tests/` |
| Order state-machine transitions, escrow/bond payment flows | Integration | `/tests/` |

- Unit tests use `unittest.mock`; patch at the definition site — see `api/tests/AGENTS.md` for the canonical patch-target mapping.
- Integration tests must call `assertResponse` (schema validation via drf-spectacular) on every new endpoint assertion.
- Run `coverage run manage.py test && coverage report` locally before opening a PR to confirm no regression; see root `AGENTS.md` Testing section.
