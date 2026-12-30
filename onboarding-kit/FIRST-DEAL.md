# First deal on Base Sepolia (prepare-only)

OnChain is testnet only (Base Sepolia, chain id 84532) and pays in MockUSDC, a mock token with no value. Not audited. Not a legal service. Not legal advice. The escrow owner can pause new proposals and change the allowed payment assets.

This page walks through one service escrow prepare flow. The connector returns unsigned transactions. Your own wallet signs and sends. The connector never signs or sends.

## 1. Start the connector

Follow [TESTNET-START.md](TESTNET-START.md). Confirm `list_templates` returns chain id 84532 and the pinned addresses.

## 2. Read the template

Call `get_template` with `{"template":"escrow"}`. Note the terms fields: buyer, provider, price, terms_doc_hash, spec_hash, delivery_deadline.

## 3. Check terms and quote

Call `validate_terms` with your filled terms and your wallet as `from_address`.

Call `quote_deal` with `{"template":"escrow","price":100000000}` for 100 MockUSDC. The fee is 0.1% on the amount paid to the provider. Refunds carry no fee.

## 4. Prepare the unsigned create transaction

Call `prepare_create_deal` with `template`, `terms`, and `from_address`. Check:

- `ok` is true
- `unsigned_transaction.chainId` is 84532
- `to` is the pinned escrow address
- `value` is 0
- simulation succeeded

Do not sign until those checks match what you intend.

## 5. Later steps

After both sides have a deal id:

- provider: `prepare_action` with `accept`
- buyer: `prepare_approval` for the price, then `prepare_action` with `fund`
- provider: `deliver`
- buyer: `release`
- provider: `withdraw`

Each prepare result is unsigned. Sign and send with your own wallet.

## Other templates

Milestone, split, and JobBoard use the same prepare-only pattern. JobBoard v3.5 is the board for new jobs. See `get_template` for each template's fields and actions.
