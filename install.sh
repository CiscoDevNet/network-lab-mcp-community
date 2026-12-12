#!/usr/bin/env bash
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
# Installer for a Source Checkout of Network Lab MCP.
#
# Installs this checkout into its own .venv as an editable installation,
# creates settings.yaml for a NEW checkout, and links the network-lab and
# network-lab-mcp commands into a user-level bin directory.
#
# It never uses sudo, never edits shell configuration or MCP client
# configuration, never deletes an existing .venv, lab/ or logs/, and never
# overwrites a command that something else owns.
#
# Environment:
#   PYTHON               Python (3.10+) used to create a new .venv (default: python3)
#   NETWORK_LAB_BIN_DIR  directory for the command links (default: ~/.local/bin)
#
# Exit status:
#   0  installed, initialized, and the commands resolve on PATH to this checkout
#   1  installation or verification failed
#   2  installed, but initialization was refused (see the message)
#   3  installed and initialized, but a command could not be linked or is not
#      selected on PATH (the absolute paths are printed)
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
VENV="$REPO/.venv"
VENV_PY="$VENV/bin/python"
BIN_DIR="${NETWORK_LAB_BIN_DIR:-$HOME/.local/bin}"
COMMANDS=(network-lab network-lab-mcp)

usage() {
  cat <<'USAGE'
Usage: ./install.sh

Installs this Source Checkout into its own .venv (editable), creates
settings.yaml for a new checkout, and links network-lab and network-lab-mcp
into a user-level bin directory. No sudo; shell and MCP client configuration
are never modified; existing commands owned by something else are not replaced.

Environment:
  PYTHON               Python 3.10+ used to create a new .venv (default: python3)
  NETWORK_LAB_BIN_DIR  directory for the command links (default: ~/.local/bin)

Exit status:
  0  installed, initialized, commands resolve on PATH to this checkout
  1  installation or verification failed
  2  installed, but initialization was refused
  3  installed, but a command could not be linked or is not selected on PATH
USAGE
}

if [ "$#" -gt 0 ]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unrecognized argument '$1' (see --help)" >&2; exit 64 ;;
  esac
fi

say() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

STATUS_INSTALL="not run"
STATUS_VERIFY="not run"
STATUS_INIT="not run"
STATUS_EXPOSE="not run"
STATUS_PATH="not run"
EXIT_CODE=0

report() {
  say ""
  say "Summary"
  say "  Package installation : $STATUS_INSTALL"
  say "  Context verification : $STATUS_VERIFY"
  say "  Initialization       : $STATUS_INIT"
  say "  Entry point exposure : $STATUS_EXPOSE"
  say "  PATH resolution      : $STATUS_PATH"
  say ""
  say "Absolute paths of this checkout's commands (always usable, even without PATH changes):"
  for c in "${COMMANDS[@]}"; do say "  $VENV/bin/$c"; done
}

# ---- 1. Checkout and Python ------------------------------------------------

[ -f "$REPO/pyproject.toml" ] && grep -q '^name = "network-lab-mcp"' "$REPO/pyproject.toml" \
  && [ -d "$REPO/src/network_lab_mcp" ] || die "$REPO is not a Network Lab MCP source checkout."

py_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; }

if [ -e "$VENV" ] || [ -L "$VENV" ]; then
  [ -x "$VENV_PY" ] || die "$VENV exists but has no usable Python. It was not changed; move it aside or repair it, then run this installer again."
  py_ok "$VENV_PY" || die "The Python in $VENV is older than 3.10 or does not run. It was not changed; move it aside and run this installer again."
  [ -f "$VENV/pyvenv.cfg" ] || die "$VENV is not a Python virtual environment (no pyvenv.cfg). It was not changed."
  # An environment that already holds an editable installation of a DIFFERENT
  # checkout belongs to that checkout; never repoint it.
  other="$("$VENV_PY" - "$REPO" <<'PY' 2>/dev/null
import json, os, sys
from importlib import metadata
try:
    raw = metadata.distribution("network-lab-mcp").read_text("direct_url.json")
except metadata.PackageNotFoundError:
    raw = None
if raw:
    info = json.loads(raw)
    url = info.get("url", "")
    if info.get("dir_info", {}).get("editable") and url.startswith("file://"):
        from urllib.parse import unquote, urlparse
        path = unquote(urlparse(url).path)
        if os.path.realpath(path) != os.path.realpath(sys.argv[1]):
            print(path)
PY
)"
  [ -z "$other" ] || die "$VENV already holds an editable installation of '$other'. It was not changed; it belongs to that checkout."
else
  PYTHON_BIN="${PYTHON:-python3}"
  command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "Python 3.10 or newer is required ('$PYTHON_BIN' not found)."
  py_ok "$PYTHON_BIN" || die "Python 3.10 or newer is required ('$PYTHON_BIN' is older)."
  say "Creating $VENV ..."
  "$PYTHON_BIN" -m venv "$VENV" || die "Could not create the virtual environment (on Debian/Ubuntu install python3-venv)."
fi

# ---- 2. System dependencies (reported, never installed) --------------------

command -v tmux >/dev/null 2>&1 || warn "tmux was not found. It is required for terminal sessions (macOS: brew install tmux; Debian/Ubuntu: sudo apt install tmux). Nothing was installed."
command -v ssh >/dev/null 2>&1 || warn "The OpenSSH client (ssh) was not found; it is required to reach SSH devices."
command -v telnet >/dev/null 2>&1 || say "Note: telnet was not found; it is only needed for Telnet devices."

# ---- 3. Editable installation ----------------------------------------------

say "Installing Network Lab MCP into $VENV as an editable installation ..."
if "$VENV_PY" -m pip install --disable-pip-version-check -e "$REPO"; then
  STATUS_INSTALL="OK (editable)"
else
  STATUS_INSTALL="FAILED"; report; exit 1
fi

# ---- 4. Verify that the installation resolves to THIS checkout -------------

for c in "${COMMANDS[@]}"; do
  [ -x "$VENV/bin/$c" ] || { STATUS_VERIFY="FAILED"; report; die "$VENV/bin/$c was not created."; }
  head -n 1 "$VENV/bin/$c" | grep -qF "$VENV_PY" || { STATUS_VERIFY="FAILED"; report; die "$VENV/bin/$c does not use $VENV_PY."; }
done
if out="$("$VENV_PY" -m network_lab_mcp.initialization verify --expect-root "$REPO" 2>&1)"; then
  STATUS_VERIFY="OK"; say "$out"
else
  STATUS_VERIFY="FAILED"; printf '%s\n' "$out" >&2; report
  die "The installation does not resolve to this Source Checkout; nothing was initialized."
fi

# ---- 5. Initialization of a NEW checkout -----------------------------------

if out="$("$VENV_PY" -m network_lab_mcp.initialization source-checkout --expect-root "$REPO" 2>&1)"; then
  STATUS_INIT="OK ($out)"
else
  rc=$?
  STATUS_INIT="REFUSED"; printf '%s\n' "$out" >&2
  EXIT_CODE=2
fi

# ---- 6. Command exposure (never overwrite) ---------------------------------

resolve() { "$VENV_PY" -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"; }

classify_existing() { # $1 = path of the existing entry, $2 = our command path
  local entry="$1" ours="$2" target
  if [ -L "$entry" ]; then
    target="$(resolve "$entry")"
    if [ "$target" = "$(resolve "$ours")" ]; then echo "ours"; return; fi
    case "$target" in
      */pipx/venvs/*|*/pipx/venvs) echo "pipx"; return ;;
      */.venv/bin/*) echo "other-checkout"; return ;;
    esac
  fi
  echo "unknown"
}

mkdir -p "$BIN_DIR" 2>/dev/null || true
if [ ! -d "$BIN_DIR" ] || [ ! -w "$BIN_DIR" ]; then
  STATUS_EXPOSE="SKIPPED ($BIN_DIR is not a writable directory)"
  [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=3
else
  expose_ok=0; expose_conflict=0
  for c in "${COMMANDS[@]}"; do
    dest="$BIN_DIR/$c"; src="$VENV/bin/$c"
    if [ -e "$dest" ] || [ -L "$dest" ]; then
      owner="$(classify_existing "$dest" "$src")"
      if [ "$owner" = "ours" ]; then
        expose_ok=$((expose_ok + 1))
      else
        expose_conflict=$((expose_conflict + 1))
        warn "$dest already exists and is owned by: $owner. It was not changed. Use $src directly."
      fi
    else
      if ln -s "$src" "$dest"; then expose_ok=$((expose_ok + 1)); else expose_conflict=$((expose_conflict + 1)); warn "Could not create $dest."; fi
    fi
  done
  if [ "$expose_conflict" -eq 0 ]; then
    STATUS_EXPOSE="OK (links in $BIN_DIR)"
  else
    STATUS_EXPOSE="CONFLICT ($expose_conflict command(s) not linked; $expose_ok linked)"
    [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=3
  fi
fi

# ---- 7. PATH resolution ----------------------------------------------------

path_problem=0
for c in "${COMMANDS[@]}"; do
  found="$(command -v "$c" 2>/dev/null || true)"
  if [ -z "$found" ]; then
    path_problem=1; warn "'$c' is not found on PATH."
  elif [ "$(resolve "$found")" != "$(resolve "$VENV/bin/$c")" ]; then
    path_problem=1; warn "'$c' on PATH resolves to $found, which is not this checkout's command."
  fi
done
if [ "$path_problem" -eq 0 ]; then
  STATUS_PATH="OK"
else
  STATUS_PATH="ATTENTION (see warnings)"
  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) say "To use the commands by name, add $BIN_DIR to PATH in your shell configuration, for example:"
       say "  export PATH=\"$BIN_DIR:\$PATH\"   # this installer does not edit your shell configuration" ;;
  esac
  [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=3
fi

report
case "$EXIT_CODE" in
  0) say "Installation complete. Try: network-lab doctor" ;;
  2) say "Installed, but initialization was refused. Nothing was overwritten." ;;
  3) say "Installed and initialized. Some commands are not selected by name; use the absolute paths above." ;;
esac
exit "$EXIT_CODE"
