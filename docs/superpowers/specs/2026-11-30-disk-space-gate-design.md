# Disk space gate (approved 2026-11-30)

## Intent
Stop selling products that use disk when the server is running out of it. Today only
memory has a server-wide check, and the per-order disk limit (50 GB) can exceed the
free space.

## Approaches
| | Actual free space (chosen) | Space already sold |
|---|---|---|
| Refuses when | the purchase would leave less than a reserve free | sold disk would pass the sellable figure |
| Strength | reflects the real disk; stuck job rows cannot distort it | stops overselling before the disk fills |
| Weakness | ignores space sold but not yet used | stale jobs count, which today would block every disk sale |

The owner chose actual free space.

## Behaviour
- A purchase that uses disk is refused when `free disk - its disk < reserve`.
- Reserve: `MIN_FREE_DISK_GB`, default 10. A value of 0 is allowed; anything that is
  not a number of 0 or more falls back to 10.
- Applies where the memory check applies to sales: `assertFleetHasHeadroom` (sign-up,
  plan selection, add-on invoices) and the checkout order's create and companion change.
- Refusal: 409 `CAPACITY`, so checkout offers the waitlist. Disk space that cannot be
  read: 503 `CAPACITY_UNKNOWN` (fails closed).
- A purchase with no disk (mail plans, domains) is never refused by this check, and
  does not read the disk. A companion change is checked only when the order grows.

## Constraints and non-goals
- The backend reads its own filesystem (`statfs("/")`); in the container that is the
  server's disk.
- Enforced only when `NODE_ENV=production`: elsewhere the disk measured is a developer's
  or a CI runner's.
- One server only. Boxes added through `PROVISIONING_TARGETS` are not measured.
- No gate on provisioning jobs, no admin screen, no alerting, no cleanup of stale jobs.
