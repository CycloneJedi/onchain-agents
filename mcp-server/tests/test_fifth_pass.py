"""Fifth pass tests: JobBoard v3.5 fundBid with the bidder's StepInAcceptance signature and, when needed,
the arbiter's ArbiterAcceptance signature. Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data
with anvil's unlocked dev accounts (eth_signTypedData_v4) and deploys TEST ONLY mock wallets. No private key is
read, stored or printed."""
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
from test_third_pass import H32, DAY, now, send, state, check_unsigned, decode  # noqa: E402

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


def jb(dep):
    return dep["jobboard"]["address"]


def award(tools, dep, job):
    return tools.call("jobboard", jb(dep), "getAward", job)[0]


def wallet_sig(acct):
    return "0x" + acct["provider"][2:].lower() + TAG


def send_as(addr, to, data):
    """TEST ONLY: broadcast from an address on local anvil (used for a contract-wallet bidder)."""
    H.rpc("anvil_impersonateAccount", [addr])
    try:
        H.rpc("anvil_setBalance", [addr, hex(10**18)])
        return H.send_unsigned({"from": addr, "to": to, "data": data})
    finally:
        H.rpc("anvil_stopImpersonatingAccount", [addr])


def make_job(tools, acct, dep, arbiter=None, lapse_first=True, second=("payee2", None)):
    """Post a job with two bids (provider 70, second bidder 80), reveal, sync, and optionally let the first pick
    lapse so the second bid becomes the step-in candidate. second = (account name, explicit address or None)."""
    terms = {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32}
    if arbiter:
        terms["arbiter"] = arbiter
    else:
        terms["bond"] = 1_000000
    r = tools.prepare_create_deal("jobboard", terms, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    j = tools.get_deal_status("jobboard", job)
    offer = j["reveal_end"] + 20000
    second_addr = second[1] or acct[second[0]]
    bidders = [("provider", 70_000000, "22", acct["provider"]), (second[0], 80_000000, "44", second_addr)]
    bids = []
    for who, price, sb, addr in bidders:
        deadline = now(tools) + 4 * DAY
        salt = "0x" + sb * 32
        ch = tools.call("jobboard", jb(dep), "commitHashOf", job, Web3.to_checksum_address(addr), price,
                        deadline, offer, bytes.fromhex(H32[2:]), bytes.fromhex(salt[2:]))[0]
        data = tools.contracts["jobboard"].encode_abi("commit", args=[job, ch])
        assert send_as(addr, jb(dep), data)["status"] == "0x1"
        bids.append((price, deadline, salt, addr))
    H.increase_time(7300)
    for price, deadline, salt, addr in bids:
        rv = tools.prepare_action("jobboard", "reveal", addr,
                                  {"job_id": job, "price": price, "deadline": deadline, "offer_expiry": offer,
                                   "bid_doc_hash": H32, "salt": salt, "hint": 0})
        assert rv["ok"], rv["refused"]
        assert send_as(addr, jb(dep), rv["unsigned_transaction"]["data"])["status"] == "0x1"
    H.increase_time(7300)
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    if lapse_first:
        aw = award(tools, dep, job)
        assert int(aw[1]) == 1
        H.increase_time(max(1, int(aw[4]) - now(tools) + 1))
        send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": 10}))
    return job


def sign_all(acct, q):
    out = []
    for sr in q["signature_requests"]:
        who = [k for k, v in acct.items() if v.lower() == sr["signer"].lower()][0]
        out.append(H.rpc("eth_signTypedData_v4", [acct[who], json.dumps(sr["typed_data"])]))
    return out


def tds(q):
    return [sr["typed_data"] for sr in q["signature_requests"]]


def approve(tools, acct, dep, price):
    send(tools.prepare_approval(acct["buyer"], dep["jobboard"]["escrow"], price, template="jobboard"))


# ------------------------------------------------------------------ happy paths
def test_step_in_fund_with_arbiter_signature_end_to_end(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    assert int(award(tools, dep, job)[1]) == 2  # AwaitReaccept, bid 2
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert [s["role"] for s in q["expected_signers"]] == ["step_in_bidder", "arbiter"]
    assert q["expected_signers"][0]["address"].lower() == acct["payee2"].lower()
    assert [sr["typed_data"]["primaryType"] for sr in q["signature_requests"]] == ["StepInAcceptance", "ArbiterAcceptance"]
    for sr in q["signature_requests"]:
        d = sr["typed_data"]["domain"]
        assert d["chainId"] == 31337 and d["verifyingContract"].lower() == jb(dep).lower()
    assert q["buyer"].lower() == acct["buyer"].lower() and q["arbiter_signature_needed"] is True
    assert q["signed"] is False and q["sent"] is False and "never signs" in q["summary"]
    approve(tools, acct, dep, q["bid_price"])
    sigs = sign_all(acct, q)
    c = tools.check_signature("jobboard", "step_in_fund", job, sigs, q["request"]["params"], tds(q), acct["buyer"])
    tx = check_unsigned(c, jb(dep))
    fn, a = decode(tools, "jobboard", tx["data"])
    assert fn == "fundBid" and a["jobId"] == job and a["bidId"] == 2 and a["sigDeadline"] == q["deadline"]
    assert tx["from"].lower() == acct["buyer"].lower()
    assert [x["matches"] for x in c["signature_checks"]] == [True, True]
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_step_in_fund_current_candidate_while_awaiting_funding(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=False)
    assert int(award(tools, dep, job)[1]) == 1
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 1})
    assert q["ok"], q["refused"]
    assert q["expected_signers"][0]["address"].lower() == acct["provider"].lower()
    approve(tools, acct, dep, q["bid_price"])
    c = tools.check_signature("jobboard", "step_in_fund", job, sign_all(acct, q), q["request"]["params"], None,
                              acct["buyer"])
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_step_in_fund_after_arbiter_accepted_on_chain(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    data = tools.contracts["jobboard"].encode_abi("arbiterAccept", args=[job, 2])
    assert H.send_unsigned({"from": acct["arbiter"], "to": jb(dep), "data": data})["status"] == "0x1"
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert [s["role"] for s in q["expected_signers"]] == ["step_in_bidder"]
    assert q["arbiter_signature_needed"] is False and "No arbiter signature" in q["summary"]
    approve(tools, acct, dep, q["bid_price"])
    c = tools.check_signature("jobboard", "step_in_fund", job, sign_all(acct, q), q["request"]["params"], tds(q),
                              acct["buyer"])
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_step_in_fund_erc1271_arbiter(tools, acct, dep, mocks):
    job = make_job(tools, acct, dep, arbiter=mocks["wallet"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    bidder = H.rpc("eth_signTypedData_v4", [acct["payee2"], json.dumps(q["signature_requests"][0]["typed_data"])])
    approve(tools, acct, dep, q["bid_price"])
    bad = tools.check_signature("jobboard", "step_in_fund", job, [bidder, "0x1234"], q["request"]["params"], None,
                                acct["buyer"])
    assert not bad["ok"] and bad["verified"] is False and "unsigned_transaction" not in bad
    c = tools.check_signature("jobboard", "step_in_fund", job, [bidder, wallet_sig(acct)], q["request"]["params"],
                              tds(q), acct["buyer"])
    assert c["ok"], c["refused"]
    assert [x["method"] for x in c["signature_checks"]] == ["eoa_recover", "erc1271"]
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


def test_step_in_fund_erc1271_arbiter_reverting_or_junk(tools, acct, dep, mocks):
    for key in ("reverting", "junk"):
        job = make_job(tools, acct, dep, arbiter=mocks[key])
        q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
        assert q["ok"], q["refused"]
        bidder = H.rpc("eth_signTypedData_v4", [acct["payee2"], json.dumps(q["signature_requests"][0]["typed_data"])])
        c = tools.check_signature("jobboard", "step_in_fund", job, [bidder, wallet_sig(acct)], q["request"]["params"],
                                  None, acct["buyer"])
        assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c


def test_step_in_fund_erc1271_bidder(tools, acct, dep, mocks):
    w = mocks["wallet"]
    data = "0x40c10f19" + w[2:].lower().rjust(64, "0") + hex(10_000000)[2:].rjust(64, "0")
    assert H.send_unsigned({"from": acct["deployer"], "to": dep["mockUSDC"], "data": data})["status"] == "0x1"
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"], second=("wallet", w))
    assert int(award(tools, dep, job)[1]) == 2
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    assert q["expected_signers"][0]["address"].lower() == w.lower()
    arb = H.rpc("eth_signTypedData_v4", [acct["arbiter"], json.dumps(q["signature_requests"][1]["typed_data"])])
    approve(tools, acct, dep, q["bid_price"])
    bad = tools.check_signature("jobboard", "step_in_fund", job, ["0x1234", arb], q["request"]["params"], None,
                                acct["buyer"])
    assert not bad["ok"] and bad["signature_checks"][0]["method"] == "erc1271" and "unsigned_transaction" not in bad
    c = tools.check_signature("jobboard", "step_in_fund", job, [wallet_sig(acct), arb], q["request"]["params"], tds(q),
                              acct["buyer"])
    assert c["ok"], c["refused"]
    assert [x["method"] for x in c["signature_checks"]] == ["erc1271", "eoa_recover"]
    send(c)
    assert state(tools, "jobboard", job) == "Funded"


# ------------------------------------------------------------------ rejections
def test_step_in_fund_signature_rejections(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    p = q["request"]["params"]
    bidder, arb = sign_all(acct, q)
    btd, atd = tds(q)

    def chk(sigs, frm=None, td=None, params=None, **kw):
        return tools.check_signature("jobboard", "step_in_fund", job, sigs, params or p, td, frm or acct["buyer"], **kw)

    c = chk([arb, bidder])
    assert not c["ok"] and c["verified"] is False and "unsigned_transaction" not in c
    wrong = H.rpc("eth_signTypedData_v4", [acct["provider"], json.dumps(btd)])
    c = chk([wrong, arb])
    assert not c["ok"] and "step_in_bidder signature does not match" in c["refused"][0]
    wrong = H.rpc("eth_signTypedData_v4", [acct["outsider"], json.dumps(atd)])
    c = chk([bidder, wrong])
    assert not c["ok"] and "arbiter signature does not match" in c["refused"][0]
    assert not chk([bidder])["ok"]
    assert not chk([bidder, arb, arb])["ok"]
    for bad in ("0x1234", "0x", "0x" + "11" * 65, "0x" + bidder[2:130] + "00"):
        assert not chk([bad, arb])["ok"], bad
    for who in ("provider", "payee2", "arbiter", "outsider"):
        c = chk([bidder, arb], frm=acct[who])
        assert not c["ok"] and "only be sent by the buyer" in c["refused"][0] and "unsigned_transaction" not in c
    c = tools.check_signature("jobboard", "step_in_fund", job, [bidder, arb], p, None, None)
    assert not c["ok"] and "from_address" in c["refused"][0]
    c = tools.check_signature("jobboard", "step_in_fund", job, [bidder, arb], p, None, None, prepare=False)
    assert c["ok"] and c["verified"] and "unsigned_transaction" not in c
    w = json.loads(json.dumps(atd))
    w["domain"]["chainId"] = 84532
    c = chk([bidder, arb], td=[btd, w])
    assert not c["ok"] and "wrong chain" in c["refused"][0]
    w = json.loads(json.dumps(btd))
    w["domain"]["verifyingContract"] = dep["split"]["address"]
    c = chk([bidder, arb], td=[w, atd])
    assert not c["ok"] and "wrong domain" in c["refused"][0]
    w = json.loads(json.dumps(btd))
    w["domain"]["name"] = "OnChain Split"
    assert not chk([bidder, arb], td=[w, atd])["ok"]
    w = json.loads(json.dumps(btd))
    w["message"]["bidId"] = 1
    c = chk([bidder, arb], td=[w, atd])
    assert not c["ok"] and "bidId" in c["refused"][0]
    assert not chk([bidder, arb], td=[atd, btd])["ok"]
    assert not chk([bidder, arb], td=[btd])["ok"]
    q2 = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2, "deadline": q["deadline"] - 5})
    assert q2["ok"]
    other = H.rpc("eth_signTypedData_v4", [acct["payee2"], json.dumps(q2["signature_requests"][0]["typed_data"])])
    c = chk([other, arb])
    assert not c["ok"] and c["verified"] is False
    w = json.loads(json.dumps(btd))
    w["domain"]["chainId"] = 84532
    c = chk([H.rpc("eth_signTypedData_v4", [acct["payee2"], json.dumps(w)]), arb])
    assert not c["ok"] and c["verified"] is False
    # no approval yet: the simulation reverts, so the prepared result is refused
    c = chk([bidder, arb])
    assert not c["ok"] and "simulation reverted" in c["refused"][0]


def test_step_in_fund_request_rejections(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    r = tools.prepare_signature_request("jobboard", "step_in_fund", job, {})
    assert not r["ok"] and "bid_id is required" in r["refused"][0]
    r = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 1})
    assert not r["ok"]
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 99})["ok"]
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"]
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", job,
                                               {"bid_id": 2, "deadline": now(tools) - 1})["ok"]
    # the contract accepts a deadline after the offer expiry or award end; the server warns (tenth pass)
    late = tools.prepare_signature_request("jobboard", "step_in_fund", job,
                                           {"bid_id": 2, "deadline": q["deadline"] + 10**7})
    assert late["ok"] and late.get("warnings")
    assert not tools.prepare_signature_request("jobboard", "step_in_fund", 999999, {"bid_id": 1})["ok"]
    assert not tools.prepare_signature_request("split", "step_in_fund", job, {"bid_id": 2})["ok"]
    assert not tools.prepare_signature_request("escrow", "step_in_fund", job, {"bid_id": 2})["ok"]


def test_step_in_fund_expired_signature_deadline(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2, "deadline": now(tools) + 60})
    assert q["ok"], q["refused"]
    sigs = sign_all(acct, q)
    H.increase_time(120)
    c = tools.check_signature("jobboard", "step_in_fund", job, sigs, q["request"]["params"], None, acct["buyer"])
    assert not c["ok"] and "passed" in c["refused"][0] and "unsigned_transaction" not in c


def test_step_in_fund_wrong_state(tools, acct, dep):
    r = tools.prepare_create_deal("jobboard", {"budget": 100_000000, "terms_doc_hash": H32, "spec_hash": H32,
                                               "arbiter": acct["arbiter"]}, acct["buyer"])
    send(r)
    job = int(r["simulation"]["return_data"], 16)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 1})
    assert not q["ok"]
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    approve(tools, acct, dep, q["bid_price"])
    send(tools.check_signature("jobboard", "step_in_fund", job, sign_all(acct, q), q["request"]["params"], None,
                               acct["buyer"]))
    r = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert not r["ok"]
    c = tools.check_signature("jobboard", "step_in_fund", job, sign_all(acct, q), q["request"]["params"], None,
                              acct["buyer"])
    assert not c["ok"] and "unsigned_transaction" not in c


def test_step_in_fund_needs_sync(tools, acct, dep):
    job = make_job(tools, acct, dep, arbiter=acct["arbiter"])
    aw = award(tools, dep, job)
    H.increase_time(max(1, int(aw[4]) - now(tools) + 1))
    r = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert not r["ok"] and ("sync" in r["refused"][0] or "no current" in r["refused"][0])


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
