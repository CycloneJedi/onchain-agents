"""TEST ONLY: deploy the local ERC-1271 mock contracts on anvil 8641 with the unlocked deployer account."""
import json
import os

import harness as H

HERE = os.path.dirname(os.path.abspath(__file__))


def deploy(name, deployer, args_hex=""):
    art = json.load(open(os.path.join(HERE, name + ".json")))
    h = H.rpc("eth_sendTransaction", [{"from": deployer, "data": art["bytecode"] + args_hex}])
    for _ in range(100):
        r = H.rpc("eth_getTransactionReceipt", [h])
        if r:
            assert r["status"] == "0x1"
            return r["contractAddress"]
    raise RuntimeError("no receipt")


def word(x):
    if isinstance(x, int):
        return hex(x)[2:].rjust(64, "0")
    return x[2:].lower().rjust(64, "0")
