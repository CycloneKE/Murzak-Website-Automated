// services/diskSpace.js
//
// The server-wide disk gate for sales. Memory is gated on what has been sold
// (capacity.thresholdMb); disk is gated on what is really free on the server,
// because job rows overstate it. In the container, "/" is the server's disk.

const fs = require("fs");

const DEFAULT_MIN_FREE_GB = 10;

/** GB that must stay free after a sale (MIN_FREE_DISK_GB; 0 is allowed). */
function minFreeDiskGb() {
  const raw = String(process.env.MIN_FREE_DISK_GB ?? "").trim();
  const n = raw === "" ? NaN : Number(raw);
  return Number.isFinite(n) && n >= 0 ? n : DEFAULT_MIN_FREE_GB;
}

/** Space still available to write, in GB (1024^3 bytes). */
async function readFreeDiskGb() {
  const s = await fs.promises.statfs("/");
  return (s.bavail * s.bsize) / 1024 ** 3;
}

function refusal(message, statusCode, code) {
  const err = new Error(message);
  err.statusCode = statusCode;
  err.code = code;
  return err;
}

/**
 * Throws when selling `diskGb` more would leave less than the reserve free:
 * 409 "CAPACITY" (checkout offers the waitlist), or 503 "CAPACITY_UNKNOWN" when
 * the disk cannot be read, because unknown is not empty.
 *
 * A purchase with no disk is never refused. Outside production the disk measured
 * would be a developer's or a CI runner's, so nothing is enforced.
 */
async function assertDiskHasRoom(diskGb, { readFree = readFreeDiskGb } = {}) {
  if (!(Number(diskGb) > 0)) return;
  if (process.env.NODE_ENV !== "production") return;

  let free;
  try {
    free = await readFree();
  } catch (e) {
    console.error(`[disk] free space could not be read: ${e.message}`);
  }
  if (!Number.isFinite(free)) {
    throw refusal("We couldn't confirm available capacity just now. Please try again in a moment.", 503, "CAPACITY_UNKNOWN");
  }

  const reserveGb = minFreeDiskGb();
  if (free - Number(diskGb) < reserveGb) {
    console.warn(`[disk] refusing a ${diskGb}GB sale: ${free.toFixed(1)}GB free, ${reserveGb}GB must stay free`);
    const err = refusal(
      "We're at capacity for this configuration right now. Join the waitlist and we'll email you the moment a slot frees up.",
      409,
      "CAPACITY"
    );
    err.footprint = { diskGb: Number(diskGb), freeDiskGb: free, reserveGb };
    throw err;
  }
}

module.exports = { DEFAULT_MIN_FREE_GB, minFreeDiskGb, readFreeDiskGb, assertDiskHasRoom };
