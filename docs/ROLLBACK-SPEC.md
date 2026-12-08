# Firmware Rollback & Recovery Specification

## 0. Core Principle: Broker Owns Rollback State (Clients Never Pass LKG Hashes)

The broker is the sole source of truth for `device_lkg` and `flash_tx`. Clients (AI agents or CLI) express **intent only** and are **never required** to look up, cache, or pass LKG / backup hashes:

- **Flash**: `flash(device_id, build_job_id)` — Broker automatically snapshots the current `device_lkg` into `flash_tx.rollback_lkg_id` before writing.
- **Rollback**: `restore(device_id)` — Broker automatically resolves `flash_tx.rollback_lkg_id` (or `device_lkg`), verifies the on-disk artifact SHA-256, and flashes it back.
- **Explicit override (optional)**: `lkg_id` is accepted **only** as an optional parameter when an operator explicitly wants to roll back to an older historical generation.

---

## 1. Problem Statement (Why Rollback Targets Were Lost)

In a `build -> flash -> execute` chain, failures most frequently occur **after** `esptool write_flash` has already overwritten flash memory — specifically during **post-flash readback verification** or **post-reset boot observation**.

In the legacy implementation, three design flaws caused the rollback target to become lost or unusable:

1. **Pre-write fence deadlock**: After a failed post-flash read/boot, the physical flash holds the new (broken) bytes, not the previous LKG bytes. Subsequent recovery/flash attempts that checked "does current flash still match LKG?" failed with `lkg_current_firmware_changed_needs_review` or `lkg_restore_partition_changed_needs_review`.
2. **No Write-Ahead Flash Transaction (`flash_tx`)**: Before `write_flash` started, the broker did not durably record a transaction linking `(rollback_lkg_id, rollback_sha256, attempted_sha256)`. On failure or broker restart, callers had to manually hunt for the previous firmware hash/receipt.
3. **Baseline overwrite on recovery-less flashes**: Flashing without an explicit recovery point overwrote `firmware_lkg.baseline` with the new job ID, obscuring the prior known-good baseline.

---

## 2. Core Data Model (Per-Device Durable Ledger)

Every registered device maintains **two strictly separated durable records** in SQLite (keyed by `device_id`, and for variable-purpose downloaders such as CH340, scoped by `(device_id, target_chip, project_id)`):

### 2.1 `device_lkg` (Last Known Good — Immutable Until Full Verification)
Represents the last firmware proven to work on this device:
- `lkg_id`: unique receipt ID
- `device_id`: target device identifier
- `target_chip`: e.g. `esp32s3`, `esp32p4`, `esp32c6`
- `project_id`: build project identifier
- `kind`: `"artifact_bundle"` | `"full_backup"`
- `firmware_sha256`: SHA-256 of the verified app binary / bundle manifest
- `segments_json`: exact `(offset, size, sha256, artifact_path)` list (always retained on disk while referenced by `device_lkg` or an active `flash_tx`)
- `verified_at`: timestamp when write + readback + boot/post-check succeeded

### 2.2 `flash_tx` (Write-Ahead Flash Transaction)
Written to SQLite **atomically BEFORE `esptool write_flash` touches hardware**:
- `tx_id`: unique transaction ID
- `device_id`: target device identifier
- `rollback_lkg_id`: snapshot of `device_lkg.lkg_id` at pre-write time (nullable ONLY on initial bootstrap flash of a brand-new device)
- `rollback_sha256`: snapshot of `device_lkg.firmware_sha256` at pre-write time
- `attempted_build_id`: build job ID being flashed
- `attempted_sha256`: SHA-256 of the firmware being flashed
- `phase`:
  - `writing` — `write_flash` has started; physical flash is now **dirty**
  - `readback_failed` — post-flash readback mismatch or USB/serial read error
  - `boot_failed` — post-reset boot/observation timed out or reported crash/mismatch
  - `verified` — write + readback + post-check all passed (`device_lkg` promoted)
  - `rolling_back` — rollback write in progress
  - `rolled_back` — rollback write + readback succeeded (`device_lkg` restored)
- `error_code`: structured reason code if failed

---

## 3. State Transitions

```
[Clean: device_lkg = A]
        │
        │ 1. Persist flash_tx(rollback_lkg_id=A, rollback_sha256=sha(A),
        │                     attempted=B, phase="writing")  BEFORE write_flash
        ▼
   [writing (B)]
        │
        ├─ write_flash / readback error ──► [readback_failed]  (flash=dirty, LKG STILL A!)
        │
        ├─ boot / post-check error      ──► [boot_failed]      (flash=dirty, LKG STILL A!)
        │
        └─ write + readback + check OK  ──► [verified]         (promote device_lkg = B)

From [readback_failed] or [boot_failed]:
        │
        │ restore(device_id) — NO manual hash required!
        │ Automatically resolves flash_tx.rollback_lkg_id (= A),
        │ verifies on-disk artifact SHA-256 == rollback_sha256,
        │ BYPASSES "current flash == A" pre-write fence (flash is known dirty!),
        │ writes A + verifies readback.
        ▼
   [rolling_back] ──► [rolled_back]  (flash=clean, device_lkg = A)
```

---

## 4. Safety Invariants

1. **INV-1 (Rollback Hash Never Lost)**:
   Once `flash_tx` is persisted before `write_flash`, `rollback_lkg_id` and `rollback_sha256` remain durably stored in SQLite and returned by `status(view="device")` and `status(view="recovery")` — even across USB disconnects, post-flash read failures, or broker restarts.
2. **INV-2 (No Pre-Write Fence Deadlock on Dirty Flash)**:
   When `flash_tx.phase` is `writing`, `readback_failed`, or `boot_failed`, `restore` **MUST NOT** require the current chip contents to match `A` (since the chip is known to contain broken/partial `B`). Instead, `restore` verifies only:
   - USB device identity matches `device_id`
   - On-disk rollback artifact bytes match `rollback_sha256`
3. **INV-3 (LKG Monotonicity & Garbage-Collection Pinning)**:
   `device_lkg` is updated **only** upon entering `phase = "verified"`. Retention/GC **MUST NOT** delete any artifact or backup referenced by `device_lkg` or by any non-terminal `flash_tx.rollback_lkg_id`.
4. **INV-4 (Zero Manual Hash Lookup)**:
   `restore(device_id=...)` defaults to `flash_tx.rollback_lkg_id` (if a dirty transaction exists) or `device_lkg.lkg_id`. Neither the human operator nor the AI client needs to remember or re-supply the previous SHA-256.
5. **INV-5 (Chain Failure Contract for `build -> flash -> execute`)**:
   - If `build` fails: `flash_tx` is never created; device stays `clean`.
   - If `flash` or `execute` (post-flash boot check) fails:
     - Chain stops immediately and returns:
       ```json
       {
         "ok": false,
         "failed_stage": "flash_readback",
         "device_flash_state": "dirty",
         "tx_id": "...",
         "rollback": {
           "available": true,
           "lkg_id": "...",
           "firmware_sha256": "...",
           "kind": "artifact_bundle"
         }
       }
       ```
     - Optional `auto_rollback: bool = false` on chain execution: if `true`, the broker automatically runs `restore` to `rollback_lkg_id` on `readback_failed` / `boot_failed` and reports both the original failure and the rollback outcome.
6. **INV-6 (Multi-Device & Variable-Purpose Downloader Isolation)**:
   For fixed boards (`guition_s3`, `guition_p4`), LKG and `flash_tx` are keyed by `device_id`.
   For a shared/variable-purpose downloader (`ch340_downloader`), LKG and `flash_tx` are keyed by `(device_id, target_chip, project_id)` so flashing an ESP32-C6 never overwrites or confuses an ESP32-S3 rollback point.
