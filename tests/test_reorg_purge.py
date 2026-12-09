"""purge_reorged_block against a real MongoDB (set TEST_MONGO_URI, e.g. mongodb://127.0.0.1:27117/?directConnection=true)."""
import os
import uuid

import pytest
from pymongo import MongoClient

from indexer.scan_raw_transactions import purge_reorged_block

MONGO_URI = os.environ.get("TEST_MONGO_URI")
pytestmark = pytest.mark.skipif(not MONGO_URI, reason="TEST_MONGO_URI not set")

N = 1000
ORPHAN_HASH = "0x" + "aa" * 32
CANONICAL_HASH = "0x" + "bb" * 32
H = "0x" + "01" * 32      # orphaned at N
OTHER = "0x" + "02" * 32  # canonical tx after the reorg, unrelated to it
OLD = "0x" + "03" * 32    # canonical tx before the reorg


class FakeConnectionManager:
    def get_block(self, block_number):
        assert block_number == N
        return {"hash": bytes.fromhex(CANONICAL_HASH[2:])}


class FakeHelper:
    def __init__(self, client, db_name):
        self.m_client = client
        self.config = {"mongo": {"db": db_name}}
        self.connection_manager = FakeConnectionManager()

    def mongo_collection(self, name):
        return self.m_client[self.config["mongo"]["db"]][name]


@pytest.fixture
def helper():
    client = MongoClient(MONGO_URI)
    db_name = "test_reorg_" + uuid.uuid4().hex[:8]
    yield FakeHelper(client, db_name)
    client.drop_database(db_name)


def test_no_reorg_changes_nothing(helper):
    raw = helper.mongo_collection("raw_transactions")
    raw.insert_one({"hash": OLD, "blockNumber": N, "blockHash": CANONICAL_HASH, "processed": True})
    assert purge_reorged_block(helper, N) is False
    assert raw.find_one({"hash": OLD})["processed"] is True


def test_legacy_raw_txs_without_block_hash_are_not_purged(helper):
    raw = helper.mongo_collection("raw_transactions")
    raw.insert_one({"hash": OLD, "blockNumber": N, "processed": True})  # stored before blockHash existed
    helper.mongo_collection("Transaction").insert_one({"transactionHash": OLD, "event": "RiskProMint"})
    assert purge_reorged_block(helper, N) is False
    assert raw.count_documents({}) == 1 and helper.mongo_collection("Transaction").count_documents({}) == 1


def test_orphan_remined_at_other_height_is_rebuilt(helper):
    raw = helper.mongo_collection("raw_transactions")
    raw.insert_many([
        {"hash": OLD, "blockNumber": N - 5, "blockHash": "0xold", "processed": True},
        {"hash": H, "blockNumber": N, "blockHash": ORPHAN_HASH, "processed": True},       # orphan copy
        {"hash": H, "blockNumber": N + 2, "blockHash": "0xn2", "processed": True},        # canonical copy
        {"hash": OTHER, "blockNumber": N + 3, "blockHash": "0xn3", "processed": True},
    ])
    helper.mongo_collection("event_CoinPairPrice_PricePublished").insert_many([
        {"hash": H, "id_event": H + ":0", "blockNumber": N},
        {"hash": H, "id_event": H + ":1", "blockNumber": N + 2},
        {"hash": OTHER, "id_event": OTHER + ":0", "blockNumber": N + 3},
    ])
    helper.mongo_collection("Transaction").insert_one({"transactionHash": H, "event": "RiskProMint"})

    assert purge_reorged_block(helper, N) is True

    # the orphan copy is gone, the canonical one survives and is re-queued with every later tx
    assert raw.count_documents({"hash": H, "blockNumber": N}) == 0
    assert raw.find_one({"hash": H, "blockNumber": N + 2})["processed"] is False
    assert raw.find_one({"hash": OTHER})["processed"] is False
    assert raw.find_one({"hash": OLD})["processed"] is True
    # records of the re-mined tx (both copies, duplicates included) are purged, to be rebuilt once
    assert helper.mongo_collection("event_CoinPairPrice_PricePublished").count_documents({"hash": H}) == 0
    assert helper.mongo_collection("Transaction").count_documents({"transactionHash": H}) == 0  # no `hash` field
    assert helper.mongo_collection("event_CoinPairPrice_PricePublished").count_documents({"hash": OTHER}) == 1


def test_orphan_remined_at_same_height(helper):
    """Most common case in v1: the tx is in the canonical block that replaced the orphaned one. Its copy
    with the stale blockHash and its records are purged; the confirming scan then re-indexes it."""
    raw = helper.mongo_collection("raw_transactions")
    raw.insert_many([
        {"hash": H, "blockNumber": N, "blockHash": ORPHAN_HASH, "processed": True},
        {"hash": OTHER, "blockNumber": N + 3, "blockHash": "0xn3", "processed": True},
    ])
    helper.mongo_collection("Transaction").insert_one({"hash": H, "transactionHash": H, "event": "Transfer"})

    assert purge_reorged_block(helper, N) is True
    assert raw.count_documents({"hash": H}) == 0
    assert helper.mongo_collection("Transaction").count_documents({}) == 0
    assert raw.find_one({"hash": OTHER})["processed"] is True  # nothing to re-queue
