"""Ninth pass tests: JobBoard award_phase_name and wrong-order signature refusals.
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
from onchain_mcp.tools import Tools, AWARD_PHASE_NAMES  # noqa: E402
from test_third_pass import send, funded_escrow_like, funded_split, new_deal, split_terms  # noqa: E402
import test_fifth_pass as F  # noqa: E402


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


def sg(acct, who, td):
    return H.rpc("eth_signTypedData_v4", [acct[who], json.dumps(td)])


# ------------------------------------------------------------------ award phase names
def test_phase_names_match_contract_enum():
    assert AWARD_PHASE_NAMES == ["None", "AwaitFunding", "AwaitReaccept", "Searching"]


def test_award_phase_name_await_funding_and_reaccept(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)
    st = tools.get_deal_status("jobboard", job)
    assert st["award_phase"] == 1 and st["award_phase_name"] == "AwaitFunding"
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    st = tools.get_deal_status("jobboard", job)
    assert st["award_phase"] == 2 and st["award_phase_name"] == "AwaitReaccept"
    ex = tools.explain_deal("jobboard", job)
    assert ex["status"]["award_phase_name"] == "AwaitReaccept"


def test_award_phase_name_none_before_award(tools, acct, dep):
    from test_third_pass import H32
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    st = tools.get_deal_status("jobboard", job)
    assert st["award_phase"] == 0 and st["award_phase_name"] == "None"


# ------------------------------------------------------------------ wrong order
def test_mutual_cancel_swapped_says_wrong_order(tools, acct, dep):
    for tpl in ("escrow", "milestone"):
        did = funded_escrow_like(tools, acct, dep, tpl)
        q = tools.prepare_signature_request(tpl, "mutual_cancel", did, {"provider_gross": 0})
        b, p = sg(acct, "buyer", q["typed_data"]), sg(acct, "provider", q["typed_data"])
        c = tools.check_signature(tpl, "mutual_cancel", did, [p, b], q["request"]["params"], None, acct["outsider"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
        assert c["refused"][0].startswith("signatures are in the wrong order")
        assert "buyer" in c["refused"][0] and "provider" in c["refused"][0]
        # correct order still works
        assert tools.check_signature(tpl, "mutual_cancel", did, [b, p], q["request"]["params"], None, None,
                                     prepare=False)["ok"]
        # wrong signer is still refused, and not called a wrong order
        c = tools.check_signature(tpl, "mutual_cancel", did, [sg(acct, "outsider", q["typed_data"]), p],
                                  q["request"]["params"], None, acct["outsider"])
        assert not c["ok"] and "wrong order" not in " ".join(c["refused"])
        c = tools.check_signature(tpl, "mutual_cancel", did, [b, sg(acct, "outsider", q["typed_data"])],
                                  q["request"]["params"], None, acct["outsider"])
        assert not c["ok"] and "wrong order" not in " ".join(c["refused"])


def test_mutual_settle_swapped_says_wrong_order(tools, acct, dep):
    did = funded_split(tools, acct, dep)
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    s = [sg(acct, w, q["typed_data"]) for w in ("buyer", "provider", "payee2")]
    for perm in ([s[0], s[2], s[1]], [s[2], s[1], s[0]], [s[1], s[0], s[2]]):
        c = tools.check_signature("split", "mutual_settle", did, perm, q["request"]["params"], None, acct["outsider"])
        assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order")
        assert c["refused"][0].index("buyer") < c["refused"][0].index("payee1") < c["refused"][0].index("payee2")
    c = tools.check_signature("split", "mutual_settle", did, [s[0], sg(acct, "outsider", q["typed_data"]), s[2]],
                              q["request"]["params"], None, acct["outsider"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])
    # duplicate signature: not a permutation of the expected signers
    c = tools.check_signature("split", "mutual_settle", did, [s[0], s[0], s[2]], q["request"]["params"], None,
                              acct["outsider"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])


def test_step_in_fund_swapped_says_wrong_order(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    s = F.sign_all(acct, q)
    c = tools.check_signature("jobboard", "step_in_fund", job, s[::-1], q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    assert c["refused"][0].startswith("signatures are in the wrong order")
    assert "step_in_bidder" in c["refused"][0] and "arbiter" in c["refused"][0]
    # wrong signer still refused without the order message
    wrong = sg(acct, "provider", q["signature_requests"][0]["typed_data"])
    c = tools.check_signature("jobboard", "step_in_fund", job, [wrong, s[1]], q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])
    c = tools.check_signature("jobboard", "step_in_fund", job, [s[0], sg(acct, "outsider", q["signature_requests"][1]["typed_data"])],
                              q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])


def test_step_in_fund_swapped_with_erc1271_arbiter(tools, acct, dep):
    w = D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + "ab" * 32)
    job = F.make_job(tools, acct, dep, arbiter=w)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    bidder = sg(acct, "payee2", q["signature_requests"][0]["typed_data"])
    arb = "0x" + acct["provider"][2:].lower() + "ab" * 32
    c = tools.check_signature("jobboard", "step_in_fund", job, [arb, bidder], q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order")
    c = tools.check_signature("jobboard", "step_in_fund", job, [bidder, "0x1234"], q["request"]["params"], None,
                              acct["buyer"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])


def test_single_signature_kinds_unaffected(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["provider"]})
    c = tools.check_signature("split", "split_accept", did, sg(acct, "payee2", q["typed_data"]), q["request"]["params"],
                              None, acct["outsider"])
    assert not c["ok"] and "wrong order" not in " ".join(c["refused"])
