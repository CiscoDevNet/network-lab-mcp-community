# Installation, Data Management and Lifecycle

This document describes how Network Lab MCP is installed, where it keeps its data, how several installations coexist,
and how to upgrade and remove it.

Network Lab MCP is published on [PyPI](https://pypi.org/project/network-lab-mcp/). Installing from PyPI with `pipx` is
the recommended method for general use. Installing from the GitHub repository with `pipx` (for the latest development
code) and installing from a Source Checkout (for development) remain available.

## Two installation modes

| | Source Checkout | Package Installed |
| --- | --- | --- |
| What it is | A clone of this repository, installed with `./install.sh` (editable, into the checkout's own `.venv`) | A regular, non-editable installation from PyPI (recommended), Git, a wheel or sdist using `pip` or `pipx` |
| Lab definitions | `<checkout>/lab/` | `<data root>/lab/` |
| Logs and state | `<checkout>/logs/` | `<data root>/state/` |
| tmux socket | `network-lab-mcp` | `network-lab-mcp-<context id>` |
| Initialization | Performed by `./install.sh` only | Automatic on the first normal start, only when the data root does not exist |
| Default data root | n/a | `~/.network-lab/` |

The terms *Source Checkout Context*, *Package Installed Context* and *Explicit Context* name the three ways an
installation can be resolved (below).

## How the data location is resolved

Every process resolves exactly one execution context, in this order:

1. **Explicit**: `NETWORK_LAB_HOME` is set. It must be an absolute path to a data directory. A value that is empty,
   relative, a file, a Source Checkout root, or shaped like a checkout (`lab/` plus `logs/`) is rejected.
2. **Source Checkout**: the running code is an editable installation of a checkout, proven by the installation record
   (PEP 610 `direct_url.json`) **and** by the code actually running from that directory.
3. **Default data root**: `~/.network-lab/` for a regular installation.

If the result is ambiguous or the input is invalid, the program stops with a message. It never falls back to another
location. `network-lab doctor` shows which rule applied.

When you use `NETWORK_LAB_HOME`, give the **same value** in the `env` of your MCP client configuration. The MCP
server is started by the client, so do not assume it inherits your shell's environment.

## Data root layout

```
<data root>/
  init-manifest.json    marks a completed initialization
  lab/                  settings.yaml, topologies/, access-info/, scenarios/, references/
  state/                terminal logs, recording state, host-key event log
```

A Source Checkout keeps `lab/` and `logs/` inside the checkout instead, exactly as before.

## Initialization

- **Source Checkout**: `./install.sh` creates `lab/settings.yaml` for a **new** checkout. Starting the CLI or the MCP
  server never initializes it. A checkout that already shows signs of use (existing `settings.yaml`, access-info,
  logs) is never re-initialized or overwritten.
- **Package Installed / Explicit**: the first normal start (`network-lab` or `network-lab-mcp`) creates the data root
  if, and only if, nothing exists at that path. The environment is assembled completely in a private staging
  directory beside it. It is then published by claiming the name with `mkdir` (which fails when anything is there:
  a file, a link, an empty or a non-empty directory) and renaming the finished staging directory onto that claim.
  `rename` alone would silently replace an existing *empty* directory, so it is never used on a name that was not just
  claimed. A data root that exists but is incomplete, empty or unrecognized is **not** repaired or filled in
  automatically; the program stops and explains why.
- **Interrupted initialization** (the process is killed): before the data root is published nothing exists at its path
  and a leftover `.<name>.init-*` staging directory is reported; it is never deleted or reused automatically, because
  nothing proves it is ours. If the stop falls between claiming the name and the rename, an empty data root remains and
  later starts refuse it ("exists but is empty") until you remove it. A stop after the rename leaves a complete
  environment. A Source Checkout is initialized by creating `lab/settings.yaml` and then the manifest, each published
  whole with a hard link that cannot replace an existing file; a stop in between leaves a usable existing environment.
  Process crashes are covered by tests; power loss and operating-system crashes are not simulated.
- This coordinates Network Lab MCP processes (they also serialize on the initialization lock). A program that ignores the
  lock and creates the same path in the instant between the claim and the rename is outside what can be prevented; what
  it put there is still never replaced (the rename fails and its content is left alone).
- The initial settings select the `sample_lab` topology, the `getting_started` scenario and the
  `cisco_platform_guidance` reference. `active_access_info` is deliberately left unset: no device can be opened until
  you select an access-info definition.
- `network-lab --help`, `network-lab --version` and `network-lab doctor` never initialize and never create anything.
- Initialization takes a lock file named `.<data-root-name>.init.lock` in the **parent** of the data root (for the
  default data root this is `~/.network-lab.init.lock`). It is empty and safe to delete when nothing is running. Because
  it sits beside the data root, every spelling of the same path (a symlinked parent, for instance) uses the same lock
  file.

If the MCP server cannot initialize, it writes the reason to stderr and exits non-zero. Its stdout carries only MCP
protocol messages.

## Commands

| Command | Purpose |
| --- | --- |
| `network-lab` | Start the human configuration CLI |
| `network-lab --help`, `--version` | Usage / version; read-only |
| `network-lab doctor` | Read-only diagnosis of the installation (see below) |
| `network-lab-mcp` | The MCP stdio server that your MCP client launches |

Unknown arguments are an error. There are no `--lab`, `--tenant`, `--workspace` or `--read-only` options; the location
is chosen only by the rules above.

`run_cli.sh` remains in a Source Checkout as a compatibility launcher for existing habits. It runs
`python3 -m network_lab_mcp.cli.main`, so it needs a `python3` that can import `network_lab_mcp` (for example with the
checkout's `.venv` activated); a plain system `python3` cannot. `network-lab` is the recommended way to start the human
CLI. Neither `run_cli.sh` nor `network-lab` is an MCP server.

### Doctor

`network-lab doctor` reports PASS, WARN, FAIL, NOT_TESTED or NOT_APPLICABLE per check and exits 1 only if something
FAILs. It checks Python, the package, the installation mode and context, initialization state, the active
definitions, private file permissions (counts only, never names or contents), `tmux`/`ssh`/`telnet`, whether
`network-lab` and `network-lab-mcp` on `PATH` belong to this installation, the tmux socket (by `stat` only) and the
session lock directory (resolved path, state, owner, mode; created by nothing). It
does not start the MCP server, so the MCP protocol is always reported NOT_TESTED, and it never connects to a device.

## Installing from a Source Checkout

```bash
git clone https://github.com/CiscoDevNet/network-lab-mcp-community.git
cd network-lab-mcp-community
./install.sh
```

`install.sh` creates (or reuses) `.venv` in the checkout, installs the checkout into it as an editable
installation, verifies that the result resolves to this checkout, initializes a new checkout, and links
`network-lab` and `network-lab-mcp` into `~/.local/bin` (override with `NETWORK_LAB_BIN_DIR`). It:

- never uses `sudo` or installs system packages,
- never edits shell configuration or MCP client configuration,
- never deletes or recreates an existing `.venv`, `lab/` or `logs/`,
- never overwrites a command in the bin directory that something else owns (it reports a conflict instead),
- has no `--force` option.

| Exit | Meaning |
| --- | --- |
| 0 | Installed, initialized, and both commands resolve on `PATH` to this checkout |
| 1 | Installation or verification failed (for example an unusable `.venv`, or `NETWORK_LAB_HOME` pointing elsewhere) |
| 2 | Installed, but initialization was refused |
| 3 | Installed and initialized, but a command could not be linked or is not selected on `PATH`; the absolute paths are printed |

Installation success and command exposure are reported separately. Exit 3 means the installation itself is fine.
Adding the bin directory to `PATH` is left to you: the installer prints an `export PATH="<bin dir>:$PATH"` line, for
example for `~/.local/bin`, to add to your own shell configuration. Once the commands resolve on `PATH` to the intended
installation, `network-lab` and `network-lab-mcp` can be started from any working directory; the data location does not
depend on it. Until then, run them by their absolute paths (printed by `./install.sh`).

## Installing with pipx

Install pipx using the appropriate instructions for your operating system (Git is also needed for the GitHub method below). The Python that pipx uses must be Python 3.10 or later. Ensure the pipx command directory is on your `PATH`; `pipx ensurepath` can add it, but it edits your shell configuration, which this project never does. If the commands are not found, use their absolute paths. After that, `network-lab` can be started from any working directory. The system tools described in the README (tmux, OpenSSH, and a Telnet client for Telnet devices) are still required.

### From PyPI (recommended)

```bash
pipx install network-lab-mcp
network-lab --version
network-lab doctor
network-lab
```

This installs the official release from [PyPI](https://pypi.org/project/network-lab-mcp/) as a non-editable installation. pipx keeps the program in its own isolated virtual environment; the default lab data root is `~/.network-lab/`, initialized on the first normal start. `doctor` does not initialize it. No manual clone or activation is required. MCP client registration and command locations work as described in [MCP client configuration](#mcp-client-configuration).

### From GitHub (latest development code)

```bash
pipx install git+https://github.com/CiscoDevNet/network-lab-mcp-community.git
network-lab doctor
network-lab
```

This is a non-editable installation from Git, not an installation from PyPI. The `main` branch is not necessarily identical to the latest PyPI release. Everything else (environment, data root, initialization) is the same as for the PyPI installation. To update it, see [Upgrade and removal](#upgrade-and-removal); `pipx upgrade` does not fetch newer code from GitHub.

### Switching from a GitHub installation to PyPI

If you installed with a Git URL and want the PyPI release instead, close any running `network-lab` CLI and stop MCP client use of `network-lab-mcp` first, then run:

```bash
pipx install --force network-lab-mcp
network-lab --version
```

`--force` is needed only for this one-time switch from the Git installation. Afterwards, update with `pipx upgrade network-lab-mcp`. In a standard pipx installation the pipx-managed program environment and the user data are separate, so reinstalling from PyPI does not remove the existing user data in the default data directory (`~/.network-lab/`). This does not cover the data of a Source Checkout or a custom `NETWORK_LAB_HOME`, and nothing here guarantees that command links, running sessions or MCP client registrations stay unchanged: check them afterwards (see [Command links after lifecycle operations](#command-links-after-lifecycle-operations)).

## Installing a built package

This section is for developers and release checks; a normal user installs from PyPI with `pipx` (above), or from a Source Checkout or from Git for development or the
latest code. A wheel built from this repository can be installed into an isolated environment with `pipx`. Building needs the
`build` package, which is not a dependency of Network Lab MCP and is not installed by it (for example
`python -m pip install build` in a build environment of your own):

```bash
python -m build            # run in a clean copy of the sources; produces dist/*.whl and dist/*.tar.gz
pipx install dist/network_lab_mcp-<version>-py3-none-any.whl
network-lab doctor
```

`pip install` of the same wheel into a virtual environment behaves identically. The wheel contains the program, the
packaged public defaults (sample topology, scenario, reference, example settings, principles) and the licence. It
never contains a `lab/`, `logs/` or any private file.

## MCP client configuration

Register the executable that belongs to the installation you intend to use. Neither installation method registers an MCP client automatically.

### Locate the executable

| | Source Checkout | pipx |
|---|---|---|
| Program files | `<checkout>/src/network_lab_mcp/` | `<pipx venv>/lib/pythonX.Y/site-packages/network_lab_mcp/` |
| Human CLI | `<checkout>/.venv/bin/network-lab` | `<pipx venv>/bin/network-lab` |
| MCP server | `<checkout>/.venv/bin/network-lab-mcp` | `<pipx venv>/bin/network-lab-mcp` |
| Exposed commands | `~/.local/bin/` by default (or `NETWORK_LAB_BIN_DIR`) | pipx bin directory (configurable with `PIPX_BIN_DIR`) |

For pipx, `pipx list` shows where the virtual environments are kept and which commands the package exposes; use it as the basic way to locate the environment. On pipx versions that provide it, `pipx environment` gives additional detail. The location varies with pipx version and configuration; do not assume a fixed path. Inspect the actual environment and use its absolute `bin/network-lab-mcp`. Typical Linux locations include `~/.local/share/pipx/venvs/network-lab-mcp/` and `~/.local/pipx/venvs/network-lab-mcp/`.

```bash
command -v network-lab
command -v network-lab-mcp
network-lab doctor
```

For a single installation, after verifying that both commands resolve to it, the following registration is convenient:

```bash
claude mcp add --scope user network-lab -- "$(command -v network-lab-mcp)"
claude mcp list
```

The path returned by `command -v` can be a symbolic link. It is not necessarily the actual virtual environment executable. To pin registration to a particular installation, especially when installations coexist, use its actual absolute executable path. For a source checkout, run from that checkout:

```bash
claude mcp add --scope user network-lab -- "$(pwd)/.venv/bin/network-lab-mcp"
```

For pipx, substitute the actual absolute path to its virtual environment's `bin/network-lab-mcp`. For Codex CLI, use `codex mcp add network-lab -- /absolute/path/to/network-lab-mcp` and `codex mcp list`. These are alternative registration examples, not commands to register the same name repeatedly. Inspect existing registrations before changing them and restart the client afterwards. Keep client approval controls enabled.

**Registering both a Source Checkout and a pipx installation.** Use a different server name for each, for example
`network-lab-src` and `network-lab-pipx`, and give each the absolute executable path of its own installation. A different
name only separates the registrations: it does not separate data or tmux sessions. Those follow the installation (or
`NETWORK_LAB_HOME`), and nothing stops both from driving the same device (see below). Run the matching human CLI by its
absolute path as well, so that the CLI and the MCP server use the same data location; `network-lab doctor` shows which one a
command belongs to.

If you use `NETWORK_LAB_HOME`, set the same value for the human CLI and in the MCP client's `env`. With Claude Code,
`claude mcp add --scope user -e NETWORK_LAB_HOME=/absolute/path/to/data-root network-lab -- /absolute/path/to/network-lab-mcp`; with Codex,
`--env NETWORK_LAB_HOME=...` (both options appear in each client's `mcp add --help`; check your client version). The JSON
below is the `mcpServers` format used by Claude-style clients; Codex keeps its servers in its own configuration format, so
do not copy this JSON into it:

```json
{
  "mcpServers": {
    "network-lab": {
      "command": "/absolute/path/to/network-lab-mcp",
      "env": { "NETWORK_LAB_HOME": "/absolute/path/to/data-root" }
    }
  }
}
```

The server exposes exactly the seven tools documented in [mcp_tools.md](mcp_tools.md); installation mode does not
change them.

### If the AI client cannot use the server

Keep three problems apart:

1. **Installation.** Run `network-lab doctor` (read-only). It reports the installation, the data location and whether the
   commands on `PATH` belong to this installation. It does not start the MCP server or test MCP.
2. **Registration in the AI client.** List the registrations (`claude mcp list`, `codex mcp list`) and check that the
   registered command is the absolute executable you intend and that it still exists (a registered symbolic link can
   point elsewhere after a later install or uninstall). Check the registration scope: in Claude Code the default scope is
   local, so a server added without `--scope user` may only be available from the working directory it was added in. If
   the server is missing in a running session, restart the client or start a new session after changing the registration.
3. **Network device.** A server that connects can still fail to reach a device. Device failures (for example a missing or
   unselected access-info, a device not in the active topology, an unreachable host or a refused host key) are separate
   from registration problems; see [mcp_tools.md](mcp_tools.md) and [cli_reference.md](cli_reference.md).

## Several installations on one machine

Installations are independent. Each has its own data location and its own tmux socket, so their terminal sessions are
separate and one installation does not list, read, send to or close another's sessions. Each `network-lab-*` session
also carries an ownership tag; an installation refuses sessions that carry another installation's tag.

Things to know:

- A Source Checkout keeps the historical socket name `network-lab-mcp`, and already-running sessions from before this
  feature (which have no tag) are recognized only inside the Source Checkout whose own log files show it created them.
  Existing sessions are never retagged, renamed or killed.
- Two commands with the same name earlier on `PATH` can shadow an installation. `doctor` reports a command that
  resolves to a different installation and prints the absolute path of this one.
- **Installing both kinds on one machine.** Both installers can expose commands in the same bin directory. `install.sh` refuses to replace links it does not own and exits 3 when command exposure fails. pipx behavior varies across environments and operations: an ordinary install may leave existing links in place, but reinstall or uninstall can change or remove them. Explicit `pipx install --force` can replace another installation's links. See [Command links after lifecycle operations](#command-links-after-lifecycle-operations) for observed behavior. Avoid sharing a bin directory where practical, or use absolute executable paths. Installation success and command resolution are separate facts; verify both commands and use `doctor` before registering an MCP client.
- **Cross-installation device exclusion is not provided.** Separate installations isolate their sessions, but nothing
  prevents two of them from driving the same physical device at the same time. Coordinate by hand; `doctor` always
  prints this as a warning.

### Command links after lifecycle operations

The bare commands `network-lab` and `network-lab-mcp` are links in a shared bin directory, and which installation a link
points to can change after you install, reinstall or uninstall something else. That is separate from your data: a data
root is never removed or rewritten by these operations, and nothing here asks you to delete one.

Observed in separate verification runs (observations in those environments, not a support statement; the runs differ in
more than the pipx version, so the version alone must not be taken as the cause; the raw logs are not part of this
repository). This project does not define a minimum pipx version, and listing a version here does not make it a
supported one.

| Environment | Ordinary `pipx install`, `reinstall`, `uninstall` with a Source Checkout's links in the shared bin directory |
| --- | --- |
| macOS, pipx 1.21.1 | The checkout's links were kept. `pipx install --force` replaced the shared links. |
| Ubuntu 24.04, pipx 1.21.5 | The checkout's links were kept. |
| Ubuntu 22.04, pipx 1.0.0 | `install` kept the checkout's links; `reinstall` replaced them with pipx's; `uninstall` then removed them. Running `./install.sh` afterwards created the checkout's links again. |

In every verified lifecycle operation the data roots of both installations were preserved.

What `./install.sh` does with each command in its bin directory (it has no `--force`):

| State of `<bin dir>/network-lab` and `network-lab-mcp` | `./install.sh` |
| --- | --- |
| Missing | Creates the link to this checkout. This is how the checkout's links are restored after another installation's uninstall removed them. |
| A link that already resolves to this checkout's own command | Recognizes it as its own and leaves it as it is. |
| A link owned by another installation (a pipx environment or another checkout's `.venv`) | Does not change it, prints a warning naming the owner, and exits 3. The checkout itself is installed. |
| Anything else (a regular file, a link to somewhere unrecognized, a dangling link) | Does not change it; same warning and exit 3. |

When a bare name runs the wrong installation:

- Find out which one it is: `command -v network-lab`, then `network-lab doctor`, which reports a command that belongs to
  another installation and prints the absolute path of this one.
- Run the installation you want by its absolute path (`<checkout>/.venv/bin/network-lab`, printed by `./install.sh`, or
  `<pipx venv>/bin/network-lab`), and give your MCP client that absolute path.
- If you decide you no longer want the other installation's links, uninstall that installation yourself, check that the
  links are gone, then run `./install.sh` again. Uninstalling can also remove other commands that installation provides,
  so this is your choice and not a required step. Never remove a data root for this purpose.
- Do not rely on `pipx install --force` (or deleting links by hand) as a routine fix: it replaces links that something
  else owns.

## Runtime isolation, session ownership and locks

- **Socket.** A Source Checkout uses the historical tmux socket `network-lab-mcp`; every other environment has its own
  `network-lab-mcp-<context id>`, derived from the canonical data root (the same directory reached through two
  spellings or symlinks is one environment). There is never a fallback from one socket to another.
- **Ownership.** Each session this program creates carries its environment's identifier as a tmux option. A session
  tagged for another environment, or whose ownership cannot be confirmed, is not used, listed, renamed or closed.
- **Session lock.** Operations on one session (open, authenticate, send, read, close, recording start/stop, discovery)
  hold an exclusive lock that works across threads *and* across processes (CLI, MCP servers, several checkouts that
  share the classic socket). The lock is identified by the tmux socket (directory and name) and the session name, so two
  processes that address the same session always contend for the same lock, while different devices, sessions or
  sockets never wait for each other. A wait is bounded (120 s); on timeout the operation is refused with a clear
  message and nothing is changed. Terminal monitor snapshots do not take the lock.
- **Where the locks live.** `<tmux socket base>/network-lab-locks-<uid>/` (the base is `TMUX_TMPDIR`, else `/tmp`), a
  directory owned by you with mode 0700, next to tmux's own `tmux-<uid>`. It is **not** inside any data root:
  using a Source Checkout never creates `~/.network-lab`, and initializing a package install never touches another
  environment's locks. The base directory is resolved first, so every spelling of it (`/tmp` and `/private/tmp`,
  `/var` and `/private/var` on macOS, a symlink, a trailing `..`) leads to the same lock identity. The operating
  system's own links are accepted because they are judged by where they lead: every directory on the resolved path
  must belong to root or to you and must not be writable by group or others (a sticky directory such as `/tmp` is
  fine). A base that another user could swap out, a lock directory that is a symlink, owned by someone else or
  accessible to others, and a lock file that is a symlink, has extra links or belongs to someone else are refused with
  a message; nothing is used. The directory and its empty `*.lock` files are never deleted by this program (deleting a
  file another process holds open would let two processes lock different files). If something else removes or replaces
  a lock file between a process opening and locking it, the process notices and locks the file that is there now; a
  removal while another process already holds the lock cannot be detected, which is why the directory is private. The
  operating system releases a lock when its process ends, including after a crash. Removing the directory while nothing
  runs is safe, and a temporary-file cleaner that empties `/tmp` only does so safely while no operation is running.
- **Which session an operation acts on.** After the lock is held and ownership has been confirmed, close and read act on
  the tmux session *id* that was verified (and send on the verified pane id). A session that another program kills and
  recreates under the same name in between is therefore never the one acted on: the operation stops with an error and
  the replacement is left alone. A session that is still being created (named but not yet tagged with its owner) is
  refused by everyone else and is not listed. Nothing prevents a program that ignores the lock from replacing a session;
  the guarantee is that this program does not act on the wrong one when it can see the difference.
- **Doctor.** `network-lab doctor` reports the resolved lock directory, whether it exists (not existing yet is normal),
  its owner and mode, and whether it is safe to use, using the same resolver and rules as the locking code. It creates
  nothing. It is a static check: it cannot promise that a later lock acquisition succeeds (another process may hold the
  lock, or the directory may change afterwards).
- **Limits.** This coordinates Network Lab MCP processes with each other. It does not stop an unrelated program of the
  same account from running tmux commands directly, it is not a multi-tenant security boundary, and processes started
  by an older version of this software do not take these locks. Restart the CLI and your MCP client after an upgrade.

## Source Checkout, editable installs and day-to-day use

A Source Checkout installation is an *editable* installation: the installed commands run whatever code is currently
checked out in that directory. Switching branches, pulling or editing there changes what starts next time (a process
that is already running keeps the code it loaded; switching branches does not restore package metadata or entry
points by itself). Keep development work in a separate clone with its own Python environment, and use a checkout that
stays on the branch you intend to run for everyday work. Always point your MCP client at the absolute path of the
installation you mean.

## Upgrade and removal

- **Source Checkout**: update the sources with your own git workflow, then run `./install.sh` again. It is
  idempotent; it reuses `.venv`, refreshes the editable installation and leaves `lab/` and `logs/` alone.
- **pipx, installed from PyPI** (recommended): run the normal upgrade command, without `--force`, and check the version:

  ```bash
  pipx upgrade network-lab-mcp
  network-lab --version
  ```

  To move an existing Git installation to PyPI, see [Switching from a GitHub installation to PyPI](#switching-from-a-github-installation-to-pypi).
- **pipx, installed from Git**: `pipx upgrade network-lab-mcp` does **not** update
  it. pipx treats a Git URL install as having no package index to check and leaves the version unchanged. Run the
  install again with the same Git URL as the original install:

  ```bash
  pipx install --force git+https://github.com/CiscoDevNet/network-lab-mcp-community.git
  ```

  `--force` can replace command links owned by another installation. Ordinary pipx operations can also affect shared links in some environments; see [Command links after lifecycle operations](#command-links-after-lifecycle-operations).
- **Local wheel**: `pipx uninstall network-lab-mcp` followed by `pipx install <new wheel>`, or `pipx install --force
  <new wheel>` (with `pip`, `pip install --upgrade <wheel>`).
- **Lab data**: a normal package update keeps your existing lab configuration under `~/.network-lab/` (or your
  `NETWORK_LAB_HOME`), including access-info and settings; the data root is preserved in the observed operations.
- **Removal**: `pipx uninstall network-lab-mcp` (or `pip uninstall network-lab-mcp`) removes the program only. The
  data root (including any access-info you created) is **kept**; delete it yourself if you want it gone. For a Source
  Checkout, remove the two links in the bin directory and the checkout directory as you see fit.
- Normal start, `doctor`, install and upgrade never change the permissions of existing files.
- Programs already running keep running the old version: restart the CLI and the MCP client (which starts
  `network-lab-mcp`) after an upgrade. Existing tmux sessions of the environment are left untouched by upgrade,
  reinstall and uninstall, and the environment keeps its identity (data root, socket, lock names) across them.
- A deleted sample file is not restored by an upgrade or reinstall, and an existing data root is never overwritten by
  fresh sample data.

## Private data and permissions

- Access-info is private. New access-info files are created `0600` inside `0700` directories. When you commit an
  access-info definition from the CLI, an existing `0644` file is tightened to `0600`.
- Existing files are never changed implicitly. `doctor` warns, with a count only, when an access-info file you
  edited is readable by other users; the unmodified public sample is not reported.
- No MCP tool ever returns access-info. See [SECURITY.md](../SECURITY.md).

## Platform-specific setup

Install system prerequisites before running `./install.sh`; the installer does not install them. Install and authenticate your AI client separately. On macOS, Homebrew is one option (`brew install git python tmux`); OpenSSH and Vim are normally available. On Debian/Ubuntu, use `sudo apt install git python3 python3-venv python3-pip tmux openssh-client vim` after updating package lists. A missing `ensurepip` usually requires the matching `python3-venv` package. Do not delete an existing environment blindly.

**Text editor:** Network Lab MCP uses `$VISUAL`, then `$EDITOR`, then `vim` for its `edit` command. Vim is normally included with macOS, so additional installation is usually unnecessary. Check with `command -v vim`; if you prefer another editor, set `VISUAL` or `EDITOR` in the environment that launches the Network Lab CLI. Access-info remains editable through structured CLI commands rather than the external editor. Before launching it, `edit` verifies (via the C library) that the editor's environment is UTF-8 and, if not, sets `LC_ALL` to a verified UTF-8 locale for the editor process only; it refuses to launch otherwise. Your terminal emulator must also use UTF-8 for Japanese text to display correctly. See [cli_reference.md](cli_reference.md#external-yaml-editor).

For a Telnet-only lab device, **also** check:

```bash
command -v telnet
telnet --help    # Option syntax varies by client; consult its own help/man page
```

Some macOS installations do not include a Telnet client. Install a compatible client using a trusted package source if needed. **Before using Telnet over SSH**, confirm that the installed client supports the options required by your Network Lab MCP version (including `-K` and `-E` where used by the implementation). Package names, executable locations, and supported options vary; do not assume that `/usr/local/bin/telnet` exists on every Mac. If you only need SSH devices, Telnet is optional.

### Windows 11 / WSL2 setup

Run Network Lab MCP and the AI client inside the same Linux distribution. Keep the checkout under the Linux home directory, not `/mnt/c/`. In Windows PowerShell:

```powershell
wsl --install -d Ubuntu
wsl --list --verbose
```

Complete Ubuntu's first-run username/password setup; Windows may require a reboot. If you have multiple WSL distributions, explicitly choose the one you want with `wsl -d Ubuntu` (using the exact name shown by `wsl --list --verbose`). `wsl --set-default Ubuntu` is optional. Each distribution has its **own** home directory, packages, and virtual environments; changing distributions can make a previously installed `.venv` appear missing. Do **not** unregister a distribution to fix a Python error: `wsl --unregister <distribution>` permanently removes its data.

Install the Ubuntu prerequisites above, then follow [Installing from a Source Checkout](#installing-from-a-source-checkout). Install Claude Code separately using its [official setup guide](https://docs.anthropic.com/en/docs/claude-code/setup).

#### WSL2 network reachability

A Windows host may reach an SSH jump server while Ubuntu in WSL2 times out. Check the **same authorized target and TCP port** separately:

```powershell
# Windows PowerShell
Test-NetConnection <jump-host-address> -Port 22
```

```bash
# Ubuntu in WSL2 (install netcat-openbsd if nc is missing)
nc -vz -w 5 <jump-host-address> 22
```

If Windows succeeds but WSL2 times out, Windows 11's **mirrored networking** may help, especially with corporate VPN/routed networks. Review existing settings and your organization's policy before editing `%USERPROFILE%\.wslconfig` in Windows:

```ini
[wsl2]
networkingMode=mirrored
dnsTunneling=true
```

Then run `wsl --shutdown` in Windows PowerShell, restart Ubuntu, and repeat the WSL2 TCP test. This is a **troubleshooting option, not an installation prerequisite**; VPN/security-software behavior varies. Do not disable the firewall or SSH host-key checking to make a connection succeed. See [Microsoft WSL networking documentation](https://learn.microsoft.com/en-us/windows/wsl/networking).

## Historical platform validation

The following results describe earlier source-checkout versions, not verification of the new installation lifecycle.

**Raspberry Pi OS (Linux ARM64).** The earlier source-checkout workflow was validated on a Raspberry Pi 4 Model B (4 GB RAM) running Raspberry Pi OS based on Debian 13 (Trixie), aarch64, with Python 3.13.5, tmux 3.5a, OpenSSH 10.0p2, Claude Code 2.1.331, and Network Lab MCP 0.3.0. The full automated test suite passed (2,329 passed, 2 skipped), and interactive CLI operation and MCP integration with Claude Code (`get_active_topology` and `get_execution_instructions`) were successfully verified.


**Network Lab MCP runs inside Linux under WSL2, not as a native Windows application.** Install Claude Code and Network Lab MCP in the **same Ubuntu distribution**, and run all Linux commands inside the Ubuntu terminal. The earlier source-checkout setup was validated on **Windows 11 Enterprise + WSL2 + Ubuntu 26.04.1 LTS**, with Python 3.14.4, Claude Code 2.1.317, and Network Lab MCP 0.3.0. This is a tested configuration, not a claim that every Windows/WSL release or enterprise network works identically.


**Real-lab validation (November 3, 2026).** With network reachability restored, the Windows/WSL2 setup successfully connected via Claude Code and the seven MCP tools; auto-registered first-use SSH host keys (TOFU); discovered LLDP/CDP neighbors; and opened managed terminals through an SSH jump server to an IOS XR router (**ProxyJump**) and a Telnet-only IOS device (**SSH local port forwarding + local Telnet client**). Read-only commands, two simultaneous device sessions, and session reuse were verified. This **does not** establish universal device/OS compatibility. Long CLI output could pause at a `--More--` pager (full-output collection was not demonstrated); `monitor terminal` and failure/restart recovery were **not** validated in this Windows test. For sensitive data handling and Telnet plaintext risk, see [Security and operational boundaries](../SECURITY.md).


On **November 2, 2026**, macOS real-lab E2E checks succeeded for an SSH-enabled IOS XR device and a legacy Telnet-only IOS device, both through an SSH jump server: managed terminal open, authentication, read-only `show` commands, response retrieval, simultaneous sessions, independent closure, and final cleanup. Discovery also connected through both methods and collected LLDP/CDP observations. This is **specific observed coverage**, not a claim that all macOS/Telnet/OpenSSH combinations, unexpected disconnects, or restart/fault conditions have been tested.


**Lab TOFU, validated on macOS in a real lab:** Topology Discovery through an SSH jump server reached 9 of 9 devices (including a Telnet-only device) with 7 first-use host keys registered automatically (ED25519, RSA and ECDSA) and no manual key input; a second run needed no new registration and gave the same results. In short: no manual host-key approval on first use, already-known hosts are not registered again, and a changed registered key is refused (replacement only by a human in the CLI). Details: [CHANGELOG](../CHANGELOG.md) and [SECURITY.md](../SECURITY.md) section 11a.

**Not yet validated across all environments:** the jump server's own first-use registration and changed-key replacement flows on real devices, effects of the authentication-free probe on AAA (failed-login counters, TACACS+/RADIUS, `login block-for`, source blocking), legacy SSH algorithms on real devices, and all SSH authentication methods and failure patterns. Windows/WSL2 real-lab coverage is described in [Historical platform validation](#historical-platform-validation) (Windows 11 / WSL2); this does not validate other Linux distributions. Additional verification is needed before relying on them.


## Platform status

| Platform | Status |
| --- | --- |
| macOS (arm64), Python 3.13 and 3.10, tmux 3.8, pipx 1.21.1 | VERIFIED (install.sh, pipx wheel and git URL, upgrade, coexistence, MCP, full test suite) |
| Ubuntu Linux | NOT_TESTED as a platform status; some lifecycle and tmux observations on Ubuntu 22.04 and 24.04 are reported above (raw evidence is not part of this repository) |
| Windows WSL2 (Ubuntu) | NOT_TESTED |
| Raspberry Pi (Linux) | NOT_TESTED |

Native Windows is not supported. A result on one platform is not evidence for another.

### Checking another platform yourself

On Ubuntu (22.04 or later), WSL2 Ubuntu or Raspberry Pi OS, with `python3` (3.10+), `python3-venv`, `tmux`, `openssh-client`
and `pipx` installed through your package manager, and with a throwaway `HOME` so nothing real is touched:

```bash
export HOME="$(mktemp -d)" TMUX_TMPDIR="$(mktemp -d)" PIPX_HOME="$HOME/pipx" PIPX_BIN_DIR="$HOME/bin"
mkdir -p "$PIPX_BIN_DIR"; export PATH="$PIPX_BIN_DIR:$PATH"
```

1. Source Checkout: `./install.sh` in a fresh clone (expect exit 0 and `network-lab doctor` without FAIL; `~/.network-lab`
   must **not** exist); run it again (nothing changes).
2. Package Installed: `python -m build` in a clean copy, then `pipx install dist/*.whl`; run `network-lab --version`,
   `network-lab doctor` (nothing is created), then start `network-lab-mcp` from an MCP client or the SDK once: `~/.network-lab`
   appears with `lab/`, `state/` and `init-manifest.json`.
3. Both together: repeat 1 and 2 in one `HOME`; commands conflict in the bin directory as described above; run each by absolute path
   and check `doctor` shows different data roots and tmux sockets.
4. Preservation: edit `~/.network-lab/lab/settings.yaml`, then `pipx upgrade` (with a higher version available), `pipx
   reinstall`, `pipx uninstall` and `pipx install` again: the data must be unchanged.
5. Remove the throwaway `HOME` and `TMUX_TMPDIR` afterwards.

## tmux version notes

The minimum tmux requirement is unchanged. Where you can choose, **tmux 3.4 or later is recommended**. This is an
operating recommendation drawn from the environments that were checked, not a guarantee that every later version is free
of problems.

What was observed (reported from the maintainers' verification runs; the raw logs and kernel messages are not part of
this repository):

- Ubuntu 22.04 with tmux 3.2a: during a stress test of concurrent session operations the tmux server once exited with
  SIGSEGV. The system log entry matched the server's process id. The root cause inside tmux, the exact conditions, and
  whether the problem is specific to 3.2a are not known.
- Ubuntu 24.04 with tmux 3.4 and macOS with tmux 3.8: the corresponding tests did not show this crash. On Ubuntu 24.04
  the kernel log was not accessible, so a kernel-level crash record was not available to look at there. "Not observed"
  is not "cannot happen".
- Those results come from a deliberately aggressive stress test. They say nothing about a failure rate in ordinary
  installation, `network-lab` or MCP use, and no such rate is implied.

tmux 3.2a is not declared unsupported, and this project adds no automatic retry or crash workaround. If a tmux server
exits unexpectedly, the sessions it held are gone; open new ones.

## Limitations

- No cross-installation exclusion for physical devices (above).
- Session ownership is checked at the point where this program calls `tmux`; it does not stop another program on
  the same user account from using the `tmux` socket directly.
- Processes started before the session locks existed do not take them (restart after upgrading).
- The MCP protocol is not exercised by `doctor`.
