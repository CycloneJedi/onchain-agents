#!/usr/bin/env python3
"""Deploy the four MCP templates to a local anvil for tests.

This script talks only to loopback anvil (chain id 31337). It uses anvil's unlocked
dev accounts. It never reads or writes a private key. Contract source is not part of
this public repository: set ONCHAIN_CONTRACTS_DIR to a local checkout of the private
contracts tree when you run the full suite.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

PORT = int(os.environ.get("ONCHAIN_MCP_TEST_PORT", "8641"))
RPC = f"http://127.0.0.1:{PORT}"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPO = os.path.dirname(ROOT)
OUT_DIR = os.environ.get("ONCHAIN_MCP_LOCAL_CHAIN_DIR") or os.path.join(REPO, "local-chain")
CONTRACTS = os.environ.get("ONCHAIN_CONTRACTS_DIR", "")
FB = os.environ.get("FOUNDRY_BIN", os.path.expanduser("~/.foundry/bin"))

# Public anvil dev addresses (no keys). Same order as anvil's default accounts.
ACCOUNTS = {
    "deployer": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
    "buyer": "0x70997970C51812dc3A010C7d01b50e0d17dc79C8",
    "provider": "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC",
    "arbiter": "0x90F79bf6EB2c4f870365E785982E1f101E93b906",
    "payee2": "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65",
    "outsider": "0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc",
}
MARS_DELAY = 1320
FEE_BPS = 10
FEE_CAP = 100
ARBITER_THRESHOLD = 1_000_000_000
MAX_DEAL = 10_000_000_000_000
MAX_OPEN = 10_000_000_000_000


def rpc(method, params=None):
    req = urllib.request.Request(
        RPC,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        out = json.load(r)
    if "error" in out:
        raise RuntimeError(out["error"])
    return out["result"]


def wait_chain():
    for _ in range(80):
        try:
            if int(rpc("eth_chainId"), 16) == 31337:
                return
        except Exception:
            time.sleep(0.2)
    raise SystemExit("local anvil on 127.0.0.1:%d is not running chain 31337" % PORT)


def run(cmd, cwd=None):
    env = dict(os.environ)
    env["PATH"] = FB + os.pathsep + env.get("PATH", "")
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if p.returncode != 0:
        sys.stderr.write(p.stdout + p.stderr)
        raise SystemExit("command failed: " + " ".join(cmd[:4]))
    return p.stdout


def forge_create(project, contract, args, libraries=None):
    cmd = [
        "forge", "create", contract, "--rpc-url", RPC, "--unlocked", "--from", ACCOUNTS["deployer"],
        "--broadcast", "--json",
    ]
    for lib in libraries or []:
        cmd += ["--libraries", lib]
    if args:
        cmd += ["--constructor-args", *args]
    out = run(cmd, cwd=project)
    # forge create --json prints a JSON object, sometimes after log lines
    start = out.find("{")
    data = json.loads(out[start:])
    addr = data.get("deployedTo") or data.get("address")
    if not addr:
        raise SystemExit("forge create did not return an address for " + contract)
    return addr


def cast_send(to, sig, *args):
    cmd = ["cast", "send", to, sig, *args, "--rpc-url", RPC, "--unlocked", "--from", ACCOUNTS["deployer"], "--json"]
    run(cmd)


def nonce():
    return int(rpc("eth_getTransactionCount", [ACCOUNTS["deployer"], "pending"]), 16)


def predict(n):
    out = run(["cast", "compute-address", ACCOUNTS["deployer"], "--nonce", str(n)])
    # "Computed Address: 0x..."
    for part in out.replace("\n", " ").split():
        if part.startswith("0x") and len(part) == 42:
            return part
    raise SystemExit("could not predict create address")


def main():
    if not CONTRACTS or not os.path.isdir(CONTRACTS):
        raise SystemExit("set ONCHAIN_CONTRACTS_DIR to a local contracts checkout; source is not in this public repo")
    wait_chain()
    escrow_dir = os.path.join(CONTRACTS, "onchain-escrow-v322")
    mile_dir = os.path.join(CONTRACTS, "onchain-milestone-v23")
    split_dir = os.path.join(CONTRACTS, "onchain-split-v32")
    jb_dir = os.path.join(CONTRACTS, "onchain-jobboard-v35")
    for d in (escrow_dir, mile_dir, split_dir, jb_dir):
        if not os.path.isdir(d):
            raise SystemExit("missing contract folder " + os.path.basename(d))
        run(["forge", "build", "--skip", "test"], cwd=d)

    deployer = ACCOUNTS["deployer"]
    token = forge_create(jb_dir, "src/mocks/MockUSDC.sol:MockUSDC", [])
    schema = forge_create(jb_dir, "lib/eas-contracts/contracts/SchemaRegistry.sol:SchemaRegistry", [])
    eas = forge_create(jb_dir, "lib/eas-contracts/contracts/EAS.sol:EAS", [schema])

    escrow_policy = forge_create(
        escrow_dir, "src/fees/SkimFromEscrowFeePolicyV32.sol:SkimFromEscrowFeePolicyV32",
        [deployer, deployer, str(FEE_BPS)],
    )
    escrow_lib = forge_create(escrow_dir, "src/libraries/AgreementRulesV32.sol:AgreementRulesV32", [])
    escrow = forge_create(
        escrow_dir, "src/AgentServiceAgreementV32.sol:AgentServiceAgreementV32",
        [deployer, escrow_policy, str(MARS_DELAY), "0x0000000000000000000000000000000000000000"],
        libraries=["src/libraries/AgreementRulesV32.sol:AgreementRulesV32:" + escrow_lib],
    )
    cast_send(escrow, "setTokenAllowed(address,bool)", token, "true")

    mile_policy = forge_create(
        mile_dir, "src/fees/SkimFromEscrowFeePolicyV32.sol:SkimFromEscrowFeePolicyV32",
        [deployer, deployer, str(FEE_BPS)],
    )
    mile_rules = forge_create(mile_dir, "src/libraries/MilestoneRulesV2.sol:MilestoneRulesV2", [])
    mile_settle = forge_create(
        mile_dir, "src/libraries/MilestoneSettleV2.sol:MilestoneSettleV2", [],
        libraries=["src/libraries/MilestoneRulesV2.sol:MilestoneRulesV2:" + mile_rules],
    )
    milestone = forge_create(
        mile_dir, "src/MilestoneEscrowV2.sol:MilestoneEscrowV2",
        [deployer, mile_policy, str(MARS_DELAY),
         "0x0000000000000000000000000000000000000000",
         "0x0000000000000000000000000000000000000000"],
        libraries=[
            "src/libraries/MilestoneRulesV2.sol:MilestoneRulesV2:" + mile_rules,
            "src/libraries/MilestoneSettleV2.sol:MilestoneSettleV2:" + mile_settle,
        ],
    )
    cast_send(milestone, "setTokenAllowed(address,bool)", token, "true")

    split_policy = forge_create(
        split_dir, "src/fees/SkimFeePolicyV3.sol:SkimFeePolicyV3",
        [deployer, deployer, str(FEE_BPS), "0"],
    )
    split_lib = forge_create(split_dir, "src/libraries/SplitLibV2.sol:SplitLibV2", [])
    n = nonce()
    rec_a = predict(n)
    split_a = predict(n + 1)
    split_rec = forge_create(
        split_dir, "src/trust/SplitOutcomeRecorder.sol:SplitOutcomeRecorder",
        [split_a, eas, "[%s,%s,%s,%s]" % (split_policy, token, eas, schema),
         "0x0000000000000000000000000000000000000000"],
    )
    split = forge_create(
        split_dir, "src/OnChainSplitV25.sol:OnChainSplitV25",
        [token, split_policy, split_rec, str(MARS_DELAY), str(FEE_CAP), str(ARBITER_THRESHOLD)],
        libraries=["src/libraries/SplitLibV2.sol:SplitLibV2:" + split_lib],
    )
    if split_rec.lower() != rec_a.lower() or split.lower() != split_a.lower():
        raise SystemExit("split nonce plan mismatch")

    registry = forge_create(
        jb_dir, "src/ProtocolAddressRegistry.sol:ProtocolAddressRegistry",
        [deployer, "[%s,%s,%s]" % (token, eas, schema)],
    )
    jb_policy = forge_create(
        jb_dir, "src/fees/SkimFeePolicyV3.sol:SkimFeePolicyV3",
        [deployer, deployer, str(FEE_BPS), "0"],
    )
    guard_lib = forge_create(jb_dir, "src/libraries/GuardianRole.sol:GuardianRole", [])
    award_lib = forge_create(jb_dir, "src/libraries/JobBoardAwardLib.sol:JobBoardAwardLib", [])
    commit_lib = forge_create(
        jb_dir, "src/libraries/JobBoardCommitLib.sol:JobBoardCommitLib", [],
        libraries=["src/libraries/JobBoardAwardLib.sol:JobBoardAwardLib:" + award_lib],
    )
    n = nonce()
    rec_a = predict(n)
    esc_a = predict(n + 1)
    board_a = predict(n + 2)
    jb_rec = forge_create(
        jb_dir, "src/trust/JobOutcomeRecorder.sol:JobOutcomeRecorder",
        [esc_a, eas, "[%s,%s,%s,%s,%s,%s]" % (jb_policy, token, eas, schema, esc_a, board_a),
         registry, "100000000"],
    )
    jb_esc = forge_create(
        jb_dir, "src/JobBoardEscrowV1.sol:JobBoardEscrowV1",
        [token, board_a, jb_rec, str(MARS_DELAY), str(MAX_DEAL), str(MAX_OPEN), "5000"],
    )
    board = forge_create(
        jb_dir, "src/OnChainJobBoardV35.sol:OnChainJobBoardV35",
        [token, jb_policy, jb_rec, jb_esc, str(MARS_DELAY), str(FEE_CAP), deployer, "[]",
         str(ARBITER_THRESHOLD), deployer, str(MAX_DEAL), str(MAX_OPEN)],
        libraries=[
            "src/libraries/GuardianRole.sol:GuardianRole:" + guard_lib,
            "src/libraries/JobBoardAwardLib.sol:JobBoardAwardLib:" + award_lib,
            "src/libraries/JobBoardCommitLib.sol:JobBoardCommitLib:" + commit_lib,
        ],
    )
    if jb_rec.lower() != rec_a.lower() or jb_esc.lower() != esc_a.lower() or board.lower() != board_a.lower():
        raise SystemExit("jobboard nonce plan mismatch")
    cast_send(registry, "addContracts(address[])", "[%s,%s,%s,%s]" % (jb_policy, jb_rec, jb_esc, board))

    os.makedirs(OUT_DIR, exist_ok=True)
    dep = {
        "chainId": 31337,
        "mockUSDC": token,
        "deployer": deployer,
        "escrow": {"version": "escrow-v3.2.2", "address": escrow},
        "milestone": {"version": "milestone-v2.3", "address": milestone},
        "split": {"version": "split-v32", "address": split},
        "jobboard": {"version": "jobboard-v3.5", "address": board, "escrow": jb_esc},
        "testAccounts": ACCOUNTS,
    }
    path = os.path.join(OUT_DIR, "local-deployments-%d.json" % PORT)
    with open(path, "w") as f:
        json.dump(dep, f, indent=2)
        f.write("\n")
    print(path)


if __name__ == "__main__":
    main()
