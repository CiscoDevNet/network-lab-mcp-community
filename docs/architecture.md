# Architecture

## Design goals

Network Lab MCP provides an "AI Network Engineer Workspace" designed to
maximize the reasoning capabilities of AI in network lab environments.

Network Lab MCP is **not** a network engineering reasoning engine. It is a
thin layer that gives an MCP-capable AI client (for example Claude Code or
Codex CLI) two things:

1. **Lab knowledge** — where the work happens, how to behave, what to
   accomplish, and what reusable knowledge already exists.
2. **Terminal access** — a real, general-purpose way to interact with lab
   devices, close to how a human operator would use a terminal, without
   ever handing the AI client the private connection details.

All actual network engineering judgment — what command to run next, how to
interpret output, when a task is done — is left to the AI client. This drives
every other design choice in this document:

- **Fail closed, never guess.** A missing selection, an unresolvable device,
  a type mismatch, an ambiguous Discovery neighbor — each is a clear,
  sanitized error rather than an inferred default.
- **Human-observable terminals.** Sessions are driven the way a human
  operator would drive one (read, decide, send), in a dedicated tmux
  environment a human can watch live.
- **Private data stays private.** Access-info (credentials, addresses) is
  structurally separate from topology (safe logical data) and never crosses
  the MCP boundary.
- **Candidate before commit.** The human configuration CLI never writes
  disk, and Claude Code never sees a change, until an explicit commit
  succeeds.
- **Discovery informs, never decides.** Topology discovery only ever
  produces a candidate for human review — it never auto-commits and never
  auto-selects the result as the active topology.
- **Minimal surface.** Exactly seven MCP tools; no batch/parallel tool, no
  generic automation framework, no second persistence layer alongside lab
  YAML and tmux.

## System overview

```
Claude Code                          Human Operator
    |                                     |
Network Lab MCP (this repository)   network-lab (this repository)
    |                                     |
dedicated tmux environment           Candidate configuration -> commit
(socket: network-lab-mcp)                 |
    |                                Committed lab YAML
ssh / telnet                              |  (running-config, topology,
    |                                     |   access-info, scenario, reference)
Lab Devices                          (read by Network Lab MCP above)
```

Two processes share one lab root:

- **The MCP server** (`network-lab-mcp`, `src/network_lab_mcp/mcp_server.py`)
  — a stdio MCP server exposing exactly seven tools to an MCP client. It
  holds essentially no state of its own: lab YAML on disk is the single
  source of truth for configuration, and tmux is the single source of truth
  for terminal session lifetime.
- **The human configuration CLI** (`network-lab`,
  `src/network_lab_mcp/cli/`) — an IOS XR-compatible CLI a human operator
  uses to create and edit lab definitions and the running-config selection,
  through a candidate/commit model. It is a separate process that never
  speaks the MCP stdio protocol, and it can also give a human a live,
  read-only view of a terminal session the AI is driving (`monitor
  terminal`).

Both read and write the same committed lab YAML under `lab/`; a successful
`commit` from the CLI is visible to the MCP server on its very next tool
call, with no server restart.

## Configuration model

> **Installation modes.** The paths `lab/` and `logs/` in this document describe a Source Checkout. A package install
> keeps `lab/` and `state/` in a data root (`~/.network-lab/` or `NETWORK_LAB_HOME`); the same content, the same
> committed-only MCP boundary. Read every `logs/...` path in this document as `<state root>/...`, where the state root is
> `<checkout>/logs/` for a Source Checkout and `<data root>/state/` otherwise (for example
> `<data root>/state/terminal/<device-id>/` and `<data root>/state/recording/`). Each process resolves one execution
> context and never falls back. See [installation.md](installation.md). The human CLI is started with `network-lab`
> (`./run_cli.sh` remains as a Source Checkout compatibility launcher).

Five kinds of lab data are deliberately kept separate (see README.md's
[How it works](../README.md#how-it-works) for the reader-facing summary):

```
Human
  |
  +--> running-config
  |      access-info / topology / scenario / references selected for MCP
  |      (lab/settings.yaml -- a SELECTION, not a definition)
  |
  +--> access-info
  |      private device access (address/transport/port/username/password)
  |      (lab/access-info/*.yaml -- never exposed to Claude)
  |
  +--> topology
  |      safe logical model (devices, device type, links)
  |      (lab/topologies/*.yaml -- exposed to Claude)
  |
  +--> scenario
  |      what Claude should do (lab/scenarios/*.yaml)
  |
  +--> reference
  |      reusable knowledge (lab/references/*.yaml)
  |
  v
Network Lab MCP
  |
  +--> safe topology
  +--> scenario
  +--> references
  |
  v
Claude Code
```

`get_active_topology()` answers "where should I work?" `get_execution_instructions()`
answers "what rules must I follow, what must I accomplish, and what reusable
knowledge is available?" combining principles, the active scenario, and active
references into one structured result. Neither tool tells Claude Code *how*
to solve the problem, and neither ever returns access-info.

The Workspace is deliberately **not** managed by the MCP server. Claude Code
uses its own current working directory (the task workspace it was started
from) to store evidence, configurations, and reports, organized however the
task requires. Network Lab MCP has no `runtime/` directory and keeps no
records of what Claude Code produces.

### running-config cardinality

`running-config` answers *which* committed definitions are currently
active -- never their content. Each definition type has a different
cardinality, and the CLI's `show running-config <definition-type>`
views (see [cli_reference.md](cli_reference.md#show-running-config-definition-type))
follow it exactly:

| Definition type | Cardinality | `show running-config <type>` |
|---|---|---|
| `access_info` | zero or one | no `<name>`; zero is a legitimate, non-error state |
| `topology` | exactly one, in a valid running state | no `<name>`; missing/invalid is a broken state (fails) |
| `scenario` | exactly one, in a valid running state | no `<name>`; missing/invalid is a broken state (fails) |
| `references` | ordered list -- zero, one, or many | multi-select: bare = all, in committed order; `<name>` = one *active* member only |

These views are a read-only dereference of committed state, never a
general definition-name browser: `access-info`/`topology`/`scenario`
never take a `<name>` (there is at most one active definition to
dereference), and `reference <name>` only accepts a name that is
currently in committed `active_references` -- a reference that exists on
disk but isn't selected is rejected, exactly like it isn't part of
running-config anywhere else in this project.

## MCP interface

```
Claude Code
    |
Network Lab MCP
    |  get_active_topology()
    |  get_execution_instructions()
    |  terminal_open() / terminal_send() / terminal_read()
    |  terminal_list() / terminal_close()
    v
dedicated tmux environment (socket: network-lab-mcp)
    v
ssh / telnet
    v
Lab Devices
```

The MCP server itself is a thin translation layer: lab tools read YAML from
disk and return it as structured data; terminal tools translate a logical
device name into tmux commands, privately resolving access-info along the
way (see "Device access" below). See [mcp_tools.md](mcp_tools.md) for the
full per-tool contract, including arguments, return shapes, and error
behavior.

### Lab YAML reload policy

None of `get_active_topology()`, `get_execution_instructions()`, or
`terminal_open()` cache lab YAML at server startup. Each reads
`lab/settings.yaml` and whatever it references (including, for
`terminal_open()`, every `lab/access-info/*.yaml` file) fresh from disk on
every call. This means editing lab YAML, or committing a change from the
human CLI, takes effect on the very next tool call, without restarting the
MCP server.

### Managed sessions vs. the active topology

`terminal_open()`, `terminal_send()`, and `terminal_read()` all require the
device to currently be present in the active topology (verified fresh on
every call via `lab.verify_device_in_active_topology()`); `terminal_list()`
and `terminal_close()` are deliberately unrestricted. This matters because
managed sessions are persistent (tmux, not the MCP server, is their source
of truth) and outlive a running-config change: without this check, a
session opened while a device was in the active topology could keep being
driven after that device left it, silently bypassing `terminal_open()`'s
own membership gate. `terminal_list()` stays unrestricted so a stale
session remains discoverable, and `terminal_close()` stays unrestricted so
a stale session is never unclosable. See [mcp_tools.md](mcp_tools.md#managed-sessions-vs-the-active-topology)
for the full per-tool table.

## Device access resolution

`terminal_open(device)` receives only a logical device name from Claude —
never an address, username, or password, since topology no longer carries
private access fields at all.

```
Claude / terminal_open("R1")
  |
  v
MCP reads committed running-config, resolves active topology
  |
  v
MCP verifies R1 exists in active topology
  |
  v
MCP private access resolver
  |
  +--> resolve running-config's selected access-info (active_access_info)
  |
  +--> none selected           -> fail closed
  +--> selected file missing   -> fail closed
  |
  +--> load ONLY that access-info definition, look up R1
  |
  +--> not present in it       -> fail closed  (no other file is searched)
  |
  +--> compare topology/access-info device type
  |       mismatch -> fail closed
  |
  +--> device has a jump_host reference?
  |       yes -> resolve it within the same access-info definition
  |              -> attach as jump_host_config (fails closed if the
  |                 referenced jump host is somehow absent)
  |       no  -> nothing to attach
  |
  v
tmux / native OpenSSH (direct, or per-hop ProxyCommand jump if jump_host_config is set) / telnet
  |
  v
Device (optionally via one jump host)
```

This is implemented by `lab.get_device()`: it reads
`get_active_access_info_name(settings)` (running-config's
`active_access_info` — a missing field means "none selected", not an
error), loads *only* that one access-info definition, looks up the device
in it, and (if the device references a `jump_host`) resolves that jump
host within the same definition. No credential value ever appears in a
"no access-info selected", "does not exist", "not present", "type
mismatch", or "unknown jump host" error.

### Access-info lookup is scoped to one selected definition

Only the definition named by running-config's `active_access_info` is ever
read for device resolution — there is no fallback search across every
committed `lab/access-info/*.yaml` file. The same device ID may safely
appear in other, unselected access-info files:

```
lab/access-info/lab_a.yaml   R1
lab/access-info/lab_b.yaml   R1
```

With `active_access_info: lab_a`, `terminal_open("R1")` resolves `lab_a`'s
`R1` only; selecting `lab_b` instead resolves `lab_b`'s `R1` instead.
Selecting a different access-info in running-config (`cli/config.py`'s
`select_access_info()`/`clear_access_info_selection()`) is what changes
which one resolves a given device — never a matching topology filename,
edit recency, or alphabetical order.

### Single-hop OpenSSH ProxyJump

A device's optional `jump_host` field names one jump host, within the same
access-info definition, that `terminal.py` connects through using native
OpenSSH with an explicit per-hop ProxyCommand child (`ssh -o
StrictHostKeyChecking=yes -o ProxyCommand="ssh -o StrictHostKeyChecking=yes -W
%h:%p -p jump-port jump-user@jump-host" -p port user@target`; `-J` is not used
because its child does not inherit a command-line `StrictHostKeyChecking`)
instead of a direct connection —
`terminal._build_transport_command()` builds this argv (list-based, never
`shell=True`, never a password) purely from the resolved device/jump-host
dicts, with no shell-hop automation: OpenSSH itself tunnels the second SSH
connection through the first, and the tmux pane still only ever shows the
one resulting interactive session that `terminal_read()`/`terminal_send()`
already know how to drive. `lab.validate_access_info_data()` (via
`validate_jump_hosts()`/`validate_device_jump_host_references()`) is the
single validation primitive enforcing "jump host type is always `host`",
"jump host transport is always `ssh`", "a device using `jump_host` must
itself use `transport: ssh`", and "the referenced jump host exists" —
applied identically whether the data came from a CLI commit or a manually
edited file. Nesting one jump host behind another is not represented in
the schema at all, so multi-hop chains cannot occur even by mistake.

### Topology/access-info device.type consistency

Topology and access-info are independent, separately authored definitions,
so nothing stops them from disagreeing about the same device's platform.
`terminal_open()` performs a lightweight runtime check when resolving a
device — not a general cross-file consistency framework — and fails closed
if both sides specify `type` and, once normalized through the shared
`DEVICE_TYPES` enum, they disagree (`% Device type mismatch for '<device>'
between topology and access information.`). If either side leaves `type`
unset (already allowed), there is nothing to compare and resolution
proceeds normally. Credential values are never included in this error.

## Terminal architecture

For a focused explanation of how OpenSSH, tmux and the Telnet client are composed
(direct SSH, jump server, SSH tunnel for Telnet, host-key trust), see
[Connection architecture](connection_architecture.md).

Terminal sessions are managed with tmux, using a dedicated named socket
(`tmux -L network-lab-mcp ...`) so that Network Lab MCP never interferes with
a user's own interactive tmux sessions. tmux itself — not any structure
inside the MCP server — is the source of truth for which sessions exist and
whether they are still running. The MCP server does not keep a session
database; a restarted server rediscovers existing sessions by asking tmux.

SSH and Telnet are launched as the operating system's own `ssh`/`telnet`
binaries, inside a managed tmux pane. Network Lab MCP does not use a Python
SSH library and does not use `pexpect` as its core mechanism, and it does not
attempt to parse device prompts (IOS XR or otherwise). Instead, Claude Code
reads the pane with `terminal_read()`, decides what a prompt means, and
responds with `terminal_send()` — the same loop a human operator would use.

### Structurally separate session namespaces

Three structurally distinct namespaces exist, chosen by the type of caller
(production tool, Discovery, or internal validation), never by
pattern-matching on a device's name:

```
Production:  network-lab-device-<device-id>
Discovery:   network-lab-discovery-<device-id>
Validation:  network-lab-validation-<validation-id>
```

`derive_production_session_name()`, `derive_discovery_session_name()`, and
`derive_validation_session_name()` are the only functions that produce
these names, and each only ever produces a name in its own namespace.
Because the three prefixes are fixed and distinct strings, a session name
can belong to at most one namespace — there is no ambiguity to resolve at
runtime. Concretely, a topology device literally named `validation-router`
maps to the production session `network-lab-device-validation-router`; it
is not, and cannot become, a validation-namespace or Discovery-namespace
session.

The public tools (`terminal_open`, `terminal_send`, `terminal_read`,
`terminal_list`, `terminal_close`) only ever derive and act on production
session names. Discovery's bootstrap connectivity reuses the exact same
`_build_transport_command()` (direct SSH and single-hop ProxyJump alike)
and session primitives as production, in its own structurally separate
namespace, so a Discovery session can never collide with, appear in, or be
closed by any public `terminal_*` tool call. A small set of internal
validation helpers (`open_validation_session`, `send_to_validation`,
`read_validation`, `list_validation_sessions`, `close_validation_session`
in `terminal.py`) only ever derive and act on validation session names, and
exist purely to exercise the shared session-management primitives locally
against a safe local command (e.g. `cat`) rather than `ssh`/`telnet` — this
is internal only, adding no public "shell" transport and no new MCP tool.

Because Discovery must work before a topology fully exists yet (its whole
point is to help build one), its bootstrap session is opened directly
against a selected access-info device by logical ID, with no
active-topology membership check at all — unlike `terminal_open()`, which
requires the device to be in the active topology. This is intentional and
does not weaken `terminal_open()`'s own restriction, which is a completely
separate code path. Discovery passes no host-key option to
`_build_transport_command()` that managed terminals do not get: both use
`StrictHostKeyChecking=yes` on every hop. A genuinely new host key is
registered *before* that connection by lab TOFU (see "SSH host-key
management"); the credential-carrying connection itself never accepts a key.
It never bypasses a *changed*-host-key failure
(`StrictHostKeyChecking=no`/`UserKnownHostsFile=/dev/null` are never used)
— that remains a hard failure the operator must resolve themselves (e.g.
`ssh-keygen -R <address>`) after independently verifying the new
fingerprint really is the expected device.

### Concurrency model

The core invariant: **different devices execute concurrently; the same
device's operations are serialized.**

```
R1 ---------------->
R2 ---------------->        different devices: parallel
R3 ---------------->

R1 open/send/read/close      same device: serialized through one lock
```

**MCP boundary.** The public MCP interface stays exactly the seven tools
listed above -- there is no `terminal_send_parallel()` or batch API.
Parallelism is a property of the existing tools' execution, not a new tool.
The MCP SDK in use (`mcp` 2.2.0) already supports this with no change to
`mcp_server.py`'s dispatch model: every incoming `tools/call` request (other
than the connection handshake) is spawned as its own `anyio` task rather
than awaited in place, and each `@mcp.tool()` function here is a plain
synchronous `def`, which the framework invokes via
`anyio.to_thread.run_sync()` -- offloaded to a real worker thread, never
blocking the event loop other requests share. Two different-device tool
calls issued back-to-back by an MCP client can therefore already overlap.

**terminal.py serialization.** `terminal.py` keeps no session registry of
its own (tmux remains the sole source of truth), so most operations are
naturally device-isolated -- every tmux command is scoped to one session
name derived from the device. Two real races are closed by one
`threading.Lock` per underlying tmux session name (`terminal._session_lock()`,
a small process-lifetime registry keyed by the already-validated session
name -- never a single lock shared by every device, which would serialize
all devices and defeat the point): same-device `open`/`send`/`read`/`close`
interleaving (e.g. two concurrent `terminal_open()` calls for the same
device both seeing no existing session and both trying to create it), and a
rare cross-device race on the very first session the tmux server ever
creates. Each public per-session operation (`open_device_terminal`,
`send_to_device`, `read_device`, `close_device_terminal`, and the private
Discovery bootstrap equivalents) holds that one lock for its whole body.
The cross-device first-bootstrap race is handled separately, by making
`_ensure_tmux_environment()` tolerate losing that race rather than by a
second lock. `terminal_list()` stays unlocked: it is a read-only query
that tmux itself answers atomically.

**Discovery's own per-device collection also runs concurrently** (bounded
`concurrent.futures.ThreadPoolExecutor`, `DISCOVERY_MAX_WORKERS = 8` — a
small internal constant, not a CLI/config knob), while a single device's
own command sequence stays strictly ordered within its own worker.
Aggregation and error reporting are always by original target order, never
by whichever thread happened to finish first, so scheduler order can never
change which device's result lands where or which device's failure is the
one reported. Any collection failure — expected or an unexpected worker
exception (converted to a bounded error, never a leaked raw traceback) —
still fails the whole operation with zero candidate mutation.

### tmux buffer transport: ownership, cleanup and deployment

Text (including credentials) reaches a pane through `terminal._send_text_via_stdin()`:
UTF-8 bytes piped over stdin to `tmux load-buffer -b NAME -`, then
`tmux paste-buffer -r -d -b NAME -t TARGET`. Both ordinary text and credentials use it.

**Why the old code lost buffers.** The old sender ran `paste-buffer -d` (which deletes the
buffer) and then, in a `finally`, `delete-buffer -b NAME` again. On tmux 3.2a (measured on Ubuntu
22.04) `delete-buffer -b MISSING` falls back to the *newest* buffer and deletes it, so one
worker's second delete removed another worker's buffer; that worker's `paste-buffer` then failed
with `no buffer`. This hit parallel Discovery. tmux 3.3a has the same fallback (source comparison
only); 3.4 and 3.5a return `unknown buffer` (source comparison only). tmux 3.2a stays supported.

**What changed.**
- **No second delete on success.** `paste-buffer -d` is the only deletion on the success path.
- **One buffer per operation.** Names are `nlm-<pid>-<uuid4hex>`; they never include the payload,
  session, device or user. Distinct threads *and* processes cannot collide, so one send owns exactly one buffer
  and never touches another's.
- **Guarded cleanup on failure only**, via one client call (no `shell=True`; `;` is its own argv element):
  `save-buffer -b NAME /dev/null ; delete-buffer -b NAME`. `save-buffer` fails for a missing name
  without any newest-buffer fallback, and tmux skips the rest of the list, so `delete-buffer` runs only
  for a buffer that existed an instant before. Content goes to `/dev/null`, never into this process.
  Rejected: unconditional `delete-buffer`; `list-buffers` then delete (TOCTOU); `show-buffer`.
- **Exact `no buffer <own name>` from `paste-buffer`** means our buffer is already gone: no cleanup is run.
- **Finite timeouts** (load 10s, paste 10s, cleanup 5s), never retried and never resent. After a
  paste timeout delivery is *unknown* and reported as such. Existing per-session locks are unchanged; no global
  lock and no inter-process lock was added.
- **Fixed error messages.** External stderr, stdout and exception objects are never copied or chained
  into `TerminalError` (no `__cause__`/`__context__`). Unencodable input raises
  `Input cannot be encoded as UTF-8` before any tmux call. Cleanup failures are logged with a fixed
  message and never replace the original error.

Cleanup outcomes (`CLEANED`, `ALREADY_ABSENT`, `CLEANUP_FAILED`) are for reporting only; no outcome triggers another delete.

**Safety argument: ownership, not atomicity.** `save-buffer ; delete-buffer` is *not* shown to be atomic.
Safety rests on each operation using only its own unique buffer, on all processes on one tmux server running
the fixed code, and on nobody else deleting, renaming or overwriting `nlm-*` buffers. Those external
operations are outside the supported conditions.

**Evidence levels.**
- Ubuntu tmux 3.2a measurements (provided): the fallback; 900-run comparisons; guarded-cleanup basic behavior
  (missing name: rc 1, other buffers kept; existing name: only it deleted).
- macOS tmux 3.8 measurements (`tests/test_tmux_buffer_real.py`): the same cleanup behavior and the exact
  `no buffer NAME` text; thread, process, same-session and mixed-load runs; cleanup under load.
- Fake (`tests/test_tmux_buffer_fake.py`): models 3.2a's fallback; not evidence about real tmux.
- Not verified: guarded cleanup under tmux 3.2a concurrency; save-buffer queue suspension; whether a timed-out
  `load-buffer` can complete on the server after cleanup (a residual buffer is then possible); interleaving
  between processes writing to one pane beyond the runs recorded in the tests.
- tmux 3.8 rewrites C0 control characters (e.g. STX/ETX) when pasting; only printable framing is used in tests.

**Limits.** `SIGKILL` of a client between load and paste can leave a buffer; no prefix/age sweep is done because
another process may be using it. Process-level exclusion of whole authentication or command flows on one session
is out of scope.

**Deployment rule.** Never run old and fixed processes against the same tmux server: an old process's
unconditional `delete-buffer` can destroy a fixed process's buffer. `git pull` does not replace running
processes. To roll out: stop starting new sends/Discovery, let work finish, exit the CLI and every MCP server
(including those started by AI clients), update (and reinstall if packaging changed), restart them, and confirm the
new code is running. Check what each exit does to Managed Sessions before assuming they survive; the tmux server
itself is independent, but do not stop it or kill sessions as part of this.

**Running the tests.**
```
python -m pytest tests/test_tmux_buffer_fake.py tests/test_tmux_buffer_real.py -s   # daily, prints NLM_SUMMARY JSON lines
NETWORK_LAB_STRESS=1 python -m pytest tests/test_tmux_buffer_real.py -m stress -s   # Stress; NLM_STRESS_SCALE=N multiplies counts
```

### Live read-only human monitoring

```
                        AI / MCP
                           |
                    managed terminal
                           |
                           v
                  network-lab-device-R1
                           |
                           |
                           +------+
                                  |
                                  v
                         terminal monitor R1
                                  |
                                  +----> read-only observation
                                  |            |
                                  |            v
                                  |     incremental stream delta
                                  |            |
                                  |            v
                                  |   local terminal scrollback
                                  |            +
                                  |      live bottom status
                                  |            |
                                  |          Human
                           +------+
                           |
                  network-lab-discovery-R1
                           ^
                           |
                    Discovery engine
```

`terminal monitor <device-id>` (EXEC only) gives a human a live view of
whichever Network Lab MCP terminal session currently has priority for that
device, without ever becoming a second writer to it. It is device-oriented,
not tmux-session-oriented: source priority is

    managed session  >  Discovery session  >  waiting

It is built entirely on `terminal.capture_device_terminal_view()` -- a
small, pure observation function alongside the existing production API,
which tries the normal managed session
(`derive_production_session_name()`) first and only falls back to a
Discovery bootstrap session (`derive_discovery_session_name()`) for the
same device if no managed session currently exists, via one shared
private helper (`_observe_named_session()`) for both -- no second
observation implementation. Both paths use only `_pane_state()`/
`_capture_pane()` (has-session/list-panes/capture-pane equivalents), never
`send-keys`/`new-session`/`kill-session`; observing a Discovery session
never creates one (only `discover_topology()` does that) and never delays
its cleanup. It is deliberately not wrapped in the per-device lock the
concurrency model above uses: every call it makes is already a plain read,
the only "race" it could have (a session disappearing between its own two
tmux calls, in either namespace) is exactly the WAITING/fallback transition
it is designed to tolerate rather than prevent, and since `monitor
terminal` normally runs in a separate `network-lab` process with its own
empty, process-local lock registry, taking that lock here could not
provide real cross-process exclusion anyway.

The monitor models exactly three states -- `waiting` (neither session
exists), `active` (the selected session/pane is alive), `ended` (pane
exists but its process exited, via tmux's `remain-on-exit`) -- deliberately
nothing richer (no attempt to infer router/BGP/SSH-auth state from tmux),
plus which session `status` describes (`source`: `"managed"`,
`"discovery"`, or `"none"`). Priority is re-evaluated fresh on every
observation, so a managed session appearing while Discovery is being shown
(or disappearing and falling back to a still-active Discovery session)
needs no monitor restart -- the very next refresh reflects it. Monitor
lifetime is independent of session lifetime by design: it starts in
`waiting` if opened before either session exists, survives disappearance/
`ended` in either namespace without exiting, and automatically resumes
live display once a session (managed or Discovery) exists again; only the
human quitting (`q`/`Q`/Ctrl-C) ends it.

**Scrollback-preserving UI.** The monitor's `prompt_toolkit` `Application`
is `full_screen=False` -- it never switches to the alternate screen
buffer, so everything it prints stays in the terminal emulator's own
normal scrollback exactly like ordinary command output, both during and
after the run. A background `asyncio` task (`cli/main.py`'s
`_monitor_poll_loop()`) polls `capture_device_terminal_view()`, and prints
any new activity via `run_in_terminal()` (the same "print permanently above
a live area" mechanism the CLI's own `?`/Tab key bindings already use) --
never a manual `termios`/`tty`/`fcntl` clear/redraw. Only a small 3-line
status block at the bottom (`Monitoring terminal <device> | Read-only |
Source: ... | Status: ... | q: quit`, width-adaptive via
`shutil.get_terminal_size()`) is continuously redrawn in place; on exit,
`prompt_toolkit`'s own `renderer.erase()` removes just that live area,
leaving everything already printed untouched.

**Incremental stream (`cli/main.py`'s `_monitor_stream_step()` /
`_MonitorStreamCursor`).** Each poll calls `capture_device_terminal_view()`
with `lines=terminal.HISTORY_LIMIT` (its full-history mode -- tmux's
`capture-pane -S -` already captures up to the 20000-line history-limit
regardless of the `lines` argument, so this costs no extra tmux call
compared to a small on-screen window; only how much of that same captured
text is returned changes). The cursor tracks, per monitor run, how many
lines of the current source's output have already been streamed, and diffs
by list position (never by string search), so: repeated identical lines
(e.g. duplicate routes) are never collapsed; output that arrives in a burst
larger than the pane's own visible height is never lost merely because the
visible pane scrolled, since the full history buffer -- not just the screen
-- is what gets compared; and an unchanged poll appends nothing. A session
being recreated under the same name is detected without any extra tmux
identity query (no `pane_id`/`session_id` lookup): a fresh pane's history
never shares the previously seen prefix, so the same position-based
integrity check that powers normal incremental diffing also catches
recreation, treated identically to an explicit source switch -- both start
a bounded initial-context window (`terminal.DEFAULT_READ_LINES`, matching
the "visible pane" convention) rather than replaying the entire history,
and both print a small one-line `[monitor] ...` marker (`started`/
`switched to ...`/`ended; waiting`/`resumed`) so scrollback stays legible
without being flooded on every ordinary poll. The one honestly-acknowledged
limitation: if a single session's own output exceeds the 20000-line
history-limit, tmux itself starts evicting its oldest lines, which this
cursor cannot distinguish from a genuine recreation -- handled the same
safe way (a bounded fresh context, never a crash or silently dropped
correctness), just occasionally reprinting a small amount of already-seen
tail content in that rare case.

Multiple monitors -- of the same or different devices, from separate CLI
processes -- are fully independent: tmux remains the only session state,
so there is no monitor registry, daemon, or IPC layer to keep in sync, and
each monitor's `_MonitorStreamCursor` is local to its own process/run.
`terminal monitor <device-id>`'s target eligibility (the committed active
topology's devices, union'd with devices that already have an existing
managed *or* Discovery session) is likewise read fresh each time, so a
device being discovered for the first time -- not yet in any committed
topology -- is still a valid target the moment its Discovery session
exists.

The local terminal scrollback this produces is a presentation convenience
for the human, not a second source of truth: tmux remains the session SSOT,
and the persistent per-session log file (`logs/terminal/<device-id>/*.log`)
remains the durable historical-evidence SSOT, unaffected by any of this --
the monitor never creates a log, never touches `pipe-pane`, and never
writes captured pane text anywhere but the local terminal.

### Managed session launch and disconnect safety

A managed session (production, and Discovery's private bootstrap) never
leaves a local shell behind. The pane's main process is a fixed `/bin/sh -c`
launch wrapper that waits on a start gate (`read`) and then `exec`s the
transport (`ssh`/`telnet`), with the transport command passed to tmux as
separate argv words -- never typed into a shell and never re-parsed. When the
transport ends the pane has no process left, and tmux keeps it as a dead pane
(`remain-on-exit`), so input sent later has nowhere to execute.

Startup order is fixed: `remain-on-exit` is already on server-wide and is set
again on the new window; the pane is created blocked on the gate; its pane id
(recorded as tmux window options `@nlm_pane_id`/`@nlm_pane_pid`) and a
`pipe-pane` log are set up and verified; only then is the gate released and
`@nlm_gate` set to `open`. A transport that fails at once is therefore logged
and kept as an exited pane. Every way out of the wrapper other than a
successful `exec` (missing command, gate EOF, SIGHUP, `exec` failure) exits
non-zero.

`terminal_send()` adds an independent second check: it addresses the pane by
the recorded pane id (never the session name), and refuses an exited pane, an
identity mismatch, a pane whose gate is not open, or an unknown state. This
check alone cannot close a check-then-send race -- the structure above is the
guarantee; the check gives clear errors. `terminal_open()` replaces an exited
session (its transcript is already in the pipe-pane log) instead of reusing
it, and reports a connection that ended before login completed as an error.

**Scope.** This guarantee covers the single-hop OpenSSH ProxyJump (an explicit
`ProxyCommand ssh -W` child, no shell on the jump host) and
direct SSH/Telnet that Network Lab MCP starts: no interactive shell exists on
the jump host. It does not cover a nested design in which a shell on a jump
host starts the second connection -- when the inner connection ended, that
shell would remain. That form is not supported (see
[SECURITY.md](../SECURITY.md#11-jump-hosts)).

### Persistent terminal session logging

Every device session -- production and Discovery's private bootstrap
sessions alike -- is logged via tmux's own `pipe-pane` mechanism
(`tmux pipe-pane -o -t <session> 'cat >> <logfile>'`), started right after
the session is first created and *before* its transport starts (never on
reuse, since the pipe stays attached for the pane's whole lifetime). This is the only logging
mechanism: nothing here re-renders or duplicates pane content into a
second application log, and `terminal_send()`'s payload is never logged
separately from what the pane/log itself already shows. tmux's pane
remains the runtime session source of truth and `terminal_read()` is
completely unaffected -- the log is a separate, write-only, persistent
historical record at `logs/terminal/<device-id>/<session-start>.log`
(`YYYYMMDDTHHMMSS`), which is gitignored. `show logging` (EXEC only, see
[cli_reference.md](cli_reference.md#show-logging)) is the only reader of
these files.

### Terminal Recording

Terminal Recording ([terminal_recording_design.md](terminal_recording_design.md)) reuses the persistent log above as its
only data source: it never attaches another `pipe-pane` (a second one would replace the logging pipe, and `pipe-pane -o`
on a piped pane toggles it off). At session creation `_create_logged_session()` records the creation unit
(`@nlm_session_id`), log path and identity on the pane; `terminal_open` records `@nlm_auth` once the managed login flow
has finished. `recording.py` keeps per-device state in `logs/recording/`, uses its own in-process lock plus `flock`
(order: Recording lock, then at most briefly the Terminal I/O lock), and hooks `terminal_close`, dead-pane
re-creation and the log-deletion plans with a bounded best-effort wait so that Recording never blocks the terminal
lifecycle. `recording_text.py` is the streaming raw-to-text converter; `recording_roots.py` decides where recordings may be
saved (explicit `NETWORK_LAB_RECORDING_ROOTS`, else the safe startup working directory captured at process start --
design doc section 9a).

### Terminal log deletion

`delete logging all` / `delete logging <device-id> all` / `delete
logging <device-id> <log-file>` (files only) and `delete logging all
directory` / `delete logging <device-id> directory` (files, then the
now-empty device directory itself) (EXEC only) are the only writers
besides the logging mechanism itself. Every one of them, and every path
through `terminal.py`'s deletion backend, is built on the exact same
enumeration `show logging` reads (`list_logged_device_ids()` /
`list_device_logs()`) -- a symlink (a log file, or a device directory
itself) is excluded, never followed or treated as eligible.

`terminal.DeletionPlan` is the shared unit of work: an immutable,
comparable (`==`) snapshot of exactly which files and which device
directories one operation would touch. Each `build_*_deletion_plan()`
function (`build_file_deletion_plan`, `build_device_all_deletion_plan`,
`build_device_directory_deletion_plan`, `build_global_all_deletion_plan`,
`build_global_directory_deletion_plan`) either raises `TerminalError`
(nothing eligible, or something unsafe) or returns a plan; none of them
ever prompt or read input -- `cli/main.py` owns confirmation and message
text entirely (deletion backend never handles interactive `[y/N]` input
itself). `apply_deletion_plan()` unlinks the plan's files, then `rmdir`s
its directories (never `shutil.rmtree`/a recursive delete) -- non-recursive
by construction, so an unexpected directory content can only ever block a
plan at build time, never cause a partial deletion at apply time.

`cli/main.py`'s `_confirm_and_apply()` is the shared confirm-then-verify
flow every destructive handler uses: build the plan once (to compute
counts for the `[y/N]` message), confirm, then **build the plan again**
and compare it to the first one before ever calling
`apply_deletion_plan()`. Since preflighting device directories,
enumerating files, and checking active writers are all cheap, read-only
operations, re-running the exact same builder is sufficient to catch
anything that changed while the operator was deciding -- a new log
file, a session that started logging, or a directory that gained an
unexpected entry -- without a bespoke diff/lock mechanism. A mismatch (or
a re-preflight failure, which propagates as an ordinary `TerminalError`)
aborts with nothing deleted; only an unchanged, still-safe plan is ever
applied. `_read_confirmation_line()`/`_confirm_delete()` use plain
`input()`, never `PromptSession`, so a confirmation answer can never
reach the CLI's command-history masking. A destructive command reached
through `execute_input_block()`'s multi-line paste path always fails
closed (`execute_command_line(..., interactive=False)` threads a synthetic
`"_interactive": False` into the handler's `args`) instead of blocking on
stdin or risking the next pasted line being misread as the answer --
every other handler ignores that key entirely.

Active-writer protection is the central safety property, and its
granularity is a documented, deliberate limitation rather than an
oversight: both a production session and a Discovery bootstrap session
attach `pipe-pane` logging to the *same* `logs/terminal/<device-id>/`
directory, keyed only by device name (see above), and that attachment is
never explicitly detached before the session ends. Nothing in this
architecture records, anywhere retrievable after session creation, which
exact log file a live session is piping to -- `_start_session_logging()`
computes that path once and its return value is discarded by both
`open_device_terminal()` and `open_bootstrap_terminal()`. The only
reliable, provable primitive is therefore device-level:
`terminal._device_has_active_session(device_name)` checks whether a
production (`derive_production_session_name()`) or Discovery
(`derive_discovery_session_name()`) session currently exists for that
exact device -- if either does, deletion is rejected for **all** of that
device's stored logs, not a guessed "active" one. Validation sessions
never attach logging (`open_validation_session()` never passes
`log_device_name`), so they are never a protection concern here, and
tmux namespace classification is otherwise irrelevant to this check: a
Discovery session is protected because it writes an eligible log, not
because of its namespace.

`delete logging all` / `all directory` / `<device-id> all` / `<device-id>
directory` all preflight their entire target set (files, and for a
`directory` form, directory contents/writers too) before ever asking for
confirmation -- if any targeted device has an active writer, or (for a
`directory` form) any targeted directory contains anything other than
eligible log files, nothing at all is deleted, including the logs of
devices that are themselves inactive. `build_global_directory_deletion_plan()`
reuses `build_device_directory_deletion_plan()` once per valid device
directory rather than duplicating that per-device safety logic, so the
first unsafe device's own error (already naming that device) blocks the
whole operation. `logs/terminal/` itself is never a removal target, only
its valid, non-symlink direct child device directories are; unrelated
files directly under it are left alone. Deletion never closes a session,
stops `pipe-pane`, or otherwise touches session lifecycle; that remains
entirely the concern of `terminal_close()`/Discovery's own cleanup. If a
production or Discovery session currently exists for a device, an attempt
to delete its logging directory fails with:

```
% Cannot delete logging directory for '<device>' while a managed terminal session is still open.
```

### Minimal internal command runner

Discovery's login (`_login()`) and per-command execution (`_run_command()`
in `discovery.py`) poll the pane (`_wait_for_pattern()` in `terminal.py`)
for an IOS XR prompt regex (`RP/\S+/CPU\d+:<hostname>#`, which also
doubles as the hostname source -- see below) or a password prompt, with a
bounded timeout that fails closed (`TerminalError`/`DiscoveryError`, never
a silent guess or infinite wait). This is deliberately minimal: there is
no generic expect library, no IOS XR CLI state machine, and no terminal
automation framework -- just "send one command, wait for the prompt to
come back, slice out the output between the echoed command and the
prompt."

`_run_command()`/`_extract_command_output()` take the "end of output"
prompt regex as a parameter (default: IOS XR's) rather than hard-coding
it, which is what lets `_bootstrap_collect_iosxe()`/`_bootstrap_collect_
ios()` reuse the exact same send/wait/slice runner with the shared
classic-IOS-style prompt shape (`_IOS_STYLE_PROMPT_RE`, matching a
`hostname#`/`hostname>` line in full) instead of writing a second command
runner. The L3 enrichment commands are sent only when the collector is
called with `include_l3=True` (`discover topology l3`) and then use the same
strict runner: any transport failure is fatal like every other command.

Classic-IOS-style login (`_login_ios_style()`) is a separate, small
function from `_login()` -- not a generalized/parameterized version of it
-- since IOS XR's `_login()` waits for an IOS-XR-specific prompt shape
that classic IOS/IOS XE never produces. It answers at most one optional
`Username:` prompt (some login configurations show one, some don't) and
one `Password:` prompt, reusing `_resolve_login_password()`/`terminal.
resolve_target_password_prompt()` unchanged for the password itself (see
"Shared safe SSH password-prompt attribution" below for why no
telnet-specific attribution logic was needed). `_bootstrap_collect_iosxe()`
and `_bootstrap_collect_ios()` remain two separate, explicit collector
functions (each listing its own small set of commands) rather than one
parametrized collector — this project deliberately avoids a generalized
multi-vendor collection framework.

### Discovery disables terminal paging before collection

Discovery disables terminal pagination (`terminal length 0`) immediately
after successful login, before collecting any command output.
`_disable_terminal_paging(device_id, prompt_re)` is a small helper -- send
`terminal length 0`, wait for the device's own prompt to return, fail
closed (bounded `TerminalError`, converted to `DiscoveryError` with a
phase-specific message) if it doesn't -- called exactly once, immediately
after a successful login, by all three collectors
(`_bootstrap_collect()`/`_bootstrap_collect_iosxe()`/
`_bootstrap_collect_ios()`) before any other command. It is deliberately
*not* a pager state machine (no `--More--` detection/Space-key handling):
preventing the pager from ever activating is simpler and sufficient. Paging
is Discovery-only and session-local (a plain EXEC-mode command, never
entering configuration mode) -- managed `terminal_open()` never sends it,
and there is no global pager state; each device's paging-disable step is
fully independent, protected only by the existing per-device Discovery
bootstrap session lock (unchanged from the concurrency model above).

**Timeout semantics.** `terminal._wait_for_pattern()` -- the one shared
command-wait primitive used by every Discovery login/command and by
managed `terminal_open()`'s private authentication alike -- computes
`deadline = time.monotonic() + timeout` exactly once and loops `while
time.monotonic() < deadline`. This is a **fixed total deadline, not an
inactivity timeout**: new pane content arriving only ever unlocks whether a
match is considered at all (a stale-prompt-race guard against
`baseline_text`), it never recomputes or extends `deadline`. Proven with
deterministic tests (`tests/test_terminal_wait_timeout_semantics.py`, an
injectable fake monotonic clock/sleep -- no real 25-second waits) covering
a silent terminal, continuously-changing-but-never-matching output for the
whole window, and activity followed by silence: all three time out at the
same configured deadline, and a match that only becomes available *after*
the deadline is never seen, because the loop has already exited by then.
One honestly-acknowledged limitation: since this *is* a fixed total
deadline, a command whose valid output genuinely takes longer than the
configured timeout to fully arrive (independent of any pager) would still
time out — an inactivity-based command timeout would address this, and is
deliberately not implemented, to keep the pager fix narrowly scoped and
independently reviewable.

### Shared safe SSH password-prompt attribution

Both Discovery's bootstrap login and normal managed `terminal_open()`
need to answer the exact same kind of prompt safely: OpenSSH's own
client-side interactive password prompt, always exactly `"<user>@<host>'s
password: "` for whichever hop is currently authenticating (stable,
well-documented client text -- never the remote device's own banner/CLI).
This attribution logic lives once, in `terminal.resolve_target_password_
prompt(device_config, prompt_line)`, and is reused unchanged by both
callers -- never two independently-written password-prompt parsers:

- **Direct SSH** (no `jump_host_config`): unambiguous. The one password
  prompt that can ever appear is always the target device's own.
- **ProxyJump**: can show *two* separate password prompts in sequence
  (one per hop), and sending the wrong one to the wrong hop must never
  happen. The function reads the prompting hop's own address out of
  OpenSSH's prompt text and only answers when it confidently matches the
  target device's own address; a prompt that matches the jump host's
  address, or that cannot be confidently attributed to either hop, fails
  closed instead of guessing. The jump hop's own prompt is handled by a
  separate stage (`terminal._authenticate_jump_stage`, shared by managed
  `terminal_open()` and Discovery via `authenticate_bootstrap_jump_stage`):
  it answers only a prompt whose user and address equal the configured jump
  user and address, only when a jump password is configured, only once, and
  re-prompts fail closed. Without a configured jump password the jump prompt
  still fails closed. Verified with fakes only, not real OpenSSH.

**Telnet reuses this same function unchanged, with no telnet-specific code
at all.** Telnet has no client-side host-wrapping prompt text (unlike
OpenSSH's `"<user>@<host>'s password:"`), so on its own this function's
`SSH_HOP_PASSWORD_PROMPT_RE` attribution wouldn't apply -- but it doesn't
need to: the access-info schema's own jump-host validation requires
`transport: ssh` for any device that references a `jump_host`, so a telnet
device can structurally never have one. (Since then `telnet` + `jump-host` may be
committed; that case is handled by the tunnel flow below, which strips
`jump_host_config` before this function sees the Telnet prompts.) That means
`resolve_target_password_prompt()`'s very first check -- "no
`jump_host_config` -> unambiguous, answer with the target's own configured
password" -- already handles a telnet password prompt correctly, without
ever inspecting `prompt_line` at all in that case.

Discovery's `_resolve_login_password()` (in `discovery.py`) and managed
`terminal_open()`'s `_authenticate_managed_session()` (in `terminal.py`,
below) are each a thin, caller-specific wrapper around this one shared
function -- translating a rejected outcome into their own wording
(`DiscoveryError` vs. `TerminalError`), never re-implementing the
attribution rule itself.

### Privileged EXEC (enable) authentication

`terminal.run_privileged_exec_authentication()` is the one implementation, used by `open_device_terminal()` (new
sessions only) and by Discovery's `_login_ios_style()` (user EXEC prompt only). It runs only when
`enable_applicable()` (type `ios`/`iosxe` and a configured `enable_password`). State: `ENABLE_NOT_STARTED -> ENABLE_SENT
-> PASSWORD_SENT -> DONE | FAILED` (`EnableAttempt` also counts sends); state is set *before* each send so an unknown
send outcome is never retried. Each send is preceded by an `admit()` callback (Discovery's cancellation gate) and an
identity check of the pane (pane id + creation-time pid); the pane id itself is the send target. New output after the
`enable` / password is compared against the pane baseline; unknown baselines fail closed. After the password is
sent every observation first checks for an echo of the secret (fatal `CredentialEchoError`), then for the exact
`<host>#` prompt. Timeouts: 15 s per stage (the existing managed settle bound), 30 s for the whole authentication;
session cleanup is separate. Discovery has a per-run `_RunControl`: `cancel()` and `admit()` share one short lock, so
no credential send is admitted after a fatal error, the KeyboardInterrupt path included.

### Managed-terminal private authentication

`terminal.open_device_terminal()` completes target authentication itself,
for either transport, immediately after the managed session is created or
reused, using the resolved access-info's own private credential —
the credential belongs to Network Lab MCP, not the AI, so the AI never has
to be asked for it.

`terminal._authenticate_managed_session()` runs after the managed session
is created or reused, still inside the concurrency model's per-device
lock (so a concurrent `terminal_open(R1)` from two callers can never send
its password twice, while a different device continues to authenticate
fully in parallel), and dispatches by the device's own configured
transport: `_authenticate_managed_ssh_session()` for `ssh`,
`_authenticate_managed_telnet_session()` for `telnet`, nothing for any
other/unknown transport. Splitting by transport -- rather than one
function trying to recognize both vocabularies -- keeps SSH's
OpenSSH-specific prompt/failure text and Telnet's classic-IOS-style
prompt/failure text from leaking into each other.

- **Transport-level (SSH), not device-CLI-specific.** SSH recognizes only
  OpenSSH's own password prompt and a small, stable set of OpenSSH's own
  authentication-failure messages (`Permission denied`, `Authentication
  failed`, `Connection refused`, ...) -- never an IOS XR (or any other
  vendor) CLI prompt. This keeps it safe for every device type
  `terminal_open()` supports, and preserves "Claude reads the pane" for
  anything this cannot resolve on its own (a host-key confirmation prompt,
  a device-CLI-level interaction).
- **IOS XR over Telnet.** IOS XR prints `User Access Verification` and
  `Username:` before `Password:` and ends at `RP/<rack>/<slot>/CPU<n>:<host>#`
  (`terminal.IOSXR_PROMPT_RE`, shared with Discovery). Discovery's `_login()`
  answers `Username:` only when the transport is `telnet` (once, then the
  password once); over SSH an unexpected `Username:` is never answered. The
  managed Telnet login accepts the XR prompt as "login complete" only when the
  device `type` is `iosxr`. Verified against a real IOS XR lab device (Telnet).
- **Narrowly device-shaped (Telnet), by design.** Unlike SSH, Telnet has no
  client-side wrapping text to recognize generically -- login is a plain
  conversation with the device itself. This deliberately does not
  generalize into an interactive-login framework: it answers only an
  optional `Username:` prompt followed by `Password:` (the exact sequence
  Discovery's own `_login_ios_style()` already proved for classic-IOS-style
  lab devices), requires positively reaching the shared `IOS_STYLE_PROMPT_RE`
  exec-prompt shape to consider login complete (stricter than SSH's more
  lenient "anything else counts as progress" model), and recognizes a
  small, fixed set of classic-IOS-style login-failure text
  (`_TELNET_AUTH_FAILURE_RE`: "% Bad passwords", "% Login invalid",
  "Connection closed by foreign host"). Once the exec prompt is reached,
  authentication automation stops watching entirely -- never a persistent
  prompt-answering loop over the life of the session, and never
  enable/TACACS/OTP/MFA automation. `USERNAME_PROMPT_RE`/
  `IOS_STYLE_PROMPT_RE` live in `terminal.py` (Discovery's own names alias
  them) so managed Telnet auth and Discovery's own Telnet login share one
  definition, not two independently-maintained copies.
- **New vs. existing session.** A brand-new session's connection is still
  in flight, so this polls briefly (bounded) for a prompt/failure to first
  appear. An already-existing session's pane is already settled, so this
  takes exactly one immediate read-only capture -- if that does not show
  a password prompt right now (the ordinary case: already authenticated,
  or mid-command), nothing further happens at all: no send, no wait, no
  disturbance. This is what keeps an already-authenticated session fully
  idempotent, and also what lets a *pre-existing* session that happens to
  already be sitting at the password prompt (e.g. after an MCP server
  restart) get authenticated on the very next `terminal_open()`, with no
  need to manually destroy it first.
- **Sends the credential at most once.** If the same prompt reappears
  after one send (rejected), or an explicit failure message appears, or
  the wait after sending times out, authentication fails closed
  (`TerminalError`, always sanitized -- never includes the password or
  any other access-info content) -- never a retry loop.
- **Cleanup ownership.** If *this* `terminal_open()` call created a new
  session and authentication definitively fails, that now-unusable session
  is closed; a pre-existing session this call merely reused is never
  touched, even if authenticating it fails.
- **Credential boundary.** The password is read from the committed active
  access-info definition, passed through this one narrow call path, and
  sent only via `_send_secret_text()` — a dedicated tmux `load-buffer`
  (stdin) + `paste-buffer` primitive, never `tmux send-keys -l -- <secret>`,
  which would place the secret in that subprocess's own command-line
  arguments. The password never reaches any MCP tool result, any sanitized
  error, any log line (tmux's own pipe-pane transcript remains the only
  thing that might show a prompt or remote echo, exactly as it always
  could for any terminal content), or any process's argv. No
  module-global credential state is introduced; authentication context is
  local to each `terminal_open()` call.

## Topology discovery

```
committed active_access_info
    -> discovery._select_iosxr_targets() / _select_iosxe_targets() /
       _select_ios_targets() (type iosxr / iosxe / ios; host is skipped,
       not failed; nxos is skipped; unless zero targets of any kind remain)
    -> discovery._bootstrap_collect() (iosxr: login, _disable_terminal_
       paging(), `show version`, `show lldp neighbors`, `show cdp
       neighbors`, `show ipv4 interface brief` tolerantly) /
       _bootstrap_collect_iosxe() (iosxe: _login_ios_style(),
       _disable_terminal_paging(), `show version`, `show lldp
       neighbors`, `show cdp neighbors`, `show vrf` + `show ip interface
       brief` tolerantly) / _bootstrap_collect_ios() (ios: _login_ios_style(),
       _disable_terminal_paging(), `show version`, `show cdp neighbors`,
       `show vrf` + `show ip interface brief` tolerantly) -- paging
       disabled exactly once per session, immediately after login and
       before any other command; all logged persistently, see above
    -> discovery.parse_lldp_neighbors() / parse_cdp_neighbors()  (raw
       text -> NeighborObservation, tagged `source="lldp"`/`"cdp"`, never
       resolving identity itself)
    -> discovery.resolve_remote_identity()  (NeighborObservation.remote_
       device_id_raw -> logical device ID, or None -- fails closed on
       anything ambiguous; identical for either protocol)
    -> discovery.reconcile_links()  (resolved observations, mixed
       protocols -> ManagedLink list + LinkConflict list; the same link
       seen via both protocols dedupes to one, a same-interface
       cross-protocol disagreement is a conflict)
    -> discovery.parse_ipv4_interface_brief() / parse_ip_interface_brief()
       + parse_show_vrf()  (raw text -> {interface: (ipv4_or_None, vrf)};
       an L3ParseError skips just this device's enrichment, never the
       whole operation -- see "L3 interface enrichment" below)
    -> discovery.DiscoveryResult  (in-memory only)
    -> cli/config.py CliSession.apply_discovery_result()  (opens/creates
       the topology candidate via the *same* plan_topology_definition()/
       apply_topology_definition_plan() as a manually typed `topology
       <name>`, then merges the result into it with
       discovery.build_discovery_candidate() -- additive and
       non-destructive; a rebuild only after an explicit `no topology`)
```

`discover topology` (global configuration mode only): reads *committed*
`active_access_info` (never an uncommitted candidate selection) and runs three
logically separate responsibilities. **Device Registration** (`_plan_registration()`):
every device defined in the access-info is registered, in access-info order, by
ID and `type` only -- whatever its type, reachability or protocol support
(`jump_hosts` are not devices). **Device Discovery**: the `type: iosxr`,
`iosxe` and `ios` devices that have an address and a transport are collected in
parallel; any other device (`nxos`, `host`, no `type`, incomplete connection
information) is registered with discovery *not attempted*. **Link Discovery**:
LLDP/CDP observations of connected devices are reconciled into links. One
`DeviceOutcome` per device carries everything the run learned (connection,
identity, LLDP/CDP state and observations, L3 state and data, warnings); it is
internal and is never persisted into the topology. Nothing is written to the
candidate while workers run: all outcomes are aggregated first, then the
merged candidate is built, validated and installed in one step.

Failures are classified, never caught wholesale. A `DeviceCollectionError`
(raised by the collectors for a connection/login/timeout failure, a missing
username, a session that ended, or an SSH algorithm-negotiation failure before
any credential was sent) is a per-device *warning*; it carries the output of
every command that completed before the failure (`collected`), so a late
failure never discards earlier results, while the interrupted command's partial
output is never used. Every other `DiscoveryError` (host-key changed or
unverifiable, ambiguous credential target), `HostKeyChanged`, an unexpected
worker exception and `KeyboardInterrupt` propagate and fail the run closed --
there is no `except Exception`. Within a device, LLDP, CDP and L3 are
classified independently from their own completed commands, and a protocol
output the parsers reject (or a "not enabled" text that is not exactly the
expected one) leaves *that protocol* unusable (state `unknown`, a warning, no
observations) without affecting the other protocol or L3. On success it prints
the Device Discovery Summary, Topology Changes, warnings and (if any neighbor
could not be resolved to a managed device) an explicit "Unresolved neighbors"
section -- then enters topology configuration mode with the merged result as the
candidate, exactly like a manually typed `topology <name>`. It never commits
and never changes `active_topology` itself.

`discovery.py` owns every Discovery-specific behavior (bootstrap
connectivity reuses `terminal.py`'s primitives, but the login sequence,
command runner, parser, identity resolution, and reconciliation are all
here) and is the *only* module dedicated to Discovery; `cli/config.py`'s
`apply_discovery_result()` is the only candidate-mutation logic for it,
and it is a thin adapter onto the pre-existing topology candidate machinery
-- there is no separate Discovery datastore, history table, or schema.

### IOS XR: LLDP/CDP disabled

On IOS XR, both `show lldp neighbors` and `show cdp neighbors` are always
collected, so one protocol being disabled never prevents using the other.
Exactly two responses are recognized as *disabled*, and only when they are
the entire meaningful output (blank lines, the CLI timestamp line and a
bare prompt/command-echo line are ignored) of their own command:

    % LLDP is not enabled
    % CDP is not enabled

A disabled protocol yields zero observations plus a fixed-text warning
(`Device '<id>': LLDP is disabled; ...`, logical device name and protocol
only -- never raw device output). Disabled is not negative link evidence:
it never creates a conflict, and the existing one-sided-observation policy
is unchanged (another device observing a disabled device still yields a
link). Disabled-like text that is not exactly the expected message for its
command (the other protocol's message, extra lines, mixed with a table) is
a `DiscoveryError`, as is any other unrecognized LLDP output (unchanged).
New wording from other IOS XR versions must not be added without a real
output sample and a test. If no link is discovered and a disabled warning
exists, an extra warning says the candidate has devices but no links; the
candidate is still generated by the existing rules (devices are always
included, links may be empty) and committing it is a separate, unchanged
step. Warnings are ordered by target order, then LLDP before CDP.

Known limitation: the IOS XR CDP parser remains lenient (shared with IOS XE
and IOS): unrecognized CDP output yields zero CDP observations rather than
an error. This was already the case and is not changed here. IOS XE/IOS
behavior is untouched. The feature is CLI-only; MCP tools do not run
Discovery, so no MCP contract changed. A macOS real-lab run through an SSH jump server is summarized in [SECURITY.md](../SECURITY.md) section 11a; other platforms and failure patterns are not verified.

### Identity resolution is bounded and fails closed

`resolve_remote_identity()` matches a remote Device ID (from either
protocol -- the function never looks at `NeighborObservation.source`)
against an in-memory `{logical_device_id: observed_hostname}` map built
from each bootstrap session's own login prompt (the IOS XR prompt for
`iosxr` targets, `_login_ios_style()`'s shared exec prompt for `iosxe`/
`ios` targets), in this order, each step requiring a *unique* match or the
neighbor stays unresolved:

1. exact observed-hostname match
2. case-normalized exact match
3. short-name/FQDN-style alias match (the raw ID's segment before its
   first `.`, compared case-insensitively against each hostname --
   e.g. `LAB_R2.example` matches hostname `LAB_R2`; this is also the path a
   CDP-reported FQDN like `LAB-SW1.example.com` resolves through, exactly
   the same as an LLDP one)

There is no substring search, no fuzzy matching, and no inference from
the logical device ID itself (never `"R2" in device_id`). A neighbor that
resolves to more than one logical device at any step is treated exactly
like one that resolves to none -- unresolved, never guessed.

### Managed vs. unresolved neighbors, and where their evidence lives

A resolved neighbor that is also one of *this run's* selected IOS XR/IOS
XE/IOS targets becomes a candidate topology device/link. Everything else --
external routers/switches visible only via LLDP/CDP but not in the
selected access-info, or genuinely ambiguous -- is an **unresolved
neighbor**: never invented as a managed topology device, but not silently
dropped either. Its full raw evidence (remote Device ID, observing
device/interface, remote port, capability) is:

- rendered directly in that `discover topology` run's own CLI output
  (mandatory, not reducible to just a count), and
- separately, persistently recoverable afterwards from the observing
  device's own terminal log (`show logging <device-id> <log-file>`,
  since the original `show lldp neighbors`/`show cdp neighbors` output is
  right there).

Deliberately, there is **no third persistence layer** for this evidence:
no `show discover`/discovery-history command, and no unresolved-neighbor
record written into the committed topology YAML. Re-running `discover
topology` produces a fresh normalized result the same way every time.

### Link reconciliation (multi-protocol)

`reconcile_links()` first groups *all* resolved observations (LLDP and
CDP mixed together) by their own `(local_device_id, local_interface)` key
(never by a "canonical pair" derived from a claimed remote port, since the
two sides of a conflict may claim *different* remote ports for the same
local interface -- keying by each side's own dict entry is what correctly
prevents double-processing in that case). Within one local endpoint's own
group (which may hold one LLDP observation, one CDP observation, or
both):

- if every observation for that endpoint agrees on the same (remote
  device, remote interface), they collapse into a single candidate for
  that endpoint -- this is what makes the same physical link, seen via
  both protocols or reciprocally from both ends, become exactly one
  `ManagedLink` rather than two;
- if they disagree -- whether one says LLDP and the other CDP, or both
  are the same protocol producing incompatible rows -- that endpoint is a
  `LinkConflict` on its own (`endpoint_a == endpoint_b`, both sides of the
  conflict being the differing observations of *this one* local
  interface), and it is excluded from further reconciliation; every other
  endpoint is unaffected.

Only endpoints that survived that first pass (i.e. have one agreed-upon
candidate) go through the existing reciprocal check:

- if the *remote* endpoint has no observation of its own, the link is
  one-sided but still created (bidirectional discovery is not an absolute
  requirement);
- if it does, and it reciprocally agrees (claims the same original local
  device/interface back), the pair collapses into one `ManagedLink`;
- if it does, but disagrees (a different interface mapping), a
  `LinkConflict` is recorded instead (`endpoint_a != endpoint_b`, the
  original reciprocal-mismatch shape) -- the link is never silently
  created from either side's guess.

A link's identity is its unordered pair of `(device, interface)`
endpoints, so two parallel links between the same router pair on
different interfaces are never deduplicated together.

Interface names are compared by **identity**, never by spelling (see "Interface
identity and the Interface Type Registry" below): `Gi0/0/0/10`, CDP's `Gig 0/0/0/10`,
`TF1/1/3` and `Twe 1/1/3` (an IOS XE-owned port) are each one interface. Links are
oriented and sorted by identity, and the spelling shown for an endpoint is chosen
independently of observation order (a device's own spelling beats a neighbor's,
then the smallest space-free spelling that still re-resolves to the same identity).
An observation whose interface is not recognized is *deferred* (no link, a
diagnostic), but a deferred observation whose local interface is recognized still
counts as a claim on that endpoint: a different neighbor *device* is a conflict
whatever the remote port type.

### Interface identity and the Interface Type Registry

`interface_identity.py` is the single place that decides whether two interface
names are the same interface. It is pure (no I/O, no device access) and used by
Discovery (reconciliation, merge, L3 merge) and by the baseline-aware topology
checks.

- **Raw name**: what a device printed. Kept in the Discovery result and the
  terminal log, never in the topology YAML.
- **Identity** (`InterfaceIdentity(type_id, identifier)`): comparison only. Not
  shown, not sent to a device, not persisted. The identifier is kept as text
  (`1/1/3`, `0/0/0/3.100`); leading zeros are not stripped.
- **Display name**: the spelling stored in the topology. New names are space-free
  (`Twe1/1/3`) and are only used if they re-resolve to the same identity from the
  stored device `type` alone. Existing stored names (including ones with spaces)
  are never rewritten.
- **Recognition status**: `RECOGNIZED`, `UNKNOWN_TYPE`, `INVALID_FORMAT`,
  `AMBIGUOUS`. Only `RECOGNIZED` yields an identity; nothing is guessed, there is
  no prefix, fuzzy or learned matching, and the registry is never rewritten at
  runtime.

A name is split by a strict grammar into a type token and an identifier, then the
token is looked up by exact (case-insensitive) match. `Tw` and `Twe` can therefore
never be confused. `Ten` (IOS XE CDP short name, e.g. `Ten 1/1/1`) is an `OBSERVED`
alias of the 10GE type restricted to an IOS XE owner, based on a real device whose
LLDP (`Te1/1/1`) and CDP (`Ten 1/1/1`) entries named the same neighbor and remote
port; for IOS XR or an unknown owner it stays unknown/ambiguous. Aliases carry an evidence class (`DOCUMENTED`, `OBSERVED`,
`LEGACY`; unverified aliases are not in the active registry) and, where needed, an
*owner-OS* condition. The owner OS is used because it survives a save/reload (the
topology's device `type`); the observing OS, protocol and local/remote field are
recorded for diagnostics only. An owner-dependent alias with unknown owner is
`AMBIGUOUS`. The registry is validated at import (duplicate types, empty or
malformed aliases, overlapping conditions for one alias); an inconsistent registry
is an implementation error, never an `UNKNOWN_TYPE`.

Resolution order for a new link: unknown/invalid/ambiguous endpoints are deferred
with a warning and discovery continues; a new link that reuses an interface
(same identity) already stored with a different neighbor is a confirmed conflict
and fails the merge (candidate untouched); a new link whose endpoint shares a
device and interface *number* with a stored interface of unidentified type is an
*unresolved relationship* and is deferred (digits alone never establish identity).
Stored links are only ever matched, never changed. Existing alias-variant duplicates
are kept, reported ("Existing duplicate link detected") and never merged or
removed; an existing endpoint with several different neighbors blocks an automatic
merge until a person fixes the topology (`edit`).

**Baseline-aware validation.** Loading a topology stays as lenient as before (a
legacy alias duplicate loads). Changes are checked against the *committed* state of
the topology being changed (read fresh; empty for a new topology; never an
unaccepted candidate): per link identity a record count may not exceed what the
baseline had, and a conflicted endpoint may not gain a neighbor it did not have.
It runs when a Discovery result is merged (target = the discovery topology, not
necessarily the active one), when an edited candidate is installed, and at commit.

**L3 merge** uses the same identity: an observed interface is matched to the stored
interface of the same identity (stored spelling kept), a new interface that is
unknown/invalid/ambiguous is not registered (warning) unless that exact name is
already stored, and several stored interfaces with one identity, or contradictory
observations of one identity in one run, hold the update.

#### Extending the Interface Type Registry

Do not add a conversion to a parser or merge step; extend the registry and its tests.

1. Take the raw interface name, owner device and OS, observing device/OS, protocol
   and local/remote field from the *Interface Normalization Warnings* section.
2. Find evidence (Cisco documentation or a real observation) and classify it
   `DOCUMENTED` / `OBSERVED`; without evidence do not add the alias.
3. Decide the type: an existing `type_id` or a new `TypeEntry` (a new category member
   needs no code change elsewhere). Speed alone never merges two types.
4. Add the `Alias` in `interface_identity.REGISTRY`; restrict it with `os=` when it
   is only valid for an owner OS (the OS must be derivable from the stored device
   type). `validate_registry()` rejects overlaps; extend it, not the callers.
5. Add positive and negative tests (`tests/test_interface_identity_registry.py`),
   a reconciliation case, an L3 merge case, and a save/reload case showing the
   display name re-resolves.
6. Record the public evidence in the change; keep device names and addresses out.

### L3 interface enrichment

Additive topology context -- IPv4 address + VRF per interface, so Claude
can reason about questions like "check reachability from each router"
directly from `get_active_topology()` without first having to interact
with a device just to learn its addressing:

```
Discovery
   |
   +--> neighbor evidence (LLDP/CDP)
   |        |
   |        v
   |     links (connectivity)
   |
   +--> L3 interface evidence (show ipv4 interface brief /
   |     show ip interface brief + show vrf)
   |        |
   |        v
   |     interface attributes (ipv4_address, vrf)
   |
   v
topology candidate
```

Both enter the same topology candidate, but they answer different
questions: links are connectivity (who is physically/logically attached
to whom); IPv4/VRF are L3 context on an interface, independent of
whether that interface happens to also be a link endpoint. Neither is
ever derived from the other -- an IP address is never used to infer a
link, and a link is never used to fabricate an address.

Only a directly observed IPv4 address + VRF are stored -- deliberately
never a prefix length (no `/24`/`/30` inference from the address value,
no subnet calculation), and never operational state (`Up`/`Down`,
holdtime, counters): those interface-brief commands' Status/Protocol
columns are read only far enough to skip past them (see
`parse_ip_interface_brief()`'s own docstring on why a fixed token count
would be brittle against IOS's two-word `administratively down` status),
never persisted.

**Interface names in L3 data.** Classic IOS/IOS XE's `show vrf` and
`show ip interface brief` can report the *same* interface in different
abbreviated forms (e.g. `Gi0/0` vs `GigabitEthernet0/0`). To join the two
commands' output, `_canonicalize_interface_name()` -- now only a thin
compatibility wrapper over `interface_identity.legacy_long_name()` -- expands
the original legacy abbreviations to their long names exactly as before and
returns every other name unchanged; it is used for L3 *naming and joining*
only, never to decide whether two interfaces are the same. That decision
belongs to the Interface Type Registry (see "Interface identity and the
Interface Type Registry"): when L3 data is merged into the topology, each
observed interface is matched against the stored interfaces **by identity**
(stored spelling kept), so `Te0/0/0/3` and `TenGigE0/0/0/3` are one entry,
and an interface that is unknown, invalid or ambiguous is not registered
(a warning is shown) unless exactly that name is already stored.

**Management-address exclusion**: access-info is *how* MCP reaches a
device; topology is *what the network looks like* -- an observed
interface IPv4 address that exactly equals the selected access-info's own
connection address for that same device is deliberately never copied into
topology L3 data (`_build_device_interface_fields()`), regardless of
whether that interface also happens to be a link endpoint (the link
itself, if any, is completely unaffected by this exclusion).

**Fail-closed distinction, per device, per L3 source**: IOS XR's single
`show ipv4 interface brief` either parses (its own header recognized) or
that device's L3 observation is dropped; IOS XE/IOS require *both* `show vrf`
and `show ip interface brief` to parse -- one failing drops L3 for that whole
device rather than guessing every unlisted interface is `default` VRF. A parse
failure (`L3ParseError`) or an L3 command that never completed is a warning for
that device (status `Partial`); it never fails the run and never touches the
device's LLDP/CDP links. A recognized table with zero rows is a valid success.
L3 collection does not depend on LLDP/CDP: it runs and is used even when the
device has no usable neighbor protocol. In the default L2 run none of this
executes.

**L3 is merged, never rebuilt**: `fields["interfaces"]` is present only for an
`l3` run whose L3 output parsed. `build_discovery_candidate()` adds new
interfaces and updates the fields of a known one (matched by canonical
interface name, so `Gi0/0` and `GigabitEthernet0/0` are one interface). An
interface observed as `unassigned`, or excluded as a management address, is
represented by a `None` sentinel in the `DiscoveryResult` and is *ignored*: it
neither adds an entry nor blanks a stored value. An interface a run did not
report is kept, and an L2 run leaves existing L3 data alone.

### Topology candidate merge (additive, non-destructive)

`build_discovery_candidate(result, base)` merges the `DiscoveryResult` into
`base` (the open candidate, else the committed definition, else a new empty
one) and **never removes anything**: every device, link, interface, unknown
field and top-level key of `base` survives, including a device absent from the
access-info and links not observed this run (also after a valid "zero
neighbors" result, with a protocol disabled, or with a device unreachable).
New devices are added (sorted by ID), a missing `type` is filled in, new links
are appended in canonical endpoint order, and a known link is never duplicated
(link identity is the unordered pair of `(device, interface identity)`
endpoints, so LLDP/CDP duplicates, endpoint order and alias spellings such as
`Gi`/`GigabitEthernet` or `TF`/`Twe` collapse into one, while parallel links
between the same two devices on different interfaces stay separate; a stored
link keeps its own attributes and spelling, and a new link that is only
"possibly" the same as a stored one -- because the stored interface type is not
in the registry -- is deferred rather than guessed). Existing devices and links keep their order, so repeating a run
produces an identical candidate.

A contradiction is never resolved by overwriting: a device `type` that differs
from the stored one, or a newly observed link that claims an interface already
used by a *different* stored link, raises `DiscoveryError` ("Discovery
contradicts the existing topology ... Nothing was overwritten.") and the
candidate update is refused as a whole. A complete rebuild is therefore an
explicit user action: `no topology <name>` + `commit` (refused while the topology is
active in running-config), then `discover topology`; Discovery has no internal
delete and no `replace` option.

`topology_changes(before, after)` computes the Topology Changes block from the
topology as it was before the run and the final candidate (added / updated /
retained devices, added / retained links, L3 interface counts) and decides
"unchanged". `CliSession.apply_discovery_result()` builds the merged candidate,
validates it (`lab.validate_topology_data`), and only then installs it in one
assignment and returns the changes -- any earlier failure (including Ctrl-C,
which `_run_discover_topology()` turns into "% Discovery interrupted." with
nothing applied) leaves candidate, mode and tracking untouched. Nothing is
persisted before `commit`; `clear` restores the committed definition.

**Collection classification per device** (`_apply_neighbor_state()`): LLDP and
CDP are each `enabled` (a recognized table, an empty one included), `disabled`
(IOS XR: exact `% LLDP/CDP is not enabled`; IOS XE LLDP: `LLDP is not
enabled`; IOS/IOS XE CDP: the same exact text as IOS XR), `unsupported`, `na`
(classic IOS has no LLDP; unsupported device types), or `unknown` (could not be
confirmed). CDP is `unsupported` in exactly one measured case: a `type: iosxr`
device whose `show version` banner is an IOS XR **LNT** image (`Cisco IOS XR
Software, Version <v> LNT`) and whose `show cdp neighbors` output is only
`% Invalid input detected at '^' marker.` (the NCS540L has no CDP command).
`% Invalid input` is never treated as unsupported for any other OS, image or
command (LLDP included). A CDP table whose rows all fail to parse, unrecognized
output, or a malformed "not enabled" text leaves that protocol `unknown`/unusable
with a warning. A device is `Complete` only if it is connected, at least one
protocol is usable and it has no warning; `No usable neighbor discovery
protocol.` is a warning when both protocols are confirmed disabled, unsupported
or not applicable. After reconciliation, any conflict, any managed interface in
more than one link, or a managed link endpoint also seen facing an unmanaged
neighbor is fatal (the whole run is refused, nothing is applied).

### Dirty-candidate protection

`CliSession` keeps `_mutation_rev`, incremented by every manual candidate
mutation that actually changes something (device/jump-host field set/clear,
device add/remove, description, external edit, definition delete), and
`_discovery_baseline_rev`, set to it after Discovery merges into the candidate.
`check_discovery_allowed()` refuses to run when the target candidate is dirty
and the two differ -- even if the edit was reverted by hand -- and otherwise
defers to `can_switch_definition()` (a different dirty definition blocks it).
Re-running Discovery over a Discovery-only candidate is allowed. `clear`,
`commit`, a fresh load and leaving configure mode reset both counters. The
counters never affect `definition_dirty()`, which stays a pure value
comparison (net-zero semantics unchanged). The candidate lives only in the
CLI process, so the tracking state does too; the REPL is single-threaded and
Discovery's worker threads never touch the candidate, so no compare-and-swap
is needed.

Topology's own schema validation (`lab.validate_topology_interfaces()`)
keeps this bounded: only `ipv4_address` + `vrf`, both required non-empty
strings when an interface entry exists at all, `ipv4_address` checked as
a real IPv4 address (`ipaddress.IPv4Address`) -- no other field is
accepted. Existing topology files with no `interfaces` key anywhere remain
valid with zero migration. Because `lab.get_active_topology()` already
returns the whole validated topology mapping verbatim (it never filters
fields -- topology structurally cannot carry access-info's private fields
at all, see `validate_topology_no_access_fields()`), committed L3 data
appears through the exact same MCP-facing read Claude already uses with
zero changes to `lab.py`'s `get_active_topology()` or `mcp_server.py`. The
CLI's `render_topology_block()`/`render_topology_configuration_delta()`
(in `cli/main.py`) render this same `interfaces` data for `show
running-config topology`/`show configuration`/candidate review, following
the same read-only-review precedent already used for `links` -- there is no
structured CLI command to edit an interface's L3 fields directly (they are
Discovery/external-editor-populated data, reviewed but not hand-typed).

### Parallel per-device collection

`_bootstrap_collect()` for each device runs on a bounded
`concurrent.futures.ThreadPoolExecutor` (`DISCOVERY_MAX_WORKERS = 8`)
instead of a plain sequential loop:

```
R1 collect -----|
R2 collect -----|
R3 collect -----| concurrent, bounded by DISCOVERY_MAX_WORKERS
R4 collect -----|
                |
                v
     every future finished (success or failure)
                |
                v
     close every target's bootstrap session (unconditional cleanup,
     one outer step closes all of them, exactly as a sequential loop's
     own try/finally would)
                |
                v
     aggregate results in original target order, never completion
     order -- parsing/identity/reconciliation are unchanged and still
     run only after every device's result (or first failure) is known
```

Parallelism is device-level only: within one device, `_bootstrap_collect()`
/`_bootstrap_collect_iosxe()` themselves are strictly sequential (login,
then each command in order, in that device's own worker); IOS XR and IOS
XE targets are submitted to the *same* thread pool, just dispatched to
their own collector function. Workers are value-oriented -- each returns its
own collected dict; nothing here mutates a shared candidate, link list, or
conflict list from more than one thread. Aggregation and error attribution
are always by original target order, not by whichever thread happened to
finish first, so scheduler order can never change which device's result
lands where or which device's failure is the one reported.

## CLI control plane

The human configuration/control plane is an IOS XR-compatible CLI
(`network-lab`, `network_lab_mcp.cli`) that a human operator uses to create
and edit lab definitions and the running-config selection. It is a separate
process from the MCP server and never speaks the MCP stdio protocol.

```
Human Operator
    |
IOS XR-compatible CLI (network-lab)
    |
Candidate configuration (memory-only):
  - running-config candidate (settings_candidate)
  - at most one open definition candidate
    (topology | access-info | scenario | reference)
    |
commit
    |
Committed lab YAML:
  lab/settings.yaml, lab/topologies/*.yaml,
  lab/access-info/*.yaml, lab/scenarios/*.yaml,
  lab/references/*.yaml
    |
Network Lab MCP  ->  Claude Code
```

The CLI is a configuration/control plane, not a network-engineering
reasoning engine: it creates/edits *definitions* and the *running-config
selection*, never operates on network devices itself, and never decides
what Claude Code should do with a topology once committed. See
[cli_reference.md](cli_reference.md) for the full command reference.

### Commit validation scope

`commit` separates *what is being saved* from *the health of the rest of
the environment*, in two independent stages:

- **Stage A -- changed-object strict validation.** The definition being
  created/edited always goes through its formal validator (schema, device
  types, jump-host references, ...). A defect in the changed definition is
  never excused because it already existed. A pending deletion is not
  content-validated; its effect is checked in stage B.
- **Stage B -- baseline/candidate comparison.** Running-config selection
  findings ("selected X does not exist") are computed for the committed
  baseline (settings on disk vs. definitions on disk) and for the effective
  candidate (candidate settings vs. definitions after this commit applies,
  including a pending deletion or a definition created in the same commit).
  A finding's identity is `(source kind, source name, source field, target
  kind, target name)` with an occurrence count; list position is not part
  of it. A finding that is **new or whose count grew** fails the commit; an
  **unchanged** one is a warning; a **resolved** one simply disappears.

A warning never blocks the save, never rewrites unrelated files, and never
repairs the existing defect. The existing fail-closed invariant that
running-config must select an active topology and scenario is unchanged.
Dependencies are limited to the current data model: running-config
selections (and a definition's own internal references, covered by stage A).

```mermaid
flowchart TD
    A[commit requested] --> B{candidate dirty?}
    B -- no --> N[No changes to commit.]
    B -- yes --> C[Stage A: strictly validate changed definition]
    C --> D[Stage B: compare baseline vs effective candidate findings]
    D --> E{stage A error, or new / worsened finding?}
    E -- yes --> F[FAILED: nothing written, candidate kept]
    E -- no --> G[Write definition, then settings if changed]
    G -- I/O error --> F2[Commit failed message: candidate kept]
    G --> H{persistent findings?}
    H -- no --> S[SUCCESS]
    H -- yes --> W[SUCCESS_WITH_WARNING]
```

**Persistence -- guaranteed.** Each file is written with temp file +
`os.replace` (atomic per file); validation failure writes nothing and keeps
the candidate; an I/O failure during `commit` prints `% Commit failed: could
not write configuration (<ErrorClass>)` (no raw exception text), never
`Commit complete.`, and keeps the session and candidate.

**Persistence -- observed (fault-injection tests).** For a *deletion*
(`no <kind> <name>` committed together with the matching running-config
deselection/switch) `settings.yaml` is written first and the definition file
deleted second, after an up-front deletability check: a failure in between
leaves an unreferenced file (retry finishes the delete), never a persisted
selection of a deleted definition (`tests/test_reference_cli_consistency.py`).
For a create/edit, the definition file is written before `settings.yaml`. If the definition write fails, nothing
changed. If `settings.yaml` then fails (function-level or `os.replace`
failure), the definition stays saved, `settings.yaml` keeps its old
content (the new definition is simply not yet selected, so no new broken
reference is created), and the candidate keeps only the pending selection.
Retrying `commit` rewrites only `settings.yaml` (the saved definition is
not rewritten) and reports `settings_written` without claiming the
definition was committed again. A failed `os.replace` may leave a stray
`<name>.yaml.tmp` that is not read as a definition and is replaced on the
next successful write of the same file.

**Known limitations.** The two writes are not one transaction (the
intermediate state above is consistent but not rolled back). No
external-modification conflict detection exists (no hash, mtime, or lock).

### Two independent candidate scopes

- **Running-config candidate** (`settings_candidate`): a snapshot of
  `lab/settings.yaml`, mutated only from `running` mode
  (`topology`/`scenario`/`reference`/`no reference`). A settings-only change
  never blocks opening or switching a definition, and vice versa.
- **Definition candidate** (`definition_kind` / `definition_name` /
  `definition_original` / `definition_candidate`): at most one of
  `topology`, `access_info`, `scenario`, or `reference` at a time. Opening a
  *different* definition while the current one is dirty is blocked
  (`can_switch_definition()`), the same caution the topology-switch guard
  originally applied, generalized to all four kinds.

`commit()` validates both scopes, writes any dirty definition file(s)
first, then `lab/settings.yaml` last — a running-config selection may name a
definition that was only just created or edited in the very same commit,
and that definition must already exist on disk by the time the selection
referencing it is written.

A nested submode (a topology/access-info device, or an access-info jump
host) is only a context pointer (`current_device_name` /
`current_jump_host_name`) into that one owning definition candidate — it
never becomes, or is backed by, a second independent candidate. Entering
`device R4` from an existing access-info definition adds `R4` to the
*same* `definition_candidate["devices"]` dict that already holds every
other committed device; `commit` issued from inside `R4`'s own submode
persists that whole dict, siblings included, never a scoped fragment.
`show`/`show configuration` inside a submode *is* scoped to just that one
object (see cli_reference.md), but that is a rendering choice only — it
must never be read as "this is the only object in the candidate," and it
is never commit's source of truth (commit reads `definition_candidate`
directly, never a renderer's output).

### Symmetric definition deletion

`no <kind> <name>` (global configuration only; `<kind>` is
`access-info`/`topology`/`scenario`/`reference`) extends the single
`definition_candidate` slot above with a prospective-absence
representation, rather than adding a second, independent
"deletion set" data structure: `definition_kind`/`definition_name`/
`definition_original` stay set to the real committed definition being
removed, while `definition_candidate` itself becomes `None`
(`CliSession.remove_definition(kind, name)`, behind one method shared by
all four kinds — `remove_topology_definition()` is now a one-line wrapper
kept for its existing callers/tests). `definition_dirty()` treats this as
always dirty (a real committed original always differs from eventual
absence). All four kinds already shared this one candidate slot, so this
was already a stronger invariant than "one topology candidate" -- at most
one dirty *definition of any kind* per configure session -- and deletion of
any kind participates in exactly that same existing rule with no widening.

This minimal representation change means every existing mechanism
already does the right thing with no further changes:

- `_enter_definition()`'s existing reload guard only skips reloading when
  `definition_candidate is not None` -- so re-entering the *same*
  topology (`topology <name>`) while it is pending deletion naturally
  fails that guard and reloads fresh from disk, restoring the original
  candidate and cancelling the deletion, for free.
- `clear()`'s existing "restore from `definition_original`" branch
  (`self.definition_candidate = copy.deepcopy(self.definition_original)`)
  cancels a pending deletion the same way, with no special-casing.
- `can_switch_definition()` needed no changes at all: since deletion
  makes `definition_dirty()` True, attempting to edit or delete a
  *different* definition of any kind while a deletion is pending is
  already rejected by the pre-existing guard, and the existing "same
  identity is always allowed" check
  (`(self.definition_kind, self.definition_name) == (kind, name)`)
  already permits every same-definition transition (edit -> delete,
  delete -> restore, delete -> restore -> edit) for every kind.
- Deleting a definition that was only ever a brand-new, never-committed
  candidate (`definition_original is None`) is instead a net-zero
  cancellation: the whole candidate slot is discarded outright (the same
  case `clear()` already handles for a never-committed definition),
  since there is nothing real to mark absent.

`_render_configuration_delta()` (cli/main.py) renders a `None` candidate
alongside a non-`None` `original` as a single `no <kind> <name>` line
(never the per-field diff the other renderers produce -- for access-info,
deliberately never re-rendering that definition's own stored credentials),
and `commit()` (cli/config.py) has a parallel deletion path per kind: skip
the normal per-kind validator (there is nothing to validate), reject the
commit if the definition being deleted is still *effectively* (candidate,
not already-committed) referenced by running-config -- `active_access_info`
(optional), `active_topology` (mandatory), `active_scenario` (mandatory),
or present in `active_references` (a list) -- so a combined commit that
also switches the active selection to something else in the same
transaction is correctly allowed, generalized behind one small
`_existence_error()` closure rather than four hand-written checks.
Deletion itself dispatches through `_DEFINITION_DELETERS[kind]`
(`lab.delete_topology` / `delete_access_info` / `delete_scenario` /
`delete_reference`), each requiring an exact match against that kind's own
`list_*_names()` and a non-symlink, path-confined regular file
(`lab._stored_definition_is_deletable()`, one small shared primitive
behind four still-distinct named functions -- not a generic definition
framework), mirroring the discipline already used for terminal log
deletion (`terminal.py`). No cascade: no other definition, running-config
field, terminal session, or Discovery state is ever touched by a
definition deletion.

There is no real cross-definition reference to an access-info, scenario,
or reference definition by name anywhere else in the schema (scenario/
reference are open-ended YAML documents with no fixed cross-reference
fields; access-info is keyed by device name, never by another
definition's name) -- the only real references anywhere are
running-config's own four selection fields, handled above. `config-running`
mode has no `no topology` command at all (only `no access-info` and `no
reference <name>`), since `active_topology` (like `active_scenario`) is a
mandatory field with no safe "unset" value. An unselected *candidate* is still
reachable (`no <name>` in the Common submode; `commit` rejects it), and
`show configuration` renders it as a `topology`/`scenario` block that names the
committed selection -- the renderer emits text in the grammar of the context it
is taken from (Global wraps the whole running delta in `running-config`), so
Global/Running output replays into a Fresh Session. The name-less Common submodes render a kind-scoped delta in their own `<name>`/`no <name>` grammar (replay stays in the submode); description edits render through the named submode (`<kind> <name>`/`description`/`exit`); topology's definition modes close with the structural `!` like access-info's. Scenario/reference definition bodies have no CLI grammar and stay display-only (see "Replay guarantees" in cli_reference.md).

### Command grammar as the single source of truth

`cli/grammar.py` builds one trie per CLI mode (EXEC, global, running-config,
topology + its nested device submode, access-info + its nested device
submode, scenario, reference) out of fixed keywords and argument slots.
Parsing, unique fixed-keyword abbreviation, Tab/Ctrl-I completion,
context-sensitive `?` help (including the `<cr>` marker and "select or
create" identifier help — existing candidates plus a creation hint),
dynamic candidate lookup, and invalid/incomplete/ambiguous command reporting
all walk that same trie — there is no separate parser table, completion
table, or help table to drift out of sync.

Dynamic completion (topology/scenario/reference/access-info/device names,
and the `ssh`/`telnet` transport and `device.type` enums) is supplied by
small, pure provider functions of the shape `provider(context, prefix) ->
candidates`. `context` is a read-only `grammar.CliContext` snapshot that
`cli/main.py` builds fresh from the live `cli/config.CliSession` before
every parse/completion/help call. `cli/grammar.py` never imports
`cli/config.py` and owns no mutable session state itself, so there is no
grammar/config circular dependency, and completion/help can never mutate
the candidate. It does import `network_lab_mcp.lab` for the `device.type`
enum SSOT (`DEVICE_TYPES` / `normalize_device_type()`), a one-directional
dependency that introduces no cycle.

### Fixed-keyword vs. object-identifier case semantics

Fixed CLI keywords (`configure`, `topology`, `transport`, ...) are matched
case-insensitively, mirroring IOS XR. Object identifiers — topology,
scenario, reference, access-info, and device names — are matched
case-sensitively and are never abbreviated or case-folded, because they are
user-provided/stored names, not grammar keywords. Dynamic completion for
identifiers preserves and matches on exact stored case (`R1`/`R2` completing
`device R`, but not `device r`).

### Case-only topology-name collision safeguard

`topology <name>` (in global configuration mode) can both select an
existing topology definition and implicitly create a new one, so a
differently-cased near-duplicate (`SRv6_Lab` vs. an existing `srv6_lab`) is
a real hazard: silently opening the existing one would ignore the
operator's exact input, and silently creating a new one would produce a
confusing, hard-to-notice second topology. `cli/config.find_case_only_collision()`
is a narrow check — case-only equality, nothing fuzzier — that, when
triggered, requires explicit `yes`/`no` confirmation before a distinct
topology candidate is created. Declining is a true no-op; confirming
preserves the exact entered case. This is a CLI-side creation-safety check,
not a replacement for the schema validator below.

Name identity is decided by `lab.py`, not by `Path.exists()`: the requested
`<name>.yaml` is compared with the real directory entry names
(`os.scandir`) and classified `exact`, `alias` (the filesystem resolves it
to a differently spelled entry, e.g. case-insensitive APFS), `absent` or
`invalid`. An alias is never read, overwritten or deleted, and a case-only
creation that the filesystem cannot hold is refused before the confirmation
prompt. Creation of a new definition publishes a finished temp file with
`os.link()` (fails instead of replacing); updating an existing exact file
uses the atomic replace. `os.replace()` cannot be made conditional, so
concurrent modification by another process between check and replace is not
detected; the CLI is the single writer. No probe file is written to detect
filesystem behavior.

### Validator reuse

`cli/config.py` does not maintain its own topology/access-info/device-type
validation rules. `network_lab_mcp.lab.validate_topology_data()` (built on
`validate_topology_device_names()`, the topology-no-access-fields check, and
the shared `device.type` enum) and `lab.validate_access_info_data()` are the
single validation primitives used by both the MCP/CLI load paths and the
CLI commit path alike.

### Minimal, targeted persistence

`commit()` validates the whole candidate first (zero disk writes on
failure), then writes only the YAML files whose *scope* was actually dirty,
definition file(s) before `lab/settings.yaml`: an unchanged definition that
was merely opened is never rewritten, a running-config-only change never
touches definition YAML, and a fully clean commit writes nothing. Writes are
atomic (write to a sibling `.tmp` file, flush, `os.replace()`).

`commit()` itself never changes `cli/config.CliSession.mode` — `cli/main.py`
never sets it after a `_do_commit()` call, success or no-op. Navigating
between modes is `root` (jump straight to global configuration mode from
any nested submode, preserving candidate state, driven by
`CliSession.go_to_global()`), `exit` (exactly one level up, via the
`_EXIT_PARENT_MODE` table below), and `end` (a guarded jump to EXEC,
`overall_dirty`-gated) — none of which ever commits or clears.
`cli/config._EXIT_PARENT_MODE` is the single source of truth for "exit"'s
per-mode destination; `cli/main.py`'s generic `h_exit()` handler reads it
instead of hard-coding one function per mode.

### External YAML editor (topology / scenario / reference)

`cli/editor.py` resolves an external editor ($VISUAL, then $EDITOR, then a
`vim` fallback with just enough options to make an unfamiliar YAML file
legible — those decorative options are never added when the operator chose
their own editor). Separately, whichever editor is resolved gets Vim's
paste mode (`-c "set paste"`) appended if, and only if, its executable is
positively confirmed to be real Vim (never guessed from a `vim`/`vi`/`nvim`
name alone, never added to Neovim, and coexisting with any `-c` option the
operator already supplied) — see `editor._is_confirmed_vim()`'s own
docstring for the exact, subprocess-free detection rule. UTF-8 Safe Editor Launch (`cli/utf8_locale.py`) runs first: a copy of the
environment is verified by an isolated Python child using libc
`setlocale(LC_ALL, "")` + `CODESET` (fixed cwd `/`, stdin `/dev/null`, fixed
ASCII success token, 3 s per check / 10 s total) and, when it is not UTF-8,
`LC_ALL` is set to a verified UTF-8 locale in that copy only, then verified
again; if that is impossible the editor is not launched. The parent's
environment is never changed. It then opens the
current definition candidate in a secure, unique `.yaml` temporary file
(never the committed file itself), and on a clean editor exit parses and
minimally validates the result (valid YAML, root is a mapping) before
installing it as the new candidate through the same
`replace_definition_candidate()` -> per-kind SSOT validator path `commit()`
uses. A non-zero editor exit, invalid YAML, or a non-mapping root leaves the
candidate untouched and reports a safe error (no raw editor content, no
credentials). The temporary file is always removed, on every path including
exceptions. In topology mode only, the temp file is rendered by
`editor.dump_topology_for_edit()` (one-line flow mapping per `links` entry,
blank line between top-level sections); this is display-only and the
committed-file serializer is unchanged. access-info does not offer `edit` — its private fields stay on
the structured CLI path (see "Password display policy" in
[cli_reference.md](cli_reference.md#password-display-policy) for how those fields are rendered).

## Security boundaries

### Committed-only MCP boundary

The MCP server never reads candidate configuration. `get_active_topology()`
and `get_execution_instructions()` only ever read `lab/settings.yaml` and
whatever it currently references on disk — exactly the same files a
successful `commit()` writes to. `terminal_open()` additionally reads
`lab/access-info/*.yaml`, but only ever the committed files, never a
candidate. There is no shared in-memory state, cache, temp file, or extra
MCP tool bridging the CLI process and the MCP server process; the boundary
is the committed YAML on disk, and the reload-on-every-call policy above
means a successful commit is visible to Claude Code on the very next tool
call, with no MCP server restart.

### Credential boundary summary

The full detail lives in README.md's ["Security and operational boundaries"](../README.md#security-and-operational-boundaries)
and in "Device access resolution"/"Managed-terminal private authentication"
above; in one place, the properties that hold everywhere in this project:

- access-info (credentials) is never returned by any MCP tool.
- A credential is never placed in any process's command-line arguments —
  `_send_secret_text()` uses a tmux buffer over stdin, never `send-keys -l`.
- Network Lab MCP does not intentionally place a credential in its own tool
  results, exceptions, `%`-prefixed error messages, or application-side log
  lines, with one deliberate, narrow exception: the human CLI's own
  explicit local `show`/`show configuration`/`show running-config` display
  of an access-info device/jump host shows `password` in clear text (this
  is a lab tool, not a secret manager) — never reachable through MCP, Tab/`?`
  completion, or command history.
- Discovery's private bootstrap sessions and managed `terminal_open()`
  sessions share one credential-sending primitive and one password-prompt
  attribution function (see above), rather than two independently written
  paths that could drift apart.
- None of this sanitizes terminal content. The persistent terminal logs are
  raw transcripts of the remote session: Network Lab MCP does not redact device
  output, and anything the remote side prints or echoes can appear there. Terminal
  output and logs are potentially sensitive and are not guaranteed to be
  free of secrets (see [SECURITY.md](../SECURITY.md)).

### Managed sessions vs. the active topology

See [MCP interface](#managed-sessions-vs-the-active-topology) above — this
is the one place `terminal_send()`/`terminal_read()` enforce a boundary
that `terminal_list()`/`terminal_close()` deliberately do not.

## Persistence and lifecycle

### Installation model and lab root ownership

Two installation modes are supported, and every process resolves exactly one execution context at start
(`execution_context.py`), in this order: an explicit `NETWORK_LAB_HOME` data root; the verified editable installation of
a Source Checkout, which owns its own `lab/` and `logs/` and keeps the historical tmux socket; otherwise the default
data root `~/.network-lab/` of a regular (for example pipx) installation, which holds `lab/` and `state/`.
`network_lab_mcp.lab.find_lab_root()` returns the lab root of that context. It never depends on the current working
directory of the process that launched the MCP server: Claude Code is normally started from an unrelated task
workspace. Ambiguous or invalid input stops with an error and no other environment is substituted. Installation,
initialization, data locations and command links are described in [installation.md](installation.md).

### tmux persistence

Terminal sessions live in tmux, independent of the MCP server process. The
server does not create a session registry of its own, and it never destroys
a tmux session on exit. A restarted MCP server rediscovers and reuses any
existing managed session instead of creating a duplicate — including one
already sitting at a login prompt from before the restart, which the next
`terminal_open()` may safely resume and complete authentication for.

### Test isolation

The test suite never touches the real, production `network-lab-mcp` tmux
socket: a session-scoped autouse fixture redirects `terminal.TMUX_SOCKET_NAME`
to a per-test-run socket name for the duration of the suite, and tears that
socket's server down afterward. Tests that must exercise the real production
socket name directly (proving it is left untouched) do so explicitly via a
dedicated fixture, never by accident. This means an engineer's own real,
already-open managed sessions are never listed, read, or closed by an
ordinary `pytest` run.

## Current scope and deliberate exclusions

To keep the MCP layer thin and the scope tight, this repository
deliberately excludes:

- NX-OS discovery, SNMP/NETCONF/RESTCONF discovery, and a generic
  discovery/plugin framework — Discovery implements only IOS XR/IOS XE
  (LLDP + CDP) and classic IOS (CDP only).
- `discover topology` automatically
  committing or selecting `active_topology`, and a discovery-history
  subsystem (`show discover`/a discovery database).
- An HTTP MCP server, containerization, or an MCP-owned runtime/session
  database.
- A public local-shell transport (local processes are used only inside the
  internal validation helpers described above).
- External-editor support for access-info (structured CLI editing only).
- Multi-hop SSH jump chains: a jump host cannot itself reference another
  jump host; single-hop OpenSSH ProxyJump only.
- A shell-hop automation/state machine for ProxyJump: OpenSSH's own
  `ProxyCommand ... -W` child is used directly, so there is nothing to automate.
- A generic cross-file consistency framework: the topology/access-info
  `device.type` check is a narrow, single-purpose comparison at resolution
  time, not a general validation framework.
- A persistent candidate journal or crash-recovery database: candidate
  configuration is memory-only and intentionally does not survive an abrupt
  CLI process termination (SIGKILL, crash, terminal destruction). Normal
  exit paths (`root`, `exit`, `end`, `clear`, Ctrl-D) never lose a candidate
  unexpectedly; that guarantee does not extend to a killed process.

These are deliberate boundaries, not unfinished work — each one keeps a
specific part of the system narrow and easy to reason about (see the goals
above). None of them is currently on a roadmap; if one is ever revisited,
it will be because a concrete need justifies the added complexity, not
because it was merely deferred.


### Name-less running selection submodes (access-info, topology, scenario, reference)

`config-running-<kind>` (internal modes `running_<kind>_common`, listed in `cfgmod.RUNNING_COMMON_MODES`, built by `cli/grammar.py::_build_running_common_root(kind)` and wired by `main.py::_register_running_common_handlers(kind)`) are selection-only submodes entered by the bare keyword under `config-running`. Selection calls `select_access_info` / `select_topology` / `set_scenario` / `select_reference_idempotent` and unselection `clear_access_info_selection` / `clear_topology_selection` / `clear_scenario_selection` / `remove_reference` -- the same `settings_candidate` mutations as the parent/named commands; a topology/scenario candidate may be unselected but `commit()`'s existing "missing a valid active topology/scenario" validation rejects it. The text below describes the access-info case; the others are identical apart from the selection method. It reuses `CliSession.select_access_info()` (the same Selection `access-info <name>` performs before entering its named submode) and the existing `settings_candidate` / dirty tracking; no new state, and it is intentionally not in `RUNNING_ENTRY_MODES`, so no description handler can reach it (`description` is not in its grammar; its `no <name>` is a selection removal handled by `h_running_access_info_common_no`, which exact-matches the candidate selection and then calls the same `h_running_access_info_remove` as `config-running# no access-info`; Help/Tab names come from `CliContext.candidate_access_info_names`, rebuilt from the candidate on every call). Fixed keywords take precedence over definition names (`_match_literal`: case-insensitive, unique-prefix); same-named definitions stay selectable through `access-info <name>`. In pasted blocks, `!` exits `running` / this submode only after a command that ran inside the section (`execute_input_block`). Provisional: only access-info has it.


## SSH ProxyJump jump-server login and the Telnet-via-jump guard

`_build_transport_command` is the single builder of ssh/telnet argv. It
validates address/port/username (`connection_safety.py`), emits the jump hop as
one `-o ProxyCommand=` argv element (shell-quoted child, no credentials), always
adds `StrictHostKeyChecking=yes`/`UpdateHostKeys=no`/`ControlMaster=no`/`ControlPath=none` and the product + user `UserKnownHostsFile` to both hops, and refuses telnet + jump host with
`telnet via jump host is not enabled`. Managed ssh login runs two stages
(jump hop, then target), each answered at most once, with prompt attribution
by user and address and a pre-send pane re-check. `tunnel_safety.py` holds
the Telnet-tunnel helpers (client pinning, loopback port, lsof-F ownership proofs) used by
`terminal._open_telnet_via_jump`, which builds the tunnel and device sessions described in SECURITY.md.
`_build_transport_command` itself still refuses telnet + jump host: only the tunnel flow may open it.


## SSH host-key management (lab TOFU; human-only replacement)

**Modules.** `hostkey_tofu.py` (first-use registration; the only host-key module `terminal.py` imports), `hostkey_flow.py` (Discovery `Coordinator`, replacement review; human CLI and Discovery only), `hostkey_store.py` (known_hosts classification, lock, backup, single-host removal), `hostkey_approval.py` (`/dev/tty` channel, in-memory approvals). A test asserts that `hostkey_tofu` contains no removal, backup, approval or TTY code and that MCP/terminal code cannot reach the others.

**Pre-register, then strict connect.** For each hop of a device (`hops_for`: jump first, then target; for Telnet over a jump only the jump), derived only from the access-info device config:
1. `classify` consults the product known_hosts, the user's known_hosts and the global file with `ssh-keygen -F` (pinned binary). Any entry = registered (no probe). An unreadable/symlinked/unsupported file = `UNDETERMINED` -> fail closed.
2. Unknown -> under the product lock (`KnownHostsLock`: in-process lock + `flock` on a dedicated lock file in a `locks` directory next to the product file, waiting up to 90 s) the state is re-checked, then **one probe**: `build_probe_command` = the OpenSSH client, `-N -T`, dummy user `nlm-hostkey-probe`, `StrictHostKeyChecking=accept-new`, `UserKnownHostsFile=<temporary file>`, every authentication method but `none` off, `IdentityAgent=none`, `BatchMode=yes`, `ControlMaster=no`, `ControlPath=none`, `ControlPersist=no`, `HashKnownHosts=no`, `CheckHostIP=no`, `VerifyHostKeyDNS=no`, `UpdateHostKeys=no`, `SessionType=none`, `PermitLocalCommand=no`, `ConnectTimeout`, `LogLevel=VERBOSE`. It runs on a pty (a jump password prompt must be answerable) with an overall deadline; success is judged from the temporary file after the process was ended, never from the exit status. `read_probe_file` accepts exactly one complete, unhashed entry for the expected identifier with a supported type, a consistent blob, and a fingerprint cross-checked with `ssh-keygen -l`. An `Authenticated to <host>` line on the probe or a confirmation prompt aborts it. The temporary directory and the process are always cleaned up.
3. `append_entry` writes one line (`O_APPEND`, `O_NOFOLLOW`, single write, `fsync` of file and directory; directory `0700`, file `0600`, owner/type/symlink checks) and `verify_registered` re-reads through `ssh-keygen -F` and compares type and fingerprint with the probed key. Only then is the hop `TRUSTED`.
4. Credential-carrying connections: `strict_opts` = `StrictHostKeyChecking=yes`, `UserKnownHostsFile="<product>" "<user>"`, `UpdateHostKeys=no`, `CheckHostIP=no`, `VerifyHostKeyDNS=no`, `ControlMaster=no`, `ControlPath=none`, `ControlPersist=no` on **every** hop.

**Where TOFU runs.** `terminal.open_device_terminal` calls `_ensure_host_keys` (-> `hostkey_tofu.ensure_trusted`) before it builds the transport command or touches tmux, so a failure starts no session. Discovery: the CLI always creates a `Coordinator` (with the `/dev/tty` channel only if one exists) and `Coordinator.prepare` registers unknown hops serially before the collector threads start.

**Per-hop options.** `-J` does not propagate command-line `-o StrictHostKeyChecking` to the jump hop (observed with OpenSSH 10.3). The jump hop is a structured `-o ProxyCommand=<ssh> <hop options> -W %h:%p ...`. For a target probe the child is the real, strict, authenticating jump hop (real user); only the probed hop gets the dummy user and the no-authentication options. The jump password path is unchanged (attribution, send-once, budget `min(40, 2 x devices behind a password jump host + 6)`; probes happen only for unregistered hops).

**Changed or other-type key.** OpenSSH reports both as "Host key ... has changed" under strict checking. Discovery turns that into `HostKeyChanged`; `Coordinator.recover_changed` (human CLI only) probes the new key into a temporary file, classifies `HOST_KEY_CHANGED` vs `KEY_TYPE_MISMATCH`, shows old/new fingerprints and asks through `confirm_replace` on `/dev/tty` (flush, exact `yes`, default No). On yes: signature re-check, backup, `ssh-keygen -R` of exactly that host (`remove_host` refuses shared/pattern/marker entries), `.old` removal and mode check, append, re-read; on failure the removed lines are appended back. Only the product file is ever edited; for trusted keys in other files the CLI prints a manual instruction.

**State machines.** `HostKeyState` (PENDING, REGISTERED_UNVERIFIED, VERIFIED, APPROVED, TRUSTED, FAILED) and `AuthState` per hop; `Hop.advance_auth` refuses authentication unless the hop is trusted.

**Logging.** `log_event` appends JSON lines to `logs/hostkey-tofu.log` (`0600`); never credentials or key blobs.

**Test isolation (Stage 0).** `ssh_isolation.py` provides a typed `SshRuntime` that tests install through a private import-only hook (`product_known_hosts` is a sandbox path next to the stand-in user `known_hosts`). Every `ssh`, `ssh-keygen` and `sshd` is started through a forced wrapper that validates argv and the generated config against allow-lists, rebuilds the environment, and execs the pinned binary. Security-relevant `-o` options are accepted only with their safe values (`StrictHostKeyChecking` only `yes`/`accept-new`, `ControlMaster=no`, `ControlPath=none`, `SessionType=none`, `PermitLocalCommand=no`, authentication options only in their disabling form, `UserKnownHostsFile` one or more quoted sandbox paths), and a ProxyCommand child is validated with the same policy. An autouse test fixture makes the managed-terminal TOFU hook a no-op unless an isolated runtime is installed, so unit tests never open a real connection.
