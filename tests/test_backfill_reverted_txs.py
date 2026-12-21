"""scripts/backfill_reverted_txs.py against a real MongoDB (set TEST_MONGO_URI,
e.g. mongodb://127.0.0.1:27117/?directConnection=true). Node and contract
loading are faked."""
import os
import sys
import uuid
from types import SimpleNamespace

import pytest
from pymongo import MongoClient
from web3 import Web3
from web3.exceptions import ContractLogicError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import backfill_reverted_txs as backfill  # noqa: E402
from test_revert_info import ADDRESSES, LOADED, MOC, TG, USER, VENDOR, DEST, moc, token  # noqa: E402

MONGO_URI = os.environ.get("TEST_MONGO_URI")
pytestmark = pytest.mark.skipif(not MONGO_URI, reason="TEST_MONGO_URI not set")

GAS_REASON = "gas price is above the max allowed"


def _h(n):
    return "0x" + ("%02x" % n) * 32


class FakeEth:
    """eth_call reverts like MoC's isValidGasPrice when gasPrice > 60000000."""

    def __init__(self, txs):
        self.txs = txs
        self.calls = []

    def call(self, tx, block):
        self.calls.append(tx)
        if tx.get("gasPrice", 0) > 60000000:
            raise ContractLogicError("execution reverted: " + GAS_REASON)
        return b""

    def get_transaction(self, tx_hash):
        if tx_hash not in self.txs:
            raise Exception("not found")
        return self.txs[tx_hash]


@pytest.fixture
def env(monkeypatch):
    client = MongoClient(MONGO_URI)
    db = client["test_backfill_rev_" + uuid.uuid4().hex[:8]]
    tx_col, raw_col = db["Transaction"], db["raw_transactions"]

    mint = moc.encode_abi("mintDocVendors", args=[10 ** 16, Web3.to_checksum_address(VENDOR)])
    send = token.encode_abi("transfer", args=[Web3.to_checksum_address(DEST), 9])

    # 1: mint over maxGasPrice, raw tx in mongo
    raw_col.insert_one({"hash": _h(1), "from": USER, "to": MOC, "input": mint, "value": str(10 ** 16),
                        "gas": 1000000, "gasPrice": "65164000", "blockNumber": 100})
    # 2: MOC transfer, raw tx gone from mongo -> read from the node
    node_txs = {_h(2): {"from": USER, "to": TG, "input": send, "value": 0, "gas": 60000,
                        "gasPrice": 59000000, "blockNumber": 101}}
    rows = [
        {"_id": "a", "event": "ERROR", "transactionHash": _h(1), "address": USER, "blockNumber": 100},
        {"_id": "b", "event": "ERROR", "transactionHash": _h(2), "address": USER, "blockNumber": 101},
        # 3: tx nowhere -> only status + marker
        {"_id": "c", "event": "ERROR", "transactionHash": _h(3), "address": USER, "blockNumber": 102},
        # already decoded by the live indexer -> untouched
        {"_id": "d", "event": "ERROR", "transactionHash": _h(4), "address": USER, "blockNumber": 103,
         "revertedFunction": "redeemBProVendors", "status": "failed"},
        # not an ERROR row -> untouched
        {"_id": "e", "event": "Transfer", "transactionHash": _h(5), "address": USER, "blockNumber": 104},
    ]
    tx_col.insert_many(rows)

    eth = FakeEth(node_txs)
    tasks = SimpleNamespace(
        connection_helper=SimpleNamespace(
            connection_manager=SimpleNamespace(web3=SimpleNamespace(eth=eth)),
            mongo_collection=lambda name: db[name]),
        contracts_addresses=ADDRESSES,
        contracts_loaded=LOADED)
    monkeypatch.setattr(backfill, "load_config", lambda path: {})
    monkeypatch.setattr(backfill, "load_tasks", lambda config: tasks)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["backfill_reverted_txs.py", *argv])
        backfill.main()
        return {row["_id"]: row for row in tx_col.find()}

    yield run, eth
    client.drop_database(db.name)
    client.close()


def test_backfill(env):
    run, eth = env
    rows = run()

    a = rows["a"]
    assert a["revertedFunction"] == "mintDocVendors" and a["tokenInvolved"] == "STABLE"
    assert a["RBTCAmount"] == str(10 ** 16) and a["status"] == "failed"
    assert a["revertReason"] == GAS_REASON and backfill.MARKER in a

    b = rows["b"]
    assert b["revertedFunction"] == "transfer" and b["tokenInvolved"] == "TG" and b["amount"] == "9"
    assert b["otherAddress"] == DEST and b["isPositive"] is False
    assert "revertReason" not in b  # replay succeeded: no reason guessed

    c = rows["c"]
    assert c["status"] == "failed" and backfill.MARKER in c and "revertedFunction" not in c

    assert backfill.MARKER not in rows["d"] and rows["d"]["revertedFunction"] == "redeemBProVendors"
    assert backfill.MARKER not in rows["e"] and "status" not in rows["e"]

    # Re-run: nothing left (c is marked), no new replays.
    calls = len(eth.calls)
    again = run()
    assert again["c"][backfill.MARKER] == c[backfill.MARKER] and len(eth.calls) == calls


def test_dry_run_writes_nothing(env):
    run, _ = env
    rows = run("--dry-run")
    assert not any(backfill.MARKER in row for row in rows.values())
    assert "revertedFunction" not in rows["a"]


def test_no_reason_and_block_range(env):
    run, eth = env
    rows = run("--no-reason", "--from-block", "100", "--to-block", "100")
    assert rows["a"]["revertedFunction"] == "mintDocVendors" and "revertReason" not in rows["a"]
    assert backfill.MARKER not in rows["b"] and eth.calls == []


def test_repairs_reasons_saved_as_error_object(env):
    run, _ = env
    col = backfill.load_tasks({}).connection_helper.mongo_collection("Transaction")
    raw = str({"code": -32015, "message": "VM Exception while processing transaction: revert " + GAS_REASON,
               "data": "0x08c379a0"})
    base = {"event": "ERROR", "address": USER, "blockNumber": 105, "revertedFunction": "mintDocVendors"}
    col.insert_many([
        {**base, "_id": "raw", "transactionHash": _h(6), "revertReason": raw},
        {**base, "_id": "node", "transactionHash": _h(7), "revertReason": str({"code": -32005, "message": "rate limit"})},
        {**base, "_id": "good", "transactionHash": _h(8), "revertReason": "amount is not enough"},
    ])
    assert run("--dry-run")["raw"]["revertReason"] == raw
    rows = run()
    assert rows["raw"]["revertReason"] == GAS_REASON
    assert "revertReason" not in rows["node"]
    assert rows["good"]["revertReason"] == "amount is not enough"


def test_skips_txs_to_other_contracts(env, monkeypatch):
    run, eth = env
    monkeypatch.setattr(backfill, "BATCH", 2)  # several batches
    mongo = backfill.load_tasks({}).connection_helper.mongo_collection
    mongo("Transaction").insert_many([
        {"_id": "o%d" % n, "event": "ERROR", "transactionHash": _h(20 + n), "address": USER, "blockNumber": 90 + n}
        for n in range(5)])
    mongo("raw_transactions").insert_many([
        {"hash": _h(20 + n), "from": USER, "to": "0x" + "99" * 20, "input": "0x12345678", "value": "0",
         "gas": 100000, "gasPrice": "65164000", "blockNumber": 90 + n} for n in range(5)])

    rows = run()
    assert all(backfill.MARKER not in rows["o%d" % n] for n in range(5))
    assert len(eth.calls) == 2  # only the mint and the transfer were replayed
    assert rows["a"]["revertedFunction"] == "mintDocVendors"
    assert rows["b"]["revertedFunction"] == "transfer"  # raw tx gone: kept, read from the node

    rows = run("--all")
    assert all(rows["o%d" % n]["revertReason"] == GAS_REASON for n in range(5))
