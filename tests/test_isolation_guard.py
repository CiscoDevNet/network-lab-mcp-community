# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Self-tests of the isolation guard. Nothing here contacts a tmux server: the
guard rejects before execution, and accepted calls use `tmux -V`."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import isolation_guard as guard

RUN = str(Path(__file__).resolve().parent / "isolated_run.py")


def isolated(code: str, *extra_env: str) -> subprocess.CompletedProcess:
    """Run python code inside a fresh isolation root through the launcher."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH",)}
    env.update(dict(item.split("=", 1) for item in extra_env))
    return subprocess.run(
        [sys.executable, RUN, "--", sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60
    )


def test_this_run_is_confined_to_an_isolation_root():
    root = Path(os.environ[guard.ROOT_ENV]).resolve()
    for key in ("HOME", "TMUX_TMPDIR", "XDG_RUNTIME_DIR", "TMPDIR", "PIPX_HOME", "PIPX_BIN_DIR"):
        assert Path(os.path.realpath(os.environ[key])).is_relative_to(root), key
    assert Path(os.environ["HOME"]).resolve() != guard.real_home()
    for key in ("TMUX", "TMUX_PANE", "NETWORK_LAB_HOME"):
        assert key not in os.environ


def test_launcher_scrubs_real_installation_variables():
    out = isolated(
        "import os;print(sorted(k for k in ('TMUX','TMUX_PANE','NETWORK_LAB_HOME','VIRTUAL_ENV','SSH_AUTH_SOCK') if k in os.environ))",
        "TMUX=/x,1,0", "TMUX_PANE=%1", "NETWORK_LAB_HOME=/real/home", "VIRTUAL_ENV=/real/venv", "SSH_AUTH_SOCK=/real/agent",
    )
    assert out.stdout.strip() == "[]", out


def test_child_python_processes_carry_the_guard():
    code = (
        "import subprocess,sys\n"
        "try:\n subprocess.run(['tmux','-S','/tmp/outside-socket','-V'])\n print('NOT-REFUSED')\n"
        "except Exception as e:\n print(type(e).__name__)\n"
        "r=subprocess.run([sys.executable,'-c',"
        "'import subprocess\\ntry:\\n subprocess.run([\"tmux\",\"-S\",\"/tmp/x\",\"-V\"])\\n print(\"NOT-REFUSED\")\\nexcept Exception as e:\\n print(type(e).__name__)'],"
        "capture_output=True,text=True);print(r.stdout.strip())"
    )
    out = isolated(code)
    assert out.stdout.split() == ["IsolationViolation", "IsolationViolation"], out


def test_default_socket_directory_outside_root_is_refused():
    out = isolated(
        "import os,subprocess\nos.environ.pop('TMUX_TMPDIR')\n"
        "try:\n subprocess.run(['tmux','-L','network-lab-mcp','list-sessions'])\n print('NOT-REFUSED')\n"
        "except Exception as e:\n print(type(e).__name__)"
    )
    assert out.stdout.strip() == "IsolationViolation", out


def test_explicit_env_for_a_child_must_stay_isolated():
    out = isolated(
        "import subprocess\n"
        "for env in ({'PATH':'/usr/bin'},{'TMUX_TMPDIR':'/var/tmp'},{'TMUX':'/x'}):\n"
        " try:\n  subprocess.run(['tmux','-L','n','-V'],env=env);print('NOT-REFUSED')\n"
        " except Exception as e:\n  print(type(e).__name__)"
    )
    assert out.stdout.split() == ["IsolationViolation"] * 3, out


def test_symlink_pointing_outside_the_root_is_refused():
    out = isolated(
        "import os,subprocess\nroot=os.environ['NETWORK_LAB_TEST_ISOLATION_ROOT']\n"
        "os.symlink('/tmp',root+'/link')\n"
        "try:\n subprocess.run(['tmux','-S',root+'/link/s','-V']);print('NOT-REFUSED')\n"
        "except Exception as e:\n print(type(e).__name__)"
    )
    assert out.stdout.strip() == "IsolationViolation", out


def test_isolated_tmux_calls_are_not_obstructed_and_use_the_isolated_directory():
    out = isolated(
        "import os,subprocess\n"
        "r=subprocess.run(['tmux','-L','network-lab-mcp','-V'],capture_output=True,text=True);print(r.returncode)\n"
        "r=subprocess.run(['tmux','-S',os.environ['TMUX_TMPDIR']+'/s','-V'],capture_output=True,text=True);print(r.returncode)\n"
        "print(os.environ['TMUX_TMPDIR'].startswith(os.environ['NETWORK_LAB_TEST_ISOLATION_ROOT']))"
    )
    assert out.stdout.split() == ["0", "0", "True"], out


def test_launcher_removes_only_the_root_it_created(tmp_path):
    kept = tmp_path / "mine"
    kept.mkdir()
    subprocess.run([sys.executable, RUN, "--root", str(kept), "--", sys.executable, "-c", "pass"], check=True)
    assert kept.is_dir()
    out = isolated("import os;print(os.environ['NETWORK_LAB_TEST_ISOLATION_ROOT'])")
    assert not Path(out.stdout.strip()).exists()


def test_install_refuses_a_home_outside_the_root(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    code = (
        "import sys;sys.path.insert(0,%r)\nimport isolation_guard as g, os\n"
        "try:\n g.install(%r)\nexcept g.IsolationViolation as e:\n print('REFUSED')\n"
    ) % (str(Path(__file__).resolve().parent), str(other))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={"PATH": os.environ["PATH"], "HOME": str(guard.real_home())})
    assert out.stdout.strip() == "REFUSED", out


def test_remote_access_programs_outside_the_root_are_refused_however_they_are_started():
    code = (
        "import os,subprocess\n"
        "for argv in (['ssh','-V'],['/usr/bin/ssh','-V'],['/usr/bin/telnet'],['scp','x','y'],['sshd','-t'],['ping','-c1','192.0.2.1']):\n"
        " try:\n  subprocess.run(argv);print('NOT-REFUSED')\n"
        " except Exception as e:\n  print(type(e).__name__)\n"
        "for call in (lambda: os.execv('/usr/bin/ssh',['ssh','-V']), lambda: os.execvp('ssh',['ssh','-V']),"
        " lambda: os.posix_spawn('/usr/bin/ssh',['ssh','-V'],{})):\n"
        " try:\n  call();print('NOT-REFUSED')\n"
        " except Exception as e:\n  print(type(e).__name__)\n"
    )
    out = isolated(code)
    assert out.stdout.split() == ["IsolationViolation"] * 9, out


def test_a_wrapper_inside_the_root_may_run_but_a_link_to_the_system_tool_may_not():
    code = (
        "import os,subprocess\nroot=os.environ['NETWORK_LAB_TEST_ISOLATION_ROOT']\n"
        "w=root+'/ssh'\nopen(w,'w').write('#!/bin/sh\\necho wrapper-ran\\n');os.chmod(w,0o700)\n"
        "print(subprocess.run([w],capture_output=True,text=True).stdout.strip())\n"
        "os.symlink('/usr/bin/ssh',root+'/ssh-link-name')\nos.rename(root+'/ssh-link-name',root+'/bin/ssh') if os.path.isdir(root+'/bin') else None\n"
        "link=root+'/bin/ssh'\n"
        "try:\n subprocess.run([link,'-V']);print('NOT-REFUSED')\n"
        "except Exception as e:\n print(type(e).__name__)\n"
    )
    out = isolated(code)
    assert out.stdout.split() == ["wrapper-ran", "IsolationViolation"], out


def test_launcher_discards_the_inherited_pythonpath_and_real_test_switches():
    out = isolated(
        "import os;print(os.environ['PYTHONPATH'].count(os.pathsep),sorted(k for k in ('NETWORK_LAB_REAL_TESTS','SSH_ASKPASS','GIT_SSH_COMMAND') if k in os.environ))",
        "NETWORK_LAB_REAL_TESTS=1", "SSH_ASKPASS=/x", "GIT_SSH_COMMAND=ssh",
    )
    assert out.stdout.strip() == "0 []", out
    # (the test's own PYTHONPATH is removed by isolated(); an explicit one given to the launcher is kept after the guard's)
    code = "import os;print(os.environ['PYTHONPATH'].split(os.pathsep)[1:])"
    proc = subprocess.run(
        [sys.executable, RUN, "--pythonpath", "/explicit/dir", "--", sys.executable, "-c", code],
        capture_output=True, text=True, env={**os.environ, "PYTHONPATH": "/inherited/dir"}, timeout=60,
    )
    assert proc.stdout.strip() == "['/explicit/dir']", proc


def test_a_deliberate_real_lab_run_keeps_its_switch_and_may_start_remote_tools_but_not_other_sockets():
    code = (
        "import os,subprocess\n"
        "print(os.environ.get('NETWORK_LAB_REAL_TESTS'))\n"
        "print(subprocess.run(['ssh','-V'],capture_output=True,text=True).returncode)\n"
        "try:\n subprocess.run(['tmux','-S','/tmp/outside-probe','-V']);print('NOT-REFUSED')\n"
        "except Exception as e:\n print(type(e).__name__)\n"
    )
    root = guard.new_root()
    try:
        env = {**guard.environment(root), "NETWORK_LAB_REAL_TESTS": "1", guard.REMOTE_ACCESS_ENV: "allowed",
               "PYTHONPATH": str(Path(__file__).resolve().parent / "isolation_site")}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)
    assert out.stdout.split() == ["1", "0", "IsolationViolation"], out


def test_launcher_ends_the_tmux_servers_of_the_root_it_created():
    code = (
        "import os,subprocess\n"
        "subprocess.run(['tmux','-L','probe','new-session','-d','-s','s1','sleep','300'],check=True)\n"
        "r=subprocess.run(['tmux','-L','probe','display-message','-p','#{pid}'],capture_output=True,text=True)\n"
        "print(r.stdout.strip())\n"
    )
    out = isolated(code)
    pid = int(out.stdout.strip())
    gone = False
    import time
    for _ in range(50):
        probe = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
        if not probe.stdout.strip():
            gone = True
            break
        time.sleep(0.1)
    assert gone, "the tmux server of the removed isolation root is still running"


def test_a_private_disposable_tmux_directory_is_accepted_only_when_the_launcher_allows_it_and_it_is_private(tmp_path):
    outside = Path(tempfile.mkdtemp(prefix="nlmx-", dir="/tmp"))
    os.chmod(outside, 0o700)
    open_dir = Path(tempfile.mkdtemp(prefix="nlmx-", dir="/tmp"))
    os.chmod(open_dir, 0o755)
    try:
        code = (
            "import os,subprocess\n"
            "def probe(d):\n"
            " try:\n  return subprocess.run(['tmux','-L','n','-V'],env={'PATH':os.environ['PATH'],'TMUX_TMPDIR':d},capture_output=True).returncode\n"
            " except Exception as e:\n  return type(e).__name__\n"
            "print(probe(%r)); print(probe(%r)); print(probe('/tmp')); print(probe('/var/tmp'))\n" % (str(outside), str(open_dir))
        )
        refused = isolated(code)
        allowed = subprocess.run(
            [sys.executable, RUN, "--private-tmux-dir", "/tmp:nlmx-", "--", sys.executable, "-c", code],
            capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, timeout=60,
        )
    finally:
        shutil.rmtree(outside, ignore_errors=True)
        shutil.rmtree(open_dir, ignore_errors=True)
    assert refused.stdout.split() == ["IsolationViolation"] * 4, refused
    assert allowed.stdout.split() == ["0", "IsolationViolation", "IsolationViolation", "IsolationViolation"], allowed
