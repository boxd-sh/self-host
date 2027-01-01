"""The worker image of a [[worker_pools]] pool: an AMI with the release's
worker installed and nothing of a host or a cluster (ansible/worker-image.yml,
images/aws-worker/). A pool's instances boot it; their first boot reads the
rest from SSM (worker_pools.spec_values).

One image per image spec (worker_pools.image_spec): the release, its host
kernel, the pool's os_image_generation and the build's own files. apply looks
for the cluster's image of the current spec (tags boxd:cluster and
boxd:image-spec) and builds it when there is none: about 10 minutes, on a
builder instance of the pool's type in the cluster's private subnet, reached
over SSM like the nodes. `./boxd-install aws build-ami` does the same on its
own.
"""
import hashlib
import json
import os
import tempfile
import time

from . import ansible, assets, worker_pools
from .util import InstallError, log, run

ROOT = os.path.join(os.path.dirname(__file__), "..")
# What the image is made of besides the release: a change to any of these
# files is a new image spec.
BUILD_INPUTS = ("images/aws-worker", "ansible/worker-image.yml", "ansible/ansible.cfg",
                "ansible/action_plugins", "ansible/group_vars/all.yml",
                "ansible/group_vars/worker.yml", "ansible/roles/boxd-common",
                "ansible/roles/docker", "ansible/roles/boxd-worker")
BUILD_TIMEOUT_SECS = 3600
ROLE_TAG = "worker"


def build_inputs_hash(root: str = ROOT, inputs: tuple[str, ...] = BUILD_INPUTS) -> str:
    h = hashlib.sha256()
    for top in inputs:
        base = os.path.join(root, top)
        paths = [base] if os.path.isfile(base) else sorted(
            os.path.join(d, f) for d, dirs, files in os.walk(base)
            for f in files if "__pycache__" not in d and not f.endswith(".pyc"))
        for p in paths:
            rel = os.path.relpath(p, root)
            with open(p, "rb") as fh:
                h.update(rel.encode() + b"\0" + hashlib.sha256(fh.read()).digest())
    return h.hexdigest()[:worker_pools.HASH_LEN]


def spec(cfg, p: dict, assets_root: str) -> dict:
    """The image's identity, and what its tags say."""
    kernel = assets.host_kernel_release(assets_root)
    if not kernel:
        raise InstallError("[[worker_pools]] needs a release with the boxd host kernel "
                           "(kernel/linux-image-*.deb); this one has none")
    inputs = build_inputs_hash()
    return {"image_spec": worker_pools.image_spec(cfg.assets_version, kernel, p, inputs),
            "assets_version": cfg.assets_version, "host_kernel": kernel,
            "os_image_generation": p["os_image_generation"], "build_inputs": inputs}


def _aws(cfg, *args: str, capture: bool = True, check: bool = True, quiet: bool = False):
    return run(["aws", "--region", cfg.cloud["region"], "--output", "json", *args],
               capture=capture, check=check, quiet=quiet)


def _json(res) -> dict:
    return json.loads(res.stdout or "{}")


def find(cfg, image_spec: str) -> str | None:
    """The cluster's available image of this spec, None when there is none."""
    out = _json(_aws(cfg, "ec2", "describe-images", "--owners", "self", "--filters",
                     f"Name=tag:boxd:cluster,Values={cfg.name}",
                     f"Name=tag:boxd:role,Values={ROLE_TAG}",
                     f"Name=tag:boxd:image-spec,Values={image_spec}",
                     "Name=state,Values=available", quiet=True))
    images = sorted(out.get("Images", []), key=lambda i: i.get("CreationDate", ""))
    return images[-1]["ImageId"] if images else None


def check_own(cfg, ami: str, want: dict) -> list[str]:
    """[[worker_pools]] ami = "...": an image of your own must have been made
    for this release (its boxd:assets-version tag), or the pool's workers
    would run another release than the cluster. Warnings, not errors: the
    workers are upgraded in place at the next apply anyway."""
    out = _json(_aws(cfg, "ec2", "describe-images", "--image-ids", ami, quiet=True))
    if not out.get("Images"):
        raise InstallError(f"[[worker_pools]] ami {ami} not found in {cfg.cloud['region']}")
    tags = {t["Key"]: t["Value"] for t in out["Images"][0].get("Tags", [])}
    if tags.get("boxd:role") != ROLE_TAG or tags.get("boxd:cluster") != cfg.name:
        raise InstallError(
            f"[[worker_pools]] ami {ami} needs the tags boxd:role = {ROLE_TAG} and boxd:cluster "
            f"= {cfg.name}: the autoscaler may launch only images tagged so (its IAM policy)")
    warns = []
    if tags.get("boxd:assets-version") != want["assets_version"]:
        warns.append(f"[[worker_pools]] ami {ami} is tagged boxd:assets-version "
                     f"{tags.get('boxd:assets-version')!r}, not this release "
                     f"{want['assets_version']}: new workers start on it and apply upgrades them")
    if tags.get("boxd:host-kernel") != want["host_kernel"]:
        warns.append(f"[[worker_pools]] ami {ami} is tagged boxd:host-kernel "
                     f"{tags.get('boxd:host-kernel')!r}, not {want['host_kernel']}")
    return warns


def build(cfg, state, p: dict, tf_out: dict, assets_root: str, out_dir: str) -> str:
    """Build the image of `p`'s current spec; its id. The builder instance is
    terminated whatever happens."""
    want = spec(cfg, p, assets_root)
    b = tf_out.get("worker_image_build")
    if not b:
        raise InstallError("terraform has no worker_image_build output: apply the "
                           "infrastructure with [[worker_pools]] first")
    from .clouds import aws as aws_cloud
    base = aws_cloud._resolve_ami(cfg)
    name = f"{cfg.name}-worker-{want['image_spec']}"
    tags = [{"Key": "boxd:cluster", "Value": cfg.name},
            {"Key": "boxd:role", "Value": "worker-image-build"},
            {"Key": "Name", "Value": f"{cfg.name}-worker-image-build"}]
    log(f"worker image: building {name} on a {p['machine_type']} from {base} "
        f"(release {want['assets_version']}, kernel {want['host_kernel']})")
    res = _aws(cfg, "ec2", "run-instances", "--image-id", base, "--instance-type",
               p["machine_type"], "--subnet-id", b["subnet_id"], "--security-group-ids",
               b["security_group_id"], "--iam-instance-profile", f"Name={b['instance_profile']}",
               "--key-name", b["key_name"], "--count", "1",
               "--cpu-options", "NestedVirtualization=enabled",
               "--metadata-options", "HttpTokens=required,HttpPutResponseHopLimit=1,HttpEndpoint=enabled",
               "--block-device-mappings",
               json.dumps([{"DeviceName": "/dev/sda1",
                            "Ebs": {"VolumeSize": 30, "VolumeType": "gp3",
                                    "DeleteOnTermination": True}}]),
               "--tag-specifications",
               json.dumps([{"ResourceType": "instance", "Tags": tags},
                           {"ResourceType": "volume", "Tags": tags}]))
    iid = _json(res)["Instances"][0]["InstanceId"]
    log(f"worker image: builder {iid}")
    try:
        _aws(cfg, "ec2", "wait", "instance-status-ok", "--instance-ids", iid, capture=False)
        _wait_ssm(cfg, iid)
        _converge_builder(cfg, state, iid, want, assets_root, out_dir)
        _aws(cfg, "ec2", "stop-instances", "--instance-ids", iid, quiet=True)
        _aws(cfg, "ec2", "wait", "instance-stopped", "--instance-ids", iid, capture=False)
        image_tags = [{"Key": "boxd:cluster", "Value": cfg.name},
                      {"Key": "boxd:role", "Value": ROLE_TAG},
                      {"Key": "boxd:assets-version", "Value": want["assets_version"]},
                      {"Key": "boxd:host-kernel", "Value": want["host_kernel"]},
                      {"Key": "boxd:os-image-generation",
                       "Value": str(want["os_image_generation"])},
                      {"Key": "boxd:image-spec", "Value": want["image_spec"]},
                      {"Key": "Name", "Value": name}]
        ami = _json(_aws(cfg, "ec2", "create-image", "--instance-id", iid, "--name",
                         f"{name}-{int(time.time())}",
                         "--description", f"boxd worker {want['assets_version']}",
                         "--tag-specifications",
                         json.dumps([{"ResourceType": "image", "Tags": image_tags},
                                     {"ResourceType": "snapshot", "Tags": image_tags}])))["ImageId"]
        log(f"worker image: {ami}, waiting for it to be available")
        _wait_image(cfg, ami)
        log(f"worker image: {ami} ready ({want['image_spec']})")
        return ami
    finally:
        _aws(cfg, "ec2", "terminate-instances", "--instance-ids", iid, check=False, quiet=True)
        log(f"worker image: builder {iid} terminated")


def _wait_ssm(cfg, iid: str, timeout: int = 600) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = _json(_aws(cfg, "ssm", "describe-instance-information", "--filters",
                         f"Key=InstanceIds,Values={iid}", check=False, quiet=True))
        if any(i.get("PingStatus") == "Online" for i in out.get("InstanceInformationList", [])):
            return
        time.sleep(10)
    raise InstallError(f"worker image: builder {iid} never came online in SSM")


def _wait_image(cfg, ami: str) -> None:
    deadline = time.time() + BUILD_TIMEOUT_SECS
    while time.time() < deadline:
        out = _json(_aws(cfg, "ec2", "describe-images", "--image-ids", ami, quiet=True))
        state = (out.get("Images") or [{}])[0].get("State")
        if state == "available":
            return
        if state in ("failed", "invalid", "error"):
            raise InstallError(f"worker image: {ami} is {state}")
        time.sleep(20)
    raise InstallError(f"worker image: {ami} not available after {BUILD_TIMEOUT_SECS}s")


def _converge_builder(cfg, state, iid: str, want: dict, assets_root: str, out_dir: str) -> None:
    from .clouds import aws as aws_cloud
    d = tempfile.mkdtemp(prefix="worker-image-", dir=out_dir)
    inv = os.path.join(d, "inventory.yml")
    with open(inv, "w") as fh:
        fh.write("all:\n  vars:\n    ansible_user: ubuntu\n"
                 f"    ansible_ssh_private_key_file: {state.keys_dir}/boxd-deploy\n"
                 "    ansible_ssh_common_args: >-\n"
                 f"      -o ProxyCommand=\"{aws_cloud.ssh_proxy_command(cfg)}\"\n"
                 "      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null\n"
                 "  children:\n    worker_image:\n      hosts:\n"
                 f"        {iid}: {{}}\n")
    node_vars = os.path.join(d, "vars.json")
    fd = os.open(node_vars, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({**ansible.node_assets_vars(cfg, assets_root),
                   "boxd_image_record": want}, fh)
    run(["ansible-playbook", "-i", inv, "worker-image.yml",
         "-e", f"@{node_vars}",
         "-e", f"boxd_assets_dir={os.path.abspath(assets_root)}",
         "-e", f"boxd_host_kernel_release={want['host_kernel']}"],
        cwd=ansible.ANSIBLE_DIR)


def resolve(cfg, state, p: dict, assets_root: str) -> tuple[str | None, list[str]]:
    """The image the pool's launch template should hold, and warnings, without
    building: an image set in cluster.toml (ami) as it is; else the cluster's
    image of the current spec, recorded in the state's worker_pools; None when
    it has to be built (the record keeps the previous one meanwhile, so the
    launch template stays as it is)."""
    want = spec(cfg, p, assets_root)
    rec = state.worker_pools().setdefault(p["name"], {})
    if p.get("ami"):
        return p["ami"], check_own(cfg, p["ami"], want)
    if rec.get("image_spec") == want["image_spec"] and rec.get("ami"):
        return rec["ami"], []
    ami = find(cfg, want["image_spec"])
    if ami is not None:
        _record(state, rec, ami, want)
    return ami, []


def ensure(cfg, state, p: dict, tf_out: dict, assets_root: str, out_dir: str) -> str:
    """resolve(), building the image when there is none."""
    ami, warns = resolve(cfg, state, p, assets_root)
    for w in warns:
        log(f"warning: {w}")
    if ami is None:
        want = spec(cfg, p, assets_root)
        ami = build(cfg, state, p, tf_out, assets_root, out_dir)
        _record(state, state.worker_pools()[p["name"]], ami, want)
    return ami


def _record(state, rec: dict, ami: str, want: dict) -> None:
    rec.update({"ami": ami, "image_spec": want["image_spec"],
                "assets_version": want["assets_version"], "host_kernel": want["host_kernel"]})
    state.save()


def _images(cfg) -> list[dict]:
    """The cluster's worker images, any state."""
    out = _json(_aws(cfg, "ec2", "describe-images", "--owners", "self", "--filters",
                     f"Name=tag:boxd:cluster,Values={cfg.name}",
                     f"Name=tag:boxd:role,Values={ROLE_TAG}", quiet=True))
    return out.get("Images", [])


def _delete_image(cfg, img: dict, why: str = "") -> None:
    """Deregister an image, then delete its snapshots (an image's snapshot
    can't go while it is registered). Instances launched from it keep running:
    their volumes are their own."""
    snaps = [b["Ebs"]["SnapshotId"] for b in img.get("BlockDeviceMappings", [])
             if b.get("Ebs", {}).get("SnapshotId")]
    _aws(cfg, "ec2", "deregister-image", "--image-id", img["ImageId"], check=False, quiet=True)
    for snap in snaps:
        _aws(cfg, "ec2", "delete-snapshot", "--snapshot-id", snap, check=False, quiet=True)
    log(f"worker image {img['ImageId']} deregistered{why}, {len(snaps)} snapshot(s) deleted")


def _built(img: dict) -> bool:
    """Built by this installer (build tags it boxd:image-spec); an image of the
    operator's own (`ami = ...`) carries only boxd:cluster and boxd:role."""
    return any(t.get("Key") == "boxd:image-spec" for t in img.get("Tags", []))


def prune(cfg, keep: str, in_use: set[str]) -> int:
    """After an apply: the worker images no worker needs, gone with their
    snapshots (each image change leaves one behind, and its snapshot is
    billed). Only images this installer built (they carry boxd:image-spec;
    an image of the operator's own doesn't). Kept: `keep` (the launch
    template's), any image a pool instance that isn't terminated was launched
    from (a roll in progress, a stopped worker), and any not yet available.
    How many went."""
    n = 0
    for img in _images(cfg):
        if (not _built(img) or img["ImageId"] == keep or img["ImageId"] in in_use
                or img.get("State") == "pending"):
            continue
        _delete_image(cfg, img, " (no worker uses it)")
        n += 1
    return n


def delete_all(cfg) -> None:
    """destroy: deregister the worker images this installer built for the
    cluster and delete their snapshots (an image of the operator's own stays),
    and terminate a builder left behind."""
    for img in _images(cfg):
        if _built(img):
            _delete_image(cfg, img)
    out = _json(_aws(cfg, "ec2", "describe-instances", "--filters",
                     f"Name=tag:boxd:cluster,Values={cfg.name}",
                     "Name=tag:boxd:role,Values=worker-image-build",
                     "Name=instance-state-name,Values=pending,running,stopping,stopped",
                     quiet=True))
    ids = [i["InstanceId"] for r in out.get("Reservations", []) for i in r.get("Instances", [])]
    if ids:
        _aws(cfg, "ec2", "terminate-instances", "--instance-ids", *ids, quiet=True)
        _aws(cfg, "ec2", "wait", "instance-terminated", "--instance-ids", *ids, capture=False)
