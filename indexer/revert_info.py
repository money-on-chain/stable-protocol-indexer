"""Describe what a reverted (status 0) transaction tried to do.

A reverted tx emits no logs, so the only record of the operation is its
calldata. Decoding it against the contract it was sent to lets the ERROR row
carry the attempted operation (function, token, amount sent, recipient) so the
webapp can show e.g. "mint DOC with 0.01 RBTC - failed" instead of a bare
"transaction failed".
"""
import ast

from web3 import Web3

from indexer.logger import log


# Function name prefix -> (operation, tokenInvolved) for calls to the MoC
# contract, in both app modes: MoC (abi/moc/MoC.abi: BPro / Doc names) and
# RRC20 (abi/rrc20/MoC.abi: RiskPro / StableToken names). Matched in order,
# so the "...Prox" prefixes must stay before "...Pro". Vendor variants
# (mintDocVendors, mintRiskProVendors, ...) share the prefix.
MOC_FUNCTIONS = (
    # app_mode MoC
    ("mintBProx", "mint", "RISKPROX"),
    ("redeemBProx", "redeem", "RISKPROX"),
    ("mintBPro", "mint", "RISKPRO"),
    ("redeemBPro", "redeem", "RISKPRO"),
    ("mintDoc", "mint", "STABLE"),
    ("redeemFreeDoc", "redeem", "STABLE"),
    ("redeemDocRequest", "redeem", "STABLE"),
    ("redeemAllDoc", "redeem", "STABLE"),
    # app_mode RRC20
    ("mintRiskProx", "mint", "RISKPROX"),
    ("redeemRiskProx", "redeem", "RISKPROX"),
    ("mintRiskPro", "mint", "RISKPRO"),
    ("redeemRiskPro", "redeem", "RISKPRO"),
    ("mintStableToken", "mint", "STABLE"),
    ("redeemFreeStableToken", "redeem", "STABLE"),
    ("redeemStableTokenRequest", "redeem", "STABLE"),
    ("redeemAllStableToken", "redeem", "STABLE"),
)

# Contract key (contracts_addresses / contracts_loaded) -> tokenInvolved,
# same naming the Transfer events use (see map_events).
TOKEN_CONTRACTS = (
    ("TC", "RISKPRO"),
    ("TP", "STABLE"),
    ("TG", "TG"),
)

# The token ABI the indexer loads (base/abi/ERC20Token.abi) only has events,
# so token calls are decoded against these standard ERC20 functions instead.
ERC20_FUNCTIONS_ABI = [
    {"type": "function", "name": "transfer", "stateMutability": "nonpayable",
     "inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "approve", "stateMutability": "nonpayable",
     "inputs": [{"name": "spender", "type": "address"}, {"name": "value", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "transferFrom", "stateMutability": "nonpayable",
     "inputs": [{"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]
ERC20_FUNCTIONS = Web3().eth.contract(abi=ERC20_FUNCTIONS_ABI)

REVERT_PREFIXES = ("execution reverted:", "execution reverted", "VM Exception while processing transaction: revert")


def _first_uint(params, fn_abi):
    """First uint argument of the call, in ABI order (the amount for every
    mint/redeem/transfer function above)."""
    for arg in fn_abi.get("inputs", []):
        if arg.get("type", "").startswith("uint") and arg.get("name") in params:
            return params[arg["name"]]
    return None


def _first_address(params, fn_abi):
    for arg in fn_abi.get("inputs", []):
        if arg.get("type") == "address" and arg.get("name") in params:
            return params[arg["name"]]
    return None


def _fn_abi(contract, fn):
    abi = getattr(fn, "abi", None)
    if abi:
        return abi
    name = getattr(fn, "fn_name", None)
    for item in contract.abi:
        if item.get("type") == "function" and item.get("name") == name:
            return item
    return {}


def decode_reverted_call(raw_tx, contracts_addresses, contracts_loaded):
    """Return the extra fields for the ERROR row of `raw_tx`, or {} when the
    call can't be decoded (unknown contract, unknown function, bad input).

    Fields: revertedFunction, tokenInvolved and, when known, RBTCAmount (the
    reserve the user sent to mint), amount (tokens sent to redeem/transfer)
    and otherAddress/isPositive (transfer recipient)."""
    to = (raw_tx.get("to") or "").lower()
    data = raw_tx.get("input")
    if not to or not data or data in ("0x", b""):
        return {}

    def address_of(key):
        value = contracts_addresses.get(key)
        return value.lower() if isinstance(value, str) else None

    if to == address_of("MoC"):
        kind, contract_key = "moc", "MoC"
    else:
        kind, contract_key = None, None
        for key, token in TOKEN_CONTRACTS:
            if to == address_of(key):
                kind, contract_key, token_involved = "token", key, token
                break
        if kind is None:
            return {}

    if kind == "token":
        contract = ERC20_FUNCTIONS
    else:
        contract = getattr(contracts_loaded.get(contract_key), "sc", None)
    if contract is None:
        return {}

    try:
        fn, params = contract.decode_function_input(data)
    except Exception as e:
        log.warning("Reverted tx {0}: cannot decode input ({1})".format(raw_tx.get("hash"), e))
        return {}

    fn_abi = _fn_abi(contract, fn)
    fn_name = fn_abi.get("name") or getattr(fn, "fn_name", "")
    if not fn_name:
        return {}

    info = {"revertedFunction": fn_name}

    if kind == "moc":
        for prefix, operation, token in MOC_FUNCTIONS:
            if fn_name.startswith(prefix):
                info["tokenInvolved"] = token
                amount = _first_uint(params, fn_abi)
                if amount is not None:
                    # Mints are sized in reserve sent, redeems in tokens
                    # sent - same fields the successful events use.
                    field = "RBTCAmount" if operation == "mint" else "amount"
                    info[field] = str(amount)
                break
        return info

    # Token contract: only a plain transfer maps onto a webapp operation.
    info["tokenInvolved"] = token_involved
    if fn_name == "transfer":
        amount = _first_uint(params, fn_abi)
        recipient = _first_address(params, fn_abi)
        if amount is not None:
            info["amount"] = str(amount)
        if recipient:
            info["otherAddress"] = str(recipient).lower()
            info["isPositive"] = False
    return info


def clean_revert_reason(message):
    """'execution reverted: Not enough balance' -> 'Not enough balance'.

    None when there is no reason, or when the message is not a revert at all
    (rate limit, missing historical state, timeout...)."""
    text = str(message or "").strip()
    for prefix in REVERT_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):].strip() or None
    return None


def _error_message(e):
    """The node's own error message. RSK answers reverts with code -32015,
    which web3 raises as Web3RPCError: its .message is the repr of the whole
    error object, the plain text is only in rpc_response."""
    response = getattr(e, "rpc_response", None)
    error = response.get("error") if isinstance(response, dict) else None
    if error is None:
        error = getattr(e, "message", None) or (e.args[0] if e.args else None)
    return error.get("message") if isinstance(error, dict) else error


def repair_revert_reason(saved):
    """Clean a reason saved as the repr of the node's error object."""
    try:
        error = ast.literal_eval(saved)
    except (ValueError, SyntaxError):
        return None
    return clean_revert_reason(error.get("message")) if isinstance(error, dict) else None


def revert_reason(web3, raw_tx):
    """Best-effort revert reason: replay the call on the state of the block
    before the tx. It can differ from what happened on-chain (earlier txs in
    the same block, out-of-gas), so a replay that succeeds or fails without a
    message just returns None."""
    call = {
        "from": raw_tx.get("from"),
        "to": raw_tx.get("to"),
        "data": raw_tx.get("input"),
    }
    value = int(raw_tx.get("value") or 0)
    if value:
        call["value"] = value
    if raw_tx.get("gas"):
        call["gas"] = int(raw_tx["gas"])
    # Needed: MoC rejects mints/redeems over its maxGasPrice ("gas price is
    # above the max allowed"); a call without it runs at gas price 0 and passes.
    if raw_tx.get("gasPrice"):
        call["gasPrice"] = int(raw_tx["gasPrice"])
    try:
        web3.eth.call(call, int(raw_tx["blockNumber"]) - 1)
    except Exception as e:
        return clean_revert_reason(_error_message(e))
    return None
