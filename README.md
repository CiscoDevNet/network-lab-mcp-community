# Network Lab MCP

[![PyPI](https://img.shields.io/pypi/v/network-lab-mcp)](https://pypi.org/project/network-lab-mcp/)

**An AI Network Engineer Workspace for real network labs.**

**Describe the network. Let AI investigate, build, troubleshoot, and verify it — while you remain in control.**

Network Lab MCP connects an MCP-capable AI client to real network lab devices through a small, controlled tool interface. It supplies the AI with explicit engineering context and observable terminal sessions, so the AI can follow evidence, run commands, and work through complex lab investigations instead of relying on a rigid test script.

**The AI client does the reasoning; Network Lab MCP provides the context and access; the engineer retains authority over decisions and committed definitions.**

<p align="center">
  <img src="docs/images/vibe-coding-vs-vibe-networking.webp" alt="From Vibe Coding to Vibe Networking: human intent, AI-assisted execution, verification, and an operational network lab" width="100%">
</p>

[Watch the demo](https://youtu.be/ILkW7yuU1Y4) · [Why it exists](#why-network-lab-mcp) · [How it works](#how-it-works) · [Configuration model](#configuration-model) · [Quick Start](#quick-start) · [SSH jump servers](#ssh-jump-server-support) · [Documentation](#documentation)

## Why Network Lab MCP?

As a network engineer, I often want to investigate or validate something in a lab, but customer work, troubleshooting, meetings, and documentation limit the time available for hands-on verification.

What if AI could do the time-consuming investigation — inspect the topology, connect to the right devices, compare outputs, follow a problem, and return evidence — without taking away the engineer's visibility or judgment?

That is the motivation behind Network Lab MCP: **delegate the investigation, not the engineering responsibility.**

The project explores a concept I call **Vibe Networking**, inspired by Vibe Coding: express the network objective in natural language, let an AI agent plan and execute work in a real lab, inspect what actually happened, and iterate. It is a direction for AI-assisted engineering, **not a claim of unrestricted or fully autonomous production-network operation**.

Network Lab MCP provides a lightweight **AI network engineer layer** for lab environments, designed to make the most of an AI client's reasoning capabilities while retaining observable, controlled device access.

## What you can do

- **Investigate and troubleshoot:** inspect live device state across a lab, correlate observations, and collect command evidence.
- **Discover and validate topology:** collect LLDP/CDP neighbors, review a topology candidate, and explicitly commit the definition.
- **Build and verify lab services:** give the AI engineering objectives and let it use real terminals to configure and test lab devices, subject to the AI client's permissions and human oversight.
- **Validate resilience and traffic:** observe planned failures, traffic behavior, protocol convergence, and service continuity using available lab instruments and evidence.
- **Reuse engineering knowledge:** guide repeated work with Scenarios and References rather than repeating every instruction from scratch.
- **Observe AI activity and capture evidence:** engineers can monitor terminal sessions live, while the AI can record device output as needed for analysis, verification, and reporting.
- **Work from your local workstation:** use SSH ProxyJump for SSH devices and SSH local port forwarding for legacy Telnet-only devices, without running Network Lab MCP on the jump server.

Network Lab MCP is **not** a network-engineering reasoning model, a fixed test-script library, or a production network automation platform. An external AI client supplies the reasoning and decides which tool or command to use next.

## How it works

<p align="center">
  <img src="docs/images/network-lab-mcp-concept.webp" alt="Network Lab MCP architecture: engineer, AI client, MCP tools, managed workspace, and network lab devices" width="100%">
</p>

1. **Human intent:** an engineer specifies the goal and the limits of the task.
2. **Engineering context:** Network Lab MCP exposes the selected topology, task instructions, principles, and applicable references — without revealing private access credentials.
3. **AI reasoning:** the AI client chooses the investigation steps and invokes MCP tools.
4. **Controlled execution:** Network Lab MCP connects to devices through managed SSH/Telnet terminal sessions, using private connection information internally.
5. **Evidence and review:** the AI analyzes device outputs and reports findings; the engineer can observe terminals and approves changes to managed definitions through the human CLI.

> **Safety boundary:** the candidate/commit model protects Network Lab MCP's *managed lab definitions and selections*. It does **not** automatically make device CLI commands read-only or require human approval before every command sent by an AI client. Configure client permissions and use an isolated lab accordingly.

### Built on Proven Tools

Network Lab MCP follows a lightweight, composable design: **reuse established tools for network connectivity and terminal management, and build the AI-oriented engineering layer on top**. Rather than implementing its own SSH or Telnet stack or terminal-session manager, it orchestrates **OpenSSH**, **tmux**, and a local **Telnet client** where legacy access is required.

OpenSSH handles SSH transport and authentication; tmux provides persistent, observable terminal sessions; and Telnet supports legacy lab devices. Network Lab MCP adds logical device resolution, private connection handling, session lifecycle and safety checks, topology discovery, and reusable engineering context. The AI client supplies reasoning; the engineer retains operational judgment and control.

This approach avoids reinventing mature protocols, but still requires careful integration around SSH host keys, jump-hop behavior, terminal ownership, and failure handling. See [Connection architecture](docs/connection_architecture.md) for the internal design and trade-offs.

### A deliberately small MCP interface

Network Lab MCP exposes exactly **seven MCP tools**:

| Tool | Purpose |
|---|---|
| `get_active_topology` | Read the currently selected logical topology |
| `get_execution_instructions` | Read selected task guidance and engineering context |
| `terminal_open` | Open a managed terminal by logical device ID |
| `terminal_send` | Send text to a managed device terminal |
| `terminal_read` | Read its output, or (with the optional `recording` argument) save a span of terminal output to a file |
| `terminal_list` | Inspect managed terminal sessions |
| `terminal_close` | Close a managed terminal session |

The AI uses logical device names; it does not obtain private `access-info`. See the [MCP tool contract](docs/mcp_tools.md).

## Configuration Model

Network Lab MCP separates **what is selected**, **how to connect**, **what exists**, **what to accomplish**, and **what knowledge to reuse**.

<p align="center">
  <img src="docs/images/network-lab-mcp-configuration-model.webp" alt="Network Lab MCP configuration model showing access-info, topology, scenario, reference, CLI configuration, discovery, and YAML editing" width="100%">
</p>

*Conceptual diagram: the running configuration selects definitions; it does not contain every definition's full content. The illustration's masked password is not a representation of local CLI password display behavior.*

| Component | Responsibility | AI visibility |
|---|---|---|
| `running-config` | Selects the active access-info, topology, scenario, and references | Indirect |
| `access-info` | Private management endpoints and authentication details | **Not exposed through MCP** |
| `topology` | Logical devices, interfaces, and connectivity | Yes |
| `scenario` | Objectives, task procedures, and verification criteria | Yes |
| `reference` | Reusable technical knowledge and operational guidance | Yes, when selected or inspected read-only |

`running-config` is a **selection model**, not the storage location for all definitions. Creating or changing a topology, Scenario, or Reference does not automatically select it. Selection changes become active after an explicit CLI `commit`.

**Scenario** describes *what the AI is trying to accomplish now*. **Reference** contains *knowledge that can help across many tasks*, such as SR-MPLS or EVPN guidance, platform-specific notes, or test-equipment procedures. **Principles** are separate, always-applied rules, not a substitute for task-specific scenarios or reusable references.

The AI may inspect a catalog of stored Scenarios and References, use the applicable knowledge, and propose new or refined definitions. It does not directly commit those definition changes. Engineers edit and commit them through the independent human CLI.

### Three complementary configuration workflows

- **CLI configuration:** use the IOS XR-style human CLI to manage access information, definitions, and active selections with candidate/commit behavior. `clear` discards uncommitted changes.
- **Topology discovery:** discover LLDP/CDP neighbor relationships from actual devices and review the resulting candidate before a separate definition commit and active selection.
- **YAML-based engineering context:** edit Topology, Scenario, and Reference definitions through the configured external editor (`$VISUAL`, then `$EDITOR`, then Vim). Access-info uses the structured CLI.

New installations select the fictional `sample_lab` topology, the onboarding `getting_started` Scenario, and the supporting `cisco_platform_guidance` Reference. Access-info is initially unset; select a private access-info before connecting to devices. Existing local selections are not automatically rewritten.

See [Architecture](docs/architecture.md), [CLI reference](docs/cli_reference.md), and [Scenario / Reference format](docs/scenario_format.md).

## Demo

### Traffic Loss Validation with Network Lab MCP

The [video demonstration](https://youtu.be/ILkW7yuU1Y4) illustrates an AI-assisted workflow involving live terminal observation, a validation Scenario, traffic measurement, analysis, and reporting.

The demo is a concrete lab example, not a guarantee that every device, test instrument, or network design can be controlled without additional configuration.

## Quick Start

### Requirements

Python 3.10+, Git (for a source checkout), tmux, OpenSSH, and an MCP-capable AI client installed separately. A compatible local Telnet client is needed only for Telnet devices. An external editor is needed for YAML editing (`$VISUAL`, `$EDITOR`, or Vim). Where available, tmux 3.4 or later is recommended; see [version notes](docs/installation.md#tmux-version-notes).

On macOS, missing prerequisites can be installed with Homebrew (`brew install git python tmux`). On Debian/Ubuntu, install `git python3 python3-venv python3-pip tmux openssh-client` using the system package manager. On Windows, use Linux inside WSL2, not native Windows. See the [Installation Guide](docs/installation.md) for platform-specific setup.

### Install

Choose **one** installation method.

#### Option 1 — Install from PyPI with pipx (recommended)

Network Lab MCP is published on [PyPI](https://pypi.org/project/network-lab-mcp/). Install pipx separately (it must run on Python 3.10 or later), then run:

```bash
pipx install network-lab-mcp
network-lab --version
```

No manual clone or virtual environment is needed. To upgrade a PyPI installation:

```bash
pipx upgrade network-lab-mcp
network-lab --version
```

**Switching from a GitHub (Git URL) pipx installation to PyPI:** close any running `network-lab` CLI and MCP server first, then run:

```bash
pipx install --force network-lab-mcp
network-lab --version
```

This is a one-time switch; afterwards, use `pipx upgrade network-lab-mcp` as above. In a standard pipx installation, the program environment and the user data are separate, so reinstalling from PyPI does not remove the existing user data stored in the default data directory (`~/.network-lab/`). This does not cover data of a Source Checkout or a custom `NETWORK_LAB_HOME`, and command links, running sessions, and MCP client registrations may need to be checked afterwards (see [command locations and registration](docs/installation.md#mcp-client-configuration)).

#### Option 2 — Install with pipx from GitHub (latest development code)

To use the latest development code instead of the PyPI release, install from Git:

```bash
pipx install git+https://github.com/CiscoDevNet/network-lab-mcp-community.git
```

The `main` branch is not necessarily identical to the PyPI release. This installs from Git, not PyPI. See the [Installation Guide](docs/installation.md#installing-with-pipx) for prerequisites and wheel installation.

To update, re-run the install with the same Git URL; `pipx upgrade` does not update Git installs:

```bash
pipx install --force git+https://github.com/CiscoDevNet/network-lab-mcp-community.git
```

#### Option 3 — Install from source

```bash
git clone https://github.com/CiscoDevNet/network-lab-mcp-community.git
cd network-lab-mcp-community
./install.sh
```

The installer creates or reuses `.venv`, initializes a new checkout, and exposes the commands without overwriting another installation's links. No manual activation or settings-file copy is needed.

For a Source Checkout, update the sources with git and run `./install.sh` again. Your lab configuration in `~/.network-lab/` is kept. See [Upgrade and removal](docs/installation.md#upgrade-and-removal).

| | Source Checkout | pipx |
|---|---|---|
| Program | `<checkout>/src/network_lab_mcp/` | pipx-managed virtual environment |
| Python environment | `<checkout>/.venv/` | Managed by pipx |
| Default lab data | `<checkout>/lab/` | `~/.network-lab/lab/` |
| Logs and state | `<checkout>/logs/` | `~/.network-lab/state/` |
| CLI / MCP commands | `network-lab` / `network-lab-mcp` | Same |

### Verify and launch

For either installation method, when the intended commands are on `PATH`:

```bash
command -v network-lab
command -v network-lab-mcp
network-lab doctor
network-lab
```

`doctor` is read-only; it reports the installation and data location but does not test MCP or device access. A package installation initializes its data on the first normal start. Exit the human CLI with `exit` when finished.

If the commands are missing or point to another installation, use the intended absolute paths instead, or add the bin directory (`~/.local/bin` for the source installer, the pipx bin directory for pipx) to your own `PATH`; the project does not edit shell configuration. Once on `PATH`, the commands run from any working directory. Source installer exit 3 means installation and initialization succeeded but command exposure needs attention. See [command locations and registration](docs/installation.md#mcp-client-configuration).

### Register the MCP server

For a single installation, after confirming that both commands resolve to the intended installation:

```bash
claude mcp add --scope user network-lab -- "$(command -v network-lab-mcp)"
claude mcp list
```

Codex CLI:

```bash
codex mcp add network-lab -- "$(command -v network-lab-mcp)"
codex mcp list
```

The PATH-based method registers the exposed executable path, which may be a shared symbolic link. If you use both installation modes, or want registration independent of later link changes, register the actual installation's absolute executable path instead:

- Source Checkout: `<checkout>/.venv/bin/network-lab-mcp` (from the checkout, `"$(pwd)/.venv/bin/network-lab-mcp"`).
- pipx: `<pipx venv>/bin/network-lab-mcp` (locate the environment with `pipx list`; `pipx environment` gives more detail on versions that provide it; do not assume a fixed path).

Check existing registrations before adding one, and restart the AI client after changing its configuration. To register both installation modes, use different server names (for example `network-lab-src`, `network-lab-pipx`); this does not separate data or tmux sessions. Do not register `network-lab` or `run_cli.sh`; they launch the human CLI. The installer does not register MCP clients automatically. If using `NETWORK_LAB_HOME`, configure the same value for the CLI and MCP server. See [MCP client configuration](docs/installation.md#mcp-client-configuration).

### First use

Start your AI client in a separate workspace (also the default Terminal Recording location when eligible):

```bash
mkdir -p ~/network-lab-workspace
cd ~/network-lab-workspace
claude
```

In Claude Code, use `/mcp` to check the connection. Try this safe first request:

> Use Network Lab MCP to inspect the currently active topology and execution instructions. Report the logical device inventory. Do not open terminal sessions or make changes.

The sample topology uses fictional devices. Configure and select authorized private access-info and matching topology before attempting real-device access.

## Basic usage

Launch the human CLI with `network-lab`. Use `terminal monitor <device-id>` to observe a managed session without sending commands; exit monitoring with `q`. See [Terminal monitor](docs/cli_reference.md#terminal-monitor).

In the human CLI, use `help`, context-sensitive `?`, `show version`, and `show running-config` to explore the configuration model. Access-info is configured through structured CLI commands. See the [CLI reference](docs/cli_reference.md) for setup and command syntax.

## SSH Jump Server Support

Network Lab MCP can access **both modern SSH-enabled network devices and legacy Telnet-only devices through an SSH jump server**, directly from a local workstation. The two transport methods are deliberately distinct:

| Target device | Connection method | Local requirement | Jump-server requirement |
|---|---|---|---|
| SSH-enabled router | **OpenSSH ProxyJump** | OpenSSH | SSH server and reachability to target SSH |
| Legacy Telnet-only device | **SSH local port forwarding + local Telnet client** | OpenSSH **and** Telnet client | SSH server and reachability to target Telnet port |

**No Network Lab MCP installation and no Telnet client are required on the jump server.** Network Lab MCP runs on the local workstation; it selects the connection method from the private Access-info definition. A single Access-info can describe both kinds of devices.

```text
Local workstation (macOS, Linux, or Windows/WSL2)
  Claude Code ── MCP ── Network Lab MCP
                           |
                           +── SSH ProxyJump ──────> jump1 ── SSH ──> Router1
                           |
                           +── SSH -L 127.0.0.1 ──> jump1 ── Telnet ──> LegacyRouter
                               + local telnet client
```

The second path is **not** SSH ProxyJump to a Telnet device. It uses SSH local port forwarding (a tunnel between the workstation and the jump server), followed by Telnet over the jump server's network path to the legacy device. The local forwarded port binds to `127.0.0.1`, not a public interface.

See [Connection architecture](docs/connection_architecture.md) and [Security policy](SECURITY.md) for authentication, host-key trust and jump-host details. Only one jump hop is supported; the jump-to-Telnet-device leg is unencrypted.

## Example: discovering and selecting a topology

First, create and select a private access-info definition through the human CLI. The example assumes `my_lab` is already selected.

```text
network-lab# configure
network-lab(config)# discover topology
Discovering topology from access-info 'my_lab'...
...
Topology candidate updated.
Review the candidate using 'show configuration'.
Commit is required to save the topology.
network-lab(config-topology-my_lab)# show configuration
...
network-lab(config-topology-my_lab)# commit
Commit complete.
network-lab(config-topology-my_lab)# root
network-lab(config)# running-config
network-lab(config-running)# topology my_lab
network-lab(config-running)# commit
Commit complete.
```

The two commits serve different purposes: **the first saves the discovered topology definition; the second selects it as active**.

**Discovery adds and updates information; it never deletes it.** `discover topology` enriches a topology candidate with what it can learn, and it does not synchronize the topology with the network.

Discovery is additive: retained information may be stale, partial results carry warnings, and contradictions are refused. It does not configure devices, auto-commit or auto-select the topology. See [CLI reference](docs/cli_reference.md#discovery-output-and-merge-rules) for details.

**First authorized read-only device request:**

> Use Network Lab MCP tools only. Open a managed terminal to `Router1`, run `show version`, read the response, and close only the session you created. Do not execute configuration commands or reveal credentials.

> **Permissions:** keep the AI client's normal approval controls enabled, particularly for device configuration and destructive operations. Bypass/never-ask modes are appropriate only when explicitly chosen for a fully controlled, isolated lab; they bypass client-side confirmation and are not prerequisites for using Network Lab MCP.

## Platform-aware engineering knowledge

The architecture is **vendor-neutral**, but the public examples and initial platform guidance focus on Cisco devices. The included `cisco_platform_guidance` Reference illustrates how reusable knowledge can be qualified by device family, software release, feature, and question type. It is selected by the sample configuration, not mandatory for all installations, and it does not fetch or validate documentation automatically.

Protocol theory may transfer across platforms, but command syntax, supported features, limitations, telemetry paths, and release-specific behavior require device-appropriate evidence. For example, telemetry paths should come from applicable YANG models, not guesses; the [Cisco YANG models repository](https://github.com/YangModels/yang/tree/main/vendor/cisco) is one possible reference source.

### Supported device types

| `device.type` | Platform | Topology Discovery |
|---|---|---|
| `iosxr` | Cisco IOS XR | LLDP + CDP |
| `iosxe` | Cisco IOS XE | LLDP + CDP |
| `ios` | Classic Cisco IOS | CDP |
| `nxos` | Cisco NX-OS | Not currently supported |
| `host` | Generic host / endpoint | Skipped |

A registered type does not imply that every platform capability, command, or discovery protocol is supported.

## Supported environments

The project runs on macOS and Linux, including Linux under WSL2. Native Windows is not supported. Installation and real-device verification are separate:

| Environment | Verification coverage |
|---|---|
| macOS (arm64) | Source and package installation, lifecycle and MCP; earlier real-lab SSH/Telnet jump workflows |
| Ubuntu 22.04 / 24.04 | Installation and lifecycle observations; see the Installation Guide for constraints and verification status |
| Windows 11 / WSL2 | Earlier source installation and specific real-lab workflows; new installation lifecycle not yet verified |
| Raspberry Pi OS (ARM64) | Earlier source installation, CLI and MCP; new installation lifecycle not yet verified |

See [Platform status](docs/installation.md#platform-status) and [Historical platform validation](docs/installation.md#historical-platform-validation). These are specific observations, not universal compatibility guarantees.

## Security and operational boundaries

See [SECURITY.md](SECURITY.md) for the complete trust model and vulnerability reporting guidance.

- **Private credentials:** no MCP tool exposes `access-info`. Terminal connections resolve credentials internally from the selected private definition.
- **Local CLI visibility:** `show configuration` and `show running-config` can display access-info passwords **in plaintext** for human lab use. Do not share that output.
- **Raw device output:** terminal results, logs and saved recordings are not universal secret-redaction mechanisms. Remote device echoes and output can contain sensitive information.
- **SSH/Telnet:** SSH key/agent and password authentication are supported; classic IOS-style Telnet authentication is lab-only because Telnet is unencrypted over the target leg.
- **Jump hosts:** one SSH jump hop is supported; ProxyJump is for SSH targets, while Telnet targets use SSH local port forwarding. Multi-hop chains are not supported.
- **Change control:** candidate/commit applies to local definition editing. Sending a configuration command to a real device through a terminal is a separate operation governed by the AI client's permissions and your lab procedures.
- **Repository hygiene:** `.gitignore` excludes common local operational data but is not a substitute for reviewing every change before publishing.

## Current limitations

- Discovery supports IOS XR, IOS XE, and classic IOS, but not NX-OS.
- No SNMP, NETCONF, RESTCONF, or generic discovery-plugin framework.
- No automatic pruning of any kind: Discovery only adds and updates, so stale devices, links and interfaces stay until you edit the topology or delete and rediscover it.
- L3 enrichment records directly observed IPv4 address and VRF information, not an inferred routed topology.
- `access-info` is edited through structured CLI commands, not the external YAML editor.
- SSH jump-server support is limited to one hop; Telnet-through-jump requires a compatible local Telnet client.
- Host keys of unregistered hops are registered on first use (TOFU, product known_hosts); changed or other-type keys are refused by managed terminals and replaced only by a human in the interactive `discover topology`. For Telnet over an SSH tunnel only the jump server's key applies. Legacy `ssh-rsa` (SHA-1) host keys are never enabled automatically (enable them for that host in your own ssh_config); the first key of a device cannot be verified independently (TOFU limit). The authentication-free probe used to fetch a first-use key may be seen by a device as a failed login; its effect on AAA, `login block-for` or source blocking has not been verified on real equipment (see [Installation Guide](docs/installation.md#historical-platform-validation) and [Connection architecture](docs/connection_architecture.md)).
- Scenario/Reference schemas are intentionally flexible; only `topology <name>` asks for confirmation on a case-only near-duplicate; on case-insensitive filesystems (default macOS) a case-only alias of an existing definition is refused for every definition kind.
- The November 2026 macOS and Windows/WSL2 real-lab E2E checks cover specific SSH and Telnet lab paths, not all disconnect/fault/restart scenarios, operating-system releases, or device types. Other Linux environments remain unverified for these exact jump workflows.
- Full cross-vendor operation and all forms of autonomous deployment are not claimed or validated.

Separate installations do not prevent simultaneous access to the same physical device. See [Installation Guide](docs/installation.md) for lifecycle and command-link limitations.

## Documentation

- [Installation, data management and lifecycle](docs/installation.md)
- [Architecture and configuration model](docs/architecture.md)
- [Connection architecture: OpenSSH, tmux, and Telnet](docs/connection_architecture.md)
- [MCP tool contract](docs/mcp_tools.md)
- [Terminal Recording design](docs/terminal_recording_design.md)
- [Terminal Recording administrator recovery](docs/terminal_recording_recovery.md)
- [Human CLI reference](docs/cli_reference.md)
- [Scenario and Reference format](docs/scenario_format.md)
- [Security policy](SECURITY.md)

## Contributing, feedback, and license

Issues, bug reports, and suggestions are welcome through [GitHub Issues](https://github.com/CiscoDevNet/network-lab-mcp-community/issues). See [CONTRIBUTING.md](CONTRIBUTING.md) for how to contribute and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community standards. Report security issues as described in [SECURITY.md](SECURITY.md), not through public issues. Guidance for AI coding agents working on this repository is in [AGENTS.md](AGENTS.md).

Run `show version` in the human CLI to inspect the local version, release date, installation type (Source checkout or Installed package), Git revision (Source Checkout only), platform, MCP SDK version, and license information.

Licensed under the **Apache License, Version 2.0** (SPDX: `Apache-2.0`). See [LICENSE](LICENSE).

License history: earlier revisions of this repository's history were published under the GNU General Public License v3.0. Those revisions are not relicensed retroactively by this change; the Apache License, Version 2.0 applies to the project going forward.
