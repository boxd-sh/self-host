"""The worker image of a [[worker_pools]] pool on GCP: ami.py's job on Compute
Engine. A private image with the release's worker installed and nothing of a
host or a cluster (ansible/worker-image.yml with images/gcp-worker/); a
pool's instances boot it and read the rest from Secret Manager at their first
boot.

One image per image spec (worker_pools.image_spec), labelled boxd-cluster,
boxd-role = worker and boxd-image-spec, named <cluster>-worker-<12 hex> (a
GCE name is at most 63 characters). apply builds it when the cluster has none
of the current spec: a builder instance of the pool's type in the cluster's
subnet, reached over IAP like the nodes, converged, stopped, its boot disk
made into the image, then deleted.
"""
import json
import os
import re
import subprocess
import tempfile
import time

from . import ami, ansible, assets, worker_pools
from .util import InstallError, log, run

BUILD_INPUTS = ami.BUILD_INPUTS + ("images/gcp-worker",)
ROLE_LABEL = "worker"
BUILDER_ROLE = "worker-image-build"
SSH_WAIT_SECS = 600
BUILD_TIMEOUT_SECS = 3600
NAME_SPEC_LEN = 12


def _gcloud(cfg, *args: str, check: bool = True, quiet: bool = True, fmt: str = "json"):
    cmd = ["gcloud", *args, f"--project={cfg.cloud['project']}", "--quiet"]
    if fmt:
        cmd.append(f"--format={fmt}")
    return run(cmd, capture=True, check=check, quiet=quiet)


def _json(res):
    return json.loads(res.stdout or "null")


def label_value(v: str) -> str:
    """A GCE label value: lowercase letters, digits, _ and -, at most 63."""
    return re.sub(r"[^a-z0-9_-]", "_", str(v).lower())[:63]


def spec(cfg, p: dict, assets_root: str) -> dict:
    kernel = assets.host_kernel_release(assets_root)
    if not kernel:
        raise InstallError("[[worker_pools]] needs a release with the boxd host kernel "
                           "(kernel/linux-image-*.deb); this one has none")
    inputs = ami.build_inputs_hash(inputs=BUILD_INPUTS)
    return {"image_spec": worker_pools.image_spec(cfg.assets_version, kernel, p, inputs),
            "assets_version": cfg.assets_version, "host_kernel": kernel,
            "os_image_generation": p["os_image_generation"], "build_inputs": inputs}


def image_name(cfg, image_spec: str) -> str:
    return f"{cfg.name}-worker-{image_spec[:NAME_SPEC_LEN]}"


def builder_name(cfg) -> str:
    return f"{cfg.name}-worker-image-build"


def _images(cfg, extra: str = "") -> list[dict]:
    flt = f"labels.boxd-cluster={cfg.name} AND labels.boxd-role={ROLE_LABEL}" + extra
    return _json(_gcloud(cfg, "compute", "images", "list", "--no-standard-images",
                         f"--filter={flt}")) or []


def find(cfg, image_spec: str) -> str | None:
    """The cluster's READY image of this spec, None when there is none."""
    imgs = sorted(_images(cfg, f" AND labels.boxd-image-spec={image_spec} AND status=READY"),
                  key=lambda i: i.get("creationTimestamp", ""))
    return imgs[-1]["name"] if imgs else None


def _ssh_proxy(cfg, zone: str) -> str:
    return (f"gcloud compute start-iap-tunnel %h %p --listen-on-stdin "
            f"--project={cfg.cloud['project']} --zone={zone} --verbosity=warning")


def _wait_ssh(cfg, state, name: str, zone: str) -> None:
    deadline = time.time() + SSH_WAIT_SECS
    while True:
        res = subprocess.run(
            ["ssh", "-o", f"ProxyCommand={_ssh_proxy(cfg, zone)}", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
             "-o", "ConnectTimeout=30", "-i", os.path.join(state.keys_dir, "boxd-deploy"),
             f"ubuntu@{name}", "true"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if res.returncode == 0:
            return
        if time.time() > deadline:
            raise InstallError(f"worker image: no ssh to builder {name} over IAP: "
                               f"{res.stderr.strip()[-300:]}")
        time.sleep(10)


def build(cfg, state, p: dict, tf_out: dict, assets_root: str, out_dir: str) -> str:
    """Build the image of `p`'s current spec; its name. The builder is deleted
    whatever happens."""
    from .clouds import gcp as gcp_cloud
    want = spec(cfg, p, assets_root)
    pool = (tf_out or {}).get("worker_pool_gcp") or {}
    if not pool.get("subnet"):
        raise InstallError("terraform has no worker_pool_gcp output: apply the "
                           "infrastructure with [[worker_pools]] first")
    base = gcp_cloud._resolve_boot_image(cfg)
    name = builder_name(cfg)
    zone = worker_pools.worker_zones(cfg.doc)[0]
    image = image_name(cfg, want["image_spec"])
    log(f"worker image: building {image} on a {p['machine_type']} in {zone} from "
        f"{base.rsplit('/', 1)[-1]} (release {want['assets_version']}, kernel "
        f"{want['host_kernel']})")
    # A builder an interrupted build left behind.
    _gcloud(cfg, "compute", "instances", "delete", name, f"--zone={zone}", check=False, fmt="")
    fd, keys = tempfile.mkstemp(prefix="boxd-ssh-keys-")
    with os.fdopen(fd, "w") as fh:
        fh.write(f"ubuntu:{state.deploy_pubkey().strip()}\n")
    try:
        args = ["compute", "instances", "create", name, f"--zone={zone}",
                f"--machine-type={p['machine_type']}", f"--image={base}",
                "--boot-disk-size=30GB", "--boot-disk-type=pd-ssd",
                f"--subnet={pool['subnet']}", "--no-address", "--enable-nested-virtualization",
                "--no-service-account", "--no-scopes",
                "--metadata=enable-oslogin=FALSE", f"--metadata-from-file=ssh-keys={keys}",
                f"--labels=boxd-cluster={cfg.name},boxd-role={BUILDER_ROLE}"]
        if p.get("min_cpu_platform"):
            args.append(f"--min-cpu-platform={p['min_cpu_platform']}")
        _gcloud(cfg, *args, quiet=False)
    finally:
        os.remove(keys)
    try:
        _wait_ssh(cfg, state, name, zone)
        _converge_builder(cfg, state, name, zone, want, assets_root, out_dir)
        _gcloud(cfg, "compute", "instances", "stop", name, f"--zone={zone}", fmt="")
        # An earlier attempt's image of the same name (one that never became READY).
        _gcloud(cfg, "compute", "images", "delete", image, check=False, fmt="")
        labels = {"boxd-cluster": cfg.name, "boxd-role": ROLE_LABEL,
                  "boxd-image-spec": want["image_spec"],
                  "boxd-assets-version": label_value(want["assets_version"]),
                  "boxd-host-kernel": label_value(want["host_kernel"]),
                  "boxd-os-image-generation": str(want["os_image_generation"])}
        _gcloud(cfg, "compute", "images", "create", image, f"--source-disk={name}",
                f"--source-disk-zone={zone}", f"--storage-location={cfg.cloud['region']}",
                "--labels=" + ",".join(f"{k}={v}" for k, v in labels.items()),
                f"--description=boxd worker {want['assets_version']}, kernel "
                f"{want['host_kernel']}", quiet=False, fmt="")
        _wait_image(cfg, image)
        log(f"worker image: {image} ready ({want['image_spec']})")
        return image
    finally:
        _gcloud(cfg, "compute", "instances", "delete", name, f"--zone={zone}", check=False,
                fmt="")
        log(f"worker image: builder {name} deleted")


def _wait_image(cfg, image: str) -> None:
    deadline = time.time() + BUILD_TIMEOUT_SECS
    while time.time() < deadline:
        res = _gcloud(cfg, "compute", "images", "describe", image, check=False)
        status = (_json(res) or {}).get("status") if res.returncode == 0 else None
        if status == "READY":
            return
        if status == "FAILED":
            raise InstallError(f"worker image: {image} FAILED")
        time.sleep(15)
    raise InstallError(f"worker image: {image} not READY after {BUILD_TIMEOUT_SECS}s")


def _converge_builder(cfg, state, name: str, zone: str, want: dict, assets_root: str,
                      out_dir: str) -> None:
    d = tempfile.mkdtemp(prefix="worker-image-", dir=out_dir)
    inv = os.path.join(d, "inventory.yml")
    with open(inv, "w") as fh:
        fh.write("all:\n  vars:\n    ansible_user: ubuntu\n"
                 f"    ansible_ssh_private_key_file: {state.keys_dir}/boxd-deploy\n"
                 "    ansible_ssh_common_args: >-\n"
                 f"      -o ProxyCommand=\"{_ssh_proxy(cfg, zone)}\"\n"
                 "      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null\n"
                 "  children:\n    worker_image:\n      hosts:\n"
                 f"        {name}: {{}}\n")
    node_vars = os.path.join(d, "vars.json")
    fd = os.open(node_vars, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({**ansible.node_assets_vars(cfg, assets_root),
                   "boxd_image_record": want, "boxd_image_cloud": "gcp"}, fh)
    run(["ansible-playbook", "-i", inv, "worker-image.yml",
         "-e", f"@{node_vars}",
         "-e", f"boxd_assets_dir={os.path.abspath(assets_root)}",
         "-e", f"boxd_host_kernel_release={want['host_kernel']}"],
        cwd=ansible.ANSIBLE_DIR)


def resolve(cfg, state, p: dict, assets_root: str) -> tuple[str | None, list[str]]:
    """ami.resolve: the image the pool's template should hold, without
    building; None when it has to be built."""
    want = spec(cfg, p, assets_root)
    rec = state.worker_pools().setdefault(p["name"], {})
    if rec.get("image_spec") == want["image_spec"] and rec.get("image"):
        return rec["image"], []
    image = find(cfg, want["image_spec"])
    if image is not None:
        _record(state, rec, image, want)
    return image, []


def ensure(cfg, state, p: dict, tf_out: dict, assets_root: str, out_dir: str) -> str:
    image, _ = resolve(cfg, state, p, assets_root)
    if image is None:
        want = spec(cfg, p, assets_root)
        image = build(cfg, state, p, tf_out, assets_root, out_dir)
        _record(state, state.worker_pools()[p["name"]], image, want)
    return image


def _record(state, rec: dict, image: str, want: dict) -> None:
    rec.update({"image": image, "image_spec": want["image_spec"],
                "assets_version": want["assets_version"], "host_kernel": want["host_kernel"]})
    state.save()


def prune(cfg, keep: str, in_use: set[str]) -> int:
    """ami.prune: the cluster's worker images no worker needs (not `keep`,
    not an image a pool boot disk was made from, not one still pending)."""
    n = 0
    for img in _images(cfg):
        if img["name"] == keep or img["name"] in in_use or img.get("status") == "PENDING":
            continue
        _gcloud(cfg, "compute", "images", "delete", img["name"], check=False, fmt="")
        log(f"worker image {img['name']} deleted (no worker uses it)")
        n += 1
    return n


def delete_all(cfg) -> None:
    """destroy: the cluster's worker images, and a builder left behind."""
    res = _gcloud(cfg, "compute", "images", "list", "--no-standard-images",
                  f"--filter=labels.boxd-cluster={cfg.name} AND labels.boxd-role={ROLE_LABEL}",
                  check=False)
    for img in (_json(res) or []) if res.returncode == 0 else []:
        _gcloud(cfg, "compute", "images", "delete", img["name"], check=False, fmt="")
    res = _gcloud(cfg, "compute", "instances", "list",
                  f"--filter=labels.boxd-cluster={cfg.name} AND labels.boxd-role={BUILDER_ROLE}",
                  check=False)
    left = (_json(res) or []) if res.returncode == 0 else []
    for i in left:
        _gcloud(cfg, "compute", "instances", "delete", i["name"],
                f"--zone={i['zone'].rsplit('/', 1)[-1]}", check=False, fmt="")
