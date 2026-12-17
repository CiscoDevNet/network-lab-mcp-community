# Terminal Recording: Design Specification

Status: normative design for the Terminal Recording feature (baseline HEAD `60d3a4c`).
Implementation: `src/network_lab_mcp/recording.py`, hooks in `terminal.py`, interface in `mcp_server.py`
(`terminal_read(recording=...)`). Tests: `tests/test_recording_*.py`. If context is lost, re-read this file; do not
guess. A required safety condition must not be relaxed without an explicit, reported reason.

> **Paths.** `logs/...`, `lab/` and "the checkout" in this specification are the Source Checkout layout. For a package
> install or `NETWORK_LAB_HOME` the protected areas are the data root, its `lab/` and its `state/` (state root,
> `<data root>/state/terminal` and `<data root>/state/recording`) and the program root when there is one
> (`recording._protected_dirs()` takes them from the execution context). Read `logs/...` as `<state root>/...`. See
> [installation.md](installation.md).

## 0. Goal and top-level separation

The AI marks an arbitrary span of terminal activity; Network Lab MCP saves that span of the **existing terminal log**
directly to a file, so the AI never re-types large output. The server does not interpret commands or completion.

* Existing terminal operations (open, send, read without `recording`, list, close, session re-creation) are
  **independent of Recording failures**. Recording failures never cause them to be refused.
* Terminal Recording **fails closed** when boundary, source log, destination, or result is uncertain. It applies only
  to Recording control operations and to deletion protection of the source log.

Not goals: terminal emulator, generic transaction manager, new auth framework, new MCP tool, new CLI syntax,
new pipe-pane, history database, resident process.

## 1. MCP interface

Exactly 7 tools remain. Only `terminal_read` gains an optional structured argument `recording`.
Without `recording` the behaviour and return value are unchanged. With `recording` it is a control operation: no
capture-pane result is returned, `lines` is ignored (type unchanged), and no recording content is returned.

```
terminal_read(device, recording={"action":"start","path":"/abs/R1.txt","format":"text"|"raw","acknowledge_failed":bool})
terminal_read(device, recording={"action":"status"})
terminal_read(device, recording={"action":"stop","path":"/abs/new.txt"})   # path only for a destination-fixable FAILED retry
```

Allowed fields: start = action, path (required), format (default `text`), acknowledge_failed; stop = action, path;
status = action. Unknown action/format/field, wrong types, missing path, disallowed combinations: MCP Tool Error before
any state/file change. Valid operations that are refused by state return a structured result (section 7).

* `start`: active-topology device, managed production session with identity, log mapping and confirmed
  authentication. Never creates a session. Discovery/tunnel/validation sessions are never recorded.
* `status`: read-only. Reads the atomically replaced state file. Takes no Recording lock and no Terminal I/O lock,
  verifies neither session liveness nor destination file, performs no recovery, and creates no session. It returns the
  last persisted state (it may say RECORDING after the session vanished; `session_termination` is a persisted record,
  not a liveness probe). No state file for an active-topology device: `IDLE`.
* `stop`: see sections 4 and 5. COMPLETED/PARTIAL stop is idempotent (same stored result, no rewrite).
* Active-topology rules: normal read and `start` keep the active-topology requirement. `status` and `stop` of a device
  outside the active topology are allowed only if all hold: device id passes the safe id check; the state file name is
  derived deterministically from the id; the file exists under the managed state dir, is a regular non-symlink file;
  its `device` equals the id exactly (no case folding); schema_version and structure are valid; its source log path is
  a legitimate managed log (`logs/terminal/<device>/<timestamp>[_n].log`). Otherwise `DEVICE_NOT_FOUND` (not IDLE).
  Corrupt: `STATE_CORRUPTED`. No directory scanning.
* `acknowledge_failed` is only valid for FAILED with `retryable=false` and `error_code != RECOVERY_REQUIRED`
  (including `false`: then start is refused with `ACKNOWLEDGEMENT_REQUIRED`). In every other state any
  `acknowledge_failed` field (even false) is refused with `ACKNOWLEDGEMENT_NOT_APPLICABLE`. A retryable FAILED can
  never be discarded this way. The previous failure and the acknowledgement are kept as a minimal audit
  (`previous_failure`).

## 2. Data source: existing terminal log

Source of truth for content is the existing per-session log written by the single `pipe-pane`
(`cat >> logs/terminal/<device>/<ts>.log`). Recording never attaches, replaces, toggles or detaches pipe-pane
(a second `pipe-pane` replaces the first; `pipe-pane -o` on a piped pane toggles it off: observed on tmux 3.8).

Byte span `[start_offset, end_offset)`; start inclusive, end exclusive.

Prerequisites verified in the baseline code: **A** every session creates a new log with `O_CREAT|O_EXCL`
(`_unique_log_path`), so a re-created session never appends to the old log; **B** `terminal_close` and re-creation only
`kill-session`; logs are never deleted by them (only the explicit `delete logging` CLI path deletes logs, and it
refuses while a session exists). Therefore close/re-creation are never refused for Recording reasons.

Session/log mapping is stored in tmux window options on the managed pane at creation (`_create_logged_session`):
`@nlm_session_id` (random per creation unit), `@nlm_log_path`, `@nlm_log_dev`, `@nlm_log_ino`. Authentication success is
`@nlm_auth` = session id of the creation unit, set only when the open's authentication stage finished without error, the
pane is alive and the last non-blank line is not an authentication/host-key prompt; `start` re-checks the live prompt.
No secrets are stored. Sessions created by an older version lack these options: `start` is refused
(`LEGACY_SESSION_UNSUPPORTED`), nothing else changes, pipe-pane is never re-attached. Manual logins that the managed
open flow did not confirm are refused (`AUTHENTICATION_NOT_CONFIRMED`); this is a documented constraint. A new
creation unit gets a new id and never inherits earlier auth.

Server identity: `pid`, `socket_path`, `start_time` from tmux format variables, recorded at start. Session name or pane
id alone is never an identity.

## 3. State (single source of truth)

Per-device sidecar JSON in `logs/recording/` (dir 0700, files 0600, git-ignored, inside the protected area):
`<sha256(device)[:32]>.json` and `.lock`. Atomic update: temp file, fsync, rename, directory fsync. Never overwritten if
unreadable; unreadable is `STATE_CORRUPTED`, never IDLE. The state file is never the lock: locks live in the stable
`.lock` file.

Fields: schema_version, device, recording_id, session_name, session_identity, pane_identity, tmux_server_identity,
source_log_path, source_log_identity (dev, ino), start_offset, stop_requested_offset, end_offset, destination_path,
format, state, retryable, started_at, stop_requested_at, ended_at, synchronization_status {start, stop}, source_bytes,
saved_bytes, sha256, warnings, error_code, error_reason, finalization_reason, intended_final_state,
session_termination {reason, session_identity, tmux_server_identity, intent_at, confirmed, confirmed_at}, publish
(internal), previous_failure (audit). Unset values are `null` and are distinct from a confirmed 0.

States: IDLE, RECORDING, FINALIZING, COMPLETED, PARTIAL, FAILED(retryable). FINALIZATION_PENDING, RECOVERY_REQUIRED,
STATE_CORRUPTED are error codes. COMPLETED means the byte span was saved, not that device commands succeeded or output
is complete. Synchronization status is independent of state.

Transitions:
* IDLE: start -> RECORDING; stop -> RECORDING_NOT_STARTED.
* RECORDING: start -> RECORDING_ALREADY_ACTIVE; stop -> FINALIZING (or BOUNDARY_UNVERIFIED, state kept).
* FINALIZING: lock busy -> RECORDING_BUSY for start/stop; lock free: start -> FINALIZATION_PENDING (use stop);
  stop -> recover. Result COMPLETED / PARTIAL / FAILED. Unknown publish result -> FAILED, retryable=false,
  RECOVERY_REQUIRED.
* COMPLETED/PARTIAL: start allowed; stop/status return the stored result.
* FAILED retryable: start -> UNRESOLVED_RECORDING; stop retries the fixed span.
* FAILED non-retryable: start needs `acknowledge_failed=true`; RECOVERY_REQUIRED never (admin only, no auto republish).
* A failed start validation never destroys the previous result. New start creates a new recording_id.
* Empty span (start==end) is valid: 0-byte file, COMPLETED/PARTIAL, `EMPTY_RECORDING`. Text conversion yielding 0
  bytes from a non-empty raw span: `TEXT_EMPTY_OUTPUT`, not EMPTY_RECORDING.

## 4. Offsets, synchronization, stop acceptance

pipe-pane writes are asynchronous. Size stabilisation (monotonic clock, injectable): poll 50 ms, stable window 300 ms,
max 3000 ms. `stable` = size unchanged for the window; `timeout` = not stable within the max; `unverified` = stability
could not be observed (I/O error). `stable` never guarantees output completeness. No sentinel or command is ever sent.

* Start: wait for stability. stable -> offset = size. timeout -> allowed, offset = current size of the identity-checked
  log, `LOG_BOUNDARY_NOT_STABLE` (start). unverified -> refused. Log identity unverifiable -> refused regardless.
  Start failure never changes sessions/logging nor leaves an unfinished recording.
* Stop acceptance (RECORDING), under the Recording lock:
  1. identity of the source log verified; 2. session existence classified (section 6);
  3. A -> intended COMPLETED/explicit_stop; B,C,G -> intended PARTIAL with reason; D,E,F -> `BOUNDARY_UNVERIFIED`
     (nothing persisted, RECORDING kept); 4. current size of the safely opened log = `stop_requested_offset`
     (>= start_offset), `stop_requested_at`; 5. one atomic persist of state=FINALIZING + stop_requested_offset/at +
     intended_final_state + finalization_reason + end_offset=null; 6. only then wait for stability.
  Crash before step 5: still RECORDING (stop not accepted). Later session changes never alter the final state.
* After the wait: stable -> end_offset = size; timeout -> size, `LOG_BOUNDARY_NOT_STABLE` (stop); unverified -> a safely
  observable size, else stop_requested_offset if that range is readable, + `LOG_SYNCHRONIZATION_UNVERIFIED`.
  end_offset >= stop_requested_offset; a shrunken log is a truncation failure, never silently narrowed.
  end_offset, ended_at, sync status, intended state are persisted before any extraction. After that end_offset never
  changes and retries never recompute it.
* Recovery of FINALIZING without end_offset (8.6): end_offset = stop_requested_offset, ended_at = stop_requested_at,
  sync stop = unverified, intended PARTIAL, reason `stop_interrupted_before_end_offset`,
  `STOP_INTERRUPTED_BEFORE_END_OFFSET`. Output appended after acceptance is never included. Independent of session
  existence. Missing `stop_requested_offset` in FINALIZING is `STATE_CORRUPTED`.
* Recovery with end_offset (8.7): offsets, times, intended state and reason are kept; a storage-only interruption of a
  normal stop still ends COMPLETED.
* Known limits: late pipe output may land before the start offset or after the end offset; offsets may split UTF-8 or
  escape sequences (warned, never fetched from outside the span).

## 5. Locks and lifecycle independence

Locks: (1) per-device in-process Recording lock, (2) per-device `flock` on the `.lock` file, (3) the existing Terminal
I/O (session) lock, only when needed and only briefly (identity read). Order is strictly 1,2,3; never reversed;
nothing re-entrant. No lock is global. Terminal I/O lock is **not** held during: stability waits, reading, text
conversion, hashing, writing, fsync, publish.

* `start`/`stop`: non-blocking acquisition of 1 and 2; contention -> `RECORDING_BUSY`, state untouched.
* `terminal_close` / session re-creation: try the Recording lock for at most 500 ms (monotonic, covers both locks),
  *before* taking the session lock. Success: with the session lock held, if state is RECORDING and the current session
  matches, persist an *intent* (reason terminal_close | session_recreated, session id, server identity), run the
  existing close/re-creation, then persist *confirmed* only if the old session is verifiably gone. Failure to lock,
  corrupt state, unwritable state dir, failed evidence, RECOVERY_REQUIRED, FINALIZING, retryable FAILED, destination
  problems: the existing operation proceeds unchanged and no Recording error is surfaced. These paths never wait for
  stability, extract, save, accept stop or recover. Re-creation decision is double-checked after the lock is acquired
  (if the session became reusable, it is not re-created). Cross-process lifecycle races that the in-process session
  lock cannot cover remain; the Recording side then fails closed via identity/classification (never the lifecycle).
* Log deletion: acquires the Recording lock of each affected device (sorted order), 500 ms max, refuses on failure
  (`RECORDING_BUSY` in the message) and refuses if the state protects the log: RECORDING, FINALIZING, FAILED
  retryable, FAILED RECOVERY_REQUIRED, or a corrupt/unreadable state (device-wide). COMPLETED/PARTIAL logs follow the
  existing policy. Recording never deletes logs, state or saved files.
* Monitor remains read-only and never takes Recording locks. `status` never locks.

## 6. Session existence classification

A: recorded server reachable and identical, session name present with the same creation-unit id, pane alive.
B: termination confirmed: reachable and session absent; recorded server pid verifiably not running; pane dead
(remain-on-exit). C: same name now a different creation unit on the identical server. D: cannot connect (while the
recorded pid still exists). E: socket/server identity mismatch (and the recorded pid is not shown dead). F: unknown.
G: confirmed termination evidence with matching identity (usable even if tmux is unreachable and the source log is
verified). B,C,G count as ended; D,E,F never do. tmux failures are not "session not found". An intent alone is never
evidence. After B/C/G, if the log keeps growing past the maximum wait, result is `BOUNDARY_UNVERIFIED`; a log that
stabilises within the wait is residual flush. Reasons: G -> terminal_close | session_recreated; dead pane ->
session_ended; absent/server gone -> tmux_session_lost; C -> session_identity_mismatch. PID reuse can only make the
result `unverified` (safe side), never a false termination, except when an unrelated process cannot be told apart; the
server start_time is compared when reachable.

## 7. Result and errors

Return keys: device, session_name, recording_id, state, path, format, started_at, stop_requested_at, ended_at,
start_offset, stop_requested_offset, end_offset, source_bytes, saved_bytes, sha256, synchronization_status, retryable,
warnings, error_code, error_reason, finalization_reason, session_termination. Times: ISO-8601 UTC `YYYY-MM-DDTHH:MM:SSZ`.
`retryable` is non-null only for FAILED. No content, internal temp/source paths, or secrets.

Codes: RECORDING_NOT_STARTED, RECORDING_ALREADY_ACTIVE, RECORDING_BUSY (control and log deletion only),
FINALIZATION_PENDING (stop recovers; no admin needed), UNRESOLVED_RECORDING, ACKNOWLEDGEMENT_REQUIRED,
ACKNOWLEDGEMENT_NOT_APPLICABLE, PATH_CHANGE_NOT_ALLOWED, DEVICE_NOT_FOUND, RECORDING_ROOTS_NOT_CONFIGURED,
DESTINATION_EXISTS, DESTINATION_PARENT_MISSING, DESTINATION_NOT_ALLOWED, DESTINATION_UNSAFE, WRITE_FAILED,
SOURCE_READ_FAILED, SOURCE_LOG_MISSING / _REPLACED / _TRUNCATED (non-retryable), SIZE_LIMIT_EXCEEDED (non-retryable),
STATE_CORRUPTED, STATE_WRITE_FAILED, SESSION_IDENTITY_MISMATCH, AUTHENTICATION_NOT_CONFIRMED,
LEGACY_SESSION_UNSUPPORTED, SESSION_NOT_AVAILABLE, BOUNDARY_UNVERIFIED, RECOVERY_REQUIRED.
`retryable=true` = the same fixed span can be saved again. Destination path may change on retry only for
ROOTS_NOT_CONFIGURED, DESTINATION_EXISTS, DESTINATION_PARENT_MISSING, DESTINATION_NOT_ALLOWED, DESTINATION_UNSAFE,
WRITE_FAILED (and only if the earlier publish outcome is known); never for normal stop, FINALIZING recovery, format
change, or SOURCE_* errors. Refusals (busy, already active, pending, boundary unverified, unresolved) never alter the
existing recording. Warnings are `{code, ...counts}` and are recomputed (not accumulated) on retry: LOG_BOUNDARY_NOT_STABLE
(boundary start|stop), LOG_SYNCHRONIZATION_UNVERIFIED, EMPTY_RECORDING, TEXT_EMPTY_OUTPUT, TEXT_DECODE_REPLACEMENT,
TEXT_NEWLINE_NORMALIZED, TEXT_BACKSPACE_REMOVED, TEXT_CONTROL_SEQUENCE_REMOVED, TEXT_INCOMPLETE_SEQUENCE,
SESSION_ENDED_BEFORE_STOP, STOP_INTERRUPTED_BEFORE_END_OFFSET.

## 8. Formats

**raw**: exact bytes of the span; SHA-256 of the saved file.
**text** (default), streaming, chunk-size independent: UTF-8 decode with replacement (U+FFFD for each real decode error
counted via a decode error handler; genuine U+FFFD in the input is not counted); remove CSI (ESC [ params 0x30-0x3F
intermediates 0x20-0x2F final 0x40-0x7E), OSC / DCS / PM / APC / SOS strings (BEL or ESC \ terminator) and two/three
byte ESC sequences; remove BS (counted), DEL and other C0 except TAB and LF; keep indentation, blank lines, trailing
spaces; no trailing newline added; output UTF-8.
Limits: CSI body <= 256 chars, string sequences <= 4096 chars. On an invalid byte, overflow or end of span inside a
sequence, only the introducer is dropped, the already buffered body is re-processed as ordinary text and
`TEXT_INCOMPLETE_SEQUENCE` is counted; text is never swallowed without bound.
Newlines (decided on the original input): a run of CRs directly followed by LF = one LF; a CR run not followed by LF:
each CR = LF, except one CR immediately after an LF (LFCR) is absorbed; plain CRLF is not counted; others counted in
`TEXT_NEWLINE_NORMALIZED`. Required examples: `A\r\nB`->`A\nB`; `A\r\r\nB`->`A\nB`; `A\n\rB`->`A\nB`; `A\rB`->`A\nB`;
`A\r\n\r\nB`->`A\n\nB`; `A\n\nB`->same; `A\n\r\nB`->`A\n\nB`; `A\n\r\n\rB`->`A\n\nB`; `A\n\r\n\r`->`A\n\n`;
`A\r\rB`->`A\n\nB`; `A`->`A`. Text is not a screen reproduction, does not mask secrets, and is not equivalent to raw.
Size limit 256 MiB (268435456 bytes) applies to the raw span and the produced file; exceeding it is
`SIZE_LIMIT_EXCEEDED` (never truncates). Content is streamed in chunks.

## 9. Destination safety

`NETWORK_LAB_RECORDING_ROOTS` (os.pathsep separated absolute paths) lists allowed roots. Set-but-empty/invalid -> every
start/save refused (`RECORDING_ROOTS_NOT_CONFIGURED`), including any invalid entry (no partial enablement); unset ->
the startup working directory (section 9a, which supersedes the earlier "unset -> refused"). Roots must be
absolute, normalised, existing directories and must neither lie inside nor contain (ancestors included) the protected
area: repository checkout, lab root, `logs/terminal`, `logs/recording` (compared by realpath plus st_dev/st_ino, not
string prefix). MCP server start never fails because of it. The environment is read per operation (it changes with a
new MCP process).
### 9a. Zero-configuration roots (supersedes "unset -> refused")

Approved change: the rule above, "unset -> every start/save refused", no longer holds. Order of decision
(`recording_roots.py`): (1) `NETWORK_LAB_RECORDING_ROOTS` set (even empty) -> only it, validated as above; empty ->
`empty_explicit_setting`, invalid -> `invalid_explicit_setting`/`protected_path`/`protected_ancestor`, never a
fallback; (2) unset -> the working directory the process inherited at start; (3) none usable -> Recording refused
(`RECORDING_ROOTS_NOT_CONFIGURED`), terminal unaffected.

Startup directory. The registered entry point is the `network-lab-mcp` console script of the installation (editable or package); there is
no launcher script and nothing changes directory before Python starts (`lab.find_lab_root()` and `terminal._REPO_ROOT`
are derived from `__file__`, not from the cwd). So `os.getcwd()` is read once, when `recording_roots` is first imported
(imported by `mcp_server` at process start), resolved to its physical path, and kept with `st_dev`/`st_ino`. No
launcher `cd` had to be removed, no internal argument or environment variable exists, `PWD` and `HOME` are never
trusted as locations. A directly started server behaves identically. A launcher that did `cd` before starting Python
would hide the client's directory; use the explicit variable then.

Safety of the default root (checked on every use; the OS account home is from `pwd.getpwuid(getuid())`, a valid `HOME`
is refused too, an unknown OS home fails closed): not `/`; not a home directory itself (compared by identity and
case-folded realpath); not itself a shared temp directory (`/tmp`, `/var/tmp`, `tempfile.gettempdir()`) or broad shared
area (`/Users`, `/home`, `/Volumes`, `/mnt`, `/opt`, `/srv`, `/private`, `/var`, ...); not inside a system area (`/bin`,
`/sbin`, `/usr`, `/etc`, `/System`, `/Library`, `/Applications`, `/dev`, `/proc`, `/sys`, ...); not the protected area or
inside it. A directory merely *containing* a protected area is allowed (explicit roots keep the stricter rule, both
directions). Status of the root: `valid`; `invalid` (rule violated or bad setting); `unavailable` (cwd unknown / home
unknown); `invalidated` (startup directory deleted or replaced after start: `directory_missing`/`directory_replaced`).
The root is never re-derived from the current directory, and never re-enabled by recreating the path.
The startup snapshot keeps the directory open (read-only, close-on-exec, so a program the process starts never gets it)
and takes its `(st_dev, st_ino)` from that descriptor; the current path is compared with the descriptor, not with remembered
numbers alone. Numbers alone are not an identity over time: on a local file system the inode number of a deleted
directory that nothing refers to any more can be given to the next directory created (measured on ext4: every time),
so a different directory at the same path would look like the original. While the descriptor is held, the original
cannot be freed and its number cannot be reused. The descriptor is closed when the snapshot is discarded and at process
exit. It does not make the later write atomic with the check: a path swapped between the check and the write by a
program that does not cooperate is not prevented by this.

Destination check against protected areas (all roots, in `_open_parent`, therefore at start, at the stop pre-check, at
every save/retry and at publication recovery): the opened parent directory descriptor is walked upward with `..`
descriptors and its `(st_dev, st_ino)` set is compared with every existing protected directory; independently the real
destination path is compared case-folded with every protected path whether or not it exists, in three directions
(inside it, equal to it, or a path that would occupy or block it as one of its ancestors), and the parent is compared by
identity with the ancestors of each protected path. Anything uncertain is refused. A protected path created later is
covered because the check runs on every operation; protected paths are fixed at `repo/logs/...`, `repo/lab` and the
checkout itself, so none lies outside the checkout (investigated; nothing to add), and the generic check is exercised
with isolated reserved paths in the tests. Limits: identity checks cannot stop an attacker with write access to the
allowed root from racing renames between check and use beyond what the existing descriptor-based walk and the
no-replace link publish already guarantee, and case-folding is conservative (it may refuse a distinct sibling that
differs only in case).

MCP Roots (investigated, not adopted). The installed SDK lets a server call `ServerSession.list_roots()` when a client
advertises the capability, and clients may emit `roots/list_changed`. Roots are not used here: support differs by
client, they would make the allowed location dynamic, and the approved boundary is the local user's launch. A possible
future extension only.

Stop from another workspace. State is per device and shared; the stop path first checks that this process may write the
destination (`_destination_policy_refusal`) and, if not, refuses with `DESTINATION_NOT_ALLOWED` or
`RECORDING_ROOTS_NOT_CONFIGURED` before taking any persistent step: no stop request, no boundary, no `FAILED`. The
original workspace, or a valid explicit root containing the original destination, completes it. `status` only reads
(`stat`) the roots; it still never re-validates the recording destination.

Destination: absolute, normalised, lexically below a root, parent must exist (never created), no symlink components
(walk from the root with `O_DIRECTORY|O_NOFOLLOW` dir fds), existing path refused (never overwritten), non-regular
targets refused, re-validated at save time and on retry. Files 0600. Writes go to a temp file in the same directory
(`.network-lab-recording-<recording_id>-<attempt_id>.tmp`, `O_EXCL|O_NOFOLLOW`), published by `os.link`
(no replace) using dir fds; unsafe platforms (no dir_fd/link) fail safely, no fallback.
Publish protocol with persisted metadata: persist planned name + parent identity -> create temp, persist its dev/ino ->
write, fsync, persist saved_bytes/sha256/`ready` -> re-validate -> link -> fsync dir -> verify identity -> unlink own
temp -> fsync dir -> persist final state. Recovery: not ready: our temp (identity-matching) may be removed, foreign
temps are left and reported; ready and destination absent: republish from our temp or re-save; destination present and
its dev/ino equals the recorded temp inode with matching size/hash: ours, finalize; destination present otherwise (even
identical content): `FAILED retryable=false RECOVERY_REQUIRED`, never overwritten, deleted or re-saved elsewhere.
Durability: fsync (macOS does not use F_FULLFSYNC); no power-loss guarantee; local filesystems recommended (iCloud,
Dropbox, OneDrive, SMB, exFAT unsupported). A hostile same-user process is out of scope. The MCP server writes on its
own filesystem; the AI client may not see it if they differ. Recordings can contain secrets; raw/text are never masked.

## 10. Failure matrix highlights

Connection drop: PARTIAL via stop (reason session_ended). Intentional exit: PARTIAL. close: evidence then stop gives
PARTIAL(terminal_close). MCP restart: state from file. tmux server death: pid not running -> B -> PARTIAL
(tmux_session_lost). Log deleted/replaced/truncated: SOURCE_LOG_* non-retryable. Disk full: WRITE_FAILED retryable.
Corrupt state: STATE_CORRUPTED; no overwrite; log deletion for that device refused; terminal operations unaffected.
Administrator recovery: see [terminal_recording_recovery.md](terminal_recording_recovery.md) (the summary here: stop all MCP/CLI processes, back up `logs/recording/<hash>.json` (and note
`.lock`), check recording_id, spans, source log and temp/published files, record the decision, then move the state file
aside (never delete the lock file or the source log, never delete a state file as a shortcut). Stray
`.network-lab-recording-*.tmp` files are removed by hand only after checking the recording_id against the state.)

## 11. Acceptance and verification

Mandatory acceptance items are the 39 conditions of the task statement (interface, no regression, state/retry,
close-after-status/stop, parallel devices, cross-process locks, non-blocking I/O, destination restrictions, no overwrite,
data preservation, raw byte equality, text rules, large output, continuous output, sync independence, error codes,
Stop-acceptance recovery, close/re-creation availability, session-gone vs tmux-unreachable distinction,
intent vs confirmed, FINALIZATION_PENDING vs RECOVERY_REQUIRED). The test files and the final report map each item to
PASS/FAIL; unverified items are never reported as PASS.

## 12. Implementation notes (deviations and additions)

* Additional error codes beyond section 7's list: `SESSION_NOT_AVAILABLE` (no managed live session for start),
  `ACKNOWLEDGEMENT_NOT_APPLICABLE`, `PATH_CHANGE_NOT_ALLOWED`; `STATE_WRITE_FAILED` is also returned when the lock/state
  directory is unusable. Additional warning `TEMP_FILE_UNVERIFIED` (a possibly foreign temp file from an interrupted
  attempt was left untouched).
* Authentication marker: `terminal_open` marks a *new* session only when authentication returned without error, the pane
  is alive and its last non-blank line is not a password/username/host-key/pager prompt; `start` re-checks the live
  prompt. A session whose login a human completed manually is therefore refused.
* Lifecycle hooks only act when a lock-free peek sees a RECORDING state (and, for re-creation, a dead pane); otherwise
  close/open take no Recording lock at all. `status`/`stop` of a device outside the active topology need a valid state.
* Fault-injection points (`recording._fault_point`) exist for tests only: `start_persisted`, `stop_accepted`,
  `end_offset_persisted`, `tmp_planned`, `tmp_created`, `chunk`, `ready`, `linked`, `final`, `failed`,
  `termination_intent`, `termination_confirmed`.
* The 500 ms lifecycle wait covers both the in-process lock and the flock; it does not change any existing terminal
  timeout. Cross-process lifecycle races that the in-process session lock cannot cover remain (Recording then fails
  closed through identity classification, never the lifecycle operation).
* **What is detected about the source log, and what is not.** Before and while extracting a recorded span, the source
  terminal log is checked by the identity of the file (device and inode; a missing file, a symbolic link, or a file that is not a
  regular file is refused) and by its size not being below the recorded offsets (`SOURCE_LOG_MISSING`,
  `SOURCE_LOG_REPLACED`, `SOURCE_LOG_TRUNCATED`). Content that was rewritten in place in the same file, or a log that
  was truncated and then grew back to or beyond the recorded offset before the check, is not detected. The `sha256`
  in a result describes the bytes that were saved to the destination, not the source log. Terminal Recording is not
  tamper detection or content-integrity verification.
* Verified on macOS (Darwin) with tmux 3.8 and Python 3.13 only; Linux is untested here.
