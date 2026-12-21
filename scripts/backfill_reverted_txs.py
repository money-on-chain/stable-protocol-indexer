#!/usr/bin/env python3
"""
One-time backfill: add the decoded call to ERROR rows indexed before the
indexer started doing it (see indexer/revert_info.py).

Why this exists
---------------
Reverted txs are saved in ``Transaction`` as ``event: "ERROR"`` rows. Older
rows only have sender / block / gas, so the webapp can only show a bare
"transaction failed". The live indexer now also saves ``revertedFunction``,
``tokenInvolved``, the amount sent (``RBTCAmount`` for mints, ``amount`` for
redeems / transfers), the transfer recipient and a best-effort
``revertReason``. This script fills the same fields on the old rows with the
same code (``decode_reverted_call`` / ``revert_reason``).

What it touches
---------------
Only ``Transaction`` rows with ``event: "ERROR"`` that have no
``revertedFunction`` and no ``revertBackfilledAt`` yet. Each row gets
``$set`` of the decoded fields plus ``revertBackfilledAt`` (also set when
nothing could be decoded, so a re-run skips it; use ``--retry`` to redo
those). It never touches ``raw_transactions`` or the indexer cursors, and
never overwrites a field the live indexer already wrote (except to repair
a malformed ``revertReason``, see below).

The tx calldata comes from ``raw_transactions`` (same hash), or from the
node (``eth_getTransaction``) when that raw tx is gone.

Revert reasons
--------------
The reason is found by replaying the call (with the tx's own gas price, so
MoC's ``maxGasPrice`` check reproduces) on the state of the block before
it. That needs the node to serve historical state for old blocks; when it
can't, or the replay doesn't fail the same way, the row just gets no
``revertReason``. ``--no-reason`` skips the replays entirely.

Only txs sent to MoC or its tokens are processed. Reverted calls to other
contracts can't be decoded and are mostly oracle publications, often 100x
more; ``--all`` includes them, just to add the reason.

Every run also repairs reasons that an earlier version saved as the node's
whole error object instead of its message.

The summary at the end counts rows per function and per reason.

Config / environment
--------------------
Same as ``backfill_omoc.py``: ``--config`` points at an indexer settings
json, and APP_CONFIG / APP_MONGO_URI / APP_MONGO_DB / APP_CONNECTION_URI
override it.

Usage
-----
    python scripts/backfill_reverted_txs.py --config settings/productive/moc-mainnet.json --dry-run --limit 50
    python scripts/backfill_reverted_txs.py --config settings/productive/moc-mainnet.json
    python scripts/backfill_reverted_txs.py --config config.json --from-block 6000000 --no-reason
"""

import argparse
import collections
import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from indexer.base.hexutils import to_0x
from indexer.logger import log
from indexer.revert_info import decode_reverted_call, repair_revert_reason, revert_reason
from indexer.tasks import StableIndexerTasks

from backfill_omoc import load_config, with_mongo_retries  # noqa: E402  (same dir)


MARKER = "revertBackfilledAt"
BATCH = 1000
# Fields the backfill may add; anything already on the row is kept.
FIELDS = ("revertedFunction", "tokenInvolved", "RBTCAmount", "amount",
          "otherAddress", "isPositive", "revertReason", "status")


class ContractsOnly(StableIndexerTasks):
    """Loads the contracts but schedules nothing: schedule_tasks() also creates
    the indexer's mongo indexes, which would write even on --dry-run."""

    def schedule_tasks(self):
        pass


def load_tasks(config):
    """Load the MoC and token contracts like production. OMOC is left out: it
    isn't needed here, and loading it creates the OMOC indexes in mongo."""
    addresses = {k: v for k, v in config["addresses"].items() if k != "IRegistry"}
    return ContractsOnly({**config, "addresses": addresses})


def raw_tx_for(row, collection_raw, web3):
    """The tx fields decode_reverted_call / revert_reason need."""
    tx_hash = row.get("transactionHash") or row.get("hash")
    if not tx_hash:
        return None

    raw = with_mongo_retries("read raw tx", lambda: collection_raw.find_one(
        {"hash": tx_hash},
        {"hash": 1, "from": 1, "to": 1, "input": 1, "value": 1, "gas": 1,
         "gasPrice": 1, "blockNumber": 1}))
    if raw and raw.get("input"):
        return raw

    try:
        tx = web3.eth.get_transaction(tx_hash)
    except Exception as e:
        log.warning("{0}: not in raw_transactions and not on the node ({1})".format(tx_hash, e))
        return None
    return {
        "hash": tx_hash,
        "from": tx["from"],
        "to": tx["to"],
        "input": to_0x(tx["input"]),
        "value": str(tx["value"]),
        "gas": tx["gas"],
        "gasPrice": str(tx["gasPrice"]),
        "blockNumber": tx["blockNumber"],
    }


def select_rows(rows, collection_raw, contracts_addresses):
    """Keep the rows whose tx went to MoC or its tokens: the only calls that
    can be decoded. The rest (mostly oracle price publications) can be 100x
    more, and would cost one replay each. Returns (kept, skipped, missing);
    rows whose raw tx is gone are kept, the node is asked about them later."""
    targets = {contracts_addresses[key].lower() for key in ("MoC", "TC", "TP", "TG")
               if contracts_addresses.get(key)}
    kept, skipped, missing = [], 0, 0
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        hashes = [row.get("transactionHash") for row in batch]
        to = {raw["hash"]: (raw.get("to") or "").lower() for raw in with_mongo_retries(
            "read tx targets", lambda: list(collection_raw.find(
                {"hash": {"$in": hashes}}, {"_id": 0, "hash": 1, "to": 1})))}
        for row in batch:
            target = to.get(row.get("transactionHash"))
            if target is not None and target not in targets:
                skipped += 1
                continue
            missing += target is None
            kept.append(row)
        if (i // BATCH) % 20 == 19:
            log.info("checked {0}/{1} rows".format(i + len(batch), len(rows)))
    return kept, skipped, missing


def build_update(row, raw, contracts_addresses, contracts_loaded, web3, with_reason=True):
    """Fields to $set on one ERROR row (without the marker). `raw` is the tx
    (raw_tx_for) or None when it could not be found."""
    fields = {}
    if raw:
        fields.update(decode_reverted_call(raw, contracts_addresses, contracts_loaded))
        if with_reason:
            reason = revert_reason(web3, raw)
            if reason:
                fields["revertReason"] = reason
    fields["status"] = "failed"
    # Never overwrite what the live indexer (or a person) already wrote.
    return {k: v for k, v in fields.items() if k in FIELDS and row.get(k) in (None, "")}


def repair_reasons(collection_tx, block_filter, dry_run):
    """Fix revertReason values an earlier version saved as the node's whole
    error object ("{'code': -32015, 'message': ...}"). Needs no node."""
    query = {"event": "ERROR", "revertReason": {"$regex": r"^\{"}, **block_filter}
    rows = with_mongo_retries("list raw reasons", lambda: list(
        collection_tx.find(query, {"revertReason": 1, "transactionHash": 1})))
    for row in rows:
        reason = repair_revert_reason(row["revertReason"])
        change = {"$set": {"revertReason": reason}} if reason else {"$unset": {"revertReason": ""}}
        if dry_run:
            log.info("repair {0}: {1}".format(row.get("transactionHash"), reason))
        else:
            with_mongo_retries("repair reason", lambda: collection_tx.update_one({"_id": row["_id"]}, change))
    log.info("{0} raw revert reasons {1}".format(len(rows), "to repair" if dry_run else "repaired"))


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config.json", help="path to the indexer config json (default: config.json)")
    parser.add_argument("--from-block", type=int, help="only rows at or after this block")
    parser.add_argument("--to-block", type=int, help="only rows at or before this block")
    parser.add_argument("--limit", type=int, help="process at most this many rows")
    parser.add_argument("--all", action="store_true",
                        help="also process txs sent to other contracts (oracles, governance...): only adds the reason")
    parser.add_argument("--no-reason", action="store_true", help="skip the eth_call replays (no revertReason)")
    parser.add_argument("--retry", action="store_true",
                        help="also redo rows a previous run marked but could not decode")
    parser.add_argument("--delay", type=float, default=0, help="seconds to sleep between rows (RPC rate limits)")
    parser.add_argument("--dry-run", action="store_true", help="decode and print only; write nothing")
    return parser.parse_args()


def main():
    args = parse_args()
    config = load_config(args.config)
    tasks = load_tasks(config)
    helper = tasks.connection_helper
    web3 = helper.connection_manager.web3

    collection_tx = helper.mongo_collection("Transaction")
    collection_raw = helper.mongo_collection("raw_transactions")

    query = {"event": "ERROR", "revertedFunction": {"$exists": False}}
    if not args.retry:
        query[MARKER] = {"$exists": False}
    block_filter = {}
    if args.from_block is not None:
        block_filter.setdefault("blockNumber", {})["$gte"] = args.from_block
    if args.to_block is not None:
        block_filter.setdefault("blockNumber", {})["$lte"] = args.to_block
    query.update(block_filter)

    repair_reasons(collection_tx, block_filter, args.dry_run)

    # Collect ids first: the rows are updated while we go.
    rows = with_mongo_retries("list ERROR rows", lambda: list(
        collection_tx.find(query, {"transactionHash": 1}).sort("blockNumber", 1)))
    log.info("{0} ERROR rows pending".format(len(rows)))
    if not args.all:
        rows, skipped, missing = select_rows(rows, collection_raw, tasks.contracts_addresses)
        log.info("  {0} skipped: sent to other contracts (oracles, governance...), see --all".format(skipped))
        log.info("  {0} to process, {1} of them not in raw_transactions (read from the node)".format(
            len(rows), missing))
    ids = [row["_id"] for row in rows]
    if args.limit:
        ids = ids[:args.limit]
    log.info("{0} ERROR rows to backfill ({1})".format(len(ids), "DRY RUN" if args.dry_run else "writing"))

    by_function = collections.Counter()
    by_reason = collections.Counter()
    no_tx = 0
    start = time.time()

    for n, _id in enumerate(ids, 1):
        row = with_mongo_retries("read row", lambda: collection_tx.find_one({"_id": _id}))
        if not row:
            continue

        raw = raw_tx_for(row, collection_raw, web3)
        if not raw:
            no_tx += 1
        update = build_update(row, raw, tasks.contracts_addresses, tasks.contracts_loaded,
                              web3, with_reason=not args.no_reason)
        by_function[update.get("revertedFunction", "(unknown)")] += 1
        by_reason[update.get("revertReason", "(none)")] += 1
        update[MARKER] = datetime.datetime.now()

        if args.dry_run:
            log.info("[{0}/{1}] {2} block {3}: {4}".format(
                n, len(ids), row.get("transactionHash"), row.get("blockNumber"),
                {k: v for k, v in update.items() if k != MARKER}))
        else:
            with_mongo_retries("update row", lambda: collection_tx.update_one({"_id": _id}, {"$set": update}))
            if n % 100 == 0:
                log.info("[{0}/{1}] {2:.0f}s".format(n, len(ids), time.time() - start))

        if args.delay:
            time.sleep(args.delay)

    log.info("Done: {0} rows in {1:.0f}s{2}".format(
        len(ids), time.time() - start, " (dry run, nothing written)" if args.dry_run else ""))
    if no_tx:
        log.info("  {0} rows without tx data (only status set)".format(no_tx))
    log.info("By function:")
    for name, count in by_function.most_common():
        log.info("  {0:>6}  {1}".format(count, name))
    log.info("By revert reason:")
    for name, count in by_reason.most_common():
        log.info("  {0:>6}  {1}".format(count, name))


if __name__ == "__main__":
    main()
