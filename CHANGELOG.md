# Changelog

## Unreleased

## 0.4.0 — 2026-12-18

### Added
- **Package installation alongside the Source Checkout.** Two installation modes (Source Checkout, Package Installed)
  with a single execution context resolved per process: `NETWORK_LAB_HOME`, then a verified editable checkout, then
  `~/.network-lab/`. Ambiguous or invalid input stops with an error; there is no fallback. See
  [docs/installation.md](docs/installation.md).
- `network-lab` console command (`--help`, `--version`, `doctor`) and `network-lab doctor`, a read-only diagnosis.
- Safe initialization: a package install creates its data root on first normal start only when it does not exist; a
  Source Checkout is initialized only by `./install.sh`. Help, version and doctor never create anything.
- `install.sh` for a Source Checkout (own `.venv`, no `sudo`, no overwriting of other installations' commands).
- Per-context tmux sockets and a session ownership tag; an installation refuses sessions owned by another. The Source
  Checkout keeps the socket name `network-lab-mcp`. Cross-installation exclusion of a physical device is not provided.
- Operations on one terminal session are now serialized across processes (CLI, MCP servers, checkouts sharing the
  classic socket) by a per-session file lock identified by tmux socket and session name, kept in a user-owned `0700`
  directory beside the tmux socket directory (never inside a data root). Waits are bounded and unsafe lock locations
  are refused. Processes started by an older version do not take these locks.
- The lock location is judged by one resolver shared with `network-lab doctor` (resolved base directory, ancestors not
  replaceable by others, operating-system links such as macOS `/tmp` accepted, lock file identity re-checked). Close and
  read act on the verified tmux session id, so a replaced session is left alone. A new data root is claimed with
  `mkdir` before the staging directory is renamed onto it, so nothing that exists is ever replaced.
- `terminal monitor` completion reads the sessions of the current environment with one tmux query instead of several per
  session (about 2.4 s to about 6 ms with 100 sessions in an isolated benchmark).
- Test runs are confined to an isolation root (`tests/isolation_guard.py`, `tests/isolated_run.py`).
- New access-info files are created `0600` (directories `0700`); a CLI commit tightens an existing access-info file.
- Packaged public defaults and a wheel/sdist that exclude `lab/`, `logs/`, tests and private data.

### Changed
- `show version` now shows **Installation** (`Source checkout` or `Installed package`) and no longer shows **Author**.
  **Git commit** and **Git branch** are shown, and git is queried, only for a Source checkout. Package metadata (author,
  license) is unchanged.
- Documentation: updating a pipx install from Git uses `pipx install --force git+<repository URL>` (`pipx upgrade` does not update Git installs and is reserved for a future package-index install); existing lab data is kept.
- Documentation and tests only: command links after pipx/Source Checkout lifecycle operations, tmux version notes, what Terminal
  Recording does and does not detect about its source log, and safe test execution. The Recording test helper now waits for the
  marker on its own output line (not for the echo of the typed command), and the fake-editor tests run the test interpreter.
- **Terminal Recording works without configuration.** When `NETWORK_LAB_RECORDING_ROOTS` is unset, the working
  directory the MCP server inherited at startup is the allowed save location, if it is safe (not a home directory,
  filesystem root, shared temp or system area, or inside the checkout). A set variable still wins entirely, and an empty
  or invalid one still disables Recording with no fallback. Protected Network Lab MCP areas stay unwritable, including
  ones not created yet, even when the default root is one of their ancestors. A `stop` this process may not write is now
  refused without changing the recording (it no longer becomes `FAILED`). Recording results gain `allowed_roots`,
  `root_source`, `root_status` and `root_reason`. No new tool, option, daemon, or environment variable.

### Added
- **Terminal Recording.** `terminal_read` gains an optional `recording` argument (`start` / `status` / `stop`, no new
  tool) that saves a byte span of the existing terminal log to a file below `NETWORK_LAB_RECORDING_ROOTS` as analysis
  text or raw bytes, with SHA-256, bounded log-size synchronization, persisted per-device state with cross-process
  locks, crash recovery, retry/`acknowledge_failed` handling, and safe no-overwrite publishing. Recording problems never
  refuse `terminal_open/send/read/list/close` or session re-creation; log deletion is blocked for logs an unfinished
  recording needs. New sessions record their log mapping and authentication marker (older sessions cannot be recorded).
  Design: `docs/terminal_recording_design.md`.
- **Enable password (privileged EXEC) for Cisco IOS / IOS XE.** New access-info device command `enable-password
  <password>` / `no enable-password` (YAML `enable_password`, optional, stored for any device type, private like
  `password`). For a new managed terminal session (SSH or Telnet) or Discovery session of an `ios`/`iosxe` device that
  has one, the user EXEC prompt is advanced with one `enable` and at most one password send, after verifying pane
  ownership, a fresh `Password:` prompt and the same-hostname `#` result. No retry; failure closes the new session
  (managed: fixed error; Discovery: per-device warning, status Partial). Unexpected credential echo is fatal (Discovery
  fails without touching the candidate). A fatal Discovery error now cancels the run at once and no credential send
  starts afterwards. Existing sessions and devices without `enable_password` are untouched. New terminal logs are
  created `0600` (directories `0700`).
- **CLI compatibility note:** in access-info device mode `en` is now ambiguous (`end` / `enable-password`); use `end`
  or `ena`/`enable-p`.

### Changed
- **Interface identity and link reconciliation.** Interfaces are compared by identity from a validated, typed Interface
  Type Registry (`interface_identity.py`) instead of the small alias table: `TF`/`Twe`/`TwentyFiveGigE`,
  `Te`/`TenGigE` and more now resolve to one interface, which fixes duplicate links (9 instead of 5 in a mixed IOS XR /
  IOS XE lab). Owner-dependent short names use the owner device `type`; unknown, invalid or ambiguous interface names
  are never guessed: their new links/L3 entries are deferred with an *Interface Normalization Warnings* section while
  discovery continues. **Intentional behavior change:** a new link or L3 interface whose name is not in the registry is
  no longer registered under its raw text. New stored interface names contain no space (`Twe1/1/3`); stored names are
  never rewritten. Discovery link orientation/order is now by identity. Topology changes are checked against the
  committed state so existing alias duplicates are tolerated but not added or worsened. No schema, CLI grammar, MCP
  tool or command change.
- **Topology Discovery: partial success and a non-destructive merge.** `discover topology` no longer fails as a whole
  when one device cannot be reached or has no usable LLDP/CDP. Every device of the selected access-info is registered
  (ID and type only; devices without a type or of an unsupported type are registered with discovery not attempted); a
  connection/authentication failure, a session that ends mid-collection, a disabled/unsupported/unparsable
  LLDP/CDP or a failed L3 read is a warning for that device (status `Partial`) and everything collected correctly is
  kept (results completed before a failure are retained; an interrupted command's output is not used). L3 collection no
  longer depends on LLDP/CDP. The candidate is now **merged**, never rebuilt: devices, links, interfaces and L3 fields are
  only added or updated, and nothing is removed (not a device dropped from the access-info, not an unobserved link, not
  L3 data after an L2 run). A contradiction with the stored topology (a new link on an interface used by another stored
  link, a differing device `type`) refuses the update instead of overwriting. A full rebuild needs an explicit `no topology
  <name>` + `commit` first. New output: Device Discovery Summary, Topology Changes, per-device warnings and a closing
  line (`updated` / `updated with limitations` / `unchanged`). Host-key problems, unexpected errors and Ctrl-C remain
  fatal and apply nothing. MCP tools and the topology schema are unchanged.
- **SSH host keys: lab TOFU (trust on first use) replaces the typed approval.** A host key that no known_hosts file
  has an entry for is registered automatically, for `discover topology` and managed terminals, with no key-type or
  fingerprint input. Method: an authentication-free OpenSSH probe (dummy user `nlm-hostkey-probe`, only the `none`
  method, no multiplexing, `-N -T`, temporary known_hosts, at most one probe per unregistered host, no retry), the
  one negotiated key validated and saved in the **product known_hosts** (macOS
  `~/Library/Application Support/Network Lab MCP/ssh/known_hosts`, Linux `~/.local/state/network-lab-mcp/ssh/known_hosts`,
  `0700`/`0600`, dedicated lock file, `fsync`, read back and compared) **before any credential is sent**, then every
  credential-carrying hop runs `StrictHostKeyChecking=yes` with the product and user known_hosts. The user's own
  known_hosts is read, never modified. Jump server and target are registered independently; the target probe goes
  through the verified, authenticating jump hop and counts toward the existing jump-password budget.
- **Replacing a registered key is unchanged in spirit and still human-only:** a changed key or a key of another type
  (`KEY_TYPE_MISMATCH`) is refused before any credential; the CLI shows old and new fingerprints and asks
  `Replace the trusted host key? [yes/no] (default: no):` on `/dev/tty`, then backs up, removes only that host's
  entries from the product known_hosts and registers the new key. Keys in the user's or the system known_hosts are
  never edited (a manual `ssh-keygen -R` is shown).
- Managed terminals and Discovery now use `ControlMaster=no`, `ControlPath=none`, `ControlPersist=no` and
  `CheckHostIP=no` on every credential-carrying hop, so no existing master connection can stand in for host-key
  verification.
- Every TOFU result is logged to `logs/hostkey-tofu.log` and printed by the CLI with the SHA256 fingerprint. New error
  classes: `TOFU_PROBE_ERROR`, `TOFU_STORAGE_ERROR`, `TOFU_IDENTITY_ERROR`, `HOST_KEY_ALGORITHM_MISMATCH`,
  `SSH_KEX_MISMATCH`, `JUMP_AUTH_ERROR`. MCP tool schemas and return values are unchanged (seven tools).
- Test isolation: the forced OpenSSH wrapper accepts the new probe/strict options only with their safe values.

### Removed
- The typed key-type/fingerprint pre-approval prompt and the `StrictHostKeyChecking=ask` registration connection.

### Security notes
- TOFU cannot prove the first key authentic; a man in the middle of the first connection is trusted (accepted for
  labs). The probe can be counted as a failed login by a device or its AAA and, on some platforms, can trigger login
  rate limits or source blocking; **effects on AAA and login blocking are not verified on real equipment**. If a device cannot be probed, register its key
  manually once.
- Local commands in your ssh_config (`Match exec`, `ProxyCommand`, `LocalCommand`) run during probes as for any `ssh`.
- Automated tests ran against isolated loopback OpenSSH 10.3 on macOS (full suite: 2220 passed, 2 skipped).

### Real-lab verification (macOS, maintainer-run, generic description)
- Topology Discovery through an SSH jump server ran twice. First run: 9 of 9 devices connected (8 IOS XR, 1 IOS,
  including a Telnet-only device), 7 unregistered host keys were registered automatically by TOFU (5 ED25519, 1 RSA,
  1 ECDSA) with no key-type or fingerprint input; 40 LLDP and 5 CDP observations, 22 managed links, 1 unresolved
  neighbor. Second run: 9 of 9 connected, no TOFU registration shown, identical counts.
- The CLI output alone does not prove that no probe ran on the second run or that `StrictHostKeyChecking=yes` was
  applied on every hop; that rests on the code and the automated tests.
- **Still unverified:** the jump server's own first-use TOFU registration (a successful connection through it is not the
  same thing), refusal of a changed real-device key, CLI re-registration of a real-device key, effects on AAA
  failed-login counters, TACACS+/RADIUS, `login block-for` or source blocking, TOFU on Linux, legacy SSH algorithms on
  real devices, all SSH authentication methods and failure patterns, and all failure handling of SSH local port
  forwarding for Telnet.

## 0.3.0 — 2026-11-02

### Added
- **macOS local workstation support:** run Network Lab MCP and the Claude Code MCP registration on macOS; the README
  install steps (Python, tmux, OpenSSH, optional Telnet client, Vim) were rewritten for macOS.
- **SSH ProxyJump with jump-server password authentication:** managed terminals and Discovery answer the jump
  server's interactive password prompt (`user@host's password:` and `(user@host) Password:`), strictly attributed by
  user and host, with at most one password send per hop. A re-prompt fails closed.
- **Telnet over an SSH jump server:** SSH local port forwarding (`127.0.0.1` only) plus a local Telnet client for
  legacy Telnet-only devices, with TCP ownership verification of the tunnel before credentials are sent.
- **Topology Discovery through a jump server** for both methods, reusing the managed-terminal authentication logic.
- **Interactive SSH host-key trust (human CLI `discover topology` only):** an unknown key is registered only after
  the operator approved the expected key type and `SHA256:` fingerprint and the host presents exactly that key.
- **SSH host-key recovery:** after a changed key the operator can review replacement: the new key is verified on a
  copy of `known_hosts`, the old file is backed up, only that host's entries are removed, and the new key is
  registered after a second exact match. Backups are kept in a private product directory.
- Access-info validation for host, port and username values (option-like values, whitespace and control characters
  are rejected).
- `docs/connection_architecture.md`: how OpenSSH, tmux and the Telnet client are composed.

### Security
- SSH host keys are verified strictly (`StrictHostKeyChecking=yes`, `UpdateHostKeys=no`) on **every hop** of managed
  terminals and Discovery. `accept-new` is no longer used anywhere; non-interactive Discovery stops on an unknown or
  changed key and registers nothing.
- ProxyJump uses an explicit per-hop `ProxyCommand` instead of `-J`: with OpenSSH 10.3 the `-J` child did not inherit
  a command-line `StrictHostKeyChecking`, so an unknown jump-server key could be answered through `terminal_send`.
- MCP tools and managed terminals cannot approve, remove or replace host keys.
- Registration connections never send target credentials; a jump password is sent at most once per connection with a
  bounded attempt budget and a stop after the first failure for that jump server.
- `known_hosts` replacement never writes a backup back wholesale; concurrent changes are detected and stop the
  operation with a pointer to the backup.
- Managed terminal disconnect safety: input is no longer sent to the local shell after an SSH/Telnet session ends;
  sends are refused unless the managed pane identity is verified.

### Changed
- SSH to a host whose key is not yet registered now fails in managed terminals instead of showing OpenSSH's
  confirmation prompt: register the key with `discover topology` or manually first.
- `help claude` shows `claude mcp add --scope user network-lab -- <path>/.venv/bin/network-lab-mcp`, matching the
  README.

### Testing
- Host-key behaviour is tested against isolated loopback OpenSSH servers through a forced wrapper that keeps tests
  away from the real `~/.ssh`, plus fakes for jump-server password prompts.

### Verification status
- macOS real-lab checks (managed terminals and Discovery through an SSH jump server, including a Telnet-only device)
  were run by the maintainer **before** the host-key management and the per-hop ProxyCommand change.
- Host-key registration, replacement and the strict ProxyCommand path have **not** been validated against real
  routers or a real jump server. Telnet-over-SSH host-key registration is disabled; Linux is unverified.
- The MCP tool surface is unchanged (seven tools).
