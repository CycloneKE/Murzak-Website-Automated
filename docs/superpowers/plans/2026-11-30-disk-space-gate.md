# Disk Space Gate Implementation Plan

> **For agentic workers:** implement task by task, test first. Checkboxes track progress.

**Goal:** Refuse sales that use disk when the server would be left with less than a reserve free.

**Architecture:** One small module reads free space and throws the same errors as the memory
check; the three sales checks call it.

**Spec:** `docs/superpowers/specs/2026-11-30-disk-space-gate-design.md`

## Global Constraints
- `MIN_FREE_DISK_GB`, default 10; 0 allowed; anything not a number >= 0 means 10.
- Enforced only when `NODE_ENV=production`.
- Refusal 409 `CAPACITY`; unreadable disk 503 `CAPACITY_UNKNOWN`; zero-disk purchases never read the disk.

## Review Focus
- A purchase leaving exactly the reserve free: accepted.
- A blank `MIN_FREE_DISK_GB=` line: 10, not 0.
- A disk-only product (no memory): still checked.
- A companion change that shrinks an order on a full disk: accepted.
- A full disk must not block mail or domain orders.

### Task 1: The check

**Files:** Create `backend/services/diskSpace.js`, `backend/test/diskSpace.test.js`; modify the `test` script in `backend/package.json`.

**Produces:** `minFreeDiskGb(): number`, `readFreeDiskGb(): Promise<number>` (`statfs("/")`, available blocks, GiB),
`assertDiskHasRoom(diskGb, { readFree = readFreeDiskGb } = {}): Promise<void>`.

- [ ] Write the unit tests, run `node test/diskSpace.test.js`, see them fail
- [ ] Implement, run again, all pass

### Task 2: Wire it into sales

**Files:** Modify `backend/services/orderCapacity.js` (`assertFleetHasHeadroom`, before the zero-memory return),
`backend/services/checkout/orderStore.js` (`createOrder` beside the memory check; `setCompanions` when disk grows),
`backend/.env.example`.

**Consumes:** `assertDiskHasRoom` from Task 1.

- [ ] Add integration tests to `diskSpace.test.js` (production env, huge or zero reserve), see them fail
- [ ] Wire the three calls, run the whole backend chain
- [ ] Commit
