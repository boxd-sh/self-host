"""[[worker_pools]]: workers that boxd itself launches and retires, on AWS.

A pool is a set of identical EC2 instances that boxd's autoscaler (a sidecar
next to each control, acting while its control leads) starts when the cluster
runs short of room and drains and terminates when it has too much. Each
instance boots the cluster's worker image (ami.py), reads its spec from SSM
Parameter Store and enrolls itself with the controls
(images/aws-worker/boxd-worker-bootstrap.sh).

This module is the config side: the table's keys and checks, the spec an
instance boots from (its values, the SSM parameters they are stored in, and
the two hashes), autoscaler.toml, and the `boxd-ctl autoscaler set-spec` call.
What talks to AWS is aws_pool.py.

The two hashes:
- bootstrap_hash names everything an instance reads at boot: every spec value
  and every launch template input. A new value gets a new SSM prefix; the
  instances already running keep what they booted with.
- infra_spec_hash names only what makes a running worker outdated, so that
  `boxd-ctl autoscaler roll <pool>` replaces it: the host kernel, the
  os_image_generation, the machine type and the disks. Not the release (the
  workers are upgraded in place) and not Canonical's base image.
"""
import hashlib
import ipaddress
import json
import re

from . import config, private_services
from .util import InstallError

# The pool's own keys (the instance and its image).
POOL_KEYS = {"name", "machine_type", "data_disk_gb", "data_disk", "boot_disk_gb", "ami",
             "os_image_generation", "swap_gb", "min_nodes", "max_nodes"}

# boxd-autoscaler's per-pool settings (its autoscaler.toml [[pools]]), the same
# names and defaults. (default, kind): kind "int" is a whole number >= 0,
# "num" any number >= 0, "bool" true/false.
AUTOSCALER_KNOBS = {
    "headroom_ram_gib": (32.0, "num"),
    "min_single_worker_headroom_gib": (16.0, "num"),
    "headroom_margin_pct": (10.0, "num"),
    "scale_down_hysteresis_gib": (16.0, "num"),
    "scale_down_stabilization_secs": (600, "int"),
    "scale_up_cooldown_secs": (120, "int"),
    "scale_down_cooldown_secs": (300, "int"),
    "min_node_age_secs": (600, "int"),
    "enroll_timeout_secs": (180, "int"),
    "ready_timeout_secs": (180, "int"),
    "prefetch_timeout_secs": (180, "int"),
    "vanished_report_stale_secs": (180, "int"),
    "impaired_timeout_secs": (300, "int"),
    "max_vanished_retire_per_tick": (1, "int"),
    "retire_stopped_instances": (False, "bool"),
    "max_consecutive_launch_failures": (3, "int"),
    "snapshot_guard_pct": (85.0, "num"),
    "az_failure_cooldown_secs": (600, "int"),
}
# The cluster's spec of the pool (`boxd-ctl autoscaler set-spec` flags; boxd's
# defaults when unset). prefetch_timeout_secs is in both.
SPEC_KNOBS = {
    "drain_settle_timeout_secs": (3600, "int"),
    "drain_backoff_secs": (1800, "int"),
    "drain_max_failures": (3, "int"),
}
SPEC_FLAGS = ("prefetch_timeout_secs",) + tuple(SPEC_KNOBS)

DEFAULT_MIN_NODES = 1
DEFAULT_MAX_NODES = 10
DEFAULT_BOOT_DISK_GB = 200
DEFAULT_SWAP_GB = [64]
DEFAULT_OS_IMAGE_GENERATION = 1
# A dynamic worker's routed address is the pool's x.y.0.128 to .239
# ([control.enrollment] dynamic_host_ip_start/_end): 112 at most.
DYNAMIC_HOST_IP_START = 128
DYNAMIC_HOST_IP_END = 239
MAX_POOL_NODES = DYNAMIC_HOST_IP_END - DYNAMIC_HOST_IP_START + 1
# A static worker's routed address is .(10 + node id); it must stay below the
# dynamic range.
STATIC_NODE_ID_LIMIT = DYNAMIC_HOST_IP_START - 10
ENROLL_PORT = 7010
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")

# Workers of one pool share one CPU baseline wherever they launch, so that a
# machine moves between them (live migration, a wake on another worker):
# boxd's `intel-gnr-ec2-v1`, the Intel Granite Rapids 8th-generation families
# with nested virtualization. A "d" after them is the instance-store variant.
# Not .metal (another baseline), not -flex, not 7i (Sapphire Rapids, whose
# baseline depends on the stepping each host has), not AMD or Graviton (no
# nested virtualization on EC2).
POOL_TYPE_RE = re.compile(r"(m8i|c8i|r8i)(d?)\.((?:\d+)?x?large)")
# GiB of RAM per vCPU of each family (AWS: m 4, c 2, r 8).
GIB_PER_VCPU = {"m8i": 4, "c8i": 2, "r8i": 8}
INSTANCE_STORE = config.INSTANCE_STORE

# SSM Parameter Store: one prefix per bootstrap hash; values over the
# Standard tier's 4 KB split into <name>.0, <name>.1, ... (the bootstrap joins
# them). SSM_CHUNK leaves room for multi-byte characters' encoding.
SSM_CHUNK = 4000
HASH_LEN = 16


def declared(doc: dict) -> list[dict]:
    """The [[worker_pools]] tables (an empty list without them)."""
    pools = doc.get("worker_pools")
    return pools if isinstance(pools, list) else []


def short_hash(obj) -> str:
    """The first HASH_LEN hex of the sha256 of obj's canonical JSON."""
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:HASH_LEN]


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def family(machine_type: str) -> str | None:
    m = POOL_TYPE_RE.fullmatch(machine_type or "")
    return m.group(1) if m else None


def memory_gib(machine_type: str) -> int | None:
    """The RAM of a pool machine type, from its family and size."""
    from . import license
    fam = family(machine_type)
    vcpus = license.vcpus("aws", machine_type)
    if fam is None or vcpus is None:
        return None
    return vcpus * GIB_PER_VCPU[fam]


def _type_error(where: str, machine_type, instance_store: bool) -> str | None:
    if not isinstance(machine_type, str) or not machine_type:
        return f'{where}.machine_type is required, e.g. "m8i.8xlarge"'
    m = POOL_TYPE_RE.fullmatch(machine_type)
    if not m:
        return (f"{where}.machine_type {machine_type!r} is not an m8i, c8i or r8i size: a pool's "
                "workers must share one CPU baseline in every availability zone, so that "
                "machines move between them, and only the Intel 8i families (m8i, c8i, r8i; "
                "m8id, c8id, r8id for instance store) have one with nested virtualization on "
                "EC2. 7i types fall back to a baseline that depends on each host's CPU "
                "stepping; AMD (m7a) and Graviton have no nested virtualization; .metal and "
                "-flex types are not supported in a pool")
    if instance_store and not m.group(2):
        return (f'{where}: data_disk = "{INSTANCE_STORE}" needs a type with instance-store NVMe '
                f"(m8id, c8id, r8id), not {machine_type}")
    if not instance_store and m.group(2):
        return (f"{where}: {machine_type} has instance-store NVMe; use data_disk = "
                f'"{INSTANCE_STORE}" to use it, or the same size of {m.group(1)} with '
                "data_disk_gb")
    return None


def settings(pool: dict, doc: dict) -> dict:
    """A pool with every default filled in (validate() checked it)."""
    out = {k: pool[k] for k in POOL_KEYS if k in pool}
    out.setdefault("min_nodes", DEFAULT_MIN_NODES)
    out.setdefault("max_nodes", DEFAULT_MAX_NODES)
    out.setdefault("boot_disk_gb", DEFAULT_BOOT_DISK_GB)
    out.setdefault("os_image_generation", DEFAULT_OS_IMAGE_GENERATION)
    out.setdefault("swap_gb", list(doc.get("worker", {}).get("swap_gb", DEFAULT_SWAP_GB)))
    out["data_disk"] = INSTANCE_STORE if pool.get("data_disk") == INSTANCE_STORE \
        else f"ebs:{pool.get('data_disk_gb')}"
    for k, (default, kind) in {**AUTOSCALER_KNOBS, **SPEC_KNOBS}.items():
        v = pool.get(k, default)
        out[k] = float(v) if kind == "num" else v
    return out


def pool(cfg) -> dict | None:
    """The cluster's pool with its defaults, or None without [[worker_pools]]."""
    pools = declared(cfg.doc)
    return settings(pools[0], cfg.doc) if pools else None


def validate(doc: dict, errs: list[str], cloud: str, target: str | None) -> None:
    """[[worker_pools]]: the table's keys, and what the cluster needs for one."""
    if "worker_pools" not in doc:
        return
    pools = doc["worker_pools"]
    if not isinstance(pools, list) or not all(isinstance(p, dict) for p in pools):
        errs.append("worker_pools must be [[worker_pools]] tables")
        return
    if cloud != "aws" or target is not None:
        errs.append("[[worker_pools]] is only supported on [aws] (instances), for now")
        return
    if len(pools) != 1:
        errs.append(f"exactly one [[worker_pools]] table, got {len(pools)}: boxd's autoscaler "
                    "manages one pool per cluster for now")
    known = POOL_KEYS | set(AUTOSCALER_KNOBS) | set(SPEC_KNOBS)
    names = []
    for i, p in enumerate(pools):
        name = p.get("name")
        where = f"[[worker_pools]] {name!r}" if isinstance(name, str) else f"[[worker_pools]][{i}]"
        names.append(name)
        for k in p:
            if k not in known:
                errs.append(f"{where}.{k}: unknown key")
        if not (isinstance(name, str) and NAME_RE.fullmatch(name)):
            errs.append(f"{where}.name must be lowercase letters, digits and dashes, starting "
                        "with a letter, at most 31 characters")
        _validate_size(p, where, errs)
        _validate_disks(p, where, errs)
        _validate_knobs(p, where, errs)
        if "ami" in p and not (isinstance(p["ami"], str) and re.fullmatch(r"ami-[0-9a-f]{8,17}",
                                                                            p["ami"])):
            errs.append(f'{where}.ami must be an image id like "ami-0123456789abcdef0" (leave '
                        "it out and apply builds the cluster's worker image itself)")
        g = p.get("os_image_generation", DEFAULT_OS_IMAGE_GENERATION)
        if not (_int(g) and g >= 1):
            errs.append(f"{where}.os_image_generation must be a whole number, 1 or more")
    if len(set(n for n in names if isinstance(n, str))) != len(names):
        errs.append("[[worker_pools]] names must be unique")
    _validate_cluster(doc, errs)


def _validate_size(p: dict, where: str, errs: list[str]) -> None:
    lo, hi = p.get("min_nodes", DEFAULT_MIN_NODES), p.get("max_nodes", DEFAULT_MAX_NODES)
    ok = True
    for k, v in (("min_nodes", lo), ("max_nodes", hi)):
        if not (_int(v) and 1 <= v <= MAX_POOL_NODES):
            errs.append(f"{where}.{k} must be a whole number from 1 to {MAX_POOL_NODES}, got {v!r}")
            ok = False
    if ok and lo > hi:
        errs.append(f"{where}: min_nodes {lo} is more than max_nodes {hi}")


def _validate_disks(p: dict, where: str, errs: list[str]) -> None:
    store = p.get("data_disk")
    if store is not None and store != INSTANCE_STORE:
        errs.append(f'{where}.data_disk must be "{INSTANCE_STORE}" (local NVMe), got {store!r}; '
                    "an EBS data disk is data_disk_gb")
    instance_store = store == INSTANCE_STORE
    if instance_store and "data_disk_gb" in p:
        errs.append(f'{where}: set either data_disk_gb (EBS) or data_disk = "{INSTANCE_STORE}", '
                    "not both")
    elif not instance_store:
        gb = p.get("data_disk_gb")
        if not (_int(gb) and gb >= 50):
            errs.append(f"{where}.data_disk_gb must be a whole number of GB, 50 or more (the "
                        f'machines live on it), or data_disk = "{INSTANCE_STORE}"')
    if why := _type_error(where, p.get("machine_type"), instance_store):
        errs.append(why)
    if "boot_disk_gb" in p and not (_int(p["boot_disk_gb"]) and p["boot_disk_gb"] >= 50):
        errs.append(f"{where}.boot_disk_gb must be a whole number of GB, 50 or more")
    if "swap_gb" in p:
        swap = p["swap_gb"]
        if not (isinstance(swap, list) and swap and all(_int(gb) and gb > 0 for gb in swap)):
            errs.append(f"{where}.swap_gb must be a non-empty list of sizes in GB, one swap "
                        "file each (e.g. [64, 256])")


def _validate_knobs(p: dict, where: str, errs: list[str]) -> None:
    for k, (_, kind) in {**AUTOSCALER_KNOBS, **SPEC_KNOBS}.items():
        if k not in p:
            continue
        v = p[k]
        if kind == "bool" and not isinstance(v, bool):
            errs.append(f"{where}.{k} must be true or false")
        elif kind == "int" and not (_int(v) and v >= 0):
            errs.append(f"{where}.{k} must be a whole number, 0 or more, got {v!r}")
        elif kind == "num" and not (_num(v) and v >= 0 and v == v and v != float("inf")):
            errs.append(f"{where}.{k} must be a number, 0 or more, got {v!r}")
    # boxd-autoscaler's own checks (PoolConfig::validate), so it never refuses its file.
    if _num(p.get("headroom_margin_pct", 0)) and not 0 <= p.get("headroom_margin_pct", 10) <= 90:
        errs.append(f"{where}.headroom_margin_pct must be from 0 to 90")
    if _num(p.get("snapshot_guard_pct", 85)) and not 1 <= p.get("snapshot_guard_pct", 85) <= 100:
        errs.append(f"{where}.snapshot_guard_pct must be from 1 to 100")
    for k in ("enroll_timeout_secs", "ready_timeout_secs", "max_consecutive_launch_failures",
              "max_vanished_retire_per_tick", "drain_max_failures"):
        if p.get(k) == 0:
            errs.append(f"{where}.{k} must be more than 0")
    # A pool whose single worker could never hold the margin it must keep free
    # launches without end.
    mem = memory_gib(p.get("machine_type", ""))
    single = p.get("min_single_worker_headroom_gib", AUTOSCALER_KNOBS[
        "min_single_worker_headroom_gib"][0])
    margin = p.get("headroom_margin_pct", AUTOSCALER_KNOBS["headroom_margin_pct"][0])
    if mem and _num(single) and _num(margin) and single > mem * (1 - margin / 100):
        errs.append(f"{where}.min_single_worker_headroom_gib {single} is more than one "
                    f"{p['machine_type']} can ever have free ({mem} GiB less the "
                    f"{margin}% margin): the pool would launch workers without end")


def _validate_cluster(doc: dict, errs: list[str]) -> None:
    """What a pool needs from the rest of cluster.toml."""
    net = doc.get("network", {})
    if net.get("mode") != "routed":
        errs.append('[[worker_pools]] needs [network] mode = "routed": a pool\'s workers come '
                    "and go, and only routed mode lets a machine keep its address when it moves "
                    "off one")
    se = doc.get("storage_engine")
    if not isinstance(se, dict):
        errs.append("[[worker_pools]] needs [storage_engine], with machines in the bucket: a "
                    "pool's worker is drained and terminated, and only machines whose disks "
                    "and saved memory are in the bucket can leave it")
    else:
        if config.storage_default(doc) != "bucket":
            errs.append('[[worker_pools]] needs [storage_engine] default_vm_storage = "bucket" '
                        "(new machines in the bucket, so that they can leave a pool's worker)")
        if se.get("hibernation_blobs") != "auto":
            errs.append('[[worker_pools]] needs [storage_engine] hibernation_blobs = "auto": a '
                        "hibernated machine must wake on any worker, not only the one it "
                        "slept on, since that one may be gone")
    if not config._key_file_set(doc):
        errs.append("[[worker_pools]] needs [license] key_file, with a key that includes "
                    "unlimited-worker-vcpus and bucket-storage")
    if "enrollment" in doc.get("control", {}):
        errs.append("[control].enrollment is set by the installer with [[worker_pools]]: "
                    "remove it")
    if "windows" in doc:
        errs.append("[[worker_pools]] and [windows] don't go together yet: a pool's workers "
                    "don't get the Windows firmware")
    bounds = []
    for s in private_services.declared(doc):
        try:
            bounds += private_services.bounds(s)
        except (ValueError, TypeError, AttributeError):
            pass  # private_services.validate reports it
    for c in worker_subnet_cidrs(doc):
        for b in bounds:
            if b.overlaps(c):
                errs.append(f"[[worker.private_services]] target {b} overlaps the worker subnet "
                            f"{c}: a pool's workers get their addresses there")


def worker_subnet_cidrs(doc: dict) -> list:
    """The CIDRs a pool's workers launch in, where cluster.toml says them
    (the private subnet and [aws] worker_subnets; an existing VPC's
    worker_subnet_ids are known only to AWS)."""
    aws = doc.get("aws", {})
    out = []
    for c in [aws.get("private_subnet_cidr")] + [s.get("cidr") for s in
                                                 aws.get("worker_subnets", []) or []
                                                 if isinstance(s, dict)]:
        try:
            out.append(ipaddress.ip_network(c))
        except (ValueError, TypeError):
            pass
    return out


def license_errors(cfg) -> list[str]:
    """The key's features a pool needs (unverified: control checks the
    signature when apply installs it)."""
    from . import license
    if not declared(cfg.doc) or license.key_file(cfg) is None:
        return []
    have = license.key_features(cfg)
    missing = [f for f in ("unlimited-worker-vcpus", "bucket-storage") if f not in have]
    if missing:
        return [f"[[worker_pools]] needs a license key that includes {' and '.join(missing)}; "
                f"the one in [license] key_file doesn't. Ask your boxd contact for one"]
    return []


def warnings(cfg) -> list[str]:
    p = pool(cfg)
    if p is None:
        return []
    out = []
    from .clouds import aws
    if aws.storage_express(cfg.doc) and cfg.cloud.get("worker_subnets"):
        out.append('[aws] storage_bucket_type = "express" with worker_subnets in other '
                   "availability zones: the pool's workers there reach the one-zone storage "
                   "bucket across zones (slower, and charged per GB)")
    mem = memory_gib(p["machine_type"])
    if mem and not cfg.nodes_with("worker"):
        usable = mem * (1 - p["headroom_margin_pct"] / 100)
        if p["headroom_ram_gib"] > usable * p["max_nodes"]:
            out.append(f"[[worker_pools]] {p['name']!r}: headroom_ram_gib {p['headroom_ram_gib']} "
                       f"is more than {p['max_nodes']} {p['machine_type']} can keep free, so the "
                       "pool stays at max_nodes")
    return out


# ---- the spec an instance boots from ------------------------------------------------------

def controls(cfg) -> str:
    """The controls' enrollment addresses, as the bootstrap passes them to
    `boxd-worker enroll --control` (one each)."""
    return " ".join(f"{n.internal_ip}:{ENROLL_PORT}" for n in cfg.nodes_with("control"))


def pool_ip(pool_cidr: str, last: int) -> str:
    a, b = pool_cidr.split(".")[:2]
    return f"{a}.{b}.0.{last}"


def routed_fw_args(cfg) -> str:
    """boxd-guest-fw's arguments on a routed worker: the same list the
    worker role computes for static workers (roles/boxd-worker, "Compute
    guest firewall arguments")."""
    args = ["--routed", "--subnet", cfg.pool, "--gateway", pool_ip(cfg.pool, 1)]
    for i, _ in enumerate(cfg.nodes_with("proxy")):
        args += ["--proxy", pool_ip(cfg.pool, 254 - i)]
    bounds = private_services.firewall_bounds(private_services.declared(cfg.doc))
    if bounds:
        args += ["--relay-user", "boxd-relay"]
        for b in bounds:
            args += ["--private-service", b]
    return " ".join(args)


def spec_values(renderer, p: dict) -> dict[str, str]:
    """Every value an instance reads at its first boot, by SSM parameter
    name (under the bootstrap hash's prefix). Secrets included: SSM keeps
    them encrypted (SecureString) and only the pool's instance role reads
    them."""
    cfg, state = renderer.cfg, renderer.state
    ca, _, _ = state.enroll_pki()
    egress = state.egress_ca()
    values = {
        "controls": controls(cfg),
        "join-token": state.worker_join_token(),
        "enroll-ca.pem": ca,
        "egress-ca.pem": egress[0],
        "egress-ca.key": egress[1],
        "worker.template.toml": renderer.dynamic_worker_toml(),
        "routed-fw-args": routed_fw_args(cfg),
        "routed-pool": cfg.pool,
        "data-disk": "instance-store" if p["data_disk"] == INSTANCE_STORE else "ebs",
        "swap-gb": " ".join(str(g) for g in p["swap_gb"]),
        "ksm": "true" if cfg.table("worker").get("ksm") else "false",
        # Never empty: SSM refuses an empty value. A comment is a valid EnvironmentFile.
        "worker.env": (f"BOXD_DNS_UPSTREAM={u}\n" if (u := renderer.dns_upstream()) is not None
                       else "# no environment for boxd-worker\n"),
    }
    if store := renderer.storage_store():
        from . import toml_emit
        from .render import HEADER
        values["bucket.toml"] = toml_emit.dumps(store, header=HEADER)
    if renderer._github_key_stored():
        import os
        with open(os.path.join(state.keys_dir, "github-app.pem")) as fh:
            values["github-app.pem"] = fh.read()
    return values


def launch_inputs(p: dict, ami: str) -> dict:
    """What the launch template puts on an instance (terraform/aws/autoscaling.tf)."""
    return {"ami": ami, "machine_type": p["machine_type"], "data_disk": p["data_disk"],
            "boot_disk_gb": p["boot_disk_gb"]}


def bootstrap_hash(values: dict[str, str], p: dict, ami: str) -> str:
    return short_hash({"ssm": values, "launch": launch_inputs(p, ami)})


def infra_spec(p: dict, host_kernel: str) -> dict:
    """Only what a roll replaces a worker for (module docstring)."""
    return {"host_kernel_version": host_kernel, "os_image_generation": p["os_image_generation"],
            "machine_type": p["machine_type"], "data_disk": p["data_disk"],
            "swap_gb": list(p["swap_gb"])}


def infra_spec_hash(p: dict, host_kernel: str) -> str:
    return short_hash(infra_spec(p, host_kernel))


def ssm_prefix(cluster: str, bhash: str) -> str:
    return f"/boxd/{cluster}/worker/specs/{bhash}/"


def ssm_parameters(values: dict[str, str]) -> dict[str, str]:
    """The SSM parameters (relative names) holding `values`: a value of more
    than SSM_CHUNK bytes as <name>.0, <name>.1, ... in order. SSM refuses an
    empty value, so one is an error here, before anything is written."""
    if empty := sorted(name for name, value in values.items() if not value):
        raise InstallError(f"worker pools: the spec has empty values ({', '.join(empty)}), "
                           "which SSM Parameter Store refuses")
    out = {}
    for name, value in sorted(values.items()):
        data = value.encode()
        if len(data) <= SSM_CHUNK:
            out[name] = value
            continue
        chunks, cur = [], b""
        for ch in value:
            b = ch.encode()
            if len(cur) + len(b) > SSM_CHUNK:
                chunks.append(cur.decode())
                cur = b""
            cur += b
        chunks.append(cur.decode())
        for i, c in enumerate(chunks):
            out[f"{name}.{i}"] = c
    return out


def join_parameters(params: dict[str, str]) -> dict[str, str]:
    """ssm_parameters reversed (what the bootstrap does)."""
    parts: dict[str, dict[int, str]] = {}
    out = {}
    for name, value in params.items():
        base, dot, idx = name.rpartition(".")
        if dot and idx.isdigit():
            parts.setdefault(base, {})[int(idx)] = value
        else:
            out[name] = value
    for base, chunks in parts.items():
        out[base] = "".join(chunks[i] for i in range(len(chunks)))
    return out


# ---- autoscaler.toml and the cluster's spec ----------------------------------------------

def autoscaler_doc(cfg, p: dict, tf_out: dict) -> dict | None:
    """/etc/boxd/autoscaler.toml on each control; None while terraform has
    no launch template for the pool (no worker image yet)."""
    lt = (tf_out.get("worker_pools") or {}).get(p["name"])
    subnets = tf_out.get("worker_subnet_ids") or []
    if not lt or not subnets:
        return None
    entry = {"name": p["name"], "provider": "aws", "min_nodes": p["min_nodes"],
             "max_nodes": p["max_nodes"]}
    for k in AUTOSCALER_KNOBS:
        entry[k] = p[k]
    entry["aws"] = {"region": cfg.cloud["region"], "launch_template_id": lt["launch_template_id"],
                    "subnet_ids": list(subnets), "cluster_tag": cfg.name}
    return {"control_socket": "/run/boxd/control.sock", "reconcile_interval_secs": 15,
            "metrics_listen": "127.0.0.1:9108", "dry_run": False, "pools": [entry]}


def set_spec_args(p: dict, bhash: str, ihash: str, lt_version) -> str:
    """`boxd-ctl autoscaler set-spec`'s arguments (shell-quoted)."""
    import shlex
    extra = json.dumps({"bootstrap_hash": bhash, "infra_spec_hash": ihash,
                        "launch_template_version": str(lt_version)}, sort_keys=True,
                       separators=(",", ":"))
    args = [p["name"], "--min-nodes", str(p["min_nodes"]), "--max-nodes", str(p["max_nodes"])]
    for k in SPEC_FLAGS:
        args += ["--" + k.replace("_", "-"), str(p[k])]
    args += ["--extra-json", extra]
    return " ".join(shlex.quote(a) for a in args)


def image_spec(assets_version: str, host_kernel: str, p: dict, build_inputs: str) -> str:
    """The worker image's identity: the release, its host kernel, the
    os_image_generation and the image build's own files (build_inputs, a
    hash: ami.build_inputs_hash). Not the machine type: one image boots any
    of the 8i sizes."""
    return short_hash({"assets_version": assets_version, "host_kernel": host_kernel,
                       "os_image_generation": p["os_image_generation"], "build": build_inputs})
