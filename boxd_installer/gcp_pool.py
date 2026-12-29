"""[[worker_pools]] on GCP: what apply does there besides terraform.

The same jobs as aws_pool.py, on Compute Engine:

- The spec: worker_pools.spec_values as one Secret Manager secret per
  bootstrap hash, boxd-<cluster>-spec-<hash> (a JSON object, name -> value),
  written once and pruned when no worker that isn't retired booted from it.
  The pool's workers read it as the storage engine's service account, which
  terraform lets read only these secrets (terraform/gcp/autoscaling.tf).
- The instance template the autoscaler launches from: a regional template
  <cluster>-<pool>-<12 hex> named after everything in it, made here (not by
  terraform) and kept until `autoscaler set-spec` names another, since a
  template can't change and the cluster's spec names it.
- The worker payload: the release's worker files in one tarball in the state
  bucket (<cluster>/releases/<release>/worker-payload-<hash>.tar.gz), which
  the pool's workers read with their service account.
- The in-place upgrade: over ssh to each running worker, one at a time, through
  one IAP tunnel to the first control (ProxyJump on the internal network); the
  worker pulls the payload from the bucket itself.
- The pool's instances, and deleting them all (`pool terminate-instances`, and
  before destroy).

Everything goes through the gcloud CLI the installer needs for GCP anyway.
"""
import json
import os
import shlex
import subprocess
import tempfile
import time

from . import aws_pool, worker_pools
from .util import InstallError, log, run

ROOT = os.path.join(os.path.dirname(__file__), "..")
IMAGE_FILES = os.path.join(ROOT, "images", "gcp-worker")
# Shared with AWS, unchanged: the seed copy, the unit and the upgrade script.
SHARED_FILES = os.path.join(ROOT, "images", "aws-worker")
MANAGED_BY = "boxd-autoscaler"
UPGRADE_TIMEOUT_SECS = 1800
SSH_WAIT_SECS = 600
# Secret Manager's limit on one version's payload.
SECRET_MAX = 65536
# A Compute Engine status -> the state words aws_pool uses (apply asks for
# "pending", "running", ...). REPAIRING runs, impaired (the autoscaler retires it).
STATES = {"PROVISIONING": "pending", "STAGING": "pending", "RUNNING": "running",
          "REPAIRING": "running", "STOPPING": "stopping", "SUSPENDING": "stopping",
          "PENDING_STOP": "stopping", "DEPROVISIONING": "stopping",
          "TERMINATED": "stopped", "SUSPENDED": "stopped"}

# The parts that read control's state are the same on every cloud.
control_rows = aws_pool.control_rows
hashes_in_use = aws_pool.hashes_in_use
parse_installed = aws_pool.parse_installed
upgrade_report = aws_pool.upgrade_report


def _gcloud(cfg, *args: str, check: bool = True, quiet: bool = True, fmt: str = "json"):
    cmd = ["gcloud", *args, f"--project={cfg.cloud['project']}", "--quiet"]
    if fmt:
        cmd.append(f"--format={fmt}")
    return run(cmd, capture=True, check=check, quiet=quiet)


def _json(res):
    return json.loads(res.stdout or "null")


def preflight(cfg) -> None:
    """Before terraform: what a GCP pool needs that terraform can't make. The
    state bucket's uniform bucket-level access (the workers' read of their
    release is an IAM condition on its prefix, which needs it), and the
    autoscaler's key file when one is named."""
    from .clouds import gcp as gcp_cloud
    bucket = cfg.cloud["state_bucket"]
    res = run(["gcloud", "storage", "buckets", "describe", f"gs://{bucket}",
               "--format=value(uniform_bucket_level_access)"], capture=True, check=False,
              quiet=True)
    if res.returncode == 0 and res.stdout.strip().lower() != "true":
        raise InstallError(
            f"[[worker_pools]] on GCP needs uniform bucket-level access on the state bucket "
            f"{bucket}: the pool's workers may read only <cluster>/releases/ in it, an IAM "
            f"condition, which GCS allows only then. Turn it on: gcloud storage buckets update "
            f"gs://{bucket} --uniform-bucket-level-access")
    gcp_cloud.autoscaler_member(cfg)


# ---- the spec ----------------------------------------------------------------------------

def secret_id(cfg, bhash: str) -> str:
    return f"boxd-{cfg.name}-spec-{bhash}"


def spec_payload(values: dict[str, str]) -> bytes:
    data = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    if len(data) > SECRET_MAX:
        raise InstallError(f"worker pools: the spec is {len(data)} bytes, over Secret Manager's "
                           f"{SECRET_MAX}")
    return data


def _has_version(cfg, sid: str) -> bool | None:
    """Whether the secret has an enabled version; None when there is no secret."""
    res = _gcloud(cfg, "secrets", "versions", "list", sid, "--filter=state=ENABLED",
                  check=False)
    if res.returncode != 0:
        return None
    return bool(_json(res))


def publish_spec(cfg, bhash: str, values: dict[str, str]) -> int:
    """Write the spec's secret unless it is there; 1 when written, else 0.
    Never overwrites: the hash names the content."""
    sid = secret_id(cfg, bhash)
    data = spec_payload(values)
    have = _has_version(cfg, sid)
    if have:
        log(f"worker pools: spec {bhash} already in Secret Manager")
        return 0
    if have is None:
        # Secret Manager may have been turned on by this apply's terraform a
        # minute ago: a few tries. One that exists already (a listing that
        # failed for another reason) is fine.
        for attempt in range(4):
            res = _gcloud(cfg, "secrets", "create", sid, "--replication-policy=user-managed",
                          f"--locations={cfg.cloud['region']}",
                          f"--labels=boxd-cluster={cfg.name},boxd-bootstrap-hash={bhash}",
                          check=False)
            if res.returncode == 0 or "already exists" in (res.stderr or "").lower():
                break
            if attempt == 3:
                raise InstallError(f"worker pools: can't create secret {sid}: "
                                   f"{(res.stderr or '').strip()[-300:]}")
            time.sleep(20)
    fd, path = tempfile.mkstemp(prefix="boxd-spec-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _gcloud(cfg, "secrets", "versions", "add", sid, f"--data-file={path}")
    finally:
        os.remove(path)
    log(f"worker pools: spec {bhash} written to Secret Manager ({sid})")
    return 1


def _secrets(cfg) -> list[dict]:
    """The cluster's secrets; none when they can't be listed (Secret Manager
    never turned on: a destroy after a failed first apply)."""
    res = _gcloud(cfg, "secrets", "list", f"--filter=labels.boxd-cluster={cfg.name}",
                  check=False)
    if res.returncode != 0:
        log(f"worker pools: can't list the cluster's secrets: {(res.stderr or '').strip()[-200:]}")
        return []
    return _json(res) or []


def spec_hashes(cfg) -> set[str]:
    """Every spec published for this cluster."""
    prefix = f"boxd-{cfg.name}-spec-"
    out = set()
    for s in _secrets(cfg):
        name = s.get("name", "").rsplit("/", 1)[-1]
        if name.startswith(prefix):
            out.add(name[len(prefix):])
    return out


def prune_specs(cfg, keep: set[str], in_use: set[str] | None) -> int:
    """aws_pool.prune_specs, for secrets."""
    if in_use is None:
        log("worker pools: not pruning old specs (couldn't read which workers use them)")
        return 0
    stale = sorted(spec_hashes(cfg) - keep - in_use)
    for h in stale:
        _gcloud(cfg, "secrets", "delete", secret_id(cfg, h), check=False)
    if stale:
        log(f"worker pools: deleted {len(stale)} old spec(s): {', '.join(stale)}")
    return len(stale)


def delete_all_specs(cfg) -> None:
    prune_specs(cfg, set(), set())


# ---- the instance template ---------------------------------------------------------------

def template_inputs(cfg, state, p: dict, image: str, tf_out: dict) -> dict:
    """Everything the template puts on an instance."""
    pool = (tf_out or {}).get("worker_pool_gcp") or {}
    if not pool.get("subnet") or not pool.get("service_account"):
        raise InstallError("terraform has no worker_pool_gcp output (the pool's subnet and "
                           "service account): apply again")
    gb = p["data_disk"].split(":", 1)[1]
    return {"image": image, "machine_type": p["machine_type"],
            "min_cpu_platform": p.get("min_cpu_platform", ""),
            "boot_disk_gb": p["boot_disk_gb"], "data_disk_gb": int(gb),
            "subnet": pool["subnet"], "service_account": pool["service_account"],
            "ssh_key": state.deploy_pubkey().strip(), "pool": p["name"]}


def template_name(cfg, p: dict, inputs: dict) -> str:
    return (f"{cfg.name}-{p['name']}-"
            f"{worker_pools.short_hash(inputs)[:worker_pools.GCP_TEMPLATE_HASH_LEN]}")


def _image_ref(cfg, image: str) -> str:
    return image if "/" in image else f"projects/{cfg.cloud['project']}/global/images/{image}"


def ensure_template(cfg, state, p: dict, image: str, tf_out: dict) -> str:
    """The pool's instance template of these inputs, made when there is none;
    its name, recorded in the state's worker_pools."""
    inputs = template_inputs(cfg, state, p, image, tf_out)
    name = template_name(cfg, p, inputs)
    region = cfg.cloud["region"]
    res = _gcloud(cfg, "compute", "instance-templates", "describe", name, f"--region={region}",
                  check=False)
    if res.returncode != 0:
        log(f"worker pools: making instance template {name} ({p['machine_type']}, "
            f"{inputs['min_cpu_platform'] or 'any CPU platform'}, image {image})")
        fd, keys = tempfile.mkstemp(prefix="boxd-ssh-keys-")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(f"ubuntu:{inputs['ssh_key']}\n")
            args = ["compute", "instance-templates", "create", name,
                    f"--instance-template-region={region}",
                    f"--machine-type={p['machine_type']}",
                    f"--image={_image_ref(cfg, image)}",
                    f"--boot-disk-size={inputs['boot_disk_gb']}GB",
                    "--boot-disk-type=pd-ssd", "--boot-disk-auto-delete",
                    f"--create-disk=device-name=boxd-data,size={inputs['data_disk_gb']}GB,"
                    "type=pd-ssd,auto-delete=yes",
                    f"--subnet={inputs['subnet']}", f"--region={region}", "--no-address",
                    "--can-ip-forward", "--enable-nested-virtualization",
                    f"--service-account={inputs['service_account']}",
                    "--scopes=cloud-platform",
                    "--maintenance-policy=MIGRATE",
                    "--metadata=enable-oslogin=FALSE",
                    f"--metadata-from-file=ssh-keys={keys}",
                    f"--labels=boxd-cluster={cfg.name},boxd-pool={p['name']}",
                    f"--description=boxd worker pool {p['name']} of {cfg.name}"]
            if inputs["min_cpu_platform"]:
                args.append(f"--min-cpu-platform={inputs['min_cpu_platform']}")
            _gcloud(cfg, *args, quiet=False)
        finally:
            os.remove(keys)
    rec = state.worker_pools().setdefault(p["name"], {})
    if rec.get("template") != name:
        rec["template"] = name
        state.save()
    return name


def templates(cfg, pool: str | None = None) -> list[str]:
    """The cluster's pool templates (one pool, or all)."""
    prefix = f"{cfg.name}-{pool}-" if pool else f"{cfg.name}-"
    out = _json(_gcloud(cfg, "compute", "instance-templates", "list",
                        f"--regions={cfg.cloud['region']}",
                        f"--filter=properties.labels.boxd-cluster={cfg.name}")) or []
    return sorted(t["name"] for t in out if t.get("name", "").startswith(prefix))


def prune_templates(cfg, pool: str, keep: str) -> int:
    """The pool's templates but `keep` (the one the cluster's spec names
    now): a running instance doesn't need the template it came from."""
    n = 0
    for name in templates(cfg, pool):
        if name == keep:
            continue
        _gcloud(cfg, "compute", "instance-templates", "delete", name,
                f"--region={cfg.cloud['region']}", check=False)
        n += 1
    if n:
        log(f"worker pools: deleted {n} old instance template(s)")
    return n


def delete_all_templates(cfg) -> None:
    for name in templates(cfg):
        _gcloud(cfg, "compute", "instance-templates", "delete", name,
                f"--region={cfg.cloud['region']}", check=False)


# ---- the pool's instances ----------------------------------------------------------------

def _meta(i: dict) -> dict:
    return {m["key"]: m.get("value", "") for m in (i.get("metadata") or {}).get("items", [])}


def instances(cfg, pool: str | None = None,
              states: str = "pending,running,stopping,stopped") -> list[dict]:
    """The instances the autoscaler launched for this cluster (one pool, or
    all), as aws_pool.instances has them; `id` is boxd's provider id,
    <zone>/<name>."""
    flt = f"labels.boxd-cluster={cfg.name} AND labels.boxd-managed={MANAGED_BY}"
    if pool:
        flt += f" AND labels.boxd-pool={pool}"
    want = set(states.split(","))
    found = []
    for i in _json(_gcloud(cfg, "compute", "instances", "list", f"--filter={flt}")) or []:
        state = STATES.get(i.get("status", ""), "pending")
        if state not in want:
            continue
        zone = i.get("zone", "").rsplit("/", 1)[-1]
        nics = i.get("networkInterfaces") or [{}]
        found.append({"id": f"{zone}/{i['name']}", "name": i["name"], "state": state,
                      "status": i.get("status", ""), "ip": nics[0].get("networkIP", ""),
                      "pool": (i.get("labels") or {}).get("boxd-pool", ""),
                      "launch_id": _meta(i).get("boxd-launch-id", ""), "image": "",
                      "zone": zone, "launched": i.get("creationTimestamp", "")})
    return sorted(found, key=lambda x: x["launched"])


def images_in_use(cfg) -> set[str]:
    """The images the pool's boot disks were made from (a disk is named after
    its instance: boxd-<cluster>-...)."""
    out = _json(_gcloud(cfg, "compute", "disks", "list",
                        f"--filter=name ~ ^boxd-{cfg.name}-")) or []
    return {d["sourceImage"].rsplit("/", 1)[-1] for d in out if d.get("sourceImage")}


def in_zones(cfg, zones, names: bool = True) -> list[dict]:
    """The pool instances in these zones, each with the worker it runs as."""
    found = [i for i in instances(cfg) if i["zone"] in zones]
    rows = control_rows(cfg, "SELECT provider_id, worker_id FROM enrolled_workers "
                             "WHERE provider_id != ''") if found and names else []
    known = {r["provider_id"]: r["worker_id"] or "" for r in rows or []}
    return [{**i, "worker": known.get(i["id"], "")} for i in found]


def _row(i: dict) -> str:
    return f"{i['id']}  {i['status']:<11} {i['ip']:<15} pool {i['pool']} launch {i['launch_id']}"


def terminate_all(cfg, yes: bool) -> int:
    """aws_pool.terminate_all: delete every instance the autoscaler launched
    for this cluster, the autoscaler paused first."""
    from . import cluster
    from .apply import PAUSE_SETTLE_SECS
    found = instances(cfg)
    if not found and not yes:
        log("worker pools: no pool instances")
        return 0
    if not yes:
        for i in found:
            log(f"  {_row(i)}")
        raise InstallError(f"{len(found)} pool instance(s) above would be deleted, with any "
                           "machine still on them: run again with --yes")
    try:
        cluster.ctl(cfg, "autoscaler pause", quiet=True)
    except InstallError as e:
        log(f"worker pools: couldn't pause the autoscaler ({e}); going on without")
    else:
        log(f"worker pools: autoscaler paused; looking again in {PAUSE_SETTLE_SECS} s for a "
            "worker it was already launching")
        time.sleep(PAUSE_SETTLE_SECS)
    left = {i["id"]: i for i in found + instances(cfg)}
    if not left:
        log("worker pools: no pool instances")
        return 0
    by_zone: dict[str, list[str]] = {}
    for iid, i in sorted(left.items()):
        log(f"worker pools: deleting {_row(i)}")
        by_zone.setdefault(i["zone"], []).append(i["name"])
    # One the autoscaler is deleting itself fails here (resourceNotReady): look again after.
    for zone, names in by_zone.items():
        for k in range(0, len(names), 50):
            _gcloud(cfg, "compute", "instances", "delete", *names[k:k + 50], f"--zone={zone}",
                    fmt="", quiet=False, check=False)
    deadline = time.time() + 600
    while (still := instances(cfg)) and time.time() < deadline:
        time.sleep(15)
    if still:
        raise InstallError(f"worker pools: {len(still)} pool instance(s) still there after the "
                           f"delete: {', '.join(i['id'] for i in still[:5])}")
    log(f"worker pools: {len(left)} instance(s) deleted")
    return len(left)


# ---- the worker payload ------------------------------------------------------------------

def payload_files(assets_root: str) -> dict[str, str]:
    return aws_pool.payload_files(assets_root, scripts={
        "sbin/boxd-gcp": os.path.join(IMAGE_FILES, "boxd-gcp"),
        "sbin/boxd-worker-seed": os.path.join(SHARED_FILES, "boxd-worker-seed"),
        "sbin/boxd-worker-bootstrap": os.path.join(IMAGE_FILES, "boxd-worker-bootstrap"),
        "upgrade.sh": os.path.join(SHARED_FILES, "upgrade.sh")})


def upload_payload(cfg, assets_root: str, work_dir: str) -> dict:
    """Build the payload and put it in the state bucket unless it is there."""
    path = os.path.join(work_dir, "worker-payload.tar.gz")
    sha, sums = aws_pool.build_payload(assets_root, path, files=payload_files(assets_root))
    key = aws_pool.payload_key(cfg, sha)
    url = f"gs://{cfg.cloud['state_bucket']}/{key}"
    have = run(["gcloud", "storage", "objects", "describe", url, "--format=value(size)"],
               capture=True, check=False, quiet=True)
    if have.returncode != 0:
        log(f"worker pools: uploading the worker payload ({os.path.getsize(path) >> 20} MiB) "
            f"to {url}")
        run(["gcloud", "storage", "cp", path, url], capture=True)
    return {"key": key, "sha256": sha, "sums": sums}


def delete_payloads(cfg) -> None:
    run(["gcloud", "storage", "rm", "--recursive",
         f"gs://{cfg.cloud['state_bucket']}/{cfg.name}/releases/"], capture=True, check=False,
        quiet=True)


# ---- the in-place upgrade ----------------------------------------------------------------

def upgrade_command(bucket: str, payload: dict) -> list[str]:
    key = shlex.quote(payload["key"])
    return [
        "set -eu",
        "d=$(mktemp -d /var/tmp/boxd-upgrade.XXXXXX)",
        "trap 'rm -rf \"$d\"' EXIT",
        f"/usr/local/sbin/boxd-gcp gcs-get {shlex.quote(bucket)} {key} \"$d/payload.tar.gz\"",
        f"echo '{payload['sha256']}  '\"$d/payload.tar.gz\" | sha256sum -c --quiet",
        "tar -xzf \"$d/payload.tar.gz\" -C \"$d\"",
        "\"$d/upgrade.sh\"",
    ]


def ssh_config(cfg, keys_dir: str) -> str:
    """An ssh config whose `boxd-control` is the first control over IAP, as
    the installer reaches it; every other host is reached through it
    (ProxyJump), on the internal network."""
    ctl = cfg.nodes_with("control")[0]
    key = os.path.join(keys_dir, "boxd-deploy")
    common = ("  User ubuntu\n"
              f"  IdentityFile {key}\n"
              "  IdentitiesOnly yes\n"
              "  StrictHostKeyChecking no\n"
              "  UserKnownHostsFile /dev/null\n"
              "  LogLevel ERROR\n"
              "  ConnectTimeout 30\n")
    return ("Host boxd-control\n"
            f"  HostName {ctl.name}\n"
            "  ProxyCommand gcloud compute start-iap-tunnel %h %p --listen-on-stdin "
            f"--project={cfg.cloud['project']} --zone={cfg.cloud['zone']} --verbosity=warning\n"
            + common +
            "Host *\n"
            "  ProxyJump boxd-control\n"
            + common)


def _ssh(conf: str, ip: str, command: str, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["ssh", "-F", conf, ip, command], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(e.cmd, 124, e.stdout or "", e.stderr or "")


def _run_on(conf: str, i: dict, lines: list[str]) -> tuple[str, str]:
    """Run the lines as root on one worker; (status, output)."""
    deadline = time.time() + SSH_WAIT_SECS
    while True:
        res = _ssh(conf, i["ip"], "true", 60)
        if res.returncode == 0:
            break
        if time.time() > deadline:
            raise InstallError(f"worker pools: no ssh to {i['id']} ({i['ip']}) through the first "
                               f"control: {(res.stderr or '').strip()[-300:]}")
        time.sleep(10)
    script = "\n".join(lines)
    res = _ssh(conf, i["ip"], f"sudo bash -c {shlex.quote(script)}", UPGRADE_TIMEOUT_SECS + 120)
    status = "Success" if res.returncode == 0 else (
        "TimedOut" if res.returncode == 124 else "Failed")
    return status, (res.stdout or "") + (res.stderr or "")


def upgrade_workers(cfg, payload: dict, pool: str) -> list[str]:
    """aws_pool.upgrade_workers, over ssh: every running pool worker in
    place, one at a time, stopping at the first failure."""
    from . import cluster
    deadline = time.time() + SSH_WAIT_SECS
    while (pending := instances(cfg, pool, states="pending")) and time.time() < deadline:
        log(f"worker pools: waiting for {len(pending)} starting worker(s)")
        time.sleep(10)
    found = instances(cfg, pool, states="running")
    if not found:
        return []
    lines = upgrade_command(cfg.cloud["state_bucket"], payload)
    want = {name.split("/", 1)[1]: s for name, s in payload["sums"].items()
            if name.startswith("bin/")}
    done = []
    with tempfile.TemporaryDirectory(prefix="boxd-ssh-") as d:
        conf = os.path.join(d, "config")
        with open(conf, "w") as fh:
            fh.write(ssh_config(cfg, cluster._keys_dir))
        for n, i in enumerate(found, 1):
            log(f"worker pools: upgrading {i['id']} ({i['ip']}) in place, {n} of {len(found)}")
            status, output = _run_on(conf, i, lines)
            for line in upgrade_report(output, failed=status != "Success"):
                log(f"  {i['id']}: {line}")
            if status != "Success":
                raise InstallError(
                    f"worker pools: the upgrade of {i['id']} ended {status}; it is back on its "
                    "previous release (its output is above; `journalctl -u boxd-worker` on the "
                    "instance has more). The workers after it were not upgraded; the autoscaler "
                    "is paused until the next apply finishes (`boxd-ctl autoscaler resume` to "
                    "resume it now)")
            if "skipped:" in output:
                continue
            got = parse_installed(output)
            bad = sorted(k for k, s in want.items() if got.get(k) != s)
            if bad:
                raise InstallError(f"worker pools: {i['id']} reports other binaries than the "
                                   f"release's after the upgrade: {', '.join(bad)}")
            done.append(i["id"])
    log(f"worker pools: {len(done)} worker(s) upgraded in place")
    return done
