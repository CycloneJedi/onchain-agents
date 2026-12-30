"""Eleventh pass tests: paused JobBoard v3.5 reporting and refusals, and the TooCloseToDeadline and
FundingHoldTooLong reverts on fundBid. Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data and
sends transactions with anvil's unlocked dev accounts. No private key is read, stored or printed.

The two fundBid reverts cannot be reached through normal contract calls: reveal enforces the minimum deadline and
checks the funding hold at reveal, and the offer expiry and award end checks run before them. To document how the
server reports them, these tests edit the stored bid deadline directly with anvil_setStorageAt, always inside an
evm_snapshot that is reverted afterwards. Every test runs inside its own snapshot, so the board is left unpaused."""
import json
import os
import sys
import time

import pytest
from eth_abi import encode as abi_encode
from web3 import Web3

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "mocks"))

import harness as H  # noqa: E402
from onchain_mcp.tools import Tools, PAUSED_WARNING  # noqa: E402
from test_third_pass import H32, DAY, now, send, state  # noqa: E402
from test_fifth_pass import make_job, sign_all, approve, jb, award, send_as  # noqa: E402

# The harness polls for a receipt with no delay, which can report "no receipt" before the block is mined.
# Wait for the receipt here instead; the harness itself is left unchanged.
_orig_send = H.send_unsigned


def _patient_send(tx):
    h = H.rpc("eth_sendTransaction", [{"from": tx["from"], "to": tx["to"], "data": tx["data"],
                                       "value": tx.get("value", "0x0")}])
    for _ in range(600):
        r = H.rpc("eth_getTransactionReceipt", [h])
        if r:
            return r
        time.sleep(0.05)
    raise RuntimeError("no receipt")


H.send_unsigned = _patient_send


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


@pytest.fixture()
def snap():
    s = H.rpc("evm_snapshot")
    yield s
    assert H.rpc("evm_revert", [s])
    assert not paused(Tools(), H.load_deployments())


def paused(tools, dep):
    return bool(tools.call("jobboard", jb(dep), "paused")[0])


def set_paused(dep, on):
    d = Tools().contracts["jobboard"].encode_abi("pause" if on else "unpause", args=[])
    assert H.send_unsigned({"from": dep["deployer"], "to": jb(dep), "data": d})["status"] == "0x1"


def bid_fields(tools, dep, job, bid):
    bf = tools.call("jobboard", jb(dep), "getBid", job, bid)[0]
    names = [c["name"] for c in tools.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    d = dict(zip(names, bf))
    d["termsHash"] = "0x" + d["termsHash"].hex()
    return d


def sync(tools, acct, job):
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))


def setup_jobs(tools, acct, dep):
    """Older job awaiting funding of bid 1, then a newer job whose bid 2 is the step-in candidate."""
    jobf = make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)
    jobs = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    sync(tools, acct, jobf)
    sync(tools, acct, jobs)
    return jobf, jobs


def jb_entry(tools):
    return [t for t in tools.list_templates()["templates"] if t["template"] == "jobboard"][0]


# ------------------------------------------------------------------ paused board
def test_paused_refusals_and_reporting(tools, acct, dep, snap):
    jobf, jobs = setup_jobs(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert "warnings" not in q or PAUSED_WARNING not in q["warnings"]
    sigs = sign_all(acct, q)
    approve(tools, acct, dep, 80_000000)
    thf = bid_fields(tools, dep, jobf, 1)["termsHash"]
    # a fresh job still in its commit window, for the commit check
    rp = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                                "arbiter": acct["arbiter"]}, acct["buyer"])
    send(rp)  # posted before the pause; new posts are refused while paused
    fresh = int(rp["simulation"]["return_data"], 16)

    assert jb_entry(tools)["paused"] is False and "warnings" not in jb_entry(tools)
    assert tools.get_deal_status("jobboard", jobs)["paused"] is False

    set_paused(dep, True)
    assert paused(tools, dep)

    # post refused
    p = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    assert not p["ok"] and "ActivityPaused" in " ".join(p["refused"])
    # fund refused
    f = tools.prepare_action("jobboard", "fund", acct["buyer"],
                             {"job_id": jobf, "expected_terms_hash": thf, "arbiter_sig": "0x"})
    assert not f["ok"] and "ActivityPaused" in " ".join(f["refused"])
    # step_in_fund via check_signature refused
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "ActivityPaused" in " ".join(c["refused"])
    assert c["verified"] is True

    # signature request stays ok, returns no transaction, and warns
    q2 = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert q2["ok"] and "unsigned_transaction" not in q2
    assert PAUSED_WARNING in q2["warnings"] and PAUSED_WARNING in q2["summary"]
    assert "open.." not in q2["summary"]

    # status, explain and list report paused with the warning
    st = tools.get_deal_status("jobboard", jobs)
    assert st["ok"] and st["paused"] is True and st["warnings"] == [PAUSED_WARNING]
    ex = tools.explain_deal("jobboard", jobs)
    assert ex["ok"] and ex["status"]["paused"] is True and PAUSED_WARNING in ex["explanation"]
    e = jb_entry(tools)
    assert e["paused"] is True and e["warnings"] == [PAUSED_WARNING]
    for t in tools.list_templates()["templates"]:
        if t["template"] != "jobboard":
            assert "paused" not in t

    # commit stays open while paused
    j = tools.get_deal_status("jobboard", fresh)
    offer = j["reveal_end"] + 20000
    deadline = now(tools) + 4 * DAY
    salt = "0x" + "22" * 32
    ch = tools.call("jobboard", jb(dep), "commitHashOf", fresh, Web3.to_checksum_address(acct["provider"]), 70_000000,
                    deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
    cm = tools.prepare_action("jobboard", "commit", acct["provider"], {"job_id": fresh, "commit_hash": "0x" + ch.hex()})
    assert cm["ok"], cm["refused"]
    assert send_as(acct["provider"], jb(dep), cm["unsigned_transaction"]["data"])["status"] == "0x1"

    set_paused(dep, False)
    assert jb_entry(tools)["paused"] is False and "warnings" not in jb_entry(tools)
    st = tools.get_deal_status("jobboard", jobs)
    assert st["paused"] is False and "warnings" not in st
    assert PAUSED_WARNING not in tools.explain_deal("jobboard", jobs)["explanation"]
    q3 = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert q3["ok"] and PAUSED_WARNING not in q3.get("warnings", [])
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, q["request"]["params"], None, acct["buyer"])
    assert c["ok"], c["refused"]


def test_paused_reported_for_jobboard_escrow_deal(tools, acct, dep, snap):
    jobf, jobs = setup_jobs(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    approve(tools, acct, dep, q["bid_price"])
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sign_all(acct, q), q["request"]["params"], None,
                              acct["buyer"])
    send(c)
    assert state(tools, "jobboard", jobs) == "Funded"
    before = tools.get_deal_status("jobboard", jobs, escrow=True)
    assert before["ok"] and before["paused"] is False
    set_paused(dep, True)
    st = tools.get_deal_status("jobboard", jobs, escrow=True)
    assert st["ok"] and st["escrow"] is True and st["paused"] is True and st["warnings"] == [PAUSED_WARNING]
    ex = tools.explain_deal("jobboard", jobs, escrow=True)
    assert ex["ok"] and PAUSED_WARNING in ex["explanation"]
    set_paused(dep, False)
    assert tools.get_deal_status("jobboard", jobs, escrow=True)["paused"] is False


# ------------------------------------------------------------------ fundBid deadline reverts (storage edited)
def _bid_slot1(job, bid):
    """Storage slot of Bid.deadline for _bids (mapping at slot 9): slot 0 of the Bid holds bidder, revealed,
    withdrawn, feeBps and committedAt; slot 1 holds deadline, offerExpiry and withdrawnAt."""
    inner = Web3.keccak(abi_encode(["uint256"], [job]) + abi_encode(["uint256"], [9]))
    return int.from_bytes(Web3.keccak(abi_encode(["uint256"], [bid]) + inner), "big") + 1


def _read(dep, slot):
    return int(H.rpc("eth_getStorageAt", [jb(dep), hex(slot), "latest"]), 16)


def _set_deadline(dep, slot, old, new):
    H.rpc("anvil_setStorageAt", [jb(dep), hex(slot), "0x" + ((old & ~((1 << 64) - 1)) | new).to_bytes(32, "big").hex()])


def _step_in_case(tools, acct, dep):
    jobs = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    sync(tools, acct, jobs)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert q["ok"], q["refused"]
    sigs = sign_all(acct, q)
    slot = _bid_slot1(jobs, 2)
    raw = _read(dep, slot)
    assert raw & ((1 << 64) - 1) == int(bid_fields(tools, dep, jobs, 2)["deadline"])
    return jobs, q, sigs, slot, raw


def _check(tools, acct, jobs, q, sigs):
    return tools.check_signature("jobboard", "step_in_fund", jobs, sigs, q["request"]["params"], None, acct["buyer"])


def test_fundbid_too_close_to_deadline_reported(tools, acct, dep, snap):
    jobs, q, sigs, slot, raw = _step_in_case(tools, acct, dep)
    s2 = H.rpc("evm_snapshot")
    try:
        n = now(tools)
        _set_deadline(dep, slot, raw, n + 3600 - 1)  # latest funding = now - 1
        c = _check(tools, acct, jobs, q, sigs)
        assert not c["ok"] and "TooCloseToDeadline" in " ".join(c["refused"])
    finally:
        H.rpc("evm_revert", [s2])
    approve(tools, acct, dep, q["bid_price"])
    s3 = H.rpc("evm_snapshot")
    try:
        _set_deadline(dep, slot, raw, now(tools) + 3600)  # latest funding = now, allowed
        c = _check(tools, acct, jobs, q, sigs)
        assert c["ok"], c["refused"]
        # anvil moves the timestamp forward by about a second per block, which would push the exact edge past
        # the limit. Pin the next block to the simulated timestamp so the edge itself is sent.
        H.rpc("evm_setNextBlockTimestamp", [now(tools)])
        assert H.send_unsigned(c["unsigned_transaction"])["status"] == "0x1"
        assert state(tools, "jobboard", jobs) == "Funded"
    finally:
        H.rpc("evm_revert", [s3])
    assert int(bid_fields(tools, dep, jobs, 2)["deadline"]) == raw & ((1 << 64) - 1)


def test_fundbid_funding_hold_too_long_reported(tools, acct, dep, snap):
    jobs, q, sigs, slot, raw = _step_in_case(tools, acct, dep)
    hold = int(tools.call("jobboard", jb(dep), "longestHoldOf", jobs)[0])
    s2 = H.rpc("evm_snapshot")
    try:
        edge = now(tools) + 90 * DAY - hold
        _set_deadline(dep, slot, raw, edge + 1)
        c = _check(tools, acct, jobs, q, sigs)
        assert not c["ok"] and "FundingHoldTooLong" in " ".join(c["refused"])
    finally:
        H.rpc("evm_revert", [s2])
    approve(tools, acct, dep, q["bid_price"])
    s3 = H.rpc("evm_snapshot")
    try:
        _set_deadline(dep, slot, raw, now(tools) + 90 * DAY - hold)
        c = _check(tools, acct, jobs, q, sigs)
        assert c["ok"], c["refused"]
        # anvil moves the timestamp forward by about a second per block, which would push the exact edge past
        # the limit. Pin the next block to the simulated timestamp so the edge itself is sent.
        H.rpc("evm_setNextBlockTimestamp", [now(tools)])
        assert H.send_unsigned(c["unsigned_transaction"])["status"] == "0x1"
        assert state(tools, "jobboard", jobs) == "Funded"
    finally:
        H.rpc("evm_revert", [s3])


def test_fundbid_reverts_unreachable_by_normal_calls_documented(tools, acct, dep, snap):
    """A reveal with a deadline far out is refused by the funding hold at reveal, so no revealed bid can carry it."""
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    j = tools.get_deal_status("jobboard", job)
    offer = j["reveal_end"] + 20 * DAY
    deadline = j["reveal_end"] + 80 * DAY
    salt = "0x" + "22" * 32
    ch = tools.call("jobboard", jb(dep), "commitHashOf", job, Web3.to_checksum_address(acct["provider"]), 70_000000,
                    deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
    data = tools.contracts["jobboard"].encode_abi("commit", args=[job, "0x" + ch.hex()])
    assert send_as(acct["provider"], jb(dep), data)["status"] == "0x1"
    H.increase_time(max(1, j["reveal_start"] - now(tools) + 1))
    rv = tools.prepare_action("jobboard", "reveal", acct["provider"],
                              {"job_id": job, "price": 70_000000, "deadline": deadline, "offer_expiry": offer,
                               "bid_doc_hash": H32, "salt": salt, "hint": 0})
    assert not rv["ok"] and "FundingHoldTooLong" in " ".join(rv["refused"])
