#!/usr/bin/env python3
"""Scan the public tree for key material, mnemonics, and private RPC URLs.

Test files may mention field names such as private_key to check refusals.
This scan looks for real secret values, not those field names.
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "local-chain"}
MNEMONIC = re.compile(r"\b(test ){11}junk\b", re.I)
KEY_ASSIGN = re.compile(
    r"(private[_-]?key|mnemonic|api[_-]?key)\s*[:=]\s*['\"][^'\"]{8,}",
    re.I,
)
PRIV_RPC = re.compile(r"https://[^\s'\"]+(alchemy\.com/v2/|infura\.io/v3/|quiknode\.pro/)[^\s'\"]+", re.I)
# 32-byte hex that looks like a raw private key assignment, not a hash field.
KEY_HEX_ASSIGN = re.compile(
    r"(private[_-]?key|privkey|secret_key)\s*[:=]\s*['\"]?0x[0-9a-fA-F]{64}",
    re.I,
)


def iter_files():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield os.path.join(dirpath, name)


def main():
    hits = []
    for path in iter_files():
        rel = os.path.relpath(path, ROOT)
        if os.path.basename(rel) in {".env", "accounts.local"} or rel.endswith((".pem", ".key")):
            hits.append((rel, "secret file name"))
            continue
        try:
            text = open(path, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if MNEMONIC.search(text):
            hits.append((rel, "anvil test mnemonic"))
        if PRIV_RPC.search(text):
            hits.append((rel, "private RPC URL"))
        if KEY_HEX_ASSIGN.search(text):
            hits.append((rel, "private key assignment"))
        if KEY_ASSIGN.search(text):
            for m in KEY_ASSIGN.finditer(text):
                snippet = m.group(0).lower()
                if "refused" in snippet or "never" in snippet:
                    continue
                hits.append((rel, "assigned secret-like value"))
                break
    if hits:
        print("secret scan failed:")
        for rel, why in hits:
            print(f"  {rel}: {why}")
        return 1
    print("secret scan passed: no key material, mnemonics, or private RPC URLs found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
