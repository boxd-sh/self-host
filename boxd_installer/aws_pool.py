"""[[worker_pools]] on AWS: what apply does there besides terraform.

- The spec: worker_pools.spec_values as SSM SecureString parameters under
  /boxd/<cluster>/worker/specs/<bootstrap hash>/, written once (a hash names
  one content) and pruned when no worker that isn't retired booted from it.
- The worker payload: the release's worker files in one tarball in the state
  bucket (<cluster>/releases/<release>/worker-payload-<hash>.tar.gz), which
  the pool's workers read with their instance role.
- The in-place upgrade: a new release reaches running pool workers through SSM
  Run Command, one at a time, before the controls are converged (as site.yml
  converges workers before controls). New instances boot the new image.
- The pool's instances, and terminating them all (`aws terminate-pool-instances`,
  and before destroy).
"""
import gzip
import hashlib
import io
import json
import os
import shlex
import tarfile
import tempfile
import time

from . import worker_pools
from .util import InstallError, log, run

ROOT = os.path.join(os.path.dirname(__file__), "..")
IMAGE_FILES = os.path.join(ROOT, "images", "aws-worker")
ROLE_FILES = os.path.join(ROOT, "ansible", "roles", "boxd-worker", "files")
MANAGED_BY = "boxd-autoscaler"
UPGRADE_TIMEOUT_SECS = 1800
SSM_ONLINE_SECS = 600
CONTROL_DB = "/var/lib/boxd/control/state.db"


def _aws(cfg, *args: str, check: bool = True, quiet: bool = True, input: str | None = None):
    return run(["aws", "--region", cfg.cloud["region"], "--output", "json", *args],
               capture=True, check=check, quiet=quiet, input=input)


def _json(res) -> dict:
    return json.loads(res.stdout or "{}")


# ---- the spec ----------------------------------------------------------------------------

def published_names(cfg, prefix: str) -> set[str]:
    """The parameter names (relative) under one spec prefix."""
    names, token = set(), None
    while True:
        args = ["ssm", "get-parameters-by-path", "--path", prefix, "--recursive",
                "--no-with-decryption", "--query", "{n: Parameters[].Name, t: NextToken}"]
        if token:
            args += ["--starting-token", token]
        out = _json(_aws(cfg, *args))
        names |= {n[len(prefix):] for n in out.get("n") or []}
        token = out.get("t")
        if not token:
            return names


def publish_spec(cfg, bhash: str, values: dict[str, str]) -> int:
    """Write the spec's parameters that are not there yet; how many. Never
    overwrites: the hash names the content, so what is there is the same."""
    prefix = worker_pools.ssm_prefix(cfg.name, bhash)
    params = worker_pools.ssm_parameters(values)
    have = published_names(cfg, prefix)
    n = 0
    for name, value in sorted(params.items()):
        if name in have:
            continue
        # The value through a file the CLI reads (file://), never on the command line.
        fd, path = tempfile.mkstemp(prefix="boxd-ssm-")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(value)
            _aws(cfg, "ssm", "put-parameter", "--name", prefix + name, "--type", "SecureString",
                 "--tier", "Standard", "--value", f"file://{path}",
                 "--tags", f"Key=boxd:cluster,Value={cfg.name}",
                 f"Key=boxd:bootstrap-hash,Value={bhash}")
        finally:
            os.remove(path)
        n += 1
    log(f"worker pools: spec {bhash}: {n} parameter(s) written, {len(params) - n} already there")
    return n


def spec_hashes(cfg) -> set[str]:
    """Every spec published for this cluster."""
    root = f"/boxd/{cfg.name}/worker/specs/"
    return {n.split("/")[0] for n in published_names(cfg, root) if "/" in n}


def prune_specs(cfg, keep: set[str], in_use: set[str] | None) -> int:
    """Delete the specs no worker needs: not `keep`, not booted from by a
    worker that isn't retired (`in_use`). With in_use None (control's
    state could not be read) nothing goes."""
    if in_use is None:
        log("worker pools: not pruning old specs (couldn't read which workers use them)")
        return 0
    stale = sorted(spec_hashes(cfg) - keep - in_use)
    n = 0
    for h in stale:
        prefix = worker_pools.ssm_prefix(cfg.name, h)
        names = [prefix + x for x in sorted(published_names(cfg, prefix))]
        for i in range(0, len(names), 10):
            _aws(cfg, "ssm", "delete-parameters", "--names", *names[i:i + 10])
        n += 1
    if n:
        log(f"worker pools: deleted {n} old spec(s): {', '.join(stale)}")
    return n


def delete_all_specs(cfg) -> None:
    prune_specs(cfg, set(), set())


# ---- control's view ----------------------------------------------------------------------

def control_rows(cfg, sql: str) -> list[dict] | None:
    """Rows from the first control's state.db (read only); None when it
    can't be read."""
    from . import cluster
    node = cfg.nodes_with("control")[0]
    try:
        res = cluster._ssh(cfg, node, f"sudo sqlite3 -readonly -json {CONTROL_DB} "
                                      f"{shlex.quote(sql)}", capture=True, quiet=True)
    except InstallError:
        return None
    try:
        return json.loads(res.stdout) if res.stdout.strip() else []
    except ValueError:
        return None


def hashes_in_use(cfg) -> set[str] | None:
    rows = control_rows(cfg, "SELECT DISTINCT bootstrap_hash FROM enrolled_workers "
                             "WHERE status != 'retired' AND bootstrap_hash != ''")
    return None if rows is None else {r["bootstrap_hash"] for r in rows}


# ---- the pool's instances ----------------------------------------------------------------

def instances(cfg, pool: str | None = None,
              states: str = "pending,running,stopping,stopped") -> list[dict]:
    """The instances the autoscaler launched for this cluster (one pool, or all)."""
    filters = [f"Name=tag:boxd:cluster,Values={cfg.name}",
               f"Name=tag:boxd:managed,Values={MANAGED_BY}",
               f"Name=instance-state-name,Values={states}"]
    if pool:
        filters.append(f"Name=tag:boxd:pool,Values={pool}")
    out = _json(_aws(cfg, "ec2", "describe-instances", "--filters", *filters))
    found = []
    for r in out.get("Reservations", []):
        for i in r.get("Instances", []):
            tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
            found.append({"id": i["InstanceId"], "state": i["State"]["Name"],
                          "ip": i.get("PrivateIpAddress", ""), "pool": tags.get("boxd:pool", ""),
                          "launch_id": tags.get("boxd:launch-id", ""),
                          "image": i.get("ImageId", ""),
                          "zone": (i.get("Placement") or {}).get("AvailabilityZone", ""),
                          "launched": i.get("LaunchTime", "")})
    return sorted(found, key=lambda x: x["launched"])


def in_zones(cfg, zones, names: bool = True) -> list[dict]:
    """The pool instances in these zones (the pool has one subnet per zone),
    each with the worker it runs as ("" while it has none, or unknown; names
    False doesn't ask the control node)."""
    found = [i for i in instances(cfg) if i["zone"] in zones]
    rows = control_rows(cfg, "SELECT provider_id, worker_id FROM enrolled_workers "
                             "WHERE provider_id != ''") if found and names else []
    names = {r["provider_id"]: r["worker_id"] or "" for r in rows or []}
    return [{**i, "worker": names.get(i["id"], "")} for i in found]


def _row(i: dict) -> str:
    return f"{i['id']}  {i['state']:<9} {i['ip']:<15} pool {i['pool']} launch {i['launch_id']}"


def terminate_all(cfg, yes: bool) -> int:
    """Terminate every instance the autoscaler launched for this cluster, and
    wait. The autoscaler is paused first, with no instance there too, so it
    doesn't launch more; machines on them are lost unless they were moved off."""
    from . import cluster
    from .apply import PAUSE_SETTLE_SECS
    found = instances(cfg)
    if not found and not yes:
        log("worker pools: no pool instances")
        return 0
    if not yes:
        for i in found:
            log(f"  {_row(i)}")
        raise InstallError(f"{len(found)} pool instance(s) above would be terminated, with any "
                           "machine still on them: run again with --yes")
    try:
        cluster.ctl(cfg, "autoscaler pause", quiet=True)
    except InstallError as e:
        log(f"worker pools: couldn't pause the autoscaler ({e}); going on without")
    else:
        log(f"worker pools: autoscaler paused; looking again in {PAUSE_SETTLE_SECS} s for a "
            "worker it was already launching")
        time.sleep(PAUSE_SETTLE_SECS)
    # Again, now that it's paused: one it launched since the first look goes too.
    left = {i["id"]: i for i in found + instances(cfg)}
    ids = sorted(left)
    if not ids:
        log("worker pools: no pool instances")
        return 0
    for i in ids:
        log(f"worker pools: terminating {_row(left[i])}")
    for k in range(0, len(ids), 50):
        _aws(cfg, "ec2", "terminate-instances", "--instance-ids", *ids[k:k + 50])
    _aws(cfg, "ec2", "wait", "instance-terminated", "--instance-ids", *ids)
    log(f"worker pools: {len(ids)} instance(s) terminated")
    return len(ids)


# ---- the worker payload ------------------------------------------------------------------

def payload_files(assets_root: str, scripts: dict[str, str] | None = None) -> dict[str, str]:
    """The payload's members (path in the tarball -> source file). `scripts`:
    the cloud's own boot scripts and upgrade.sh (gcp_pool), in place of AWS's."""
    b = os.path.join(assets_root, "bin")
    files = {}
    for name in ("boxd-worker", "boxd-vmm", "boxd-vmm-pool", "boxd-vmexec", "boxd-relay"):
        if os.path.exists(os.path.join(b, name)):
            files[f"bin/{name}"] = os.path.join(b, name)
    seed = {"vmlinux": "vmlinux", "initrd.img": "initrd.img", "boxd-takeoff": "boxd-takeoff",
            "sdk/boxd": "boxd-sdk", "sdk/boxd-automations": "boxd-automations",
            "sdk/run": "boxd-run", "sdk/boxd-agentd": "boxd-agentd"}
    for dest, name in seed.items():
        if os.path.exists(os.path.join(b, name)):
            files[f"seed/{dest}"] = os.path.join(b, name)
    reg = os.path.join(assets_root, "automations", "automations-registry.tar.gz")
    if os.path.exists(reg):
        files["seed/automations-registry.tar.gz"] = reg
    files["seed/sdk/xclip-shim"] = os.path.join(ROLE_FILES, "xclip-shim.sh")
    files["sbin/boxd-guest-fw"] = os.path.join(ROLE_FILES, "boxd-guest-fw.sh")
    if scripts is None:
        for name in ("boxd-aws", "boxd-worker-seed", "boxd-worker-bootstrap"):
            files[f"sbin/{name}"] = os.path.join(IMAGE_FILES, name)
        files["upgrade.sh"] = os.path.join(IMAGE_FILES, "upgrade.sh")
    else:
        files.update(scripts)
    for need in ("bin/boxd-worker", "bin/boxd-vmm", "seed/vmlinux", "seed/initrd.img"):
        if need not in files:
            raise InstallError(f"the release has no {need.split('/', 1)[1]} for the worker payload")
    return files


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_payload(assets_root: str, out: str,
                  files: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """The payload tarball at `out`, byte for byte the same for the same
    files (no times, owners or order of its own); its sha256 and each
    member's."""
    files = payload_files(assets_root) if files is None else files
    sums = {name: _sha256(src) for name, src in files.items()}
    manifest = "".join(f"{sums[n]}  {n}\n" for n in sorted(sums)).encode()
    with open(out, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        def add(name: str, data: bytes | None, src: str | None, mode: int):
            info = tarfile.TarInfo(name)
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            info.mode = mode
            if src is not None:
                info.size = os.path.getsize(src)
                with open(src, "rb") as fh:
                    tar.addfile(info, fh)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        add("SHA256SUMS", manifest, None, 0o644)
        for name in sorted(files):
            add(name, None, files[name], 0o644 if name.endswith((".tar.gz", "vmlinux", ".img"))
                else 0o755)
    return _sha256(out), sums


def payload_key(cfg, sha: str) -> str:
    return f"{cfg.name}/releases/{cfg.assets_version}/worker-payload-{sha[:16]}.tar.gz"


def upload_payload(cfg, assets_root: str, work_dir: str) -> dict:
    """Build the payload and put it in the state bucket unless it is there;
    {key, sha256, sums}."""
    path = os.path.join(work_dir, "worker-payload.tar.gz")
    sha, sums = build_payload(assets_root, path)
    key = payload_key(cfg, sha)
    bucket = cfg.cloud["state_bucket"]
    head = _aws(cfg, "s3api", "head-object", "--bucket", bucket, "--key", key, check=False)
    if head.returncode != 0:
        log(f"worker pools: uploading the worker payload ({os.path.getsize(path) >> 20} MiB) "
            f"to s3://{bucket}/{key}")
        run(["aws", "--region", cfg.cloud["region"], "s3", "cp", "--only-show-errors", path,
             f"s3://{bucket}/{key}"])
    return {"key": key, "sha256": sha, "sums": sums}


def delete_payloads(cfg) -> None:
    """destroy: every worker payload of this cluster in the state bucket."""
    run(["aws", "--region", cfg.cloud["region"], "s3", "rm", "--recursive", "--only-show-errors",
         f"s3://{cfg.cloud['state_bucket']}/{cfg.name}/releases/"], check=False)


# ---- the in-place upgrade ----------------------------------------------------------------

def upgrade_command(bucket: str, payload: dict) -> list[str]:
    """The shell lines SSM runs on a worker (AWS-RunShellScript)."""
    key = shlex.quote(payload["key"])
    return [
        "set -eu",
        "d=$(mktemp -d /var/tmp/boxd-upgrade.XXXXXX)",
        "trap 'rm -rf \"$d\"' EXIT",
        f"/usr/local/sbin/boxd-aws s3-get {shlex.quote(bucket)} {key} \"$d/payload.tar.gz\"",
        f"echo '{payload['sha256']}  '\"$d/payload.tar.gz\" | sha256sum -c --quiet",
        "tar -xzf \"$d/payload.tar.gz\" -C \"$d\"",
        "\"$d/upgrade.sh\"",
    ]


def parse_installed(output: str) -> dict[str, str]:
    """upgrade.sh's `installed <name> <sha256>` lines."""
    out = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "installed":
            out[parts[1]] = parts[2]
    return out


def _run_on(cfg, iid: str, lines: list[str]) -> tuple[str, str]:
    """Run shell lines on one instance through SSM; (status, output)."""
    params = json.dumps({"commands": lines, "executionTimeout": [str(UPGRADE_TIMEOUT_SECS)]})
    send = ["ssm", "send-command", "--instance-ids", iid, "--document-name",
            "AWS-RunShellScript", "--comment", "boxd worker upgrade",
            "--timeout-seconds", "60", "--parameters", params]
    # A worker that has just started isn't registered with SSM for a minute or two.
    deadline = time.time() + SSM_ONLINE_SECS
    while True:
        res = _aws(cfg, *send, check=False)
        if res.returncode == 0 or "InvalidInstanceId" not in (res.stderr or "") \
                or time.time() > deadline:
            break
        time.sleep(10)
    if res.returncode != 0:
        raise InstallError(f"worker pools: SSM can't run a command on {iid}: "
                           f"{(res.stderr or '').strip()}")
    cid = _json(res)["Command"]["CommandId"]
    deadline = time.time() + UPGRADE_TIMEOUT_SECS + 120
    while time.time() < deadline:
        time.sleep(5)
        res = _aws(cfg, "ssm", "get-command-invocation", "--command-id", cid,
                   "--instance-id", iid, check=False)
        if res.returncode != 0:
            continue  # InvocationDoesNotExist right after the send
        inv = _json(res)
        if inv.get("Status") in ("Success", "Failed", "Cancelled", "TimedOut",
                                 "Cancelling", "Undeliverable", "Terminated"):
            return inv["Status"], (inv.get("StandardOutputContent", "")
                                   + inv.get("StandardErrorContent", ""))
    return "TimedOut", ""


def upgrade_report(output: str, failed: bool) -> list[str]:
    """What apply shows of a worker's upgrade output: every line upgrade.sh
    logs (boxd-upgrade: ...), and after a failure the last 30 others too (the
    journal it prints), in order. curl's failed health probes are left out:
    one a second for a minute would push everything else away."""
    lines = [ln for ln in output.strip().splitlines()
             if ln.strip() and not ln.startswith("curl: (")]
    ours = {k for k, ln in enumerate(lines) if ln.startswith("boxd-upgrade:")}
    rest = [k for k in range(len(lines)) if k not in ours][-30:] if failed else []
    return [lines[k] for k in sorted(ours | set(rest))]


def upgrade_workers(cfg, payload: dict, pool: str) -> list[str]:
    """Upgrade every running pool worker in place, one at a time; the ids
    done. Stops at the first failure (that worker is back on its old files:
    upgrade.sh restores them)."""
    # One the autoscaler launched just before its pause is upgraded too, once it runs.
    if pending := [i["id"] for i in instances(cfg, pool, states="pending")]:
        log(f"worker pools: waiting for {len(pending)} starting worker(s)")
        _aws(cfg, "ec2", "wait", "instance-running", "--instance-ids", *pending)
    found = instances(cfg, pool, states="running")
    if not found:
        return []
    lines = upgrade_command(cfg.cloud["state_bucket"], payload)
    want = {name.split("/", 1)[1]: s for name, s in payload["sums"].items()
            if name.startswith("bin/")}
    done = []
    for n, i in enumerate(found, 1):
        log(f"worker pools: upgrading {i['id']} ({i['ip']}) in place, {n} of {len(found)}")
        status, output = _run_on(cfg, i["id"], lines)
        for line in upgrade_report(output, failed=status != "Success"):
            log(f"  {i['id']}: {line}")
        if status != "Success":
            raise InstallError(
                f"worker pools: the upgrade of {i['id']} ended {status}; it is back on its "
                "previous release (its output is above; `journalctl -u boxd-worker` on the "
                "instance has more). The workers after it were not upgraded; the autoscaler is "
                "paused until the next apply finishes (`boxd-ctl autoscaler resume` to resume "
                "it now)")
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
