"""Seventh pass tests: corrected JobBoard escrow state names, not-found refusals, mutual cancel on Accepted
deals, and corrected refusal messages and next steps. Local anvil on 127.0.0.1:8641 only. Nothing is signed by
the server."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import harness as H  # noqa: E402
from onchain_mcp.tools import Tools, STATE_NAMES  # noqa: E402
from test_third_pass import (H32, DAY, now, send, state, escrow_terms, milestone_terms, split_terms, new_deal,  # noqa: E402
                             funded_escrow_like)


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


def accepted(tools, acct, tpl="escrow"):
    terms = escrow_terms(tools, acct) if tpl == "escrow" else milestone_terms(tools, acct)
    did, th = new_deal(tools, tpl, terms, acct["buyer"])
    send(tools.prepare_action(tpl, "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": th}))
    assert state(tools, tpl, did) == "Accepted"
    return did


# ------------------------------------------------------------------ state names
def test_jobboard_escrow_state_names_match_contract_enum():
    assert STATE_NAMES["jobboard_escrow"] == ["None", "Funded", "Delivered", "Disputed", "Completed", "Refunded",
                                              "MutuallyCancelled", "SplitProviderMinority", "CompletedMutual", "Settled"]


def test_jobboard_escrow_completed_is_named_completed(tools, acct, dep):
    import test_fifth_pass as F
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job, {"bid_id": 1})
    assert q["ok"], q["refused"]
    F.approve(tools, acct, dep, 70_000000)
    sig = H.rpc("eth_signTypedData_v4", [acct["arbiter"], json.dumps(q["typed_data"])])
    send(tools.check_signature("jobboard", "arbiter_accept", job, sig, q["request"]["params"], q["typed_data"], acct["buyer"]))
    assert tools.get_deal_status("jobboard", job, escrow=True)["state_name"] == "Funded"
    send(tools.prepare_action("jobboard", "deliver", acct["provider"], {"deal_id": job, "deliverable_hash": H32}, escrow=True))
    send(tools.prepare_action("jobboard", "escrow_release", acct["buyer"], {"deal_id": job}))
    st = tools.get_deal_status("jobboard", job, escrow=True)
    assert st["state"] == 4 and st["state_name"] == "Completed"
    ex = tools.explain_deal("jobboard", job, escrow=True)
    assert "Job board escrow" in ex["explanation"] and "Completed" in ex["explanation"]
    assert "ended" in ex["explanation"]


# ------------------------------------------------------------------ not found
def test_unknown_jobboard_job_is_not_found(tools):
    for jid in (0, 999999):
        r = tools.get_deal_status("jobboard", jid)
        assert not r["ok"] and "not found" in r["refused"][0]
        e = tools.explain_deal("jobboard", jid)
        assert not e["ok"] and "not found" in e["refused"][0]


def test_unopened_jobboard_escrow_id_is_not_found(tools):
    for jid in (0, 999999):
        r = tools.get_deal_status("jobboard", jid, escrow=True)
        assert not r["ok"] and "not found" in r["refused"][0]
        e = tools.explain_deal("jobboard", jid, escrow=True)
        assert not e["ok"] and "not found" in e["refused"][0]


def test_existing_job_still_reported(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    st = tools.get_deal_status("jobboard", job)
    assert st["ok"] and st["state_name"] == "Open"


# ------------------------------------------------------------------ mutual cancel on Accepted
@pytest.mark.parametrize("tpl", ["escrow", "milestone"])
def test_request_and_revoke_mutual_cancel_on_accepted(tools, acct, tpl):
    did = accepted(tools, acct, tpl)
    r = tools.prepare_action(tpl, "request_mutual_cancel", acct["buyer"], {"deal_id": did})
    assert r["ok"], r["refused"]
    send(r)
    r = tools.prepare_action(tpl, "revoke_mutual_cancel", acct["buyer"], {"deal_id": did})
    assert r["ok"], r["refused"]
    send(r)
    assert state(tools, tpl, did) == "Accepted"


@pytest.mark.parametrize("tpl", ["escrow", "milestone"])
def test_mutual_cancel_with_signatures_allowed_on_accepted(tools, acct, tpl):
    did = accepted(tools, acct, tpl)
    q = tools.prepare_signature_request(tpl, "mutual_cancel", did, {"provider_gross": 0})
    assert q["ok"], q["refused"]


def test_mutual_cancel_refused_on_proposed(tools, acct):
    did, _ = new_deal(tools, "escrow", escrow_terms(tools, acct), acct["buyer"])
    r = tools.prepare_action("escrow", "request_mutual_cancel", acct["buyer"], {"deal_id": did})
    assert not r["ok"] and "Accepted" in r["refused"][0]


# ------------------------------------------------------------------ refusal messages
@pytest.mark.parametrize("tpl", ["escrow", "milestone"])
def test_open_dispute_refusal_names_delivered_only(tools, acct, dep, tpl):
    did = funded_escrow_like(tools, acct, dep, tpl)
    args = {"deal_id": did, "reason_hash": H32}
    if tpl == "milestone":
        args["index"] = 0
    r = tools.prepare_action(tpl, "open_dispute", acct["buyer"], args)
    assert not r["ok"] and "needs state Delivered" in r["refused"][0] and "Funded" not in r["refused"][0].split("needs state")[1]


def _split_funded(tools, acct, dep):
    did, th = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    for who in ("provider", "payee2"):
        send(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    return did


def test_split_dispute_refusal_names_delivered_only(tools, acct, dep):
    did = _split_funded(tools, acct, dep)
    r = tools.prepare_action("split", "dispute", acct["buyer"], {"deal_id": did, "reason_hash": H32})
    assert not r["ok"] and "needs state Delivered" in r["refused"][0] and "Funded" not in r["refused"][0].split("needs state")[1]


def test_split_approve_refusal_names_delivered_or_disputed(tools, acct, dep):
    did = _split_funded(tools, acct, dep)
    r = tools.prepare_action("split", "approve", acct["buyer"], {"deal_id": did})
    assert not r["ok"] and "needs state Delivered, Disputed" in r["refused"][0]


# ------------------------------------------------------------------ next steps and descriptions
def test_next_steps_corrected(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    ex = tools.explain_deal("escrow", did)["explanation"]
    assert "buyer can open a dispute" not in ex and "anyone can refund" in ex
    H.increase_time(7200)
    send(tools.prepare_action("escrow", "deliver", acct["provider"], {"deal_id": did, "deliverable_hash": H32,
                                                                       "spec_hash_echo": H32}))
    ex = tools.explain_deal("escrow", did)["explanation"]
    assert "anyone can claim" in ex and "either party can open a dispute" in ex
    sd = _split_funded(tools, acct, dep)
    ex = tools.explain_deal("split", sd)["explanation"]
    assert ex.startswith(f"Split deal {sd} ") and "Split deal deal" not in ex
    assert "anyone can refund" in ex


def test_action_descriptions_and_notes(tools):
    t = tools.get_template("jobboard")
    text = json.dumps(t)
    assert "pass over a candidate" in text
    assert "at most the job's budget" in text
    t = json.dumps(tools.get_template("jobboard", ))
    je = json.dumps(tools.get_template("escrow"))
    assert "anyone claims the payment for the provider" in je
    q = tools.quote_deal("escrow", 1_000_000)
    assert "refunds carry no fee." in q["note"] and "where the template says so" not in q["note"]


def test_no_em_dash_in_returned_text(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    blobs = [tools.explain_deal("escrow", did)["explanation"], json.dumps(tools.list_templates()),
             json.dumps(tools.get_template("jobboard")), tools.quote_deal("split", 1_000_000)["note"]]
    assert not any("\u2014" in b for b in blobs)
