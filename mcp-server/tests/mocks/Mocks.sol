// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// TEST ONLY local mock: accepts a signature only if it equals abi.encodePacked(owner, tag).
contract Mock1271Wallet {
    address public immutable owner;
    bytes32 public immutable tag;
    constructor(address o, bytes32 t) { owner = o; tag = t; }
    function isValidSignature(bytes32, bytes calldata sig) external view returns (bytes4) {
        if (keccak256(sig) == keccak256(abi.encodePacked(owner, tag))) return 0x1626ba7e;
        return 0xffffffff;
    }
}

/// TEST ONLY: always reverts.
contract Reverting1271 {
    function isValidSignature(bytes32, bytes calldata) external pure returns (bytes4) { revert("no"); }
}

/// TEST ONLY: returns junk that is not the magic value.
contract Junk1271 {
    fallback() external { assembly { mstore(0, 0x1234) return(0, 32) } }
}
