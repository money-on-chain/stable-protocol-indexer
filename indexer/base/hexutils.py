"""
Hex normalization at the web3 -> MongoDB boundary.

web3 >= 6 / hexbytes >= 1 changed what the node data looks like:
  * HexBytes.hex() no longer prefixes "0x"
  * tx["input"] and log["data"] are HexBytes instead of "0x..." strings

The documents in MongoDB (and the APIs reading them) expect the web3 5 shapes:
"0x"-prefixed hex strings for hashes, input and log data. Everything that goes
from the node into Mongo passes through here so the stored format doesn't change.
"""

__all__ = ["to_0x", "normalize_log"]


def to_0x(value):
    """bytes/HexBytes -> "0x..." lowercase hex string. Strings (already hex) and None pass through."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    raise TypeError("Cannot convert {0!r} to a 0x hex string".format(type(value)))


def normalize_log(log):
    """Receipt log -> plain dict stored as web3 5 did: "data" as a 0x string,
    topics / blockHash / transactionHash left as bytes (stored as BSON binary)."""
    d = dict(log)
    if "data" in d:
        d["data"] = to_0x(d["data"])
    return d
