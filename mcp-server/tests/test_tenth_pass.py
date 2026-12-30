"""Tenth pass tests: normal-account signature form (v, high-s) in mixed lists, step-in deadline warnings,
unknown JobBoard job ids in signature requests, and bad from_address message.
Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data with anvil's unlocked dev accounts.
No private key is read, stored or printed."""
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
from test_third_pass import send, state, funded_escrow_like, funded_split  # noqa: E402
import test_fifth_pass as F  # noqa: E402

N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
HALF_N = N // 2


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
def wallet(acct):
    return D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + "ab" * 32)


def sg(acct, who, td):
    return H.rpc("eth_signTypedData_v4", [acct[who], json.dumps(td)])


def with_v(sig, v):
    return sig[:-2] + format(v, "02x")


def high_s(sig):
    r = sig[2:66]
    s = int(sig[66:130], 16)
    v = int(sig[130:132], 16)
    s2 = N - s
    v2 = 28 if v == 27 else 27
    return "0x" + r + format(s2, "064x") + format(v2, "02x")


def wallet_sig(acct):
    return "0x" + acct["provider"][2:].lower() + "ab" * 32


def mixed_settle(tools, acct, dep, wallet):
    """Funded split with payee1 = contract wallet, buyer and payee2 normal accounts."""
    from test_third_pass import new_deal, split_terms
    did, th = new_deal(tools, "split", split_terms(tools, acct, payees=[wallet, acct["payee2"]]), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": wallet})
    send(tools.check_signature("split", "split_accept", did, wallet_sig(acct), q["request"]["params"], None,
                               acct["outsider"]))
    send(tools.prepare_action("split", "accept", acct["payee2"], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    return did


# ------------------------------------------------------------------ 1 and 2: normal-account signature form
def test_mixed_settle_eoa_slot_v_and_high_s(tools, acct, dep, wallet):
    did = mixed_settle(tools, acct, dep, wallet)
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    assert q["ok"], q["refused"]
    b = sg(acct, "buyer", q["typed_data"])
    p2 = sg(acct, "payee2", q["typed_data"])
    p = q["request"]["params"]
    good = tools.check_signature("split", "mutual_settle", did, [b, wallet_sig(acct), p2], p, None, None, prepare=False)
    assert good["ok"] and good["verified"]
    for v in (0, 1, 29):
        c = tools.check_signature("split", "mutual_settle", did, [with_v(b, v), wallet_sig(acct), p2], p, None,
                                  acct["outsider"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c, v
        c = tools.check_signature("split", "mutual_settle", did, [b, wallet_sig(acct), with_v(p2, v)], p, None,
                                  acct["outsider"])
        assert not c["ok"] and c["verified"] is False, v
    hs = high_s(b)
    assert int(hs[66:130], 16) > HALF_N
    c = tools.check_signature("split", "mutual_settle", did, [hs, wallet_sig(acct), p2], p, None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False and "malleable" in " ".join(c["refused"])
    c = tools.check_signature("split", "mutual_settle", did, [b, wallet_sig(acct), high_s(p2)], p, None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False and "malleable" in " ".join(c["refused"])
    # short or compact signatures in the normal-account slot
    for bad in (b[:-2], "0x", "0x1234"):
        c = tools.check_signature("split", "mutual_settle", did, [bad, wallet_sig(acct), p2], p, None, acct["outsider"])
        assert not c["ok"] and c["verified"] is False


def test_mixed_step_in_fund_eoa_bidder_v_and_high_s(tools, acct, dep, wallet):
    job = F.make_job(tools, acct, dep, arbiter=wallet)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    bidder = sg(acct, "payee2", q["signature_requests"][0]["typed_data"])
    p = q["request"]["params"]
    good = tools.check_signature("jobboard", "step_in_fund", job, [bidder, wallet_sig(acct)], p, None, None,
                                 prepare=False)
    assert good["ok"] and good["verified"]
    for bad in (with_v(bidder, 0), with_v(bidder, 1), high_s(bidder), bidder[:-2]):
        c = tools.check_signature("jobboard", "step_in_fund", job, [bad, wallet_sig(acct)], p, None, acct["buyer"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c


def test_all_account_lists_reject_high_s(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 0})
    b, pr = sg(acct, "buyer", q["typed_data"]), sg(acct, "provider", q["typed_data"])
    p = q["request"]["params"]
    assert tools.check_signature("escrow", "mutual_cancel", did, [b, pr], p, None, None, prepare=False)["ok"]
    for sigs in ([high_s(b), pr], [b, high_s(pr)]):
        c = tools.check_signature("escrow", "mutual_cancel", did, sigs, p, None, acct["outsider"])
        assert not c["ok"] and "malleable" in " ".join(c["refused"]) and "unsigned_transaction" not in c
    did = funded_split(tools, acct, dep)
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    s = [sg(acct, w, q["typed_data"]) for w in ("buyer", "provider", "payee2")]
    c = tools.check_signature("split", "mutual_settle", did, [high_s(s[0]), s[1], s[2]], q["request"]["params"], None,
                              acct["outsider"])
    assert not c["ok"] and "malleable" in " ".join(c["refused"])


# ------------------------------------------------------------------ 3: deadline warnings
def test_step_in_late_deadline_warns_not_refused(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    assert q["ok"] and not q.get("warnings")
    late = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {"deadline": q["deadline"] + 1})
    assert late["ok"], late["refused"]
    assert late["warnings"] and "outlive the offer" in late["warnings"][0]
    assert "Warning:" in late["summary"]
    # the late deadline still verifies and prepares
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sg(acct, "payee2", late["typed_data"]),
                              late["request"]["params"], None, acct["outsider"])
    assert c["ok"], c["refused"]
    assert c.get("warnings")
    f = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2, "deadline": q["deadline"] + 10**7})
    assert f["ok"], f["refused"]
    assert f["warnings"] and "outlive the offer" in f["warnings"][0]
    # past deadline still refused
    assert not tools.prepare_signature_request("jobboard", "step_in_reaccept", job,
                                               {"deadline": tools.rpc.block_timestamp() - 1})["ok"]
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", job,
                                               {"bid_id": 2, "deadline": tools.rpc.block_timestamp() - 1})["ok"]


def test_step_in_late_deadline_end_to_end(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    late = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {"deadline": q["deadline"] + 100})
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sg(acct, "payee2", late["typed_data"]),
                              late["request"]["params"], None, acct["outsider"])
    send(c)
    assert int(tools.call("jobboard", dep["jobboard"]["address"], "getAward", job)[0][1]) == 1


# ------------------------------------------------------------------ 4: unknown job ids
@pytest.mark.parametrize("job", [0, 999999])
def test_unknown_job_signature_requests_say_not_found(tools, job):
    for kind, params in (("step_in_reaccept", {}), ("step_in_fund", {"bid_id": 1}), ("arbiter_accept", {})):
        r = tools.prepare_signature_request("jobboard", kind, job, params)
        assert not r["ok"] and r["refused"][0] == f"job {job} not found on jobboard", (kind, r["refused"])
        c = tools.check_signature("jobboard", kind, job, ["0x" + "11" * 65], params, None, None, prepare=False)
        assert not c["ok"] and "not found" in c["refused"][0]


# ------------------------------------------------------------------ 6: bad from_address
def test_bad_from_address_message(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    sigs = F.sign_all(acct, q)
    for bad in (7, "0x123", "zz"):
        c = tools.check_signature("jobboard", "step_in_fund", job, sigs, q["request"]["params"], None, bad)
        assert not c["ok"] and c["refused"][0] == "from_address must be a 20-byte hex address", c["refused"]
    job1 = F.make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job1)
    c = tools.check_signature("jobboard", "arbiter_accept", job1, sg(acct, "arbiter", q["typed_data"]),
                              q["request"]["params"], None, "zz")
    assert not c["ok"] and c["refused"][0] == "from_address must be a 20-byte hex address"
