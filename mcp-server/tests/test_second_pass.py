"""Second pass tests: less common actions, malformed, oversized and zero-value inputs, key-material checks,
regression tests for the adversarial review fixes, the JobBoard escrow pin, and the local HTTP guard.
Local anvil on 127.0.0.1:8641 only. The test harness (not the server) broadcasts with unlocked dev accounts."""
import asyncio
import io
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import harness as H  # noqa: E402
from onchain_mcp.chain import Allowlist, Refused  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402

H32 = "0x" + "11" * 32
UNKNOWN = "0x000000000000000000000000000000000000dEaD"
DAY = 86400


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


def now(tools):
    return tools.rpc.block_timestamp()


def cs(a):
    from web3 import Web3
    return Web3.to_checksum_address(a)


def send_ok(r):
    assert r["ok"], r["refused"]
    rc = H.send_unsigned(r["unsigned_transaction"])
    assert rc["status"] == "0x1"
    return rc


def ids(r):
    rd = r["simulation"]["return_data"]
    return int(rd[2:66], 16), "0x" + rd[66:130]


def decode(tools, name, data):
    fn, args = tools.contracts[name].decode_function_input(data)
    return fn.fn_name, args


def check_tx(r, to, chain=31337):
    assert r["ok"], r["refused"]
    tx = r["unsigned_transaction"]
    assert tx["to"].lower() == to.lower()
    assert tx["chainId"] == chain and tx["value"] == "0x0"
    assert r["signed"] is False and r["sent"] is False
    assert r["decoded"]["canonical"] is True
    return tx


# ------------------------------------------------------------------ deal builders
def escrow_terms(tools, acct, **kw):
    t = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 100_000000, "terms_doc_hash": H32,
         "spec_hash": H32, "delivery_deadline": now(tools) + 3 * DAY}
    t.update(kw)
    return t


def new_escrow(tools, acct, template="escrow", fund=False, deliver=False, dep=None, **kw):
    r = tools.prepare_create_deal(template, escrow_terms(tools, acct, **kw), acct["buyer"])
    send_ok(r)
    did, th = ids(r)
    if fund or deliver:
        send_ok(tools.prepare_action(template, "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": th}))
        send_ok(tools.prepare_approval(acct["buyer"], dep[template]["address"], kw.get("price", 100_000000)))
        send_ok(tools.prepare_action(template, "fund", acct["buyer"], {"deal_id": did}))
    if deliver:
        H.increase_time(7200)
        args = {"deal_id": did, "deliverable_hash": H32, "spec_hash_echo": H32}
        if template == "milestone":
            args["index"] = 0
        send_ok(tools.prepare_action(template, "deliver", acct["provider"], args))
    return did, th


def milestone_terms(tools, acct, **kw):
    n = now(tools)
    t = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 90_000000, "terms_doc_hash": H32,
         "milestones": [{"amount": 30_000000, "spec_hash": H32, "deadline": n + 2 * DAY},
                        {"amount": 60_000000, "spec_hash": H32, "deadline": n + 4 * DAY}]}
    t.update(kw)
    return t


def new_milestone(tools, acct, dep, fund=False, deliver=False):
    r = tools.prepare_create_deal("milestone", milestone_terms(tools, acct), acct["buyer"])
    send_ok(r)
    did, th = ids(r)
    if fund or deliver:
        send_ok(tools.prepare_action("milestone", "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": th}))
        send_ok(tools.prepare_approval(acct["buyer"], dep["milestone"]["address"], 90_000000))
        send_ok(tools.prepare_action("milestone", "fund", acct["buyer"], {"deal_id": did}))
    if deliver:
        H.increase_time(7200)
        send_ok(tools.prepare_action("milestone", "deliver", acct["provider"],
                                     {"deal_id": did, "index": 0, "deliverable_hash": H32, "spec_hash_echo": H32}))
    return did, th


def split_terms(tools, acct, **kw):
    t = {"buyer": acct["buyer"], "price": 100_000000, "payees": [acct["provider"], acct["payee2"]],
         "share_bps": [6000, 4000], "delivery_deadline": now(tools) + 5 * DAY, "terms_doc_hash": H32, "spec_hash": H32}
    t.update(kw)
    return t


def new_split(tools, acct, dep, fund=False, deliver=False, **kw):
    r = tools.prepare_create_deal("split", split_terms(tools, acct, **kw), acct["buyer"])
    send_ok(r)
    did, th = ids(r)
    if fund or deliver:
        for who in ("provider", "payee2"):
            send_ok(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
        send_ok(tools.prepare_approval(acct["buyer"], dep["split"]["address"], kw.get("price", 100_000000)))
        send_ok(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    if deliver:
        H.increase_time(7200)
        send_ok(tools.prepare_action("split", "deliver", acct["provider"],
                                     {"deal_id": did, "deliverable_hash": H32, "spec_echo": H32}))
    return did, th


def arbiter_accepts_split(tools, acct, dep, did, th):
    """TEST FIXTURE: the split arbiter accepts the terms by calling the contract directly (unlocked dev account).
    The server has no arbiter_accept action yet."""
    data = tools.contracts["split"].encode_abi("arbiterAccept", args=[did, bytes.fromhex(th[2:]), b""])
    rc = H.send_unsigned({"from": acct["arbiter"], "to": dep["split"]["address"], "data": data})
    assert rc["status"] == "0x1"


def state(tools, tpl, did, escrow=False):
    return tools.get_deal_status(tpl, did, escrow=escrow)["state_name"]


# ------------------------------------------------------------------ less common escrow actions
def test_escrow_cancel_before_funding(tools, acct, dep):
    did, _ = new_escrow(tools, acct)
    tx = check_tx(tools.prepare_action("escrow", "cancel_before_funding", acct["provider"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"]) == ("cancelBeforeFunding", {"id": did})
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) == "Cancelled"


def test_escrow_claim_after_review(tools, acct, dep):
    did, _ = new_escrow(tools, acct, dep=dep, fund=True, deliver=True)
    early = tools.prepare_action("escrow", "claim_after_review", acct["provider"], {"deal_id": did})
    assert not early["ok"] and "ReviewWindowOpen" in early["refused"][0]
    H.increase_time(DAY + 7200)
    tx = check_tx(tools.prepare_action("escrow", "claim_after_review", acct["provider"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "claimMilestoneAfterReview"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) == "Completed"


def test_escrow_dispute_and_arbiter_ruling(tools, acct, dep):
    did, _ = new_escrow(tools, acct, dep=dep, fund=True, deliver=True, arbiter=acct["arbiter"])
    tx = check_tx(tools.prepare_action("escrow", "open_dispute", acct["buyer"], {"deal_id": did, "reason_hash": H32}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "openDispute"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) == "Disputed"
    tx = check_tx(tools.prepare_action("escrow", "resolve_dispute", acct["arbiter"],
                                       {"deal_id": did, "provider_gross": 40_000000, "ruling_hash": H32}),
                  dep["escrow"]["address"])
    fn, a = decode(tools, "escrow", tx["data"])
    assert fn == "resolveDispute" and a["providerGross"] == 40_000000
    send_ok({"ok": True, "unsigned_transaction": tx})
    st = tools.get_deal_status("escrow", did)
    assert st["state_name"] in ("Completed", "Refunded", "SplitProviderMinority"), st["state_name"]
    assert st["paid_to_provider"] == 40_000000 - 40_000000 * 10 // 10000


def test_escrow_dispute_timeout(tools, acct, dep):
    did, _ = new_escrow(tools, acct, dep=dep, fund=True, deliver=True, arbiter=acct["arbiter"])
    send_ok(tools.prepare_action("escrow", "open_dispute", acct["provider"], {"deal_id": did, "reason_hash": H32}))
    early = tools.prepare_action("escrow", "resolve_dispute_by_timeout", acct["outsider"], {"deal_id": did})
    assert not early["ok"] and "DisputeTimeoutNotReached" in early["refused"][0]
    H.increase_time(31 * DAY)
    tx = check_tx(tools.prepare_action("escrow", "resolve_dispute_by_timeout", acct["outsider"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "resolveDisputeByTimeout"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) in ("Refunded", "Completed", "SplitProviderMinority")


def test_escrow_refund_after_deadline(tools, acct, dep):
    did, _ = new_escrow(tools, acct, dep=dep, fund=True)
    early = tools.prepare_action("escrow", "refund_after_deadline", acct["buyer"], {"deal_id": did})
    assert not early["ok"] and "DeadlineNotPassed" in early["refused"][0]
    H.increase_time(4 * DAY)
    tx = check_tx(tools.prepare_action("escrow", "refund_after_deadline", acct["outsider"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "refundAfterDeadline"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) == "Refunded"
    send_ok(tools.prepare_action("escrow", "withdraw", acct["buyer"], {}))


def test_escrow_mutual_cancel_request_and_revoke(tools, acct, dep):
    did, _ = new_escrow(tools, acct, dep=dep, fund=True)
    tx = check_tx(tools.prepare_action("escrow", "request_mutual_cancel", acct["buyer"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "requestMutualCancel"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "escrow", did) == "Funded"
    tx = check_tx(tools.prepare_action("escrow", "revoke_mutual_cancel", acct["buyer"], {"deal_id": did}),
                  dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[0] == "revokeMutualCancel"
    send_ok({"ok": True, "unsigned_transaction": tx})
    send_ok(tools.prepare_action("escrow", "request_mutual_cancel", acct["buyer"], {"deal_id": did}))
    send_ok(tools.prepare_action("escrow", "request_mutual_cancel", acct["provider"], {"deal_id": did}))
    assert state(tools, "escrow", did) == "MutuallyCancelled"


# ------------------------------------------------------------------ less common milestone actions
def test_milestone_dispute_and_ruling_by_index(tools, acct, dep):
    did, _ = new_milestone(tools, acct, dep, deliver=True)
    tx = check_tx(tools.prepare_action("milestone", "open_dispute", acct["buyer"],
                                       {"deal_id": did, "index": 0, "reason_hash": H32}), dep["milestone"]["address"])
    fn, a = decode(tools, "milestone", tx["data"])
    assert fn == "openDispute" and a["index"] == 0
    send_ok({"ok": True, "unsigned_transaction": tx})


def test_milestone_claim_after_review_and_second_milestone(tools, acct, dep):
    did, _ = new_milestone(tools, acct, dep, deliver=True)
    H.increase_time(DAY + 7200)
    tx = check_tx(tools.prepare_action("milestone", "claim_after_review", acct["provider"], {"deal_id": did, "index": 0}),
                  dep["milestone"]["address"])
    assert decode(tools, "milestone", tx["data"])[0] == "claimMilestoneAfterReview"
    send_ok({"ok": True, "unsigned_transaction": tx})
    st = tools.get_deal_status("milestone", did)
    assert st["current_milestone"] == 1 and st["released"] == 30_000000
    send_ok(tools.prepare_action("milestone", "deliver", acct["provider"],
                                 {"deal_id": did, "index": 1, "deliverable_hash": H32, "spec_hash_echo": H32}))
    send_ok(tools.prepare_action("milestone", "release", acct["buyer"], {"deal_id": did, "index": 1}))
    assert state(tools, "milestone", did) == "Completed"


def test_milestone_refund_after_deadline_by_index(tools, acct, dep):
    did, _ = new_milestone(tools, acct, dep, fund=True)
    H.increase_time(3 * DAY)
    tx = check_tx(tools.prepare_action("milestone", "refund_after_deadline", acct["buyer"], {"deal_id": did, "index": 0}),
                  dep["milestone"]["address"])
    assert decode(tools, "milestone", tx["data"])[0] == "refundAfterDeadline"
    send_ok({"ok": True, "unsigned_transaction": tx})


def test_milestone_cancel_and_mutual_cancel(tools, acct, dep):
    did, _ = new_milestone(tools, acct, dep)
    send_ok(tools.prepare_action("milestone", "cancel_before_funding", acct["buyer"], {"deal_id": did}))
    assert state(tools, "milestone", did) == "Cancelled"
    did, _ = new_milestone(tools, acct, dep, fund=True)
    send_ok(tools.prepare_action("milestone", "request_mutual_cancel", acct["provider"], {"deal_id": did}))
    send_ok(tools.prepare_action("milestone", "revoke_mutual_cancel", acct["provider"], {"deal_id": did}))
    send_ok(tools.prepare_action("milestone", "request_mutual_cancel", acct["provider"], {"deal_id": did}))
    send_ok(tools.prepare_action("milestone", "request_mutual_cancel", acct["buyer"], {"deal_id": did}))
    assert state(tools, "milestone", did) == "MutuallyCancelled"


# ------------------------------------------------------------------ less common split actions
def test_split_cancel_unfunded(tools, acct, dep):
    did, _ = new_split(tools, acct, dep)
    tx = check_tx(tools.prepare_action("split", "cancel_unfunded", acct["buyer"], {"deal_id": did}), dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "cancelUnfunded"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) in ("Withdrawn", "Cancelled")


def test_split_expire(tools, acct, dep):
    did, _ = new_split(tools, acct, dep, offer_expiry=now(tools) + 2 * 3600)
    early = tools.prepare_action("split", "expire", acct["outsider"], {"deal_id": did})
    assert not early["ok"]
    H.increase_time(3 * 3600)
    tx = check_tx(tools.prepare_action("split", "expire", acct["outsider"], {"deal_id": did}), dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "expire"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) == "Expired"


def test_split_release_after_review(tools, acct, dep):
    did, _ = new_split(tools, acct, dep, deliver=True)
    early = tools.prepare_action("split", "release_after_review", acct["outsider"], {"deal_id": did})
    assert not early["ok"] and "ReviewWindowOpen" in early["refused"][0]
    H.increase_time(DAY + 7200)
    tx = check_tx(tools.prepare_action("split", "release_after_review", acct["outsider"], {"deal_id": did}),
                  dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "releaseAfterReview"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) == "Released"


def test_split_refund_after_deadline(tools, acct, dep):
    did, _ = new_split(tools, acct, dep, fund=True)
    H.increase_time(6 * DAY)
    tx = check_tx(tools.prepare_action("split", "refund_after_deadline", acct["outsider"], {"deal_id": did}),
                  dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "refundAfterDeadline"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) == "Refunded"


def test_split_dispute_and_arbiter_rule(tools, acct, dep):
    did, th = new_split(tools, acct, dep, arbiter=acct["arbiter"])
    for who in ("provider", "payee2"):
        send_ok(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
    arbiter_accepts_split(tools, acct, dep, did, th)
    send_ok(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send_ok(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    H.increase_time(7200)
    send_ok(tools.prepare_action("split", "deliver", acct["provider"],
                                 {"deal_id": did, "deliverable_hash": H32, "spec_echo": H32}))
    tx = check_tx(tools.prepare_action("split", "dispute", acct["buyer"], {"deal_id": did, "reason_hash": H32}),
                  dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "dispute"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) == "Disputed"
    tx = check_tx(tools.prepare_action("split", "arbiter_rule", acct["arbiter"],
                                       {"deal_id": did, "provider_bps": 5000, "ruling_hash": H32}), dep["split"]["address"])
    fn, a = decode(tools, "split", tx["data"])
    assert fn == "arbiterRule" and a["providerBps"] == 5000
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) not in ("Disputed", "Delivered")


def test_split_dispute_timeout_fallback(tools, acct, dep):
    did, th = new_split(tools, acct, dep, arbiter=acct["arbiter"])
    for who in ("provider", "payee2"):
        send_ok(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
    arbiter_accepts_split(tools, acct, dep, did, th)
    send_ok(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send_ok(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    H.increase_time(7200)
    send_ok(tools.prepare_action("split", "deliver", acct["provider"],
                                 {"deal_id": did, "deliverable_hash": H32, "spec_echo": H32}))
    send_ok(tools.prepare_action("split", "dispute", acct["buyer"], {"deal_id": did, "reason_hash": H32}))
    early = tools.prepare_action("split", "timeout_fallback", acct["outsider"], {"deal_id": did})
    assert not early["ok"]
    H.increase_time(31 * DAY)
    tx = check_tx(tools.prepare_action("split", "timeout_fallback", acct["outsider"], {"deal_id": did}),
                  dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "timeoutFallback"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "split", did) != "Disputed"


# ------------------------------------------------------------------ less common JobBoard actions
def post_job(tools, acct, **kw):
    t = {"budget": 100_000000, "bond": 5_000000, "terms_doc_hash": H32, "spec_hash": H32}
    t.update(kw)
    r = tools.prepare_create_deal("jobboard", t, acct["buyer"])
    send_ok(r)
    return int(r["simulation"]["return_data"], 16), r


def test_jobboard_cancel_job(tools, acct, dep):
    job, _ = post_job(tools, acct)
    tx = check_tx(tools.prepare_action("jobboard", "cancel_job", acct["buyer"], {"job_id": job}), dep["jobboard"]["address"])
    assert decode(tools, "jobboard", tx["data"])[0] == "cancelJob"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job) == "Cancelled"


def commit_bid(tools, acct, dep, job, salt="0x" + "22" * 32):
    from web3 import Web3
    price, deadline, offer = 80_000000, now(tools) + 4 * DAY, tools.get_deal_status("jobboard", job)["reveal_end"] + 7200
    ch = tools.call("jobboard", dep["jobboard"]["address"], "commitHashOf", job, Web3.to_checksum_address(acct["provider"]),
                    price, deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
    send_ok(tools.prepare_approval(acct["provider"], dep["jobboard"]["escrow"], 5_000000, template="jobboard"))
    send_ok(tools.prepare_action("jobboard", "commit", acct["provider"], {"job_id": job, "commit_hash": "0x" + ch.hex()}))
    return price, deadline, offer, salt


def test_jobboard_withdraw_bid(tools, acct, dep):
    job, _ = post_job(tools, acct)
    price, deadline, offer, salt = commit_bid(tools, acct, dep, job)
    H.increase_time(7300)
    send_ok(tools.prepare_action("jobboard", "reveal", acct["provider"],
                                 {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                                  "bid_doc_hash": H32, "salt": salt, "hint": 0}))
    r = tools.prepare_action("jobboard", "withdraw_bid", acct["provider"], {"job_id": job})
    tx = check_tx(r, dep["jobboard"]["address"])
    assert decode(tools, "jobboard", tx["data"])[0] == "withdrawBid"
    send_ok(r)


def test_jobboard_finalize_no_award(tools, acct, dep):
    job, _ = post_job(tools, acct)
    early = tools.prepare_action("jobboard", "finalize_no_award", acct["outsider"], {"job_id": job})
    assert not early["ok"]
    H.increase_time(6 * 3600)
    send_ok(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    H.increase_time(2 * 3600)
    tx = check_tx(tools.prepare_action("jobboard", "finalize_no_award", acct["outsider"], {"job_id": job}),
                  dep["jobboard"]["address"])
    assert decode(tools, "jobboard", tx["data"])[0] == "finalizeNoAward"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job) == "NoAward"


def test_jobboard_qualified_posting(tools, acct, dep):
    job, r = post_job(tools, acct, qualified=True)
    tx = check_tx(r, dep["jobboard"]["address"])
    assert decode(tools, "jobboard", tx["data"])[0] == "postQualifiedJob"
    assert state(tools, "jobboard", job) == "Open"
    job2, r2 = post_job(tools, acct)
    assert decode(tools, "jobboard", r2["unsigned_transaction"]["data"])[0] == "postJob"


def funded_jobboard_deal(tools, acct, dep):
    job, _ = post_job(tools, acct)
    price, deadline, offer, salt = commit_bid(tools, acct, dep, job)
    H.increase_time(7300)
    send_ok(tools.prepare_action("jobboard", "reveal", acct["provider"],
                                 {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                                  "bid_doc_hash": H32, "salt": salt, "hint": 0}))
    H.increase_time(7300)
    send_ok(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    bid = tools.call("jobboard", dep["jobboard"]["address"], "getBid", job, 1)[0]
    names = [c["name"] for c in tools.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    th = "0x" + bid[names.index("termsHash")].hex()
    send_ok(tools.prepare_approval(acct["buyer"], dep["jobboard"]["escrow"], price, template="jobboard"))
    send_ok(tools.prepare_action("jobboard", "fund", acct["buyer"], {"job_id": job, "expected_terms_hash": th, "arbiter_sig": "0x"}))
    assert state(tools, "jobboard", job) == "Funded"
    return job, price


def test_jobboard_escrow_claim_after_review(tools, acct, dep):
    job, _ = funded_jobboard_deal(tools, acct, dep)
    H.increase_time(7200)
    send_ok(tools.prepare_action("jobboard", "deliver", acct["provider"], {"deal_id": job, "deliverable_hash": H32}, escrow=True))
    early = tools.prepare_action("jobboard", "escrow_claim_after_review", acct["provider"], {"deal_id": job})
    assert not early["ok"] and "ReviewWindowOpen" in early["refused"][0]
    H.increase_time(2 * DAY)
    tx = check_tx(tools.prepare_action("jobboard", "escrow_claim_after_review", acct["provider"], {"deal_id": job}),
                  dep["jobboard"]["escrow"])
    assert decode(tools, "jobboard_escrow", tx["data"])[0] == "claimAfterReview"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job, escrow=True) == "Completed"


def test_jobboard_escrow_refund_after_deadline(tools, acct, dep):
    job, _ = funded_jobboard_deal(tools, acct, dep)
    early = tools.prepare_action("jobboard", "escrow_refund_after_deadline", acct["buyer"], {"deal_id": job})
    assert not early["ok"]
    H.increase_time(6 * DAY)
    tx = check_tx(tools.prepare_action("jobboard", "escrow_refund_after_deadline", acct["buyer"], {"deal_id": job}),
                  dep["jobboard"]["escrow"])
    assert decode(tools, "jobboard_escrow", tx["data"])[0] == "refundAfterDeadline"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job, escrow=True) == "Refunded"


def test_jobboard_escrow_dispute_and_timeout(tools, acct, dep):
    job, _ = funded_jobboard_deal(tools, acct, dep)
    H.increase_time(7200)
    send_ok(tools.prepare_action("jobboard", "deliver", acct["provider"], {"deal_id": job, "deliverable_hash": H32}, escrow=True))
    # opening a dispute posts a dispute bond in the test currency, so approve it first
    send_ok(tools.prepare_approval(acct["buyer"], dep["jobboard"]["escrow"], 40_000000, template="jobboard"))
    tx = check_tx(tools.prepare_action("jobboard", "escrow_open_dispute", acct["buyer"], {"deal_id": job, "reason_hash": H32}),
                  dep["jobboard"]["escrow"])
    assert decode(tools, "jobboard_escrow", tx["data"])[0] == "openDispute"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job, escrow=True) == "Disputed"
    early = tools.prepare_action("jobboard", "escrow_resolve_by_timeout", acct["outsider"], {"deal_id": job})
    assert not early["ok"]
    H.increase_time(31 * DAY)
    tx = check_tx(tools.prepare_action("jobboard", "escrow_resolve_by_timeout", acct["outsider"], {"deal_id": job}),
                  dep["jobboard"]["escrow"])
    assert decode(tools, "jobboard_escrow", tx["data"])[0] == "resolveByTimeout"
    send_ok({"ok": True, "unsigned_transaction": tx})
    assert state(tools, "jobboard", job, escrow=True) != "Disputed"


# ------------------------------------------------------------------ regression: adversarial review fixes
def prepared_propose(tools, acct):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"])
    assert r["ok"], r["refused"]
    return r["unsigned_transaction"]


def sim(tools, to, data, sender, **extra):
    tx = {"from": sender, "to": to, "data": data, "value": "0x0", "chainId": 31337}
    tx.update(extra)
    return tools.simulate_tx(tx)


def test_simulate_refuses_token_transfer(tools, acct, dep):
    data = tools.contracts["erc20"].encode_abi("transfer", args=[cs(acct["outsider"]), 1000])
    s = sim(tools, dep["mockUSDC"], data, acct["buyer"])
    assert not s["ok"] and "not a deal function" in s["refused"][0]
    e = tools.explain_deal(unsigned_transaction={"from": acct["buyer"], "to": dep["mockUSDC"], "data": data, "chainId": 31337})
    assert not e["ok"]


def test_simulate_refuses_token_transfer_from(tools, acct, dep):
    data = tools.contracts["erc20"].encode_abi("transferFrom", args=[cs(acct["buyer"]), cs(acct["outsider"]), 1000])
    assert not sim(tools, dep["mockUSDC"], data, acct["buyer"])["ok"]


def test_simulate_refuses_unlimited_and_foreign_approvals(tools, acct, dep):
    data = tools.contracts["erc20"].encode_abi("approve", args=[cs(dep["escrow"]["address"]), 2**256 - 1])
    s = sim(tools, dep["mockUSDC"], data, acct["buyer"])
    assert not s["ok"] and "unlimited" in s["refused"][0]
    data = tools.contracts["erc20"].encode_abi("approve", args=[cs(acct["outsider"]), 1000])
    s = sim(tools, dep["mockUSDC"], data, acct["buyer"])
    assert not s["ok"] and "not a pinned" in s["refused"][0]
    data = tools.contracts["erc20"].encode_abi("approve", args=[cs(dep["escrow"]["address"]), 1000])
    assert sim(tools, dep["mockUSDC"], data, acct["buyer"])["ok"]


@pytest.mark.parametrize("fn", ["pause", "unpause", "renounceOwnership", "acceptOwnership"])
def test_simulate_refuses_admin_functions(tools, acct, dep, fn):
    data = tools.contracts["escrow"].encode_abi(fn, args=[])
    s = sim(tools, dep["escrow"]["address"], data, acct["deployer"])
    assert not s["ok"] and "not a deal function" in s["refused"][0]


def test_simulate_refuses_owner_transfer_and_token_listing(tools, acct, dep):
    data = tools.contracts["escrow"].encode_abi("transferOwnership", args=[cs(acct["outsider"])])
    assert not sim(tools, dep["escrow"]["address"], data, acct["deployer"])["ok"]
    data = tools.contracts["escrow"].encode_abi("setTokenAllowed", args=[cs(dep["mockUSDC"]), True])
    assert not sim(tools, dep["escrow"]["address"], data, acct["deployer"])["ok"]


def test_simulate_refuses_trailing_bytes(tools, acct):
    tx = prepared_propose(tools, acct)
    assert tools.simulate_tx(tx)["ok"]
    s = tools.simulate_tx(dict(tx, data=tx["data"] + "00"))
    assert not s["ok"] and "extra or non-standard" in s["refused"][0]
    s = tools.simulate_tx(dict(tx, data=tx["data"] + "deadbeef"))
    assert not s["ok"]


def test_simulate_decodes_with_target_abi(tools, acct, dep):
    did, _ = new_milestone(tools, acct, dep)
    r = tools.prepare_action("milestone", "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": H32})
    data = tools.contracts["milestone"].encode_abi("accept", args=[did, b"\x11" * 32])
    s = sim(tools, dep["milestone"]["address"], data, acct["provider"])
    assert s["decoded"]["contract"] == "milestone" and s["decoded"]["function"] == "accept"
    e = tools.explain_deal(unsigned_transaction={"from": acct["provider"], "to": dep["milestone"]["address"], "data": data,
                                                 "chainId": 31337})
    assert "on milestone" in e.get("explanation", "")
    w = tools.contracts["milestone"].encode_abi("withdraw", args=[cs(dep["mockUSDC"])])
    s = sim(tools, dep["milestone"]["address"], w, acct["provider"])
    assert s["decoded"]["contract"] == "milestone"


def test_simulate_refuses_calldata_for_another_contract(tools, acct, dep):
    tx = prepared_propose(tools, acct)
    s = tools.simulate_tx(dict(tx, to=dep["split"]["address"]))
    assert not s["ok"] and "does not match any function of the target" in s["refused"][0]


def test_simulate_refuses_unknown_target_and_retired_jobboards(tools, acct):
    tx = prepared_propose(tools, acct)
    s = tools.simulate_tx(dict(tx, to=UNKNOWN))
    assert not s["ok"] and "allowlist" in s["refused"][0]
    a = Allowlist()
    for addr in ("0xc0B80E7b30D50f6C84b07F985B25bcB970482724", "0xE6422f9Ca7F21aF57d7A25B1BB239E3bfd631DC6",
                 "0x28Eb3B4684931cA32e3E6cBf7F4664B661d564A7", "0xD9B53917f8Ee7D372d984fD0fAa096d1d95a9292"):
        with pytest.raises(Refused):
            a.check_target(84532, addr)


def test_simulate_refuses_unexpected_fields_and_missing_chain(tools, acct):
    tx = prepared_propose(tools, acct)
    assert not tools.simulate_tx(dict(tx, redirect=UNKNOWN))["ok"]
    s = tools.simulate_tx({k: v for k, v in tx.items() if k != "chainId"})
    assert not s["ok"] and "chain id missing" in s["refused"][0]
    assert tools.simulate_tx(tx, 31337)["ok"]


@pytest.mark.parametrize("cid", [True, False, 31337.0, 31337.5, " 31337", "31337 ", "+31337", "0x7a69", [31337], {"a": 1}, ""])
def test_chain_id_must_be_a_plain_whole_number(tools, acct, dep, cid):
    for r in (tools.list_templates(cid), tools.get_template("escrow", cid),
              tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 5, cid),
              tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"], cid),
              tools.quote_deal("escrow", 100, cid)):
        assert not r["ok"], (cid, r)
        assert "unsigned_transaction" not in r


def test_chain_id_decimal_string_still_accepted(tools):
    assert tools.list_templates("31337")["chain_id"] == 31337


@pytest.mark.parametrize("cid", [1, 8453, 31337.0, True, "0x1"])
def test_simulate_transaction_chain_id_checked(tools, acct, cid):
    tx = prepared_propose(tools, acct)
    assert not tools.simulate_tx(dict(tx, chainId=cid))["ok"]


def test_simulate_hex_chain_id_of_local_chain_ok(tools, acct):
    tx = prepared_propose(tools, acct)
    assert tools.simulate_tx(dict(tx, chainId="0x7a69"))["ok"]


def test_quote_bad_milestone_count_refused_not_crash(tools):
    for mc in (-1, 0, 9, 300, "x", 1.5, True):
        r = tools.quote_deal("escrow", 100, milestone_count=mc)
        assert not r["ok"], mc
        assert "bad input (" not in r["refused"][0] or mc in ("x", 1.5, True)
    assert tools.quote_deal("milestone", 100, milestone_count=8)["ok"]


def test_quote_huge_and_zero_price(tools):
    assert not tools.quote_deal("escrow", 2**255)["ok"]
    r = tools.quote_deal("escrow", 0)
    assert r["ok"] and r["fee_on_success"] == 0 and r["payout_on_success"] == 0


def test_withdraw_other_token_refused(tools, acct, dep):
    r = tools.prepare_action("escrow", "withdraw", acct["provider"], {"token": acct["outsider"]})
    assert not r["ok"] and "pinned test currency" in r["refused"][0]
    r = tools.prepare_action("escrow", "withdraw", acct["provider"], {"token": "not-an-address"})
    assert not r["ok"]


def test_action_args_and_flags_checked(tools, acct):
    assert not tools.prepare_action("escrow", "withdraw", acct["provider"], [1])["ok"]
    assert not tools.prepare_action("escrow", "withdraw", acct["provider"], "x")["ok"]
    r = tools.prepare_action("escrow", "withdraw", acct["provider"], {"foo": 1})
    assert not r["ok"] and "unexpected argument" in r["refused"][0]
    r = tools.prepare_action("escrow", "withdraw", acct["provider"], {}, escrow=True)
    assert not r["ok"] and "only for JobBoard" in r["refused"][0]
    assert not tools.prepare_action("escrow", None, acct["provider"], {})["ok"]
    assert not tools.prepare_action("escrow", 5, acct["provider"], {})["ok"]


def test_arbiter_sig_must_be_even_hex(tools, acct):
    for bad in ("0x123", "0xzz", "abcd", 12):
        r = tools.prepare_action("jobboard", "fund", acct["buyer"], {"job_id": 1, "expected_terms_hash": H32, "arbiter_sig": bad})
        assert not r["ok"], bad
    r = tools.prepare_action("jobboard", "fund", acct["buyer"],
                             {"job_id": 1, "expected_terms_hash": H32, "arbiter_sig": "0x" + "ab" * 1025})
    assert not r["ok"]


def test_unknown_terms_field_and_nested_personal_data(tools, acct):
    r = tools.validate_terms("escrow", escrow_terms(tools, acct, colour="blue"))
    assert not r["ok"] and any("unknown terms field" in p for p in r["problems"])
    r = tools.validate_terms("split", split_terms(tools, acct, payees=[{"x": "a" + "@" + "b.example"}]))
    assert not r["ok"]


def test_delivery_deadline_bad_type_is_a_problem_not_a_crash(tools, acct):
    t = escrow_terms(tools, acct, milestones=[{"amount": 100_000000, "spec_hash": H32, "deadline": now(tools) + 3 * DAY}],
                     delivery_deadline="soon")
    r = tools.validate_terms("escrow", t)
    assert not r["ok"] and any("delivery_deadline" in p for p in r["problems"])


# ------------------------------------------------------------------ malformed, oversized, zero-value inputs
MALFORMED = [None, "", "text", 0, 1, [], [1, 2], True, {"buyer": None}]


@pytest.mark.parametrize("bad", MALFORMED)
def test_malformed_terms(tools, acct, bad):
    for r in (tools.validate_terms("escrow", bad), tools.prepare_create_deal("escrow", bad, acct["buyer"])):
        assert isinstance(r, dict) and (not r["ok"] or bad == {"buyer": None})
        assert "unsigned_transaction" not in r or not r["ok"]


@pytest.mark.parametrize("bad", [None, "", 5, [], {}, "escrow ", "ESCROW", "bounty", "../escrow"])
def test_malformed_template_names(tools, bad):
    for r in (tools.get_template(bad), tools.get_deal_status(bad, 1), tools.quote_deal(bad, 10)):
        assert not r["ok"], (bad, r)


@pytest.mark.parametrize("bad", [None, "", "0x123", "zz", 42, [], "0x" + "g" * 40, "0x" + "1" * 39, "0x" + "1" * 41])
def test_malformed_from_address(tools, acct, bad):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct), bad)
    assert not r["ok"] and "unsigned_transaction" not in r
    r = tools.prepare_approval(bad, acct["buyer"], 10)
    assert not r["ok"]


@pytest.mark.parametrize("bad", [None, "x", [], 3, {"to": None}, {"to": 5}, {"data": None}, {"data": 7}])
def test_malformed_unsigned_transaction(tools, bad):
    for r in (tools.simulate_tx(bad), tools.explain_deal(unsigned_transaction=bad) if bad is not None else {"ok": False}):
        assert not r["ok"], (bad, r)


@pytest.mark.parametrize("data", ["0x", "0x12", "0x123", "0xzzzzzzzz", "1234", "0X12345678", "0x" + "00" * 3])
def test_malformed_calldata(tools, acct, dep, data):
    s = sim(tools, dep["escrow"]["address"], data, acct["buyer"])
    assert not s["ok"], data


@pytest.mark.parametrize("value", [None, "0x", [], {}, "abc", True, -1, "-1", 1.0])
def test_malformed_or_nonzero_value(tools, acct, value):
    tx = prepared_propose(tools, acct)
    s = tools.simulate_tx(dict(tx, value=value))
    if value in (None,):
        assert s["ok"]
    else:
        assert not s["ok"], (value, s)


def test_oversized_inputs_refused(tools, acct, dep):
    big = "a" * 5000
    assert not tools.get_template(big)["ok"]
    r = tools.validate_terms("escrow", escrow_terms(tools, acct, spec_hash="0x" + "1" * 5000))
    assert not r["ok"]
    r = tools.validate_terms("jobboard", {"budget": 100, "bond": 5, "terms_doc_hash": H32, "spec_hash": H32,
                                          "allow_list": [acct["provider"]] * 5000})
    assert not r["ok"]
    r = tools.validate_terms("split", split_terms(tools, acct, payees=[acct["provider"]] * 40, share_bps=[250] * 40))
    assert not r["ok"]
    tx = prepared_propose(tools, acct)
    s = tools.simulate_tx(dict(tx, data="0x" + "00" * 20000))
    assert not s["ok"]
    s = tools.simulate_tx(dict(tx, **{("k" + str(i)): i for i in range(100)}))
    assert not s["ok"]
    deep = {}
    d = deep
    for _ in range(50):
        d["x"] = {}
        d = d["x"]
    assert not tools.validate_terms("escrow", deep)["ok"]
    assert not tools.list_templates("9" * 5000)["ok"]


def test_allow_list_and_payee_caps(tools, acct):
    r = tools.validate_terms("jobboard", {"budget": 100_000000, "bond": 5_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                          "allow_list": [acct["provider"]] * 64})
    assert not any("allow_list has more" in p for p in r.get("problems", []))
    r = tools.validate_terms("split", split_terms(tools, acct, payees=[acct["provider"]] * 11, share_bps=[909] * 11))
    assert not r["ok"]


def test_error_messages_do_not_echo_long_inputs(tools):
    marker = "Z" * 900
    for r in (tools.get_template(marker), tools.prepare_action("escrow", marker, "0x" + "1" * 40, {}),
              tools.get_deal_status(marker, 1)):
        assert not r["ok"]
        assert marker not in json.dumps(r)


def test_zero_value_edges(tools, acct, dep):
    assert not tools.get_deal_status("escrow", 0)["ok"]
    assert not tools.prepare_action("escrow", "fund", acct["buyer"], {"deal_id": 0})["ok"]
    assert not tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 0)["ok"]
    assert not tools.prepare_create_deal("escrow", escrow_terms(tools, acct, price=0), acct["buyer"])["ok"]
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct, provider="0x" + "0" * 40), acct["buyer"])
    assert not r["ok"]
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct, terms_doc_hash="0x" + "0" * 64), acct["buyer"])
    assert not r["ok"]
    r = tools.prepare_action("escrow", "accept", acct["provider"], {"deal_id": 1, "expected_terms_hash": "0x" + "0" * 64})
    assert not r["ok"]
    r = tools.prepare_create_deal("split", split_terms(tools, acct, share_bps=[10000, 0]), acct["buyer"])
    assert not r["ok"]
    r = tools.prepare_create_deal("jobboard", {"budget": 0, "bond": 5, "terms_doc_hash": H32, "spec_hash": H32}, acct["buyer"])
    assert not r["ok"]
    # zero approval amount removes an approval; simulate reports it with a warning rather than refusing
    data = tools.contracts["erc20"].encode_abi("approve", args=[cs(dep["escrow"]["address"]), 0])
    s = sim(tools, dep["mockUSDC"], data, acct["buyer"])
    assert s["ok"] and any("0" in w for w in s["warnings"])
    # negative numbers everywhere
    for r in (tools.get_deal_status("escrow", -1), tools.quote_deal("escrow", -5),
              tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], -1),
              tools.prepare_action("escrow", "fund", acct["buyer"], {"deal_id": -1})):
        assert not r["ok"]


def test_smallest_nonzero_price_works(tools, acct, dep):
    r = tools.prepare_create_deal("escrow", escrow_terms(tools, acct, price=1), acct["buyer"])
    tx = check_tx(r, dep["escrow"]["address"])
    assert decode(tools, "escrow", tx["data"])[1]["t"]["price"] == 1
    assert tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 1)["ok"]


# ------------------------------------------------------------------ no key material in outputs or logs
KEY_WORDS = ("private_key", "privatekey", "mnemonic", "seed phrase", "keystore")


def all_outputs(tools, acct, dep):
    tx = prepared_propose(tools, acct)
    outs = [tools.list_templates(), tools.list_templates(84532), tools.get_template("jobboard"),
            tools.validate_terms("escrow", escrow_terms(tools, acct), from_address=acct["buyer"]),
            tools.quote_deal("split", 12345), tools.simulate_tx(tx), tools.explain_deal(unsigned_transaction=tx),
            tools.get_deal_status("escrow", 1), tools.explain_deal("escrow", 1),
            tools.prepare_create_deal("escrow", escrow_terms(tools, acct), acct["buyer"]),
            tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 100),
            tools.prepare_action("escrow", "withdraw", acct["provider"], {}),
            tools.simulate_tx(dict(tx, private_key="0x" + "ab" * 32)),
            tools.simulate_tx(dict(tx, mnemonic="x")),
            tools.prepare_create_deal("escrow", escrow_terms(tools, acct, price="bad"), "bad")]
    return outs


def test_no_key_material_in_tool_outputs_or_logs(tools, acct, dep, caplog):
    caplog.set_level(logging.DEBUG)
    outs = all_outputs(tools, acct, dep)
    blob = json.dumps(outs, default=str).lower()
    logs = caplog.text.lower()
    # the refusal may name the rejected field ("field 'private_key' refused"), but never a value
    blob_wo_names = blob.replace("field 'private_key' refused", "").replace("field 'mnemonic' refused", "")
    for w in KEY_WORDS:
        assert w not in blob_wo_names, w
        assert w not in logs, w
    # the server refuses signed or key fields and never echoes their values
    refused = tools.simulate_tx(dict(prepared_propose(tools, acct), private_key="0x" + "ab" * 32))
    assert not refused["ok"] and "ab" * 32 not in json.dumps(refused)
    for text in (blob, logs):
        assert "accounts.local" not in text
        assert "http://" not in text and "https://" not in text  # no RPC endpoint in outputs or logs
    # no 32-byte value in outputs equals a key: outputs only carry calldata, hashes and addresses
    assert "onchain_mcp_key" not in blob


def test_server_never_reads_key_files_or_env(monkeypatch):
    opened = []
    real_open = open

    def spy(path, *a, **kw):
        opened.append(str(path))
        return real_open(path, *a, **kw)
    monkeypatch.setattr("builtins.open", spy)
    monkeypatch.setenv("ONCHAIN_MCP_KEY", "should-not-be-read")
    t = Tools()
    assert t.list_templates()["ok"]
    for p in opened:
        low = p.lower()
        assert not any(w in low for w in ("key", "mnemonic", "wallet", "account")), p
    names = set(os.path.basename(p) for p in opened)
    assert names <= {"pinned-allowlist.json", os.path.basename(os.environ.get("ONCHAIN_MCP_LOCAL_DEPLOYMENTS") or "local-deployments-%d.json" % int(os.environ.get("ONCHAIN_MCP_TEST_PORT", "8641"))), "escrow.json", "milestone.json",
                     "split.json", "jobboard.json", "jobboard_escrow.json", "erc20.json"}, names


def test_stdio_server_output_has_no_key_material_or_rpc_url():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    err = io.open("/tmp/mcp2-stdio-stderr.log", "w+")

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "onchain_mcp.server"], cwd=ROOT,
                                       env=dict(os.environ))
        async with stdio_client(params, errlog=err) as (rs, ws):
            async with ClientSession(rs, ws) as s:
                init = await s.initialize()
                res = await s.call_tool("list_templates", {})
                bad = await s.call_tool("simulate_tx", {"unsigned_transaction": {"to": UNKNOWN, "data": "0x12345678",
                                                                                  "chainId": 31337}})
                return init, res, bad
    init, res, bad = asyncio.run(run())
    err.flush()
    err.seek(0)
    text = (json.dumps([init.model_dump(), res.model_dump(), bad.model_dump()], default=str) + err.read()).lower()
    for w in ("private key", "private_key", "mnemonic", "http://", "https://", "accounts.local"):
        assert w not in text, w


# ------------------------------------------------------------------ JobBoard escrow pin for Base Sepolia
def test_jobboard_escrow_pinned_for_base_sepolia():
    a = Allowlist()
    t = a.template(84532, "jobboard")
    assert t["escrow"] == "0x71B8DA9c866940D6bA0c487b11f6a1c74CcF5892"
    assert a.check_target(84532, t["escrow"]) == ("jobboard", "jobboard_escrow")
    assert a.targets(84532)[t["escrow"].lower()] == ("jobboard", "jobboard_escrow")
    with pytest.raises(Refused):
        a.check_target(84532, "0xD9B53917f8Ee7D372d984fD0fAa096d1d95a9292")  # v3.5.1 escrow stays unpinned



# ------------------------------------------------------------------ local streamable HTTP guard
HTTP_PORT = None


def pick_port():
    """A free loopback port (asks the OS for one, so leftover TIME-WAIT sockets cannot clash)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def listening(port):
    out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout
    return any(f"127.0.0.1:{port} " in l for l in out.splitlines())


@pytest.fixture()
def http_server():
    global HTTP_PORT
    HTTP_PORT = pick_port()
    log = open("/tmp/mcp2-http-test.log", "w")
    p = subprocess.Popen([sys.executable, "-m", "onchain_mcp.server", "--http", "--port", str(HTTP_PORT)], cwd=ROOT,
                         stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ))
    for _ in range(100):
        if listening(HTTP_PORT):
            break
        time.sleep(0.1)
    yield p
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
    log.close()


def post(body, headers=None, port=None, path="/mcp"):
    port = port or HTTP_PORT
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    h.update(headers or {})
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


def test_http_binds_loopback_only(http_server):
    out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout
    lines = [l for l in out.splitlines() if f":{HTTP_PORT} " in l]
    assert lines and all("127.0.0.1:" + str(HTTP_PORT) in l for l in lines), lines
    src = open(os.path.join(ROOT, "onchain_mcp", "server.py")).read()
    assert 'HTTP_HOST = "127.0.0.1"' in src
    assert "ONCHAIN_MCP_HTTP_PUBLIC" in src


def test_http_normal_requests_work(http_server):
    st, _, body = post(INIT, {"x-client-id": "normal"})
    assert st == 200 and b"onchain-prepare" in body
    st, _, body = post(LIST, {"x-client-id": "normal"})
    assert st == 200
    names = [t["name"] for t in json.loads(body)["result"]["tools"]]
    assert len(names) == 13


def test_http_body_size_cap(http_server):
    big = dict(LIST, pad="a" * (70 * 1024))
    st, _, body = post(big, {"x-client-id": "size"})
    assert st == 413 and b"larger" in body
    ok = dict(LIST, pad="a" * 1000)
    st, _, _ = post(ok, {"x-client-id": "size"})
    assert st == 200


def test_http_chunked_body_size_cap(http_server):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", HTTP_PORT, timeout=20)
    payload = json.dumps(dict(LIST, pad="a" * (70 * 1024))).encode()
    c.putrequest("POST", "/mcp")
    c.putheader("content-type", "application/json")
    c.putheader("accept", "application/json")
    c.putheader("x-client-id", "chunked")
    c.putheader("transfer-encoding", "chunked")
    c.endheaders()
    for i in range(0, len(payload), 8192):
        part = payload[i:i + 8192]
        c.send(f"{len(part):x}\r\n".encode() + part + b"\r\n")
    c.send(b"0\r\n\r\n")
    r = c.getresponse()
    assert r.status == 413
    c.close()


def test_http_host_origin_and_content_type_checks(http_server):
    st, _, _ = post(LIST, {"Host": "evil.example", "x-client-id": "host"})
    assert st == 421
    st, _, _ = post(LIST, {"Origin": "http://evil.example", "x-client-id": "host"})
    assert st == 403
    st, _, _ = post(LIST, {"Origin": "http://localhost:3000", "x-client-id": "host"})
    assert st == 200
    st, _, _ = post(b"{}", {"content-type": "text/plain", "x-client-id": "host"})
    assert st == 415


def test_http_rate_limit_per_client(http_server):
    codes = [post(LIST, {"x-client-id": "burst-a"})[0] for _ in range(25)]
    assert codes[:20] == [200] * 20
    assert all(c == 429 for c in codes[20:]), codes
    st, hdrs, body = post(LIST, {"x-client-id": "burst-a"})
    assert st == 429 and "retry-after" in {k.lower() for k in hdrs}
    # a client-supplied id does not open a new bucket; the socket peer is the key
    assert post(LIST, {"x-client-id": "burst-b"})[0] == 429
    time.sleep(1.2)
    assert post(LIST, {"x-client-id": "burst-a"})[0] == 200  # refilled at 1 per second


def test_http_guard_unit_limits_and_refill():
    from onchain_mcp.http_guard import TokenBuckets
    t = [0.0]
    b = TokenBuckets(per_minute=60, burst=3, clock=lambda: t[0])
    assert [b.allow("x")[0] for _ in range(4)] == [True, True, True, False]
    assert b.allow("y")[0]
    t[0] = 1.0
    assert b.allow("x")[0]
    assert not b.allow("x")[0]


def test_http_responses_and_log_have_no_key_material(http_server):
    st, _, body = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "list_templates", "arguments": {}}}, {"x-client-id": "leak"})
    text = body.decode().lower() + open("/tmp/mcp2-http-test.log").read().lower()
    for w in ("private_key", "mnemonic", "http://", "https://", "accounts.local"):
        assert w not in text, w

