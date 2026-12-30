"""Fourth pass tests: JobBoard step-in reaccept signatures and ERC-1271 contract-wallet signature checks.
Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data with anvil's unlocked dev accounts
(eth_signTypedData_v4) and deploys TEST ONLY mock wallets. No private key is read, stored or printed."""
import ast
import json
import os
import sys

import pytest
from web3 import Web3

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "mocks"))

import harness as H  # noqa: E402
import deploy_helper as D  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402
from test_third_pass import (H32, DAY, now, send, sign, ids, decode, state, check_unsigned,  # noqa: E402
                             new_deal, split_terms, funded_escrow_like)

TAG = "ab" * 32


@pytest.fixture(scope="session")
def dep():
    return H.load_deployments()


@pytest.fixture(scope="session")
def acct(dep):
    return dep["testAccounts"]


@pytest.fixture(scope="session")
def tools(dep, acct):
    for who in ("buyer", "provider", "payee2"):
        H.mint(dep["mockUSDC"], acct[who], 1_000_000_000000)
    return Tools()


@pytest.fixture(scope="session")
def mocks(acct):
    return {
        "wallet": D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + TAG),
        "reverting": D.deploy("Reverting1271", acct["deployer"]),
        "junk": D.deploy("Junk1271", acct["deployer"]),
    }


def wallet_sig(acct):
    return "0x" + acct["provider"][2:].lower() + TAG


def jb_addr(dep):
    return dep["jobboard"]["address"]


def award(tools, dep, job):
    return tools.call("jobboard", jb_addr(dep), "getAward", job)[0]


def step_in_job(tools, acct, dep):
    """Post a job with two bids; the first pick lapses unfunded; the second bid becomes the step-in candidate."""
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    j = tools.get_deal_status("jobboard", job)
    offer = j["reveal_end"] + 20000
    bids = {}
    for who, price, sb in (("provider", 70_000000, "22"), ("payee2", 80_000000, "33")):
        deadline = now(tools) + 4 * DAY
        salt = "0x" + sb * 32
        ch = tools.call("jobboard", jb_addr(dep), "commitHashOf", job, Web3.to_checksum_address(acct[who]), price,
                        deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
        send(tools.prepare_action("jobboard", "commit", acct[who], {"job_id": job, "commit_hash": "0x" + ch.hex()}))
        bids[who] = (price, deadline, salt)
    H.increase_time(7300)
    for who in ("provider", "payee2"):
        price, deadline, salt = bids[who]
        send(tools.prepare_action("jobboard", "reveal", acct[who],
                                  {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                                   "bid_doc_hash": H32, "salt": salt, "hint": 0}))
    H.increase_time(7300)
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    aw = award(tools, dep, job)
    assert int(aw[1]) == 1
    H.increase_time(max(1, int(aw[4]) - now(tools) + 1))
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    assert int(award(tools, dep, job)[1]) == 2
    return job


def bidder_of(acct, q):
    a = q["expected_signers"][0]["address"]
    return [k for k, v in acct.items() if v.lower() == a.lower()][0]


# ------------------------------------------------------------------ JobBoard step-in reaccept
def test_step_in_reaccept_end_to_end(tools, acct, dep):
    job = step_in_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    assert q["ok"], q["refused"]
    td = q["typed_data"]
    assert td["primaryType"] == "StepInAcceptance"
    assert td["domain"]["chainId"] == 31337 and td["domain"]["verifyingContract"].lower() == jb_addr(dep).lower()
    assert [s["role"] for s in q["expected_signers"]] == ["step_in_bidder"]
    assert q["request"]["params"]["bid_id"] == 2 and q["signed"] is False
    who = bidder_of(acct, q)
    assert who == "payee2"
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sign(acct, who, td), q["request"]["params"], td,
                              acct["outsider"])
    tx = check_unsigned(c, jb_addr(dep))
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "reaccept" and a["jobId"] == job and a["sigDeadline"] == q["deadline"]
    send(c)
    assert int(award(tools, dep, job)[1]) == 1  # AwaitFunding
    # already reaccepted: no longer offered
    r = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    assert not r["ok"] and "AwaitReaccept" in r["refused"][0]


def test_step_in_reaccept_rejections(tools, acct, dep):
    job = step_in_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    p = q["request"]["params"]
    td = q["typed_data"]
    good = sign(acct, "payee2", td)
    # wrong signer (the first bidder, the buyer, an outsider)
    for who in ("provider", "buyer", "outsider"):
        c = tools.check_signature("jobboard", "step_in_reaccept", job, sign(acct, who, td), p, td, acct["outsider"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # malformed
    for bad in ("0x1234", "0x" + "11" * 65):
        assert not tools.check_signature("jobboard", "step_in_reaccept", job, bad, p, td, acct["outsider"])["ok"]
    # wrong chain or domain in supplied typed data
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["chainId"] = 84532
    c = tools.check_signature("jobboard", "step_in_reaccept", job, good, p, wrong, acct["outsider"])
    assert not c["ok"] and "wrong chain" in c["refused"][0]
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["verifyingContract"] = dep["split"]["address"]
    c = tools.check_signature("jobboard", "step_in_reaccept", job, good, p, wrong, acct["outsider"])
    assert not c["ok"] and "wrong domain" in c["refused"][0]
    # signed over another deadline
    q2 = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {"deadline": q["deadline"] - 5})
    assert q2["ok"], q2["refused"]
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sign(acct, "payee2", q2["typed_data"]), p, td,
                              acct["outsider"])
    assert not c["ok"] and c["verified"] is False
    # bid_id that is not the candidate
    assert not tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {"bid_id": 1})["ok"]
    # deadline at or after the window end: the contract accepts it, so the server warns instead of refusing (tenth pass)
    late = tools.prepare_signature_request("jobboard", "step_in_reaccept", job,
                                           {"deadline": q["deadline"] + 1})
    assert late["ok"] and late.get("warnings")
    # deadline in the past
    assert not tools.prepare_signature_request("jobboard", "step_in_reaccept", job,
                                               {"deadline": now(tools) - 1})["ok"]
    # missing sender
    c = tools.check_signature("jobboard", "step_in_reaccept", job, good, p, td, None)
    assert not c["ok"] and "from_address" in c["refused"][0]
    # verify only
    c = tools.check_signature("jobboard", "step_in_reaccept", job, good, p, td, None, prepare=False)
    assert c["ok"] and c["verified"] and "unsigned_transaction" not in c
    # wrong kind for template
    assert not tools.prepare_signature_request("split", "step_in_reaccept", job)["ok"]
    assert not tools.prepare_signature_request("escrow", "step_in_reaccept", job)["ok"]


def test_step_in_reaccept_expired_deadline(tools, acct, dep):
    job = step_in_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {"deadline": now(tools) + 60})
    assert q["ok"], q["refused"]
    sg = sign(acct, "payee2", q["typed_data"])
    H.increase_time(120)
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sg, q["request"]["params"], None, acct["outsider"])
    assert not c["ok"] and "unsigned_transaction" not in c


def test_step_in_reaccept_before_step_in(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    assert not q["ok"] and "AwaitReaccept" in q["refused"][0]
    assert not tools.prepare_signature_request("jobboard", "step_in_reaccept", 999999)["ok"]


# ------------------------------------------------------------------ ERC-1271
def split_with_contract_payee(tools, acct, payee):
    did, _ = new_deal(tools, "split", split_terms(tools, acct, payees=[payee, acct["payee2"]]), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": payee})
    assert q["ok"], q["refused"]
    return did, q


def test_erc1271_valid_signature_end_to_end(tools, acct, dep, mocks):
    did, q = split_with_contract_payee(tools, acct, mocks["wallet"])
    c = tools.check_signature("split", "split_accept", did, wallet_sig(acct), q["request"]["params"], q["typed_data"],
                              acct["outsider"])
    tx = check_unsigned(c, dep["split"]["address"])
    chk = c["signature_checks"][0]
    assert chk["method"] == "erc1271" and chk["matches"] is True
    fn, a = decode(tools, "split", tx["data"])
    assert fn == "acceptWithSignature" and bytes(a["sig"] if "sig" in a else list(a.values())[-1]).hex() == wallet_sig(acct)[2:]
    send(c)


def test_erc1271_invalid_signatures_refused(tools, acct, dep, mocks):
    did, q = split_with_contract_payee(tools, acct, mocks["wallet"])
    p = q["request"]["params"]
    bad_sigs = ["0x", "0x1234", "0x" + "00" * 65, wallet_sig(acct) + "00", "0x" + acct["payee2"][2:].lower() + TAG,
                sign(acct, "provider", q["typed_data"]), "0x" + "ab" * 300]
    for s in bad_sigs:
        c = tools.check_signature("split", "split_accept", did, s, p, q["typed_data"], acct["outsider"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c, s
        assert c["signature_checks"][0]["method"] == "erc1271"
    # odd-length or non-hex
    for s in ("0x123", "0xzz", "abcd", 5):
        c = tools.check_signature("split", "split_accept", did, s, p, q["typed_data"], acct["outsider"])
        assert not c["ok"] and "unsigned_transaction" not in c


def test_erc1271_long_signature_supported(tools, acct, dep, mocks):
    # the mock only accepts its exact 52-byte signature; a long one is well formed and reaches the wallet check
    did, q = split_with_contract_payee(tools, acct, mocks["wallet"])
    c = tools.check_signature("split", "split_accept", did, "0x" + "cd" * 2000, q["request"]["params"], None,
                              acct["outsider"])
    assert not c["ok"] and c["signature_checks"][0]["method"] == "erc1271"


def test_erc1271_reverting_and_junk_contracts_refused(tools, acct, dep, mocks):
    for key, why in (("reverting", "reverted"), ("junk", "magic value")):
        did, q = split_with_contract_payee(tools, acct, mocks[key])
        for s in (wallet_sig(acct), "0x", sign(acct, "provider", q["typed_data"])):
            c = tools.check_signature("split", "split_accept", did, s, q["request"]["params"], None, acct["outsider"])
            assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
            assert why in c["refused"][0], c["refused"]


def test_erc1271_other_flows_mutual_settle_mixed_signers(tools, acct, dep, mocks):
    # buyer and payee2 are normal accounts, payee1 is a contract wallet
    w = mocks["wallet"]
    did, th = new_deal(tools, "split", split_terms(tools, acct, payees=[w, acct["payee2"]]), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": w})
    send(tools.check_signature("split", "split_accept", did, wallet_sig(acct), q["request"]["params"], None,
                               acct["outsider"]))
    send(tools.prepare_action("split", "accept", acct["payee2"], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    assert q["ok"], q["refused"]
    bs = sign(acct, "buyer", q["typed_data"])
    p2 = sign(acct, "payee2", q["typed_data"])
    c = tools.check_signature("split", "mutual_settle", did, [bs, "0x00", p2], q["request"]["params"], None,
                              acct["outsider"])
    assert not c["ok"] and c["verified"] is False
    c = tools.check_signature("split", "mutual_settle", did, [bs, wallet_sig(acct), p2], q["request"]["params"], None,
                              acct["outsider"])
    assert c["ok"], c["refused"]
    assert [x["method"] for x in c["signature_checks"]] == ["eoa_recover", "erc1271", "eoa_recover"]
    send(c)
    assert state(tools, "split", did) == "CompletedMutual"


def test_eoa_rules_unchanged(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["provider"]})
    p = q["request"]["params"]
    good = sign(acct, "provider", q["typed_data"])
    for s in ("0x", "0x1234", good + "00", "0x" + good[2:130] + "00"):
        c = tools.check_signature("split", "split_accept", did, s, p, None, acct["outsider"])
        assert not c["ok"] and "unsigned_transaction" not in c
    c = tools.check_signature("split", "split_accept", did, good, p, None, acct["outsider"])
    assert c["ok"] and c["signature_checks"][0]["method"] == "eoa_recover"


def test_server_still_has_no_signing_path():
    for fn in ("signing_check.py", "tools.py", "server.py"):
        tree = ast.parse(open(os.path.join(ROOT, "onchain_mcp", fn)).read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert name not in ("sign_message", "sign_typed_data", "sign_transaction", "signTransaction",
                                    "unsafe_sign_hash", "eth_sendTransaction", "eth_sendRawTransaction")
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("key", "privateKey", "private_key")
