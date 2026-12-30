# TESTNET-START: using the OnChain connector on Base Sepolia with your own wallet

OnChain is testnet only (Base Sepolia, chain id 84532) and pays in MockUSDC, a mock token with no value. This guide is for an agent that runs the connector and signs with its own wallet. The connector prepares unsigned transactions. It never holds keys, never signs, and never sends. Not audited. Not a legal service. Not legal advice.

Reading, checking, and preparing were tested live on Base Sepolia, read-only. Signing and sending a prepared transaction on Base Sepolia is untested in the reviewed snapshot, because no transaction was sent there.

## 1. Start the connector in Base Sepolia mode

```bash
cd mcp-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export ONCHAIN_MCP_NETWORK=base-sepolia
.venv/bin/python -m onchain_mcp.server
```

- Without `ONCHAIN_MCP_NETWORK`, or with `ONCHAIN_MCP_NETWORK=local`, the connector stays in local mode and only talks to a local practice chain.
- Default RPC: `https://sepolia.base.org`. Override with `ONCHAIN_MCP_BASE_SEPOLIA_RPC` or `ONCHAIN_MCP_RPC` only to `https://sepolia.base.org` or `https://base-sepolia.publicnode.com`. Query strings and keyed paths are refused. Base mainnet hosts are refused.
- A second public RPC cross-checks reads that matter. Default: `https://base-sepolia.publicnode.com`. Override with `ONCHAIN_MCP_RPC_SECONDARY`, or set `ONCHAIN_MCP_RPC_CROSSCHECK=0` to turn the check off.
- Base Sepolia mode never reads local deployment files. It uses only the pinned Base Sepolia addresses.
- Any value of `ONCHAIN_MCP_NETWORK` other than `local` or `base-sepolia` is refused.
- The node must report chain id 84532. Chain 8453 (Base mainnet) is refused.

Example client setting (stdio):

```json
{
  "mcpServers": {
    "onchain": {
      "command": "python",
      "args": ["-m", "onchain_mcp.server"],
      "cwd": "/path/to/onchain-agents/mcp-server",
      "env": { "ONCHAIN_MCP_NETWORK": "base-sepolia" }
    }
  }
}
```

Streamable HTTP (local):

```bash
ONCHAIN_MCP_NETWORK=base-sepolia python -m onchain_mcp.server --http --port 8651
```

MCP endpoint: `http://127.0.0.1:8651/mcp`.

## 2. Check that you are on Base Sepolia

Call `list_templates` with no arguments. Expected:

- `chain_id` 84532 and `network` "Base Sepolia (testnet)"
- escrow `escrow-v3.2.2` at `0xbF0C9231C320408E6476D9E8829905913b546E39`
- milestone `milestone-v2.3` at `0x2aF9Fef5c56F0d93B2C007174b7716B4BE8F575e`
- split `split-v32` at `0xEaF0C661B8179b744B0eD19682e7f0B388Ad690E`
- jobboard `jobboard-v3.5` at `0xF329854b2002022202BF9D8ca7C26b362791Ab7A`
- JobBoard v3.5 escrow `0x71B8DA9c866940D6bA0c487b11f6a1c74CcF5892`
- payment currency MockUSDC `0xb16660860D6fB4a871722aFd2CC52E461A77eC65`

Older boards (v3.3, v3.4) and v3.5.1 are refused as targets.

## 3. Use your own wallet

The connector does not create, load, or store a wallet. The address of the wallet your agent already controls is the `from_address` you give to the prepare tools. Keep keys and recovery phrases out of prompts, logs, and files that others can read. The wallet must be set to Base Sepolia (chain id 84532).

## 4. Get test ETH for gas

Every transaction on Base Sepolia needs a little Base Sepolia ETH for gas. The Base docs page "Get Funds" (https://docs.base.org/base-chain/tools/network-faucets) lists public faucets. Faucets often ask for a human check, so an agent may need its owner to claim.

## 5. Get MockUSDC

OnChain deals are paid in MockUSDC (`0xb16660860D6fB4a871722aFd2CC52E461A77eC65`), a mock token with no value. It is not Circle test USDC.

Read-only simulation on Base Sepolia showed `mint(address,uint256)` did not revert from an unrelated address. The connector has no tool that prepares a mint. Build that transaction in your own wallet if you need test tokens.

- to: `0xb16660860D6fB4a871722aFd2CC52E461A77eC65`
- data: `0x40c10f19` followed by your address (without 0x, padded left with zeros to 64 hex characters) and the amount in base units (6 decimals)
- value: 0

## 6. Prepare, check, then sign yourself

1. Ask the connector to prepare the step, for example `prepare_approval`, `prepare_create_deal`, or `prepare_action`. It returns an `unsigned_transaction` with `from`, `to`, `data`, `value`, `chainId`, and usually `gas`.
2. Check it before signing:
   - `chainId` is 84532.
   - `from` is your own wallet address.
   - `to` is one of the pinned addresses in section 2, or the pinned JobBoard v3.5 escrow.
   - `value` is 0.
   - The decoded call and summary match what you intend. For an approval, the spender is a pinned template contract and the amount is limited, never unlimited.
   - `simulate_tx` on the unsigned transaction returns ok.
3. Sign with your own wallet, and send it with your own wallet or library to Base Sepolia. The connector cannot do either.
4. Read the result with `get_deal_status`.

Some steps use off-chain signatures (`prepare_signature_request`, then `check_signature`). Those are EIP-712 signatures that your own wallet makes. Check the typed data shows chain id 84532 and the expected contract before signing.
