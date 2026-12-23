"""The chart's seccomp profile is generated from the one compose uses; the two must not drift."""

import json
import runpy

from app.config import ROOT

script = runpy.run_path(str(ROOT / "docker/oci_seccomp.py"))


def allowed() -> set[str]:
    profile = json.loads(script["TARGET"].read_text())
    return {n for r in profile["syscalls"] if r["action"] == "SCMP_ACT_ALLOW" for n in r["names"]}


def test_chart_profile_is_up_to_date():
    assert script["TARGET"].read_text() == script["render"](), "run: uv run python docker/oci_seccomp.py"


def test_chart_profile_keeps_what_bubblewrap_needs():
    assert {"unshare", "clone", "mount", "umount2", "pivot_root", "sethostname"} <= allowed()


def test_chart_profile_drops_syscalls_that_docker_allows_only_with_a_capability():
    assert not {"bpf", "init_module", "reboot", "perf_event_open", "open_by_handle_at"} & allowed()
