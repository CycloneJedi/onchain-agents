"""Eighth pass tests: signature tool wording fixes. Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs
typed data with anvil's unlocked dev accounts. No private key is read, stored or printed."""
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
from test_third_pass import send, state, funded_escrow_like, new_deal, split_terms  # noqa: E402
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


def awarded_job(tools, acct, dep):
    return F.make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)


def test_jobboard_arbiter_signature_request_says_buyer_only(tools, acct, dep):
    job = awarded_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    assert q["ok"], q["refused"]
    s = q["summary"]
    assert "only be sent by the buyer" in s and acct["buyer"].lower() in s.lower()
    assert "approve the JobBoard escrow" in s
    assert f"jobboard job {job}" in s and "jobboard deal" not in s


def test_jobboard_arbiter_signature_non_buyer_refused_clearly(tools, acct, dep):
    job = awarded_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    sig = sg(acct, "arbiter", q["typed_data"])
    for who in ("outsider", "provider", "arbiter"):
        c = tools.check_signature("jobboard", "arbiter_accept", job, sig, q["request"]["params"], None, acct[who])
        assert not c["ok"] and "fund can only be sent by the buyer" in c["refused"][0]
        assert "unsigned_transaction" not in c
        assert "would fund" not in c.get("summary", "")


def test_jobboard_arbiter_signature_buyer_end_to_end(tools, acct, dep):
    job = awarded_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    F.approve(tools, acct, dep, 70_000000)
    c = tools.check_signature("jobboard", "arbiter_accept", job, sg(acct, "arbiter", q["typed_data"]),
                              q["request"]["params"], q["typed_data"], acct["buyer"])
    assert c["ok"], c["refused"]
    assert f"jobboard job {job}" in c["summary"]
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_jobboard_step_in_summaries_say_job(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job)
    assert q["ok"], q["refused"]
    assert f"jobboard job {job}" in q["summary"] and "deal" not in q["summary"]
    c = tools.check_signature("jobboard", "step_in_reaccept", job, sg(acct, "payee2", q["typed_data"]),
                              q["request"]["params"], None, acct["outsider"])
    assert c["ok"], c["refused"]
    assert f"jobboard job {job}" in c["summary"] and "deal" not in c["summary"]


def test_jobboard_step_in_fund_summaries_say_job(tools, acct, dep):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert f"jobboard job {job}" in q["summary"] and "jobboard deal" not in q["summary"]
    F.approve(tools, acct, dep, q["bid_price"])
    c = tools.check_signature("jobboard", "step_in_fund", job, F.sign_all(acct, q), q["request"]["params"], None,
                              acct["buyer"])
    assert c["ok"], c["refused"]
    assert f"jobboard job {job}" in c["summary"] and "deal" not in c["summary"]


def test_other_templates_still_say_deal(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 0})
    assert f"escrow deal {did}" in q["summary"]
    c = tools.check_signature("escrow", "mutual_cancel", did, [sg(acct, w, q["typed_data"]) for w in ("buyer", "provider")],
                              q["request"]["params"], None, acct["outsider"])
    assert c["ok"] and f"escrow deal {did}" in c["summary"]


def test_erc1271_results_wording(tools, acct, dep):
    w = D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + "ab" * 32)
    jk = D.deploy("Junk1271", acct["deployer"])
    for signer, ok in ((w, True), (jk, False)):
        did, _ = new_deal(tools, "split", split_terms(tools, acct, payees=[signer, acct["payee2"]]), acct["buyer"])
        q = tools.prepare_signature_request("split", "split_accept", did, {"signer": signer})
        c = tools.check_signature("split", "split_accept", did, "0x" + acct["provider"][2:].lower() + "ab" * 32,
                                  q["request"]["params"], None, acct["outsider"])
        assert c["signature_checks"][0]["method"] == "erc1271"
        assert c["ok"] is ok
        if not ok:
            assert "ERC-1271 magic value" in c["refused"][0]


def test_no_released_for_jobboard_escrow_completed(tools, acct, dep):
    # Make the check independent of leftover chain state: create one Completed JobBoard escrow deal.
    from test_second_pass import funded_jobboard_deal, send_ok, DAY, H32
    job, _ = funded_jobboard_deal(tools, acct, dep)
    H.increase_time(7200)
    send_ok(tools.prepare_action("jobboard", "deliver", acct["provider"], {"deal_id": job, "deliverable_hash": H32}, escrow=True))
    H.increase_time(2 * DAY)
    send_ok(tools.prepare_action("jobboard", "escrow_claim_after_review", acct["provider"], {"deal_id": job}))
    assert tools.get_deal_status("jobboard", job, escrow=True)["state_name"] == "Completed"
    esc = dep["jobboard"]["escrow"]
    checked = 0
    for i in range(1, 1500):
        try:
            d = tools.call("jobboard_escrow", esc, "getDeal", i)[0]
        except Exception:
            break
        if int(d[0]) == 4:
            s = tools.get_deal_status("jobboard", i, escrow=True)
            e = tools.explain_deal("jobboard", i, escrow=True)
            assert s["state_name"] == "Completed"
            assert "Released" not in json.dumps([s, e])
            checked += 1
    assert checked > 0


def test_no_em_dash_in_signature_text(tools, acct, dep):
    job = awarded_job(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    assert "\u2014" not in json.dumps(q)
