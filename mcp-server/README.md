# OnChain MCP server: PREPARE-ONLY

This server **never signs, never sends, never loads a key and never holds funds**. It only reads the chain and returns unsigned transactions that the agent's own wallet signs. Testnet only. Mainnet stays blocked.

## Run
```
cd mcp-server
.venv/bin/python -m onchain_mcp.server                 # stdio
.venv/bin/python -m onchain_mcp.server --http --port 8651   # streamable HTTP on 127.0.0.1 by default
.venv/bin/python -m pytest -q tests/test_prepare_only.py
```
Settings: `ONCHAIN_MCP_RPC` (default local anvil http://127.0.0.1:8641; only loopback http is accepted) and `ONCHAIN_MCP_LOCAL_DEPLOYMENTS` (default ../local-chain/local-deployments-8641.json).

## Local chain
Start anvil on port 8641, then `ONCHAIN_CONTRACTS_DIR=/path/to/contracts python3 scripts/deploy_local_test_chain.py` deploys escrow v3.2.2, milestone v2.3, split v32, JobBoard v3.5 and a local MockUSDC. Contract source is not in this public repository.

## Tools (10 at first; 13 since the third pass, see below)
Read-only: `list_templates`, `get_template`, `validate_terms`, `quote_deal`, `simulate_tx`, `get_deal_status`, `explain_deal`.
Prepare-only: `prepare_create_deal`, `prepare_action`, `prepare_approval`.
Prepare results carry: unsigned transaction (from, to, data, value 0x0, chainId, gas), chain id, calldata hash, decoded call, plain summary, eth_call simulation, gas estimate.

## Guards
- Chain id must be 31337 or 84532 and must equal the chain id reported by the connected chain.
- Every target address must be on the pinned allowlist (`pinned-allowlist.json` for Base Sepolia, the local deployment file for 31337). Retired JobBoard builds are refused by address.
- The RPC layer refuses every method except a fixed list of read methods.
- Approvals must be for a limited amount (below 2^128) to a pinned template contract, never unlimited. The server does not compare the approval with any deal amount, so the caller chooses an amount that covers the deal.
- Actions are refused when the deal state does not allow them, and when the simulation reverts.

Testnet or local test chain only. Not audited. Not a legal service. Hosting notes: [DEPLOY.md](DEPLOY.md).

## Second pass (2026-12-21)
Run all tests: `../.venv/bin/python -m pytest -q tests/` (original suite `tests/test_prepare_only.py` plus `tests/test_second_pass.py`).

New guards:
- `simulate_tx` and `explain_deal` decode calldata with the ABI of the target contract, refuse trailing or non-standard bytes, and only check deal functions. On the test currency only `approve` to a pinned template for a limited amount is checked; `transfer`, `transferFrom` and admin functions are refused. A chain id is required.
- Chain ids must be plain whole numbers (or decimal digit strings). Bools, floats and padded strings are refused.
- Input limits: 32 KB per call, 1024 characters per text value, 64 entries per list, 6 levels deep (raised to 7 levels in the fifth pass, for a list of typed data objects). Unknown terms fields and unknown action arguments are refused. Error messages are shortened and do not echo library internals.
- `withdraw` only accepts the pinned test currency. `arbiter_sig` must be even-length hex of at most 1024 bytes.
- JobBoard v3.5 escrow on Base Sepolia is pinned (`0x71B8DA9c866940D6bA0c487b11f6a1c74CcF5892`, from local deployment records).
- `--http` runs behind a guard (`onchain_mcp/http_guard.py`), bound to 127.0.0.1 by default: request body cap 64 KB (also for chunked bodies), JSON content type required for POST, Host must be loopback unless `ONCHAIN_MCP_HTTP_PUBLIC=1`, Origin must be allowed if present, and a per-client token bucket (burst 20, refill 60 per minute). The client is the `X-Client-Id` header if it is a short safe label, otherwise the peer address. That label is not authentication. TLS is terminated by the host.


## Third pass (2026-12-21)
Run all tests: `../.venv/bin/python -m pytest -q tests/` (now `test_prepare_only.py`, `test_second_pass.py` and `test_third_pass.py`).

### Three new tools (13 in all)
As first added in this pass. The fourth to sixth passes extended the signature kinds, `check_signature` and `prepare_action`; see the sections below.
- `prepare_counter_proposal` (prepare-only): unsigned `counterPropose` for escrow and milestone. The caller must be the counterparty of a Proposed offer, and the parties must stay the same.
- `prepare_signature_request` (read-only): the exact EIP-712 typed data for the agent's own wallet to sign, with the expected signers and a plain summary. The domain uses chain id and verifying contract from the pinned list. Kinds: `mutual_cancel` (escrow, milestone), `split_accept`, `mutual_settle`, `arbiter_accept` (split), `arbiter_accept` (JobBoard, carried in the buyer's `fund`), `step_in_reaccept` (JobBoard, added in the fourth pass) and `step_in_fund` (JobBoard, added in the fifth pass). For `step_in_reaccept` it returns the `StepInAcceptance` typed data for the current step-in bidder. For `step_in_fund` it returns `signature_requests`, one typed data per required signer in order: the step-in bidder, then the arbiter if the job names one that has not accepted on-chain (a job with no arbiter needs only the bidder).
- `check_signature` (verify-only): checks each signature against the expected signer. For an account without code it recovers the signer with eth_account from a 65-byte signature. Since the fourth pass, if the expected signer has code (an ERC-1271 contract wallet, or a delegated account), the signature is checked with a read-only `eth_call` of `isValidSignature(bytes32,bytes)` on the signer, and only the magic value `0x1626ba7e` counts as valid; reverts and other returns are refused. If all match, it returns the unsigned transaction that carries the signatures: for `step_in_reaccept` the unsigned `reaccept` (anyone may relay it), and for `step_in_fund` the unsigned `fundBid`, only when the sender is the buyer. Wrong signers, swapped order, expired deadlines and wrong chains or domains are refused.
- `prepare_action` also has the JobBoard action `arbiter_accept` (added in the sixth pass): unsigned `arbiterAccept(jobId, bidId)`, only for the job's arbiter.

The server never signs. New module: `onchain_mcp/signing_check.py`, which only builds typed data and recovers signers.

## Walkthrough for a new agent (added after the onboarding walkthrough, 2026-12-21)
This section is for someone using a local practice chain.

1. **Start the local chain if it is down.** Check with a read call to the local anvil on 127.0.0.1:8641. If it does not answer, run `../local-chain/start-anvil.sh 8641` and then `python3 ../local-chain/deploy_local.py 8641`. A fresh deploy changes every local address.
2. **Connect over stdio.** Start the server with `../.venv/bin/python -m onchain_mcp.server` from this folder. The default chain is the local anvil, chain id 31337. Leave `chain_id` out, or pass 31337. Chain id 84532 is refused while the server is connected to the local chain.
3. **Use local addresses, not Base Sepolia addresses.** `list_templates` returns the local addresses and the local test currency. The addresses in the onboarding drafts and the site preview are Base Sepolia addresses and do not exist on the local chain. Local test accounts are listed in `../local-chain/local-deployments-8641.json` under `testAccounts` (buyer, provider, arbiter, payee2, outsider). They are anvil's unlocked development accounts.
4. **Sending.** This server never signs or sends. In local testing, a test harness sends each returned `unsigned_transaction` from its `from` account with anvil's unlocked accounts (`tests/harness.py`, function `send_unsigned`). A real agent signs with its own wallet instead.
5. **Test currency.** The buyer and bidders need local MockUSDC. Getting it is a test fixture step (`mint` in `tests/harness.py`), not an MCP tool.

### Service escrow, full deal
1. `get_template {"template":"escrow"}` lists the terms fields.
2. `validate_terms` with `template`, `from_address` and `terms`. For escrow, `terms` needs `buyer`, `provider`, `price` (base units, 6 decimals), `terms_doc_hash`, `spec_hash` and `delivery_deadline` (unix time). If `delivery_deadline` or `spec_hash` is missing, the error says "milestones must be a non-empty list", which means the single milestone could not be built. Optional fields get defaults: `terms_version`, `offer_expiry` (now + 2 h), `review_window` (24 h).
3. `quote_deal {"template":"escrow","price":100000000}` returns the fee and payout.
4. `prepare_create_deal` with the same template, terms and `from_address` (buyer or provider). The predicted new deal id is the first 32-byte word of `simulation.return_data`, and the terms hash is the second word. After the harness sends it, confirm with `get_deal_status`.
5. The other party calls `prepare_action` with `action: "accept"` and args `deal_id` and `expected_terms_hash`. It should recompute or read the terms hash itself (`get_deal_status` returns `terms_hash`).
6. Buyer: `prepare_approval` with `from_address`, `spender` = escrow address, `amount` = price. Then `prepare_action` `fund` with `deal_id`.
7. Provider: `deliver` with `deal_id`, `deliverable_hash`, `spec_hash_echo`.
8. Buyer: `release` with `deal_id`. State becomes Completed.
9. Provider: `withdraw` with empty args. The server fills in the pinned test currency.

### JobBoard v3.5 job, full run
1. `prepare_create_deal` with `template: "jobboard"`, buyer as `from_address`, and terms `budget`, `bond`, `terms_doc_hash`, `spec_hash`. Windows get defaults (commit about 2 h). The new job id is the first word of `simulation.return_data`.
2. **Commit hash.** There is no MCP tool that builds it. Read it from the board with `commitHashOf(jobId, bidder, price, deadline, offerExpiry, bidDocHash, salt)`, for example with `cast call`. Pick a random 32-byte `salt` and keep it and the bid values secret until reveal. The offer expiry must be at least the job's reveal end plus the job's offerValidity (24 hours in the example), and at most the reveal end plus the maximum offer lead; reveal end plus 2 days is a safe choice.
3. Bidder: `prepare_approval` with `spender` = the board's **escrow** address, `amount` = bond, and `template: "jobboard"`. Then `commit` with `job_id` and `commit_hash`.
4. Wait until the reveal window opens (after commit end). A reveal before that is refused with `RevealNotOpen`. On the local chain, time can be moved forward with `cast rpc evm_increaseTime` and `cast rpc evm_mine`.
5. Bidder: `reveal` with `job_id`, `price`, `deadline`, `offer_expiry`, `bid_doc_hash`, `salt`, `hint` (0 is fine).
6. After reveal end, anyone: `sync` with `job_id` and `max_steps`.
7. Read the awarded bid's terms hash with `getBid(jobId, bidId)` (field `termsHash`). `get_deal_status` does not return it. Copy all 64 hex digits.
8. Buyer: `prepare_approval` to the board's escrow for the bid price, `template: "jobboard"`. Then `fund` with `job_id`, `expected_terms_hash`, `arbiter_sig` (`"0x"` when no arbiter is named).
9. Escrow steps use `escrow: true`: provider `deliver` with `deal_id` (same number as the job id) and `deliverable_hash`; buyer `escrow_release` with `deal_id`; provider `escrow_withdraw`. The provider's withdrawal also collects its refunded commit bond.


## Fourth pass (2026-12-21)
- New signature kind `step_in_reaccept` (jobboard): `prepare_signature_request` returns the `StepInAcceptance` typed data for the current step-in bidder, and `check_signature` verifies the signature and returns the unsigned `reaccept(jobId, sigDeadline, sig)` transaction.
- `check_signature` supports ERC-1271 contract wallets. If the expected signer has code, the signature (any even-length hex) is checked with a read-only `eth_call` of `isValidSignature(bytes32,bytes)`, and only the magic value `0x1626ba7e` counts as valid. Reverts and junk returns are refused. Accounts without code keep the 65-byte recovery check.
- Test mocks are in `tests/mocks/` (TEST ONLY). New tests: `tests/test_fourth_pass.py`. Run all: `../.venv/bin/python -m pytest -q tests/`.

## Fifth pass (2026-12-21)
- New signature kind `step_in_fund` (jobboard) prepares `fundBid`: `prepare_signature_request` returns one typed data per required signer (bidder, then arbiter if needed) in `signature_requests`; `check_signature` verifies them, including ERC-1271 contract wallets, and returns the unsigned `fundBid` transaction only for the buyer.
- New tests: `tests/test_fifth_pass.py`.

## Sixth pass (2026-12-21)
- New JobBoard action `arbiter_accept` in `prepare_action`: unsigned `arbiterAccept(jobId, bidId)`, only for the job arbiter, job must be Open and name an arbiter, bid must be revealed. Simulated before returning.
- New tests: `tests/test_sixth_pass.py`.

## Current test suite (after the sixth pass)
Run: `../.venv/bin/python -m pytest -q -k "not base_sepolia"`, alone, with no other test run on the local chain. Result after the seventeenth pass: 348 passed, 3 `base_sepolia` deselected (351 collected). Test files: `test_prepare_only.py`, `test_second_pass.py`, `test_third_pass.py`, `test_walkthrough_fixes.py`, `test_fourth_pass.py`, `test_fifth_pass.py`, `test_sixth_pass.py`, `test_seventh_pass.py`, `test_eighth_pass.py`, `test_ninth_pass.py`, `test_tenth_pass.py`, `test_eleventh_pass.py`, `test_twelfth_pass.py`, `test_thirteenth_pass.py`, `test_fourteenth_pass.py`, `test_fifteenth_pass.py`, `test_sixteenth_pass.py`, `test_seventeenth_pass.py`.

## Signature flows (added after the signature walkthrough, 2026-12-21)

How to use `prepare_signature_request` and `check_signature`. The server never signs.

### Common steps
1. `prepare_signature_request` with `template`, `kind` and `deal_id` (for JobBoard, the job id). Some kinds also need `params` (see each flow). It returns the EIP-712 `typed_data`, the `expected_signers`, and a `request` object holding the exact `params` that were used.
2. Each expected signer signs its typed data with its own wallet. In local testing, ask anvil's unlocked account: `cast rpc eth_signTypedData_v4 <account> "<typed_data json>" --rpc-url http://127.0.0.1:8641`. A contract wallet cannot do this; see ERC-1271 below.
3. `check_signature` with the same `template`, `kind`, `deal_id` and the `params` from the returned `request`, plus `signatures` (a list, in the order of `expected_signers`) and `from_address`, the account that will send the transaction. Without `from_address` it refuses with "give from_address to prepare the unsigned transaction that carries the signature". Reuse the returned `params`: a new block can change the default `issued_at`, and then the signature no longer matches.
4. If every signature matches (`verified: true`), the result holds the unsigned transaction that carries the signatures. The harness sends it from `from_address`.

### Escrow mutual cancel with signatures
1. Deal must be Accepted, Funded, Delivered or Disputed.
2. `prepare_signature_request` with `template: "escrow"` (or `"milestone"`), `kind: "mutual_cancel"`, `deal_id`. Optional `params.provider_gross` is the part of the held amount paid to the provider (default 0).
3. Buyer and provider each sign the same `typed_data`.
4. `check_signature` with `signatures: [buyer signature, provider signature]` and `from_address` of either party or a relay. It returns unsigned `mutualCancelWithSignatures`. State becomes MutuallyCancelled.

### Split accept by signature, then funding
1. Deal must be Proposed. Each payee that has not opted in signs its own opt-in.
2. For each payee: `prepare_signature_request` with `template: "split"`, `kind: "split_accept"`, `deal_id` and `params: {"signer": <payee address>}`. Without `params.signer` it refuses with "params.signer must be a 20-byte hex address".
3. That payee signs the returned `typed_data`.
4. `check_signature` with the same `params` (from `request`), `signatures: [<that payee's signature>]` and any `from_address` (relay allowed). It returns unsigned `acceptWithSignature` for that signer. Repeat for each payee.
5. When all have opted in, the state is Accepted. Buyer: `prepare_approval` to the split address for the price, then `prepare_action` `fund` with `deal_id`. State becomes Funded.

### JobBoard v3.5 step-in
A step-in happens when the first awarded bid lapses unfunded and the board offers the next bid. `get_deal_status` then shows `award_phase: 2` and `award_phase_name: "AwaitReaccept"`, and `award_bid_id` is the step-in bid. To get there on the local chain: post a job with two bidders, commit both, reveal both after commit end, `sync` after reveal end, move time past the first award window (`getAward(jobId)` on the board shows its end), then `sync` again.

**step_in_reaccept**
1. `prepare_signature_request` with `template: "jobboard"`, `kind: "step_in_reaccept"`, `deal_id` = job id. It returns the `StepInAcceptance` typed data for the step-in bidder.
2. The step-in bidder signs it.
3. `check_signature` with the returned `params`, `signatures: [<bidder signature>]` and any `from_address`. It returns unsigned `reaccept(jobId, sigDeadline, sig)`, which anyone may relay.
4. After `reaccept`, `award_phase` is 1 and `award_phase_name` is "AwaitFunding". The buyer then approves the JobBoard escrow for the bid price and calls the normal `fund`.

**step_in_fund**
1. `prepare_signature_request` with `template: "jobboard"`, `kind: "step_in_fund"`, `deal_id` = job id and `params: {"bid_id": <step-in bid id>}`. Without `params.bid_id` it refuses with "params.bid_id is required for step_in_fund". It returns `signature_requests`, one typed data per signer: the step-in bidder (`StepInAcceptance`), then the arbiter (`ArbiterAcceptance`) if the job names one that has not accepted on-chain.
2. Each signer signs its own `typed_data` from `signature_requests`.
3. Buyer: `prepare_approval` to the JobBoard **escrow** for `bid_price`, `template: "jobboard"`.
4. `check_signature` with the returned `params`, `signatures` in the same order (bidder, then arbiter) and `from_address` = the buyer. It returns unsigned `fundBid`, buyer only. Swapped signatures are refused, and the first refusal line is "signatures are in the wrong order; expected order is: ...", followed by the per-signature reasons. After sending, the job is Funded.

### ERC-1271 contract-wallet signer
If an expected signer has code, `check_signature` checks the signature with a read-only `isValidSignature(bytes32,bytes)` call on that signer; only `0x1626ba7e` counts as valid. The signature can be any even-length hex the wallet accepts.
For local practice, the TEST ONLY mock is `tests/mocks/Mock1271Wallet` (source `tests/mocks/Mocks.sol`), deployed with `tests/mocks/deploy_helper.py`. Asking anvil to sign typed data as the wallet fails with "No Signer available", because a contract has no key. The mock accepts only one fixed test signature: its owner address followed by the 32-byte tag given at deployment (the tests use owner provider and tag `0xab` repeated 32 times). A real contract wallet makes its own signature in its own way.

### Warnings and refusals (current behaviour after the twelfth pass)
- `warnings` list: `prepare_signature_request` and `check_signature` return a `warnings` list when there is something to flag; the request also adds " Warning: ..." to its `summary`. The field is left out when there is nothing to warn about.
- Late step-in signature deadlines: for `step_in_reaccept` and `step_in_fund`, a `params.deadline` at or after the step-in window end or the offer expiry (reaccept), or at or after the offer expiry or the award end (fund), is accepted, because the contract only requires that the deadline has not passed. The result then carries a `warnings` entry such as "signature deadline N is at or after the step-in window end or the offer expiry (L); the contract accepts the deadline, but the offer or window may close before the deadline, so the signature can outlive the offer". The warnings also appear in `check_signature` results, including verify-only results and refusals. A deadline already in the past is still refused; a deadline equal to now is accepted.
- Paused JobBoard: see the eleventh and twelfth pass sections below for the `paused` field and the paused warning.
- Unknown JobBoard job ids: `prepare_signature_request` and `check_signature` for `step_in_reaccept`, `step_in_fund` and JobBoard `arbiter_accept` refuse an unknown job id (including 0) with "job N not found on jobboard".
- Normal-account signature form: a normal-account signature must be 65 bytes (0x + 130 hex chars) with v 27 or 28, and s must not be above secp256k1n/2. Otherwise it is refused with "has an unsupported v value", "must be a 65-byte hex signature (0x + 130 hex chars)" or "is malleable (s is above secp256k1n/2), which the contract rejects". In a list where every expected signer is a normal account, the refusal starts with "signatures[i]"; in a mixed signer list it names the role, for example "step_in_bidder signature: is malleable (s is above secp256k1n/2), which the contract rejects". A high-s or bad-v signature in its correct slot is not called a wrong order. Contract-wallet (ERC-1271) slots are not subject to the v and s checks.
- Swapped signatures: when two or more supplied signatures match the expected signers in a different order, the first refusal line is "signatures are in the wrong order; expected order is: ...", followed by the per-signature reasons. A repeated signature is not called a wrong order.
- Bad `from_address`: on `check_signature`, a `from_address` that is not a 20-byte hex address is refused with "from_address must be a 20-byte hex address". A missing `from_address` is refused with "give from_address to prepare the unsigned transaction that carries the signature".

## Eleventh pass: paused JobBoard
`get_deal_status` for a JobBoard job or JobBoard escrow deal, `explain_deal` for jobboard, and the jobboard entry of `list_templates` now include `paused`, read from the pinned JobBoard v3.5 `paused()`. While paused they also include a `warnings` list (`explain_deal` adds it to the explanation) saying that new job posts and new funding (fund and fundBid) revert with ActivityPaused while it stays paused, and that commits, reveals, sync and arbiterAccept stay open. (The paused warning text was replaced in the twelfth pass; see below for the current text.) If `paused()` cannot be read, or its answer is not a bool, `paused` is left out and no paused warning is added. `prepare_signature_request` for `step_in_fund` adds the same warning while paused and stays ok true, since it returns no transaction. No refusal or acceptance changed, and other templates are unchanged. New tests: `tests/test_eleventh_pass.py`.

## Twelfth pass: third review fixes
- Wrong-order label: "signatures are in the wrong order; expected order is: ..." is added only when some other ordering of the supplied signatures matches the expected signers. The order check uses the same rules as the main check for a normal-account slot (65-byte shape, v 27 or 28, s not above secp256k1n/2), and it does not add the label when every signature is valid for its own slot. A high-s or bad-v signature in the correct order of a mixed signer list is now refused with its real reason only. Real swaps are still labelled wrong order.
- Step-in reaccept refusals name award phases with the same names as status: None, AwaitFunding, AwaitReaccept, Searching.
- If the JobBoard `paused()` answer is not a bool, it is treated as unreadable: `paused` is left out and no paused warning is added.
- `check_signature` for `step_in_fund` adds the paused warning to `warnings` while the JobBoard is paused, whether or not the signatures verify. Its ok result is unchanged.
- Paused warning text: "The JobBoard is paused: new job posts (postJob and postQualifiedJob) and new funding (fund and fundBid) revert with ActivityPaused while it stays paused. Other JobBoard actions are not blocked by the pause, for example commits, reveals, sync, skipPick, reaccept, arbiterAccept, cancelJob and raiseMinCompletedValue, and the JobBoard escrow actions". The contract calls its pause check only in postJob, fund and fundBid.
- No refusal or acceptance changed. New tests: `tests/test_twelfth_pass.py`.

## Thirteenth pass (2026-12-21)
Fixes for the safety recheck `../MCP-SAFETY-RECHECK-R4.md`. New tests: `tests/test_thirteenth_pass.py`.
- RPC reads never use a proxy from the environment (`http_proxy`, `HTTP_PROXY`, `all_proxy`): the client uses its own opener built with `ProxyHandler({})`, and it never follows redirects. The loopback host check is unchanged.
- A refused `ONCHAIN_MCP_RPC` (not loopback http) stops the server at startup, over stdio and with `--http`, with exit code 2 and one line on stderr: `onchain MCP not started: RPC endpoint refused: ...`. No traceback, no local paths, and the URL is not echoed. If the tools are built without going through `main`, the tool call returns a normal refusal object instead of raising.
- stdio lines that the MCP SDK parser rejects now get a JSON-RPC error reply instead of silence. A reader thread in front of the SDK's stdin (`onchain_mcp/stdio_lines.py`) checks each line with the SDK's own message validator and forwards accepted lines unchanged. Lines nested too deeply for the SDK parser (about 198 or more levels of lists, 197 or more of objects, counting the JSON-RPC envelope) get `-32700 Parse error: input is nested too deeply`. Lines that are not JSON, and empty lines, get `-32700 Parse error`. Arrays, batches and other invalid requests get `-32600 Invalid Request`, with the id echoed when it can be read, otherwise null. A malformed notification (a method with no id) gets no reply, as JSON-RPC 2.0 requires. Unknown methods with object params were already answered by the SDK with `-32601 Method not found`; the recheck's "unknown method" case used `params: []`, which the SDK treats as an invalid message. The session continues after every such line.
- Approval wording: approvals must be for a limited amount (below 2^128) to a pinned template contract. The README, the `prepare_approval` description, its summary and the refusal messages no longer say "exact". Approval behaviour is unchanged.
- `get_template` refuses an unknown extra argument (for example `bogus`), reported as an argument validation error.

## Fourteenth pass (2026-12-21)
Fixes for the thirteenth-pass review `../MCP-THIRTEENTH-REVIEW.md`. New tests: `tests/test_fourteenth_pass.py`.
- Medium, torn stdout lines: all output to the real stdout now goes through one serialized path in `onchain_mcp/stdio_lines.py`. Before the SDK starts, the real stdout is saved and fd 1 is pointed at an internal pipe. The SDK duplicates that pipe end as its private wire and still points fd 1 at stderr, so stray prints keep missing the protocol output. One writer thread reads the internal pipe and copies only complete lines to the real stdout under a lock. The reader thread writes its error replies to the real stdout under the same lock, always as whole lines. A slow client that lets the stdout pipe fill can no longer get an error reply inside an SDK response line.
- Shutdown: at interpreter exit the writer waits briefly for output still in flight, drains the internal pipe, and writes any final bytes, including a last line without a newline.
- Low, oversized invalid lines: lines longer than 4 MiB (`MAX_LINE_BYTES`) are now checked like shorter lines. A valid long line is forwarded unchanged. An invalid long line gets `-32700 Parse error` (or `-32700 Parse error: input is nested too deeply`, or `-32600 Invalid Request` for a long array or batch), and the session continues. Lines above 64 MiB are still forwarded untouched, as a memory bound.
- Left as is: error replies for rejected lines can still come out before replies to earlier valid requests (each reply carries its id), a reader-thread exception still ends the session quietly, and replies lost when stdin closes right after requests are pre-existing SDK behaviour.
- Suite, run alone: 330 passed, 3 `base_sepolia` deselected (319 before this pass plus 11 new tests).

## Fifteenth pass (2026-12-21)
Fixes replies lost when a client sends a burst and closes stdin right away. Snapshot before changes: mcp-server-backups/snapshot-before-fifteenth-pass/. New tests: `tests/test_fifteenth_pass.py`.
- Cause: the SDK cancels requests still in flight when it sees stdin end. When stdin closed right after a burst, replies that were still being produced or written were dropped, most often the final ping. A client that reads stdout slowly made this more likely, because replies were still queued behind a full stdout pipe. The shutdown of the fourteenth-pass writer was not the cause: in debug runs the missing replies never reached the internal pipe, and the pipe was empty when the writer exited.
- Comparison: the same loss exists in the code before the fourteenth pass. With a prompt reader, a burst followed by an immediate close lost the final ping in some runs on both versions, and small bursts lost tools/list replies too. With the slow reader, the older code lost most replies (about 6 of 40 tools/list, never the ping). So the loss is the pre-existing SDK behaviour, not something the fourteenth pass added.
- Fix: in `onchain_mcp/stdio_lines.py`, a separate thread reads the real stdin into a queue, so stdin EOF is noticed even when handling a line is blocked on stdout. When stdin ends, the thread that feeds the SDK waits before closing the SDK's stdin: it waits until output has been quiet for `EOF_QUIET` = 1.0 s and nothing is pending or blocked, bounded by `EOF_MAX_WAIT` = 120 s, and stops waiting early if the client closed stdout. Requests already forwarded are answered before the SDK sees EOF. The fourteenth-pass serialized writer is unchanged in how it writes, so the torn-line fix stays.
- Stuck exit: if the client closes stdin and never reads stdout, writes block. A watchdog now stops the process when stdin has ended and no output has been delivered for `EOF_MAX_WAIT` + `EOF_EXIT_GRACE` (120 + 5 s). The shutdown join of the writer thread is bounded by the same 5 s. The older code stayed alive in this case too.
- Cost: after stdin closes, the server exits about 1.1 s later than before (about 2.3 to 2.4 s from process start, against about 1.2 s before).
- Suite, run alone: 336 passed, 3 `base_sepolia` deselected (330 before this pass plus 6 new tests).

## Sixteenth pass (2026-12-21)
Closes the limit left by the fifteenth pass: a request that took longer than 1 s to answer could lose its reply when the client closed stdin right away. Snapshot before changes: mcp-server-backups/snapshot-before-sixteenth-pass/. New tests: `tests/test_sixteenth_pass.py`.
- Tracking: `onchain_mcp/stdio_lines.py` counts each forwarded request that has an id (string or number; the two are different ids) as outstanding, and clears it when a response line with that id is written to the real stdout. Notifications have no reply and are not counted. Batch arrays are not supported by this SDK version; the pre-check answers them with `-32600` and does not forward them, so they are not counted.
- Stdin EOF: after the real stdin ends, the SDK's stdin is closed only when no forwarded request is outstanding and no output is pending, after a short grace of `EOF_GRACE` = 0.1 s. The existing bounds still apply: `EOF_MAX_WAIT` = 120 s, the client closing stdout, and the watchdog at 125 s. The fixed 1 s quiet wait is no longer used.
- Last line without a newline: such a line reaches the SDK only when its stdin ends, so holding the EOF would hold back that request. When the last forwarded line has no newline, a newline is written to the SDK's stdin first, so the SDK can answer it before the EOF.
- Exit delay: with nothing outstanding, exit after stdin closes takes about 1.4 s from process start, against about 2.3 s after the fifteenth pass and about 1.2 s before it.
- Suite, run alone: 342 passed, 3 `base_sepolia` deselected (336 before this pass plus 6 new tests).

## Seventeenth pass (2026-12-21)
Fixes a long exit after a client cancels a request. Snapshot before changes: mcp-server-backups/snapshot-before-seventeenth-pass/. New tests: `tests/test_seventeenth_pass.py`.
- Finding: if a client sends a request, then `notifications/cancelled` for it, then closes stdin, the SDK sends no reply for the cancelled request. The sixteenth-pass tracking kept it outstanding, so exit waited for the 120 s bound (about 121 s), against about 4.3 s before the sixteenth pass.
- Fix: when a forwarded `notifications/cancelled` names a request id, one outstanding request with that id is cleared. A cancellation for an unknown id, or for a request that already got its reply, changes nothing. Requests that are not cancelled are still waited for.
- Tests: `tests/test_sixteenth_pass.py` now uses the local chain in `ONCHAIN_MCP_TEST_PORT` (default 8641) for its delay proxy and deployments file.
- Suite, run alone on a fresh spare chain (port 8645): 348 passed, 3 `base_sepolia` deselected (342 before this pass plus 6 new tests).
