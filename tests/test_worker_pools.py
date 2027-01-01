"""[[worker_pools]]: workers boxd's autoscaler launches on AWS. The table's
checks, the spec a worker boots from (its SSM parameters and the two hashes),
the render (control's enrollment, autoscaler.toml, the worker template), the
enrollment certificate, the worker payload, the in-place upgrade (upgrade.sh
run for real in a sandbox, and apply's loop over the workers), the finish
steps and the boot scripts. Run: python3 -m unittest discover -s tests"""
import _isolation  # noqa: F401  (first: the tests never read the real customer defaults)
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from unittest import mock

from boxd_installer import apply, aws_pool, ami, config, render, tf, worker_pools
from boxd_installer.clouds import aws
from boxd_installer.state import ENROLL_NAME, State
from boxd_installer.util import InstallError

from test_machine_sizes import aws_doc, validate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.path.join(ROOT, "images", "aws-worker")
POOL_NET = "10.120.0.0/16"
CTL, W0 = "boxd-aws-demo-control-0", "boxd-aws-demo-worker-0"


def pool_doc(pool: dict | None = None, *, static_worker: bool = False, **net) -> dict:
    """The AWS example as a pool cluster: routed, bucket storage with
    hibernation blobs, a license key, one m8i pool, no static worker."""
    doc = aws_doc()
    doc["network"] = {"vni_range_start": 100, "vni_range_end": 10000, "mode": "routed",
                      "pool": POOL_NET, **net}
    doc["storage_engine"] = {"default_vm_storage": "bucket", "hibernation_blobs": "auto"}
    doc["license"] = {"key_file": "license.key"}
    if not static_worker:
        doc["nodes"] = [n for n in doc["nodes"] if "worker" not in n["roles"]]
    doc["worker_pools"] = [{"name": "general", "machine_type": "m8i.8xlarge",
                            "data_disk_gb": 500, "min_nodes": 1, "max_nodes": 3,
                            **(pool or {})}]
    return doc


def errors(doc) -> str:
    return validate(doc)


class Validation(unittest.TestCase):
    def test_the_pool_cluster_is_valid(self):
        self.assertEqual(errors(pool_doc()), "")

    def test_with_a_static_worker_too(self):
        self.assertEqual(errors(pool_doc(static_worker=True)), "")

    def test_aws_and_gcp_instances_only(self):
        want = ("[[worker_pools]] is only supported on [aws] and [gcp] (instances, not [gke] or "
                "[metal]), for now")
        for cloud, target in (("metal", None), ("gcp", "gke")):
            errs = []
            worker_pools.validate(pool_doc(), errs, cloud, target)
            self.assertIn(want, errs)

    def test_exactly_one_pool(self):
        doc = pool_doc()
        doc["worker_pools"].append(dict(doc["worker_pools"][0], name="other"))
        self.assertIn("exactly one [[worker_pools]] table, got 2", errors(doc))

    def test_needs_routed(self):
        doc = pool_doc()
        doc["network"] = {"vni_range_start": 100, "vni_range_end": 10000,
                          "bridge_subnet_base": "10.100.0.0"}
        self.assertIn('needs [network] mode = "routed"', errors(doc))

    def test_needs_the_storage_engine_in_the_bucket_with_hibernation_blobs(self):
        doc = pool_doc()
        del doc["storage_engine"]
        self.assertIn("needs [storage_engine]", errors(doc))
        doc = pool_doc()
        doc["storage_engine"]["default_vm_storage"] = "file"
        self.assertIn('default_vm_storage = "bucket"', errors(doc))
        doc = pool_doc()
        del doc["storage_engine"]["hibernation_blobs"]
        self.assertIn('hibernation_blobs = "auto"', errors(doc))

    def test_needs_a_license_key(self):
        doc = pool_doc()
        del doc["license"]
        self.assertIn("needs [license] key_file", errors(doc))

    def test_the_key_needs_unlimited_vcpus_and_bucket_storage(self):
        cfg = config.Config(pool_doc())
        with mock.patch("boxd_installer.license.key_file", return_value="license.key"), \
                mock.patch("boxd_installer.license.key_features", return_value=["bucket-storage"]):
            errs = worker_pools.license_errors(cfg)
        self.assertEqual(len(errs), 1)
        self.assertIn("unlimited-worker-vcpus", errs[0])
        self.assertNotIn("bucket-storage", errs[0].split("includes")[1].split(";")[0])
        with mock.patch("boxd_installer.license.key_file", return_value="license.key"), \
                mock.patch("boxd_installer.license.key_features",
                           return_value=["unlimited-worker-vcpus", "bucket-storage"]):
            self.assertEqual(worker_pools.license_errors(cfg), [])

    def test_intel_8i_types_only(self):
        for t in ("m8i.8xlarge", "c8i.large", "r8i.48xlarge", "m8i.xlarge"):
            self.assertEqual(errors(pool_doc({"machine_type": t,
                                              "min_single_worker_headroom_gib": 2})), "", t)
        for t in ("m7a.8xlarge", "m7i.8xlarge", "m8g.8xlarge", "m8i.metal-48xl",
                  "m8i-flex.8xlarge", "c7i.4xlarge", "nonsense"):
            self.assertIn("is not an m8i, c8i or r8i size", errors(pool_doc({"machine_type": t})),
                          t)
        self.assertIn("AMD (m7a) and Graviton have no nested virtualization",
                      errors(pool_doc({"machine_type": "m7a.8xlarge"})))

    def test_instance_store_types_and_disks(self):
        ok = pool_doc({"machine_type": "m8id.8xlarge", "data_disk": "instance-store"})
        del ok["worker_pools"][0]["data_disk_gb"]
        self.assertEqual(errors(ok), "")
        self.assertIn("needs a type with instance-store NVMe",
                      errors(pool_doc({"data_disk": "instance-store", "machine_type": "m8i.8xlarge"})))
        self.assertIn("has instance-store NVMe", errors(pool_doc({"machine_type": "m8id.8xlarge"})))
        self.assertIn("either data_disk_gb (EBS) or data_disk",
                      errors(pool_doc({"machine_type": "m8id.8xlarge", "data_disk": "instance-store"})))
        no_disk = pool_doc()
        del no_disk["worker_pools"][0]["data_disk_gb"]
        self.assertIn("data_disk_gb must be a whole number of GB", errors(no_disk))

    def test_min_and_max(self):
        self.assertIn("min_nodes must be a whole number from 1 to 112",
                      errors(pool_doc({"min_nodes": 0})))
        self.assertIn("max_nodes must be a whole number from 1 to 112",
                      errors(pool_doc({"max_nodes": 113})))
        self.assertIn("min_nodes 3 is more than max_nodes 2",
                      errors(pool_doc({"min_nodes": 3, "max_nodes": 2})))
        defaults = pool_doc()
        del defaults["worker_pools"][0]["min_nodes"], defaults["worker_pools"][0]["max_nodes"]
        self.assertEqual(errors(defaults), "")
        p = worker_pools.pool(config.Config(defaults))
        self.assertEqual((p["min_nodes"], p["max_nodes"]), (1, 10))

    def test_swap_gb(self):
        self.assertEqual(errors(pool_doc({"swap_gb": [64, 256]})), "")
        for bad in ([], 64, [0], ["64"], [64.5]):
            self.assertIn("swap_gb must be a non-empty list", errors(pool_doc({"swap_gb": bad})),
                          bad)
        cfg = config.Config(pool_doc())
        self.assertEqual(worker_pools.pool(cfg)["swap_gb"], [64])
        doc = pool_doc()
        doc["worker"]["swap_gb"] = [32, 32]
        self.assertEqual(worker_pools.pool(config.Config(doc))["swap_gb"], [32, 32])

    def test_name(self):
        for bad in ("", "General", "1pool", "a_b", "x" * 32):
            self.assertIn(".name must be lowercase", errors(pool_doc({"name": bad})), bad)

    def test_unknown_key_and_knob_types(self):
        self.assertIn("headroom_gib: unknown key", errors(pool_doc({"headroom_gib": 3})))
        self.assertIn("retire_stopped_instances must be true or false",
                      errors(pool_doc({"retire_stopped_instances": 1})))
        self.assertIn("scale_up_cooldown_secs must be a whole number",
                      errors(pool_doc({"scale_up_cooldown_secs": -1})))
        self.assertIn("headroom_ram_gib must be a number",
                      errors(pool_doc({"headroom_ram_gib": float("inf")})))
        self.assertIn("headroom_margin_pct must be from 0 to 90",
                      errors(pool_doc({"headroom_margin_pct": 95})))
        self.assertIn("snapshot_guard_pct must be from 1 to 100",
                      errors(pool_doc({"snapshot_guard_pct": 0})))
        self.assertIn("enroll_timeout_secs must be more than 0",
                      errors(pool_doc({"enroll_timeout_secs": 0})))

    def test_single_worker_headroom_fits_one_worker(self):
        # c8i.large: 2 vCPU, 4 GiB.
        self.assertIn("more than one c8i.large can ever have free",
                      errors(pool_doc({"machine_type": "c8i.large"})))
        self.assertEqual(errors(pool_doc({"machine_type": "c8i.large",
                                          "min_single_worker_headroom_gib": 2})), "")

    def test_no_windows_and_no_hand_written_enrollment(self):
        doc = pool_doc()
        doc["windows"] = {"image": "registry.example.com/w:1"}
        self.assertIn("[windows] don't go together", errors(doc))
        doc = pool_doc()
        doc["control"]["enrollment"] = {"listen_port": 7010}
        self.assertIn("[control].enrollment is set by the installer", errors(doc))

    def test_ami_format(self):
        self.assertEqual(errors(pool_doc({"ami": "ami-0123456789abcdef0"})), "")
        self.assertIn(".ami must be an image id", errors(pool_doc({"ami": "ubuntu"})))

    def test_private_services_must_not_overlap_worker_subnets(self):
        doc = pool_doc()
        doc["worker"]["private_services"] = [{"name": "db", "port": 5432,
                                              "target": "10.70.1.50"}]
        self.assertIn("overlaps the worker subnet 10.70.1.0/24", errors(doc))

    def test_worker_subnets(self):
        doc = pool_doc()
        doc["aws"]["worker_subnets"] = [{"availability_zone": "us-east-1b", "cidr": "10.70.16.0/20"},
                                        {"availability_zone": "us-east-1c", "cidr": "10.70.32.0/20"}]
        self.assertEqual(errors(doc), "")
        for bad, why in (({"availability_zone": "us-east-1a", "cidr": "10.70.16.0/20"},
                          "already has a subnet"),
                         ({"availability_zone": "eu-west-1a", "cidr": "10.70.16.0/20"},
                          "must be a zone of us-east-1"),
                         ({"availability_zone": "us-east-1b", "cidr": "10.80.0.0/20"},
                          "outside vpc_cidr"),
                         ({"availability_zone": "us-east-1b", "cidr": "10.70.1.0/25"},
                          "overlaps another subnet"),
                         ({"availability_zone": "us-east-1b", "cidr": "10.70.16.0/29"},
                          "too small"),
                         ({"availability_zone": "us-east-1b", "cidr": "10.70.16.0/20", "x": 1},
                          "unknown key"),
                         ({"availability_zone": "us-east-1b", "cidr": "10.70.16.0/20",
                           "launch": "no"}, ".launch must be true or false")):
            d = pool_doc()
            d["aws"]["worker_subnets"] = [bad]
            self.assertIn(why, errors(d), bad)
        plain = aws_doc()
        plain["aws"]["worker_subnets"] = [{"availability_zone": "us-east-1b",
                                           "cidr": "10.70.16.0/20"}]
        self.assertIn("worker_subnets is for [[worker_pools]]", errors(plain))
        tiny = pool_doc()
        tiny["aws"]["worker_subnets"] = [{"availability_zone": "us-east-1b", "cidr": "10.70.16.0/28"}]
        self.assertEqual(errors(tiny), "")


# ---- the spec, its hashes, SSM ---------------------------------------------------------

class Hashes(unittest.TestCase):
    def setUp(self):
        self.p = worker_pools.pool(config.Config(pool_doc()))

    def test_a_new_base_image_changes_the_bootstrap_hash_not_the_infra_hash(self):
        values = {"controls": "10.70.0.10:7010"}
        self.assertNotEqual(worker_pools.bootstrap_hash(values, self.p, "ami-1"),
                            worker_pools.bootstrap_hash(values, self.p, "ami-2"))
        # infra_spec_hash takes no image at all: a newer Canonical base AMI (or a new
        # release) never makes a worker outdated.
        self.assertEqual(worker_pools.infra_spec_hash(self.p, "6.17.0-boxd"),
                         worker_pools.infra_spec_hash(dict(self.p, ami="ami-2"), "6.17.0-boxd"))

    def test_any_spec_value_changes_the_bootstrap_hash(self):
        a = worker_pools.bootstrap_hash({"join-token": "a"}, self.p, "ami-1")
        b = worker_pools.bootstrap_hash({"join-token": "b"}, self.p, "ami-1")
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{16}$")

    def test_what_changes_the_infra_hash(self):
        base = worker_pools.infra_spec_hash(self.p, "6.17.0-boxd")
        for changed, kernel in ((dict(self.p, os_image_generation=2), "6.17.0-boxd"),
                                (dict(self.p, machine_type="m8i.16xlarge"), "6.17.0-boxd"),
                                (dict(self.p, data_disk="instance-store"), "6.17.0-boxd"),
                                (dict(self.p, swap_gb=[64, 64]), "6.17.0-boxd"),
                                (self.p, "6.18.0-boxd")):
            self.assertNotEqual(worker_pools.infra_spec_hash(changed, kernel), base)
        # Not the autoscaler's knobs, not min/max.
        self.assertEqual(worker_pools.infra_spec_hash(dict(self.p, max_nodes=9,
                                                           headroom_ram_gib=1.0),
                                                      "6.17.0-boxd"), base)

    def test_the_image_spec(self):
        a = worker_pools.image_spec("a" * 40, "6.17.0-boxd", self.p, "inputs1")
        self.assertNotEqual(a, worker_pools.image_spec("b" * 40, "6.17.0-boxd", self.p, "inputs1"))
        self.assertNotEqual(a, worker_pools.image_spec("a" * 40, "6.17.0-boxd", self.p, "inputs2"))
        self.assertEqual(a, worker_pools.image_spec("a" * 40, "6.17.0-boxd",
                                                    dict(self.p, machine_type="r8i.4xlarge"),
                                                    "inputs1"))

    def test_build_inputs_hash_covers_the_image_files(self):
        d = tempfile.mkdtemp(prefix="pool-inputs-")
        self.addCleanup(shutil.rmtree, d)
        for top in ami.BUILD_INPUTS:
            src = os.path.join(ROOT, top)
            dst = os.path.join(d, top)
            if os.path.isdir(src):
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy(src, dst)
        h = ami.build_inputs_hash(d)
        self.assertEqual(h, ami.build_inputs_hash(ROOT))
        with open(os.path.join(d, "images", "aws-worker", "upgrade.sh"), "a") as fh:
            fh.write("\n")
        self.assertNotEqual(ami.build_inputs_hash(d), h)


class Ssm(unittest.TestCase):
    def test_small_values_stay_whole_and_big_ones_split_under_4kb(self):
        big = "é" * 3000 + "x" * 5000   # 11000 bytes
        params = worker_pools.ssm_parameters({"a": "short", "big": big})
        self.assertEqual(params["a"], "short")
        self.assertNotIn("big", params)
        parts = [k for k in params if k.startswith("big.")]
        self.assertEqual(parts, ["big.0", "big.1", "big.2"])
        for k in parts:
            self.assertLessEqual(len(params[k].encode()), 4096)
        self.assertEqual(worker_pools.join_parameters(params), {"a": "short", "big": big})

    def test_the_bootstrap_joins_them_like_this(self):
        """The boot script's join_chunks, run on files named as SSM gives them."""
        big = "line\n" * 2000
        params = worker_pools.ssm_parameters({"worker.template.toml": big, "ksm": "false"})
        d = tempfile.mkdtemp(prefix="pool-join-")
        self.addCleanup(shutil.rmtree, d)
        for name, value in params.items():
            with open(os.path.join(d, name), "w") as fh:
                fh.write(value)
        script = open(os.path.join(IMAGE, "boxd-worker-bootstrap")).read()
        fn = script[script.index("join_chunks() {"):script.index("\n}\n", script.index(
            "join_chunks() {")) + 3]
        subprocess.run(["bash", "-c", fn + f'join_chunks "{d}"'], check=True)
        self.assertEqual(sorted(os.listdir(d)), ["ksm", "worker.template.toml"])
        with open(os.path.join(d, "worker.template.toml")) as fh:
            self.assertEqual(fh.read(), big)

    def test_an_empty_value_is_refused_before_anything_is_written(self):
        with self.assertRaisesRegex(InstallError, r"empty values \(a, c\)"):
            worker_pools.ssm_parameters({"a": "", "b": "x", "c": ""})

    def test_prefix(self):
        self.assertEqual(worker_pools.ssm_prefix("c", "abc"), "/boxd/c/worker/specs/abc/")


# ---- state: the enrollment PKI ---------------------------------------------------------

class EnrollPki(unittest.TestCase):
    def setUp(self):
        if not shutil.which("openssl"):
            self.skipTest("needs openssl")
        self.d = tempfile.mkdtemp(prefix="pool-pki-")
        self.addCleanup(shutil.rmtree, self.d)
        self.state = State(self.d)

    def test_made_once_named_enroll_boxd_and_chained(self):
        self.assertEqual(len(self.state.ensure_enroll_pki()), 2)
        self.assertEqual(self.state.ensure_enroll_pki(), [])
        ca, cert, key = self.state.enroll_pki()
        k = self.state.keys_dir
        out = subprocess.run(["openssl", "verify", "-CAfile", os.path.join(k, "enroll-ca.pem"),
                              os.path.join(k, "enroll.pem")], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        san = subprocess.run(["openssl", "x509", "-noout", "-ext", "subjectAltName"],
                             input=cert, capture_output=True, text=True).stdout
        self.assertIn(f"DNS:{ENROLL_NAME}", san)
        self.assertTrue(key.startswith("-----BEGIN PRIVATE KEY-----"))
        for f in ("enroll-ca.pem", "enroll-ca.key", "enroll.pem", "enroll.key"):
            self.assertEqual(os.stat(os.path.join(k, f)).st_mode & 0o777, 0o600, f)

    def test_the_certificate_is_renewed_before_it_expires(self):
        import time
        self.state.ensure_enroll_pki()
        ca, cert, _ = self.state.enroll_pki()
        changed = self.state.ensure_enroll_pki(now=time.time() + 340 * 86400)
        self.assertEqual(len(changed), 1)
        ca2, cert2, _ = self.state.enroll_pki()
        self.assertEqual(ca, ca2)
        self.assertNotEqual(cert, cert2)

    def test_the_join_token_is_kept(self):
        self.assertIsNone(self.state.worker_join_token(create=False))
        t = self.state.worker_join_token()
        self.assertGreaterEqual(len(t), 40)
        self.assertEqual(self.state.worker_join_token(create=False), t)


# ---- render ----------------------------------------------------------------------------

class Alloc:
    def __init__(self, worker_id=2):
        self.ids = {(CTL, "control"): 1, (CTL, "proxy"): 3, (W0, "worker"): worker_id}
    vnis: dict = {}
    service_addresses: dict = {}
    bridge_indexes: dict = {}
    def node_id(self, name, role): return self.ids.get((name, role), 9)
    def peers(self): return [{"id": 1, "addr": "10.70.0.10:7000"}]
    def learners(self): return []


STORAGE_TF = {"storage_bucket": {"bucket": "demo-storage-1-r", "region": "us-east-1",
                                 "access_key": "AKIAEXAMPLE", "secret_key": "secret"}}
TF_OUT = {
    "worker_pools": {"general": {"launch_template_id": "lt-0123456789abcdef0",
                                 "launch_template_version": 4, "image": "ami-0aaaaaaaaaaaaaaaa"}},
    "worker_subnet_ids": ["subnet-a", "subnet-b"],
}


class RenderBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pool-render-")
        self.addCleanup(shutil.rmtree, self.d)
        self.state = State(self.d)
        # Never ask a CA for EAB keys from a test.
        self.state.acme_eab = lambda ca, project=None, email=None: {"kid": "k", "hmac": "h"}
        if shutil.which("openssl"):
            self.state.ensure_enroll_pki()
            from boxd_installer.state import generate_egress_ca
            self.state.store_egress_ca(*generate_egress_ca())

    def renderer(self, doc=None, alloc=None, tf_out=None):
        cfg = config.Config(doc or pool_doc())
        out = {"nodes": {n.name: {"external_ip": "203.0.113.1", "instance_id": "i-0"}
                         for n in cfg.nodes}, **STORAGE_TF,
               **(TF_OUT if tf_out is None else tf_out)}
        return render.Renderer(cfg, alloc or Alloc(), out, self.state)


class Render(RenderBase):
    def test_control_gets_the_enrollment_listener(self):
        files = self.renderer().deploy_configs()
        doc = tomllib.loads(files[f"deploy-config/{CTL}/control.toml"])
        e = doc["control"]["enrollment"]
        self.assertEqual(e["listen_port"], 7010)
        self.assertEqual(e["routed_pool"], POOL_NET)
        self.assertEqual((e["dynamic_host_ip_start"], e["dynamic_host_ip_end"]), (128, 239))
        self.assertEqual(e["tls_cert_path"], "/etc/boxd/tls/enroll.pem")
        self.assertEqual(e["join_token"], self.state.worker_join_token(create=False))

    def test_no_enrollment_without_a_pool(self):
        doc = pool_doc(static_worker=True)
        del doc["worker_pools"]
        files = self.renderer(doc).deploy_configs()
        self.assertNotIn("enrollment", tomllib.loads(files[f"deploy-config/{CTL}/control.toml"])
                         ["control"])
        self.assertNotIn(f"deploy-config/{CTL}/autoscaler.toml", files)
        gv = self.renderer(doc).group_vars()
        self.assertIn("boxd_autoscaler: false", gv)
        self.assertIn("boxd_enrollment: false", gv)

    def test_autoscaler_toml(self):
        files = self.renderer().deploy_configs()
        a = tomllib.loads(files[f"deploy-config/{CTL}/autoscaler.toml"])
        self.assertEqual(a["metrics_listen"], "127.0.0.1:9108")
        self.assertEqual(a["control_socket"], "/run/boxd/control.sock")
        self.assertFalse(a["dry_run"])
        (p,) = a["pools"]
        self.assertEqual((p["name"], p["provider"], p["min_nodes"], p["max_nodes"]),
                         ("general", "aws", 1, 3))
        self.assertEqual(p["aws"], {"region": "us-east-1", "launch_template_id": "lt-0123456789abcdef0",
                                    "subnet_ids": ["subnet-a", "subnet-b"],
                                    "cluster_tag": "boxd-aws-demo"})
        self.assertNotIn("max_scale_up_step", p)
        self.assertEqual(set(p) - {"name", "provider", "min_nodes", "max_nodes", "aws"},
                         set(worker_pools.AUTOSCALER_KNOBS))
        gv = self.renderer().group_vars()
        self.assertIn("boxd_autoscaler: true", gv)
        self.assertIn("boxd_enrollment: true", gv)

    def test_no_autoscaler_toml_before_the_launch_template(self):
        files = self.renderer(tf_out={}).deploy_configs()
        self.assertNotIn(f"deploy-config/{CTL}/autoscaler.toml", files)
        self.assertIn("boxd_autoscaler: false", self.renderer(tf_out={}).group_vars())

    def test_the_worker_template(self):
        doc = tomllib.loads(self.renderer().dynamic_worker_toml())
        for k in ("node_id", "cluster", "egress_ca_cert", "egress_ca_key"):
            self.assertNotIn(k, doc)
        self.assertNotIn("routed", doc["network"])
        self.assertNotIn("mode", doc["network"])
        self.assertEqual(doc["worker"]["templates"], "fetch")
        self.assertEqual(doc["vrack"]["interface"], render.IFACE_PLACEHOLDER)
        self.assertEqual(doc["paths"]["data_dir"], "/mnt/boxd-data")
        self.assertIn("storage_engine", doc)
        self.assertNotIn("swap_gb", doc["worker"])
        self.assertNotIn("ksm", doc["worker"])

    def test_static_workers_stay_below_the_dynamic_range(self):
        doc = pool_doc(static_worker=True)
        self.renderer(doc, Alloc(worker_id=117)).deploy_configs()   # .127
        with self.assertRaisesRegex(InstallError, r"in x\.y\.0\.128-239"):
            self.renderer(doc, Alloc(worker_id=118)).deploy_configs()   # .128

    def test_the_proxies_stay_above_it(self):
        def with_proxies(n):
            doc = pool_doc()
            for i in range(n - 1):   # and the control's
                doc["nodes"].append({"name": f"boxd-aws-demo-proxy-{i}", "roles": ["proxy"],
                                     "internal_ip": f"10.70.0.{20 + i}"})
            return doc
        self.renderer(with_proxies(15)).deploy_configs()     # .240-.254
        with self.assertRaisesRegex(InstallError, "at most 15 proxies"):
            self.renderer(with_proxies(16)).deploy_configs()

    def test_spec_values(self):
        if self.state.egress_ca() is None:
            self.skipTest("needs openssl")
        r = self.renderer()
        p = worker_pools.pool(r.cfg)
        v = worker_pools.spec_values(r, p)
        self.assertEqual(v["controls"], "10.70.0.10:7010")
        self.assertEqual(v["routed-pool"], POOL_NET)
        self.assertEqual(v["data-disk"], "ebs")
        self.assertEqual(v["swap-gb"], "64")
        self.assertEqual(v["routed-fw-args"],
                         "--routed --subnet 10.120.0.0/16 --gateway 10.120.0.1 --proxy 10.120.0.254")
        self.assertTrue(v["enroll-ca.pem"].startswith("-----BEGIN CERTIFICATE-----"))
        self.assertIn("bucket.toml", v)
        for need in ("join-token", "egress-ca.pem", "egress-ca.key", "ksm", "worker.env"):
            self.assertIn(need, v)
        # SSM refuses an empty value: none, also without [worker] dns_upstream.
        self.assertIsNone(r.dns_upstream())
        self.assertEqual(v["worker.env"], "# no environment for boxd-worker\n")
        self.assertEqual([k for k, val in v.items() if not val], [])
        worker_pools.ssm_parameters(v)

    def test_set_spec_args(self):
        p = worker_pools.pool(config.Config(pool_doc()))
        args = worker_pools.set_spec_args(p, "b" * 16, "i" * 16, 4)
        self.assertTrue(args.startswith("general --min-nodes 1 --max-nodes 3 "
                                        "--prefetch-timeout-secs 180 "
                                        "--drain-settle-timeout-secs 3600 --drain-backoff-secs 1800 "
                                        "--drain-max-failures 3 --extra-json "))
        extra = json.loads(args.split("--extra-json ")[1].strip("'"))
        self.assertEqual(extra, {"bootstrap_hash": "b" * 16, "infra_spec_hash": "i" * 16,
                                 "launch_template_version": "4"})


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class AutoscalerAcceptsTheFile(RenderBase):
    """The autoscaler's own parser (deny_unknown_fields) on the rendered file, when
    BOXD_AUTOSCALER_BIN names a build of it; skipped otherwise. The provider is
    switched to boxd's in-memory mock and the control socket to a missing path: the
    run reads the file, says it started, and is stopped; nothing reaches a cloud."""
    def test_parses(self):
        binary = os.environ.get("BOXD_AUTOSCALER_BIN", "")
        if not os.access(binary, os.X_OK):
            self.skipTest("set BOXD_AUTOSCALER_BIN to a boxd-autoscaler build")
        body = self.renderer().deploy_configs()[f"deploy-config/{CTL}/autoscaler.toml"]
        sock = os.path.join(self.d, "none.sock")
        body = (body.replace('provider = "aws"', 'provider = "mock"')
                .replace('"/run/boxd/control.sock"', f'"{sock}"')
                .replace('"127.0.0.1:9108"', '"127.0.0.1:0"'))
        path = os.path.join(self.d, "autoscaler.toml")
        with open(path, "w") as fh:
            fh.write(body)
        proc = subprocess.Popen([binary, "--config", path, "--dry-run"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        lines = []
        try:
            for line in proc.stdout:
                lines.append(line)
                if "boxd-autoscaler: started" in line or "Error" in line:
                    break
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        text = "".join(lines)
        self.assertIn("boxd-autoscaler: started", text)
        self.assertIn('pool=general', text)


class GuestFwArgs(unittest.TestCase):
    """worker_pools.routed_fw_args is the worker role's Jinja, in Python."""
    def test_same_as_the_role(self):
        try:
            import jinja2
            import yaml
        except ImportError:
            self.skipTest("needs jinja2 and PyYAML")
        with open(os.path.join(ROOT, "ansible", "roles", "boxd-worker", "tasks", "main.yml")) as fh:
            tasks = yaml.safe_load(fh)
        task = next(t for t in tasks if t.get("name") == "Compute guest firewall arguments")
        tpl = task["set_fact"]["boxd_guest_fw_args"]
        env = jinja2.Environment(trim_blocks=True)
        env.filters["regex_replace"] = lambda s, pat, rep: re.sub(pat, rep, s)
        env.tests["equalto"] = lambda a, b: a == b
        for services in ([], [{"name": "db", "port": 5432, "target": "192.168.1.5"},
                              {"name": "s3", "port": 443, "target_subnets": ["172.16.0.0/16"]}]):
            doc = pool_doc()
            doc["nodes"].append({"name": "boxd-aws-demo-proxy-1", "roles": ["proxy"],
                                 "internal_ip": "10.70.0.11"})
            if services:
                doc["worker"]["private_services"] = services
            cfg = config.Config(doc)
            from boxd_installer import private_services
            jinja = env.from_string(tpl).render(
                boxd_network_mode="routed", bridge_subnet=cfg.pool, bridge_gateway="10.120.0.1",
                boxd_workers=[], inventory_hostname="x",
                groups={"proxy": [n.name for n in cfg.nodes_with("proxy")]},
                boxd_private_service_bounds=private_services.firewall_bounds(services))
            self.assertEqual(" ".join(jinja.split()), worker_pools.routed_fw_args(cfg))


# ---- terraform tfvars ------------------------------------------------------------------

class TfVars(unittest.TestCase):
    def test_pool_tfvars(self):
        cfg = config.Config(pool_doc())
        state = mock.Mock()
        state.worker_pools.return_value = {"general": {"ami": "ami-0bbbbbbbbbbbbbbbb"}}
        (p,) = tf.pool_tfvars(cfg, state)
        self.assertEqual(p, {"name": "general", "machine_type": "m8i.8xlarge",
                             "ami": "ami-0bbbbbbbbbbbbbbbb", "instance_store": False,
                             "data_disk_gb": 500, "boot_disk_gb": 200})
        cfg = config.Config(pool_doc({"ami": "ami-0cccccccccccccccc"}))
        self.assertEqual(tf.pool_tfvars(cfg, state)[0]["ami"], "ami-0cccccccccccccccc")
        state.worker_pools.return_value = {}
        self.assertEqual(tf.pool_tfvars(config.Config(pool_doc()), state)[0]["ami"], "")


# ---- the worker payload and the in-place upgrade ----------------------------------------

def fake_assets(d: str) -> str:
    root = os.path.join(d, "assets")
    os.makedirs(os.path.join(root, "bin"))
    os.makedirs(os.path.join(root, "automations"))
    for name in ("boxd-worker", "boxd-vmm", "boxd-vmm-pool", "boxd-vmexec", "boxd-relay",
                 "vmlinux", "initrd.img", "boxd-takeoff", "boxd-sdk", "boxd-automations",
                 "boxd-run"):
        with open(os.path.join(root, "bin", name), "w") as fh:
            fh.write(f"{name} v2\n")
    with tarfile.open(os.path.join(root, "automations", "automations-registry.tar.gz"),
                      "w:gz"):
        pass
    return root


class Payload(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pool-payload-")
        self.addCleanup(shutil.rmtree, self.d)
        self.assets = fake_assets(self.d)

    def test_reproducible(self):
        a, sums = aws_pool.build_payload(self.assets, os.path.join(self.d, "a.tgz"))
        b, _ = aws_pool.build_payload(self.assets, os.path.join(self.d, "b.tgz"))
        self.assertEqual(a, b)
        self.assertIn("bin/boxd-worker", sums)
        self.assertIn("seed/sdk/boxd", sums)
        self.assertIn("sbin/boxd-guest-fw", sums)
        self.assertNotIn("seed/sdk/boxd-agentd", sums)  # not in this release
        with tarfile.open(os.path.join(self.d, "a.tgz")) as t:
            names = t.getnames()
            self.assertEqual(names[0], "SHA256SUMS")
            self.assertIn("upgrade.sh", names)
            self.assertTrue(all(m.mtime == 0 and m.uid == 0 for m in t.getmembers()))

    def test_a_release_without_a_worker_is_refused(self):
        os.remove(os.path.join(self.assets, "bin", "boxd-worker"))
        with self.assertRaisesRegex(InstallError, "no boxd-worker"):
            aws_pool.payload_files(self.assets)

    def test_the_upgrade_command(self):
        lines = aws_pool.upgrade_command("my-bucket", {"key": "c/releases/x/p.tgz",
                                                       "sha256": "ab" * 32})
        script = "\n".join(lines)
        self.assertIn("/usr/local/sbin/boxd-aws s3-get my-bucket c/releases/x/p.tgz", script)
        self.assertIn("sha256sum -c", script)
        self.assertTrue(lines[-1].endswith('upgrade.sh"'))


@unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum") and shutil.which("cmp"),
                     "needs bash and GNU coreutils")
class UpgradeScript(unittest.TestCase):
    """upgrade.sh run for real on a fake host: the files go in, the worker restarts, and when it
    isn't healthy the old files come back and the script fails."""
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pool-upgrade-")
        self.addCleanup(shutil.rmtree, self.d)
        assets = fake_assets(self.d)
        tgz = os.path.join(self.d, "p.tgz")
        self.sha, self.sums = aws_pool.build_payload(assets, tgz)
        self.payload = os.path.join(self.d, "payload")
        os.makedirs(self.payload)
        with tarfile.open(tgz) as t:
            t.extractall(self.payload, filter="data")
        # The payload's seed script wants the data disk; a stub in its place (and its sum).
        seed = os.path.join(self.payload, "sbin", "boxd-worker-seed")
        with open(seed, "w") as fh:
            fh.write('#!/bin/sh\necho seed >> "$CALLS"\n')
        sums_path = os.path.join(self.payload, "SHA256SUMS")
        with open(seed, "rb") as fh:
            new = hashlib.sha256(fh.read()).hexdigest()
        with open(sums_path) as fh:
            lines = [f"{new}  sbin/boxd-worker-seed" if ln.endswith("  sbin/boxd-worker-seed")
                     else ln for ln in fh.read().splitlines()]
        with open(sums_path, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        self.host = {k: os.path.join(self.d, "host", k) for k in ("bin", "sbin", "seed", "boot",
                                                                  "backup")}
        for k in ("bin", "sbin", "seed", "boot"):
            os.makedirs(self.host[k])
        for name in ("boxd-worker", "boxd-vmm", "boxd-vmm-pool"):
            with open(os.path.join(self.host["bin"], name), "w") as fh:
                fh.write(f"{name} v1\n")
        seed_script = os.path.join(self.host["sbin"], "boxd-worker-seed")
        with open(seed_script, "w") as fh:
            fh.write("#!/bin/sh\necho seed >> \"$CALLS\"\n")
        os.chmod(seed_script, 0o755)
        open(os.path.join(self.host["boot"], "enrolled"), "w").close()
        self.calls = os.path.join(self.d, "calls")
        stubs = os.path.join(self.d, "stubs")
        os.makedirs(stubs)
        for name, body in {
            "systemctl": 'echo "systemctl $*" >> "$CALLS"; '
                         'case "$1" in is-active) [ "$HEALTHY" = 1 ];; *) exit 0;; esac',
            "curl": '[ "$HEALTHY" = 1 ]',
            "setcap": 'echo "setcap $*" >> "$CALLS"',
            "pkill": 'echo "pkill $*" >> "$CALLS"; exit 1',
            "journalctl": "exit 0",
            # No root here: install without the owner.
            "install": 'a=(); while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2;; '
                       '*) a+=("$1"); shift;; esac; done; exec /usr/bin/install "${a[@]}"',
        }.items():
            path = os.path.join(stubs, name)
            with open(path, "w") as fh:
                fh.write("#!/bin/bash\n" + body + "\n")
            os.chmod(path, 0o755)
        self.env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "CALLS": self.calls,
                    "BOXD_BIN_DIR": self.host["bin"], "BOXD_SBIN_DIR": self.host["sbin"],
                    "BOXD_SEED_DIR": self.host["seed"], "BOXD_BOOT_STATE_DIR": self.host["boot"],
                    "BOXD_UPGRADE_BACKUP_DIR": self.host["backup"], "HEALTH_SECS": "2"}

    def run_upgrade(self, healthy: bool):
        env = dict(self.env, HEALTHY="1" if healthy else "0")
        return subprocess.run([os.path.join(self.payload, "upgrade.sh")], env=env,
                              capture_output=True, text=True, timeout=60)

    def read(self, *parts):
        with open(os.path.join(*parts)) as fh:
            return fh.read()

    def test_upgrades_and_reports_the_binaries(self):
        out = self.run_upgrade(healthy=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.read(self.host["bin"], "boxd-worker"), "boxd-worker v2\n")
        self.assertEqual(self.read(self.host["seed"], "sdk", "boxd"), "boxd-sdk v2\n")
        self.assertEqual(self.read(self.host["bin"], "boxd-guest-fw"),
                         self.read(ROOT, "ansible", "roles", "boxd-worker", "files",
                                   "boxd-guest-fw.sh"))
        got = aws_pool.parse_installed(out.stdout)
        want = {k.split("/", 1)[1]: v for k, v in self.sums.items() if k.startswith("bin/")}
        self.assertEqual(got, want)
        calls = self.read(self.calls)
        self.assertIn("systemctl restart boxd-worker", calls)
        self.assertIn("systemctl restart boxd-guest-fw", calls)
        self.assertIn("seed", calls)
        self.assertLess(calls.index("pkill"), calls.index("systemctl restart boxd-worker"))
        again = self.run_upgrade(healthy=True)
        self.assertIn("already on this release", again.stdout)

    def test_an_unhealthy_worker_gets_its_old_files_back(self):
        out = self.run_upgrade(healthy=False)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("restoring the previous files", out.stdout)
        self.assertEqual(self.read(self.host["bin"], "boxd-worker"), "boxd-worker v1\n")
        self.assertEqual(self.read(self.host["bin"], "boxd-vmm"), "boxd-vmm v1\n")
        self.assertEqual(self.read(self.calls).count("systemctl restart boxd-worker"), 2)

    def test_a_worker_whose_first_boot_failed_is_skipped(self):
        os.remove(os.path.join(self.host["boot"], "enrolled"))
        stub = os.path.join(self.d, "stubs", "systemctl")
        with open(stub, "w") as fh:
            fh.write('#!/bin/bash\n[ "$1" = show ] && echo failed\nexit 0\n')
        out = self.run_upgrade(healthy=True)
        self.assertEqual(out.returncode, 0)
        self.assertIn("skipped: its first boot failed", out.stdout)
        self.assertEqual(self.read(self.host["bin"], "boxd-worker"), "boxd-worker v1\n")

    def test_a_tampered_payload_is_refused(self):
        with open(os.path.join(self.payload, "bin", "boxd-worker"), "a") as fh:
            fh.write("x")
        out = self.run_upgrade(healthy=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("does not match its SHA256SUMS", out.stdout + out.stderr)


class UpgradeReport(unittest.TestCase):
    """What apply prints of a worker's upgrade: the rollback must stay visible
    past a minute of failed health probes."""
    FAILED = "\n".join(
        ["boxd-upgrade: installed boxd-worker " + "a" * 64]
        + ["curl: (7) Failed to connect to 127.0.0.1 port 9104 after 0 ms: Couldn't connect"] * 60
        + ["boxd-upgrade: boxd-worker is not healthy 60s after the restart"]
        + [f"Dec 21 18:03:{k:02d} host boxd-worker[1]: line {k}" for k in range(40)]
        + ["boxd-upgrade: restoring the previous files"])

    def test_a_failure_keeps_every_upgrade_line_and_the_journal_tail_without_curl(self):
        got = aws_pool.upgrade_report(self.FAILED, failed=True)
        self.assertEqual([ln for ln in got if ln.startswith("boxd-upgrade:")],
                         ["boxd-upgrade: installed boxd-worker " + "a" * 64,
                          "boxd-upgrade: boxd-worker is not healthy 60s after the restart",
                          "boxd-upgrade: restoring the previous files"])
        self.assertFalse([ln for ln in got if ln.startswith("curl:")])
        journal = [ln for ln in got if "boxd-worker[1]" in ln]
        self.assertEqual((len(journal), journal[0][-7:], journal[-1][-7:]), (30, "line 10", "line 39"))
        self.assertEqual(got[-1], "boxd-upgrade: restoring the previous files")

    def test_a_success_shows_only_the_upgrade_lines(self):
        out = "noise\nboxd-upgrade: installed boxd-worker x\nboxd-upgrade: upgraded 1 file(s)\n"
        self.assertEqual(aws_pool.upgrade_report(out, failed=False),
                         ["boxd-upgrade: installed boxd-worker x",
                          "boxd-upgrade: upgraded 1 file(s)"])


class UpgradeLoop(unittest.TestCase):
    """apply's side: one worker at a time, stop at the first failure, check what it installed."""
    def setUp(self):
        self.cfg = config.Config(pool_doc())
        self.payload = {"key": "k", "sha256": "0" * 64,
                        "sums": {"bin/boxd-worker": "a" * 64, "bin/boxd-vmm": "b" * 64,
                                 "seed/vmlinux": "c" * 64}}
        self.workers = [{"id": f"i-{n}", "ip": f"10.70.1.{n}", "state": "running"} for n in (1, 2, 3)]
        self.ok = ("Success", f"installed boxd-worker {'a' * 64}\ninstalled boxd-vmm {'b' * 64}\n")

    def run_loop(self, results, pending=()):
        runs = []
        self.aws_calls = []
        def fake_run(cfg, iid, lines):
            runs.append(iid)
            return results[len(runs) - 1]
        def fake_instances(cfg, pool, states):
            return [{"id": i} for i in pending] if states == "pending" else self.workers
        with mock.patch.object(aws_pool, "instances", side_effect=fake_instances), \
                mock.patch.object(aws_pool, "_run_on", side_effect=fake_run), \
                mock.patch.object(aws_pool, "_aws",
                                  side_effect=lambda cfg, *a, **kw: self.aws_calls.append(a)), \
                mock.patch.object(aws_pool, "log"):
            try:
                return aws_pool.upgrade_workers(self.cfg, self.payload, "general"), runs
            except InstallError as e:
                return e, runs

    def test_all_in_order(self):
        done, runs = self.run_loop([self.ok] * 3)
        self.assertEqual(done, ["i-1", "i-2", "i-3"])
        self.assertEqual(runs, ["i-1", "i-2", "i-3"])

    def test_stops_at_the_first_failure(self):
        err, runs = self.run_loop([self.ok, ("Failed", "boxd-upgrade: restoring"), self.ok])
        self.assertIsInstance(err, InstallError)
        self.assertIn("i-2 ended Failed", str(err))
        self.assertIn("autoscaler is paused", str(err))
        self.assertEqual(runs, ["i-1", "i-2"])

    def test_other_binaries_are_an_error(self):
        err, _ = self.run_loop([("Success", f"installed boxd-worker {'f' * 64}\n")])
        self.assertIn("boxd-vmm, boxd-worker", str(err))

    def test_waits_for_a_starting_worker(self):
        self.run_loop([self.ok] * 3, pending=["i-9"])
        self.assertEqual(self.aws_calls, [("ec2", "wait", "instance-running", "--instance-ids",
                                           "i-9")])

    def test_ssm_is_retried_until_the_agent_registers(self):
        answers = iter([mock.Mock(returncode=254, stderr="An error occurred (InvalidInstanceId)"),
                        mock.Mock(returncode=0, stdout='{"Command": {"CommandId": "c1"}}'),
                        mock.Mock(returncode=0, stdout='{"Status": "Success", '
                                                       '"StandardOutputContent": "ok"}')])
        with mock.patch.object(aws_pool, "_aws", side_effect=lambda *a, **kw: next(answers)), \
                mock.patch.object(aws_pool.time, "sleep"):
            self.assertEqual(aws_pool._run_on(self.cfg, "i-1", ["true"]), ("Success", "ok"))
        with mock.patch.object(aws_pool, "_aws",
                               return_value=mock.Mock(returncode=254, stderr="AccessDenied")), \
                mock.patch.object(aws_pool.time, "sleep"):
            with self.assertRaisesRegex(InstallError, "SSM can't run a command on i-1"):
                aws_pool._run_on(self.cfg, "i-1", ["true"])

    def test_a_skipped_worker_is_not_counted(self):
        done, _ = self.run_loop([("Success", "boxd-upgrade: skipped: its first boot failed"),
                                 self.ok, self.ok])
        self.assertEqual(done, ["i-2", "i-3"])


class UpgradeBeforeConverge(unittest.TestCase):
    """apply.upgrade_pool_workers: when it runs, and the pause it owns."""
    def run_it(self, rec=None, running=True, status="Paused:           no\n", paused_before=False):
        d = tempfile.mkdtemp(prefix="pool-upgrade-apply-")
        self.addCleanup(shutil.rmtree, d)
        st = State(d)
        cfg = config.Config(pool_doc())
        if rec is not None:
            st.worker_pools()["general"] = rec
        if paused_before:
            st.data[apply.AUTOSCALER_PAUSED] = True
        ctl = []
        def fake_ctl(cfg, c, **kw):
            ctl.append(c)
            return mock.Mock(stdout=status)
        with mock.patch.object(apply.cluster, "ctl", side_effect=fake_ctl), \
                mock.patch.object(apply, "bundle_changes", return_value=False), \
                mock.patch("boxd_installer.aws_pool.instances",
                           return_value=[{"id": "i-1"}] if running else []), \
                mock.patch("boxd_installer.aws_pool.upload_payload", return_value={"k": 1}) as up, \
                mock.patch("boxd_installer.aws_pool.upgrade_workers") as upgrade:
            apply.upgrade_pool_workers(cfg, mock.Mock(out_dir=d), st, "assets")
        return ctl, up, upgrade, State(d)

    def test_a_new_release_pauses_and_upgrades(self):
        ctl, up, upgrade, st = self.run_it(rec={"release": "older"})
        self.assertEqual(ctl, ["autoscaler status", "autoscaler pause"])
        upgrade.assert_called_once_with(mock.ANY, {"k": 1}, "general")
        self.assertTrue(st.data[apply.AUTOSCALER_PAUSED])

    def test_an_operators_pause_is_left_to_them(self):
        ctl, _, upgrade, st = self.run_it(rec={}, status="Paused:           yes\n")
        self.assertEqual(ctl, ["autoscaler status"])
        upgrade.assert_called_once()
        self.assertNotIn(apply.AUTOSCALER_PAUSED, st.data)

    def test_after_a_stopped_apply_its_own_pause_stands(self):
        ctl, _, upgrade, _ = self.run_it(rec={}, paused_before=True)
        self.assertEqual(ctl, [])
        upgrade.assert_called_once()

    def test_nothing_when_the_release_is_there_or_no_worker_runs(self):
        release = config.Config(pool_doc()).assets_version
        ctl, up, upgrade, _ = self.run_it(rec={"release": release})
        self.assertEqual((ctl, up.called, upgrade.called), ([], False, False))
        ctl, up, upgrade, _ = self.run_it(rec={}, running=False)
        self.assertEqual((ctl, up.called, upgrade.called), ([], False, False))


class PoolRemoved(unittest.TestCase):
    def test_refused_while_its_instances_exist(self):
        cfg = config.Config(aws_doc())
        with mock.patch("boxd_installer.aws_pool.instances", return_value=[{"id": "i-1"}]):
            with self.assertRaisesRegex(InstallError, "put the table back and apply"):
                apply.check_pool_removed(cfg)
        with mock.patch("boxd_installer.aws_pool.instances", return_value=[]):
            apply.check_pool_removed(cfg)


class LeaveWorkerSubnets(unittest.TestCase):
    """Removing (or moving) an [aws] worker_subnets entry: refused while a pool
    worker runs in the subnet, and the autoscaler paused while it goes."""
    B = {"availability_zone": "us-east-1b", "cidr": "10.70.16.0/20"}
    C = {"availability_zone": "us-east-1c", "cidr": "10.70.32.0/20"}
    HAVE = {"us-east-1b": "10.70.16.0/20", "us-east-1c": "10.70.32.0/20"}
    IN_A = {"id": "i-a", "zone": "us-east-1a"}
    IN_C = {"id": "i-c", "zone": "us-east-1c"}

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="leave-subnets-")
        self.addCleanup(shutil.rmtree, self.d)
        self.st = State(self.d)

    def cfg(self, *subnets):
        doc = pool_doc()
        doc["aws"]["worker_subnets"] = list(subnets)
        return config.Config(doc)

    def leave(self, cfg, *listings, status="Paused:           no\n"):
        """Each listing: what EC2 shows at that look. Returns the ctl calls and
        the error, if any."""
        ctl, err = [], None
        def fake_ctl(cfg, c, **kw):
            ctl.append(c)
            return mock.Mock(stdout=status)
        with mock.patch.object(apply.cluster, "ctl", side_effect=fake_ctl), \
                mock.patch.object(apply.tf, "worker_subnets", return_value=dict(self.HAVE)), \
                mock.patch.object(apply.time, "sleep") as self.sleep, \
                mock.patch.object(aws_pool, "instances", side_effect=list(listings)), \
                mock.patch.object(aws_pool, "control_rows", return_value=[
                    {"provider_id": "i-c", "worker_id": "worker-1026"}]):
            try:
                apply.leave_worker_subnets(cfg, self.st)
            except InstallError as e:
                err = str(e)
        return ctl, err

    def test_the_subnets_terraform_would_delete_or_replace(self):
        leaving = lambda *s: aws.worker_subnets_leaving(self.cfg(*s).cloud, self.HAVE)
        self.assertEqual(leaving(self.B, self.C), {})
        self.assertEqual(leaving(self.B, self.C | {"launch": False}), {})
        self.assertEqual(leaving(self.B), {"us-east-1c": "10.70.32.0/20"})
        self.assertEqual(leaving(self.B, self.C | {"cidr": "10.70.48.0/20"}),
                         {"us-east-1c": "10.70.32.0/20"})
        self.assertEqual(leaving(), self.HAVE)

    def test_nothing_to_do_when_no_subnet_goes(self):
        self.assertEqual(self.leave(self.cfg(self.B, self.C)), ([], None))

    def test_refused_with_the_way_out_and_nothing_paused(self):
        ctl, err = self.leave(self.cfg(self.B), [self.IN_A, self.IN_C])
        self.assertEqual(ctl, [])
        self.assertIn("worker-1026 (i-c)", err)
        self.assertNotIn("i-a", err)
        self.assertIn('{ availability_zone = "us-east-1c", cidr = "10.70.32.0/20", '
                      'launch = false }', err)
        self.assertIn("./boxd-install ctl -- autoscaler drain worker-1026", err)
        self.assertNotIn(apply.AUTOSCALER_PAUSED, self.st.data)

    def test_an_empty_subnet_goes_with_the_autoscaler_paused(self):
        ctl, err = self.leave(self.cfg(self.B), [self.IN_A], [self.IN_A])
        self.assertEqual((ctl, err), (["autoscaler status", "autoscaler pause"], None))
        self.sleep.assert_called_once_with(apply.PAUSE_SETTLE_SECS)
        self.assertTrue(State(self.d).data[apply.AUTOSCALER_PAUSED])

    def test_a_launch_under_way_at_the_pause_refuses_and_resumes(self):
        ctl, err = self.leave(self.cfg(self.B), [], [self.IN_C])
        self.assertEqual(ctl[-1], "autoscaler resume")
        self.assertIn("i-c", err)
        self.assertNotIn(apply.AUTOSCALER_PAUSED, State(self.d).data)

    def test_an_operators_pause_is_left_to_them(self):
        ctl, err = self.leave(self.cfg(self.B), [], status="Paused:           yes\n")
        self.assertEqual((ctl, err), (["autoscaler status"], None))
        self.assertNotIn(apply.AUTOSCALER_PAUSED, self.st.data)

    def test_reads_the_subnets_from_terraform_s_state(self):
        raw = {"resources": [
            {"mode": "managed", "type": "aws_subnet", "name": "worker", "instances": [
                {"index_key": "us-east-1c", "attributes": {"cidr_block": "10.70.32.0/20"}}]},
            {"mode": "managed", "type": "aws_subnet", "name": "private", "instances": [
                {"index_key": 0, "attributes": {"cidr_block": "10.70.1.0/24"}}]}]}
        self.assertEqual(tf.state_worker_subnets(raw), {"us-east-1c": "10.70.32.0/20"})
        self.assertEqual(tf.state_worker_subnets({}), {})

    def test_comes_before_the_pause_for_an_upgrade_and_before_terraform(self):
        self.st.worker_pools()["general"] = {"release": "older"}
        with mock.patch.object(apply.tf, "init") as init, \
                mock.patch.object(apply, "leave_worker_subnets",
                                  side_effect=InstallError("in use")) as leave, \
                mock.patch.object(apply, "pause_for_upgrade") as pause, \
                mock.patch.object(apply, "_plan_instances") as plan:
            with self.assertRaisesRegex(InstallError, "in use"):
                apply._infrastructure(self.cfg(self.B), mock.Mock(out_dir=self.d), self.st, [], "a")
        init.assert_called_once()
        leave.assert_called_once()
        pause.assert_not_called()
        plan.assert_not_called()


class PausedStatus(unittest.TestCase):
    def test_reads_boxd_ctl_status(self):
        self.assertTrue(apply.autoscaler_paused("Dynamic workers:  on\nPaused:           yes\n"))
        self.assertFalse(apply.autoscaler_paused("Dynamic workers:  on\nPaused:           no\n"))
        self.assertFalse(apply.autoscaler_paused(""))


class Terminate(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(pool_doc())
        self.calls = []
        self.logged = []

    def run_it(self, lists, yes, ctl_error=None):
        """The calls in order; `lists`: what each look at EC2 finds."""
        listed = iter(lists)

        def ctl(cfg, c, **kw):
            self.calls.append(("ctl", c))
            if ctl_error:
                raise ctl_error
        with mock.patch.object(aws_pool, "instances", side_effect=lambda cfg: next(listed)), \
                mock.patch.object(aws_pool.time, "sleep",
                                  side_effect=lambda s: self.calls.append(("sleep", s))), \
                mock.patch.object(aws_pool, "_aws",
                                  side_effect=lambda cfg, *a, **kw: self.calls.append(a)), \
                mock.patch("boxd_installer.cluster.ctl", side_effect=ctl), \
                mock.patch.object(aws_pool, "log", side_effect=self.logged.append):
            return aws_pool.terminate_all(self.cfg, yes=yes)

    @staticmethod
    def inst(n):
        return {"id": f"i-{n:03}", "state": "running", "ip": "", "pool": "general",
                "launch_id": "l", "launched": ""}

    def test_asks_first(self):
        with self.assertRaisesRegex(InstallError, "run again with --yes"):
            self.run_it([[self.inst(1)]], yes=False)
        self.assertEqual(self.calls, [])
        self.assertIn("i-001", self.logged[0])

    def test_pauses_then_terminates_what_it_finds_after_too(self):
        first = [self.inst(n) for n in range(60)]
        n = self.run_it([first, first + [self.inst(60)]], yes=True)
        self.assertEqual(n, 61)
        self.assertEqual(self.calls[0], ("ctl", "autoscaler pause"))
        batches = [c for c in self.calls if c[:2] == ("ec2", "terminate-instances")]
        self.assertEqual([len(b) - 3 for b in batches], [50, 11])
        self.assertEqual(self.calls[-1][:2], ("ec2", "wait"))

    def test_an_empty_pool_is_paused_too(self):
        """Its autoscaler could launch while terraform deletes the network."""
        self.assertEqual(self.run_it([[], []], yes=True), 0)
        self.assertEqual(self.calls, [("ctl", "autoscaler pause"),
                                      ("sleep", apply.PAUSE_SETTLE_SECS)])

    def test_a_launch_already_begun_at_the_pause_goes_too(self):
        self.assertEqual(self.run_it([[], [self.inst(1)]], yes=True), 1)
        self.assertEqual([c[:2] for c in self.calls],
                         [("ctl", "autoscaler pause"), ("sleep", apply.PAUSE_SETTLE_SECS),
                          ("ec2", "terminate-instances"), ("ec2", "wait")])
        self.assertIn("autoscaler paused", self.logged[0])
        self.assertIn("terminating i-001", self.logged[1])
        self.assertIn("1 instance(s) terminated", self.logged[2])

    def test_controls_that_dont_answer_dont_stop_it(self):
        n = self.run_it([[self.inst(1)], [self.inst(1)]], yes=True, ctl_error=InstallError("gone"))
        self.assertEqual(n, 1)
        self.assertNotIn("sleep", [c[0] for c in self.calls])

    def test_only_looking_pauses_nothing(self):
        self.assertEqual(self.run_it([[]], yes=False), 0)
        self.assertEqual(self.calls, [])


class Destroy(unittest.TestCase):
    def test_only_a_cluster_that_had_a_pool(self):
        from boxd_installer import main
        d = tempfile.mkdtemp(prefix="pool-destroy-")
        self.addCleanup(shutil.rmtree, d)
        st = State(d)
        plain = aws_doc()
        self.assertFalse(main._had_pools(config.Config(plain), st))
        self.assertTrue(main._had_pools(config.Config(pool_doc()), st))
        st.worker_join_token()     # the pool was removed from cluster.toml since
        self.assertTrue(main._had_pools(config.Config(plain), st))

    def test_order(self):
        from boxd_installer import main
        d = tempfile.mkdtemp(prefix="pool-destroy-")
        self.addCleanup(shutil.rmtree, d)
        st = State(d)
        st.worker_pools()["general"] = {"ami": "ami-1"}
        st.data[apply.AUTOSCALER_PAUSED] = True    # an apply that stopped half-way
        order = []
        with mock.patch.object(aws_pool, "terminate_all",
                               side_effect=lambda cfg, yes: order.append(("terminate", yes))), \
                mock.patch.object(aws_pool, "delete_all_specs",
                                  side_effect=lambda cfg: order.append("specs")), \
                mock.patch.object(aws_pool, "delete_payloads",
                                  side_effect=lambda cfg: order.append("payloads")), \
                mock.patch.object(ami, "delete_all", side_effect=lambda cfg: order.append("images")):
            main._destroy_pools(config.Config(pool_doc()), st)
        self.assertEqual(order, [("terminate", True), "specs", "payloads", "images"])
        self.assertNotIn("worker_pools", State(d).data)
        self.assertNotIn(apply.AUTOSCALER_PAUSED, State(d).data)


class AmiPrune(unittest.TestCase):
    """Superseded worker images go after an apply, with their snapshots;
    the current one, those a pool instance runs from and pending ones stay."""
    def img(self, iid, state="available", snaps=("snap-x",), built=True):
        return {"ImageId": iid, "State": state,
                "Tags": [{"Key": "boxd:cluster", "Value": "c"}, {"Key": "boxd:role", "Value": "worker"}]
                + ([{"Key": "boxd:image-spec", "Value": "s"}] if built else []),
                "BlockDeviceMappings": [{"Ebs": {"SnapshotId": f"{s}-{iid}"}} for s in snaps]
                + [{"DeviceName": "/dev/sdb", "VirtualName": "ephemeral0"}]}

    def test_only_the_unused_go_image_before_snapshot(self):
        calls = []
        images = [self.img("ami-cur"), self.img("ami-run"), self.img("ami-new", "pending"),
                  self.img("ami-old1"), self.img("ami-own", built=False),
                  self.img("ami-old2", snaps=("snap-a", "snap-b"))]
        self.args = []
        def aws(cfg, *args, **kw):
            calls.append(args[:3])
            self.args.append(args)
            return mock.Mock(stdout=json.dumps({"Images": images}) if args[1] == "describe-images"
                             else "{}")
        with mock.patch.object(ami, "_aws", side_effect=aws), mock.patch.object(ami, "log"):
            n = ami.prune(config.Config(pool_doc()), "ami-cur", {"ami-run"})
        self.assertEqual(n, 2)
        self.assertEqual(calls[1:], [
            ("ec2", "deregister-image", "--image-id"),
            ("ec2", "delete-snapshot", "--snapshot-id"),
            ("ec2", "deregister-image", "--image-id"),
            ("ec2", "delete-snapshot", "--snapshot-id"),
            ("ec2", "delete-snapshot", "--snapshot-id")])
        self.assertEqual([a[3] for a in self.args if a[1] == "deregister-image"],
                         ["ami-old1", "ami-old2"])
        self.assertEqual([a[3] for a in self.args if a[1] == "delete-snapshot"],
                         ["snap-x-ami-old1", "snap-a-ami-old2", "snap-b-ami-old2"])

    def test_destroy_deletes_only_the_images_it_built(self):
        own, built = self.img("ami-own", built=False), self.img("ami-built")
        args = []
        def aws(cfg, *a, **kw):
            args.append(a)
            return mock.Mock(stdout=json.dumps({"Images": [own, built]})
                             if a[1] == "describe-images" else "{}")
        with mock.patch.object(ami, "_aws", side_effect=aws), mock.patch.object(ami, "log"):
            ami.delete_all(config.Config(pool_doc()))
        self.assertEqual([a[3] for a in args if a[1] == "deregister-image"], ["ami-built"])

    def test_the_lookup_is_this_cluster_s_worker_images(self):
        seen = []
        def aws(cfg, *args, **kw):
            seen.append(args)
            return mock.Mock(stdout="{}")
        with mock.patch.object(ami, "_aws", side_effect=aws):
            self.assertEqual(ami.prune(config.Config(pool_doc()), "ami-cur", set()), 0)
        cfg = config.Config(pool_doc())
        self.assertIn(f"Name=tag:boxd:cluster,Values={cfg.name}", seen[0])
        self.assertIn(f"Name=tag:boxd:role,Values={ami.ROLE_TAG}", seen[0])
        self.assertIn("self", seen[0])


# ---- finish ----------------------------------------------------------------------------

@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class Finish(RenderBase):
    def finish(self, rec=None, running=(), doc=None):
        r = self.renderer(doc)
        if rec is not None:
            self.state.worker_pools()["general"] = dict(rec)
        ctl = []
        assets = tempfile.mkdtemp(dir=self.d)
        with mock.patch.object(apply.cluster, "ctl", side_effect=lambda cfg, c, **kw: ctl.append(c)), \
                mock.patch.object(apply.assets, "host_kernel_release", return_value="6.17.0-boxd"), \
                mock.patch("boxd_installer.aws_pool.publish_spec") as publish, \
                mock.patch("boxd_installer.aws_pool.prune_specs") as prune, \
                mock.patch("boxd_installer.aws_pool.hashes_in_use", return_value={"old"}), \
                mock.patch("boxd_installer.aws_pool.instances", return_value=list(running)), \
                mock.patch.object(ami, "prune") as self.ami_prune, \
                mock.patch.object(apply, "log"):
            notes = apply.finish_pools(r.cfg, self.state, r, TF_OUT | r.tf, assets)
        return notes, ctl, publish, prune

    def test_publishes_then_sets_the_spec_and_switches(self):
        notes, ctl, publish, prune = self.finish()
        self.assertEqual(notes, [])
        bhash = publish.call_args.args[1]
        self.assertEqual(ctl[0], "placement reports on")
        self.assertTrue(ctl[1].startswith("autoscaler set-spec general "))
        self.assertIn(bhash, ctl[1])
        self.assertIn('"launch_template_version":"4"', ctl[1])
        self.assertEqual(ctl[2], "autoscaler enable")
        self.assertNotIn("autoscaler resume", ctl)
        prune.assert_called_once()
        self.assertEqual(prune.call_args.args[1:], ({bhash}, {"old"}))
        rec = self.state.worker_pools()["general"]
        self.assertEqual(rec["bootstrap_hash"], bhash)
        self.assertEqual(rec["release"], config.Config(pool_doc()).assets_version)

    def test_old_worker_images_go_last_keeping_the_template_s_and_those_in_use(self):
        self.finish(running=[{"id": "i-1", "image": "ami-old"}, {"id": "i-2", "image": ""}])
        self.ami_prune.assert_called_once()
        cfg, keep, in_use = self.ami_prune.call_args.args
        self.assertEqual((keep, in_use), (TF_OUT["worker_pools"]["general"]["image"], {"ami-old"}))

    def test_a_failed_image_cleanup_does_not_fail_the_apply(self):
        r = self.renderer()
        with mock.patch.object(apply.cluster, "ctl"), \
                mock.patch.object(apply.assets, "host_kernel_release", return_value="k"), \
                mock.patch("boxd_installer.aws_pool.publish_spec"), \
                mock.patch("boxd_installer.aws_pool.prune_specs"), \
                mock.patch("boxd_installer.aws_pool.hashes_in_use", return_value=set()), \
                mock.patch("boxd_installer.aws_pool.instances", return_value=[]), \
                mock.patch.object(ami, "prune", side_effect=InstallError("AccessDenied")), \
                mock.patch.object(apply, "log") as log:
            apply.finish_pools(r.cfg, self.state, r, TF_OUT | r.tf, tempfile.mkdtemp(dir=self.d))
        self.assertTrue(any("old worker images not deleted" in c.args[0] for c in log.call_args_list))
        self.assertIn("bootstrap_hash", self.state.worker_pools()["general"])

    def test_resumes_only_its_own_pause(self):
        self.state.data[apply.AUTOSCALER_PAUSED] = True
        _, ctl, _, _ = self.finish()
        self.assertEqual(ctl[-1], "autoscaler resume")
        self.assertNotIn(apply.AUTOSCALER_PAUSED, self.state.data)

    def test_a_new_infra_spec_prints_the_roll(self):
        notes, _, _, _ = self.finish(rec={"infra_spec_hash": "0" * 16},
                                     running=[{"id": "i-1"}])
        self.assertEqual(len(notes), 1)
        self.assertIn("boxd-ctl autoscaler roll general", notes[0])
        notes, _, _, _ = self.finish(rec={"infra_spec_hash": "0" * 16}, running=[])
        self.assertEqual(notes, [])

    def test_names_the_workers_in_a_subnet_with_launch_off(self):
        running = [{"id": "i-1", "zone": "us-east-1b"}, {"id": "i-2", "zone": "us-east-1a"}]
        rows = [{"provider_id": "i-1", "worker_id": "worker-1026"}]
        doc = pool_doc()
        doc["aws"]["worker_subnets"] = [{"availability_zone": "us-east-1b",
                                         "cidr": "10.70.16.0/20", "launch": False}]
        with mock.patch.object(aws_pool, "control_rows", return_value=rows):
            notes, _, _, _ = self.finish(running=running, doc=doc)
        self.assertEqual(len(notes), 1)
        self.assertIn("still in a worker subnet with launch = false: worker-1026 (i-1).", notes[0])
        self.assertIn("autoscaler drain", notes[0])

    def test_the_spec_is_stable(self):
        _, _, p1, _ = self.finish()
        _, _, p2, _ = self.finish()
        self.assertEqual(p1.call_args.args[1], p2.call_args.args[1])

    def test_no_launch_template_is_an_error(self):
        r = self.renderer(tf_out={})
        with mock.patch.object(apply.assets, "host_kernel_release", return_value="k"):
            with self.assertRaisesRegex(InstallError, "no launch template"):
                apply.finish_pools(r.cfg, self.state, r, r.tf, "/nonexistent")


# ---- the boot scripts ------------------------------------------------------------------

class BootScripts(unittest.TestCase):
    SCRIPTS = ("boxd-worker-bootstrap", "boxd-worker-seed", "upgrade.sh")

    def test_executable_and_valid(self):
        for s in self.SCRIPTS + ("boxd-aws",):
            self.assertTrue(os.access(os.path.join(IMAGE, s), os.X_OK), s)
        for s in self.SCRIPTS:
            subprocess.run(["bash", "-n", os.path.join(IMAGE, s)], check=True)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_shellcheck(self):
        subprocess.run(["shellcheck", "-S", "warning",
                        *(os.path.join(IMAGE, s) for s in self.SCRIPTS)], check=True)

    def test_the_bootstrap_reads_every_value_the_spec_has(self):
        script = open(os.path.join(IMAGE, "boxd-worker-bootstrap")).read()
        required = script[script.index("for need in"):script.index("; do", script.index("for need in"))]
        names = required.replace("\\", " ").split()[3:]
        cfg = config.Config(pool_doc())
        r = mock.Mock(cfg=cfg)
        r.dynamic_worker_toml.return_value = "x"
        r.dns_upstream.return_value = None
        r.storage_store.return_value = {}
        r._github_key_stored.return_value = False
        r.state.enroll_pki.return_value = ("ca", "c", "k")
        r.state.egress_ca.return_value = ("ec", "ek")
        r.state.worker_join_token.return_value = "t"
        values = worker_pools.spec_values(r, worker_pools.pool(cfg))
        self.assertEqual(set(names) - set(values), set())

    def test_the_unit_orders_the_worker_after_it(self):
        unit = open(os.path.join(IMAGE, "boxd-worker-bootstrap.service")).read()
        self.assertIn("Before=boxd-guest-fw.service boxd-worker.service", unit)
        self.assertIn("RequiredBy=boxd-worker.service boxd-guest-fw.service", unit)
        self.assertIn("Type=oneshot", unit)

    def test_boxd_aws_signs_like_sigv4(self):
        """AWS's published SigV4 example (GET iam ListUsers, 20150830T123600Z)."""
        import datetime
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("boxd_aws", os.path.join(IMAGE, "boxd-aws"))
        spec = importlib.util.spec_from_loader("boxd_aws", loader)
        m = importlib.util.module_from_spec(spec)
        loader.exec_module(m)
        creds = {"AccessKeyId": "AKIDEXAMPLE",
                 "SecretAccessKey": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "Token": "t"}
        now = datetime.datetime(2015, 8, 30, 12, 36, tzinfo=datetime.timezone.utc)
        url, h = m.signed("GET", "s3", "examplebucket.s3.amazonaws.com", "/test.txt", {}, {},
                          b"", creds, "us-east-1", now)
        self.assertEqual(url, "https://examplebucket.s3.amazonaws.com/test.txt")
        self.assertEqual(h["x-amz-date"], "20150830T123600Z")
        self.assertRegex(h["Authorization"],
                         r"^AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/s3/"
                         r"aws4_request, SignedHeaders=host;x-amz-content-sha256;x-amz-date;"
                         r"x-amz-security-token, Signature=[0-9a-f]{64}$")


# ---- the ansible side ------------------------------------------------------------------

class Ansible(unittest.TestCase):
    def test_image_build_skips_what_belongs_to_a_host(self):
        tasks = open(os.path.join(ROOT, "ansible", "roles", "boxd-worker", "tasks",
                                  "main.yml")).read()
        for name in ("Compute guest firewall arguments", "Save iptables rules"):
            block = tasks[tasks.index(f"- name: {name}"):]
            block = block[:block.index("\n- name:", 5)]
            self.assertIn("not (boxd_image_build | bool)", block, name)
        routed = open(os.path.join(ROOT, "ansible", "roles", "boxd-worker", "tasks",
                                   "routed-network.yml")).read()
        self.assertEqual(routed.count("when: not (boxd_image_build | bool)"), 6)
        handlers = open(os.path.join(ROOT, "ansible", "roles", "boxd-worker", "handlers",
                                     "main.yml")).read()
        self.assertIn("when: not (boxd_image_build | bool)", handlers)
        unit = open(os.path.join(ROOT, "ansible", "roles", "boxd-common", "templates",
                                 "boxd.service.j2")).read()
        self.assertIn("{% if boxd_image_build | default(false) | bool %}\n# A [[worker_pools]] "
                      "worker's environment, written at its first boot (its spec's worker.env).\n"
                      "EnvironmentFile=-/etc/boxd/worker.env\n{% endif %}", unit)

    def test_the_image_play(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("needs PyYAML")
        with open(os.path.join(ROOT, "ansible", "worker-image.yml")) as fh:
            (play,) = yaml.safe_load(fh)
        self.assertTrue(play["vars"]["boxd_image_build"])
        self.assertEqual(play["roles"], ["boxd-common", "docker", "boxd-worker"])
        self.assertEqual(play["vars"]["boxd_data_dir"], "/usr/share/boxd/seed")
        clean = play["post_tasks"][-1]["shell"]
        for gone in ("/var/cache/boxd/assets", "authorized_keys", "ssh_host_", "machine-id",
                     "rules.v4", "cloud-init clean"):
            self.assertIn(gone, clean)

    def test_the_autoscaler_role(self):
        t = open(os.path.join(ROOT, "ansible", "roles", "boxd-control", "tasks",
                              "autoscaler.yml")).read()
        self.assertIn("ExecStart=/usr/local/bin/boxd-autoscaler --config", t)
        self.assertIn("TimeoutStopSec=120", t)
        self.assertIn("After=network-online.target boxd-control.service", t)
        self.assertIn("Stop and disable boxd-autoscaler (no pool)", t)


if __name__ == "__main__":
    unittest.main()


class AutoscalerVerbsOnTheLeader(unittest.TestCase):
    """The autoscaler's RPCs answer only on the raft leader; a control restart
    moves leadership, so apply must not assume the first control leads."""

    def setUp(self):
        from boxd_installer import cluster
        self.cluster = cluster
        self.cfg = mock.Mock()
        self.c0, self.c1 = mock.Mock(name="control-0"), mock.Mock(name="control-1")
        self.cfg.nodes_with.return_value = [self.c0, self.c1]
        self.calls = []

    def res(self, rc=0, out="", err=""):
        return mock.Mock(returncode=rc, stdout=out, stderr=err)

    def test_autoscaler_verbs_go_to_the_leader_others_to_the_first_control(self):
        def on(cfg, node, cmd, **kw):
            self.calls.append((node, cmd))
            return self.res()
        with mock.patch.object(self.cluster, "ctl_on", side_effect=on), \
                mock.patch.object(self.cluster, "leader_node", return_value=self.c1):
            self.cluster.ctl(self.cfg, "autoscaler set-spec general --min-nodes 1")
            self.cluster.ctl(self.cfg, "autoscaler status", check=False, quiet=True)
            self.cluster.ctl(self.cfg, "template list")
        self.assertEqual(self.calls, [(self.c1, "autoscaler set-spec general --min-nodes 1"),
                                      (self.c1, "autoscaler status"),
                                      (self.c0, "template list")])

    def test_a_leader_change_in_between_is_retried_on_the_new_leader(self):
        leaders = iter([self.c0, self.c1])
        def on(cfg, node, cmd, **kw):
            self.calls.append(node)
            if node is self.c0:
                return self.res(1, err="Error: not the leader: node 8 (10.72.1.11:7000) leads; "
                                       "run this on its control node")
            return self.res(out="ok")
        with mock.patch.object(self.cluster, "ctl_on", side_effect=on), \
                mock.patch.object(self.cluster, "leader_node", side_effect=lambda cfg: next(leaders)), \
                mock.patch.object(self.cluster.time, "sleep"):
            res = self.cluster.ctl(self.cfg, "autoscaler enable")
        self.assertEqual((self.calls, res.stdout), ([self.c0, self.c1], "ok"))

    def test_another_failure_is_not_retried_and_raises_with_its_words(self):
        def on(cfg, node, cmd, **kw):
            self.calls.append(node)
            return self.res(1, err="Error: unknown pool")
        with mock.patch.object(self.cluster, "ctl_on", side_effect=on), \
                mock.patch.object(self.cluster, "leader_node", return_value=self.c1):
            with self.assertRaisesRegex(InstallError, r"on the raft leader failed \(1\):\nError: unknown pool"):
                self.cluster.ctl(self.cfg, "autoscaler enable")
            self.assertEqual(self.cluster.ctl(self.cfg, "autoscaler status", check=False)
                             .returncode, 1)
        self.assertEqual(self.calls, [self.c1, self.c1])
