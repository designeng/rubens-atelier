"""Flatten docker/seccomp-worker.json (Docker's format) into the OCI format Kubernetes reads.

A kubelet `Localhost` profile goes to the runtime as is: Docker's `archMap` and the `includes` /
`excludes` conditions are ignored there, so the original file would allow bpf, init_module and the
rest unconditionally. Here the conditions are resolved for the chart's worker: no capabilities,
amd64 or arm64, a kernel newer than 4.8.

    uv run python docker/oci_seccomp.py   # rewrites the chart's copy
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "docker/seccomp-worker.json"
TARGET = ROOT / "deploy/helm/rubens-atelier/files/seccomp-worker.json"
ARCHES = {"amd64", "x86", "x32", "arm64", "arm"}
ARCHITECTURES = ["SCMP_ARCH_X86_64", "SCMP_ARCH_X86", "SCMP_ARCH_X32", "SCMP_ARCH_AARCH64", "SCMP_ARCH_ARM"]
KNOWN_CONDITIONS = {"caps", "arches", "minKernel"}


def applies(rule: dict) -> bool:
    includes, excludes = rule.get("includes") or {}, rule.get("excludes") or {}
    if unknown := (set(includes) | set(excludes)) - KNOWN_CONDITIONS:
        raise ValueError(f"unknown seccomp conditions: {sorted(unknown)}")
    if includes.get("caps"):  # the worker has none, so `excludes.caps` never matches either
        return False
    if includes.get("arches") and not ARCHES & set(includes["arches"]):
        return False
    return not ARCHES & set(excludes.get("arches") or [])


def flatten(profile: dict) -> dict:
    keep = ("names", "action", "errnoRet", "args")
    return {
        "defaultAction": profile["defaultAction"],
        "defaultErrnoRet": profile["defaultErrnoRet"],
        "architectures": ARCHITECTURES,
        "syscalls": [{k: r[k] for k in keep if k in r} for r in profile["syscalls"] if applies(r)],
    }


def render() -> str:
    return json.dumps(flatten(json.loads(SOURCE.read_text())), indent=1) + "\n"


if __name__ == "__main__":
    TARGET.write_text(render())
