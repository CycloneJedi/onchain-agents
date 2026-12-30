"""Walkthrough regression tests (2026-12-21): missing-field message and approval summary spender name.
Local anvil on 127.0.0.1:8641 only. Nothing is signed or sent."""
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


@pytest.fixture(scope="session")
def dep():
    return H.load_deployments()


@pytest.fixture(scope="session")
def acct(dep):
    return dep["testAccounts"]


@pytest.fixture(scope="session")
def tools():
    return Tools()


def base(acct):
    return {"buyer": acct["buyer"], "provider": acct["provider"], "price": 100_000000, "terms_doc_hash": H32}


def test_escrow_missing_delivery_deadline_names_the_field(tools, acct):
    t = base(acct)
    t["spec_hash"] = H32
    r = tools.validate_terms("escrow", t)
    assert not r["ok"]
    text = " ".join(r["problems"])
    assert "missing required field: delivery_deadline" in text
    assert "milestones must be a non-empty list" not in text
    assert "exactly one milestone" not in text


def test_escrow_missing_spec_hash_names_the_field(tools, acct):
    t = base(acct)
    t["delivery_deadline"] = tools.rpc.block_timestamp() + 3 * 86400
    r = tools.validate_terms("escrow", t)
    text = " ".join(r["problems"])
    assert "spec_hash" in text  # named as milestones[0].spec_hash


def test_escrow_prepare_missing_deadline_names_the_field(tools, acct):
    t = base(acct)
    t["spec_hash"] = H32
    r = tools.prepare_create_deal("escrow", t, acct["buyer"])
    assert not r["ok"]
    assert "delivery_deadline" in " ".join(r["refused"])


def test_escrow_with_deadline_still_valid(tools, acct):
    t = base(acct)
    t["spec_hash"] = H32
    t["delivery_deadline"] = tools.rpc.block_timestamp() + 3 * 86400
    r = tools.validate_terms("escrow", t, from_address=acct["buyer"])
    assert r["ok"] and r["valid"] is True


def test_milestone_without_milestones_keeps_old_message(tools, acct):
    r = tools.validate_terms("milestone", base(acct))
    assert "milestones must be a non-empty list" in " ".join(r["problems"])


def test_approval_summary_names_jobboard_escrow(tools, acct, dep):
    r = tools.prepare_approval(acct["provider"], dep["jobboard"]["escrow"], 5_000000, template="jobboard")
    assert r["ok"], r["refused"]
    assert "would allow the JobBoard escrow at " + dep["jobboard"]["escrow"] in r["summary"]


def test_approval_summary_names_jobboard_board(tools, acct, dep):
    r = tools.prepare_approval(acct["buyer"], dep["jobboard"]["address"], 1_000000, template="jobboard")
    assert r["ok"], r["refused"]
    assert "would allow jobboard at " in r["summary"]
    assert "JobBoard escrow" not in r["summary"]


def test_approval_summary_names_escrow_template(tools, acct, dep):
    r = tools.prepare_approval(acct["buyer"], dep["escrow"]["address"], 1_000000)
    assert r["ok"], r["refused"]
    assert "would allow escrow at " in r["summary"]
