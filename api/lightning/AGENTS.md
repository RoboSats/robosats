# /api/lightning — Lightning node abstraction (agent reference)

## `node.py` is a runtime dispatcher, not an interface
No ABC, no `abstractmethod`. At **import time**, `node.py` does a plain `if/elif/else` on
env `LNVENDOR` (default `"LND"`) and aliases `LNNode = LNDNode` or `LNNode = CLNNode`; any
other value raises `ValueError` at import (crashes app startup, not first use). Every
method on `LNDNode`/`CLNNode` is `@classmethod` — nodes are **never instantiated**, always
called as `LNNode.method(...)`. The gRPC channel is built once as a **class attribute** at
class-definition time (also import time), reused by every call.

## Methods — signatures (both vendors unless noted)
- `gen_hold_invoice(cls, num_satoshis, description, invoice_expiry, cltv_expiry_blocks,
  order_id, lnpayment_concept, time)` → **dict**: `invoice, preimage, payment_hash,
  created_at, expires_at, cltv_expiry`. CLN **discards** the caller's `invoice_expiry` and
  recomputes `cltv_expiry_blocks * 10 * 60` (comment: CLN must cancel HTLCs on invoice
  expiry). LND instead **pads** the caller's value by 1.5x.
- `validate_hold_invoice_locked(cls, lnpayment)` — takes an `LNPayment` object, does **one**
  lookup call (no polling loop in this method — polling lives in `follow_invoices.py`).
  Returns `True` only on ACCEPTED/LOCKED state; other states fall through with an implicit
  `None`.
- `lookup_invoice_status(cls, lnpayment)` → **tuple** `(status, expiry_height)`.
- `settle_hold_invoice(cls, preimage)` / `cancel_return_hold_invoice(cls, payment_hash)` →
  bool.
- `validate_ln_invoice(cls, invoice, num_satoshis, routing_budget_ppm, routing_budget_sats=None)` → **dict**
  `{valid, context, description, payment_hash, created_at, expires_at}`. When `routing_budget_sats`
  is provided it takes precedence over `routing_budget_ppm` for the private-route-hint fee cap
  check (`min_route_cost > cap` → reject). The comparison is strict `>` so a route whose cost
  equals the cap exactly is accepted.
- `pay_invoice(cls, lnpayment)` — used for rewards-withdrawal payouts (`Logics.withdraw_rewards`)
  and community donations (`tasks.send_community_donation`). Fee limit is read directly from
  `lnpayment.routing_budget_sats` (absolute sats, stored by the caller). Returns
  `(bool, Optional[str] failure_reason)` on all paths — consistent across LND and CLN.
- `follow_send_payment(cls, lnpayment, fee_limit_sat, timeout_seconds)` — **`fee_limit_sat`
  is absolute satoshis, not ppm** (converted by the caller in `tasks.py`). LND streams via
  `RouterStub.SendPaymentV2`; CLN polls `ListPays` in a loop with recursive retry.
- `send_keysend(cls, target_pubkey, message, num_satoshis, routing_budget_sats, timeout,
  sign)` → always `(True, keysend_payment_dict)` — the bool is not meaningful on either
  vendor. Self-keysend (`ALLOW_SELF_KEYSEND` env) is **LND-only**; CLN's request has no such
  field and the env read is commented out (`# Cannot perform selfpayments`).
- `pay_onchain(cls, onchainpayment, queue_code=5, on_mempool_code=2)` — first arg is an
  `OnchainPayment` **object**. Flips status from `queue_code` to `on_mempool_code`
  *before* broadcasting. Returns `True` once sent. If the node refuses, it calls
  `OnchainPayment.sending_failed` and returns `False`: errors in
  `ONCHAIN_NOT_SENT_ERRORS` (defined per vendor) prove that nothing was sent and flip the
  status back to `queue_code`; after any other error the transaction may exist, so the
  status stays `on_mempool_code` and the order log tells the coordinator to check. Only
  add an error to that list if the node can't return it after broadcasting, or the buyer
  can be paid twice.
- `estimate_fee(cls, amount_sats, target_conf=2, min_confs=1)` → `{mining_fee_sats,
  mining_fee_rate}`. LND actually uses `target_conf`/`min_confs` against a dummy/burn
  address; CLN accepts but ignores both, using a fixed ~12-block "opening channel" bucket.
- `get_info` / `newaddress` — **CLN-only** (no equivalent on LND).
- `resetmc` — dead/commented-out on LND (not callable); on CLN it's live but always
  `return False` (no-op, comment: no gossip-store equivalent).
- `wallet_balance()` / `channel_balance()` — identical shape both vendors, 10s-cached via
  `@ring.dict`.
- `decode_payreq(invoice)` → **`DecodedPayReq`** (from `api/lightning/decoded.py`).
  Both vendors normalise their vendor-specific gRPC response into this shared dataclass
  before returning, so every caller in `api/` is fully vendor-agnostic.
  Fields: `num_satoshis` (int, sats), `payment_hash` (hex str), `created_at` (unix int),
  `expiry` (int, seconds), `description` (str), `route_hints` (list of `list[HopHint]`).
  CLN maps `amount_msat.msat // 1000 → num_satoshis` and `payment_hash.hex()`.
  LND maps `num_satoshis` and `timestamp → created_at` directly.
  Never access raw vendor protobuf fields on the return value — always use `DecodedPayReq`.

## `is_same_status` and the CANCEL/RETNED problem
LND's invoice state has no distinct "returned" state — a genuinely cancelled invoice and
one whose HTLC was returned after being ACCEPTED both report `CANCELED` from LND. RoboSats'
own `LNPayment.Status` distinguishes `CANCEL` (never locked) from `RETNED` (locked then
returned). `is_same_status(a, b)` (module-level function in `follow_invoices.py`, plus a
dead duplicate defined as an unbound `Command` method — the module-level one is what's
called) treats `CANCEL`/`RETNED` as equivalent so the poller doesn't spuriously "change"
status between two DB-distinct-but-LND-indistinguishable states.

## LND vs CLN divergences
- **Second gRPC channel**: CLN needs `CLN_GRPC_HOLD_HOST` for the hold-invoice plugin,
  separate from `CLN_GRPC_HOST` — all hold-invoice ops route through it.
- **Auth**: LND uses one-way TLS (`LND_CERT_BASE64`) + macaroon
  (`LND_MACAROON_BASE64`/`MACAROON_PATH`). CLN uses mTLS with hardcoded cert filenames
  (`client.pem`, `client-key.pem`, `server.pem` under `CLN_DIR`) and **no macaroon**.
- **Failure reasons**: LND stores its own numeric `failure_reason` directly (lines up 1:1
  with `LNPayment.FailureReason`). CLN collapses most gRPC status codes (203/205/206/210)
  to a single `NOROUTE` — the distinct reason is lost.
- `estimate_fee`, `get_info`/`newaddress`, `resetmc`, self-keysend — see method list above.

## Env vars
LND: `LND_DIR`, `MACAROON_PATH` (relative to `LND_DIR`), `LND_CERT_BASE64`,
`LND_MACAROON_BASE64`, `LND_GRPC_HOST` (single `host:port`, no separate port var),
`LOG_LND`. CLN: `CLN_DIR`, `CLN_GRPC_HOST`, `CLN_GRPC_HOLD_HOST`. Shared:
`DISABLE_ONCHAIN` (default `True`), `MAX_SWAP_AMOUNT`, `SPEND_UNCONFIRMED`,
`PROPORTIONAL_ROUTING_FEE_LIMIT`, `MIN_FLAT_ROUTING_FEE_LIMIT_REWARD`,
`REWARDS_TIMEOUT_SECONDS`, `ALLOW_SELF_KEYSEND` (LND-only, read but inert on CLN),
`TESTING` (skips broadcast jitter sleep). `PAYOUT_TIMEOUT_SECONDS` is **not** read inside
this module — it's read in `api/tasks.py` and passed in as `timeout_seconds`.

## CLTV expiry (`Logics.compute_cltv_expiry_blocks`, in `logics.py`, not here)
`cltv_expiry_secs = t_to_expire(CHA) + t_to_expire(WFE)`, plus `t_to_expire(PUB) +
t_to_expire(TAK)` **only** for the maker bond. The safety factor
(`MAX_MINING_NETWORK_SPEEDUP_EXPECTED`, env) is a **multiplier over the whole sum**, not an
addend. Converted to blocks via `BLOCK_TIME` (minutes/block, env).

## On-chain swap flow (disabled by default — `DISABLE_ONCHAIN=True`)
`Logics.create_onchain_payment` — creates an empty `OnchainPayment`, checks available
liquidity (`confirmed - 300_000 reserve - pending VALID/QUEUE txs`), caps suggested mining
fee at 1000 sats/vbyte, floors at 2.05. → `Logics.update_address` — assumed-vbyte fee math
(`mining_fee_rate * 280`), rejects below a 20,000-sat dust floor, sets `order.is_swap =
True`, flips `OnchainPayment.Status` to `VALID`. → `Logics.pay_buyer` flips it to `QUEUE`. →
`follow_invoices.py`'s `send_onchain_payments()` asserts `trade_escrow` is `SETLED` and
sufficient, then calls `LNNode.pay_onchain`, which flips `QUEUE → MEMPO` *before*
broadcasting. **`OnchainPayment.Status.CONFI` is never written by any code path** — defined
in the enum, only ever read/filtered (`views.py`, `control/tasks.py`) — there is no
block-confirmation watcher in this codebase. If the node refuses to send and the error
proves that nothing was sent, the payment goes back to `QUEUE` and is retried (see
`pay_onchain` above). Additionally, there is **no automated
recovery for swap transactions that are dropped from the mempool or remain stuck**, or for
payments whose sending ended in an ambiguous error. Because
the trade escrow is settled to the coordinator *before* broadcast (at the `QUEUE → MEMPO`
flip), such a payment leaves the buyer with nothing and the
coordinator holding the escrow. Resolution in that scenario is entirely manual /
operator-level (RBF, CPFP, rebroadcast, or manual refund coordinated out-of-band). Treat
`MEMPO`-and-onward as effectively irreversible from the codebase's perspective.

## Retry/timeout mechanics
`follow_send_payment` runs as the Celery task of the same name with `time_limit=180,
soft_time_limit=175` (`api/tasks.py`). On `SoftTimeLimitExceeded`, `last_routing_time` is
deferred to `now() + 10 minutes` so the next retry check doesn't hammer immediately.
`fee_limit_sat` is pre-converted from `routing_budget_ppm` by the caller in `tasks.py`
before reaching this module. Retry **scheduling** (deciding *when* to dispatch) lives in
`api/management/commands/follow_invoices.py`, not Celery beat — see
`api/management/commands/AGENTS.md`.

## Traps
Both `settle_hold_invoice` and `cancel_return_hold_invoice` on LND detect success by
checking `str(response) == ""` (an empty gRPC response), annotated `# TODO` in-code as
fragile. `pay_invoice` on LND returns a consistent `(bool, str|None)` 2-tuple on all paths
(fixed). Do not re-add a bare `return False` or a broad `try/except` that re-credits
`earned_rewards` on exceptions — see `api/AGENTS.md` Constraints for the exploit rationale.

**LND v0.21+ `LookupInvoiceV2` behavioral change**: the `DEFAULT` lookup modifier no longer
populates `response.htlcs`. `HTLC_SET_ONLY` must be explicitly passed in both
`validate_hold_invoice_locked` and `lookup_invoice_status` to retrieve HTLC data (expiry
height). Without it, `response.htlcs` is empty, causing an `IndexError` that is silently
swallowed — bonds never reach LOCKED state.

**CLN + holdinvoice version constraint**: The `holdinvoice` CLN plugin and CLN itself must
be kept in sync. As of 2026-08, `holdinvoice v4.0.0` (the latest release) only supports
**CLN up to v25.09.x**. Using CLN v26.06+ with holdinvoice v4.0.0 causes the plugin to fail
silently — hold invoices never reach ACCEPTED state, breaking all invoice-locking in both
production and tests. Before upgrading CLN, verify that a compatible holdinvoice release
exists at https://github.com/daywalker90/holdinvoice/releases.

**CLN `ChannelState` enum path**: since CLN v25.09, `ListpeerchannelsChannels.state` uses
the shared top-level `ChannelState` enum from `primitives.proto` (not a nested
`ListpeerchannelsChannelsState`). The correct comparison is
`primitives__pb2.ChannelState.ChanneldNormal` (CamelCase value `2`). The old nested path
no longer exists and raises `AttributeError` at runtime if referenced.

## Constraints
Keep LND and CLN method signatures in lockstep — `node.py`'s aliasing assumes identical
call signatures on both classes. Never call vendor gRPC stubs directly from `api/` —
always go through `LNNode`. Don't assume `CONFI` is reachable; anything gating on it will
never fire. Treat `pay_onchain`/broadcast code as irreversible once past the `MEMPO` flip,
except for the `ONCHAIN_NOT_SENT_ERRORS`.
**Before upgrading CLN, check holdinvoice compatibility** — holdinvoice v4.0.0 supports
CLN up to v25.09.x only. Upgrading CLN beyond the holdinvoice-supported range will silently
break all hold invoice locking.
