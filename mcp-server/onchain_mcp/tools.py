"""Prepare-only tool logic for the four v0 templates: escrow, milestone, split, JobBoard.

Every function here either reads the chain or builds an UNSIGNED transaction description.
Nothing signs, nothing is broadcast, and no key is ever loaded.
"""
import hashlib
import json
import re

from web3 import Web3

from .chain import Allowlist, ChainError, ReadOnlyRpc, Refused, RpcRevert, default_chain_id, load_abi

NOTICE = "Testnet or local test chain only. Not audited. Not a legal service. Not legal advice. This server never signs or sends; your own wallet signs."
ZERO = "0x" + "0" * 40
TEMPLATES = ("escrow", "milestone", "split", "jobboard")
MAX_APPROVAL = 2**128 - 1
TX_FIELDS = {"from", "to", "data", "value", "chainId", "gas", "gasLimit", "nonce", "type", "maxFeePerGas",
             "maxPriorityFeePerGas", "gasPrice", "accessList"}
MAX_INPUT_BYTES = 32 * 1024      # any single tool input, measured as JSON
MAX_STRING = 1024                # any single string inside an input
MAX_LIST = 64                    # any list inside an input (payees, milestones, allow lists)
MAX_KEYS = 64                    # any object inside an input
MAX_DEPTH = 7                    # a list of EIP-712 typed data objects (step_in_fund) needs one more level
PAUSED_WARNING = ("The JobBoard is paused: new job posts (postJob and postQualifiedJob) and new funding (fund and "
                  "fundBid) revert with ActivityPaused while it stays paused. Other JobBoard actions are not "
                  "blocked by the pause, for example commits, reveals, sync, skipPick, reaccept, arbiterAccept, "
                  "cancelJob and raiseMinCompletedValue, and the JobBoard escrow actions")
MAX_SIG_BYTES = 1024             # arbiter signature bytes
MAX_CALLDATA_HEX = 2 * (16 * 1024)
MAX_PAYEES = 10
MAX_ALLOW_LIST = 64
HEXDATA = re.compile(r"0x(?:[0-9a-fA-F]{2})*")

ABIS = {n: load_abi(n) for n in ("escrow", "milestone", "split", "jobboard", "jobboard_escrow", "erc20")}

STATE_NAMES = {
    "escrow": ["None", "Proposed", "Accepted", "Funded", "Delivered", "Disputed", "Completed", "Refunded",
               "MutuallyCancelled", "Cancelled", "Countered", "SplitProviderMinority"],
    "split": ["None", "Proposed", "Accepted", "Funded", "Delivered", "Disputed", "Released", "Refunded", "Settled",
              "MutuallyCancelled", "Withdrawn", "Expired", "SplitProviderMinority", "CompletedMutual"],
    "jobboard": ["None", "Open", "Funded", "NoAward", "Cancelled"],
    "jobboard_escrow": ["None", "Funded", "Delivered", "Disputed", "Completed", "Refunded", "MutuallyCancelled",
                        "SplitProviderMinority", "CompletedMutual", "Settled"],
}
STATE_NAMES["milestone"] = STATE_NAMES["escrow"]
# JobBoard v3.5 award phase, enum Phase in interfaces/IOnChainJobBoardV2.sol (order as declared)
AWARD_PHASE_NAMES = ["None", "AwaitFunding", "AwaitReaccept", "Searching"]

INFO = {
    "escrow": {"title": "Service escrow", "summary": "A buyer and a provider agree one service deal. The buyer funds it, the provider delivers, the buyer releases payment (minus the small fee). Refunds carry no fee.",
               "create": "propose(Terms, Options, termsURI)"},
    "milestone": {"title": "Milestone escrow", "summary": "Like the service escrow, but the price is split over 1 to 8 milestones, each delivered and released separately.",
                  "create": "propose(Terms, Options, termsURI)"},
    "split": {"title": "Split deal", "summary": "A buyer pays a lead provider, and the payment is divided among up to several payees by fixed basis-point settlement fractions that add up to 10000.",
              "create": "propose(Terms, termsURI)"},
    "jobboard": {"title": "Job board", "summary": "A buyer posts a job with a budget. Bidders commit sealed bids, reveal them, the board offers the lowest eligible bid first; the buyer may pass over a candidate and fund a later bid. The funded deal then runs in the board's escrow.",
                 "create": "postJob(Posting, allowList)"},
}

# action -> (abi name, function, [arg names in order], role note)
ACTIONS = {
    "escrow": {
        "accept": ("accept", ["deal_id", "expected_terms_hash"], "the other party accepts the offer"),
        "cancel_before_funding": ("cancelBeforeFunding", ["deal_id"], "a party cancels before funding"),
        "fund": ("fund", ["deal_id"], "the buyer funds the deal"),
        "deliver": ("deliverMilestone", ["deal_id", "deliverable_hash", "spec_hash_echo"], "the provider marks delivery"),
        "release": ("releaseMilestone", ["deal_id"], "the buyer releases payment"),
        "claim_after_review": ("claimMilestoneAfterReview", ["deal_id"], "anyone claims the payment for the provider after the review window"),
        "open_dispute": ("openDispute", ["deal_id", "reason_hash"], "a party opens a dispute"),
        "resolve_dispute": ("resolveDispute", ["deal_id", "provider_gross", "ruling_hash"], "the arbiter rules"),
        "resolve_dispute_by_timeout": ("resolveDisputeByTimeout", ["deal_id"], "anyone settles a dispute after its timeout"),
        "refund_after_deadline": ("refundAfterDeadline", ["deal_id"], "refund to the buyer after the deadline"),
        "request_mutual_cancel": ("requestMutualCancel", ["deal_id"], "a party asks to cancel by agreement"),
        "revoke_mutual_cancel": ("revokeMutualCancel", ["deal_id"], "a party withdraws its cancel request"),
        "withdraw": ("withdraw", ["token"], "pull your claimable balance"),
    },
    "milestone": {
        "accept": ("accept", ["deal_id", "expected_terms_hash"], "the other party accepts the offer"),
        "cancel_before_funding": ("cancelBeforeFunding", ["deal_id"], "a party cancels before funding"),
        "fund": ("fund", ["deal_id"], "the buyer funds the deal"),
        "deliver": ("deliverMilestone", ["deal_id", "index", "deliverable_hash", "spec_hash_echo"], "the provider marks a milestone delivered"),
        "release": ("releaseMilestone", ["deal_id", "index"], "the buyer releases a milestone"),
        "claim_after_review": ("claimMilestoneAfterReview", ["deal_id", "index"], "anyone claims a milestone payment for the provider after the review window"),
        "open_dispute": ("openDispute", ["deal_id", "index", "reason_hash"], "a party disputes a milestone"),
        "resolve_dispute": ("resolveDispute", ["deal_id", "index", "provider_gross", "ruling_hash"], "the arbiter rules on a milestone"),
        "resolve_dispute_by_timeout": ("resolveDisputeByTimeout", ["deal_id", "index"], "anyone settles a milestone dispute after its timeout"),
        "refund_after_deadline": ("refundAfterDeadline", ["deal_id", "index"], "refund a milestone after its deadline"),
        "request_mutual_cancel": ("requestMutualCancel", ["deal_id"], "a party asks to cancel by agreement"),
        "revoke_mutual_cancel": ("revokeMutualCancel", ["deal_id"], "a party withdraws its cancel request"),
        "withdraw": ("withdraw", ["token"], "pull your claimable balance"),
    },
    "split": {
        "accept": ("accept", ["deal_id", "expected_terms_hash"], "a party opts in"),
        "fund": ("fund", ["deal_id"], "the buyer funds the deal"),
        "cancel_unfunded": ("cancelUnfunded", ["deal_id"], "a party cancels before funding"),
        "expire": ("expire", ["deal_id"], "anyone closes an expired unfunded offer"),
        "deliver": ("deliver", ["deal_id", "deliverable_hash", "spec_echo"], "the lead marks delivery"),
        "approve": ("approve", ["deal_id"], "the buyer approves delivery and pays out"),
        "dispute": ("dispute", ["deal_id", "reason_hash"], "buyer or lead disputes"),
        "release_after_review": ("releaseAfterReview", ["deal_id"], "anyone releases after the review window"),
        "refund_after_deadline": ("refundAfterDeadline", ["deal_id"], "refund after the deadline"),
        "arbiter_rule": ("arbiterRule", ["deal_id", "provider_bps", "ruling_hash"], "the arbiter rules"),
        "timeout_fallback": ("timeoutFallback", ["deal_id"], "anyone applies the timeout fallback"),
        "withdraw": ("withdraw", [], "pull your claimable balance"),
    },
    "jobboard": {
        "post_qualified_job": ("postQualifiedJob", ["posting", "allow_list"], "buyer posts a job with a trust gate"),
        "cancel_job": ("cancelJob", ["job_id"], "buyer cancels an unfunded job"),
        "commit": ("commit", ["job_id", "commit_hash"], "bidder commits a sealed bid"),
        "reveal": ("reveal", ["job_id", "price", "deadline", "offer_expiry", "bid_doc_hash", "salt", "hint"], "bidder reveals its bid"),
        "withdraw_bid": ("withdrawBid", ["job_id"], "bidder withdraws its bid"),
        "sync": ("sync", ["job_id", "max_steps"], "anyone advances the award process"),
        "fund": ("fund", ["job_id", "expected_terms_hash", "arbiter_sig"], "buyer funds the awarded bid"),
        "finalize_no_award": ("finalizeNoAward", ["job_id"], "anyone closes a job with no award"),
        "arbiter_accept": ("arbiterAccept", ["job_id", "bid_id"], "the job's arbiter accepts a revealed bid's deal terms on-chain"),
    },
    "jobboard_escrow": {
        "deliver": ("deliver", ["deal_id", "deliverable_hash"], "provider marks delivery"),
        "release": ("release", ["deal_id"], "buyer releases payment"),
        "claim_after_review": ("claimAfterReview", ["deal_id"], "anyone claims the payment for the provider after review"),
        "open_dispute": ("openDispute", ["deal_id", "reason_hash"], "the buyer opens a dispute and posts the dispute bond"),
        "resolve_by_timeout": ("resolveByTimeout", ["deal_id"], "anyone settles after the timeout"),
        "refund_after_deadline": ("refundAfterDeadline", ["deal_id"], "refund after the deadline"),
        "withdraw": ("withdraw", [], "pull your claimable balance"),
    },
}

def _user_functions(key):
    return {v[0] for v in ACTIONS[key].values()}

# Functions a wallet may be asked to sign on each kind of target. Admin, owner, guardian and
# token-moving functions (transfer, transferFrom, pause, ...) are not on these lists.
SIMULATE_ALLOWED = {
    "escrow": _user_functions("escrow") | {"propose", "counterPropose", "mutualCancelWithSignatures",
                                           "invalidateCancelConsents"},
    "milestone": _user_functions("milestone") | {"propose", "counterPropose", "mutualCancelWithSignatures",
                                                 "invalidateCancelConsents"},
    "split": _user_functions("split") | {"propose", "acceptWithSignature", "mutualSettle", "arbiterAccept",
                                         "bumpSigNonce"},
    "jobboard": _user_functions("jobboard") | {"postJob", "postQualifiedJob", "fundBid"},
    "jobboard_escrow": _user_functions("jobboard_escrow") | {"requestMutualCancel", "revokeMutualCancel",
                                                            "resolveDispute"},
    "erc20": {"approve"},
}

ALLOWED_STATES = {  # states in which the action can make sense; the eth_call simulation is the final check
    "escrow": {"accept": {1}, "cancel_before_funding": {1, 2}, "fund": {2}, "deliver": {3}, "release": {4},
               "claim_after_review": {4}, "open_dispute": {4}, "resolve_dispute": {5}, "resolve_dispute_by_timeout": {5},
               "refund_after_deadline": {3}, "request_mutual_cancel": {2, 3, 4, 5}, "revoke_mutual_cancel": {2, 3, 4, 5}},
    "split": {"accept": {1}, "fund": {2}, "cancel_unfunded": {1, 2}, "deliver": {3}, "approve": {4, 5}, "dispute": {4},
              "release_after_review": {4}, "refund_after_deadline": {3}, "arbiter_rule": {5}, "timeout_fallback": {5}},
}
ALLOWED_STATES["milestone"] = ALLOWED_STATES["escrow"]

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)\+?\d[\d ().-]{8,}\d(?!\d)")


def _hex(b):
    if isinstance(b, str):
        return b if b.startswith("0x") else "0x" + b
    return "0x" + bytes(b).hex()


def _jsonable(x):
    if isinstance(x, (bytes, bytearray)):
        return _hex(x)
    if isinstance(x, (list, tuple)):
        return [_jsonable(i) for i in x]
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if hasattr(x, "items"):
        return {k: _jsonable(v) for k, v in x.items()}
    return x


def _ok(tool, **kw):
    return {"tool": tool, "ok": True, "refused": [], "notice": NOTICE, **kw}


def _no(tool, reasons, **kw):
    if isinstance(reasons, str):
        reasons = [reasons]
    return {"tool": tool, "ok": False, "refused": list(reasons), "notice": NOTICE, **kw}


def _check_size(x, depth=0):
    """Refuse inputs that are too large or too deeply nested before any other work."""
    if depth > MAX_DEPTH:
        raise Refused(f"input is nested more than {MAX_DEPTH} levels deep")
    if isinstance(x, str):
        if x.startswith("0x") and len(x) > MAX_STRING:  # calldata and signatures may be longer
            if len(x) > MAX_CALLDATA_HEX:
                raise Refused(f"a hex value is longer than {MAX_CALLDATA_HEX} characters")
        elif len(x) > MAX_STRING:
            raise Refused(f"a text value is longer than {MAX_STRING} characters")
    elif isinstance(x, (bytes, bytearray)):
        if len(x) > MAX_STRING:
            raise Refused(f"a byte value is longer than {MAX_STRING} bytes")
    elif isinstance(x, dict):
        if len(x) > MAX_KEYS:
            raise Refused(f"an object has more than {MAX_KEYS} fields")
        for k, v in x.items():
            _check_size(k, depth + 1)
            _check_size(v, depth + 1)
    elif isinstance(x, (list, tuple)):
        if len(x) > MAX_LIST:
            raise Refused(f"a list has more than {MAX_LIST} entries")
        for v in x:
            _check_size(v, depth + 1)
    elif isinstance(x, int) and not isinstance(x, bool):
        if x.bit_length() > 512:
            raise Refused("a number is too large")


def _tuplify(x):
    """Decoded structs come back as dicts and arrays as lists; encoders want tuples."""
    if isinstance(x, dict):
        return tuple(_tuplify(v) for v in x.values())
    if isinstance(x, (list, tuple)):
        return tuple(_tuplify(v) for v in x)
    return x


def _short(v, n=80):
    """Shorten a caller-supplied value before echoing it in an error message."""
    t = v if isinstance(v, str) else repr(v)
    t = "".join(ch if ch.isprintable() else "?" for ch in t)
    return t if len(t) <= n else t[:n] + "..."


def guard(fn):
    def wrapper(self, *a, **kw):
        name = kw.pop("_tool", fn.__name__)
        try:
            try:
                size = len(json.dumps([a, kw], default=str))
            except (TypeError, ValueError, RecursionError):
                raise Refused("input could not be read as JSON")
            if size > MAX_INPUT_BYTES:
                raise Refused(f"input is larger than {MAX_INPUT_BYTES} bytes")
            _check_size([a, kw])
            from .chain import begin_tool_budget
            begin_tool_budget()
            self._erc1271_cache = {}
            return fn(self, *a, **kw)
        except Refused as e:
            return _no(name, str(e))
        except ChainError as e:
            return _no(name, str(e))
        except RpcRevert as e:
            return _no(name, f"chain read failed: {_short(e.message, 160)}")
        except RecursionError:
            return _no(name, "input is nested too deeply")
        except Exception as e:  # never crash the server or echo library internals
            return _no(name, f"bad input ({type(e).__name__})")
    wrapper.__name__ = fn.__name__
    return wrapper


class Tools:
    def __init__(self, rpc=None, allowlist=None):
        self.rpc = rpc or ReadOnlyRpc()
        self.allow = allowlist or Allowlist()
        self.w3 = Web3()
        self.contracts = {n: self.w3.eth.contract(abi=a) for n, a in ABIS.items()}

    # ---------------------------------------------------------------- helpers
    def chain(self, chain_id):
        cid = self.allow.check_chain(default_chain_id() if chain_id is None else chain_id)
        actual = self.rpc.chain_id()
        if actual != cid:
            raise Refused(f"wrong chain: requested chain id {cid} but the connected chain reports {actual}")
        return cid

    def contract_for(self, template, role="template"):
        return self.contracts["jobboard_escrow" if role == "jobboard_escrow" else ("erc20" if role == "erc20" else template)]

    def call(self, abi_name, address, fn, *args):
        data = self.contracts[abi_name].encode_abi(fn, args=list(args))
        res = self.rpc.request("eth_call", [{"to": address, "data": data}, "latest"])
        out_types = [o for o in self.contracts[abi_name].get_function_by_name(fn).abi.get("outputs", [])]
        if not res or res == "0x":
            return ()
        return self.w3.codec.decode([self._t(o) for o in out_types], bytes.fromhex(res[2:]))

    @staticmethod
    def _t(o):
        if o["type"].startswith("tuple"):
            return "(" + ",".join(Tools._t(c) for c in o["components"]) + ")" + o["type"][5:]
        return o["type"]

    def decode_revert(self, data, message):
        if isinstance(data, dict):
            data = data.get("data")
        if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
            sel = data[:10]
            if sel == "0x08c379a0":
                try:
                    from eth_abi import decode as abi_decode
                    return "revert: " + abi_decode(["string"], bytes.fromhex(data[10:]))[0]
                except Exception:
                    pass
            for name, abi in ABIS.items():
                for e in abi:
                    if e.get("type") == "error":
                        sig = e["name"] + "(" + ",".join(i["type"] for i in e["inputs"]) + ")"
                        if _hex(Web3.keccak(text=sig))[:10] == sel:
                            try:
                                from eth_abi import decode as abi_decode
                                vals = abi_decode([i["type"] for i in e["inputs"]], bytes.fromhex(data[10:]))
                                return f"revert {e['name']}({', '.join(str(_jsonable(v)) for v in vals)})"
                            except Exception:
                                return f"revert {e['name']}"
            return f"revert with unknown error selector {sel}"
        return f"revert: {message}"

    def address(self, v, field, allow_zero=False):
        if not isinstance(v, str) or not Web3.is_address(v):
            raise Refused(f"{field} must be a 20-byte hex address")
        a = Web3.to_checksum_address(v)
        if not allow_zero and a == Web3.to_checksum_address(ZERO):
            raise Refused(f"{field} must not be the zero address")
        return a

    def b32(self, v, field, allow_zero=True):
        if v is None and allow_zero:
            return b"\x00" * 32
        if isinstance(v, str) and len(v) == 66 and HEXDATA.fullmatch(v):
            b = bytes.fromhex(v[2:])
            if not allow_zero and b == b"\x00" * 32:
                raise Refused(f"{field} must not be zero")
            return b
        raise Refused(f"{field} must be a 32-byte hex value (0x + 64 hex chars); put only a hash on-chain, never text")

    def uint(self, v, field, bits=256):
        if isinstance(v, bool) or not isinstance(v, int):
            if isinstance(v, str) and 0 < len(v) <= 78 and v.isascii() and v.isdigit():
                v = int(v)
            else:
                raise Refused(f"{field} must be a whole number")
        if v < 0 or v >= 2**bits:
            raise Refused(f"{field} out of range")
        return v

    def _jobboard_pause(self, cid):
        """Read-only: JobBoard v3.5 paused() flag, or None if it cannot be read."""
        try:
            board = self.allow.template(cid, "jobboard")["address"]
            v = self.call("jobboard", board, "paused")[0]
            # Only a real bool counts; any other answer means the flag could not be read.
            return v if isinstance(v, bool) else None
        except Exception:
            return None

    # ---------------------------------------------------------------- read-only tools
    @guard
    def list_templates(self, chain_id=None):
        cid = self.allow.check_chain(default_chain_id() if chain_id is None else chain_id)
        e = self.allow.chain_entry(cid)
        items = []
        for n in TEMPLATES:
            t = e["templates"][n]
            items.append({"template": n, "version": t.get("version"), "address": t["address"], "chain_id": cid,
                          "title": INFO[n]["title"], "summary": INFO[n]["summary"], "status": "test build, not audited"})
            if n == "jobboard":
                pz = self._jobboard_pause(cid)
                if pz is not None:
                    items[-1]["paused"] = pz
                    if pz:
                        items[-1]["warnings"] = [PAUSED_WARNING]
        return _ok("list_templates", chain_id=cid, network=e["name"], templates=items,
                   payment_currency=self.allow.payment_currency(cid))

    @guard
    def get_template(self, template, chain_id=None):
        cid = self.allow.check_chain(default_chain_id() if chain_id is None else chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}: v0 templates are escrow, milestone, split, jobboard")
        t = self.allow.template(cid, template)
        acts = {k: {"function": v[0], "args": v[1], "meaning": v[2]} for k, v in ACTIONS[template].items()}
        out = {"template": template, "version": t.get("version"), "address": t["address"], "chain_id": cid,
               "title": INFO[template]["title"], "summary": INFO[template]["summary"], "create": INFO[template]["create"],
               "terms_fields": TERMS_FIELDS[template], "actions": acts,
               "limits": ["only hashes of off-chain documents go on-chain", "no personal information on-chain",
                          "payment currency is the pinned test currency (6 decimals)", "not audited"]}
        if template in ("escrow", "milestone"):
            out["limits"].append("the owner can pause new proposals and change the allowed payment assets")
        if template == "split":
            out["limits"].append('the split-v32 contract reports VERSION "split-v3.2" on-chain')
        if template == "jobboard":
            out["escrow_actions"] = {k: {"function": v[0], "args": v[1], "meaning": v[2]} for k, v in ACTIONS["jobboard_escrow"].items()}
            if t.get("escrow"):
                out["escrow_address"] = t["escrow"]
        abi = ABIS[template]
        out["abi_functions"] = sorted(f["name"] for f in abi if f["type"] == "function")
        return _ok("get_template", **out)

    # ---------------------------------------------------------------- terms
    def _terms(self, cid, template, terms, sender=None):
        """Returns (problems, normalized, calldata or None)."""
        if not isinstance(terms, dict):
            raise Refused("terms must be an object")
        p = []
        now = self.rpc.block_timestamp()
        floor = 3600
        token = self.allow.payment_currency(cid)
        t = dict(terms)

        def addr(field, required=True, allow_zero=False):
            v = t.get(field)
            if v in (None, "") and not required:
                return Web3.to_checksum_address(ZERO)
            try:
                return self.address(v, field, allow_zero=allow_zero)
            except Refused as e:
                p.append(str(e)); return None

        def num(field, default=None, bits=256):
            v = t.get(field, default)
            if v is None:
                p.append(f"{field} is required"); return None
            try:
                return self.uint(v, field, bits)
            except Refused as e:
                p.append(str(e)); return None

        def h(field, allow_zero=True):
            try:
                return self.b32(t.get(field), field, allow_zero)
            except Refused as e:
                p.append(str(e)); return None

        known = KNOWN_TERM_KEYS[template]
        for k in t:
            if k not in known:
                p.append(f"unknown terms field {_short(k, 40)!r} for {template}")

        def scan(v, path, depth=0):
            if depth > MAX_DEPTH:
                return
            if isinstance(v, str) and not v.startswith("0x") and (EMAIL.search(v) or PHONE.search(v)):
                p.append(f"{_short(path, 40)} looks like personal data (email or phone); nothing personal goes on-chain")
            elif isinstance(v, dict):
                for kk, vv in v.items():
                    scan(vv, f"{path}.{kk}", depth + 1)
            elif isinstance(v, (list, tuple)):
                for i, vv in enumerate(v):
                    scan(vv, f"{path}[{i}]", depth + 1)
        for k, v in t.items():
            scan(v, str(k))
        if t.get("terms_uri") or t.get("termsURI"):
            p.append("terms_uri must be empty: this draft puts no text on-chain, use terms_doc_hash")
        if t.get("token") and str(t.get("token")).lower() != token.lower():
            p.append(f"token must be the pinned test currency {token} on chain {cid}")

        if template in ("escrow", "milestone"):
            buyer, provider = addr("buyer"), addr("provider")
            if buyer and provider and buyer == provider:
                p.append("buyer and provider must be different addresses")
            if sender and buyer and provider and Web3.to_checksum_address(sender) not in (buyer, provider):
                p.append("from_address must be the buyer or the provider (only a party can propose)")
            price = num("price")
            if price is not None and not (0 < price <= 2**128 - 1):
                p.append("price must be between 1 and 2^128-1 base units")
            doc, ver = h("terms_doc_hash", False), h("terms_version")
            if ver == b"\x00" * 32:
                ver = Web3.keccak(text=template + "-terms-v0")
            expiry = num("offer_expiry", now + 2 * floor, 64)
            if expiry is not None and expiry < now + floor:
                p.append(f"offer_expiry must be at least {floor} seconds after now ({now + floor})")
            check = num("delivery_check", 0, 8)
            ms_in = t.get("milestones")
            escrow_short_form = ms_in is None and template == "escrow"
            if escrow_short_form and t.get("delivery_deadline") is not None:
                ms_in = [{"amount": price, "spec_hash": t.get("spec_hash"), "deadline": t.get("delivery_deadline")}]
            if escrow_short_form and ms_in is None:
                missing = [f for f in ("delivery_deadline", "spec_hash") if t.get(f) is None]
                p.append("missing required field: " + ", ".join(missing) +
                         " (escrow needs delivery_deadline and spec_hash, or a milestones list with exactly one entry)")
                ms_in = []
            elif not isinstance(ms_in, list) or not ms_in:
                p.append("milestones must be a non-empty list"); ms_in = []
            if template == "escrow" and len(ms_in) != 1 and not (escrow_short_form and not ms_in):
                p.append("escrow takes exactly one milestone")
            if template == "milestone" and len(ms_in) > 8:
                p.append("milestone takes at most 8 milestones")
            ms, total, prev = [], 0, None
            for i, m in enumerate(ms_in):
                if not isinstance(m, dict):
                    p.append(f"milestones[{i}] must be an object"); continue
                try:
                    amt = self.uint(m.get("amount"), f"milestones[{i}].amount")
                    sh = self.b32(m.get("spec_hash"), f"milestones[{i}].spec_hash", allow_zero=False)
                    eo = self.b32(m.get("expected_output_hash"), f"milestones[{i}].expected_output_hash")
                    dl = self.uint(m.get("deadline"), f"milestones[{i}].deadline", 64)
                except Refused as e:
                    p.append(str(e)); continue
                if amt == 0:
                    p.append(f"milestones[{i}].amount must be above 0")
                if check == 1 and eo == b"\x00" * 32:
                    p.append(f"milestones[{i}].expected_output_hash is required when delivery_check is 1")
                if check != 1 and eo != b"\x00" * 32:
                    p.append(f"milestones[{i}].expected_output_hash must be zero unless delivery_check is 1")
                if dl <= now:
                    p.append(f"milestones[{i}].deadline is in the past")
                if prev is not None and dl < prev + floor:
                    p.append(f"milestones[{i}].deadline must be at least {floor} seconds after the previous milestone")
                prev = dl; total += amt
                if template == "milestone":
                    rw = m.get("review_window", 86400)
                    try:
                        rw = self.uint(rw, f"milestones[{i}].review_window", 32)
                    except Refused as e:
                        p.append(str(e)); rw = 0
                    ms.append((amt, sh, eo, dl, rw))
                else:
                    ms.append((amt, sh, eo, dl))
            if price is not None and ms_in and total != price:
                p.append(f"milestone amounts add up to {total}, not the price {price}")
            deadline = ms[-1][3] if ms else None
            if t.get("delivery_deadline") is not None and deadline is not None:
                try:
                    if self.uint(t["delivery_deadline"], "delivery_deadline", 64) != deadline:
                        p.append("delivery_deadline must equal the last milestone deadline")
                except Refused as e:
                    p.append(str(e))
            arb = addr("arbiter", required=False, allow_zero=True)
            dto = num("dispute_timeout", 0, 32)
            fb = num("timeout_fallback", 0, 8)
            fbb = num("fallback_provider_bps", 0, 16)
            if fb is not None and fb > 3:
                p.append("timeout_fallback must be 0 (default), 1 (refund), 2 (release) or 3 (split)")
            if fb == 3 and fbb is not None and not (1 <= fbb <= 9999):
                p.append("fallback_provider_bps must be 1..9999 for the split fallback")
            if fb != 3 and fbb:
                p.append("fallback_provider_bps must be 0 unless timeout_fallback is 3 (split)")
            mdd = num("min_delivery_delay", 0, 32)
            norm = {"buyer": buyer, "provider": provider, "token": token, "price": price, "offer_expiry": expiry,
                    "delivery_deadline": deadline, "milestones": len(ms)}
            if None in (buyer, provider, price, expiry) or p:
                return p, norm, None
            T = (buyer, provider, Web3.to_checksum_address(token), price, doc, ver, expiry, deadline, ms)
            if template == "escrow":
                rw = num("review_window", 86400, 32)
                O = (arb, dto, fb, fbb, rw, check, mdd)
            else:
                O = (arb, dto, fb, fbb, check, mdd)
            data = self.contracts[template].encode_abi("propose", args=[T, O, ""])
            return p, norm, data

        if template == "split":
            buyer = addr("buyer")
            price = num("price")
            if price is not None and not (0 < price <= 2**128 - 1):
                p.append("price must be between 1 and 2^128-1 base units")
            doc, ver, spec = h("terms_doc_hash", False), h("terms_version"), h("spec_hash", False)
            if ver == b"\x00" * 32:
                ver = Web3.keccak(text="split-terms-v0")
            expiry = num("offer_expiry", now + 2 * floor, 64)
            if expiry is not None and expiry < now + floor:
                p.append(f"offer_expiry must be at least {floor} seconds after now ({now + floor})")
            deadline = num("delivery_deadline", None, 64)
            if deadline is not None and deadline <= now:
                p.append("delivery_deadline is in the past")
            rw = num("review_window", 86400, 32)
            dto = num("dispute_timeout", 0, 32)
            mdd = num("min_delivery_delay", 0, 32)
            fb = num("timeout_fallback", 0, 8)
            fbb = num("fallback_provider_bps", 0, 16)
            if fb == 3 and fbb is not None and not (1 <= fbb <= 9999):
                p.append("fallback_provider_bps must be 1..9999 for the split fallback")
            if fb != 3 and fbb:
                p.append("fallback_provider_bps must be 0 unless timeout_fallback is 3")
            arb = addr("arbiter", required=False, allow_zero=True)
            payees_in, shares = t.get("payees"), t.get("share_bps")
            payees = []
            if not isinstance(payees_in, list) or not payees_in:
                p.append("payees must be a non-empty list")
            else:
                if len(payees_in) > MAX_PAYEES:
                    p.append(f"too many payees (at most {MAX_PAYEES})")
                for i, a in enumerate(payees_in):
                    try:
                        payees.append(self.address(a, f"payees[{i}]"))
                    except Refused as e:
                        p.append(str(e))
                if len(set(payees)) != len(payees):
                    p.append("payees must be distinct")
                if buyer and buyer in payees:
                    p.append("the buyer cannot be a payee")
            sh = []
            if not isinstance(shares, list) or (isinstance(payees_in, list) and len(shares) != len(payees_in)):
                p.append("share_bps must be a list with one entry per payee")
            else:
                for i, s in enumerate(shares):
                    try:
                        sh.append(self.uint(s, f"share_bps[{i}]", 16))
                    except Refused as e:
                        p.append(str(e))
                if sh and sum(sh) != 10000:
                    p.append(f"share_bps must add up to 10000 (got {sum(sh)})")
                if any(s == 0 for s in sh):
                    p.append("every settlement fraction must be above 0")
            if sender and buyer and payees and Web3.to_checksum_address(sender) not in [buyer] + payees:
                p.append("from_address must be the buyer or a payee")
            norm = {"buyer": buyer, "price": price, "payees": payees, "share_bps": sh, "offer_expiry": expiry, "delivery_deadline": deadline}
            if p:
                return p, norm, None
            T = (buyer, Web3.to_checksum_address(token), price, doc, ver, spec, Web3.to_checksum_address(ZERO), 0,
                 expiry, deadline, rw, dto, mdd, fb, fbb, arb, payees, sh)
            return p, norm, self.contracts["split"].encode_abi("propose", args=[T, ""])

        if template == "jobboard":
            budget = num("budget", None)
            if budget is not None and not (0 < budget <= 2**128 - 1):
                p.append("budget must be between 1 and 2^128-1 base units")
            spec, doc = h("spec_hash", False), h("terms_doc_hash", False)
            commit_end = num("commit_end", now + 2 * floor, 64)
            reveal_start = num("reveal_start", commit_end, 64)
            reveal_end = num("reveal_end", (reveal_start or now) + 2 * floor, 64)
            offer_validity = num("offer_validity", 2 * floor, 32)
            rw = num("review_window", 86400, 32)
            dto = num("dispute_timeout", 0, 32)
            arb = addr("arbiter", required=False, allow_zero=True)
            mdd = num("min_delivery_duration", 0, 32)
            mcv = num("min_completed_value", 0)
            setup = num("setup", 0, 8)
            bond = num("bond", 0)
            aw = num("arbiter_window", 0, 32)
            allow_list_in = t.get("allow_list") or []
            allow_list = []
            if not isinstance(allow_list_in, list):
                p.append("allow_list must be a list")
            elif len(allow_list_in) > MAX_ALLOW_LIST:
                p.append(f"allow_list has more than {MAX_ALLOW_LIST} entries")
            else:
                for i, a in enumerate(allow_list_in):
                    try:
                        allow_list.append(self.address(a, f"allow_list[{i}]"))
                    except Refused as e:
                        p.append(str(e))
            allow_on = bool(t.get("allow_list_on", bool(allow_list)))
            if allow_on and not allow_list:
                p.append("allow_list_on is true but allow_list is empty")
            if commit_end is not None and commit_end < now + floor:
                p.append(f"commit_end must be at least {floor} seconds after now ({now + floor})")
            if None not in (commit_end, reveal_start) and reveal_start < commit_end:
                p.append("reveal_start must not be before commit_end")
            if None not in (reveal_start, reveal_end) and reveal_end < reveal_start + floor:
                p.append(f"reveal_end must be at least {floor} seconds after reveal_start")
            if offer_validity is not None and offer_validity < floor:
                p.append(f"offer_validity must be at least {floor} seconds")
            if arb and arb == Web3.to_checksum_address(ZERO) and not bond:
                p.append("bond must be above 0 when there is no arbiter")
            if bond and budget and bond > budget:
                p.append("bond cannot be above the budget")
            if setup not in (0, 1, None):
                p.append("setup must be 0 (direct) or 1 (relay)")
            norm = {"budget": budget, "commit_end": commit_end, "reveal_start": reveal_start, "reveal_end": reveal_end,
                    "allow_list": allow_list, "bond": bond}
            if p:
                return p, norm, None
            P = (budget, spec, doc, commit_end, reveal_start, reveal_end, offer_validity, rw, dto, arb, mdd, mcv,
                 allow_on, setup, False, bond, aw)
            fn = "postQualifiedJob" if terms.get("qualified") is True else "postJob"
            return p, norm, self.contracts["jobboard"].encode_abi(fn, args=[P, allow_list])
        raise Refused(f"unknown template {template!r}")

    @guard
    def validate_terms(self, template, terms, chain_id=None, from_address=None):
        cid = self.chain(chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}")
        problems, norm, data = self._terms(cid, template, terms, from_address)
        res = {"template": template, "chain_id": cid, "valid_locally": not problems, "problems": problems,
               "normalized": _jsonable(norm)}
        if not problems and from_address and data:
            sim = self._simulate(cid, from_address, self.allow.template(cid, template)["address"], data)
            res["simulation"] = sim
            res["valid"] = sim["success"]
        elif not problems:
            res["note"] = "pass from_address to also run an eth_call simulation against the chain"
        return _ok("validate_terms", **res) if not problems else _no("validate_terms", problems, **res)

    @guard
    def quote_deal(self, template, price, chain_id=None, milestone_count=None):
        cid = self.chain(chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}")
        price = self.uint(price, "price")
        if price > 2**128 - 1:
            raise Refused("price must be at most 2^128-1 base units")
        t = self.allow.template(cid, template)
        token = self.allow.payment_currency(cid)
        if template in ("escrow", "milestone"):
            mc = 1 if milestone_count is None else self.uint(milestone_count, "milestone_count", 8)
            if not 1 <= mc <= 8:
                raise Refused("milestone_count must be between 1 and 8")
            q = self.call(template, t["address"], "quoteFeeTerms", Web3.to_checksum_address(token), price, mc)[0]
            bps = int(q[2])
        elif template == "split":
            q = self.call("split", t["address"], "quoteFeeTerms", price)[0]
            bps = int(q[2])
        else:
            pol = self.call("jobboard", t["address"], "FEE_POLICY")[0]
            data = "0x" + Web3.keccak(text="quote(address,uint256,uint8)")[:4].hex()
            from eth_abi import encode as abi_encode, decode as abi_decode
            data += abi_encode(["address", "uint256", "uint8"], [Web3.to_checksum_address(token), price, 1]).hex()
            res = self.rpc.request("eth_call", [{"to": pol, "data": data}, "latest"])
            bps = int(abi_decode(["uint16", "uint256"], bytes.fromhex(res[2:]))[0])
        fee = price * bps // 10000
        return _ok("quote_deal", template=template, chain_id=cid, price=price, fee_bps=bps, fee_on_success=fee,
                   payout_on_success=price - fee, note="Fee is taken only from amounts paid to the provider side; refunds carry no fee. For split and milestone the fee is rounded down on each payout, so the total can be slightly lower. Estimate from the current fee setting.")

    # ---------------------------------------------------------------- simulation and prepare
    def _simulate(self, cid, sender, to, data, value=0):
        tx = {"from": Web3.to_checksum_address(sender), "to": Web3.to_checksum_address(to), "data": data, "value": hex(value)}
        out = {"success": False, "return_data": None, "revert_reason": None, "gas_estimate": None}
        try:
            r = self.rpc.request("eth_call", [tx, "latest"])
            out["success"], out["return_data"] = True, r
        except RpcRevert as e:
            out["revert_reason"] = self.decode_revert(e.data, e.message)
            return out
        try:
            out["gas_estimate"] = int(self.rpc.request("eth_estimateGas", [tx]), 16)
        except RpcRevert as e:
            out["gas_estimate_error"] = self.decode_revert(e.data, e.message)
        return out

    def _bundle(self, tool, cid, sender, to, data, template, role, summary):
        sender = self.address(sender, "from_address")
        self.allow.check_target(cid, to, template if role != "erc20" else "payment_currency", role)
        code = self.rpc.code(to)
        if not code or code == "0x":
            raise Refused(f"target {to} has no code on chain {cid}")
        abi_name = "jobboard_escrow" if role == "jobboard_escrow" else ("erc20" if role == "erc20" else template)
        decoded = self._decode(data, abi_name)
        sim = self._simulate(cid, sender, to, data)
        tx = {"from": sender, "to": Web3.to_checksum_address(to), "data": data, "value": "0x0", "chainId": cid}
        if sim.get("gas_estimate"):
            tx["gas"] = hex(sim["gas_estimate"] * 12 // 10)
        res = {"unsigned_transaction": tx, "chain_id": cid, "calldata_keccak256": _hex(Web3.keccak(hexstr=data)),
               "decoded": decoded, "summary": summary, "simulation": sim, "gas_estimate": sim.get("gas_estimate"),
               "signed": False, "sent": False,
               "next_step": "Check the decoded call and summary against what you intend. If they match, sign with your own wallet. This server cannot sign or send."}
        if not sim["success"]:
            return _no(tool, f"simulation reverted: {sim['revert_reason']}", **res)
        return _ok(tool, **res)

    def _decode(self, data, abi_name):
        """Decode calldata with the ABI of the contract it is sent to (never another contract's ABI)."""
        c = self.contracts[abi_name]
        try:
            fn, args = c.decode_function_input(data)
        except Exception:
            return {"contract": abi_name, "function": None, "args": None,
                    "note": f"calldata does not match any function of {abi_name}"}
        out = {"contract": abi_name, "function": fn.fn_name, "args": _jsonable(dict(args))}
        # Re-encode with the overload whose selector matches, in the ABI's input order.
        again = None
        try:
            cands = [c.get_function_by_selector(data[:10])]
        except Exception:
            cands = [fn]
        for cand in cands:
            try:
                trial = cand(*[_tuplify(args[i["name"]]) for i in cand.abi.get("inputs", [])])._encode_transaction_data()
            except Exception:
                continue
            if trial[:10].lower() == data[:10].lower():
                again = trial
                break
        out["canonical"] = bool(again) and again.lower() == data.lower()
        return out

    @guard
    def prepare_create_deal(self, template, terms, from_address, chain_id=None):
        cid = self.chain(chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}")
        problems, norm, data = self._terms(cid, template, terms, from_address)
        if problems:
            return _no("prepare_create_deal", problems, template=template, chain_id=cid)
        to = self.allow.template(cid, template)["address"]
        what = "post a job" if template == "jobboard" else "propose a deal"
        summary = f"Unsigned transaction: {from_address} would {what} on {INFO[template]['title']} ({template}) at {to} on chain {cid}. Nothing is signed or sent."
        return self._bundle("prepare_create_deal", cid, from_address, to, data, template, "template", summary)

    def _arg(self, name, args, cid):
        v = args.get(name)
        if name in ("deal_id", "job_id", "bid_id", "price", "provider_gross", "max_steps", "hint"):
            return self.uint(v, name)
        if name == "index":
            return self.uint(v, name, 8)
        if name in ("deadline", "offer_expiry"):
            return self.uint(v, name, 64)
        if name == "provider_bps":
            return self.uint(v, name, 16)
        if name in ("expected_terms_hash",):
            return self.b32(v, name, allow_zero=False)
        if name in ("deliverable_hash",):
            return self.b32(v, name, allow_zero=False)
        if name in ("spec_hash_echo", "spec_echo", "reason_hash", "ruling_hash", "commit_hash", "bid_doc_hash", "salt"):
            return self.b32(v, name)
        if name == "token":
            pinned = Web3.to_checksum_address(self.allow.payment_currency(cid))
            if v in (None, ""):
                return pinned
            if self.address(v, "token") != pinned:
                raise Refused(f"token must be the pinned test currency {pinned} on chain {cid}")
            return pinned
        if name == "arbiter_sig":
            if v in (None, "", "0x"):
                return b""
            if isinstance(v, str) and HEXDATA.fullmatch(v):
                if (len(v) - 2) // 2 > MAX_SIG_BYTES:
                    raise Refused(f"arbiter_sig is longer than {MAX_SIG_BYTES} bytes")
                return bytes.fromhex(v[2:])
            raise Refused("arbiter_sig must be even-length hex (0x...) or empty")
        if name == "posting":
            raise Refused("use prepare_create_deal for posting a job")
        raise Refused(f"unsupported argument {name}")

    @guard
    def prepare_action(self, template, action, from_address, args=None, chain_id=None, escrow=False):
        cid = self.chain(chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise Refused("args must be an object")
        args = dict(args)
        if not isinstance(action, str):
            raise Refused("action must be a name")
        if escrow not in (True, False):
            raise Refused("escrow must be true or false")
        if escrow and template != "jobboard":
            raise Refused("escrow=true is only for JobBoard escrow deals (template jobboard)")
        role = "template"
        key = template
        if template == "jobboard" and (escrow or action.startswith("escrow_")):
            role, key = "jobboard_escrow", "jobboard_escrow"
            action = action.removeprefix("escrow_")
        table = ACTIONS[key]
        if action not in table:
            raise Refused(f"unknown action {_short(action)!r} for {template}: allowed actions are {', '.join(sorted(table))}")
        fn, names, meaning = table[action]
        extra = sorted(set(args) - set(names))
        if extra:
            raise Refused(f"unexpected argument(s) for {action}: {', '.join(_short(x, 40) for x in extra[:5])}; "
                          f"expected {', '.join(names) or 'none'}")
        t = self.allow.template(cid, template)
        to = t["escrow"] if role == "jobboard_escrow" else t["address"]
        if role == "jobboard_escrow" and not t.get("escrow"):
            raise Refused("the JobBoard escrow address is not pinned for this chain in this draft")
        vals = []
        for n in names:
            if n == "posting" or n == "allow_list":
                raise Refused("use prepare_create_deal to post a job")
            vals.append(self._arg(n, args, cid))
        if key == "jobboard" and action == "arbiter_accept":
            self._check_jobboard_arbiter_accept(cid, to, from_address, vals)
        # state check where the deal state is easy to read
        state = None
        if "deal_id" in names and key in ALLOWED_STATES and action in ALLOWED_STATES[key]:
            state = int(self.call(key, to, "stateOf", vals[0])[0])
            if state not in ALLOWED_STATES[key][action]:
                nm = STATE_NAMES[key][state] if state < len(STATE_NAMES[key]) else str(state)
                allowed = ", ".join(STATE_NAMES[key][s] for s in sorted(ALLOWED_STATES[key][action]))
                raise Refused(f"action {action} is not allowed while deal {vals[0]} is {nm}; it needs state {allowed}")
        data = self.contracts[key].encode_abi(fn, args=vals)
        summary = f"Unsigned transaction: {from_address} would call {fn} on {template} at {to} (chain {cid}): {meaning}. Nothing is signed or sent."
        return self._bundle("prepare_action", cid, from_address, to, data, template, role, summary)

    def _check_jobboard_arbiter_accept(self, cid, board, from_address, vals):
        """JobBoard v3.5 arbiterAccept(jobId, bidId): job open, job names an arbiter, caller is that arbiter, bid revealed."""
        job_id, bid_id = vals
        sender = self.address(from_address, "from_address")
        try:
            j = self.call("jobboard", board, "getJob", job_id)[0]
        except RpcRevert:
            raise Refused(f"job {job_id} not found on jobboard")
        st = int(j[1])
        if st == 0:
            raise Refused(f"job {job_id} not found on jobboard")
        if st != 1:
            nm = STATE_NAMES["jobboard"][st] if st < len(STATE_NAMES["jobboard"]) else str(st)
            raise Refused(f"arbiter_accept needs the job Open; job {job_id} is {nm}")
        arb = cs_(j[14])
        if arb == cs_(ZERO_ADDR):
            raise Refused(f"job {job_id} names no arbiter, so there is nothing for an arbiter to accept")
        if sender.lower() != arb.lower():
            raise Refused(f"arbiter_accept can only be sent by the job's arbiter {arb}")
        try:
            bid = self.call("jobboard", board, "getBid", job_id, bid_id)[0]
        except RpcRevert:
            raise Refused(f"bid {bid_id} not found on job {job_id}")
        names = [c["name"] for c in self.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
        bf = dict(zip(names, bid))
        if cs_(bf["bidder"]) == cs_(ZERO_ADDR):
            raise Refused(f"bid {bid_id} not found on job {job_id}")
        if not bool(bf["revealed"]):
            raise Refused(f"bid {bid_id} on job {job_id} is not revealed yet")
        th = _hx(bf["termsHash"])
        if bool(self.call("jobboard", board, "arbiterAccepted", bytes.fromhex(th[2:]))[0]):
            raise Refused(f"the arbiter has already accepted the terms of bid {bid_id} on job {job_id}")

    @guard
    def prepare_approval(self, from_address, spender, amount, chain_id=None, template=None):
        cid = self.chain(chain_id)
        spender = self.address(spender, "spender")
        amount = self.uint(amount, "amount")
        if amount == 0:
            raise Refused("amount must be above 0")
        if amount > MAX_APPROVAL or amount >= 2**255:
            raise Refused("amount refused: approvals must be for a limited amount (below 2^128), never unlimited")
        targets = self.allow.targets(cid)
        hit = targets.get(spender.lower())
        if hit is None or hit[0] == "payment_currency":
            raise Refused(f"spender {spender} is not a pinned template contract on chain {cid}")
        if template and hit[0] != template:
            raise Refused(f"spender {spender} belongs to {hit[0]}, not {template}")
        token = self.allow.payment_currency(cid)
        data = self.contracts["erc20"].encode_abi("approve", args=[spender, amount])
        spender_name = "the JobBoard escrow" if hit[1] == "jobboard_escrow" else hit[0]
        summary = (f"Unsigned transaction: {from_address} would allow {spender_name} at {spender} to pull up to {amount} base units "
                   f"of the test currency {token} (chain {cid}). Nothing is signed or sent.")
        return self._bundle("prepare_approval", cid, from_address, token, data, None, "erc20", summary)

    def _parse_chain_value(self, v, field):
        if isinstance(v, bool):
            raise Refused(f"{field} must be a whole number")
        if isinstance(v, int):
            return v
        if isinstance(v, str) and 0 < len(v) <= 10 and v.isascii() and v.isdigit():
            return int(v)
        if isinstance(v, str) and v.startswith("0x") and 2 < len(v) <= 18 and all(ch in "0123456789abcdefABCDEF" for ch in v[2:]):
            return int(v, 16)
        raise Refused(f"{field} must be a whole number")

    def _parse_value(self, v):
        if v is None:
            return 0
        if isinstance(v, bool):
            raise Refused("value must be 0")
        if isinstance(v, int):
            return v
        if isinstance(v, str) and len(v) <= 80:
            try:
                if v.startswith("0x"):
                    h = v[2:]
                    return int(h, 16) if h and len(h) <= 66 and all(ch in "0123456789abcdefABCDEF" for ch in h) else -1
                return int(v) if v.isascii() and v.isdigit() else -1
            except ValueError:
                return -1
        raise Refused("value must be 0")

    @guard
    def simulate_tx(self, unsigned_transaction, chain_id=None):
        tx = unsigned_transaction
        if not isinstance(tx, dict):
            raise Refused("unsigned_transaction must be an object")
        for bad in ("signature", "r", "s", "v", "yParity", "raw", "private_key", "privateKey", "mnemonic", "seed"):
            if bad in tx:
                raise Refused(f"field {bad!r} refused: this server only handles unsigned transactions")
        unknown = sorted(set(tx) - TX_FIELDS)
        if unknown:
            raise Refused(f"unexpected transaction field(s): {', '.join(_short(x, 40) for x in unknown[:5])}")
        tx_chain = tx.get("chainId")
        if chain_id is None and tx_chain is None:
            raise Refused("chain id missing: give chainId in the transaction or chain_id")
        if chain_id is not None:
            cid = self.chain(chain_id)
            if tx_chain is not None and self._parse_chain_value(tx_chain, "transaction chainId") != cid:
                raise Refused(f"wrong chain: transaction chainId {_short(tx_chain, 20)} does not match requested chain {cid}")
        else:
            cid = self.chain(self._parse_chain_value(tx_chain, "transaction chainId"))
        to = tx.get("to")
        template, role = self.allow.check_target(cid, to)
        abi_name = "jobboard_escrow" if role == "jobboard_escrow" else ("erc20" if role == "erc20" else template)
        if self._parse_value(tx.get("value", "0x0")) != 0:
            raise Refused("value must be 0: these templates are paid in the test currency, not native ETH")
        data = tx.get("data")
        if not isinstance(data, str) or len(data) < 10 or not HEXDATA.fullmatch(data):
            raise Refused("data must be hex calldata (0x followed by an even number of hex digits, at least 4 bytes)")
        if len(data) > MAX_CALLDATA_HEX:
            raise Refused("data is too long")
        decoded = self._decode(data, abi_name)
        if decoded["function"] is None:
            raise Refused(f"calldata does not match any function of the target contract ({abi_name})")
        if not decoded.get("canonical"):
            raise Refused("calldata has extra or non-standard bytes after the encoded call; refused")
        fn = decoded["function"]
        if fn not in SIMULATE_ALLOWED[abi_name]:
            raise Refused(f"{fn} on {abi_name} is not a deal function this server checks; refused")
        warnings = []
        if abi_name == "erc20":
            spender = Web3.to_checksum_address(decoded["args"]["spender"])
            amount = int(decoded["args"].get("value", decoded["args"].get("amount", 0)))
            hit = self.allow.targets(cid).get(spender.lower())
            if hit is None or hit[0] == "payment_currency":
                raise Refused(f"approval spender {spender} is not a pinned template contract on chain {cid}")
            if amount == 0:
                warnings.append("approval amount is 0, which removes an existing approval")
            elif amount > MAX_APPROVAL:
                raise Refused("approval amount refused: approvals must be for a limited amount (below 2^128), never unlimited")
        sender = tx.get("from")
        if sender is None:
            sender = ZERO
            warnings.append("no from address given; simulated as the zero address, so role checks may not apply")
        else:
            sender = self.address(sender, "from", allow_zero=True)
        sim = self._simulate(cid, sender, to, data)
        out = {"chain_id": cid, "to": Web3.to_checksum_address(to), "target": {"template": template, "role": role},
               "decoded": decoded, "simulation": sim, "warnings": warnings,
               "calldata_keccak256": _hex(Web3.keccak(hexstr=data))}
        return _ok("simulate_tx", **out) if sim["success"] else _no("simulate_tx", f"simulation reverted: {sim['revert_reason']}", **out)

    # ---------------------------------------------------------------- status
    @guard
    def get_deal_status(self, template, deal_id, chain_id=None, escrow=False):
        cid = self.chain(chain_id)
        if template not in TEMPLATES:
            raise Refused(f"unknown template {_short(template)!r}")
        deal_id = self.uint(deal_id, "deal_id")
        t = self.allow.template(cid, template)
        try:
            if template in ("escrow", "milestone"):
                a, pr = self.call(template, t["address"], "getAgreement", deal_id)
                st = int(pr[0])
                k = 1 if template == "milestone" else 0  # milestone Progress has an extra milestoneStartedAt field
                out = {"state": st, "state_name": STATE_NAMES[template][st], "buyer": a[0][0], "provider": a[0][1],
                       "price": a[0][3], "offer_expiry": a[0][6], "delivery_deadline": a[0][7], "milestones": len(a[0][8]),
                       "arbiter": a[1][0], "terms_hash": _hex(pr[3]), "released": pr[9 + k], "fee_charged": pr[10 + 2 * k],
                       "paid_to_provider": pr[11 + 2 * k]}
                if template == "milestone":
                    out["current_milestone"] = pr[4]
            elif template == "split":
                a, f, pr = self.call("split", t["address"], "getDeal", deal_id)
                st = int(pr[0])
                out = {"state": st, "state_name": STATE_NAMES["split"][st], "buyer": a[0], "price": a[2],
                       "payees": list(a[16]), "share_bps": list(a[17]), "offer_expiry": a[8], "delivery_deadline": a[9],
                       "arbiter": a[15], "terms_hash": _hex(pr[13]), "paid_to_payees": pr[14], "fee_charged": pr[15],
                       "refunded_to_buyer": pr[16]}
            elif template == "jobboard" and escrow:
                if not t.get("escrow"):
                    raise Refused("JobBoard escrow address not pinned for this chain")
                d = self.call("jobboard_escrow", t["escrow"], "getDeal", deal_id)[0]
                st = int(d[0])
                if st == 0:
                    raise Refused(f"JobBoard escrow deal {deal_id} not found (chain {cid}): no deal was opened with this id")
                names = STATE_NAMES["jobboard_escrow"]
                out = {"escrow": True, "state": st, "state_name": names[st] if st < len(names) else str(st),
                       "buyer": d[12], "provider": d[13], "arbiter": d[14], "price": d[16], "paid": d[17], "fee": d[18],
                       "deadline": d[11], "terms_hash": _hex(d[22])}
            else:
                j = self.call("jobboard", t["address"], "getJob", deal_id)[0]
                aw = self.call("jobboard", t["address"], "getAward", deal_id)[0]
                st = int(j[1])
                if st == 0:
                    raise Refused(f"job {deal_id} not found on jobboard (chain {cid})")
                out = {"state": st, "state_name": STATE_NAMES["jobboard"][st], "buyer": j[0], "budget": j[15],
                       "commit_end": j[6], "reveal_start": j[7], "reveal_end": j[8], "award_bid_id": aw[0],
                       "award_phase": aw[1],
                       "award_phase_name": AWARD_PHASE_NAMES[int(aw[1])] if int(aw[1]) < len(AWARD_PHASE_NAMES) else str(aw[1]),
                       "winner_found": aw[3]}
        except RpcRevert as e:
            raise Refused(f"deal {deal_id} not found on {template} (chain {cid}): {self.decode_revert(e.data, e.message)}")
        extra = {}
        if template == "jobboard":
            pz = self._jobboard_pause(cid)
            if pz is not None:
                extra["paused"] = pz
                if pz:
                    extra["warnings"] = [PAUSED_WARNING]
        return _ok("get_deal_status", template=template, deal_id=deal_id, chain_id=cid, **_jsonable(out), **extra)

    @guard
    def explain_deal(self, template=None, deal_id=None, unsigned_transaction=None, chain_id=None, escrow=False):
        if unsigned_transaction is not None:
            s = self.simulate_tx(unsigned_transaction, chain_id)
            d = s.get("decoded") or {}
            text = (f"This unsigned transaction calls {d.get('function')} on {d.get('contract')} at {s.get('to')}. "
                    f"Arguments: {json.dumps(d.get('args'), default=str)}. ")
            text += "Simulation succeeded." if s.get("ok") else "Simulation would fail: " + "; ".join(s.get("refused", []))
            text += " Nothing is signed or sent by this server. Check it matches your intent before signing in your own wallet."
            return _ok("explain_deal", explanation=text, simulation=s.get("simulation"), decoded=d) if s.get("ok") else _no("explain_deal", s.get("refused"), explanation=text)
        if template is None or deal_id is None:
            raise Refused("give template and deal_id, or an unsigned_transaction")
        st = self.get_deal_status(template, deal_id, chain_id, escrow)
        if not st["ok"]:
            return _no("explain_deal", st["refused"])
        name = st["state_name"]
        if template == "jobboard" and escrow:
            nxt = JB_ESCROW_NEXT_STEPS.get(name, "No standard next step is listed for this state.")
            title = "Job board escrow"
        else:
            nxt = NEXT_STEPS.get((template, name), "No standard next step is listed for this state.")
            title = INFO[template]["title"]
        text = (f"{title} {deal_id} on chain {st['chain_id']} is {name}. {nxt} "
                "Amounts are in base units of the test currency (6 decimals). Testnet or local chain only, not audited, not a legal service. Not legal advice.")
        if template == "jobboard" and st.get("paused") is True:
            text += " Warning: " + PAUSED_WARNING
        return _ok("explain_deal", explanation=text, status=st)


NEXT_STEPS = {
    ("escrow", "Proposed"): "The other party can accept, or a party can cancel before funding.",
    ("escrow", "Accepted"): "The buyer can fund the deal.",
    ("escrow", "Funded"): "The provider can deliver. If nothing is delivered, anyone can refund the buyer after the delivery deadline. A dispute can only be opened after delivery, during the review window.",
    ("escrow", "Delivered"): "The buyer can release payment. After the review window, anyone can claim the payment for the provider. During the review window, either party can open a dispute.",
    ("escrow", "Disputed"): "If the deal names an arbiter, the arbiter can rule before the dispute timeout. After the timeout, anyone can apply the timeout fallback in the terms.",
    ("split", "Proposed"): "Parties opt in with accept.",
    ("split", "Accepted"): "The buyer can fund the deal.",
    ("split", "Funded"): "The lead can deliver. If nothing is delivered, anyone can refund the buyer after the delivery deadline.",
    ("split", "Delivered"): "The buyer can approve, or anyone can release after review. During the review window, the buyer or the lead can open a dispute.",
    ("split", "Disputed"): "If the deal names an arbiter, the arbiter can rule before the dispute timeout; after it, anyone can apply the timeout fallback. The buyer can still approve.",
    ("jobboard", "Open"): "Bidders commit, then reveal; the board offers the lowest eligible bid first; the buyer may pass over a candidate and fund a later bid.",
    ("jobboard", "Funded"): "The deal runs in the JobBoard escrow.",
}
for k in list(NEXT_STEPS):
    if k[0] == "escrow":
        NEXT_STEPS[("milestone", k[1])] = NEXT_STEPS[k]
for t in ("escrow", "milestone", "split"):
    for s in ("Completed", "Refunded", "MutuallyCancelled", "Cancelled", "Released", "Withdrawn", "Expired", "Settled",
              "Countered", "SplitProviderMinority", "CompletedMutual"):
        NEXT_STEPS.setdefault((t, s), "This deal has ended; parties can withdraw any claimable balance.")

JB_ESCROW_NEXT_STEPS = {
    "Funded": "The provider can deliver. If nothing is delivered, anyone can refund the buyer after the deadline.",
    "Delivered": "The buyer can release payment. After the review window, anyone can claim the payment for the provider. During the review window, only the buyer can open a dispute.",
    "Disputed": "If the deal names an arbiter, the arbiter can rule before the dispute timeout. After the timeout, anyone can settle the dispute.",
}
for s in ("Completed", "Refunded", "MutuallyCancelled", "SplitProviderMinority", "CompletedMutual", "Settled"):
    JB_ESCROW_NEXT_STEPS[s] = "This deal has ended; parties can withdraw any claimable balance."

TERMS_FIELDS = {
    "escrow": {"buyer": "address", "provider": "address", "price": "base units (6 decimals)", "terms_doc_hash": "bytes32 hash",
               "terms_version": "bytes32", "offer_expiry": "unix time, default now + 2 h",
               "delivery_deadline": "unix time (single milestone)", "spec_hash": "bytes32 (single milestone)",
               "milestones": "optional list of {amount, spec_hash, expected_output_hash, deadline}; escrow needs exactly 1",
               "arbiter": "optional address", "dispute_timeout": "seconds, 0 = default", "timeout_fallback": "0 default, 1 refund, 2 release, 3 split",
               "fallback_provider_bps": "1..9999 only for split fallback", "review_window": "seconds, 0 = default",
               "delivery_check": "0 echo spec (default), 1 exact output hash, 2 none", "min_delivery_delay": "seconds"},
    "split": {"buyer": "address", "price": "base units", "payees": "list of addresses", "share_bps": "list, adds to 10000",
              "spec_hash": "bytes32", "terms_doc_hash": "bytes32", "offer_expiry": "unix time", "delivery_deadline": "unix time",
              "review_window": "seconds", "dispute_timeout": "seconds", "arbiter": "optional address",
              "timeout_fallback": "0 default, 1 refund, 2 release, 3 split", "fallback_provider_bps": "split fallback only"},
    "jobboard": {"budget": "base units", "spec_hash": "bytes32", "terms_doc_hash": "bytes32", "commit_end": "unix time",
                 "reveal_start": "unix time", "reveal_end": "unix time", "offer_validity": "seconds", "review_window": "seconds",
                 "dispute_timeout": "seconds", "arbiter": "optional address", "bond": "base units, required if no arbiter, at most the job's budget",
                 "allow_list": "optional list of bidder addresses", "setup": "0 direct, 1 relay"},
}
KNOWN_TERM_KEYS = {
    "escrow": {"buyer", "provider", "price", "terms_doc_hash", "terms_version", "offer_expiry", "delivery_deadline",
               "spec_hash", "milestones", "arbiter", "dispute_timeout", "timeout_fallback", "fallback_provider_bps",
               "review_window", "delivery_check", "min_delivery_delay", "token", "terms_uri", "termsURI"},
    "split": {"buyer", "price", "payees", "share_bps", "spec_hash", "terms_doc_hash", "terms_version", "offer_expiry",
              "delivery_deadline", "review_window", "dispute_timeout", "min_delivery_delay", "arbiter",
              "timeout_fallback", "fallback_provider_bps", "token", "terms_uri", "termsURI"},
    "jobboard": {"budget", "spec_hash", "terms_doc_hash", "commit_end", "reveal_start", "reveal_end", "offer_validity",
                 "review_window", "dispute_timeout", "arbiter", "bond", "allow_list", "allow_list_on", "setup",
                 "min_delivery_duration", "min_completed_value", "arbiter_window", "qualified", "token",
                 "terms_uri", "termsURI"},
}
KNOWN_TERM_KEYS["milestone"] = KNOWN_TERM_KEYS["escrow"]

TERMS_FIELDS["milestone"] = dict(TERMS_FIELDS["escrow"], milestones="list of 1..8 {amount, spec_hash, expected_output_hash, deadline, review_window}")


# ------------------------------------------------------------------ third pass: counter-proposals and signature flows
from . import signing_check as SC

SIG_KINDS = {
    "mutual_cancel": ("escrow", "milestone"),
    "split_accept": ("split",),
    "mutual_settle": ("split",),
    "arbiter_accept": ("split", "jobboard"),
    "step_in_reaccept": ("jobboard",),
    "step_in_fund": ("jobboard",),
}
SIG_HEX = re.compile(r"0x[0-9a-fA-F]{130}")
ZERO_ADDR = "0x" + "0" * 40


def _hx(b):
    return "0x" + bytes(b).hex()


def _prepare_counter_proposal(self, template, parent_deal_id, terms, from_address, chain_id=None):
    cid = self.chain(chain_id)
    if template not in ("escrow", "milestone"):
        raise Refused("counter-proposals exist only for escrow and milestone")
    parent_deal_id = self.uint(parent_deal_id, "parent_deal_id")
    sender = self.address(from_address, "from_address")
    t = self.allow.template(cid, template)
    addr = t["address"]
    try:
        a, pr = self.call(template, addr, "getAgreement", parent_deal_id)
    except RpcRevert:
        raise Refused(f"deal {parent_deal_id} not found on {template}")
    state = int(pr[0])
    if state != 1:
        nm = STATE_NAMES[template][state] if state < len(STATE_NAMES[template]) else str(state)
        raise Refused(f"counter-proposal refused: parent deal {parent_deal_id} is {nm}; it must be Proposed")
    buyer, provider, proposer = cs_(a[0][0]), cs_(a[0][1]), cs_(a[3])
    counterparty = provider if proposer == buyer else buyer
    if sender != counterparty:
        raise Refused("only the counterparty of the parent proposal (the party that did not propose it) can counter-propose")
    now = self.rpc.block_timestamp()
    if now > int(a[0][6]):
        raise Refused("the parent offer has expired")
    if not isinstance(terms, dict):
        raise Refused("terms must be an object")
    for f, want in (("buyer", buyer), ("provider", provider)):
        if f in terms and self.address(terms[f], f) != want:
            raise Refused(f"{f} must stay the same as in the parent deal ({want})")
    merged = dict(terms, buyer=buyer, provider=provider)
    problems, norm, data = self._terms(cid, template, merged, sender)
    if problems:
        return _no("prepare_counter_proposal", problems, template=template, chain_id=cid)
    fn, args = self.contracts[template].decode_function_input(data)
    T, O = args["t"], args["o"]
    price = int(T["price"])
    count = len(T["milestones"])
    q = self.call(template, addr, "quoteFeeTerms", cs_(self.allow.payment_currency(cid)), price, count)[0]
    fee_hash = self.call(template, addr, "hashFeeTerms", (cs_(q[0]), cs_(q[1]), int(q[2]), 0, 0))[0]
    cdata = self.contracts[template].encode_abi(
        "counterPropose", args=[parent_deal_id, _tuplify(T), _tuplify(O), "", fee_hash])
    summary = (f"Unsigned transaction: {sender} would counter-propose deal {parent_deal_id} on {INFO[template]['title']} "
               f"({template}) at {addr} on chain {cid}, with price {price} base units. The parent offer becomes Countered. "
               "Nothing is signed or sent.")
    res = self._bundle("prepare_counter_proposal", cid, sender, addr, cdata, template, "template", summary)
    if isinstance(res, dict):
        res["parent_deal_id"] = parent_deal_id
        res["expected_fee_terms_hash"] = _hx(fee_hash)
    return res


def cs_(a):
    return Web3.to_checksum_address(a)


def _split_deal(self, cid, deal_id):
    addr = self.allow.template(cid, "split")["address"]
    try:
        a, f, pr = self.call("split", addr, "getDeal", deal_id)
    except RpcRevert:
        raise Refused(f"deal {deal_id} not found on split")
    return addr, a, pr


def _sig_context(self, cid, template, kind, deal_id, params, create=False):
    """Rebuild everything about a signature request from the chain. Returns a dict."""
    if kind not in SIG_KINDS:
        raise Refused(f"unknown kind {_short(kind)!r}: kinds are {', '.join(sorted(SIG_KINDS))}")
    if template not in SIG_KINDS[kind]:
        raise Refused(f"kind {kind} is not supported for template {_short(template)!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise Refused("params must be an object")
    deal_id = self.uint(deal_id, "deal_id")
    now = self.rpc.block_timestamp()
    ctx = {"template": template, "kind": kind, "deal_id": deal_id, "chain_id": cid, "now": now,
           "window": None, "deadline_in_message": True}

    if template in ("escrow", "milestone"):
        addr = self.allow.template(cid, template)["address"]
        try:
            a, pr = self.call(template, addr, "getAgreement", deal_id)
        except RpcRevert:
            raise Refused(f"deal {deal_id} not found on {template}")
        st, nonce, _, _ = self.call(template, addr, "cancelStatus", deal_id)
        if not 2 <= int(st) <= 5:
            nm = STATE_NAMES[template][int(st)]
            raise Refused(f"mutual cancel by signatures needs the deal Accepted, Funded, Delivered or Disputed; deal {deal_id} is {nm}")
        pg = self.uint(params.get("provider_gross", 0), "provider_gross")
        price = int(a[0][3])
        released = int(pr[9 + (1 if template == "milestone" else 0)])
        avail = 0 if int(st) == 2 else price - released
        if pg > avail:
            raise Refused(f"provider_gross {pg} is above the amount still held for this deal ({avail})")
        issued = self.uint(params["issued_at"], "issued_at") if "issued_at" in params else now
        floor = int(self.call(template, addr, "timeFloor")[0])
        window = int(self.call(template, addr, "signatureWindow")[0])
        deadline = self.uint(params["deadline"], "deadline", 64) if "deadline" in params else issued + max(window, floor)
        msg = {"agreementId": deal_id, "termsHash": _hx(pr[3]), "state": int(st), "nonce": int(nonce),
               "providerGross": pg, "issuedAt": issued, "deadline": deadline}
        digest = _hx(self.call(template, addr, "hashCancel", deal_id, int(st), int(nonce), pg, issued, deadline)[0])
        ctx.update(address=addr, message=msg, digest=digest, issued_at=issued, deadline=deadline, floor=floor,
                   window=window, signers=[("buyer", cs_(a[0][0])), ("provider", cs_(a[0][1]))],
                   state=int(st), provider_gross=pg)
        return ctx

    if template == "split":
        addr, a, pr = _split_deal(self, cid, deal_id)
        st = int(pr[0])
        th = _hx(pr[13])
        window = int(self.call("split", addr, "SIGNATURE_WINDOW")[0])
        floor = int(self.call("split", addr, "TIME_FLOOR")[0])
        if kind == "split_accept":
            if st != 1:
                raise Refused(f"accept by signature needs the deal Proposed; deal {deal_id} is {STATE_NAMES['split'][st]}")
            signer = self.address(params.get("signer"), "params.signer")
            parties = [cs_(a[0])] + [cs_(x) for x in a[16]]
            if signer not in parties:
                raise Refused("params.signer must be the buyer or a payee of this deal")
            nonce = int(self.call("split", addr, "sigNonce", signer)[0])
            issued = self.uint(params["issued_at"], "issued_at") if "issued_at" in params else now
            deadline = self.uint(params["deadline"], "deadline", 64) if "deadline" in params else issued + max(window, floor)
            msg = {"dealId": deal_id, "termsHash": th, "signer": signer, "nonce": nonce, "issuedAt": issued, "deadline": deadline}
            digest = _hx(self.call("split", addr, "optInDigest", deal_id, signer, issued, deadline)[0])
            ctx.update(address=addr, message=msg, digest=digest, issued_at=issued, deadline=deadline, floor=floor,
                       window=window, signers=[("signer", signer)], signer=signer, state=st)
            return ctx
        if kind == "mutual_settle":
            if not 3 <= st <= 5:
                raise Refused(f"mutual settle needs the deal Funded, Delivered or Disputed; deal {deal_id} is {STATE_NAMES['split'][st]}")
            bps = self.uint(params.get("provider_bps"), "provider_bps", 16)
            if bps > 10000:
                raise Refused("provider_bps must be between 0 and 10000")
            issued = self.uint(params["issued_at"], "issued_at") if "issued_at" in params else now
            deadline = self.uint(params["deadline"], "deadline", 64) if "deadline" in params else issued + max(window, floor)
            msg = {"dealId": deal_id, "termsHash": th, "state": st, "nonce": int(pr[2]), "providerBps": bps,
                   "issuedAt": issued, "deadline": deadline}
            digest = _hx(self.call("split", addr, "mutualSettleDigest", deal_id, bps, issued, deadline)[0])
            signers = [("buyer", cs_(a[0]))] + [(f"payee{i + 1}", cs_(x)) for i, x in enumerate(a[16])]
            ctx.update(address=addr, message=msg, digest=digest, issued_at=issued, deadline=deadline, floor=floor,
                       window=window, signers=signers, provider_bps=bps, state=st)
            return ctx
        # split arbiter_accept
        arb = cs_(a[15])
        if arb == cs_(ZERO_ADDR):
            raise Refused(f"deal {deal_id} names no arbiter")
        if st not in (1, 2):
            raise Refused(f"arbiter acceptance is for a deal that is not funded yet; deal {deal_id} is {STATE_NAMES['split'][st]}")
        if bool(self.call("split", addr, "arbiterAccepted", bytes.fromhex(th[2:]))[0]):
            raise Refused("the arbiter has already accepted these terms")
        msg = {"termsHash": th, "arbiter": arb}
        digest = _hx(self.call("split", addr, "arbiterAcceptanceDigest", deal_id)[0])
        ctx.update(address=addr, message=msg, digest=digest, issued_at=None, deadline=None, floor=None, window=None,
                   signers=[("arbiter", arb)], state=st, terms_hash=th, deadline_in_message=False)
        return ctx

    # jobboard arbiter acceptance, carried in fund()
    addr = self.allow.template(cid, "jobboard")["address"]
    try:
        j = self.call("jobboard", addr, "getJob", deal_id)[0]
        aw = self.call("jobboard", addr, "getAward", deal_id)[0]
    except RpcRevert:
        raise Refused(f"job {deal_id} not found on jobboard")
    if int(j[1]) == 0:
        raise Refused(f"job {deal_id} not found on jobboard")
    if kind == "step_in_reaccept":
        return _jobboard_step_in(self, ctx, addr, deal_id, j, aw, params)
    if kind == "step_in_fund":
        return _jobboard_step_in_fund(self, ctx, addr, deal_id, j, aw, params)
    arb = cs_(j[14])
    bid_id = int(aw[0])
    if "bid_id" in params:
        bid_id = self.uint(params["bid_id"], "bid_id")
    if bid_id == 0:
        raise Refused("no awarded bid yet; pass params.bid_id for a specific bid")
    bid = self.call("jobboard", addr, "getBid", deal_id, bid_id)[0]
    names = [c["name"] for c in self.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    th = _hx(bid[names.index("termsHash")])
    ctx["bid_fields"] = dict(zip(names, bid))
    ctx.update(address=addr, bid_id=bid_id, terms_hash=th, job=j)
    return ctx



def _jobboard_step_in(self, ctx, addr, job_id, j, aw, params):
    """JobBoard step-in bidder re-accepts with an EIP-712 StepInAcceptance signature (relayed by anyone)."""
    fs_bid, phase, window_end, needs_sync, _ = self.call("jobboard", addr, "fundingStatus", job_id)
    if int(phase) != 2:
        ph = int(phase)
        name = AWARD_PHASE_NAMES[ph] if 0 <= ph < len(AWARD_PHASE_NAMES) else str(ph)
        raise Refused(f"step-in reaccept needs the job in AwaitReaccept; job {job_id} is in phase {name}")
    if bool(needs_sync):
        raise Refused(f"job {job_id} needs a sync first (the step-in window may have closed)")
    bid_id = int(fs_bid)
    if "bid_id" in params and self.uint(params["bid_id"], "bid_id") != bid_id:
        raise Refused(f"params.bid_id is not the current step-in candidate ({bid_id})")
    bid = self.call("jobboard", addr, "getBid", job_id, bid_id)[0]
    names = [c["name"] for c in self.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    bf = dict(zip(names, bid))
    bidder = cs_(bf["bidder"])
    th = _hx(bf["termsHash"])
    offer_expiry = int(bf["offerExpiry"])
    now = ctx["now"]
    if now >= offer_expiry:
        raise Refused("the step-in bidder's offer has expired")
    limit = min(int(window_end), offer_expiry)
    deadline = self.uint(params["deadline"], "deadline", 64) if "deadline" in params else limit - 1
    if deadline < now:
        raise Refused(f"signature deadline {deadline} has passed (now {now})")
    if deadline >= limit:
        ctx.setdefault("warnings", []).append(
            f"signature deadline {deadline} is at or after the step-in window end or the offer expiry ({limit}); "
            "the contract accepts the deadline, but the offer or window may close before the deadline, "
            "so the signature can outlive the offer")
    from eth_abi import encode as abi_encode
    struct_hash = Web3.keccak(Web3.keccak(text="StepInAcceptance(uint256 jobId,uint256 bidId,bytes32 dealTermsHash,uint256 deadline)")
                              + abi_encode(["uint256", "uint256", "bytes32", "uint256"], [job_id, bid_id, bytes.fromhex(th[2:]), deadline]))
    digest = _hx(self.call("jobboard", addr, "hashTypedData", struct_hash)[0])
    ctx.update(address=addr, bid_id=bid_id, terms_hash=th, job=j, step_in=True,
               message={"jobId": job_id, "bidId": bid_id, "dealTermsHash": th, "deadline": deadline}, digest=digest,
               issued_at=None, deadline=deadline, floor=None, window=None, signers=[("step_in_bidder", bidder)],
               deadline_in_message=False, step_deadline_checked=True)
    return ctx


def _jb_bid_fields(self, addr, job_id, bid_id):
    try:
        bid = self.call("jobboard", addr, "getBid", job_id, bid_id)[0]
    except RpcRevert:
        raise Refused(f"bid {bid_id} not found on job {job_id}")
    names = [c["name"] for c in self.contracts["jobboard"].get_function_by_name("getBid").abi["outputs"][0]["components"]]
    return dict(zip(names, bid))


def _jobboard_step_in_fund(self, ctx, addr, job_id, j, aw, params):
    """Buyer funds a bid at or behind the award cursor with the bidder's StepInAcceptance signature
    (fundBid), plus the arbiter's ArbiterAcceptance signature when the job names an arbiter that has not
    accepted those terms on-chain."""
    from eth_abi import encode as abi_encode
    if "bid_id" not in params:
        raise Refused("params.bid_id is required for step_in_fund")
    bid_id = self.uint(params["bid_id"], "bid_id")
    now = ctx["now"]
    reveal_end = int(j[8])
    award_end = int(self.call("jobboard", addr, "awardEnd", job_id)[0])
    if now <= reveal_end or now >= award_end:
        raise Refused(f"fundBid is only open after reveal close and before award end ({award_end}) for job {job_id}")
    fs_bid, phase, window_end, needs_sync, _ = self.call("jobboard", addr, "fundingStatus", job_id)
    if bool(needs_sync):
        raise Refused(f"job {job_id} needs a sync first (the award cursor may have moved)")
    cur_id = int(fs_bid)
    if cur_id == 0 or int(phase) == 0:
        raise Refused(f"job {job_id} has no current award candidate to fund")
    bf = _jb_bid_fields(self, addr, job_id, bid_id)
    cur = _jb_bid_fields(self, addr, job_id, cur_id)
    if not bool(bf["revealed"]) or bool(bf["withdrawn"]) or bool(bf["bondSettled"]):
        raise Refused(f"bid {bid_id} is not a live revealed bid")
    bp, cp = int(bf["price"]), int(cur["price"])
    if bp < cp or (bp == cp and bid_id < cur_id):
        raise Refused(f"bid {bid_id} is ahead of the award cursor (bid {cur_id}); passed bids stay excluded")
    offer_expiry = int(bf["offerExpiry"])
    if now >= offer_expiry:
        raise Refused(f"bid {bid_id}: the bidder's offer has expired")
    bidder = cs_(bf["bidder"])
    th = _hx(bf["termsHash"])
    limit = min(offer_expiry, award_end)
    deadline = self.uint(params["deadline"], "deadline", 64) if "deadline" in params else limit - 1
    if deadline < now:
        raise Refused(f"signature deadline {deadline} has passed (now {now})")
    if deadline >= limit:
        ctx.setdefault("warnings", []).append(
            f"signature deadline {deadline} is at or after the offer expiry or the award end ({limit}); "
            "the contract accepts the deadline, but the offer or award window may close before the deadline, "
            "so the signature can outlive the offer")
    struct_hash = Web3.keccak(Web3.keccak(text="StepInAcceptance(uint256 jobId,uint256 bidId,bytes32 dealTermsHash,uint256 deadline)")
                              + abi_encode(["uint256", "uint256", "bytes32", "uint256"], [job_id, bid_id, bytes.fromhex(th[2:]), deadline]))
    digest = _hx(self.call("jobboard", addr, "hashTypedData", struct_hash)[0])
    parts = [{"role": "step_in_bidder", "signer": bidder, "type_kind": "jobboard_step_in_reaccept",
              "message": {"jobId": job_id, "bidId": bid_id, "dealTermsHash": th, "deadline": deadline}, "digest": digest}]
    arb = cs_(j[14])
    arb_needed = arb != cs_(ZERO_ADDR) and not bool(self.call("jobboard", addr, "arbiterAccepted", bytes.fromhex(th[2:]))[0])
    if arb_needed:
        sh = Web3.keccak(Web3.keccak(text="ArbiterAcceptance(bytes32 dealTermsHash,address arbiter)")
                         + abi_encode(["bytes32", "address"], [bytes.fromhex(th[2:]), arb]))
        ad = _hx(self.call("jobboard", addr, "hashTypedData", sh)[0])
        parts.append({"role": "arbiter", "signer": arb, "type_kind": "jobboard_arbiter_accept",
                      "message": {"dealTermsHash": th, "arbiter": arb}, "digest": ad})
    ctx.update(address=addr, bid_id=bid_id, terms_hash=th, job=j, step_fund=True, parts=parts,
               message=parts[0]["message"], digest=digest, issued_at=None, deadline=deadline, floor=None, window=None,
               signers=[(p["role"], p["signer"]) for p in parts], deadline_in_message=False,
               step_deadline_checked=True, buyer=cs_(j[0]), price=bp, arbiter_signature_needed=arb_needed)
    return ctx


def _jobboard_finish(self, ctx):
    addr = ctx["address"]
    arb = cs_(ctx["job"][14])
    if arb == cs_(ZERO_ADDR):
        raise Refused(f"job {ctx['deal_id']} names no arbiter")
    if bool(self.call("jobboard", addr, "arbiterAccepted", bytes.fromhex(ctx["terms_hash"][2:]))[0]):
        raise Refused("the arbiter has already accepted these terms")
    from eth_abi import encode as abi_encode
    struct_hash = Web3.keccak(Web3.keccak(text="ArbiterAcceptance(bytes32 dealTermsHash,address arbiter)")
                              + abi_encode(["bytes32", "address"], [bytes.fromhex(ctx["terms_hash"][2:]), arb]))
    digest = _hx(self.call("jobboard", addr, "hashTypedData", struct_hash)[0])
    ctx.update(message={"dealTermsHash": ctx["terms_hash"], "arbiter": arb}, digest=digest, issued_at=None, deadline=None,
               floor=None, window=None, signers=[("arbiter", arb)], deadline_in_message=False)
    return ctx


def _build_ctx(self, cid, template, kind, deal_id, params):
    ctx = _sig_context(self, cid, template, kind, deal_id, params)
    if template == "jobboard" and not ctx.get("step_in") and not ctx.get("step_fund"):
        ctx = _jobboard_finish(self, ctx)
    if kind in ("step_in_reaccept", "step_in_fund"):
        type_kind = "jobboard_step_in_reaccept"
    else:
        type_kind = f"{template}_arbiter_accept" if kind == "arbiter_accept" else kind
    td = SC.typed_data(template, type_kind, cid, ctx["address"],
                       ctx["message"])
    local = SC.eip712_digest(td)
    if local.lower() != ctx["digest"].lower():
        raise Refused("typed data domain does not match the contract's domain on this chain; refused")
    onchain_domain = _hx(self.call("jobboard" if template == "jobboard" else template, ctx["address"], "domainSeparator")[0])
    ctx["typed_data"] = td
    if ctx.get("step_fund"):
        for p in ctx["parts"]:
            ptd = SC.typed_data("jobboard", p["type_kind"], cid, ctx["address"], p["message"])
            if SC.eip712_digest(ptd).lower() != p["digest"].lower():
                raise Refused("typed data domain does not match the contract's domain on this chain; refused")
            p["typed_data"] = ptd
        ctx["typed_data"] = ctx["parts"][0]["typed_data"]
        ctx["domain_separator"] = _hx(self.call("jobboard", ctx["address"], "domainSeparator")[0])
        return ctx
    ctx["domain_separator"] = onchain_domain
    return ctx


def _check_time(ctx):
    """Refuse issued_at / deadline values the contract would reject, and expired deadlines."""
    if ctx.get("step_deadline_checked"):
        if ctx["now"] > ctx["deadline"]:
            raise Refused(f"signature deadline {ctx['deadline']} has passed (now {ctx['now']})")
        return
    if not ctx["deadline_in_message"]:
        return
    now, issued, deadline = ctx["now"], ctx["issued_at"], ctx["deadline"]
    if now > deadline:
        raise Refused(f"signature deadline {deadline} has passed (now {now})")
    if issued > now:
        raise Refused(f"issued_at {issued} is in the future (now {now})")
    if ctx["window"] is not None and now - issued > ctx["window"]:
        raise Refused(f"issued_at {issued} is older than the signature window of {ctx['window']} seconds")
    if ctx["floor"] is not None and deadline < issued + ctx["floor"]:
        raise Refused(f"deadline must be at least {ctx['floor']} seconds after issued_at")


def _check_supplied_typed_data(ctx, supplied):
    if ctx.get("step_fund"):
        if supplied is None:
            return
        if isinstance(supplied, dict):
            supplied = [supplied]
        if not isinstance(supplied, list) or len(supplied) != len(ctx["parts"]):
            raise Refused(f"typed_data must be a list of {len(ctx['parts'])} typed data object(s), in the order of expected_signers")
        for p, one in zip(ctx["parts"], supplied):
            _check_supplied_typed_data(dict(ctx, step_fund=False, typed_data=p["typed_data"]), one)
        return
    if supplied is None:
        return
    if not isinstance(supplied, dict):
        raise Refused("typed_data must be an object")
    want = ctx["typed_data"]
    dom = supplied.get("domain")
    if not isinstance(dom, dict):
        raise Refused("typed_data.domain is missing")
    wd = want["domain"]
    try:
        cid = dom.get("chainId")
        if isinstance(cid, str) and cid.isdigit():
            cid = int(cid)
        if cid != wd["chainId"]:
            raise Refused(f"wrong chain: typed data domain chainId {_short(dom.get('chainId'), 20)} does not match {wd['chainId']}")
        if str(dom.get("verifyingContract", "")).lower() != wd["verifyingContract"].lower():
            raise Refused("wrong domain: verifyingContract is not the pinned contract for this template and chain")
        if dom.get("name") != wd["name"] or dom.get("version") != wd["version"]:
            raise Refused("wrong domain: name or version does not match the contract")
    except Refused:
        raise
    if supplied.get("primaryType") != want["primaryType"]:
        raise Refused("typed data primaryType does not match this signature kind")
    msg = supplied.get("message")
    if not isinstance(msg, dict) or set(msg) != set(want["message"]):
        raise Refused("typed data message fields do not match this signature request")
    for k, v in want["message"].items():
        got = msg[k]
        if isinstance(v, str):
            same = str(got).lower() == v.lower()
        else:
            same = (int(got) == v) if not isinstance(got, bool) else False
        if not same:
            raise Refused(f"typed data message field {k} does not match the current on-chain request")
    if supplied.get("types") is not None and supplied.get("types") != want["types"]:
        raise Refused("typed data types do not match this signature kind")


def _prepare_signature_request(self, template, kind, deal_id, params=None, chain_id=None):
    cid = self.chain(chain_id)
    ctx = _build_ctx(self, cid, template, kind, deal_id, params)
    _check_time(ctx)
    who = ", ".join(f"{r} {a}" for r, a in ctx["signers"])
    noun = "job" if template == "jobboard" else "deal"
    summary = (f"EIP-712 typed data for {kind} on {template} {noun} {ctx['deal_id']} (chain {cid}, contract {ctx['address']}). "
               f"To be signed off-chain by: {who}. ")
    if ctx["deadline_in_message"]:
        summary += f"issued_at {ctx['issued_at']}, deadline {ctx['deadline']}. "
    elif ctx["kind"] in ("step_in_reaccept", "step_in_fund"):
        summary += f"signature deadline {ctx['deadline']}. "
    if ctx["kind"] == "step_in_fund":
        summary += (f"Each signer signs its own typed_data from signature_requests, in order. The unsigned fundBid "
                    f"transaction can only be sent by the buyer {ctx['buyer']}; the buyer must approve the JobBoard escrow "
                    f"for the bid price {ctx['price']} first. ")
        if not ctx["arbiter_signature_needed"]:
            summary += "No arbiter signature is needed for this bid. "
    if template == "jobboard" and kind == "arbiter_accept":
        price = int(ctx["bid_fields"]["price"])
        summary += (f"The unsigned fund transaction that carries this signature can only be sent by the buyer "
                    f"{cs_(ctx['job'][0])}; the buyer must approve the JobBoard escrow for the bid price {price} first. ")
    summary += ("The signature stays off-chain until it is put into a transaction. This server never signs; "
                "sign with your own wallet, for example with eth_signTypedData_v4, then call check_signature.")
    res = _ok("prepare_signature_request", template=template, kind=kind, deal_id=ctx["deal_id"], chain_id=cid,
               verifying_contract=ctx["address"], typed_data=ctx["typed_data"], digest=ctx["digest"],
               domain_separator=ctx["domain_separator"],
               expected_signers=[{"role": r, "address": a} for r, a in ctx["signers"]],
               issued_at=ctx["issued_at"], deadline=ctx["deadline"], summary=summary,
               signed=False, sent=False,
               request={"template": template, "kind": kind, "deal_id": ctx["deal_id"],
                        "params": _request_params(ctx)})
    if template == "jobboard" and kind == "step_in_fund" and self._jobboard_pause(cid) is True:
        ctx.setdefault("warnings", []).append(PAUSED_WARNING)
    if ctx.get("warnings"):
        res["warnings"] = list(ctx["warnings"])
        res["summary"] += " Warning: " + " ".join(ctx["warnings"]) + "."
    if ctx.get("step_fund"):
        res["signature_requests"] = [{"role": p["role"], "signer": p["signer"], "typed_data": p["typed_data"],
                                      "digest": p["digest"]} for p in ctx["parts"]]
        res["buyer"] = ctx["buyer"]
        res["bid_price"] = ctx["price"]
        res["arbiter_signature_needed"] = ctx["arbiter_signature_needed"]
    return res


def _request_params(ctx):
    p = {}
    if ctx["deadline_in_message"]:
        p["issued_at"] = ctx["issued_at"]
        p["deadline"] = ctx["deadline"]
    if ctx["kind"] == "mutual_cancel":
        p["provider_gross"] = ctx["provider_gross"]
    if ctx["kind"] == "split_accept":
        p["signer"] = ctx["signer"]
    if ctx["kind"] == "mutual_settle":
        p["provider_bps"] = ctx["provider_bps"]
    if ctx["template"] == "jobboard":
        p["bid_id"] = ctx["bid_id"]
    if ctx["kind"] in ("step_in_reaccept", "step_in_fund"):
        p["deadline"] = ctx["deadline"]
    return p


ANY_SIG_HEX = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
ERC1271_MAGIC = "1626ba7e"


def _norm_sigs(signatures, n, contract_flags=None):
    """Shape check. A 65-byte EOA signature keeps the old rules. When the expected signer is a contract,
    the signature may be any even-length hex (ERC-1271) and is checked through isValidSignature."""
    if isinstance(signatures, str):
        signatures = [signatures]
    if not isinstance(signatures, list) or len(signatures) != n:
        raise Refused(f"signatures must be a list of {n} signature(s), in the order of expected_signers")
    out = []
    for i, s in enumerate(signatures):
        is_contract = bool(contract_flags and contract_flags[i])
        if is_contract:
            if not isinstance(s, str) or not ANY_SIG_HEX.fullmatch(s):
                raise Refused(f"signatures[{i}] must be even-length hex (0x...)")
            out.append(s)
            continue
        if not isinstance(s, str) or not SIG_HEX.fullmatch(s):
            raise Refused(f"signatures[{i}] must be a 65-byte hex signature (0x + 130 hex chars)")
        v = int(s[-2:], 16)
        if v not in (27, 28):
            raise Refused(f"signatures[{i}] has an unsupported v value")
        if int(s[66:130], 16) > SECP256K1_HALF_N:
            raise Refused(f"signatures[{i}] is malleable (s is above secp256k1n/2), which the contract rejects")
        out.append(s)
    return out


def _has_code(self, address):
    code = self.rpc.code(address)
    return isinstance(code, str) and code not in ("0x", "0x0", "")


def _sig_valid_for(self, ctx, sig, j, flags):
    """True if sig is valid for expected signer j (its own digest for step_in_fund)."""
    digest = ctx["parts"][j]["digest"] if ctx.get("step_fund") else ctx["digest"]
    expected = ctx["signers"][j][1]
    if flags[j]:
        return _erc1271_valid(self, expected, digest, sig)[0]
    # Same validity rules as the main check for a normal-account slot: shape, v and high-s.
    if _eoa_sig_problem(sig) is not None:
        return False
    rec = SC.recover_signer(digest, sig)
    return rec is not None and rec.lower() == expected.lower()


def _wrong_order(self, ctx, sigs, flags):
    """If the supplied signatures are valid for the expected signers in a different order, return that message."""
    n = len(sigs)
    if n < 2:
        return None
    valid = []
    for i in range(n):
        row = []
        any_ok = False
        for j in range(n):
            try:
                ok = _sig_valid_for(self, ctx, sigs[i], j, flags)
            except Refused as e:
                if "upstream call limit" in str(e):
                    return "wrong-order check incomplete (call cap)"
                raise
            row.append(ok)
            any_ok = any_ok or ok
        if not any_ok:
            return None
        valid.append(row)
    # a one-to-one assignment of signatures to expected signers must exist
    assign = [-1] * n

    def place(j, seen):
        for i in range(n):
            if valid[i][j] and i not in seen:
                seen.add(i)
                if assign[i] == -1 or place(assign[i], seen):
                    assign[i] = j
                    return True
        return False

    owner = [-1] * n  # signer slot -> signature index
    def match_all():
        for j in range(n):
            if not place(j, set()):
                return False
        return True
    if not match_all():
        return None
    # Only a different ordering counts: if every signature is valid for its own slot, the order is correct
    # and the refusal has another cause.
    if all(valid[i][i] for i in range(n)):
        return None
    order = ", ".join(f"{r} {a}" for r, a in ctx["signers"])
    return f"signatures are in the wrong order; expected order is: {order}"


SECP256K1_HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0


def _eoa_sig_problem(s):
    """For a normal-account slot: 65-byte signature, v 27 or 28, s not above secp256k1n/2 (as OpenZeppelin ECDSA)."""
    if not isinstance(s, str) or not SIG_HEX.fullmatch(s):
        return "must be a 65-byte hex signature (0x + 130 hex chars)"
    if int(s[-2:], 16) not in (27, 28):
        return "has an unsupported v value"
    if int(s[66:130], 16) > SECP256K1_HALF_N:
        return "is malleable (s is above secp256k1n/2), which the contract rejects"
    return None


def _erc1271_valid(self, signer, digest_hex, signature_hex):
    """Read-only ERC-1271 check: eth_call isValidSignature(bytes32,bytes) on the signer contract.
    Valid only if the call succeeds and returns exactly the 32-byte word of the magic value 0x1626ba7e."""
    cache = getattr(self, "_erc1271_cache", None)
    if cache is None:
        cache = {}
        self._erc1271_cache = cache
    key = (signer.lower(), digest_hex.lower(), signature_hex.lower())
    if key in cache:
        return cache[key]
    from eth_abi import encode as abi_encode
    data = "0x1626ba7e" + abi_encode(["bytes32", "bytes"], [bytes.fromhex(digest_hex[2:]),
                                                          bytes.fromhex(signature_hex[2:])]).hex()
    try:
        res = self.rpc.request("eth_call", [{"to": signer, "data": data}, "latest"])
    except RpcRevert:
        cache[key] = (False, "the signer's isValidSignature call reverted")
        return cache[key]
    except ChainError:
        cache[key] = (False, "the signer's isValidSignature call failed")
        return cache[key]
    if not isinstance(res, str) or len(res) != 66:
        cache[key] = (False, "the signer's isValidSignature did not return a 32-byte value")
        return cache[key]
    word = res[2:].lower()
    if word[:8] != ERC1271_MAGIC or word[8:] != "0" * 56:
        cache[key] = (False, "the signer's isValidSignature did not return the ERC-1271 magic value")
        return cache[key]
    cache[key] = (True, None)
    return cache[key]


def _check_signature(self, template, kind, deal_id, signatures, params=None, typed_data=None, from_address=None,
                     chain_id=None, prepare=True):
    cid = self.chain(chain_id)
    ctx = _build_ctx(self, cid, template, kind, deal_id, params)
    _check_time(ctx)
    _check_supplied_typed_data(ctx, typed_data)
    flags = [_has_code(self, a) for _, a in ctx["signers"]]
    # If any expected signer is a contract wallet, accept any even-length hex for every slot, so that a
    # contract-wallet signature placed in the wrong slot can still be recognised as a wrong order.
    # Each signature is still verified against its own expected signer below.
    shape_flags = [any(flags)] * len(flags) if any(flags) else flags
    sigs = _norm_sigs(signatures, len(ctx["signers"]), shape_flags)
    results = []
    bad = []
    for idx, ((role, expected), s, is_contract) in enumerate(zip(ctx["signers"], sigs, flags)):
        digest_i = ctx["parts"][idx]["digest"] if ctx.get("step_fund") else ctx["digest"]
        if is_contract:
            ok1271, why = _erc1271_valid(self, expected, digest_i, s)
            results.append({"role": role, "expected_signer": expected, "method": "erc1271", "recovered_signer": None,
                            "matches": ok1271})
            if not ok1271:
                bad.append(f"{role} contract-wallet signature is not valid for {expected}: {why}")
            continue
        problem = _eoa_sig_problem(s)
        if problem:
            results.append({"role": role, "expected_signer": expected, "method": "eoa_recover", "recovered_signer": None,
                            "matches": False})
            bad.append(f"{role} signature: {problem}")
            continue
        rec = SC.recover_signer(digest_i, s)
        match = rec is not None and rec.lower() == expected.lower()
        results.append({"role": role, "expected_signer": expected, "method": "eoa_recover", "recovered_signer": rec,
                        "matches": match})
        if not match:
            bad.append(f"{role} signature does not match {expected}" + (f" (recovered {rec})" if rec else " (could not recover a signer)"))
    if template == "jobboard" and kind == "step_in_fund" and self._jobboard_pause(cid) is True:
        ctx.setdefault("warnings", []).append(PAUSED_WARNING)
    base = {"template": template, "kind": kind, "deal_id": ctx["deal_id"], "chain_id": cid, "digest": ctx["digest"],
            "signature_checks": results, "verified": not bad}
    if ctx.get("warnings"):
        base["warnings"] = list(ctx["warnings"])
    if bad:
        order_msg = _wrong_order(self, ctx, sigs, flags)
        if order_msg:
            bad = [order_msg] + bad
        return _no("check_signature", bad, **base)
    if not prepare:
        return _ok("check_signature", **base)
    sender = from_address
    if sender is None:
        raise Refused("give from_address to prepare the unsigned transaction that carries the signature")
    did = ctx["deal_id"]
    sb = [bytes.fromhex(s[2:]) for s in sigs]
    if kind == "mutual_cancel":
        data = self.contracts[template].encode_abi("mutualCancelWithSignatures",
                                                   args=[did, ctx["provider_gross"], ctx["issued_at"], ctx["deadline"], sb[0], sb[1]])
        role, to, tpl = "template", ctx["address"], template
        what = "cancel the deal by agreement using both parties' signatures"
    elif kind == "split_accept":
        data = self.contracts["split"].encode_abi("acceptWithSignature",
                                                  args=[did, ctx["signer"], ctx["issued_at"], ctx["deadline"], sb[0]])
        role, to, tpl = "template", ctx["address"], "split"
        what = f"record the opt-in of {ctx['signer']} using its signature"
    elif kind == "mutual_settle":
        data = self.contracts["split"].encode_abi("mutualSettle",
                                                  args=[did, ctx["provider_bps"], ctx["issued_at"], ctx["deadline"], sb])
        role, to, tpl = "template", ctx["address"], "split"
        what = f"settle the deal by agreement with {ctx['provider_bps']} bps to the provider side"
    elif template == "split":
        data = self.contracts["split"].encode_abi("arbiterAccept", args=[did, bytes.fromhex(ctx["terms_hash"][2:]), sb[0]])
        role, to, tpl = "template", ctx["address"], "split"
        what = "record the arbiter's acceptance of the terms"
    elif kind == "step_in_fund":
        if self.address(sender, "from_address") != ctx["buyer"]:
            raise Refused(f"fundBid can only be sent by the buyer {ctx['buyer']}")
        arb_sig = sb[1] if len(sb) > 1 else b""
        data = self.contracts["jobboard"].encode_abi(
            "fundBid", args=[did, ctx["bid_id"], bytes.fromhex(ctx["terms_hash"][2:]), ctx["deadline"], sb[0], arb_sig])
        role, to, tpl = "template", ctx["address"], "jobboard"
        what = f"fund bid {ctx['bid_id']}, carrying the bidder's StepInAcceptance signature" + (
            " and the arbiter's acceptance signature" if len(sb) > 1 else "")
    elif kind == "step_in_reaccept":
        data = self.contracts["jobboard"].encode_abi("reaccept", args=[did, ctx["deadline"], sb[0]])
        role, to, tpl = "template", ctx["address"], "jobboard"
        what = f"relay the step-in bidder's re-acceptance of bid {ctx['bid_id']}"
    else:
        buyer = cs_(ctx["job"][0])
        if self.address(sender, "from_address") != buyer:
            raise Refused(f"fund can only be sent by the buyer {buyer}")
        data = self.contracts["jobboard"].encode_abi("fund", args=[did, bytes.fromhex(ctx["terms_hash"][2:]), sb[0]])
        role, to, tpl = "template", ctx["address"], "jobboard"
        what = "fund the awarded bid, carrying the arbiter's acceptance signature"
    noun = "job" if template == "jobboard" else "deal"
    summary = (f"Unsigned transaction: {sender} would {what} on {template} {noun} {did} at {to} (chain {cid}). "
               "All supplied signatures were checked against the expected signers. Nothing is signed or sent.")
    res = self._bundle("check_signature", cid, sender, to, data, tpl, role, summary)
    res.update({k: v for k, v in base.items() if k not in res})
    return res


Tools.prepare_counter_proposal = guard(_prepare_counter_proposal)
Tools.prepare_signature_request = guard(_prepare_signature_request)
Tools.check_signature = guard(_check_signature)
