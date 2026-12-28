"""kind node images with every container image an incident needs already inside.

Without this, each node of each cluster pulls its images from public
registries. That is slow, and Docker Hub's anonymous pull limit would stop a
machine that starts dozens of clusters. This follows what `kind build
node-image` does: start the base image, let its containerd fetch the content,
commit the container.
"""

from __future__ import annotations

import fcntl
import hashlib
import platform
import subprocess
from pathlib import Path

from common.harness import REPO, InfraError, log, sh, wait_until

CACHE = REPO / "runs" / "cache"


def canonical(ref: str) -> str:
    """Docker's short names, spelled the way containerd stores them."""
    first, _, rest = ref.partition("/")
    if not rest:
        return f"docker.io/library/{ref}"
    if "." in first or ":" in first or first == "localhost":
        return ref
    return f"docker.io/{ref}"


def host_platform() -> str:
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
    return f"linux/{arch[platform.machine()]}"


def bake(base: str, external: list[str], local: list[str]) -> str:
    """Return the tag of a node image holding `external` (pulled) and `local` (built here)."""
    ids = [sh(["docker", "image", "inspect", "-f", "{{.Id}}", i]).stdout.decode().strip()
           for i in local]
    key = hashlib.sha256("\n".join([base, *sorted(external), *ids]).encode()).hexdigest()[:12]
    tag = f"lab-node:{key}"
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "bake.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sh(["docker", "image", "inspect", tag], check=False).returncode == 0:
            return tag
        _bake(tag, base, external, local)
    return tag


def _bake(tag: str, base: str, external: list[str], local: list[str]) -> None:
    log(f"baking node image {tag} ({len(external)} pulled, {len(local)} local images)")
    box = f"lab-bake-{tag.split(':')[1]}"
    sh(["docker", "rm", "-f", "-v", box], check=False)
    sh(["docker", "run", "-d", "--name", box, "--entrypoint", "sleep",
        "--security-opt", "seccomp=unconfined", base, "infinity"], timeout=900)
    try:
        sh(["docker", "exec", "-d", box, "containerd"])
        wait_until("containerd in the bake container", lambda: sh(
            ["docker", "exec", box, "ctr", "info"], check=False).returncode == 0, 60)
        for ref in external:
            sh(["docker", "exec", box, "ctr", "--namespace=k8s.io", "content", "fetch",
                f"--platform={host_platform()}", canonical(ref)], timeout=900)
        for ref in local:
            _import_local(box, ref)
        have = sh(["docker", "exec", box, "ctr", "--namespace=k8s.io", "images", "list", "-q"]
                  ).stdout.decode().split()
        missing = [r for r in map(canonical, [*external, *local]) if r not in have]
        if missing:
            raise InfraError(f"baked node image lacks {missing}")
        sh(["docker", "exec", box, "pkill", "containerd"])
        sh(["docker", "commit", "--change",
            'ENTRYPOINT [ "/usr/local/bin/entrypoint", "/sbin/init" ]', box, tag], timeout=900)
    finally:
        sh(["docker", "rm", "-f", "-v", box], check=False)


def _import_local(box: str, ref: str) -> None:
    save = subprocess.Popen(["docker", "save", ref], stdout=subprocess.PIPE)
    load = subprocess.run(
        ["docker", "exec", "-i", box, "ctr", "--namespace=k8s.io", "images", "import",
         "--no-unpack", "--digests", "-"], stdin=save.stdout, capture_output=True, timeout=900)
    if save.wait() or load.returncode:
        raise InfraError(f"cannot load {ref} into the node image: {load.stderr.decode()[-500:]}")


def marker(incident: str) -> Path:
    """File naming the image that `prepare` baked for an incident."""
    return CACHE / f"node-image-{incident}.txt"
