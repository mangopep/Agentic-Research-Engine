# 0015. Reconciliation deletes under per-object locks, not the collection lock

**Status:** Accepted

The owner asked for the options to be evaluated before implementation; this record is that evaluation.

**Implementation:** Implemented with contract tests. The real-service race test and the unchanged starvation and latency trial have not been run yet; results go in [Reconciliation](../design/storage.md#reconciliation).

## Problem

Reconciliation removes objects that no record needs. PostgreSQL and the object store cannot share
a transaction, so deleting must never race with a save of the same content. The first design
took the collection lock exclusively while it deleted. Starvation was solved (20/20 trials), but
the exclusive hold made saves wait: p95 save latency during reconciliation was 118 ms against
24.5 ms in steady state, and the requirement is at most twice steady state (49 ms).

## Facts the design relies on

- An object's name is the SHA-256 of its content, so the same bytes always map to one key.
- A save hashes the content before it writes, writes the object (which refreshes its age), then
  records the version. The danger is only the gap between the object being written and the record
  existing.
- The object store offers no conditional delete we can rely on (not verified on SeaweedFS, so the
  protocol does not use one).
- PostgreSQL advisory transaction locks vanish with their connection, so a crashed holder
  leaves nothing behind.

## Options

| Option | Correct | Saves wait for reconciliation | Cost |
|---|---|---|---|
| A. Exclusive collection lock while deleting (current) | yes | every save of the collection, for the whole delete call | fails the latency target |
| B. Record deletion intents, then delete | needs a fence anyway: a save must cancel the intent and the deleter must be excluded from a save that wrote the object but has not yet recorded it, which is the same per-object exclusion as C, plus a table, states and retries to bound | no | most state and the most failure modes |
| C. Per-object lock held by a save from hashing to recording, taken without waiting by the deleter | yes | only a save of the very same content, and then for one object's delete | one lock per object, no new table |
| D. Conditional delete in the object store | would be correct | no | not available as a dependable operation |

## Decision: C

Deletion is a function of the world, not of recorded intent, so there is no intent to lose.

1. **Save**: take the collection lock shared (unchanged, this is what stops a reassignment), hash
   the content, take the per-object lock for `(collection, key)` before writing, write, record the
   version, release. The per-object lock is on the connection that already holds the collection
   lock, so a save still uses one lock connection.
2. **Reconcile**: list and read records without locks (unchanged). For old, unreferenced
   candidates, in batches: take the collection lock shared, then try the per-object lock of each
   candidate **without waiting**. A candidate whose lock is taken is being saved, so it is
   skipped: it is about to be referenced, which is the safe direction. For the candidates it
   holds, read the records again (a save that finished since has recorded the version), delete
   those still unreferenced in one call, release.
3. **Reassignment and cleanup** still need the exclusive collection lock and the existing
   reconcile request; deleting unused objects no longer does.

## Invariants

- I1. An object is deleted only while its per-object lock is held and after the records were read
  with that lock held.
- I2. A save holds that lock from before the write until after the record exists. So if a deleter
  holds it, no save of that content is between its steps, and one that starts later waits for the
  delete to finish and then writes the object again.
- I3. Deletion is derived each pass from the listing and the records. A crash at any point
  leaves either the object (found again next pass) or no object (nothing to do). There is no
  intent to lose, nothing to mark complete wrongly, and nothing that retries without bound.
- I4. The lock key includes the collection, and the store is resolved for the collection under
  the shared collection lock, so a deleter cannot touch another collection or an old trust group
  after a reassignment.
- I5. A save that cannot get the per-object lock within a bound (another save of the same content,
  or a delete in progress) fails with a retryable error instead of waiting forever.
- I6. A failed delete reports the keys it could not remove and does not claim completion.

## Crash and interruption points tested

after listing; after reading records; after taking locks; after the second read; during the delete
call (object store fails); after deleting; a save that crashes between write and record while a
reconcile runs (lock vanishes with the connection, object is kept for its age, then collected).

## Consequences

Saves of different content never wait for reconciliation. The unchanged latency target is
re-measured with the original trial; if it is still not met the result is recorded as such.

## Result of the per-object locks, and what the latency really depends on

The per-object-lock design was implemented and run with the unchanged trial (10 December 2026). It
solved starvation (no trial needed a second attempt) but p95 save latency during a request stayed at
111.9 ms against 24.1 ms steady (118 ms before), so **locking was not the cause**.

An attribution run measured save latency while only one background activity ran, on a collection of
33,000 objects:

| Background activity | p95 save latency |
|---|---|
| None | 21.8 ms |
| Listing the collection from the store (no lock, no deletion) | 131.8 ms |
| Reading the recorded keys from PostgreSQL | 71.3 ms |
| Full reconciliation | 132.6 ms |

Listing a large collection on the single-node store slows concurrent saves about six times, with no
lock involved. Reconciliation costs no more than its listing. The lever is how fast the scan runs,
so reconciliation now pauses after each page of 1,000 objects listed or judged and after each
deletion batch (`pace`, 250 ms by default). With a pause per page on a collection of 80,000 objects,
saves ran at 49.6 ms (50 ms pause), 38.4 ms (250 ms) and 28.1 ms (1 s) against 23.9 ms steady. The
price is a longer scan; no save waits for it.

## Latest result (12 December 2026)

With paced listing and paged key reads, the bounded diagnostic met both limits on a quiet host: p95 save latency during a pass 40.1 ms against 21.7 ms steady (1.85x; limits 2x and 49 ms), on a collection that grew to 278,841 objects, with no starved pass and nothing missing or left unreferenced. An earlier run met them too (47.7 against 31.0 ms). Three runs on an overloaded laptop are recorded as invalid, not as results. The margin is thin and a pass takes longer as the collection grows, so the requirement is met with those limits stated, not with room to spare. See [storage](../design/storage.md#result-with-paced-listing).
