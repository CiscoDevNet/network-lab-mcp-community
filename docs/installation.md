# Installation, Data Management and Lifecycle

This document describes how Network Lab MCP is installed, where it keeps its data, how several installations coexist,
and how to upgrade and remove it. It does not describe any package index or hosted download: Network Lab MCP is not
published to one, and no command in this document assumes that it is.

## Two installation modes

| | Source Checkout | Package Installed |
| --- | --- | --- |
| What it is | A clone of this repository, installed with `./install.sh` (editable, into the checkout's own `.venv`) | A wheel or sdist built from this repository and installed with `pip` or `pipx` |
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
server is started by the client, not by your shell, and does not inherit your shell's environment.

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
  if, and only if, it does not exist. The directory is assembled in a staging directory and renamed in one step, so
  an interrupted initialization leaves no half-written data root. A data root that exists but is incomplete or
  unrecognized is **not** repaired automatically; the program stops and explains why.
- The initial settings select the `sample_lab` topology, the `getting_started` scenario and the
  `cisco_platform_guidance` reference. `active_access_info` is deliberately left unset: no device can be opened until
  you select an access-info definition.
- `network-lab --help`, `network-lab --version` and `network-lab doctor` never initialize and never create anything.
- Initialization takes a lock file named `.<data-root-name>.init.lock` in the **parent** of the data root (for the
  default data root this is `~/.network-lab.init.lock`). It is empty and safe to delete when nothing is running.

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

### Doctor

`network-lab doctor` reports PASS, WARN, FAIL, NOT_TESTED or NOT_APPLICABLE per check and exits 1 only if something
FAILs. It checks Python, the package, the installation mode and context, initialization state, the active
definitions, private file permissions (counts only, never names or contents), `tmux`/`ssh`/`telnet`, whether
`network-lab` and `network-lab-mcp` on `PATH` belong to this installation, and the tmux socket (by `stat` only). It
does not start the MCP server, so the MCP protocol is always reported NOT_TESTED, and it never connects to a device.

## Installing from a Source Checkout

```bash
git clone <your copy of this repository> network-lab-mcp
cd network-lab-mcp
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
Adding the bin directory to `PATH` is left to you.

## Installing a built package

A wheel built from this repository can be installed into an isolated environment with `pipx`:

```bash
python -m build            # run in a clean copy of the sources; produces dist/*.whl and dist/*.tar.gz
pipx install dist/network_lab_mcp-<version>-py3-none-any.whl
network-lab doctor
```

`pip install` of the same wheel into a virtual environment behaves identically. The wheel contains the program, the
packaged public defaults (sample topology, scenario, reference, example settings, principles) and the licence. It
never contains a `lab/`, `logs/` or any private file.

## MCP client configuration

Register the **absolute path** of the `network-lab-mcp` command that belongs to the installation you want. Use the
path printed by `./install.sh` or by `network-lab doctor`, not a bare command name that another installation might
shadow.

If you use `NETWORK_LAB_HOME`, set the same value in the client's `env`:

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
- **Cross-installation device exclusion is not provided.** Separate installations isolate their sessions, but nothing
  prevents two of them from driving the same physical device at the same time. Coordinate by hand; `doctor` always
  prints this as a warning.

## Upgrade and removal

- **Source Checkout**: update the sources with your own git workflow, then run `./install.sh` again. It is
  idempotent; it reuses `.venv`, refreshes the editable installation and leaves `lab/` and `logs/` alone.
- **Package Installed**: install the newer wheel over the old one (`pipx install --force <wheel>` or
  `pip install --upgrade <wheel>`). Data under the data root is untouched.
- **Removal**: `pipx uninstall network-lab-mcp` (or `pip uninstall network-lab-mcp`) removes the program only. The
  data root (including any access-info you created) is **kept**; delete it yourself if you want it gone. For a Source
  Checkout, remove the two links in the bin directory and the checkout directory as you see fit.
- Normal start, `doctor`, install and upgrade never change the permissions of existing files.

## Private data and permissions

- Access-info is private. New access-info files are created `0600` inside `0700` directories. When you commit an
  access-info definition from the CLI, an existing `0644` file is tightened to `0600`.
- Existing files are never changed implicitly. `doctor` warns, with a count only, when an access-info file you
  edited is readable by other users; the unmodified public sample is not reported.
- No MCP tool ever returns access-info. See [SECURITY.md](../SECURITY.md).

## Platform status

Verified on macOS (arm64) with Python 3.13 and 3.10 and tmux 3.8. Linux (Ubuntu), WSL2 and Raspberry Pi are
**not verified** for this feature. Use `network-lab doctor` after installing to check your platform.

## Limitations

- No cross-installation exclusion for physical devices (above).
- Session ownership is checked at the point where this program calls `tmux`; it does not stop another program on
  the same user account from using the `tmux` socket directly.
- Cross-process locking of a single device session is not provided; avoid starting two MCP clients against the same
  installation and device simultaneously.
- The MCP protocol is not exercised by `doctor`.
