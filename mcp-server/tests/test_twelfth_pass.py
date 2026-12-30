"""Twelfth pass tests: fixes for the third adversarial review (MCP-ADVERSARIAL-REVIEW-R3.md).
1. A high-s or bad-v signature in the correct order of a mixed signer list is not labelled "wrong order".
2. README step_in_fund step 4 describes the wrong-order refusal.
3. The step-in reaccept refusal names award phases like status (None, AwaitFunding, AwaitReaccept, Searching).
4. A non-bool paused() answer is treated as unreadable.
5. check_signature for step_in_fund carries the paused warning while the JobBoard is paused.
6. The paused warning says what is blocked and lists other actions without claiming completeness.
Local anvil on 127.0.0.1:8641 only. The TEST HARNESS signs typed data and sends transactions with anvil's unlocked
dev accounts. No private key is read, stored or printed. Every chain-changing test runs inside its own
evm_snapshot that is reverted afterwards, and the board is left unpaused."""
import json
import os
import sys
import time
from pathlib import Path

import pytest
from web3 import Web3

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "mocks"))

import harness as H  # noqa: E402
import deploy_helper as D  # noqa: E402
import onchain_mcp.tools as TM  # noqa: E402
from onchain_mcp.tools import Tools, PAUSED_WARNING, AWARD_PHASE_NAMES  # noqa: E402
from onchain_mcp.chain import RpcRevert  # noqa: E402
from test_third_pass import H32, now, send, state, new_deal, split_terms, jobboard_awarded  # noqa: E402
import test_fifth_pass as F  # noqa: E402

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
D.deploy = lambda name, deployer, args_hex="": _deploy(name, deployer, args_hex)


def _deploy(name, deployer, args_hex):
    art = json.load(open(os.path.join(HERE, "mocks", name + ".json")))
    rc = _patient_send({"from": deployer, "to": None, "data": art["bytecode"] + args_hex})
    assert rc["status"] == "0x1"
    return rc["contractAddress"]


N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def malleate(sg):
    return "0x" + sg[2:66] + hex(N - int(sg[66:130], 16))[2:].rjust(64, "0") + hex(55 - int(sg[130:132], 16))[2:].rjust(2, "0")


def v01(sg):
    return "0x" + sg[2:130] + hex(int(sg[130:132], 16) - 27)[2:].rjust(2, "0")


def sg_as(addr, td):
    return H.rpc("eth_signTypedData_v4", [Web3.to_checksum_address(addr), json.dumps(td)])


def jb(dep):
    return dep["jobboard"]["address"]


def board_paused(dep):
    return bool(Tools().call("jobboard", jb(dep), "paused")[0])


def set_paused(dep, on):
    d = Tools().contracts["jobboard"].encode_abi("pause" if on else "unpause", args=[])
    assert H.send_unsigned({"from": dep["deployer"], "to": jb(dep), "data": d})["status"] == "0x1"


def approve_bonds(dep):
    """TEST FIXTURE: approve MockUSDC to the JobBoard escrow for commit bonds, from unlocked dev accounts."""
    t = Tools()
    for who in ("provider", "payee2", "buyer", "arbiter", "outsider"):
        a = Web3.to_checksum_address(dep["testAccounts"][who])
        H.mint(dep["mockUSDC"], a, 1_000_000_000000)
        data = t.contracts["erc20"].encode_abi("approve", args=[Web3.to_checksum_address(dep["jobboard"]["escrow"]), 2**200])
        assert H.send_unsigned({"from": a, "to": dep["mockUSDC"], "data": data})["status"] == "0x1"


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
def snap(dep):
    s = H.rpc("evm_snapshot")
    yield s
    assert H.rpc("evm_revert", [s])
    assert not board_paused(dep)


def wallet(acct):
    return D.deploy("Mock1271Wallet", acct["deployer"], D.word(acct["provider"]) + "ab" * 32)


def wrong_order(c):
    return any("wrong order" in r for r in c.get("refused", []))


def split_delivered(tools, acct, dep, payees):
    did, th = new_deal(tools, "split", split_terms(tools, acct, payees=payees), acct["buyer"])
    for pa in payees:
        data = tools.contracts["split"].encode_abi("accept", args=[did, bytes.fromhex(th[2:])])
        assert F.send_as(pa, dep["split"]["address"], data)["status"] == "0x1"
    send(tools.prepare_approval(acct["buyer"], dep["split"]["address"], 100_000000))
    send(tools.prepare_action("split", "fund", acct["buyer"], {"deal_id": did}))
    data = tools.contracts["split"].encode_abi("deliver", args=[did, bytes.fromhex(H32[2:]), bytes.fromhex(H32[2:])])
    assert F.send_as(payees[0], dep["split"]["address"], data)["status"] == "0x1"
    assert state(tools, "split", did) == "Delivered"
    return did


# ------------------------------------------------------------------ 1: wrong-order label
def test_mixed_step_in_fund_high_s_correct_order_not_wrong_order(tools, acct, dep, snap):
    w = wallet(acct)
    wsig = F.wallet_sig(acct)
    job = F.make_job(tools, acct, dep, arbiter=w)
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    assert q["ok"], q["refused"]
    p = q["request"]["params"]
    bsig = sg_as(q["signature_requests"][0]["signer"], q["signature_requests"][0]["typed_data"])
    good = tools.check_signature("jobboard", "step_in_fund", job, [bsig, wsig], p, None, acct["buyer"])
    assert good["verified"] is True, good
    c = tools.check_signature("jobboard", "step_in_fund", job, [malleate(bsig), wsig], p, None, acct["buyer"])
    assert not c["ok"] and c["verified"] is False
    assert not wrong_order(c), c["refused"]
    assert "malleable" in c["refused"][0], c["refused"]
    c = tools.check_signature("jobboard", "step_in_fund", job, [v01(bsig), wsig], p, None, acct["buyer"])
    assert not c["ok"] and not wrong_order(c) and "unsupported v value" in c["refused"][0], c["refused"]
    # real swaps are still labelled wrong order, including the swapped wallet signature
    c = tools.check_signature("jobboard", "step_in_fund", job, [wsig, bsig], p, None, acct["buyer"])
    assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order; expected order is:"), c["refused"]
    # a swapped high-s signature is invalid under the main rules, so it is not a matching order
    c = tools.check_signature("jobboard", "step_in_fund", job, [wsig, malleate(bsig)], p, None, acct["buyer"])
    assert not c["ok"] and not wrong_order(c), c["refused"]


def test_all_eoa_step_in_fund_swapped_still_wrong_order(tools, acct, dep, snap):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", job, {"bid_id": 2})
    sigs = F.sign_all(acct, q)
    p = q["request"]["params"]
    c = tools.check_signature("jobboard", "step_in_fund", job, sigs[::-1], p, None, acct["buyer"])
    assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order"), c["refused"]
    c = tools.check_signature("jobboard", "step_in_fund", job, [sigs[0], sigs[0]], p, None, acct["buyer"])
    assert not c["ok"] and not wrong_order(c), c["refused"]


def test_mixed_split_high_s_correct_order_not_wrong_order(tools, acct, dep, snap):
    w = wallet(acct)
    wsig = F.wallet_sig(acct)
    did = split_delivered(tools, acct, dep, [w, acct["payee2"]])
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    assert q["ok"], q["refused"]
    p, td = q["request"]["params"], q["typed_data"]
    bs, p2 = sg_as(acct["buyer"], td), sg_as(acct["payee2"], td)
    good = tools.check_signature("split", "mutual_settle", did, [bs, wsig, p2], p, None, acct["outsider"])
    assert good["ok"] and good["verified"] is True, good
    for bad in ([malleate(bs), wsig, p2], [bs, wsig, malleate(p2)]):
        c = tools.check_signature("split", "mutual_settle", did, bad, p, None, acct["outsider"])
        assert not c["ok"] and not wrong_order(c), c["refused"]
        assert "malleable" in " ".join(c["refused"]), c["refused"]
    c = tools.check_signature("split", "mutual_settle", did, [v01(bs), wsig, p2], p, None, acct["outsider"])
    assert not c["ok"] and not wrong_order(c) and "unsupported v value" in c["refused"][0], c["refused"]
    for sw in ([p2, wsig, bs], [bs, p2, wsig], [wsig, bs, p2]):
        c = tools.check_signature("split", "mutual_settle", did, sw, p, None, acct["outsider"])
        assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order"), (sw, c["refused"])


def test_all_eoa_split_rotation_still_wrong_order(tools, acct, dep, snap):
    did = split_delivered(tools, acct, dep, [acct["provider"], acct["payee2"]])
    q = tools.prepare_signature_request("split", "mutual_settle", did, {"provider_bps": 5000})
    p = q["request"]["params"]
    s = [sg_as(acct[w], q["typed_data"]) for w in ("buyer", "provider", "payee2")]
    c = tools.check_signature("split", "mutual_settle", did, [s[2], s[0], s[1]], p, None, acct["outsider"])
    assert not c["ok"] and c["refused"][0].startswith("signatures are in the wrong order"), c["refused"]


def test_sig_valid_for_uses_main_eoa_rules():
    base = "0x" + "11" * 32 + "22" * 32
    assert TM._eoa_sig_problem(base + "1b") is None
    assert "malleable" in TM._eoa_sig_problem(malleate(base + "1b"))
    assert "unsupported v" in TM._eoa_sig_problem(base + "00")


# ------------------------------------------------------------------ 2: README
def test_readme_step_in_fund_describes_wrong_order_refusal():
    text = Path(ROOT, "README.md").read_text()
    line = [l for l in text.splitlines() if l.startswith("4. `check_signature` with the returned `params`, `signatures` in the same order")]
    assert len(line) == 1
    assert '"signatures are in the wrong order; expected order is: ..."' in line[0]
    assert 'refused with "step_in_bidder signature does not match' not in line[0]


# ------------------------------------------------------------------ 3: phase names
def sync(tools, acct, job, steps=10):
    send(tools.prepare_action("jobboard", "sync", acct["outsider"], {"job_id": job, "max_steps": steps}))


def test_reaccept_refusal_names_searching_phase(tools, acct, dep, snap):
    approve_bonds(dep)
    job = F.make_job(tools, acct, dep, arbiter=None, lapse_first=False)
    assert tools.get_deal_status("jobboard", job)["award_phase_name"] == "AwaitFunding"
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {})
    assert not q["ok"] and q["refused"][0].endswith("is in phase AwaitFunding"), q["refused"]
    aw = F.award(tools, dep, job)
    H.increase_time(max(1, int(aw[4]) - now(tools) + 1))
    sync(tools, acct, job, 1)
    st = tools.get_deal_status("jobboard", job)
    assert st["award_phase"] == 3 and st["award_phase_name"] == "Searching", st
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {})
    assert not q["ok"]
    assert q["refused"][0] == f"step-in reaccept needs the job in AwaitReaccept; job {job} is in phase Searching", q["refused"]
    sync(tools, acct, job)
    assert tools.get_deal_status("jobboard", job)["award_phase_name"] == "AwaitReaccept"
    assert tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {})["ok"]


def test_reaccept_refusal_names_none_phase(tools, acct, dep, snap):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"], lapse_first=True)
    sync(tools, acct, job)
    aw = F.award(tools, dep, job)
    H.increase_time(max(1, int(aw[4]) - now(tools) + 1))
    sync(tools, acct, job)
    st = tools.get_deal_status("jobboard", job)
    assert st["award_phase_name"] == "None", st
    q = tools.prepare_signature_request("jobboard", "step_in_reaccept", job, {})
    assert not q["ok"] and q["refused"][0].endswith("is in phase None"), q["refused"]
    assert AWARD_PHASE_NAMES == ["None", "AwaitFunding", "AwaitReaccept", "Searching"]


# ------------------------------------------------------------------ 4, 5, 6: paused reporting
def paused_views(tools, job, fjob):
    lt = [t for t in tools.list_templates()["templates"] if t["template"] == "jobboard"][0]
    return {"status": tools.get_deal_status("jobboard", job),
            "escrow_status": tools.get_deal_status("jobboard", fjob, escrow=True),
            "list": lt}


def funded_escrow_job(tools, acct, dep):
    fjob, price = jobboard_awarded(tools, acct, dep)
    aw = F.award(tools, dep, fjob)
    bid = int(aw[0])
    bf = tools.call("jobboard", jb(dep), "getBid", fjob, bid)[0]
    names = [c["name"] for c in tools.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    thx = "0x" + bf[names.index("termsHash")].hex()
    H.send_unsigned({"from": Web3.to_checksum_address(acct["arbiter"]), "to": jb(dep),
                     "data": tools.contracts["jobboard"].encode_abi("arbiterAccept", args=[fjob, bid])})
    F.approve(tools, acct, dep, price)
    send(tools.prepare_action("jobboard", "fund", acct["buyer"], {"job_id": fjob, "expected_terms_hash": thx, "arbiter_sig": "0x"}))
    return fjob


def test_non_bool_paused_answer_is_unreadable(tools, acct, dep, snap):
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])  # older job, used for job status
    jobs = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])  # step-in job, funded into the escrow
    sync(tools, acct, job)
    sync(tools, acct, jobs)
    qe = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert qe["ok"], qe["refused"]
    F.approve(tools, acct, dep, 80_000000)
    send(tools.check_signature("jobboard", "step_in_fund", jobs, F.sign_all(acct, qe), qe["request"]["params"], None,
                               acct["buyer"]))
    assert tools.get_deal_status("jobboard", jobs, escrow=True)["ok"]
    live = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])  # newer step-in job, still open for step_in_fund
    sync(tools, acct, live)
    orig = tools.call
    mode = {"m": None}

    def fake(abi_name, address, fn, *args):
        if fn == "paused" and mode["m"] is not None:
            m = mode["m"]
            if m == "revert":
                raise RpcRevert("0x", "execution reverted")
            if m == "rpc":
                raise RuntimeError("connection refused")
            return {"junk": ("junk",), "int1": (1,), "int0": (0,), "bytes": (b"\x01",), "empty": (),
                    "str_false": ("false",)}[m]
        return orig(abi_name, address, fn, *args)

    tools.call = fake
    try:
        set_paused(dep, True)
        for m in ("junk", "int1", "int0", "bytes", "empty", "str_false", "revert", "rpc"):
            mode["m"] = m
            v = paused_views(tools, job, jobs)
            for k, r in v.items():
                holder = r
                assert r["ok"] if "ok" in r else True
                assert "paused" not in holder, (m, k, holder.get("paused"))
                assert PAUSED_WARNING not in holder.get("warnings", []), (m, k)
            ex = tools.explain_deal("jobboard", job)
            assert ex["ok"] and "paused" not in ex["status"] and PAUSED_WARNING not in ex["explanation"], m
            q = tools.prepare_signature_request("jobboard", "step_in_fund", live, {"bid_id": 2})
            assert q["ok"] and PAUSED_WARNING not in q.get("warnings", []), (m, q.get("refused"))
        mode["m"] = None
        assert tools.get_deal_status("jobboard", job)["paused"] is True
        set_paused(dep, False)
        assert tools.get_deal_status("jobboard", job)["paused"] is False
    finally:
        tools.call = orig


def test_step_in_fund_check_signature_warns_while_paused(tools, acct, dep, snap):
    jobs = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    q = tools.prepare_signature_request("jobboard", "step_in_fund", jobs, {"bid_id": 2})
    assert q["ok"], q["refused"]
    sigs = F.sign_all(acct, q)
    p = q["request"]["params"]
    F.approve(tools, acct, dep, 80_000000)
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, p, None, acct["buyer"])
    assert c["ok"] and "warnings" not in c or PAUSED_WARNING not in c.get("warnings", []), c
    set_paused(dep, True)
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, p, None, acct["buyer"])
    assert not c["ok"] and c["verified"] is True and "ActivityPaused" in " ".join(c["refused"])
    assert PAUSED_WARNING in c.get("warnings", []), c
    # a signature refusal while paused also carries the warning, and stays refused
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs[::-1], p, None, acct["buyer"])
    assert not c["ok"] and c["verified"] is False and PAUSED_WARNING in c.get("warnings", []), c
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, p, None, acct["buyer"], prepare=False)
    assert c["ok"] and PAUSED_WARNING in c.get("warnings", []), c
    # other kinds are not given the step_in_fund warning
    qr = tools.prepare_signature_request("jobboard", "step_in_reaccept", jobs, {})
    assert qr["ok"], qr["refused"]
    rsig = sg_as(qr["expected_signers"][0]["address"], qr["typed_data"])
    cr = tools.check_signature("jobboard", "step_in_reaccept", jobs, rsig, qr["request"]["params"], None, acct["outsider"])
    assert cr["verified"] is True and PAUSED_WARNING not in cr.get("warnings", []), cr
    set_paused(dep, False)
    c = tools.check_signature("jobboard", "step_in_fund", jobs, sigs, p, None, acct["buyer"])
    assert c["ok"] and PAUSED_WARNING not in c.get("warnings", []), c


def test_paused_warning_text_says_what_is_blocked(tools, acct, dep, snap):
    assert "stay open" not in PAUSED_WARNING
    assert "postJob and postQualifiedJob" in PAUSED_WARNING and "fund and fundBid" in PAUSED_WARNING
    for name in ("skipPick", "reaccept", "cancelJob", "raiseMinCompletedValue", "JobBoard escrow"):
        assert name in PAUSED_WARNING, name
    assert "for example" in PAUSED_WARNING
    job = F.make_job(tools, acct, dep, arbiter=acct["arbiter"])
    set_paused(dep, True)
    st = tools.get_deal_status("jobboard", job)
    assert st["warnings"] == [PAUSED_WARNING]
    set_paused(dep, False)
