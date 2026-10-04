# WASM Skill Encryption — Design Document

> **Status:** Draft  
> **Applies to:** `mpx-wasm-deploy.py`, `core_gateway`, ESP32 WASM loader  
> **Dependencies:** AES-256-GCM (same primitives as WebSocket encryption, `crypto.py`)  
> **Offline:** Yes — single-skill keys are derived on-device with no network calls

---

## 1. Problem Statement

WASM skill binaries deployed to MPX robot hardware (ESP32) currently reside in LittleFS as **plain unencrypted files**. This creates several risks:

1. **Physical flash dump** — An attacker can desolder the flash chip or use a UART bootloader to extract the raw `.wasm` file.
2. **Cross-robot theft** — A skill deployed to one robot can be copied to any other ESP32 and run without modification.
3. **Code analysis** — Extracted WASM can be decompiled to WAT via standard tools (`wasm2wat`, `wasm-decompile`) revealing proprietary algorithms, constants, and IP.

### Constraints

- **Offline execution** — Skills must run without a network connection. The robot cannot call a server for authorization at runtime.
- **ESP32 resource limits** — RAM is constrained (typically 320 KB–8 MB depending on variant). Decryption must be fast and memory-efficient.
- **No TEE/secure enclave** — On ESP32 there is no TrustZone or dedicated secure processor. Runtime plaintext in RAM is an accepted risk.
- **Backward compatibility** — Existing unencrypted `.wasm` files should still load (graceful fallback).
- **Minimal deploy pipeline changes** — The developer workflow (`mpx-awa publish`) should not change. Encryption happens at the deployment step.

---

## 2. Threat Model

| Threat | Severity | Encryption Mitigates? | Notes |
|---|---|---|---|
| Bulk flash extraction via cheap programmer | High | ✅ Yes | Encrypted file is useless without key |
| Copying encrypted blob to another ESP32 | High | ✅ Yes | GCM auth tag fails (different key) |
| Public leak in skill marketplace/repo | High | ✅ Yes | Ciphertext only |
| Owner dumps own device's decrypted WASM | Medium | ❌ No | Legitimate owner has key access; runtime plaintext is unavoidable |
| JTAG/SWD RAM dump at runtime | High | ❌ No | Requires physical access + equipment; mitigated through secure boot |
| Modified firmware that dumps decrypted buffer | High | ❌ No | Mitigated through secure boot chain |
| Side-channel extraction of eFuse key | Low | ❌ No | Requires decapping; impractical for most attackers |

**Design goal:** Raise the bar from *"drag-and-drop"* piracy to *"requires dedicated hardware lab effort."*

---

## 3. Key Architecture

### 3.1 Key Hierarchy

Two-layer key system using the same AES-256-GCM primitives already in use for WebSocket encryption.

```
                        ┌──────────────────────────────────────┐
                        │         Robot Root Key               │
                        │      (32 bytes, per-robot)           │
                        │   Stored in: DB + eFuse/secure NVS   │
                        │   Same key used for WebSocket auth   │
                        └──────────────┬───────────────────────┘
                                       │  AES-256-GCM (wrap)
                                       │  AAD = "wasm-wrap:" + robot_uuid
                        ┌──────────────▼───────────────────────┐
                        │        Per-Skill Key                 │
                        │   (32 bytes, random, one per         │
                        │    skill version per robot)          │
                        │   Generated at deploy, discarded     │
                        │   after wrapping. NEVER stored on    │
                        │   server or persisted.               │
                        └──────────────┬───────────────────────┘
                                       │  AES-256-GCM (encrypt)
                                       │  AAD = "wasm-skill:" + skill_id
                        ┌──────────────▼───────────────────────┐
                        │      Encrypted WASM Binary           │
                        │   Stored on LittleFS as blob         │
                        │   Header: magic + wrap_iv +         │
                        │   wrapped_key + wasm_iv              │
                        └──────────────────────────────────────┘
```

### 3.2 Properties

| Property | Mechanism |
|---|---|
| **Hardware binding** | Per-skill key is wrapped with the robot's root key. Only that robot can unwrap it. |
| **Per-skill isolation** | Each skill version has its own random key. Leaking one does not compromise others. |
| **Rotatable** | Re-deploying a skill generates a fresh key. No robot re-provisioning needed. |
| **No server state** | The server generates, wraps, and discards the skill key. No new DB columns or storage. |
| **Stateless deployment** | The deployer only needs the robot UUID and its AES key hex — already available. |

---

## 4. File Format

### 4.1 Single-Blob Format

Each encrypted skill is stored as one contiguous file on LittleFS. No separate key files.

```
Offset  Size     Field              Description
──────  ──────   ─────────────────  ──────────────────────────────────────
 0       4       magic              ASCII "MPXE" (MPX Encrypted)
 4       1       version            Format version (currently 0x01)
 5      12       wrap_iv            96-bit random nonce for key wrap
17      48       wrapped_skill_key  AES-256-GCM(32B skill_key || 16B tag)
65       1       key_algo           Key derivation metadata (0x00 = direct)
66      12       wasm_iv            96-bit random nonce for WASM encryption
78       N       encrypted_wasm     AES-256-GCM ciphertext
78+N    16       wasm_tag           GCM authentication tag for WASM data

  Total header: 78 bytes
  Overhead per file: 78 bytes + original WASM size
```

### 4.2 GCM Parameters

| Parameter | Wrap | Encrypt |
|---|---|---|
| Cipher | AES-256-GCM | AES-256-GCM |
| Key | Robot root key (32 bytes) | Per-skill key (32 bytes) |
| Nonce (IV) | Random 12 bytes, stored in `wrap_iv` | Random 12 bytes, stored in `wasm_iv` |
| AAD | `"wasm-wrap:<robot_uuid>"` (UTF-8) | `"wasm-skill:<skill_id>"` (UTF-8) |
| Auth tag | 16 bytes, appended to ciphertext | 16 bytes, appended to ciphertext |

**Why different AADs per crypto operation:** Prevents cross-context confusion. An attacker who swaps ciphertexts between wrap and encrypt positions cannot produce a valid decryption.

### 4.3 Plain `.wasm` — Developer Mode (Intentional, Not Legacy)

The robot MUST accept plain unencrypted `.wasm` files alongside `MPXE` blobs. This is not backward compatibility — it's an essential developer workflow.

```
mpx-cli build skill.c              # compile to plain .wasm
mpx-cli upload skill.wasm           # push directly to robot via HTTP
mpx-cli run skill.wasm              # execute immediately for testing
```

During development, a creator iterates rapidly on their own robot. There is no marketplace, no distribution, no piracy risk. Encryption would only slow the edit → upload → run loop.

Encryption is applied only at **marketplace deployment time** — when a skill is published and deployed to production robots via `mpx-wasm-deploy.py` or the gateway deploy endpoint.

**Detection at load time:**

```python
if data[:4] == b"MPXE":
    # encrypted path: unwrap → decrypt → load
else:
    # plain .wasm (developer mode): load directly
```

The two paths coexist permanently. A developer can `mpx-cli upload` a plain `.wasm` and the same robot can load encrypted marketplace skills without conflict.

---

## 5. Deployment Flow

### 5.1 Server-Side Encryption (in `mpx-wasm-deploy.py`)

The `make_write_lua_commands()` function is modified to accept raw WASM bytes and a robot key, and produce the encrypted blob instead of the plain binary.

```
┌─────────────┐     ┌──────────────┐     ┌──────────────────┐
│  GCS Store   │     │  mpx-wasm-   │     │  Host Listener   │
│  (fake-gcs)  │     │  deploy.py   │     │  (to robot)      │
│              │     │              │     │                  │
│  skill.wasm  │────→│  1. Download │     │                  │
│              │     │  2. Fetch    │     │                  │
│              │     │     robot    │     │                  │
│              │     │     AES key  │     │                  │
│              │     │     from DB  │     │                  │
│              │     │              │     │                  │
│              │     │  3. Generate │     │                  │
│              │     │     skill_key│     │                  │
│              │     │  4. Wrap     │     │                  │
│              │     │     skill_key│     │                  │
│              │     │  5. Encrypt  │     │                  │
│              │     │     wasm     │     │                  │
│              │     │  6. Build    │     │                  │
│              │     │     MPXE blob│     │                  │
│              │     │  7. Chunk +  │     │                  │
│              │     │     Lua push │────→│  8. Bridge →     │
│              │     │              │     │     Robot        │
└─────────────┘     └──────────────┘     └──────────────────┘
```

**Algorithm (pseudocode):**

```python
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

def encrypt_wasm_for_robot(
    robot_uuid: str,
    robot_key_hex: str,
    skill_id: str,
    wasm_bytes: bytes,
) -> bytes:
    """
    Encrypt a WASM binary for a specific robot.

    Returns a single MPXE-format blob ready for LittleFS.
    The per-skill key is generated, used, and discarded (not persisted).
    """
    robot_key = bytes.fromhex(robot_key_hex)

    # 1. Generate a fresh, random per-skill key
    skill_key = os.urandom(32)

    # 2. Wrap the skill key with the robot's root key
    wrap_iv = os.urandom(12)
    aesgcm = AESGCM(robot_key)
    wrap_aad = f"wasm-wrap:{robot_uuid}".encode("utf-8")
    wrapped_key_ct = aesgcm.encrypt(wrap_iv, skill_key, wrap_aad)
    # wrapped_key_ct = 32 bytes ciphertext + 16 bytes GCM tag = 48 bytes

    # 3. Encrypt the WASM binary with the skill key
    wasm_iv = os.urandom(12)
    aesgcm_wasm = AESGCM(skill_key)
    wasm_aad = f"wasm-skill:{skill_id}".encode("utf-8")
    wasm_ct = aesgcm_wasm.encrypt(wasm_iv, wasm_bytes, wasm_aad)
    # wasm_ct = N bytes ciphertext + 16 bytes GCM tag

    # 4. Build single blob
    blob = b"MPXE"              # magic          [4]
    blob += bytes([0x01])       # version        [1]
    blob += wrap_iv             # 12 bytes       [12]
    blob += wrapped_key_ct      # 48 bytes       [48]
    blob += bytes([0x00])       # key_algo       [1]
    blob += wasm_iv             # 12 bytes       [12]
    blob += wasm_ct             # N + 16         [N+16]

    return blob
```

### 5.2 Key Retrieval for Deploy

The deploy script (`mpx-wasm-deploy.py`) already has DB access via `docker exec`. The robot's AES key is fetched from the `robots` table:

```python
def get_robot_key(robot_uuid: str) -> str | None:
    """Fetch the robot's AES-256 key hex from the DB."""
    sql = f"SELECT aes_key_hex FROM robots WHERE robot_uuid = '{robot_uuid}';"
    rows = db_query(sql)
    if rows and len(rows[0]) >= 1:
        return rows[0][0]
    return None
```

The deployer does NOT store or log the key — it reads it from DB, does the encryption in memory, and discards it.

### 5.3 Deploy Pipeline (`cmd_push` path)

The existing `make_write_lua_commands()` writes base64-encoded data via chunked Lua `fs.write()` commands. The change is minimal:

```python
# Before (current):
commands = make_write_lua_commands(robot_path, wasm_data)

# After:
robot_key_hex = get_robot_key(robot_uuid)
encrypted_blob = encrypt_wasm_for_robot(robot_uuid, robot_key_hex, skill_id, wasm_data)
commands = make_write_lua_commands(robot_path, encrypted_blob)
```

Everything else — chunking, base64 encoding, push via bridge — stays the same.

---

## 6. Robot-Side Decryption (ESP32 Firmware)

### 6.1 Loader Entry Point

The `wasm.run(path)` function in the ESP32 firmware detects the `MPXE` magic and routes to the decryption path:

```
                         ┌─────────────────────┐
                         │  wasm.run(path)      │
                         │  read LittleFS file  │
                         └────────┬────────────┘
                                  │
                    ┌─────────────▼─────────────┐
                    │  data[:4] == "MPXE"?      │
                    └──────┬──────────┬─────────┘
                           │ yes      │ no
                    ┌──────▼────┐  ┌──▼──────────┐
                    │ Decrypt   │  │ Legacy load  │
                    │ pipeline  │  │ (unchanged)  │
                    └──────┬────┘  └──────────────┘
                           │
                    ┌──────▼──────┐
                    │ wasm_load() │
                    │ (plaintext) │
                    └─────────────┘
```

### 6.2 Firmware: `wasm_run()` Dispatcher

The firmware exposes `wasm.run(path, entry_point)` from Lua. This is the
single entry point. The dispatcher logic:

```
wasm_run(path, entry_point):
    1. Read file from LittleFS into memory
    2. Check first 4 bytes:
       a. "MPXE"  → enter decryption pipeline (§6.3)
       b. else    → treat as plain .wasm, pass directly to wasm_load()
    3. Call wasm_load(decrypted_or_raw_bytes, size)
    4. If decrypted path: zero the decrypted buffer in memory, then free it
```

Filesystem reads may use the same LittleFS API already in the firmware.
No new filesystem code needed.

### 6.3 Firmware: Decryption Pipeline (MPXE Path)

Step-by-step. Each step has a single well-defined failure mode.

---

**Step 1 — Validate header**

| Field | Offset | Size | Expected | Failure |
|---|---|---|---|---|
| Magic | 0 | 4 | `MPXE` (0x4D505845) | Not MPXE → fall through to plain load (already handled by dispatcher) |
| Version | 4 | 1 | `0x01` | Unknown version → reject |
| Key algo | 65 | 1 | `0x00` (reserved) | Unexpected value → log warning, continue |

Minimum valid blob size: **102 bytes** (86 header + 1 byte WASM + 16 tag).
Anything shorter → reject as truncated.

---

**Step 2 — Parse header fields**

| Field | Offset | Size |
|---|---|---|
| wrap_iv | 5 | 12 bytes |
| wrapped_skill_key | 17 | 48 bytes (32 ct + 16 tag) |
| skill_id_hash | 66 | 8 bytes (SHA-256[:8]) |
| wasm_iv | 74 | 12 bytes |
| encrypted_wasm | 86 | N bytes |
| wasm_tag | 86+N | 16 bytes |

---

**Step 3 — Read robot key from eFuse**

The robot's AES-256 key lives in an eFuse block. Read it via
`esp_efuse_read_field_blob()`. If the key block is all zeros (meaning
unprovisioned), reject with "robot not provisioned."

The key MUST NEVER be exposed to:
  - The Lua runtime (not accessible from Lua scripts)
  - NVS (non-volatile storage readable by application code)
  - Any debug/log output

The only data path is: eFuse → mbedTLS GCM context → discarded.

---

**Step 4 — Unwrap the per-skill key**

Perform AES-256-GCM decryption of the wrapped key:

```
key      = robot_key  (32 bytes, from eFuse)
iv       = wrap_iv    (12 bytes, from MPXE header)
aad      = "wasm-wrap:v1:" + robot_uuid   (UTF-8)
cipher   = wrapped_skill_key[0:32]
tag      = wrapped_skill_key[32:48]
output   = skill_key  (32 bytes)
```

**Failure: GCM auth tag mismatch** → the blob was encrypted for a
different robot or tampered in transit. Reject. **Do not fall through**
to plain WASM loading.

---

**Step 5 — Decrypt the WASM binary**

Perform AES-256-GCM decryption of the WASM payload:

```
key      = skill_key   (32 bytes, from unwrap)
iv       = wasm_iv     (12 bytes, from MPXE header)
aad      = "wasm-skill:v1:" + hex(skill_id_hash)   (UTF-8)
cipher   = encrypted_wasm  (N bytes from MPXE)
tag      = wasm_tag    (16 bytes from MPXE)
output   = raw WASM bytes  (N bytes)
```

**Failure: GCM auth tag mismatch** → the blob is corrupted or tampered.
Reject.

---

**Step 6 — Secure buffer lifecycle**

| Buffer | Where it lives | When to zero |
|---|---|---|
| robot_key | Stack, 32 bytes | Immediately after unwrap completes |
| skill_key | Stack, 32 bytes | Immediately after WASM decrypt completes |
| decrypted WASM | Heap, N bytes | Immediately after `wasm_load()` returns, before `free()` |

Zero a buffer using a **compiler-proof** function:
- Prefer `mbedtls_platform_zeroize()` (available in ESP-IDF if mbedTLS
  is configured with `MBEDTLS_PLATFORM_ZEROIZE_ALT` or the default).
- Fallback: iterate with a `volatile` pointer cast.
- **Do not use plain `memset()`** — the compiler may optimize it away
  as a dead store when the buffer is about to be freed.

### 6.4 Error Handling Matrix

| Condition | Error | Action |
|---|---|---|
| First 4 bytes != `MPXE` | — | Load as plain `.wasm` |
| File smaller than 102 bytes | Truncated | Log, reject |
| Version != 0x01 | Unsupported version | Log, reject |
| eFuse key is all zeros | Unprovisioned robot | Log, reject |
| eFuse read fails (SPI error) | Hardware error | Log, reject |
| GCM auth fail on unwrap | Wrong robot | Log, reject. **Do not fallback** |
| GCM auth fail on decrypt | Tampered blob | Log, reject. **Do not fallback** |
| mbedTLS internal error | Crypto error | Log, reject |
| malloc fails for decrypt buffer | Out of memory | Log, reject |

### 6.5 Lua Binding Requirements

The existing Lua binding for `wasm.run()` should need no changes **if**
it already passes the path string directly to a C function that handles
file I/O. If the binding does file I/O in Lua (reads bytes via `fs.read()`)
then passes them to the C loader, the `MPXE` detection must happen at the
C layer, not in Lua — because Lua can't access the eFuse key.

Recommended approach:

```
Lua:  wasm.run("/backflipping.wasm", "on_start")
      ↓
C:    wasm_run(path, entry_point)
        reads LittleFS → checks magic → decrypts if MPXE → wasm_load()
```

### 6.6 Configuration Parameters

These values must be available to the firmware at build time (kconfig) or
at runtime (NVS for the UUID):

| Parameter | Source | Example |
|---|---|---|
| eFuse block index | kconfig | `CONFIG_MPX_EFUSE_BLK` = 0 (dev) / 1 (prod) |
| Robot UUID | kconfig or NVS | `MPX-DOG-01` |
| Max decrypt timeout | kconfig | 1000 ms |

---

## 7. Deployment Configuration Changes

### 7.1 New `mpx-wasm-deploy.py` command: `encrypt`

Add a standalone `encrypt` command that encrypts a local WASM file without deploying. Useful for testing:

```bash
# Encrypt a local wasm for a specific robot
python3 mpx-wasm-deploy.py encrypt skill.wasm MPX-DOG-01

# Output: skill.wasm → skill.wasm.mpxe

# Encrypt and push
python3 mpx-wasm-deploy.py push MPX-DOG-01
# (now includes encryption step)
```

### 7.2 Encryption Location Decision

Encryption lives in **`mpx-wasm-deploy.py`**, not in the gateway. Rationale:

- The deploy script already has DB access via `docker exec` (same host as the Postgres container). It can fetch the robot's AES key directly without an extra HTTP hop.
- Adding a gateway endpoint would mean: deployer → HTTP POST to gateway → gateway queries DB → returns encrypted blob → deployer pushes to robot. This doesn't improve security and adds latency.
- `mpx-wasm-deploy.py` is the existing deployment tool. Adding encryption there keeps the deploy pipeline unchanged from the operator's perspective.

---

## 8. Migration Path

Encryption only applies to **marketplace deployment**.`mpx-cli upload` continues to push plain `.wasm` directly — those paths are independent.

### Phase 1: Update robot firmware

- Modify `wasm.run()` to check for `MPXE` magic and handle decryption.
- Plain `.wasm` loads unchanged (development mode always works).

### Phase 2: Enable encryption in marketplace deployer

- `mpx-wasm-deploy.py push` gains the encryption step.
- Existing marketplace skills are re-deployed the next time a push is triggered.

### Phase 3: No deprecation

- Plain `.wasm` support is **permanent**, not transitional.
- The robot accepts both formats: `mpx-cli upload` (plain) and marketplace deploy (encrypted).

---

## 9. Security Analysis Summary

### 9.1 Protection Strength

```
Protection level (higher = better):

Without encryption:
  Flash dump → immediately runnable WASM → pirate
                        ╱
  Cross-robot copy ────┘


With Option B:
  Flash dump → encrypted blob → need robot key → need eFuse extraction → pirate

  Cross-robot copy → GCM auth tag failure → skill won't load
                                   ↑
                            (Different robot key,
                            authentication tag
                            doesn't match)


With Option B + secure boot:
  Same as above, PLUS:
  - Can't dump via modified firmware (won't boot unsigned fw)
  - Can't insert WASM decryptor shim (would invalidate chain of trust)

With Option B + secure boot + flash encryption:
  - Flash contents are hardware-encrypted on top of MPXE encryption
  - Even with the chip's eFuse readout, plaintext.flash is still ciphertext
  (Note: flash encryption and MPXE are redundant but additive — defense in depth)
```

### 9.2 Attack Tree (cost to break)

| Attack | Cost | Time |
|---|---|---|
| Buy a robot, dump LittleFS via UART, get plain WASM (no encryption) | $10 | 1 hour |
| Same, with Option B | $10 → useless ciphertext | ∞ |
| Extract AES key from eFuse via decap + microprobing | $10k–$50k | 2–4 weeks |
| Modified firmware via unsigned OTA (no secure boot) | Software exploit | Hours–days |
| Modified firmware via OTA (with secure boot) | Requires signing key leak | N/A (key management) |
| JTAG RAM dump at runtime | $100–$500 (JTAG adapter) + physical access | Hours |
| Side-channel (power analysis) during AES | $5k–$20k (equipment) | Days–weeks |

For a mass-produced consumer robot, Option B + secure boot moves the break-even point from "anyone with a screwdriver and a $5 flash reader" to "dedicated hardware lab with a materials science budget."

---

## 10. Decisions (from review)

### 10.1 Key storage: dedicated eFuse block (eventually)

Development: plaintext in `kconfig` for now.  
Production target: dedicated eFuse block (e.g., `EFUSE_BLK_KEY1..4`) at manufacturing time. This keeps the key hardware-bound and unreadable from application code once set.

### 10.2 AAD format: versioned

```
wrap AAD:  "wasm-wrap:v1:MPX-DOG-01"
wasm AAD: "wasm-skill:v1:haris_dev~backflipping"
```

The `v1` domain prefix prevents downgrade attacks — an old-format encrypted blob from a previous version of the format won't accidentally validate.

See §10.5 for why AAD versioning is especially important.

### 10.3 Encryption location: `mpx-wasm-deploy.py` (decided above, confirmed)

### 10.4 AAD for skill_id: use SHA-256 hash

```
full_skill_id = "haris_dev~backflipping"
hashed = sha256(full_skill_id.encode("utf-8"))[:8]  # first 8 bytes
wasm_aad = "wasm-skill:v1:" + hashed.hex()
```

- Fixed-width (short hex string, predictable on both server and ESP32).
- Collision risk: 8 bytes → 2^64 space. Given that skill IDs are user-chosen strings that already collide rarely, trivially safe.

### 10.5 Buffer zeroing: why `memset` might be silently removed

The concern is this pattern:

```c
uint8_t* buf = malloc(size);
// decrypt WASM into buf...
wasm_load(buf, size);
memset(buf, 0, size);   // ← attempt to wipe sensitive data
free(buf);               // ← buffer freed immediately after
```

A modern C compiler looks at this and reasons: *"We write zeros to `buf`, then immediately `free()` it. Nobody reads those zeros before the free. The memset is dead code."* And the compiler **removes it**. The decrypted key/WASM bytes remain in the heap memory (now freed) for an attacker to read via a heap inspection bug.

This is not a compiler bug — it's explicitly allowed by the C standard for optimization.

**Fix on ESP32:** Use a function the compiler cannot optimize away:

```c
// Option A: explicit_bzero (available in ESP-IDF toolchain)
explicit_bzero(buf, size);

// Option B: volatile helper (portable, slightly worse codegen)
static void secure_zero(void* ptr, size_t len) {
    volatile uint8_t* p = (volatile uint8_t*)ptr;
    for (size_t i = 0; i < len; i++) p[i] = 0;
}
```

ESP-IDF's `mbedtls_platform_zeroize()` does exactly this — prefer that since you're already using mbedTLS for AES-GCM.

---

## 11. References

- `crypto.py` — Existing AES-256-GCM encrypt/decrypt primitives (same key size, same library)
- `mpx-wasm-deploy.py` — Current deploy pipeline (to be modified)
- `Comm.md` — WebSocket frame format (same AAD pattern: robot UUID)
- `marketplace-client-api.md` — API for publish/deploy flow
- ESP-IDF `esp_efuse` API — eFuse read/write for key storage
- ESP-IDF `mbedtls` — Hardware-accelerated AES-GCM on ESP32
