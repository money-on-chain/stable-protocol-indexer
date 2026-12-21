"""decode_reverted_call / revert_reason: no node or MongoDB needed."""
import json
import os
from types import SimpleNamespace

import pytest
from web3 import Web3
from web3.providers.base import BaseProvider

from indexer.revert_info import ERC20_FUNCTIONS_ABI, clean_revert_reason, decode_reverted_call, revert_reason

ABI_DIR = os.path.join(os.path.dirname(__file__), "..", "indexer", "abi")

MOC = "0x" + "11" * 20
TC = "0x" + "22" * 20
TP = "0x" + "33" * 20
TG = "0x" + "44" * 20
USER = "0x" + "55" * 20
VENDOR = "0x" + "66" * 20
DEST = "0x" + "77" * 20


def _abi(path):
    with open(os.path.join(ABI_DIR, path)) as f:
        content = json.load(f)
    return content["abi"] if isinstance(content, dict) else content


w3 = Web3()
moc = w3.eth.contract(abi=_abi("moc/MoC.abi"))
# What the indexer really loads for TC/TP/TG: events only, no functions.
loaded_token = w3.eth.contract(abi=_abi("../base/abi/ERC20Token.abi"))
# What a wallet encodes the calldata with.
token = w3.eth.contract(abi=ERC20_FUNCTIONS_ABI)

ADDRESSES = {"MoC": MOC, "TC": TC, "TP": TP, "TG": TG, "MoCExchange": "0x" + "88" * 20}
LOADED = {key: SimpleNamespace(sc=contract) for key, contract in
          (("MoC", moc), ("TC", loaded_token), ("TP", loaded_token), ("TG", loaded_token))}


def _tx(to, contract, fn, args, value=0):
    return {"hash": "0x" + "ab" * 32, "from": USER, "to": to,
            "input": contract.encode_abi(fn, args=args), "value": str(value),
            "gas": 500000, "gasPrice": "65164000", "blockNumber": 100}


def decode(tx):
    return decode_reverted_call(tx, ADDRESSES, LOADED)


def test_mint_doc_vendors():
    assert decode(_tx(MOC, moc, "mintDocVendors", [10 ** 16, Web3.to_checksum_address(VENDOR)], 10 ** 16 + 5)) == {
        "revertedFunction": "mintDocVendors", "tokenInvolved": "STABLE", "RBTCAmount": str(10 ** 16)}


def test_mint_bpro_is_not_bprox():
    assert decode(_tx(MOC, moc, "mintBProVendors", [7, Web3.to_checksum_address(VENDOR)]))["tokenInvolved"] == "RISKPRO"
    assert decode(_tx(MOC, moc, "mintBProx", [b"X2".ljust(32, b"\0"), 7]))["tokenInvolved"] == "RISKPROX"


def test_redeems_use_token_amount():
    assert decode(_tx(MOC, moc, "redeemBProVendors", [123, Web3.to_checksum_address(VENDOR)])) == {
        "revertedFunction": "redeemBProVendors", "tokenInvolved": "RISKPRO", "amount": "123"}
    assert decode(_tx(MOC, moc, "redeemFreeDocVendors", [456, Web3.to_checksum_address(VENDOR)])) == {
        "revertedFunction": "redeemFreeDocVendors", "tokenInvolved": "STABLE", "amount": "456"}


def test_token_transfer():
    assert decode(_tx(TG, token, "transfer", [Web3.to_checksum_address(DEST), 9])) == {
        "revertedFunction": "transfer", "tokenInvolved": "TG", "amount": "9",
        "otherAddress": DEST, "isPositive": False}


def test_token_approve_keeps_only_function_and_token():
    assert decode(_tx(TP, token, "approve", [Web3.to_checksum_address(DEST), 9])) == {
        "revertedFunction": "approve", "tokenInvolved": "STABLE"}


def test_undecodable_or_unknown_contract():
    assert decode({**_tx(MOC, moc, "redeemBPro", [1]), "input": "0xdeadbeef"}) == {}
    assert decode(_tx("0x" + "99" * 20, moc, "redeemBPro", [1])) == {}
    assert decode({**_tx(MOC, moc, "redeemBPro", [1]), "input": "0x"}) == {}


class _Reverting:
    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def call(self, tx, block):
        self.calls.append((tx, block))
        if self.exc:
            raise self.exc
        return b""


def test_revert_reason_replays_previous_block():
    from web3.exceptions import ContractLogicError
    eth = _Reverting(ContractLogicError("execution reverted: Not enough balance"))
    tx = _tx(MOC, moc, "mintDocVendors", [1, Web3.to_checksum_address(VENDOR)], 5)
    assert revert_reason(SimpleNamespace(eth=eth), tx) == "Not enough balance"
    call, block = eth.calls[0]
    assert block == 99 and call["value"] == 5 and call["gas"] == 500000
    # the tx's own gas price, or MoC's maxGasPrice check passes on replay
    assert call["gasPrice"] == 65164000


def test_revert_reason_none_when_replay_succeeds_or_is_silent():
    tx = _tx(MOC, moc, "redeemBPro", [1])
    assert revert_reason(SimpleNamespace(eth=_Reverting(None)), tx) is None
    assert revert_reason(SimpleNamespace(eth=_Reverting(Exception("execution reverted"))), tx) is None


def test_clean_revert_reason():
    assert clean_revert_reason("execution reverted: foo") == "foo"
    assert clean_revert_reason("VM Exception while processing transaction: revert foo") == "foo"
    assert clean_revert_reason("VM Exception while processing transaction: revert") is None
    assert clean_revert_reason("header not found") is None  # node failure, not a revert
    assert clean_revert_reason(None) is None


def _mint_redeem_functions(abi_path):
    """Every mint/redeem entry point a user can call on that MoC ABI."""
    return [f for f in _abi(abi_path)
            if f.get("type") == "function"
            and f.get("stateMutability") in ("payable", "nonpayable")
            and f["name"].startswith(("mint", "redeem"))]


def _dummy_args(fn_abi):
    values = {"uint256": 42, "address": Web3.to_checksum_address(VENDOR), "bytes32": b"X2".ljust(32, b"\0")}
    return [values[i["type"]] for i in fn_abi["inputs"]]


@pytest.mark.parametrize("abi_path", ["moc/MoC.abi", "rrc20/MoC.abi"])
def test_every_mint_redeem_function_is_mapped(abi_path):
    """Both app modes (MoC: mintBPro..., RRC20: mintRiskPro...) get the token
    and the amount sent for every mint/redeem function of their ABI."""
    contract = w3.eth.contract(abi=_abi(abi_path))
    loaded = {**LOADED, "MoC": SimpleNamespace(sc=contract)}
    functions = _mint_redeem_functions(abi_path)
    assert len(functions) >= 10
    for fn_abi in functions:
        name = fn_abi["name"]
        info = decode_reverted_call(_tx(MOC, contract, name, _dummy_args(fn_abi)), ADDRESSES, loaded)
        assert info["revertedFunction"] == name
        expected_token = ("RISKPROX" if "Prox" in name else
                          "RISKPRO" if ("BPro" in name or "RiskPro" in name) else "STABLE")
        assert info.get("tokenInvolved") == expected_token, name
        if fn_abi["inputs"] and any(i["type"] == "uint256" for i in fn_abi["inputs"]):
            field = "RBTCAmount" if name.startswith("mint") else "amount"
            assert info.get(field) == "42", name


def test_rrc20_mint_stable_token():
    rrc20 = w3.eth.contract(abi=_abi("rrc20/MoC.abi"))
    loaded = {**LOADED, "MoC": SimpleNamespace(sc=rrc20)}
    tx = _tx(MOC, rrc20, "mintStableTokenVendors", [10 ** 18, Web3.to_checksum_address(VENDOR)])
    assert decode_reverted_call(tx, ADDRESSES, loaded) == {
        "revertedFunction": "mintStableTokenVendors", "tokenInvolved": "STABLE", "RBTCAmount": str(10 ** 18)}


class _RpcError(BaseProvider):
    """A node answering every call with this JSON-RPC error, through real web3."""

    def __init__(self, code, message):
        super().__init__()
        self.error = {"code": code, "message": message, "data": "0x"}

    def make_request(self, method, params):
        return {"jsonrpc": "2.0", "id": 1, "error": self.error}


@pytest.mark.parametrize("code,message,expected", [
    (-32015, "VM Exception while processing transaction: revert gas price is above the max allowed",
     "gas price is above the max allowed"),
    (-32015, "VM Exception while processing transaction: revert", None),
    (-32005, "rate limit exceeded", None),
    (-32000, "missing trie node", None),
])
def test_revert_reason_from_node_error(code, message, expected):
    tx = {**_tx(MOC, moc, "redeemBPro", [1]),
          "from": Web3.to_checksum_address(USER), "to": Web3.to_checksum_address(MOC)}
    assert revert_reason(Web3(_RpcError(code, message)), tx) == expected
