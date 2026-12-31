"""GCP: IAP-tunnelled ssh, one GCS bucket for terraform + installer state,
Google Trust Services as the default ACME CA."""
import base64
import os

from ..util import InstallError, run

REQUIRED = ("project", "region", "zone", "vpc_cidr", "image_family", "state_bucket")
# None: read from each host, as on AWS (gVNIC machine types name it ens3 or
# enp0s3 rather than ens4).
DEFAULT_INTERFACE = None
# [network] guest_mtu in routed mode when cluster.toml sets none: 0, the
# guest's own 1500. The VPC terraform makes carries 8896 (terraform/gcp
# var.mtu), so Geneve's 50 bytes fit. (On a VPC left at GCP's 1460 it would
# be 1410: set guest_mtu.)
ROUTED_GUEST_MTU = 0
DEFAULT_CA = "gts"
TF_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "terraform", "gcp"))
SSH_PATH = "IAP"
SSH_HINT = "roles/iap.tunnelResourceAccessor"
# Service account ids are 6-30 chars: <name>-backups and <name>-storage.
SA_ID_MAX = 30
# GCS bucket names: <project>-<name>-storage, at most 63 chars.
BUCKET_NAME_MAX = 63

def required(table: dict) -> tuple[str, ...]:
    """The [gcp] keys every cluster.toml needs (config._validate)."""
    return REQUIRED

def _auto_storage(doc: dict) -> bool:
    """[storage_engine] declared makes terraform create the cluster's bucket,
    a service account with access to it alone, and attach that account to the
    worker instances (no key anywhere), unless [gcp] auto_storage_bucket = false."""
    return isinstance(doc.get("storage_engine"), dict) and \
        doc["gcp"].get("auto_storage_bucket", True) is not False

def validate(doc: dict, errs: list[str]) -> None:
    # Private ingress is AWS-only; ignoring it here would expose a cluster
    # the operator meant to keep private.
    for k in ("ingress", "ingress_cidrs"):
        if k in doc["gcp"]:
            errs.append(f"[gcp].{k} is not supported (private ingress is AWS-only)")
    for k in ("bucket_access", "auto_snapshot_archive"):
        if k in doc["gcp"]:
            errs.append(f"[gcp].{k} is not supported (AWS-only)")
    for n in doc.get("nodes", []):
        if isinstance(n, dict) and "min_cpu_platform" in n and not (
                isinstance(n["min_cpu_platform"], str) and n["min_cpu_platform"]):
            errs.append(f"{n.get('name', '[[nodes]]')}: min_cpu_platform must be a CPU platform "
                        'name, e.g. "Intel Ice Lake"')
    name = doc["cluster"]["name"]
    accounts = [s for s, on in (("-backups", doc["gcp"].get("auto_backups", True)),
                                ("-storage", _auto_storage(doc))) if on]
    if accounts and len(name) + len("-backups") > SA_ID_MAX:
        errs.append(f"[cluster].name must be <= {SA_ID_MAX - len('-backups')} chars on GCP: "
                    f"the service accounts {' and '.join(f'<name>{s}' for s in accounts)} "
                    f"are at most {SA_ID_MAX} chars")
    key = doc["gcp"].get("storage_key_file")
    if key is not None:
        if not (isinstance(key, str) and key):
            errs.append("[gcp].storage_key_file must be the path of a service account key "
                        "(JSON), relative to cluster.toml")
        elif not _auto_storage(doc):
            errs.append("[gcp].storage_key_file is for the bucket terraform makes: it needs "
                        "[storage_engine] and [gcp] auto_storage_bucket not false")
    if _auto_storage(doc):
        bucket = f"{doc['gcp'].get('project', '')}-{name}-storage"
        if len(bucket) > BUCKET_NAME_MAX:
            errs.append(f"the storage bucket name {bucket} is {len(bucket)} chars, over GCS's "
                        f"{BUCKET_NAME_MAX}: shorten [cluster].name")

# Where the static workers keep [gcp] storage_key_file (render ships it; their
# bucket.toml's service_account names it).
STORAGE_KEY_PATH = "/etc/boxd/storage-gcp.json"

def storage_key_file(doc: dict) -> str | None:
    """[gcp] storage_key_file: a service account key the static workers reach
    the storage engine's bucket with, instead of the storage account terraform
    attaches to them (attaching one stops every running worker once)."""
    return doc.get("gcp", {}).get("storage_key_file")

def _key_member(cfg, key_name: str, name: str | None) -> str:
    """The IAM member of the service account key file [gcp].<key_name> names
    (its client_email); "" without one."""
    if not name:
        return ""
    import json
    path = os.path.join(cfg.base_dir, name)
    try:
        with open(path) as fh:
            key = json.load(fh)
    except (OSError, ValueError) as e:
        raise InstallError(f"[gcp].{key_name} {name}: not a readable service account "
                           f"key ({e})") from None
    email = key.get("client_email") if isinstance(key, dict) else None
    if not email or key.get("type") != "service_account":
        raise InstallError(f"[gcp].{key_name} {name} is not a service account key "
                           "(JSON with type = service_account and client_email)")
    return f"serviceAccount:{email}"

def autoscaler_member(cfg) -> str:
    """The IAM member the autoscaler calls Compute Engine as when [gcp]
    autoscaler_key_file names a key: its service account (client_email). ""
    without one: terraform makes the account and attaches it to the controls."""
    from .. import worker_pools
    return _key_member(cfg, "autoscaler_key_file", worker_pools.autoscaler_key_file(cfg.doc))

def storage_key_member(cfg) -> str:
    """The IAM member the static workers reach the storage bucket as when
    [gcp] storage_key_file names a key; "" without one (the attached account)."""
    return _key_member(cfg, "storage_key_file", storage_key_file(cfg.doc))


def tfvars(cfg, state, nodes: list[dict]) -> dict:
    from .. import worker_pools
    by_name = {n.name: n for n in cfg.nodes}
    for n in nodes:
        # [[nodes]] min_cpu_platform: e.g. "Intel Ice Lake", so that a static N2
        # worker is the same CPU as the pool's.
        n["min_cpu_platform"] = by_name[n["name"]].raw.get("min_cpu_platform")
    pools = bool(worker_pools.declared(cfg.doc))
    return {
        "worker_pools_on": pools,
        "autoscaler_member": autoscaler_member(cfg) if pools else "",
        "state_bucket": cfg.cloud["state_bucket"],
        "project": cfg.cloud["project"],
        "region": cfg.cloud["region"],
        "zone": cfg.cloud["zone"],
        "cluster_name": cfg.name,
        "vpc_cidr": cfg.vpc_cidr,
        "boot_image": _resolve_boot_image(cfg),
        "deploy_ssh_pubkey": state.deploy_pubkey(),
        "enable_backups": cfg.cloud.get("auto_backups", True),
        "enable_storage_bucket": _auto_storage(cfg.doc),
        "storage_key_member": storage_key_member(cfg) if _auto_storage(cfg.doc) else "",
        "nodes": nodes,
    }

def _resolve_boot_image(cfg) -> str:
    """Concrete image self_link for [gcp].image_family — resolved here so the
    tf plan never contains an unknown create-only image (see main.tf)."""
    res = run(["gcloud", "compute", "images", "describe-from-family",
               cfg.cloud["image_family"], "--project=ubuntu-os-cloud",
               "--format=value(selfLink)"], capture=True)
    link = res.stdout.strip()
    if not link:
        raise InstallError(f"could not resolve image family {cfg.cloud['image_family']}")
    return link

def tf_key_env(key: bytes) -> dict:
    """CSEK for the GCS state object: GCS uses it server-side but never
    stores it — bucket access alone reads nothing."""
    return {"GOOGLE_ENCRYPTION_KEY": base64.b64encode(key).decode()}

def backend_args(cfg) -> list[str]:
    return [f"-backend-config=bucket={cfg.cloud['state_bucket']}",
            f"-backend-config=prefix={cfg.name}"]

def state_url(cfg) -> str:
    return f"gs://{cfg.cloud['state_bucket']}/{cfg.name}/installer-state.enc"

def object_size(cfg, url: str) -> int | None:
    res = run(["gcloud", "storage", "objects", "describe", url,
               "--format=value(size)"], capture=True, check=False)
    return int(res.stdout.strip()) if res.returncode == 0 else None

def download(cfg, url: str, path: str) -> None:
    run(["gcloud", "storage", "cp", url, path], capture=True)

def upload(cfg, path: str, url: str) -> None:
    run(["gcloud", "storage", "cp", path, url], capture=True)

def copy(cfg, src: str, dst: str) -> None:
    run(["gcloud", "storage", "cp", src, dst], capture=True, check=False)

def preflight(cfg) -> None:
    run(["gcloud", "auth", "print-access-token"], capture=True)

def ssh_proxy_command(cfg) -> str:
    return (f"gcloud compute start-iap-tunnel %h %p --listen-on-stdin "
            f"--project={cfg.cloud['project']} --zone={cfg.cloud['zone']} --verbosity=warning")

def ssh_target(node, tf_out: dict) -> str:
    """IAP resolves instance names, which equal node names."""
    return node.name

def host_vars(node, tf_out: dict) -> dict:
    return {}
