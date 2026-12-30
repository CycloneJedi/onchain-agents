"""Test-only cleanup for the local chain: settle JobBoard escrow deals that a test leaves funded.

Nine tests in the third, fifth, sixth and eighth pass files fund a JobBoard job and stop at the Funded state.
Each full suite run therefore left 700 USDC of open JobBoard value for the test buyer, so repeated runs on one
persistent local chain eventually failed with OpenValueCapExceeded. The autouse fixture below notes the buyer's JobBoard
escrow deals before the test and, after the test has finished and all its assertions have run, settles any deal
that the test opened and left Funded or Delivered: the provider delivers (a contract-wallet provider is
impersonated on the local anvil only) and the buyer releases. No assertion is changed or weakened.

Local anvil only, through the test harness, which uses unlocked dev accounts. No private key is read or printed."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import harness as H  # noqa: E402

SETTLE_FUNDED_JOBBOARD = {
    "test_third_pass.py::test_jobboard_arbiter_acceptance_in_fund_end_to_end",
    "test_fifth_pass.py::test_step_in_fund_with_arbiter_signature_end_to_end",
    "test_fifth_pass.py::test_step_in_fund_current_candidate_while_awaiting_funding",
    "test_fifth_pass.py::test_step_in_fund_after_arbiter_accepted_on_chain",
    "test_fifth_pass.py::test_step_in_fund_erc1271_arbiter",
    "test_fifth_pass.py::test_step_in_fund_erc1271_bidder",
    "test_fifth_pass.py::test_step_in_fund_wrong_state",
    "test_sixth_pass.py::test_step_in_fund_no_arbiter_end_to_end",
    "test_eighth_pass.py::test_jobboard_arbiter_signature_buyer_end_to_end",
}

FUNDED, DELIVERED = 1, 2


def _sel(sig):
    from web3 import Web3
    return Web3.keccak(text=sig)[:4].hex().removeprefix("0x")


def _call(to, sig, arg=None):
    data = "0x" + _sel(sig)
    if arg is not None:
        data += (arg[2:].lower() if isinstance(arg, str) else hex(arg)[2:]).rjust(64, "0")
    return H.rpc("eth_call", [{"to": to, "data": data}, "latest"])


def _deal(esc, deal_id):
    d = _call(esc, "getDeal(uint256)", deal_id)[2:]
    word = lambda i: d[64 * i:64 * (i + 1)]
    return int(word(0), 16), "0x" + word(12)[-40:], "0x" + word(13)[-40:]


def _send(frm, to, data):
    rcpt = H.send_unsigned({"from": frm, "to": to, "data": data})
    assert rcpt["status"] == "0x1", "cleanup transaction failed"


def settle_jobboard_deal(esc, buyer, deal_id):
    state, deal_buyer, provider = _deal(esc, deal_id)
    if deal_buyer.lower() != buyer.lower() or state not in (FUNDED, DELIVERED):
        return False
    if state == FUNDED:
        data = "0x" + _sel("deliver(uint256,bytes32)") + hex(deal_id)[2:].rjust(64, "0") + "11" * 32
        contract_provider = H.rpc("eth_getCode", [provider, "latest"]) not in ("0x", "0x0")
        if contract_provider:
            H.rpc("anvil_impersonateAccount", [provider])
            H.rpc("anvil_setBalance", [provider, hex(10 ** 18)])
        try:
            _send(provider, esc, data)
        finally:
            if contract_provider:
                H.rpc("anvil_stopImpersonatingAccount", [provider])
    _send(buyer, esc, "0x" + _sel("release(uint256)") + hex(deal_id)[2:].rjust(64, "0"))
    return True


def buyer_open_value(dep):
    return int(_call(dep["jobboard"]["escrow"], "openAsBuyer(address)", dep["testAccounts"]["buyer"]), 16)


def _next_job(dep):
    return int(_call(dep["jobboard"]["address"], "nextJobId()"), 16)


@pytest.fixture(autouse=True)
def settle_funded_jobboard_after_test(request):
    """Autouse, but only acts for the nine leaking tests, matched by node id."""
    nodeid = request.node.nodeid.replace("\\", "/")
    if not any(nodeid.endswith(k) or ("/" + k) in nodeid for k in SETTLE_FUNDED_JOBBOARD):
        yield
        return
    dep = H.load_deployments()
    first = _next_job(dep)
    yield
    # runs after the test body and its assertions, whether the test passed or failed
    esc = dep["jobboard"]["escrow"]
    buyer = dep["testAccounts"]["buyer"]
    for deal_id in range(first, _next_job(dep)):
        settle_jobboard_deal(esc, buyer, deal_id)
