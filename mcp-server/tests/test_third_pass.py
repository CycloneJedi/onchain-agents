"""Third pass tests: counter-proposals and signature-based flows, prepare-only.
Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data with anvil's unlocked dev accounts
(eth_signTypedData_v4). No private key is read, stored or printed, and the server itself never signs."""
import ast
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import harness as H  # noqa: E402
from onchain_mcp.tools import Tools  # noqa: E402

H32 = "0x" + "11" * 32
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


def send(r):
    assert r["ok"], r["refused"]
    assert H.send_unsigned(r["unsigned_transaction"])["status"] == "0x1"


def sign(acct, who, typed_data):
    """TEST ONLY: ask the local anvil to sign typed data with an unlocked dev account."""
    return H.rpc("eth_signTypedData_v4", [acct[who], json.dumps(typed_data)])


def ids(r):
    rd = r["simulation"]["return_data"]
    return int(rd[2:66], 16), "0x" + rd[66:130]


def decode(tools, name, data):
    fn, args = tools.contracts[name].decode_function_input(data)
    return fn.fn_name, args


def state(tools, tpl, did):
    return tools.get_deal_status(tpl, did)["state_name"]


def check_unsigned(r, to):
    assert r["ok"], r["refused"]
    tx = r["unsigned_transaction"]
    assert tx["to"].lower() == to.lower() and tx["chainId"] == 31337 and tx["value"] == "0x0"
    assert r["signed"] is False and r["sent"] is False
    return tx


def escrow_terms(tools, acct, **kw):
    t = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 100_000000, "terms_doc_hash": H32,
         "spec_hash": H32, "delivery_deadline": now(tools) + 3 * DAY}
    t.update(kw)
    return t


def milestone_terms(tools, acct, **kw):
    n = now(tools)
    t = {"buyer": acct["buyer"], "provider": acct["provider"], "price": 90_000000, "terms_doc_hash": H32,
         "milestones": [{"amount": 30_000000, "spec_hash": H32, "deadline": n + 2 * DAY},
                        {"amount": 60_000000, "spec_hash": H32, "deadline": n + 4 * DAY}]}
    t.update(kw)
    return t


def split_terms(tools, acct, **kw):
    t = {"buyer": acct["buyer"], "price": 100_000000, "payees": [acct["provider"], acct["payee2"]],
         "share_bps": [6000, 4000], "delivery_deadline": now(tools) + 5 * DAY, "terms_doc_hash": H32, "spec_hash": H32}
    t.update(kw)
    return t


def new_deal(tools, tpl, terms, sender):
    r = tools.prepare_create_deal(tpl, terms, sender)
    send(r)
    return ids(r)


def funded_escrow_like(tools, acct, dep, tpl="escrow", **kw):
    terms = escrow_terms(tools, acct, **kw) if tpl == "escrow" else milestone_terms(tools, acct, **kw)
    did, th = new_deal(tools, tpl, terms, acct["buyer"])
    send(tools.prepare_action(tpl, "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep[tpl]["address"], terms["price"]))
    send(tools.prepare_action(tpl, "fund", acct["buyer"], {"deal_id": did}))
    return did


def funded_split(tools, acct, dep, **kw):
    did, th = new_deal(tools, "split", split_terms(tools, acct, **kw), acct["buyer"])
    for who in ("provider", "payee2"):
        send(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    return did


# ------------------------------------------------------------------ counter-proposals
def test_counter_proposal_escrow_end_to_end(tools, acct, dep):
    terms = escrow_terms(tools, acct)
    did, _ = new_deal(tools, "escrow", terms, acct["buyer"])
    r = tools.prepare_counter_proposal("escrow", did, dict(terms, price=90_000000), acct["provider"])
    tx = check_unsigned(r, dep["escrow"]["address"])
    fn, a = decode(tools, "escrow", tx["data"])
    assert fn == "counterPropose" and a["parentId"] == did and a["t"]["price"] == 90_000000
    assert a["t"]["buyer"].lower() == acct["buyer"].lower() and a["termsURI"] == ""
    assert "counter-propose" in r["summary"]
    send(r)
    assert state(tools, "escrow", did) == "Countered"
    new_id = int(r["simulation"]["return_data"][2:66], 16)
    st = tools.get_deal_status("escrow", new_id)
    assert st["state_name"] == "Proposed" and st["price"] == 90_000000
    # the buyer accepts the counter-offer
    new_th = "0x" + r["simulation"]["return_data"][66:130]
    send(tools.prepare_action("escrow", "accept", acct["buyer"], {"deal_id": new_id, "expected_terms_hash": new_th}))
    assert state(tools, "escrow", new_id) == "Accepted"


def test_counter_proposal_by_provider_proposer(tools, acct, dep):
    terms = escrow_terms(tools, acct)
    did, _ = new_deal(tools, "escrow", terms, acct["provider"])
    r = tools.prepare_counter_proposal("escrow", did, dict(terms, price=95_000000), acct["buyer"])
    check_unsigned(r, dep["escrow"]["address"])
    send(r)
    assert state(tools, "escrow", did) == "Countered"


def test_counter_proposal_milestone_end_to_end(tools, acct, dep):
    mt = milestone_terms(tools, acct)
    did, _ = new_deal(tools, "milestone", mt, acct["buyer"])
    n = now(tools)
    new_terms = dict(mt, price=80_000000, milestones=[{"amount": 80_000000, "spec_hash": H32, "deadline": n + 3 * DAY}])
    r = tools.prepare_counter_proposal("milestone", did, new_terms, acct["provider"])
    tx = check_unsigned(r, dep["milestone"]["address"])
    assert decode(tools, "milestone", tx["data"])[0] == "counterPropose"
    send(r)
    assert state(tools, "milestone", did) == "Countered"


def test_counter_proposal_rejections(tools, acct, dep):
    terms = escrow_terms(tools, acct)
    did, th = new_deal(tools, "escrow", terms, acct["buyer"])
    # the proposer cannot counter its own offer
    r = tools.prepare_counter_proposal("escrow", did, terms, acct["buyer"])
    assert not r["ok"] and "counterparty" in r["refused"][0]
    # an outsider cannot
    r = tools.prepare_counter_proposal("escrow", did, terms, acct["outsider"])
    assert not r["ok"] and "counterparty" in r["refused"][0]
    # parties must stay the same
    r = tools.prepare_counter_proposal("escrow", did, dict(terms, provider=acct["outsider"]), acct["provider"])
    assert not r["ok"] and "stay the same" in r["refused"][0]
    r = tools.prepare_counter_proposal("escrow", did, dict(terms, buyer=acct["outsider"]), acct["provider"])
    assert not r["ok"] and "stay the same" in r["refused"][0]
    # bad terms
    r = tools.prepare_counter_proposal("escrow", did, dict(terms, price=0), acct["provider"])
    assert not r["ok"] and "unsigned_transaction" not in r
    # unknown parent, wrong template
    assert not tools.prepare_counter_proposal("escrow", 999999, terms, acct["provider"])["ok"]
    assert not tools.prepare_counter_proposal("split", did, terms, acct["provider"])["ok"]
    assert not tools.prepare_counter_proposal("jobboard", did, terms, acct["provider"])["ok"]
    # parent no longer Proposed
    send(tools.prepare_action("escrow", "accept", acct["provider"], {"deal_id": did, "expected_terms_hash": th}))
    r = tools.prepare_counter_proposal("escrow", did, terms, acct["provider"])
    assert not r["ok"] and "must be Proposed" in r["refused"][0]


def test_counter_proposal_expired_parent(tools, acct, dep):
    terms = escrow_terms(tools, acct, offer_expiry=now(tools) + 3700)
    did, _ = new_deal(tools, "escrow", terms, acct["buyer"])
    H.increase_time(3800)
    r = tools.prepare_counter_proposal("escrow", did, escrow_terms(tools, acct), acct["provider"])
    assert not r["ok"] and "expired" in r["refused"][0]


# ------------------------------------------------------------------ escrow / milestone mutual cancel with signatures
@pytest.mark.parametrize("tpl", ["escrow", "milestone"])
def test_mutual_cancel_with_signatures_end_to_end(tools, acct, dep, tpl):
    did = funded_escrow_like(tools, acct, dep, tpl)
    q = tools.prepare_signature_request(tpl, "mutual_cancel", did, {"provider_gross": 0})
    assert q["ok"], q["refused"]
    td = q["typed_data"]
    assert td["domain"]["chainId"] == 31337 and td["domain"]["verifyingContract"].lower() == dep[tpl]["address"].lower()
    assert td["primaryType"] == "Cancel" and [s["role"] for s in q["expected_signers"]] == ["buyer", "provider"]
    assert q["signed"] is False and "never signs" in q["summary"]
    sigs = [sign(acct, w, td) for w in ("buyer", "provider")]
    c = tools.check_signature(tpl, "mutual_cancel", did, sigs, q["request"]["params"], td, acct["outsider"])
    tx = check_unsigned(c, dep[tpl]["address"])
    assert c["verified"] is True and all(x["matches"] for x in c["signature_checks"])
    fn, a = decode(tools, tpl, tx["data"])
    assert fn == "mutualCancelWithSignatures" and a["id"] == did
    send(c)
    assert state(tools, tpl, did) == "MutuallyCancelled"


def test_mutual_cancel_with_split_amount(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 40_000000})
    assert q["ok"] and q["typed_data"]["message"]["providerGross"] == 40_000000
    sigs = [sign(acct, w, q["typed_data"]) for w in ("buyer", "provider")]
    c = tools.check_signature("escrow", "mutual_cancel", did, sigs, q["request"]["params"], None, acct["buyer"])
    send(c)
    assert state(tools, "escrow", did) == "MutuallyCancelled"


def test_mutual_cancel_signature_rejections(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 0})
    p = q["request"]["params"]
    td = q["typed_data"]
    good = [sign(acct, w, td) for w in ("buyer", "provider")]
    # signatures swapped (wrong signers)
    c = tools.check_signature("escrow", "mutual_cancel", did, [good[1], good[0]], p, td, acct["buyer"])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # outsider signed
    c = tools.check_signature("escrow", "mutual_cancel", did, [sign(acct, "outsider", td), good[1]], p, td, acct["buyer"])
    assert not c["ok"] and "buyer signature does not match" in c["refused"][0]
    # only one signature
    c = tools.check_signature("escrow", "mutual_cancel", did, [good[0]], p, td, acct["buyer"])
    assert not c["ok"] and "list of 2" in c["refused"][0]
    # malformed signatures
    for bad in ("0x1234", "zz", "0x" + "11" * 65, "0x" + good[0][2:130] + "00"):
        c = tools.check_signature("escrow", "mutual_cancel", did, [bad, good[1]], p, td, acct["buyer"])
        assert not c["ok"], bad
    # signature over a different provider_gross
    q2 = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 1})
    other = [sign(acct, w, q2["typed_data"]) for w in ("buyer", "provider")]
    c = tools.check_signature("escrow", "mutual_cancel", did, other, p, td, acct["buyer"])
    assert not c["ok"] and c["verified"] is False
    # typed data from another chain
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["chainId"] = 84532
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, wrong, acct["buyer"])
    assert not c["ok"] and "wrong chain" in c["refused"][0]
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["verifyingContract"] = dep["milestone"]["address"]
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, wrong, acct["buyer"])
    assert not c["ok"] and "wrong domain" in c["refused"][0]
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["version"] = "9.9"
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, wrong, acct["buyer"])
    assert not c["ok"] and "wrong domain" in c["refused"][0]
    wrong = json.loads(json.dumps(td))
    wrong["message"]["providerGross"] = 5
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, wrong, acct["buyer"])
    assert not c["ok"] and "providerGross" in c["refused"][0]
    # signed on the wrong chain: signatures made over typed data with chainId 84532
    wrong = json.loads(json.dumps(td))
    wrong["domain"]["chainId"] = 84532
    c = tools.check_signature("escrow", "mutual_cancel", did, [sign(acct, w, wrong) for w in ("buyer", "provider")], p, td,
                              acct["buyer"])
    assert not c["ok"] and c["verified"] is False
    # missing from_address
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, td, None)
    assert not c["ok"] and "from_address" in c["refused"][0]
    # verify only, no transaction
    c = tools.check_signature("escrow", "mutual_cancel", did, good, p, td, None, prepare=False)
    assert c["ok"] and c["verified"] and "unsigned_transaction" not in c
    # provider_gross above the amount held
    r = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 10**12})
    assert not r["ok"] and "above the amount" in r["refused"][0]


def test_mutual_cancel_expired_and_bad_windows(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    n = now(tools)
    # deadline too close to issued_at
    r = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"issued_at": n, "deadline": n + 10})
    assert not r["ok"] and "at least" in r["refused"][0]
    # issued_at in the future
    r = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"issued_at": n + 600, "deadline": n + 20000})
    assert not r["ok"] and "future" in r["refused"][0]
    # request, sign, then let the deadline pass
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did, {"provider_gross": 0})
    sigs = [sign(acct, w, q["typed_data"]) for w in ("buyer", "provider")]
    H.increase_time(q["deadline"] - now(tools) + 5)
    c = tools.check_signature("escrow", "mutual_cancel", did, sigs, q["request"]["params"], q["typed_data"], acct["buyer"])
    assert not c["ok"] and "deadline" in c["refused"][0] and "passed" in c["refused"][0]
    r = tools.prepare_signature_request("escrow", "mutual_cancel", did, q["request"]["params"])
    assert not r["ok"] and "passed" in r["refused"][0]


def test_mutual_cancel_void_after_state_change(tools, acct, dep):
    did = funded_escrow_like(tools, acct, dep, "escrow")
    n = now(tools)
    q = tools.prepare_signature_request("escrow", "mutual_cancel", did,
                                        {"provider_gross": 0, "issued_at": n, "deadline": n + 6 * 3600})
    assert q["ok"], q["refused"]
    sigs = [sign(acct, w, q["typed_data"]) for w in ("buyer", "provider")]
    H.increase_time(7200)
    send(tools.prepare_action("escrow", "deliver", acct["provider"],
                              {"deal_id": did, "deliverable_hash": H32, "spec_hash_echo": H32}))
    c = tools.check_signature("escrow", "mutual_cancel", did, sigs, q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "unsigned_transaction" not in c, c
    # if the deal moved to a state mutual cancel still allows, the old signatures must fail signer recovery
    if c.get("verified") is not None:
        assert c["verified"] is False


def test_signature_request_wrong_state_or_kind(tools, acct, dep):
    terms = escrow_terms(tools, acct)
    did, _ = new_deal(tools, "escrow", terms, acct["buyer"])
    r = tools.prepare_signature_request("escrow", "mutual_cancel", did, {})
    assert not r["ok"] and "Accepted, Funded" in r["refused"][0]
    assert not tools.prepare_signature_request("escrow", "mutual_settle", did, {})["ok"]
    assert not tools.prepare_signature_request("split", "mutual_cancel", did, {})["ok"]
    assert not tools.prepare_signature_request("escrow", "nope", did, {})["ok"]
    assert not tools.prepare_signature_request("escrow", "mutual_cancel", 999999, {})["ok"]
    assert not tools.prepare_signature_request("escrow", "mutual_cancel", did, [], )["ok"]
    assert not tools.prepare_signature_request("escrow", "mutual_cancel", did, {}, 84532)["ok"]


# ------------------------------------------------------------------ split: accept by signature, arbiter accept, mutual settle
def test_split_accept_with_signature_end_to_end(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    for who in ("provider", "payee2"):
        q = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct[who]})
        assert q["ok"], q["refused"]
        assert q["typed_data"]["primaryType"] == "OptIn"
        assert q["typed_data"]["domain"]["verifyingContract"].lower() == dep["split"]["address"].lower()
        c = tools.check_signature("split", "split_accept", did, sign(acct, who, q["typed_data"]),
                                  q["request"]["params"], q["typed_data"], acct["outsider"])
        tx = check_unsigned(c, dep["split"]["address"])
        assert decode(tools, "split", tx["data"])[0] == "acceptWithSignature"
        send(c)
    assert state(tools, "split", did) in ("Accepted", "OptedIn")
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    assert state(tools, "split", did) == "Funded"


def test_split_accept_signature_rejections(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    q = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["provider"]})
    p = q["request"]["params"]
    # signed by the wrong party
    c = tools.check_signature("split", "split_accept", did, sign(acct, "payee2", q["typed_data"]), p, None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # signer that is not a party
    r = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["outsider"]})
    assert not r["ok"] and "buyer or a payee" in r["refused"][0]
    # replaying provider's signature as payee2's request
    q2 = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["payee2"]})
    c = tools.check_signature("split", "split_accept", did, sign(acct, "provider", q["typed_data"]),
                              q2["request"]["params"], None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False
    # signature reused after it was consumed (nonce moves on)
    sg = sign(acct, "provider", q["typed_data"])
    send(tools.check_signature("split", "split_accept", did, sg, p, None, acct["outsider"]))
    r = tools.prepare_signature_request("split", "split_accept", did, {"signer": acct["provider"]})
    # the signer's nonce moved on, so the old signature no longer recovers to the signer
    if r["ok"]:
        c = tools.check_signature("split", "split_accept", did, sg, r["request"]["params"], None, acct["outsider"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # domain of another template
    c = tools.check_signature("split", "split_accept", did, sg, p,
                              dict(q["typed_data"], domain=dict(q["typed_data"]["domain"], name="OnChain AgentServiceAgreement")),
                              acct["outsider"])
    assert not c["ok"]


def test_split_arbiter_accept_by_signature_end_to_end(tools, acct, dep):
    did, th = new_deal(tools, "split", split_terms(tools, acct, arbiter=acct["arbiter"]), acct["buyer"])
    for who in ("provider", "payee2"):
        send(tools.prepare_action("split", "accept", acct[who], {"deal_id": did, "expected_terms_hash": th}))
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    f = tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did})
    assert not f["ok"]
    q = tools.prepare_signature_request("split", "arbiter_accept", did)
    assert q["ok"], q["refused"]
    assert q["typed_data"]["primaryType"] == "ArbiterAcceptance"
    assert [s["role"] for s in q["expected_signers"]] == ["arbiter"]
    bad = tools.check_signature("split", "arbiter_accept", did, sign(acct, "buyer", q["typed_data"]),
                                q["request"]["params"], q["typed_data"], acct["outsider"])
    assert not bad["ok"] and bad["verified"] is False and "unsigned_transaction" not in bad
    c = tools.check_signature("split", "arbiter_accept", did, sign(acct, "arbiter", q["typed_data"]),
                              q["request"]["params"], q["typed_data"], acct["outsider"])
    tx = check_unsigned(c, dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "arbiterAccept"
    send(c)
    r = tools.prepare_signature_request("split", "arbiter_accept", did)
    assert not r["ok"] and "already accepted" in r["refused"][0]
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    assert state(tools, "split", did) == "Funded"


def test_split_arbiter_accept_without_arbiter(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    r = tools.prepare_signature_request("split", "arbiter_accept", did)
    assert not r["ok"]


def test_split_mutual_settle_end_to_end(tools, acct, dep):
    did = funded_split(tools, acct, dep)
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    assert q["ok"], q["refused"]
    assert q["typed_data"]["primaryType"] == "MutualSettle"
    assert [s["role"] for s in q["expected_signers"]] == ["buyer", "payee1", "payee2"]
    sigs = [sign(acct, w, q["typed_data"]) for w in ("buyer", "provider", "payee2")]
    p = q["request"]["params"]
    # swapped payee order
    c = tools.check_signature("split", "mutual_settle", did, [sigs[0], sigs[2], sigs[1]], p, None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    # missing one signature
    c = tools.check_signature("split", "mutual_settle", did, sigs[:2], p, None, acct["outsider"])
    assert not c["ok"] and "list of 3" in c["refused"][0]
    # signatures made for a different split
    q2 = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 6000})
    other = [sign(acct, w, q2["typed_data"]) for w in ("buyer", "provider", "payee2")]
    c = tools.check_signature("split", "mutual_settle", did, other, p, None, acct["outsider"])
    assert not c["ok"] and c["verified"] is False
    # out of range
    assert not tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 10001})["ok"]
    assert not tools.prepare_signature_request("split", "mutual_settle", did, {})["ok"]
    c = tools.check_signature("split", "mutual_settle", did, sigs, p, q["typed_data"], acct["outsider"])
    tx = check_unsigned(c, dep["split"]["address"])
    assert decode(tools, "split", tx["data"])[0] == "mutualSettle"
    send(c)
    assert state(tools, "split", did) == "CompletedMutual"


def test_split_mutual_settle_wrong_state(tools, acct, dep):
    did, _ = new_deal(tools, "split", split_terms(tools, acct), acct["buyer"])
    r = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    assert not r["ok"]


# ------------------------------------------------------------------ JobBoard: arbiter acceptance carried in fund
def jobboard_awarded(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    j = tools.get_deal_status("jobboard", job)
    price, deadline, offer = 80_000000, now(tools) + 4 * DAY, j["reveal_end"] + 7200
    salt = "0x" + "22" * 32
    from web3 import Web3
    ch = tools.call("jobboard", dep["jobboard"]["address"], "commitHashOf", job, Web3.to_checksum_address(acct["provider"]),
                    price, deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
    send(tools.prepare_action("jobboard", "commit", acct["provider"], {"job_id": job, "commit_hash": "0x" + ch.hex()}))
    H.increase_time(7300)
    send(tools.prepare_action("jobboard", "reveal", acct["provider"],
                              {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                               "bid_doc_hash": H32, "salt": salt, "hint": 0}))
    H.increase_time(7300)
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    return job, price


def test_jobboard_arbiter_acceptance_in_fund_end_to_end(tools, acct, dep):
    job, price = jobboard_awarded(tools, acct, dep)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    assert q["ok"], q["refused"]
    assert q["typed_data"]["primaryType"] == "ArbiterAcceptance"
    assert q["typed_data"]["domain"]["verifyingContract"].lower() == dep["jobboard"]["address"].lower()
    assert [s["role"] for s in q["expected_signers"]] == ["arbiter"]
    send(tools.prepare_approval(acct["buyer"], dep["jobboard"]["escrow"], price, template="jobboard"))
    p = q["request"]["params"]
    bad = tools.check_signature("jobboard", "arbiter_accept", job, sign(acct, "provider", q["typed_data"]), p,
                                q["typed_data"], acct["buyer"])
    assert not bad["ok"] and bad["verified"] is False and "unsigned_transaction" not in bad
    wrong = json.loads(json.dumps(q["typed_data"]))
    wrong["domain"]["chainId"] = 8453
    bad = tools.check_signature("jobboard", "arbiter_accept", job, sign(acct, "arbiter", q["typed_data"]), p, wrong,
                                acct["buyer"])
    assert not bad["ok"] and "wrong chain" in bad["refused"][0]
    # another party cannot use the fund transaction
    c = tools.check_signature("jobboard", "arbiter_accept", job, sign(acct, "arbiter", q["typed_data"]), p,
                              q["typed_data"], acct["buyer"])
    tx = check_unsigned(c, dep["jobboard"]["address"])
    assert decode(tools, "jobboard", tx["data"])[0] == "fund"
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_jobboard_arbiter_accept_before_award(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    q = tools.prepare_signature_request("jobboard", "arbiter_accept", job)
    assert not q["ok"]


# ------------------------------------------------------------------ the server never signs
def test_server_has_no_signing_path():
    for fn in ("signing_check.py", "tools.py", "server.py"):
        tree = ast.parse(open(os.path.join(ROOT, "onchain_mcp", fn)).read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert name not in ("sign_message", "sign_typed_data", "sign_transaction", "signTransaction",
                                    "unsafe_sign_hash", "signHash", "eth_sign", "personal_sign"), (fn, name)
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("key", "privateKey", "private_key"), (fn, node.attr)


def test_mcp_tool_list_has_thirteen(tools):
    import asyncio
    from onchain_mcp import server
    names = {t.name for t in asyncio.run(server.server.list_tools())}
    assert {"prepare_counter_proposal", "prepare_signature_request", "check_signature"} <= names
    assert len(names) == 13
