"""Installer state: stable node-id allocations + generated secrets.

state/ is the precious directory — installer.json (allocations), keys/
(secrets and keypairs), assets/ (extracted zips), composio.json (auth-config
cache). Everything under out/ is regenerable; nothing under state/ is.
"""
import json
import os
import secrets as pysecrets

from .util import InstallError, run

ROLE_ID_ORDER = ["control", "worker", "proxy", "dns", "console", "metrics"]
# The cluster's egress CA in keys/ (State.egress_ca); the same names boxd
# gives a worker's own pair under its data dir (boxd_egress::ca).
EGRESS_CA_CERT = "egress-ca.pem"
EGRESS_CA_KEY = "egress-ca.key"

def generate_egress_ca() -> tuple[str, str]:
    """A self-signed CA for boxd's egress proxy: P-256, basicConstraints
    CA:TRUE (boxd refuses a configured cert without it), the key as PKCS#8
    (what rcgen's KeyPair::from_pem reads). 100 years, as rcgen's default for
    the pair a worker makes itself: guests install it once, at boot."""
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("openssl"):
        raise InstallError("openssl not found on PATH (needed to make the egress CA)")
    d = tempfile.mkdtemp(prefix="boxd-egress-ca-")
    try:
        key, cert = os.path.join(d, "ca.key"), os.path.join(d, "ca.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key,
                        "-out", cert, "-days", "36500", "-subj", "/CN=boxd egress CA",
                        "-addext", "basicConstraints=critical,CA:TRUE",
                        "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
                       check=True, capture_output=True)
        pkcs8 = subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-in", key],
                               check=True, capture_output=True, text=True).stdout
        with open(cert) as fh:
            return fh.read(), pkcs8
    except subprocess.CalledProcessError as e:
        raise InstallError(f"making the egress CA failed: {e.stderr!r}") from None
    finally:
        shutil.rmtree(d, ignore_errors=True)
RAFT_PORT = {"control": 7000, "worker": 7000, "proxy": 7001, "dns": 7002}

# [[worker_pools]]: the enrollment PKI in keys/. A CA the pool's workers trust
# (ENROLL_CA_DAYS) and one certificate for the controls' enrollment listener,
# named ENROLL_NAME (boxd-worker enroll checks that name, not an address).
ENROLL_CA_CERT = "enroll-ca.pem"
ENROLL_CA_KEY = "enroll-ca.key"
ENROLL_CERT = "enroll.pem"
ENROLL_KEY = "enroll.key"
ENROLL_NAME = "enroll.boxd"
ENROLL_CA_DAYS = 3650
ENROLL_CERT_DAYS = 365
# apply makes a new listener certificate when the old one has fewer days left
# than this, and a new CA (and certificate) when the CA has fewer than
# ENROLL_CA_RENEW_DAYS. Only new instances read the CA, at their first boot.
ENROLL_CERT_RENEW_DAYS = 30
ENROLL_CA_RENEW_DAYS = 365
WORKER_JOIN_TOKEN = "worker_join_token"

def _openssl(*args: str, input: str | None = None) -> str:
    import shutil
    import subprocess
    if not shutil.which("openssl"):
        raise InstallError("openssl not found on PATH (needed for the enrollment certificates)")
    try:
        return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True,
                              input=input).stdout
    except subprocess.CalledProcessError as e:
        raise InstallError(f"openssl {args[0]} failed: {e.stderr.strip()[-500:]}") from None

def cert_days_left(pem: str, now: float | None = None) -> float:
    """Days until a PEM certificate expires (negative once it has)."""
    import datetime
    import time
    end = _openssl("x509", "-noout", "-enddate", input=pem).strip().partition("=")[2]
    when = datetime.datetime.strptime(end, "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=datetime.timezone.utc).timestamp()
    return (when - (time.time() if now is None else now)) / 86400

def generate_enroll_ca() -> tuple[str, str]:
    """The enrollment CA: P-256, CA:TRUE, ENROLL_CA_DAYS."""
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="boxd-enroll-ca-")
    try:
        key, cert = os.path.join(d, "ca.key"), os.path.join(d, "ca.pem")
        _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                 "-nodes", "-keyout", key, "-out", cert, "-days", str(ENROLL_CA_DAYS),
                 "-subj", "/CN=boxd worker enrollment CA",
                 "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        with open(cert) as c, open(key) as k:
            return c.read(), k.read()
    finally:
        shutil.rmtree(d, ignore_errors=True)

def generate_enroll_cert(ca_cert: str, ca_key: str) -> tuple[str, str]:
    """The controls' enrollment listener certificate: DNS name ENROLL_NAME
    (the only name boxd-control accepts for it), signed by the enrollment CA,
    ENROLL_CERT_DAYS. The key as PKCS#8."""
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="boxd-enroll-cert-")
    try:
        p = {n: os.path.join(d, n) for n in ("ca.pem", "ca.key", "leaf.key", "leaf.csr",
                                             "leaf.pem", "ext.cnf")}
        for name, value in (("ca.pem", ca_cert), ("ca.key", ca_key)):
            fd = os.open(p[name], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(value)
        with open(p["ext.cnf"], "w") as fh:
            fh.write(f"subjectAltName=DNS:{ENROLL_NAME}\nbasicConstraints=critical,CA:FALSE\n"
                     "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")
        _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-keyout", p["leaf.key"], "-out", p["leaf.csr"], "-subj", f"/CN={ENROLL_NAME}")
        _openssl("x509", "-req", "-in", p["leaf.csr"], "-CA", p["ca.pem"], "-CAkey", p["ca.key"],
                 "-CAcreateserial", "-out", p["leaf.pem"], "-days", str(ENROLL_CERT_DAYS),
                 "-extfile", p["ext.cnf"])
        key = _openssl("pkcs8", "-topk8", "-nocrypt", "-in", p["leaf.key"])
        with open(p["leaf.pem"]) as fh:
            return fh.read(), key
    finally:
        shutil.rmtree(d, ignore_errors=True)

class State:
    def __init__(self, state_dir: str):
        self.dir = state_dir
        self.keys_dir = os.path.join(state_dir, "keys")
        self.path = os.path.join(state_dir, "installer.json")
        os.makedirs(self.keys_dir, exist_ok=True)
        self.data: dict = {"node_ids": {}, "vnis": {}, "bridge_indexes": {}}
        if os.path.exists(self.path):
            with open(self.path) as fh:
                self.data = json.load(fh)

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def allocate(self, cfg) -> "Allocation":
        ids: dict = self.data.setdefault("node_ids", {})
        # A retired id (retire_node_id) is never handed out again: a Raft
        # learner removed under an id must not come back under it.
        retired = self.data.get("retired_node_ids", [])
        next_id = max([0] + [v for v in ids.values()] + list(retired)) + 1
        for role in ROLE_ID_ORDER:
            for node in cfg.nodes_with(role):
                key = f"{node.name}/{role}"
                if key not in ids:
                    ids[key] = next_id
                    next_id += 1

        vnis: dict = self.data.setdefault("vnis", {})
        next_vni = max([cfg.network["vni_range_start"] - 1] + list(vnis.values())) + 1
        # Routed: one pool, no per-worker VNI or /16 (those of a cluster that
        # was bridge stay, unused, so going back keeps the old addresses).
        for node in cfg.nodes_with("worker") if cfg.network_mode != "routed" else []:
            if node.name not in vnis:
                vnis[node.name] = next_vni
                next_vni += 1
        bridges = self.data["bridge_indexes"] = self.bridge_indexes_for(cfg)

        services = self.allocate_service_addresses(cfg)
        self.save()
        return Allocation(cfg, ids, vnis, bridges, services)

    def bridge_indexes_for(self, cfg) -> dict:
        """Every worker's bridge index as allocate() gives them, without saving: the remembered
        ones (every worker that ever had one, removed ones included) and the next free ones for
        workers cluster.toml adds, in its order. Routed mode adds none."""
        bridges = dict(self.data.get("bridge_indexes", {}))
        next_bridge = max([-1] + list(bridges.values())) + 1
        for node in cfg.nodes_with("worker") if cfg.network_mode != "routed" else []:
            if node.name not in bridges:
                bridges[node.name] = next_bridge
                next_bridge += 1
        return bridges

    def allocate_service_addresses(self, cfg) -> dict:
        """Each private service name's service address (canonical name to address), from
        [network] service_range. Remembered for good: a box and its snapshots hold the address,
        so it never moves to another name (private_services.allocate)."""
        from . import private_services
        names: list[str] = []
        for s in private_services.declared(cfg.doc):
            n = private_services.canonical(s["name"])
            if n not in names:
                names.append(n)
        remembered: dict = self.data.setdefault("service_addresses", {})
        if not names:
            return {}
        try:
            return private_services.allocate(remembered, names,
                                             private_services.service_range(cfg.doc))
        except private_services.AllocationError as e:
            raise InstallError(str(e)) from None

    def drop_service_addresses(self) -> int:
        """Forget every private service's address; the next apply allocates afresh. Boxes that
        resolved a name before keep dialling the old address until they look it up again."""
        n = len(self.data.pop("service_addresses", {}) or {})
        self.save()
        return n

    def removed_members(self, cfg) -> dict[str, dict[str, int]]:
        """The Raft members this state has an id for that cluster.toml no
        longer lists, as {node name: {role: node id}}: a node taken out of
        the file, or one that lost a Raft role. Nothing in the cluster
        forgets them on its own (a missing proxy keeps its machines), so
        apply warns and asks before taking them out."""
        present = {f"{n.name}/{role}" for role in RAFT_PORT for n in cfg.nodes_with(role)}
        out: dict[str, dict[str, int]] = {}
        for key, node_id in self.data.get("node_ids", {}).items():
            name, _, role = key.rpartition("/")
            if role in RAFT_PORT and key not in present:
                out.setdefault(name, {})[role] = node_id
        return {name: dict(sorted(roles.items(), key=lambda kv: ROLE_ID_ORDER.index(kv[0])))
                for name, roles in sorted(out.items())}

    def retire_node_id(self, key: str) -> int | None:
        """Forget the id of `<node name>/<role>` for good (a GKE worker whose
        ordinal was removed): the name gets a new id if it comes back, and no
        one gets this one. Returns the retired id, None when there was none."""
        ids: dict = self.data.setdefault("node_ids", {})
        if key not in ids:
            return None
        node_id = ids.pop(key)
        retired = self.data.setdefault("retired_node_ids", [])
        if node_id not in retired:
            retired.append(node_id)
        self.save()
        return node_id

    def _secret_file(self, name: str, generate) -> str:
        path = os.path.join(self.keys_dir, name)
        if not os.path.exists(path):
            value = generate()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(value)
        with open(path) as fh:
            return fh.read().strip()

    def secrets_kek(self) -> str:
        return self._secret_file("secrets_kek", lambda: pysecrets.token_hex(32))

    def jwt_secret(self) -> str:
        return self._secret_file("jwt_secret", lambda: pysecrets.token_urlsafe(32))

    def automations_webhook_secret(self) -> str:
        return self._secret_file("automations_webhook_secret", lambda: pysecrets.token_hex(32))

    def clickhouse_password(self) -> str:
        return self._secret_file("clickhouse_password", lambda: pysecrets.token_urlsafe(24))

    def providers_path(self) -> str:
        return os.path.join(self.keys_dir, "providers.toml")

    def load_providers(self) -> dict:
        """Secret service tables ([google], [github], …) kept in the encrypted
        state instead of plaintext cluster.toml. Merged over cluster.toml at
        render time (overlay wins)."""
        import tomllib
        path = self.providers_path()
        if not os.path.exists(path):
            return {}
        with open(path, "rb") as fh:
            return tomllib.load(fh)

    def drop_acme_eab(self) -> int:
        """Forget stored EAB keys; the next acme_eab() mints afresh. Only for
        a cluster whose ACME account never got registered (a live account is
        looked up by its kid: see acme_eab)."""
        n = 0
        for name in os.listdir(self.keys_dir) if os.path.isdir(self.keys_dir) else []:
            if name.startswith("acme_eab") and name.endswith(".json"):
                os.remove(os.path.join(self.keys_dir, name))
                n += 1
        return n

    def acme_eab(self, ca: str, *, project: str | None = None,
                 email: str | None = None) -> dict:
        """External Account Binding pair for the cluster's ACME CA, obtained
        ONCE and kept in state.

        gts: minted via gcloud (the google-beta
        google_public_ca_external_account_key resource returns unusable key
        material — verified 2026-09-02). SINGLE-USE: after the cluster
        registers its ACME account this pair is its identity (looked up by
        kid) — never re-mint for a live cluster.

        zerossl: issued by ZeroSSL's EAB endpoint for the contact email (no
        ZeroSSL account setup needed). Reusable — boxd registers a fresh
        account per process with it."""
        name = "acme_eab.json" if ca == "gts" else f"acme_eab_{ca}.json"
        path = os.path.join(self.keys_dir, name)
        if not os.path.exists(path):
            pair = _mint_gts_eab(project) if ca == "gts" else _mint_zerossl_eab(email)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(pair, fh, indent=1)
        with open(path) as fh:
            return json.load(fh)

    def ensure_keypairs(self) -> None:
        """ssh-keygen/openssl-backed material, needed for apply (not render)."""
        deploy = os.path.join(self.keys_dir, "boxd-deploy")
        if not os.path.exists(deploy):
            run(["ssh-keygen", "-t", "ed25519", "-f", deploy, "-N", "", "-C", "boxd-deploy"])
        host = os.path.join(self.keys_dir, "proxy_host_ed25519")
        if not os.path.exists(host):
            run(["ssh-keygen", "-t", "ed25519", "-f", host, "-N", "", "-C", "boxd-proxy-host"])
        pem = os.path.join(self.keys_dir, "wildcard.pem")
        if not os.path.exists(pem):
            run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                 "ec_paramgen_curve:prime256v1", "-nodes",
                 "-keyout", os.path.join(self.keys_dir, "wildcard.key"),
                 "-out", pem, "-days", "365",
                 "-subj", "/CN=bootstrap.invalid"])

    def egress_ca(self) -> tuple[str, str] | None:
        """The cluster's egress CA pair (cert PEM, key PEM), or None before
        apply made or adopted one (ensure_egress_ca). Every worker gets the
        same pair (worker.toml egress_ca_cert / egress_ca_key): a machine
        that moves to another worker keeps trusting the leaves its egress
        proxy mints."""
        paths = [os.path.join(self.keys_dir, f) for f in (EGRESS_CA_CERT, EGRESS_CA_KEY)]
        if not all(os.path.exists(p) for p in paths):
            return None
        out = []
        for p in paths:
            with open(p) as fh:
                out.append(fh.read())
        return out[0], out[1]

    def store_egress_ca(self, cert: str, key: str) -> None:
        """Keep a pair; never replaces one (guests trust it from their boot)."""
        if self.egress_ca() is not None:
            raise InstallError("an egress CA is already in state; it is never replaced")
        for name, value in ((EGRESS_CA_KEY, key), (EGRESS_CA_CERT, cert)):
            fd = os.open(os.path.join(self.keys_dir, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(value if value.endswith("\n") else value + "\n")

    def worker_join_token(self, create: bool = True) -> str | None:
        """The token a pool's new workers enroll with ([control.enrollment]
        join_token). Made at the first apply with [[worker_pools]]; None
        before that when `create` is false."""
        path = os.path.join(self.keys_dir, WORKER_JOIN_TOKEN)
        if not create and not os.path.exists(path):
            return None
        return self._secret_file(WORKER_JOIN_TOKEN, lambda: pysecrets.token_urlsafe(32))

    def _write_key_file(self, name: str, value: str) -> None:
        path = os.path.join(self.keys_dir, name)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(value if value.endswith("\n") else value + "\n")
        os.replace(tmp, path)

    def _read_key_file(self, name: str) -> str | None:
        path = os.path.join(self.keys_dir, name)
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return fh.read()

    def enroll_pki(self) -> tuple[str, str, str] | None:
        """(CA cert, listener cert, listener key) PEMs, or None before
        ensure_enroll_pki made them."""
        vals = [self._read_key_file(n) for n in (ENROLL_CA_CERT, ENROLL_CERT, ENROLL_KEY)]
        return None if None in vals else (vals[0], vals[1], vals[2])

    def ensure_enroll_pki(self, now: float | None = None) -> list[str]:
        """Make the enrollment CA and listener certificate, or renew them
        (ENROLL_CERT_RENEW_DAYS, ENROLL_CA_RENEW_DAYS). Returns what changed,
        for the log."""
        from .util import log
        changed = []
        ca, ca_key = self._read_key_file(ENROLL_CA_CERT), self._read_key_file(ENROLL_CA_KEY)
        if ca is None or ca_key is None or cert_days_left(ca, now) < ENROLL_CA_RENEW_DAYS:
            ca, ca_key = generate_enroll_ca()
            self._write_key_file(ENROLL_CA_KEY, ca_key)
            self._write_key_file(ENROLL_CA_CERT, ca)
            changed.append("enrollment CA")
        cert = self._read_key_file(ENROLL_CERT)
        if (changed or cert is None or self._read_key_file(ENROLL_KEY) is None
                or cert_days_left(cert, now) < ENROLL_CERT_RENEW_DAYS):
            cert, key = generate_enroll_cert(ca, ca_key)
            self._write_key_file(ENROLL_KEY, key)
            self._write_key_file(ENROLL_CERT, cert)
            changed.append(f"enrollment certificate ({ENROLL_NAME}, {ENROLL_CERT_DAYS} days)")
        for what in changed:
            log(f"worker pools: made a new {what}")
        return changed

    def worker_pools(self) -> dict:
        """What apply recorded per pool: the image it put in the launch
        template, the spec it published."""
        return self.data.setdefault("worker_pools", {})

    def storage_prefix(self) -> str:
        """The storage engine's prefix in its bucket, engine/<nonce>: made once,
        at the first render with [storage_engine], and kept until destroy
        clears it (clear_storage_engine). A cluster rebuilt after destroy gets
        a new one, so it never shares objects with the dead one, even in the
        same bucket. Not the cluster id: that exists only after the converge."""
        prefix = self.data.get("storage_prefix")
        if not prefix:
            prefix = f"engine/{pysecrets.token_hex(8)}"
            self.data["storage_prefix"] = prefix
            self.save()
        return prefix

    def storage_guard(self) -> dict | None:
        """The one-way guard (written once the storage catalog is on): the
        bundle, the bucket's identity and when the catalog went on. While it
        is set, apply refuses to turn the engine off or move its bucket."""
        return self.data.get("storage_engine")

    def set_storage_guard(self, guard: dict) -> None:
        self.data["storage_engine"] = guard
        self.save()

    def clear_storage_engine(self) -> None:
        """destroy: the instances are gone, so the next apply is a new cluster
        with a new prefix."""
        self.data.pop("storage_engine", None)
        self.data.pop("storage_prefix", None)
        self.save()

    def deploy_pubkey(self) -> str:
        path = os.path.join(self.keys_dir, "boxd-deploy.pub")
        if not os.path.exists(path):
            raise InstallError("state/keys/boxd-deploy.pub missing — run apply (or ensure_keypairs) first")
        with open(path) as fh:
            return fh.read().strip()

ZEROSSL_EAB_URL = "https://api.zerossl.com/acme/eab-credentials-email"

def _mint_gts_eab(project: str | None) -> dict:
    if not project:
        raise InstallError("GTS EAB minting needs a GCP project")
    res = run(["gcloud", "publicca", "external-account-keys", "create",
               f"--project={project}", "--format=json"], capture=True)
    d = json.loads(res.stdout)
    return {"kid": d["keyId"], "hmac": d["b64MacKey"]}

def _mint_zerossl_eab(email: str | None) -> dict:
    import urllib.error
    import urllib.parse
    import urllib.request
    if not email:
        raise InstallError("ZeroSSL EAB needs [acme].contact_email")
    req = urllib.request.Request(ZEROSSL_EAB_URL, method="POST",
                                 data=urllib.parse.urlencode({"email": email}).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            d = json.load(resp)
    except (urllib.error.URLError, ValueError) as e:
        raise InstallError(f"ZeroSSL EAB request failed: {e}")
    if not (d.get("success") and d.get("eab_kid") and d.get("eab_hmac_key")):
        raise InstallError(f"ZeroSSL EAB request refused: {d.get('error', d)}")
    return {"kid": d["eab_kid"], "hmac": d["eab_hmac_key"]}

class Allocation:
    def __init__(self, cfg, ids: dict, vnis: dict, bridges: dict,
                 service_addresses: dict | None = None):
        self.cfg = cfg
        self.ids = ids
        self.vnis = vnis
        self.bridge_indexes = bridges
        # Private service name (canonical) to its service address.
        self.service_addresses = service_addresses or {}

    def node_id(self, node_name: str, role: str) -> int:
        return self.ids[f"{node_name}/{role}"]

    def bridge_subnet(self, node_name: str) -> str:
        base = self.cfg.network["bridge_subnet_base"]
        o = base.split(".")
        second = int(o[1]) + self.bridge_indexes[node_name]
        return f"{o[0]}.{second}.0.0/16"

    def bridge_gateway(self, node_name: str) -> str:
        return self.bridge_subnet(node_name).split("/")[0].rsplit(".", 3)[0] + \
            "." + self.bridge_subnet(node_name).split(".")[1] + ".0.1"

    def peers(self) -> list[dict]:
        return [{"id": self.node_id(n.name, "control"), "addr": f"{n.internal_ip}:7000"}
                for n in self.cfg.nodes_with("control")]

    def learners(self) -> list[dict]:
        out = []
        for role in ("worker", "proxy", "dns"):
            for n in self.cfg.nodes_with(role):
                out.append({"id": self.node_id(n.name, role),
                            "addr": f"{n.internal_ip}:{RAFT_PORT[role]}"})
        out.sort(key=lambda e: e["id"])
        return out
