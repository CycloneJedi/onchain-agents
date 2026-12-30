"""Sixth pass tests: JobBoard arbiter_accept action, step_in_fund on a job with no arbiter, and an
EIP-7702-style delegated account. Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data with
anvil's unlocked dev accounts. No private key is read, stored or printed."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "mocks"))

import harness as H  # noqa: E402
import deploy_helper as D  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402
from test_third_pass import H32, now, send, state, check_unsigned, decode, new_deal, split_terms  # noqa: E402
import test_fifth_pass as F  # noqa: E402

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


def jb(dep):
    return dep["jobboard"]["address"]


# ------------------------------------------------------------------ arbiter_accept action
def test_arbiter_accept_end_to_end(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job, "bid_id": 2})
    tx = check_unsigned(r, jb(dep))
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "arbiterAccept" and a["jobId"] == job and a["bidId"] == 2
    assert r["simulation"]["success"] is True
    send(r)
    # the arbiter signature is no longer needed for fundBid
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert [s["role"] for s in q["expected_signers"]] == ["step_in_bidder"]
    # accepting again is refused
    again = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job, "bid_id": 2})
    assert not again["ok"] and "already accepted" in again["refused"][0]


def test_arbiter_accept_rejections(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    for who in ("buyer", "provider", "payee2", "outsider"):
        r = tools.prepare_action("jobboard", "arbiter_accept", acct[who], {"job_id": job, "bid_id": 2})
        assert not r["ok"] and "only be sent by the job's arbiter" in r["refused"][0]
        assert "unsigned_transaction" not in r or r.get("simulation", {}).get("success") is not True
    # unknown bid
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job, "bid_id": 99})
    assert not r["ok"] and "not found" in r["refused"][0]
    # unknown job
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": 999999, "bid_id": 1})
    assert not r["ok"] and "not found" in r["refused"][0]
    # missing bid_id
    assert not tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job})["ok"]
    # job with no arbiter
    for who in ("provider", "payee2"):
        send(tools.prepare_approval(acct[who], dep["jobboard"]["escrow"], 1_000000, template="jobboard"))
    job2 = F.make_job(tools, acct, dep, arbiter=None)
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job2, "bid_id": 2})
    assert not r["ok"] and "names no arbiter" in r["refused"][0]


def test_arbiter_accept_unrevealed_bid(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    from web3 import Web3
    j = tools.get_deal_status("jobboard", job)
    offer = j["reveal_end"] + 20000
    deadline = now(tools) + 4 * 86400
    salt = "0x" + "22" * 32
    ch = tools.call("jobboard", jb(dep), "commitHashOf", job, Web3.to_checksum_address(acct["provider"]), 70_000000,
                    deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
    send(tools.prepare_action("jobboard", "commit", acct["provider"], {"job_id": job, "commit_hash": "0x" + ch.hex()}))
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job, "bid_id": 1})
    assert not r["ok"] and "not revealed" in r["refused"][0]


def test_arbiter_accept_closed_job(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    send(tools.prepare_action("jobboard", "cancel_job", acct["buyer"], {"job_id": job}))
    r = tools.prepare_action("jobboard", "arbiter_accept", acct["arbiter"], {"job_id": job, "bid_id": 1})
    assert not r["ok"] and "needs the job Open" in r["refused"][0]


# ------------------------------------------------------------------ step_in_fund with no arbiter (commit bond)
def no_arbiter_job(tools, acct, dep):
    for who in ("provider", "payee2"):
        send(tools.prepare_approval(acct[who], dep["jobboard"]["escrow"], 1_000000, template="jobboard"))
    return F.make_job(tools, acct, dep, arbiter=None)


def test_step_in_fund_no_arbiter_end_to_end(tools, acct, dep):
    job = no_arbiter_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert [s["role"] for s in q["expected_signers"]] == ["step_in_bidder"]
    assert q["expected_signers"][0]["address"].lower() == acct["payee2"].lower()
    assert q["arbiter_signature_needed"] is False and len(q["signature_requests"]) == 1
    assert q["signature_requests"][0]["typed_data"]["primaryType"] == "StepInAcceptance"
    sigs = F.sign_all(acct, q)
    assert len(sigs) == 1
    F.approve(tools, acct, dep, q["bid_price"])
    # a non-buyer cannot get the transaction
    c = tools.check_signature("jobboard", "step_in_fund", job, sigs, q["request"]["params"], F.tds(q), acct["outsider"])
    assert not c["ok"] and "only be sent by the buyer" in c["refused"][0]
    c = tools.check_signature("jobboard", "step_in_fund", job, sigs, q["request"]["params"], F.tds(q), acct["buyer"])
    tx = check_unsigned(c, jb(dep))
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "fundBid" and a["bidId"] == 2 and bytes(a["arbiterSig"]) == b""
    assert tx["from"].lower() == acct["buyer"].lower()
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_step_in_fund_no_arbiter_rejections(tools, acct, dep):
    job = no_arbiter_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    p = q["request"]["params"]
    good = F.sign_all(acct, q)[0]
    # wrong signer
    wrong = H.rpc("eth_signTypedData_v4", [acct["provider"], json.dumps(q["typed_data"])])
    c = tools.check_signature("jobboard", "step_in_fund", job, [wrong], p, None, acct["buyer"])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # two signatures when only one is needed
    c = tools.check_signature("jobboard", "step_in_fund", job, [good, good], p, None, acct["buyer"])
    assert not c["ok"] and "list of 1" in c["refused"][0]
    # malformed
    assert not tools.check_signature("jobboard", "step_in_fund", job, ["0x1234"], p, None, acct["buyer"])["ok"]
    # wrong chain in supplied typed data
    w = json.loads(json.dumps(q["typed_data"]))
    w["domain"]["chainId"] = 84532
    c = tools.check_signature("jobboard", "step_in_fund", job, [good], p, w, acct["buyer"])
    assert not c["ok"] and "wrong chain" in c["refused"][0]
    # passed bid, missing bid id
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 1})["ok"]
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", job, {})["ok"]
    # expired deadline
    q2 = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2, "deadline": now(tools) + 60})
    assert q2["ok"], q2["refused"]
    s2 = F.sign_all(acct, q2)
    H.increase_time(120)
    c = tools.check_signature("jobboard", "step_in_fund", job, s2, q2["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "passed" in c["refused"][0]


# ------------------------------------------------------------------ EIP-7702-style delegated account
def test_delegated_account_checked_as_contract_wallet(tools, acct, dep):
    """A delegated account has code 0xef0100 || implementation. The check treats it as a contract wallet and
    calls isValidSignature on it, which runs the implementation's code. Local only, via anvil_setCode."""
    impl = D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + TAG)
    delegated = H.rpc("eth_accounts")[8]
    H.rpc("anvil_setCode", [delegated, "0xef0100" + impl[2:].lower()])
    try:
        assert H.rpc("eth_getCode", [delegated, "latest"]).lower().startswith("0xef0100")
        did, _ = new_deal(tools, "split", split_terms(tools, acct, payees=[delegated, acct["payee2"]]), acct["buyer"])
        q = tools.prepare_signature_request("split", "split_accept", did, {"signer": delegated})
        assert q["ok"], q["refused"]
        good = "0x" + acct["provider"][2:].lower() + TAG
        bad = tools.check_signature("split", "split_accept", did, "0x1234", q["request"]["params"], None, acct["outsider"])
        assert not bad["ok"] and bad["signature_checks"][0]["method"] == "erc1271"
        c = tools.check_signature("split", "split_accept", did, good, q["request"]["params"], q["typed_data"],
                                  acct["outsider"])
        assert c["ok"], c["refused"]
        assert c["signature_checks"][0]["method"] == "erc1271"
        send(c)
    finally:
        H.rpc("anvil_setCode", [delegated, "0x"])
