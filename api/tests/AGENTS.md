# /api/tests — mocked unit tests (agent reference)

Plain Django `TestCase` (not DRF `APITestCase`) — no HTTP client cycle exercised. Every
external call (config lookups, HTTP session, file I/O) is mocked via `unittest.mock`.
**Not** a live Lightning-node or live-HTTP suite.

| File | Scope |
|---|---|
| `test_errors.py` | `api/errors.py`'s `new_error()` decade routing (1000/2000/3000/4000/5000/6000/7000 → correct response field name) |
| `test_utils.py` | `api/utils.py` helpers — exchange rates, base91, PGP, token validation (see detail below) |
| `test_community_donation.py` | DevFund community split end-to-end (LNURL-pay, donation math, failure branches) |
| `test_federation.py` | Federation JSON parsing and coordinator loading helpers |
| `test_info.py` | `/api/info/` data construction |
| `test_lightning_node.py` | LNNode method signatures and behaviour (mocked gRPC) |
| `test_nostr.py` | Nostr event construction (`nostr.py`) |
| `test_notifications.py` | `Notifications` fan-out methods |
| `test_payout_amount.py` | `payout_amount` / fee-split math |
| `test_withdraw_rewards.py` | `withdraw_rewards` flow — three `pay_invoice` outcomes (success, FAILRO, ambiguous) |
| `test_slashed_rewards.py` | `add_slashed_rewards` idempotency (exploit regression), reward-source gate, reward math, concurrent-cancel Postgres stress test |
| `test_payout_safety.py` | `payout_problem()` gates, `follow_send_payment` hold behaviour, `withdraw_rewards` rate limits (cooldown + global daily max) |
| `test_open_dispute.py` | `Logics.open_dispute()` — full custody path on expired CHA order (escrow + both bonds settled, status DIS, notification fired, no auto-resolution); guards that `automatic_dispute_resolution` no longer exists; invalid-status (error 1013) and too-early (error 1054) rejection paths; escrow already settled by the seller but not `SETTLED` in the node (bonds still settled, log truthful, escrow not settled again), escrow `CANCELED` after release, escrow received → trade finished instead (also via `order_expires`), bond already settled / no longer locked / already canceled; on-chain payout: paid at expiry when the escrow is received, cancelled only once the dispute opens, bonds kept when it is no longer payable, CHA order reaches SUC |
| `test_escrow_collection.py` | `escrow_collection_problem()`; `send_onchain_payments` holds a queued on-chain payout until the node reports the escrow `SETTLED`; admin dispute actions refuse while the escrow or a bond is not `SETTLED` in the node; `return_collected` credits only what the node collected |
| `test_confirm_fiat.py` | `Logics.confirm_fiat()` when the node reports the escrow `SETTLED` late (LND v0.22 `PENDING_SETTLE`): polling window, order left in FSE, repeated confirmation without a second `SettleInvoice`, `follow_invoices.finish_settled_escrows()` recovery, single bond return/payout, undo blocked after settlement, `CHA` order with settled escrow finished, no collaborative cancel with settled escrow, configurable polling window |
| `test_dispute_statement.py` | `Logics.dispute_statement()` — wrong-status (error 1014), char limits (errors 2001/2000, both boundaries accepted), maker/taker statement storage, both-statements → WFR transition, and a JSON attach-logs payload (plaintext + embedded PGP ciphertext) accepted as statement |

- `test_utils.py` detail: `get_exchange_rates` (rate aggregation, asserts median across
  mocked API responses), `weighted_median`, `validate_pgp_keys`/`verify_signed_message`
  (against real fixture keys under `tests/robots/1/`; the dash-unescape test uses the
  `chat_logs_pub_key` + `signed_message_chat_logs` + `signed_message_chat_logs_cleartext`
  fixtures — a clearsigned dispute statement with attached chat logs whose cleartext has
  lines starting with `-`, generated once with the frontend's own openpgp.js build and
  self-verified before committing; the unicode test uses `pub_key` +
  `signed_message_unicode_chat_logs` + `signed_message_unicode_chat_logs_cleartext` — an
  accented/emoji attach-logs statement, LF-normalized like every fixture (the
  mixed-line-ending pre-commit hook rewrites CRLF files); the test synthesizes the CRLF
  armor body openpgp.js emits on the wire at runtime, so the CRLF normalization path is
  exercised on every run without committing a line-ending-sensitive file; same
  provenance; do not
  regenerate any of them with `gpg --clearsign` at test
  time — runtime gpg signing was flaky in CI), `is_valid_token`,
  `objects_to_hyperlinks`. `base91_to_hex`/`hex_to_base91` are tested with `decode`/`encode`
  themselves mocked out — the actual base91 codec is **not** exercised here, only the wrapper
  plumbing. `get_lnd_version`/`get_cln_version` are the one exception: gated by env
  `LNVENDOR` and unmocked, so they can touch a real node/binary if that env var happens to
  be set.
- `test_community_donation.py` detail: `api.utils.resolve_lightning_address` (LNURL-pay
  flow: metadata fetch, bounds validation, invoice request, amount verification),
  `api.tasks.send_devfund_donation` (split math: fraction × total → community sats,
  remainder to keysend), and `api.tasks.send_community_donation` (happy-path + all failure
  branches: bad address format, LNURL error, routing failure). All failures in the community
  task must be swallowed — the test asserts the devfund keysend still fires regardless.

  **Patch-at-source convention** (important for adding future tests): all task/util
  functions use *lazy local imports*, so `unittest.mock.patch` must target the name where
  it is **defined**, not where it is called from inside a function body. Canonical mapping:

  | Lazy import inside | Patch target |
  |---|---|
  | `api.tasks` → `Order`, `LNPayment` | `"api.models.Order"`, `"api.models.LNPayment"` |
  | `api.tasks` → `User` | `"django.contrib.auth.models.User"` |
  | `api.tasks` / `api.utils` → `LNNode` | `"api.lightning.node.LNNode"` |
  | `api.tasks` → `get_devfund_pubkey` | `"api.utils.get_devfund_pubkey"` |
  | `api.tasks` → `resolve_lightning_address` | `"api.utils.resolve_lightning_address"` |
  | `api.tasks` → `send_community_donation` (delay) | `"api.tasks.send_community_donation"` |
  | `api.tasks` / `api.utils` → `config` | `"decouple.config"` (patch at each module) |

## Mandate

Mocked unit tests here are **required** per the root `AGENTS.md` Testing policy for any change to `api/logics.py`, `api/utils.py`, `api/serializers.py`, `api/tasks.py`, `api/notifications.py`, or `api/nostr.py`. Add a new `test_<module>.py` file when covering a module not yet represented above, or extend an existing file — never mix concerns across files.

## Contrast with root `/tests`
`/home/koala/Workspace/robosats/tests/` (outside `api/`) is a **separate**, much heavier
suite: end-to-end against a live Django server with real LND/CLN/bitcoind nodes in
regtest (`docker-tests.yml`), explicitly never mocking the Lightning layer. If a change
needs verification against real payment/escrow flows, that suite is the one to run —
`api/tests/` cannot catch node-integration regressions.
