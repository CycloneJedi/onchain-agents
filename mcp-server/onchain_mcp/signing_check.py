"""EIP-712 typed data for the signature-based flows. VERIFY ONLY.

This module builds typed data and recovers the signer of a supplied signature.
It never signs, never loads a key and never sends anything. The recovery uses
eth_account's public recovery functions only.
"""
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3

DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]

# EIP-712 domain name and version of each template build
DOMAINS = {
    "escrow": ("OnChain AgentServiceAgreement", "3.2.2"),
    "milestone": ("OnChain MilestoneEscrow", "2.3"),
    "split": ("OnChain Split", "3.2"),
    "jobboard": ("OnChain JobBoard", "3.5"),
}

TYPES = {
    "mutual_cancel": ("Cancel", [
        {"name": "agreementId", "type": "uint256"},
        {"name": "termsHash", "type": "bytes32"},
        {"name": "state", "type": "uint8"},
        {"name": "nonce", "type": "uint256"},
        {"name": "providerGross", "type": "uint256"},
        {"name": "issuedAt", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
    ]),
    "split_accept": ("OptIn", [
        {"name": "dealId", "type": "uint256"},
        {"name": "termsHash", "type": "bytes32"},
        {"name": "signer", "type": "address"},
        {"name": "nonce", "type": "uint256"},
        {"name": "issuedAt", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
    ]),
    "mutual_settle": ("MutualSettle", [
        {"name": "dealId", "type": "uint256"},
        {"name": "termsHash", "type": "bytes32"},
        {"name": "state", "type": "uint8"},
        {"name": "nonce", "type": "uint32"},
        {"name": "providerBps", "type": "uint16"},
        {"name": "issuedAt", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
    ]),
    "split_arbiter_accept": ("ArbiterAcceptance", [
        {"name": "termsHash", "type": "bytes32"},
        {"name": "arbiter", "type": "address"},
    ]),
    "jobboard_step_in_reaccept": ("StepInAcceptance", [
        {"name": "jobId", "type": "uint256"},
        {"name": "bidId", "type": "uint256"},
        {"name": "dealTermsHash", "type": "bytes32"},
        {"name": "deadline", "type": "uint256"},
    ]),
    "jobboard_arbiter_accept": ("ArbiterAcceptance", [
        {"name": "dealTermsHash", "type": "bytes32"},
        {"name": "arbiter", "type": "address"},
    ]),
}


def typed_data(template, kind, chain_id, verifying_contract, message):
    name, version = DOMAINS[template]
    primary, fields = TYPES[kind]
    return {
        "types": {"EIP712Domain": DOMAIN_TYPE, primary: fields},
        "primaryType": primary,
        "domain": {"name": name, "version": version, "chainId": chain_id,
                   "verifyingContract": Web3.to_checksum_address(verifying_contract)},
        "message": message,
    }


def eip712_digest(td):
    from eth_utils import keccak
    sm = encode_typed_data(full_message=td)
    return "0x" + keccak(b"\x19" + sm.version + sm.header + sm.body).hex()


def recover_signer(digest_hex, signature_hex):
    """Recover the address that made signature_hex over digest_hex. Returns None if it cannot be recovered."""
    try:
        return Account._recover_hash(digest_hex, signature=signature_hex)
    except Exception:
        return None
