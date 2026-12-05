# /frontend/src/models — TypeScript Domain Models

## Purpose

TypeScript classes and types representing the core domain: `Order`, `Robot`, `Slot`, `Garage`, `Federation`, `Coordinator`, `Settings`, `LightningInvoice`, and supporting enums/types. Models are plain data containers — no React, no HTTP calls.

## Model Map

| File                        | Key exports                                            | Notes                                                                                                |
| --------------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------------------------------------- |
| `Order.model.ts`            | `Order`, `Order.Status` (19 values 0–18), `Order.Type` | Mirrors backend `Order.Status` exactly                                                               |
| `Robot.model.ts`            | `Robot`                                                | Robot identity + active order ref; `activeOrderId` links to `slot.activeOrder`                       |
| `Slot.model.ts`             | `Slot`                                                 | One Slot per token — holds `Robot` + optional `activeOrder: Order`; `isReusable()` reusability check |
| `Garage.model.ts`           | `Garage`, `GarageMode`                                 | Map of token→`Slot`; mode controller; account lifecycle management in garageKey mode                 |
| `GarageKey.model.ts`        | `GarageKey`                                            | Master key: derives robot tokens + Nostr identity; persists encoded key + current account index      |
| `Federation.model.ts`       | `Federation`                                           | Map of shortAlias→`Coordinator`; built from `federation.json` + live API data                        |
| `Coordinator.model.ts`      | `Coordinator`                                          | Per-coordinator info: `alias`, `mainnet`/`testnet` endpoints, `info`, `limits`, `book`, `badges`     |
| `Settings.model.ts`         | `Settings`, `Language`, `Exchange`                     | User preferences; `Language` union has a known bug (see Traps)                                       |
| `Maker.model.ts`            | `Maker`                                                | Order creation form state; validates against `currencies.json`                                       |
| `LightningInvoice.model.ts` | `LightningInvoice`                                     | Parsed invoice fields                                                                                |

## Garage Modes & Account Lifecycle

`Garage.mode: GarageMode` (`'legacy'` | `'garageKey'`, default `'legacy'`) controls which identity system is active. Both modes persist independently — changing mode clears all slots and the garage key.

### garageKey mode

`GarageKey` holds a 32-byte random master secret encoded as bech32 `robo1...` string. Derivation chain:

```
sha512(plainKey) → BIP32 master seed
  → m/44'/88'/{accountIndex}'/0 → derivedPrivKey
  → base62(derivedPrivKey)[0..36] = robot base token  (slot.token, PGP passphrase, never transmitted)

sha256(sha512(plainKey)) → GarageKey.nostrSecKey (Nostr identity for account recovery)
```

**Per-coordinator bearer: NOT implemented.** Earlier revisions of this doc described a
`deriveCoordinatorToken` (sha256 of `"robosats-coordinator-token:" + shortAlias + "|" +
baseToken`) that would give each coordinator its own bearer credential. That function was
**never shipped** — no such export exists in `utils/garageKey.ts` and every slot sends the
same `tokenSHA256 = base91(sha256(token))` to all coordinators. The bearer credential must
therefore be treated as replayable across coordinators; the write-side mitigation is
**PGP-signed actions** (`utils/actionSignature.ts` + `api/utils.py:
validate_action_signature`): every state-changing request additionally carries a cleartext
PGP signature the coordinator verifies against the robot's public key, so a stolen bearer
allows reads but cannot mutate trades. Per-coordinator bearers remain the long-term read
side of that fix but are unbuilt.

`currentAccountIndex` (0–2147483647) selects which robot is active; persisted in `systemClient` under `garage_key`.

**`Slot.legacy: boolean`** (persisted in `StoredSlot.legacy`):

- `true` (default, all legacy slots + any JSON without the field) → shared bearer.
- `false` → per-coordinator bearer. Always `false` for slots created by `createRobotFromGarageKey`.

**Key lifecycle methods on `Garage`:**

| Method                                                          | Purpose                                                                                                                                                    |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `createRobotFromGarageKey(federation, index?, autoFindUnused?)` | Derives token at index, creates/fetches slot (`legacy=false`), sets as current; stamps `slot.accountIndex`                                                 |
| `createRobot(federation, token, skipSelect?, legacy?)`          | Generic slot creation; defaults to `legacy=true`; pass `false` for garage-key slots                                                                        |
| `ensureReusableSlot(federation, options)`                       | Auto-advances to next reusable account; suppressed when `manualNavigationActive=true`; fetches robot when slot is still loading before judging reusability |
| `nextAccount(federation, source)` / `previousAccount`           | Manual index navigation; sets `manualNavigationActive=true` on `source='manual'`                                                                           |
| `makeOrderWithRecovery(federation, attributes)`                 | Creates order + publishes Nostr account-recovery event (kind 30078, NIP-59 gift-wrapped)                                                                   |
| `publishAccountRecovery(federation, index?)`                    | Publishes recovery event without creating an order                                                                                                         |
| `findNextUnusedAccount(federation, startIndex)`                 | Scans up to 100 slots for first reusable; fetches robot from coordinator when slot is still loading before judging; fetches last-order status when unknown |
| `inferAccountIndex(token)`                                      | Synchronously scans derivation 0…currentAccountIndex to find which account number a token belongs to; used by `setCurrentSlot`                             |
| `loadGarageKey()` / `setGarageKey()` / `deleteGarageKey()`      | GarageKey persistence lifecycle                                                                                                                            |

**`Slot.accountIndex`** (`number | null`, default `null`) — the GarageKey account number this slot was derived from. Set by `createRobotFromGarageKey` and restored from local storage. `null` means the slot predates this field or was created outside garageKey mode; in that case `setCurrentSlot` infers the index via `inferAccountIndex` and stamps it.

**`Garage.setCurrentSlot` / `Garage.deleteSlot` account-sync invariant** — whenever the active slot changes, `garageKey.currentAccountIndex` is updated to match the incoming slot's `accountIndex`. If the slot doesn't have a stored `accountIndex`, `inferAccountIndex` is called to derive it from the GarageKey (scanning 0…currentAccountIndex). This keeps the two in sync so that `handleChangeRobotAndCreate` / `handleChangeRobotAndTake` always start the unused-account search from the right position (currentAccountIndex + 1). Without this sync, notifications or Profile-dialog slot changes left the account index pointing to a different robot than the displayed one, causing the new order to skip a robot.

**`Slot.isReusable()`** returns `true` when: no active order AND (no last order OR last order status ∈ `{4, 5}` = UCA/EXP). `lastOrderStatusKnown` gates this — slots with an unknown last-order status are conservatively **not** reusable until `ensureLastOrderStatus()` fetches the real status. A slot that has never been fetched (`loading=true`) also returns `false`; both `ensureReusableSlot` and `findNextUnusedAccount` call `fetchRobot` first when they encounter a loading slot.

**Account recovery flow** (Nostr):

1. On order creation: `saveAccountRecovery(garageKey.nostrSecKey, accountIndex, roboPool)` publishes a gift-wrapped (NIP-59) kind-30078 event to relays (`d` tag `robosats-garage-account`, `account` tag = index).
2. On key recovery: `GarageKey.recoverAccount(roboPool)` calls `roboPool.subscribeAccountRecovery` for both the current and legacy Nostr sec-key derivations; picks the event with the highest `created_at` / index.

### legacy mode

Old ephemeral-token flow. **Read-only for ongoing trades** — `/offers` and `/create` redirect to `/garage`; Make/Take buttons and nav tabs are disabled. `RobotPage` is the UI surface (not `GaragePage`). Tokens are not persisted as master secrets.

Legacy keys are only for recovering robots from trades created prior the migration. Legacy robots can't take or create orders anymore.

## `Order.Status` — 19 values (mirrors backend)

`WFB(0) PUB(1) PAU(2) TAK(3) UCA(4) EXP(5) WF2(6) WFE(7) WFI(8) CHA(9) FSE(10) DIS(11) CCA(12) PAY(13) SUC(14) FAI(15) WFR(16) MLD(17) TLD(18)` — must stay in sync with `api/models/order.py`. See `api/models/AGENTS.md` for the full state machine.

## Signed actions — PGP is the write credential

Every state-changing request carries a cleartext PGP signature (made with the robot's
private key, unlocked by the token) in the request body's `signature` field, alongside the
replayable bearer (`tokenSHA256` header — read credential only). Content builders and the
`signAction` wrapper live in `utils/actionSignature.ts`:

| Call site                                          | Signed content                     |
| -------------------------------------------------- | ---------------------------------- |
| `Order.submitAction` (all order actions centrally) | `{action}:{orderId}:{shortAlias}`  |
| `Order.make`                                       | `make:{shortAlias}:{unix_ts}`      |
| `Robot.fetchStealth`                               | `stealth:{shortAlias}:{unix_ts}`   |
| `Robot.fetchWebhook`                               | `robot:{shortAlias}:{unix_ts}`     |
| `Robot.loadReviewToken`                            | `review:{nostrPubKey}` (no window) |
| `Dispute.tsx` (statement payload, invoice pattern) | the statement text itself          |

The timestamped contents also carry the target coordinator's `shortAlias` — the
coordinator rebuilds the expected alias server-side (`get_federation_short_alias()`) and
rejects a signature made for another coordinator with error 1061, so a captured signature
cannot be replayed across the federation. Timestamped contents must also stay within
±300 s of coordinator time (`ACTION_SIGNATURE_WINDOW`, mirrored by `api/utils.py`); the
coordinator rejects anything else with error 1048. If the robot has no key material,
`signAction` returns `undefined` and the coordinator rejects the request — fail-safe by
design.

## `Settings.model.ts` — fields + defaults

| Field                  | Default                                   | Notes                                              |
| ---------------------- | ----------------------------------------- | -------------------------------------------------- |
| `frontend`             | `'basic'`                                 | Drives `isPro` in `App.tsx`                        |
| `client`               | `'web'`                                   | Set by `window.RobosatsSettings` prefix            |
| `connection`           | `'nostr'`                                 | Primary book discovery transport                   |
| `network`              | `'mainnet'`                               | `'testnet'` is a first-class surface, not dev-only |
| `language`             | `'en'`                                    | Must be a valid `Language` type (see Traps)        |
| `fontSize`             | `14`                                      | Basic UI font size                                 |
| `lightQRs`             | `false`                                   | QR code colour scheme                              |
| `freezeViewports`      | `false`                                   | Mobile viewport lock                               |
| `unsafeClient`         | `false`                                   | Enables clearnet web (discouraged)                 |
| `selfhostedClient`     | `false`                                   | Enables custom coordinator                         |
| `useProxy`             | `false` (mobile: `true` unless `'false'`) | LN proxy routing                                   |
| `androidNotifications` | `false` (mobile: `true`)                  | Nostr DM push notifications                        |

All prefs loaded **asynchronously** from `systemClient.getItem()` in the constructor.

## `Federation.model.ts` / `Coordinator.model.ts`

- `Federation` is built from `federation.json` at module load + enriched with live coordinator `/api/info` + `/api/limits` data.
- `federation.json` is maintainer-owned; a webpack rebuild is required to add/remove coordinators.
- Coordinator order is randomised at runtime — `fav.coordinator: 'robosats'` in the seed is a legacy default, not a preference.

**Live DevFund weight (`loadDevFund`)** — `Coordinator.Info` carries an optional `devfund`
(percentage, from `GET /api/info/`). `Federation.loadDevFund()` (called by
`FederationContext` on mount) reads each coordinator via `services/DevFundProfile.ts`,
which reuses `Coordinator.loadInfo()` (no duplicate `/api/info/` requests),
overwrites `badges.donatesToDevFund` with the live value for reachable coordinators, then
re-runs `federationLottery` and reorders `this.coordinators` (the lottery order drives the
default MakerForm host and the book sort). Sets `devFundLoaded = true` and fires the
`onFederationUpdate` hook so the UI re-renders; `MakerForm` watches
`federation.devFundLoaded` to derive the default host (selected coordinator) once live data
arrives, and `SelectCoordinator` stays disabled until `devFundLoaded` is true so the default
is never clobbered by a later shuffle.

**`Coordinator.loadInfo()` returns a shared in-flight `Promise`** — the first call issues
the `GET /api/info/` request; concurrent callers awaiting the same coordinator reuse that
request (guarded by a private `_infoPromise`) instead of firing a duplicate. The promise
always resolves (failures are logged, `info` stays `undefined`); refresh semantics are
unchanged — once settled, a later call issues a fresh request.

**Coordinator ratings**

`public ratings: Record<string, Record<string, number>>` — outer key: coordinator
`nostrHexPubkey`; inner key: voter robot pubkey; value: normalised rating (0–1).
Seeded to empty maps by `coordinatorsRatingInit()` (called on init and on `addCoordinator`).

`loadRatings(verify: boolean = false)`:

- Subscribes to Nostr kind 31986 events via `RoboPool.subscribeRatings` with a
  6-month rolling window (`since: now - 6×30×24×60×60`).
- `onevent` callback: extracts coordinator pubkey (`p` tag) and rating (`rating` tag);
  if `verify=true`, calls `verifyCoordinatorToken(event)` (schnorr-verify); if
  `verify=false`, trusts the event without checking. Stores one vote per voter pubkey
  (last event wins if a voter re-rates).
- `oneose`: closes the subscription, triggers UI update.
- Guards against duplicate subscriptions: if `ratingsLoaded` is true and `verify=false`,
  returns early (ratings already loaded; re-fetch only when verifying).

**Average rating** is computed on-the-fly (not cached) in `FederationTable` and
`Dialogs/Coordinator.tsx`: `sum(values) / count` of `ratings[pubkey]` entries, displayed
as `avg × 5` stars + `(count)`.

## `Garage.model.ts` / `Slot.model.ts`

- `Garage` stores all robot slots across sessions (persisted via `systemClient`).
- Each `Slot` holds exactly one `Robot` and its `activeOrder` (if any).
- `updateSlotFromOrder(order)` only calls `onSlotUpdate()` when the status (or `bad_request`) differs from the slot's `activeOrder`. When `order` **is** the `activeOrder` and was already updated in place (`Order.submitAction`/`fecth` call `this.update(data)`), it sees no change. `fetchActiveOrder` and `submitOrderAction` therefore read the status before the request and call `onSlotUpdate()` themselves when it changed. Components submit order actions through `slot.submitOrderAction(...)`, never `order.submitAction(...)` + `updateSlotFromOrder`, or the trade box keeps showing the previous step (e.g. the "Confirm fiat sent" button after the order moved to status 10).
- `getSlot()` returns the **currently selected** slot (one active at a time in the UI, but multiple can exist).
- The garage does not enforce single-active-order — the coordinator does.
- `Slot.ensureRobot(federation, shortAlias)` returns the per-coordinator `Robot`, creating it from the slot's default robot when missing. It is the only robot resolver that honours a target coordinator; `syncCoordinator` delegates to it.

## Product Intent

- `Order.Status` must mirror backend exactly — the TradeBox renders user-facing prompts from these numeric values; mismatches cause wrong UI state.
- `Settings.network = 'testnet'` is intentionally supported for trading real testnet Lightning — not a dev/debug mode.
- `Settings.useProxy` defaults on for mobile: Lightning invoice proxies protect the buyer's privacy (invoice reveals IP to the sender) — particularly important on mobile.
- `Maker.model.ts` rules (premium bounds, range amounts, duration) encode product policy — don't relax them without coordinator alignment.
- **GarageKey derivation is a wire-format invariant** — the path `m/44'/88'/{index}'/0`, sha512 seed, and base62 encoding are all fixed. Any change silently invalidates all existing users' saved garage keys.
- **Account recovery Nostr kind (30078)** and d-tag (`robosats-garage-account`) are also wire-format — changing them breaks recovery for keys that published events under the old format. The legacy sec-key derivation path (`sha256(sha512(UTF8(hexKey)))`) must be kept for reading old recovery events even if the primary derivation is updated.

## Traps

- `Settings.model.ts`'s `Language` union **duplicates `'pl'` and omits `'ja'`** — `ja` locale ships and is fetchable at runtime but is not a valid TypeScript `Language` type. Passing `'ja'` to any typed `Language` field causes a compile error.
- `Order.Status` has 19 values (0–18); `TAK(3)` is **never persisted** by the backend — it's a view-layer projection. See `api/AGENTS.md`.
- **`Order.update()` merges with `Object.assign`, so a key missing from a payload keeps its old value.** In status `FAI` (15) the coordinator sends `invoice_expired` only when it is `true` and `failure_reason` only when it is set. A full order payload (one that has `status`) therefore resets both to their defaults (`payoutFailureDefaults`) before merging. Without this, once a new invoice was submitted after an expired one and its first attempt failed, the old `invoice_expired: true` kept the invoice form on screen during the retries, and submitting it was rejected by the coordinator (error 3001, "You can only submit an invoice after expiration or 3 failed attempts"). Payloads without `status` (action errors such as `bad_invoice`) leave both untouched.
- `Coordinator` fields are populated asynchronously after startup — components must handle the partial state (e.g., `limits` may be undefined until the first fetch).
- `Garage` persistence relies on `systemClient` which is platform-specific (`SystemAndroidClient` uses Android Keystore; `SystemWebClient` uses `localStorage`). Never assume a specific storage implementation.
- **`updateUrl`/`getRelayUrl` must never materialize `'null'`** — federation entries may have a null address for the current network/origin (e.g. `testnet.onion` is null for bazaar/alice/freeport/ammanaya). `String(null)` produced the url `'null'` and the relative relay `'null/relay/'`, which `ReconnectingWebSocket` resolved against the current page (`ws://<host>/<page>/null/relay/` → connection refused) while everything else kept working. `updateUrl` now stores `''` when no address exists (which also activates the `url === ''` guards in `loadBook`/`loadInfo`/`loadLimits`) and `getRelayUrl` returns `''`; `RoboPool.updateRelays` filters empty relays and caps the pool at `Math.min(3, available)` (the old loop also hung forever when fewer than 3 unique relays existed).
- **Every consumer of `coordinator.url` must treat `''` as unreachable** — `''` is a relative URL that the browser resolves against the CURRENT host (the wrong coordinator!). Without the guard, `Robot.fetch('')` pulled `/api/robot/` from the host and every robot in the slot displayed the same order id, and `Order.submitAction` posted actions to the wrong coordinator. Guards live in `Robot.model` (5 methods — `fetch` also clears stale order ids persisted by the old bug) and `Order.model` (3 methods). Do not remove them.
- **Sign with the robot of the coordinator the request targets.** `Slot.getRobot()` without an alias resolves by active order, then last order, then the first robot in the map (insertion follows the federation lottery order, randomised per session). Per-coordinator robots legitimately hold divergent PGP keys: a robot created on an older client keeps the first-registered key on that coordinator only, while the slot regenerates fresh key material on a cold load (`genKey` is random — the token is only the passphrase). Signing a request to one coordinator with another coordinator's robot key fails verification with error 1048. `Order.make`/`submitAction`/`fecth` must resolve via `slot.ensureRobot(federation, this.shortAlias)`; do not regress them to the aliased-less `getRobot()`.
- **Empty-url guards must RESOLVE their loading flags** — `Robot.loading`, `Coordinator.loadingInfo/loadingLimits/loadingBook` default to `true` and a guard that returns early without setting them `false` spins the UI forever ("Looking for orders!" in RobotProfile, the "Up" spinner in FederationTable). Unreachable coordinators must fall through to the existing offline visuals: `LinkOff` in the FederationTable "Up" column (`!params.row.url` is checked first) and "No existing orders found" in the robot profile. Do not render a spinner for a coordinator that has no address on this network/origin.

## Constraints

- Keep `Order.Status` values in sync with `api/models/order.py` — never add a status without a corresponding backend entry.
- Do not add logic to `Garage`/`Slot` that prevents creating a second active order — that is coordinator-enforced.
- Do not remove `Language` without also fixing the `'pl'` duplication and adding `'ja'` — the current union is a known bug, not intentional design.
- Never change the `GarageKey` BIP32 derivation path, seed construction, or base62 encoding without a formal migration plan — it is a wire-format invariant.
- Never remove `getLegacyNostrSecKeyFromGarageKey` from `utils/garageKey.ts` — it is required to read account-recovery events published before the raw-byte derivation fix.
- `Slot.isReusable()` must remain the canonical guard for account reuse — do not duplicate this logic in components; always call `slot.isReusable()`.
- `manualNavigationActive` prevents `ensureReusableSlot` from overriding a user's explicit account navigation. Always call `garage.resetManualNavigation()` after a trade completes (statuses 14, 17, 18).
