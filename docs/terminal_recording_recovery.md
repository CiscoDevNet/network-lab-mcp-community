# Terminal Recording: administrator recovery guide

For the person running Network Lab MCP. The AI client resolves most situations itself with `status` and `stop`; this
guide covers what only an administrator can decide. There is **no recovery tool and no CLI command** for Recording;
everything below uses ordinary shell tools. Normative behaviour: [terminal_recording_design.md](terminal_recording_design.md).
Tool contract: [mcp_tools.md](mcp_tools.md).

## 0. Ground rules

* Recording is never why the terminal itself is unusable. `terminal_open/send/read/list/close`, session re-creation and
  `monitor terminal` keep working in every situation below. Only Recording control and **deletion of the source log**
  are restricted.
* **The source terminal log is the evidence. Never delete, truncate, edit or move it** (`logs/terminal/<device>/<ts>.log`)
  until the recording is finished or you have extracted what you need (section 0.4).
* **Never delete the `.lock` file and never delete a state file as a shortcut.** Lock files are intentionally
  permanent; a state file is only ever *archived* (renamed, after a backup) and only after the checks in the relevant
  section. A held lock disappears by itself when its process exits (it is an OS `flock`).
* `RECOVERY_REQUIRED`, `FINALIZATION_PENDING`, `RECORDING_BUSY` and `STATE_CORRUPTED` are **error codes**, not states.
  The persisted `state` is one of `RECORDING, FINALIZING, COMPLETED, PARTIAL, FAILED`.
  `RECOVERY_REQUIRED` is persisted as `state=FAILED, retryable=false, error_code=RECOVERY_REQUIRED`.
  `FINALIZATION_PENDING` is just a refusal of `start` while `state=FINALIZING` and nobody holds the lock; the AI cures
  it with `stop`. They are different: the first needs you, the second does not.

### 0.1 Where things are (Source Checkout layout)

For a package install or `NETWORK_LAB_HOME`, replace `<checkout>/logs/` with `<data root>/state/` (so
`<data root>/state/recording/<H>.json` and `<data root>/state/terminal/<device>/...`); the relative `logs/...` commands
below then run from `<data root>` with `state/` in place of `logs/`. Find the data root with `network-lab doctor`.

```
<checkout>/logs/recording/<H>.json     state of one device   (0600, directory 0700)
<checkout>/logs/recording/<H>.lock     its permanent lock file (0600)
<checkout>/logs/terminal/<device>/<YYYYMMDDTHHMMSS>[_N].log   source logs
<allowed root>/.../.network-lab-recording-<recording_id>-<attempt>.tmp   temp file next to the destination
```

`<H>` is the first 32 hex digits of the SHA-256 of the exact device id:

```bash
cd <checkout>
H=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:32])' R1)
python3 -m json.tool logs/recording/$H.json | less
```

Fields you will use: `state`, `retryable`, `error_code`, `error_reason`, `recording_id`, `source_log_path`,
`start_offset`, `stop_requested_offset`, `end_offset`, `destination_path`, `format`, `intended_final_state`,
`session_termination`, and `publish` (`phase` = planned | created | ready | linked | published, `dest`, `tmp_name`,
`tmp_dev`, `tmp_ino`, `saved_bytes`, `sha256`).

### 0.2 Checks to run before touching anything

```bash
pgrep -fl 'network-lab-mcp|run_cli'              # MCP servers / CLI processes that might act
lsof logs/recording/$H.lock                       # who holds the recording lock right now (empty = nobody)
python3 -m json.tool logs/recording/$H.json | grep -E '"(state|retryable|error_code|recording_id)"'
ls -l "$(python3 -c "import json,sys;print(json.load(open('logs/recording/$H.json'))['source_log_path'])")"
```

If an MCP/CLI process might be using the device, stop it (or make sure it is idle) before changing any file: another
process can start or finish a recording at any time.

### 0.3 Backing up the state (always first)

```bash
mkdir -p -m 700 ~/recording-recovery/$(date +%Y%m%dT%H%M%S) && B=$(ls -dt ~/recording-recovery/* | head -1)
cp -p logs/recording/$H.json logs/recording/$H.lock "$B"/        # state + lock metadata
ls -l logs/terminal/<device>/ > "$B"/log-listing.txt              # evidence of what logs exist
```

Keep the backup outside the checkout and the allowed recording roots. It may contain device names and paths.

### 0.4 Extracting a recorded span by hand (when the tool cannot)

With the integer `start_offset` and `end_offset` from the state (or `stop_requested_offset` when `end_offset` is
`null`), the bytes are `[start, end)` of the source log:

```bash
tail -c +$((START+1)) <log> | head -c $((END-START)) > /path/in/allowed/root/R1.raw   # exact raw bytes
shasum -a 256 /path/in/allowed/root/R1.raw
```

Write it to a new file, never over an existing one. The result is raw (not converted to text) and may contain secrets.

### 0.5 Archiving a state file (the only way a state ever leaves)

Only after the section's checks, with no MCP/CLI process acting on that device, after the backup of 0.3:

```bash
mv logs/recording/$H.json "logs/recording/$H.json.archived-<recording_id>-$(date +%Y%m%dT%H%M%S)"
```

Effects: `status` becomes `IDLE`, a new `start` is possible, **and the source log is no longer protected from
`delete logging`**. Write down why you did it (ticket/notes) together with the backup path. The lock file stays.

---

## 1. RECORDING_BUSY

1. **Meaning.** Another operation holds the device's recording lock (start, stop, save, close/re-creation evidence,
   log deletion). Nothing was changed; the refused call did not touch the recording.
2. **Check.** `lsof logs/recording/$H.lock`; `pgrep -fl network-lab-mcp`; `status` (works without the lock).
3. **AI auto-recovery.** Yes: the AI calls `status`, waits, repeats the same call.
4. **Stop again?** Yes, after the holder has finished.
5. **Admin needed?** Only if the same process holds the lock for minutes (a hung process).
6. **Source log.** Untouched.
7. **Backup.** Not needed unless you intend to act.
8. **Procedure.** Wait. If `lsof` shows a process that is clearly stuck, stop that process normally
   (`kill <pid>`, escalate only if it ignores it). The kernel releases the lock when it exits. Then retry from the AI.
9. **Do not.** Delete or recreate `<H>.lock`; delete the state file; start a second writer for the same device.
10. **Done when.** `lsof` shows no holder and `stop`/`status` return a normal result.

## 2. FINALIZATION_PENDING (and an interrupted FINALIZING)

1. **Meaning.** A `stop` was accepted (`stop_requested_offset` persisted) but the process died before the result was
   final. `state=FINALIZING`, lock free. `start` is refused with `FINALIZATION_PENDING` so the interrupted recording
   is never overwritten.
2. **Check.** `status`: `stop_requested_offset` set, `end_offset` null or set; `lsof` shows no holder.
3. **AI auto-recovery.** Yes, with `stop`.
4. **Stop again?** Yes. It is the recovery. The path cannot be changed here.
5. **Admin needed?** No.
6. **Source log.** Protected from deletion automatically while `FINALIZING`.
7. **Backup.** Optional.
8. **Procedure.** AI runs `terminal_read(device, recording={"action":"stop"})`.
   * `end_offset` was not yet fixed: the span ends at the persisted `stop_requested_offset`, result `PARTIAL`,
     `finalization_reason=stop_interrupted_before_end_offset`. Output appended after the stop request is deliberately
     **not** included, however long ago.
   * `end_offset` was fixed: offsets and the intended final state are kept; a storage-only interruption of a normal
     stop still ends `COMPLETED`.
   * The save is repeated or completed safely (section 11 explains leftovers).
9. **Do not.** Delete the state file to "unblock" `start`; run `start` repeatedly.
10. **Done when.** `status` is `COMPLETED` or `PARTIAL` (or a `FAILED` described below).

## 3. FAILED, retryable=true

1. **Meaning.** The span is fixed (`end_offset` set) but saving failed for a cause that can be fixed
   (`RECORDING_ROOTS_NOT_CONFIGURED, DESTINATION_*, WRITE_FAILED, SOURCE_READ_FAILED`).
2. **Check.** `error_code`, `error_reason`; disk space (`df -h <dest dir>`), permissions, `NETWORK_LAB_RECORDING_ROOTS`.
3. **AI auto-recovery.** Yes, once the cause is fixed: `stop` again.
4. **Stop again?** Yes. For the destination errors and `WRITE_FAILED` a different `path` may be given
   (`recording={"action":"stop","path":...}`); never for `SOURCE_READ_FAILED`. Offsets, times and format never change;
   output produced after the failure is not included.
5. **Admin needed?** Only for the underlying cause (space, permissions, roots), or to abandon (section 14).
6. **Source log.** Protected from deletion.
7. **Backup.** Before any manual change.
8. **Procedure.** Fix the cause (free space, make the directory writable, correct the roots, remove or rename the
   conflicting file *if it is yours*), then `stop`. If the destination file is not yours, leave it and give a new path.
9. **Do not.** Delete the state; overwrite a conflicting destination; delete the source log.
10. **Done when.** `status` is `COMPLETED`/`PARTIAL` and the file's size and `sha256` match the result.

## 4. FAILED, retryable=false (unrecoverable)

1. **Meaning.** The fixed span cannot be saved: `SOURCE_LOG_MISSING / _REPLACED / _TRUNCATED`, `SIZE_LIMIT_EXCEEDED`
   (and a stop refused before an end could be fixed). Not `RECOVERY_REQUIRED` (section 5).
2. **Check.** `error_code`; whether the source log still exists and its size vs the offsets (see sections 12-13).
3. **AI auto-recovery.** No. The AI may start a **new** recording with `acknowledge_failed=true`, which keeps a minimal
   audit (`previous_failure`) and discards the unsaved span. Do this only after you decided the span is not needed.
4. **Stop again?** It returns the same failure and changes nothing.
5. **Admin needed?** Only to rescue data (0.4) before the AI discards it.
6. **Source log.** Not protected once the failure is unrecoverable, but keep it until you extracted what you need.
7. **Backup.** Yes, before acknowledging.
8. **Procedure.** Rescue manually if possible (0.4; for `SIZE_LIMIT_EXCEEDED` extract the raw span yourself, it exceeds
   256 MiB), then let the AI start the next recording with `acknowledge_failed=true`.
9. **Do not.** Give `acknowledge_failed` for a *retryable* failure (it is refused anyway) or for `RECOVERY_REQUIRED`.
10. **Done when.** The new recording is `RECORDING` and `status` shows `previous_failure` is retained in the state.

## 5. RECOVERY_REQUIRED

1. **Meaning.** `state=FAILED, retryable=false, error_code=RECOVERY_REQUIRED`: whether the saved file was published
   could not be established (a file sits at the destination that this recording cannot prove it created, or the
   publication could not be re-examined). The system refuses to overwrite, delete, re-publish, re-save elsewhere or
   discard anything.
2. **Check.** In the state `publish`: `dest`, `tmp_name`, `tmp_dev`, `tmp_ino`, `saved_bytes`, `sha256`, `phase`.
   ```bash
   ls -li "<publish.dest>" "<dir>/<publish.tmp_name>"   # inode numbers, link counts
   shasum -a 256 "<publish.dest>"                        # compare with publish.sha256, size with saved_bytes
   ```
3. **AI auto-recovery.** No. `stop` explains the situation and changes nothing; `start` and `acknowledge_failed` are
   refused. The AI must report it to you.
4. **Stop again?** Pointless; it never republishes.
5. **Admin needed?** Yes.
6. **Source log.** Protected from deletion (do not remove it).
7. **Backup.** Yes (0.3), plus a copy of the destination file and the temp file if present.
8. **Procedure.**
   * Destination inode equals `tmp_ino`, size equals `saved_bytes`, hash equals `sha256`: the file *is* the
     recording's output. Keep it; (optionally remove the leftover temp name only if it is the same inode) and archive
     the state (0.5) noting "result verified".
   * Anything else: the destination belongs to someone else (even if identical in content). Leave it exactly as it
     is. Produce your own copy with 0.4 under a new name, verify its hash, keep the temp file, then archive the state.
   * Cannot decide: stop here, keep everything as is, and escalate. Leaving the state in place is safe.
9. **Do not.** Overwrite or delete the destination; delete a temp file whose inode you did not verify; delete the
   state without the backup; "fix" `retryable` by editing JSON.
10. **Done when.** You hold a verified file whose hash you recorded, the state is archived with a note, and `status` is
    `IDLE`.

## 6. STATE_CORRUPTED

1. **Meaning.** The state file exists but is not trustworthy (not valid JSON, wrong device, unknown state,
   `FINALIZING` without `stop_requested_offset`, source log not a managed log, ...). It is never treated as `IDLE` and
   never overwritten. Recording control for that device is refused; **log deletion for that device is refused too**
   (the source log cannot be proven unneeded).
2. **Check.** `python3 -m json.tool logs/recording/$H.json`; compare with 0.1; was the disk full, was it edited?
3. **AI auto-recovery.** No.
4. **Stop again?** It returns `STATE_CORRUPTED` again.
5. **Admin needed?** Yes.
6. **Source log.** Keep every log under `logs/terminal/<device>/`; they are what you recover from.
7. **Backup.** Yes (0.3) before touching it, including the broken bytes.
8. **Procedure.** If you can restore a previous good copy of the file, do so (backup first, same owner/mode `0600`).
   If the offsets are known from somewhere trustworthy, extract by hand (0.4). Otherwise the span boundaries are
   lost: do not guess them. Archive the broken file (0.5) only after preserving the logs and the backup.
9. **Do not.** Hand-edit offsets to "make it load"; delete the state, the logs or the lock file.
10. **Done when.** `status` returns a valid result or `IDLE`, and any needed data was extracted and hash-recorded.

## 7. Destination conflict (file exists / appeared)

1. **Meaning.** `DESTINATION_EXISTS`: something is at the target (also when it appeared after `start`). Never
   overwritten. Retryable.
2. **Check.** `ls -li <dest>`; whose is it?
3. **AI auto-recovery.** Yes with a new `path` (stop retry).
4. **Stop again?** Yes, with a new `path` (same span).
5. **Admin needed?** No, unless you want to free the name.
6. **Source log.** Protected.
7. **Backup.** Only if you move the other file.
8. **Procedure.** Let the AI pick a new name, or rename/move the conflicting file yourself *if it is yours*.
9. **Do not.** Delete the conflicting file to make room; edit the state.
10. **Done when.** `COMPLETED`/`PARTIAL`, and the other file is unchanged.

## 8. Destination directory not writable / missing / unsafe

1. **Meaning.** `WRITE_FAILED` (permissions, disk full), `DESTINATION_PARENT_MISSING`, `DESTINATION_UNSAFE`
   (a symlink or a changed directory in the path), `DESTINATION_NOT_ALLOWED` (outside the roots). All retryable.
2. **Check.** `ls -ld <dir>`, `df -h <dir>`, `ls -l` along the path for symlinks.
3. **AI auto-recovery.** Yes with a new `path`, or after you fix the directory.
4. **Stop again?** Yes.
5. **Admin needed?** For the filesystem cause.
6-7. **Source log / backup.** Protected / not needed.
8. **Procedure.** Fix permissions/space, recreate the directory, or choose a path below an allowed root without symlinks.
9. **Do not.** Allow a root that overlaps the checkout, `lab/` or `logs/` (it is refused anyway); use a cloud-sync or
   network folder.
10. **Done when.** The retry completes and the file has mode `0600`.

## 9. Allowed roots changed (`NETWORK_LAB_RECORDING_ROOTS`)

1. **Meaning.** Roots are the explicit variable if set, otherwise the MCP process's startup working directory (see the
   design doc, 9a). A process whose roots do not contain the recording's destination (for example it was started in
   another workspace, the original workspace is gone, or the variable became empty/invalid) refuses `stop` with
   `DESTINATION_NOT_ALLOWED` / `RECORDING_ROOTS_NOT_CONFIGURED` **without changing the recording**: no stop request,
   no boundary, state stays `RECORDING` (or its earlier state). It never writes outside its roots and never deletes
   published files.
2. **Check.** `terminal_read(recording={"action":"status"})`: `path` is the recording's destination; `allowed_roots`,
   `root_source`, `root_status`, `root_reason` describe this process. Also the client registration's `env`.
3. **AI auto-recovery.** Not by itself (the environment is fixed per process).
4. **Stop again?** Yes, after the environment is right.
5. **Admin needed?** Yes, one of: (a) start the AI client again from the original workspace (`cd /path/to/original-workspace`
   then start the client) and run `status` then `stop`; or (b) set `NETWORK_LAB_RECORDING_ROOTS=/path/to/original-workspace`
   (a safe, existing directory that contains the original destination and does not overlap the checkout) in the client's
   MCP server entry, restart, then `status` and `stop`. Neither works unconditionally: if the original directory was
   deleted, a different directory now sits at the same path (the startup-directory root is `invalidated`), or the
   destination is inside a protected area, the stop stays refused or fails with a retryable/unrecoverable state; then
   follow sections 1-3 and 10-15 of this guide. Never delete the state or lock file to get around it, and never remove
   log-deletion protection.
6-7. **Source log / backup.** Protected / not needed.
8. **Procedure.** Correct the entry (absolute, existing directories, not overlapping the checkout), restart the client,
   `stop` again.
9. **Do not.** Point a root at your home directory or at `/` (rejected, because it contains the checkout).
10. **Done when.** The retry saves into the new root.

## 10. Held lock, processes, and cross-process safety

See section 1. In addition: two MCP processes may serve the same device; the per-device `flock` serialises them.
`status` never waits. `terminal_close` and re-creation wait at most 500 ms for the lock and then proceed without
writing evidence; the later `stop` then relies on identity checks and may answer `BOUNDARY_UNVERIFIED` (section 15).

## 11. Leftover temporary files

1. **Meaning.** `.network-lab-recording-<recording_id>-<attempt>.tmp` next to the destination: a crash happened between
   creating the temp file and finishing. Recovery removes the ones it can prove it created (inode recorded in the state)
   and only *reports* possible foreign ones (warning `TEMP_FILE_UNVERIFIED`).
2. **Check.** `ls -la <dest dir>/.network-lab-recording-*`; match `<recording_id>` to the state/backup; compare
   `ls -i` with `publish.tmp_ino`.
3. **AI auto-recovery.** Yes for proven ones (during `stop`). Unproven ones stay.
4. **Stop again?** Yes.
5. **Admin needed?** Only for unproven leftovers.
6-7. **Source log / backup.** Protected / not needed.
8. **Procedure.** Remove a leftover **only if** its `recording_id` belongs to a recording that is `COMPLETED`/`PARTIAL`
   (or archived by you) **and** it is either the same inode as the published destination (just an extra name) or you
   confirmed it is an abandoned partial of that recording. Remove by exact name, never by wildcard.
9. **Do not.** `rm .network-lab-recording-*`; remove a temp of a recording that is still `FINALIZING` or `FAILED`.
10. **Done when.** Only your intended files remain and `status` is unchanged.

## 12. Source log lost (`SOURCE_LOG_MISSING`) / replaced (`SOURCE_LOG_REPLACED`)

1. **Meaning.** The log at `source_log_path` no longer exists, or its device/inode no longer match the one recorded
   when the session was created (replaced by another file or a symlink). Not retryable.
2. **Check.** `ls -li <source_log_path>`; compare with `state.source_log_identity` ([dev, ino]); look for a backup or
   a moved file in `logs/terminal/<device>/`.
3. **AI auto-recovery.** No (cannot know the data). It may start a new recording with `acknowledge_failed=true`.
4. **Stop again?** Same failure.
5. **Admin needed?** To rescue from a backup/moved file only.
6. **Source log.** If you find the original, restore it to the exact path with its original contents and ask for
   nothing else; do not edit it. (The recorded inode identity cannot match a copy, so the tool will still refuse:
   extract with 0.4 instead.)
7. **Backup.** Yes.
8. **Procedure.** Extract the span by hand from the original if it exists (0.4), then acknowledge and start anew.
9. **Do not.** Recreate a log with guessed content; point the state at another file.
10. **Done when.** You have the file you need (hash recorded) and the AI's new recording is active.

## 13. Source log truncated (`SOURCE_LOG_TRUNCATED`)

1. **Meaning.** The log became shorter than the fixed span (or than `start_offset`). Something truncated or rotated it
   (the project never does). Not retryable.
2. **Check.** `wc -c <log>` against `start_offset`, `stop_requested_offset`, `end_offset`.
3-4. As section 12.
5. **Admin needed?** To find out who truncated it.
6. **Source log.** Keep what remains; the bytes before the new end may still be a valid prefix of the span.
7. **Backup.** Yes (copy the truncated log too).
8. **Procedure.** Rescue the available prefix with 0.4 limited to the real size; record that it is incomplete.
9. **Do not.** Shrink offsets in the state to fit.
10. **Done when.** The partial copy is stored with a note that it is incomplete.

## 14. Abandoning a retryable FAILED recording (administrator decision)

1. **Meaning.** You decided the unsaved span is not needed. The tool deliberately has no way to do this itself
   (`acknowledge_failed` is refused for retryable failures).
2. **Check.** Section 0.2; the recording is `FAILED`/`retryable=true`; nobody is retrying it; destination state known.
3. **AI auto-recovery.** Not allowed.
4. **Stop again?** You may first try once more.
5. **Admin needed?** Yes, and it is a deliberate data-loss decision.
6. **Source log.** Rescue the span first (0.4), then keep the log until you are sure.
7. **Backup.** Yes (0.3).
8. **Procedure.** Stop MCP/CLI activity for that device; check no `publish.phase` of `ready`/`linked`/`published`
   leaves an unexplained destination (if it does, follow section 5); back up; archive the state (0.5); note reason,
   recording id and backup path.
9. **Do not.** Delete the state file, the lock file, the log, or the half-saved destination/temp files.
10. **Done when.** `status` is `IDLE` and your notes record the decision.

## 15. BOUNDARY_UNVERIFIED (stays after fixing the environment)

1. **Meaning.** `stop` could not prove the original session is alive or gone (tmux server unreachable, a different
   server/socket, an unknown tmux answer, or the log kept growing after the session seemed gone). Nothing was changed;
   the state stays `RECORDING`.
2. **Check.** Same `TMUX_TMPDIR` / socket the MCP uses (`tmux -L network-lab-mcp ls`); is the tmux server process
   (`state.tmux_server_identity.pid`) running; is the log still growing (`ls -l` twice).
3. **AI auto-recovery.** Yes, by repeating `stop` once the situation is clear.
4. **Stop again?** Yes.
5. **Admin needed?** Only if it persists: usually a different `TMUX_TMPDIR`/user for the MCP process, or a wedged
   tmux server.
6. **Source log.** Protected while `RECORDING`.
7. **Backup.** Optional.
8. **Procedure.** Make the MCP process use the same tmux socket as before, or if the tmux server is truly gone,
   `stop` classifies it as `tmux_session_lost` (`PARTIAL`). If the session is alive but unreachable, fix tmux first.
   If you must give up on automatic confirmation, extract manually (0.4, `stop_requested_offset` is unknown while
   `RECORDING`; use the current log size you verified) and archive the state (0.5).
9. **Do not.** Close the live session just to make `stop` pass unless you intend to lose the live recording; delete state.
10. **Done when.** `stop` returns `COMPLETED`/`PARTIAL`.

## 16. Checklist before declaring recovery finished

* `status` for the device is `COMPLETED`, `PARTIAL`, `IDLE` (after a documented archive) or the intended `FAILED`.
* The saved file exists, mode `0600`, its size and SHA-256 match the result (or you recorded the hash of your manual copy).
* No stray `.network-lab-recording-*.tmp` of a finished recording remains.
* The source log was kept until after the checks, and the backup is stored safely outside the checkout.
* Nothing under the allowed roots or `logs/` was deleted other than items this guide told you to remove by exact name.
