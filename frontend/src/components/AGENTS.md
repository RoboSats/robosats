# /frontend/src/components — Shared UI Components

## Purpose

Reusable React components used across BasicMain and ProMain. Major components:
`TradeBox` (trade state machine UI), `MakerForm` (order creation), `BookTable` (order
book), `EncryptedChat` (three transport implementations), `RobotAvatar`, `RobotInfo`,
`FederationTable`, `OrderDetails`, and supporting dialogs/widgets.

## Component Map

| Directory / File    | Role                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TradeBox/`         | Central trade UI — maps all 19 `Order.Status` values to user-facing prompts and actions                                                                                                                                                                                                                                                                                                                                                                                             |
| `MakerForm/`        | Order creation form — amount, currency, premium, payment method, duration, bond size; disabled in legacy mode via `useLegacyMode`; calls `garage.makeOrderWithRecovery` (not `slot.makeOrder` directly)                                                                                                                                                                                                                                                                             |
| `BookTable/`        | Filterable, sortable order book table. Footer hosts `RelayStatusChip` (nostr mode only)                                                                                                                                                                                                                                                                                                                                                                                             |
| `RelayStatusChip/`  | Shared Nostr relay health chip: green = all connected, amber = partial or startup ("Connecting to Nostr relays"), blinking red = zero connected after the pool had connected at least once (`roboPool.hasEverConnected()`), gated on `prefers-reduced-motion`. Self-contained — consumes App/Federation contexts (self-updates even inside memoized slots), renders `null` when `settings.connection !== 'nostr'` or the pool is empty. Used by `BookTable` footer and `ChatHeader` |
| `OrderDetails/`     | Order summary card + `TakeButton`                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `EncryptedChat/`    | Chat UI — two transport implementations: `EncryptedNostrChat` (NIP-17 gift-wrapped DMs, default for garageKey robots) and `EncryptedApiChat` (REST polling, used for legacy robots and when `settings.connection === 'api'`)                                                                                                                                                                                                                                                        |
| `RobotAvatar/`      | Deterministic robot avatar; `placeholder.json` swapped for `placeholder_highres.json` on Android                                                                                                                                                                                                                                                                                                                                                                                    |
| `RobotInfo/`        | Active order summary shown in robot profile; "One active order #{{orderID}}"                                                                                                                                                                                                                                                                                                                                                                                                        |
| `FederationTable/`  | Coordinator list table with ratings column, "Verify ratings" button                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `Dialogs/`          | Global confirmation dialogs — `Recovery` (mode-aware: garage key or robot token), `DeleteGarageKeyConfirmation`, `StoreToken`, `Profile`                                                                                                                                                                                                                                                                                                                                            |
| `HostAlert/`        | Clearnet-use warning suite — `index.tsx`, `SelfhostedAlert.tsx`, `UnsafeAlert.tsx`                                                                                                                                                                                                                                                                                                                                                                                                  |
| `SettingsForm/`     | Settings form shared between BasicMain `SettingsPage` and ProMain `Settings` widget                                                                                                                                                                                                                                                                                                                                                                                                 |
| `Charts/`           | Chart components (used by ProMain `Depth` widget)                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `DataGrid/`         | Data grid wrapper                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `Map/`              | Leaflet map component for F2F order geolocation picker                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `PaymentMethods/`   | Payment method icons and display helpers                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `Icons/`            | Custom SVG icon components                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `ErrorBoundary.tsx` | React error boundary for uncaught render errors                                                                                                                                                                                                                                                                                                                                                                                                                                     |

There are **no `TorIndicator/` or `TradeSteps/` directories** — these do not exist.
`NavBar` lives in `src/basic/NavBar/`, not in `components/`.

## TradeBox

The main trade UI component. Consumes `Order.Status` (0–18) and renders the appropriate
prompt, action buttons, timers, and sub-components (chat, invoice input, fiat-sent
confirmation, dispute button, etc.). The 19 backend statuses are deliberately collapsed
into ~8 user-visible states — extra granularity is for coordinator/Lightning operations,
not user decisions. All trade actions dispatch to `POST /api/order/` via `apiClient`.

**Coordinator rating (`TradeBox/Prompts/Successful.tsx`):**
After a successful trade (`SUC`), `Successful.tsx` shows a 5-star coordinator rating
widget. This widget is `disabled={settings.connection !== 'nostr'}` — ratings can only
be published in Nostr mode. Flow:

1. Calls `slot.getRobot(order.shortAlias)?.loadReviewToken(federation, setCoordinatorToken)`
   → `POST /api/review/` to get a coordinator-signed token.
2. On rating change (`useEffect` on `[hostRating]`): publishes a Nostr kind 31986 event
   with tags `sig=token, d={shortAlias}:{orderId}, p=coordinatorPubKey, rating=hostRating/5`.
3. Aborts if the token is missing (`'Missing coordinator token'`) or rating out of range
   (`'Rating not valid'`).

Platform rating (separate from coordinator rating): `rateUserPlatform` in
`TradeBox/index.tsx` → `POST /api/order/ { action: 'rate_platform', rating }`.

**Failed payout (`TradeBox/Prompts/RoutingFailed.tsx`, status `FAI` 15, buyer only):**
While the coordinator is still retrying (`invoice_expired` false) the prompt shows the
failure reason, "Payment attempt N of 3 failed" from `order.retries` and a countdown to
`next_retry_time` (with hours, since a payout held by `payout_problem` is re-checked an hour
later). The invoice form is rendered only once `invoice_expired` is true; above it, a
"What you can do" list picked by `getRoutingFailureKind`, a "Copy error details" button
(`routingFailureReport` → `systemClient.copyToClipboard`) and a "Contact coordinator"
button that opens `CoordinatorDialog` via `setOpen({ ...open, coordinator: shortAlias })`.
Helpers live in `utils/routingFailure.ts`; the stale-form fix is in `Order.update()` (see
`models/AGENTS.md`).

**Dispute statement (`TradeBox/Prompts/Dispute.tsx`):** the statement is clearsign-signed
with the robot of the order's coordinator (`slot.ensureRobot(federation, shortAlias)`) —
signing with any other coordinator's robot key fails verification with error 1048.
Own-message detection during chat-log decryption uses `order.ur_nick` (the same nick the
chat implementations use), not `slot.nickname`. The chat export is fetched once from
`/api/chat/` when "Attach chat logs" is checked — messages are always sent to both the
coordinator REST chat and Nostr, so REST holds the full history; `settings.connection`
only selects the download view. With the checkbox on, Submit is enabled only when logs
are actually loaded: on load failure the button stays blocked, with a message telling the
user to uncheck the box to submit without the attachment. After a submit resolves
(success or `bad_statement`), the button's spinner must release — success is signalled by
`order.statement_submitted` (per-request-user field), failure by a non-empty
`dispute.badStatement`. The payload is built by
`utils/disputeStatement.ts`, which trims the oldest messages first to the coordinator's
50,000-char budget — the user is shown counts, never asked to edit the log by hand. Two
size failures are distinguished at submit: a statement whose own text exceeds the budget
asks the user to shorten the statement (the only legitimate edit request — the log is
never hand-edited); when logs are attached but zero messages fit, submit is blocked with
the same uncheck-the-box message as a failed load.

## MakerForm

Order creation form. Key product rules enforced client-side (mirrors coordinator validation):

- Premium bounds from coordinator `/api/limits`
- Range order min/max amount validation
- F2F orders require `latitude`/`longitude` — `<Map/>` picker shown
- Duration defaults encode product policy
- Coordinator selector (`SelectCoordinator`) disabled until live DevFund lottery completes (`federation.devFundLoaded`), and default coordinator is automatically assigned when loaded
- `hasRobot={Boolean(garage.getSlot()?.hashId)}` gate — if no robot, `Confirmation.tsx`
  prompts to generate one (no order creation attempted). No separate one-active-order gate.

## TakeButton (`OrderDetails/TakeButton.tsx`)

- `hasRobot={Boolean(garage.getSlot()?.hashId)}` — if no robot, `NoRobotDialog` shown.
- Penalty cooldown: when `Robot.penalty_expiration` is active, button `disabled={true}`
  with tooltip `'Wait until you can take an order'`.
- **No client-side check for an existing active order** — the coordinator rejects a second
  order; the frontend surfaces this post-attempt.

## EncryptedChat — Two Implementations

All in `TradeBox/EncryptedChat/`:

| Component            | Transport                   | When used                                                                           |
| -------------------- | --------------------------- | ----------------------------------------------------------------------------------- |
| `EncryptedNostrChat` | Nostr relay NIP-17 DMs      | garageKey robot + both peers have Nostr pubkeys + `settings.connection === 'nostr'` |
| `EncryptedApiChat`   | REST polling (`/api/chat/`) | Legacy robots, missing Nostr pubkeys, or `settings.connection === 'api'`            |

`EncryptedChat/index.tsx` owns the routing decision — child components never switch transport themselves. The WebSocket chat (`EncryptedSocketChat`) has been removed from the frontend; the Django Channels backend (`/chat`) is kept for `EncryptedApiChat`.

Also in `TradeBox/EncryptedChat/`:

- `ChatHeader/` — shared header bar for both implementations ("You"/"Peer" status papers + `RelayStatusChip`, which self-hides in API mode)
- `MessageCard/` — message bubble component
- `ImageLightbox.tsx` — full-screen image overlay for chat image messages
- `PrivacyWarningDialog.tsx` — shown before first message, warns about metadata

Text messages are PGP-encrypted client-side before sending; the server stores ciphertext only.
See `src/pgp/AGENTS.md` for encryption details. **Image attachments are also E2E-encrypted**:
EXIF-stripped → XChaCha20-Poly1305 encrypted → ciphertext-only upload to Blossom
(`/blossom/upload`); the decryption key + nonce travel inside the PGP-encrypted message.
See `src/utils/AGENTS.md §Blossom` and `chat/AGENTS.md §Image attachments` for the full flow.

## FederationTable

Shows the list of active coordinators with a ratings column (`field: 'rating'`, avg ×5
stars + `(count)`). Includes a **"Verify ratings"** button that triggers
`federation.loadRatings(true)` — re-subscribes to Nostr kind 31986 events and
schnorr-verifies every signature, filtering out invalid ones. Warning text:
_"Verifying all ratings might take some time; this window may freeze for a few seconds
while the cryptographic certification is in progress."_

**Ratings trust model**: kind 31986 is a **Nostr replaceable event** keyed by
`pubkey` (the rating robot's secp256k1 pubkey, derived deterministically from its token)

- `d` tag = `"{shortAlias}:{orderId}"`. Relays replace any older event with the same
  author + `d` value, so exactly **one rating per robot per order** can exist — re-submitting
  overwrites, not accumulates. Two structural guards enforce authenticity:

1. **Coordinator signature (`sig` tag + `p` tag)**: the event carries the coordinator's
   schnorr signature of `${robotPubKey}${orderId}` (signed with the coordinator's
   `NOSTR_NSEC`). `loadRatings` only credits events whose `p` tag matches a known
   coordinator pubkey. Without the coordinator's private key, neither the robot nor a
   third party can forge a valid `sig` — so coordinator self-inflation via fake trades
   is impossible.
2. **"Verify ratings" button** (`loadRatings(verify=true)`): re-fetches events and runs
   `verifyCoordinatorToken` — schnorr-verifies every `sig` tag against the coordinator
   pubkey in the `p` tag, dropping any event that fails. The default unverified path
   trusts the relay's author filter for performance (acceptable on Tor); the button is
   the cryptographic fallback for users who want certainty. Do not remove it.

## HostAlert

- `index.tsx` — selects which alert to show based on client type.
- `UnsafeAlert.tsx` — shown when `settings.unsafeClient = true`; discourages clearnet use.
- `SelfhostedAlert.tsx` — shown on selfhosted client.
  These are not bugs or over-engineering — they actively discourage clearnet use for privacy.

## Dialogs

**`Recovery.tsx`** — mode-aware recovery dialog (`open.recovery` in AppContext):

- garageKey mode: validates bech32 `robo1...` garage key via `validateGarageKey`, constructs a `GarageKey` instance, calls `recoverAccountFromRelays()` + `garage.createRobotFromGarageKey()` + `garage.ensureReusableSlot()`, shows a toast if account index was advanced. Shows a `LinearProgress` during relay query.
- Legacy mode: accepts a robot token and rebuilds the slot (old behaviour).
- The mode chip in the dialog title reflects the current `garage.getMode()` value.

**`DeleteGarageKeyConfirmation.tsx`** — explicit double-confirmation before `garage.deleteGarageKey()` + `garage.delete()`. Always requires this dialog — never call deleteGarageKey without user confirmation.

`StoreToken`, `Profile` dialogs unchanged.

## Map

Detailed OpenStreetMap tiles stay opt-in (`useTiles`) behind the existing third-party
warning. Tor Browser does not send a `Referer` from `.onion` pages, and an `<img>` tile
cannot send `X-Requested-With`, so `tile.openstreetmap.org` responds with its 403
"Access blocked" tile. The detailed layer therefore `fetch`es
`https://tile.openstreetmap.org/{z}/{x}/{y}.png` with `Referrer-Policy: no-referrer`
(the page origin, including an onion address, is not sent) and
`X-Requested-With: RoboSats`, which is the identification the tile usage policy accepts
when a Referer is absent. The OpenStreetMap attribution control is mounted only while
that layer is on. Do not point the layer back at `{s}.tile.openstreetmap.org` or load
tiles with `referrerPolicy: 'no-referrer'` on an `<img>`.

## Product Intent

- **TradeBox prompt collapsing is intentional** — 19 backend statuses → ~8 user states;
  the granularity is for coordinator/LN ops, not user decisions.
- **MakerForm validation rules are product policy** — mirror coordinator `/api/limits`;
  must stay in sync or the UX breaks (client allows, coordinator rejects).
- **Coordinator rating gated on Nostr mode** — kind 31986 events only make sense when
  Nostr connectivity is active; rating in REST-only mode would have no delivery channel.
- **Platform rating vs coordinator rating are separate flows** — `rate_platform` updates
  the coordinator's `Robot.platform_rating` via REST; coordinator Nostr rating publishes
  a kind 31986 event to the Nostr relay. Both happen in `Successful.tsx`/`TradeBox`.
- **Chat transport routing** — `EncryptedChat/index.tsx` selects the transport: garageKey
  robots with both Nostr pubkeys set and `settings.connection === 'nostr'` use
  `EncryptedNostrChat`; all other cases (legacy robots, missing pubkeys, or
  `settings.connection === 'api'`) fall back to `EncryptedApiChat`. The WebSocket chat
  (`EncryptedSocketChat`) has been removed from the frontend; the backend `/chat` Django
  app (Channels consumer + REST) is kept for `EncryptedApiChat` and API compatibility.
- **Password/private orders** (when `order.password` is set) are shared out-of-band via
  link+password — they never appear on the public book. `MakerForm` password field enables
  this flow.

## Traps

- `RobotAvatar` imports `placeholder.json` on web but `placeholder_highres.json` on Android
  (webpack `file-replace-loader`) — do not hard-code the placeholder path.
- Chat transport selection is done by `EncryptedChat/index.tsx` — do not add transport
  switching logic inside the individual `EncryptedApiChat` or `EncryptedNostrChat` components.
- Coordinator rating widget is `disabled` unless `settings.connection === 'nostr'` — do
  not assume it is always interactive.
- `FederationTable`'s "Verify ratings" can freeze the UI for several seconds on Tor — the
  user warning is intentional.
- **BookTable's `gridComponents` useMemo captures slot components (footer, overlays) in a
  closure** — any dynamic value a slot renders (e.g. the relay chip counts) must be listed
  in that memo's dependency array, or the slot renders stale data until remount (values
  only refresh on tab switch).

## Constraints

- Do not add one-active-order enforcement to `TakeButton` or `MakerForm` — coordinator logic.
- Keep `MakerForm` validation in sync with coordinator `/api/limits`.
- **Never bypass the `isReusable()` guard in `MakerForm` and `TakeButton`** — it is the client-side privacy boundary preventing a garageKey-mode robot with a completed trade from being reused. This guard only fires when `garage.garageKey` is set (no-op in legacy mode).
- `Recovery.tsx` is the correct place for all token/key recovery UI — do not add inline recovery flows to `MakerForm`, `TakeButton`, or page components.
- Do not add `TorIndicator/` or `TradeSteps/` — these components do not exist.
