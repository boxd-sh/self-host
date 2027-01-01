"""[[worker_pools]] on GCP: the table's checks there, the settings and hashes
(AWS's unchanged), autoscaler.toml's [pools.gcp], the spec as one secret,
the instance template's name and flags, the instances apply sees, the ssh
path of the in-place upgrade, the finish steps and the boot scripts.
Run: python3 -m unittest discover -s tests"""
import _isolation  # noqa: F401  (first: the tests never read the real customer defaults)
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

from boxd_installer import apply, config, gce_image, gcp_pool, render, worker_pools
from boxd_installer.clouds import gcp as gcp_cloud
from boxd_installer.state import State
from boxd_installer.util import InstallError

from test_machine_sizes import validate
from test_worker_pools import Alloc, RenderBase, pool_doc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.path.join(ROOT, "images", "gcp-worker")
CTL, W0 = "boxd-gcp-demo-control-0", "boxd-gcp-demo-worker-0"
POOL_NET = "10.120.0.0/16"
TF_OUT = {"worker_pool_gcp": {
    "subnet": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east1/subnetworks/s",
    "service_account": "boxd-gcp-demo-storage@p.iam.gserviceaccount.com"}}


def gcp_doc(pool: dict | None = None, *, static_worker: bool = False, **gcp) -> dict:
    with open(os.path.join(ROOT, "examples", "gcp", "cluster.toml"), "rb") as fh:
        doc = tomllib.load(fh)
    doc["gcp"].update({"region": "us-east1", "zone": "us-east1-b", **gcp})
    doc["network"] = {"vni_range_start": 100, "vni_range_end": 10000, "mode": "routed",
                      "pool": POOL_NET}
    doc["storage_engine"] = {"default_vm_storage": "bucket", "hibernation_blobs": "auto"}
    doc["license"] = {"key_file": "license.key"}
    if not static_worker:
        doc["nodes"] = [n for n in doc["nodes"] if "worker" not in n["roles"]]
    doc["worker_pools"] = [{"name": "general", "machine_type": "n2-standard-32",
                            "data_disk_gb": 500, "min_nodes": 1, "max_nodes": 3,
                            **(pool or {})}]
    return doc


class Validation(unittest.TestCase):
    def test_the_gcp_pool_cluster_is_valid(self):
        self.assertEqual(validate(gcp_doc()), "")
        self.assertEqual(validate(gcp_doc(worker_zones=["us-east1-b", "us-east1-c"])), "")

    def test_n2_only(self):
        for t in ("c3-standard-44", "n2d-standard-32", "n2-custom-8-32768", "m8i.8xlarge",
                  "n2-standard-6"):
            self.assertIn("is not an N2 predefined size", validate(gcp_doc({"machine_type": t})),
                          t)
        self.assertIn("is not an N2 predefined size",
                      validate(gcp_doc({"machine_type": "n2-highcpu-128"})))
        for t in ("n2-highmem-16", "n2-highcpu-96", "n2-standard-128", "n2-standard-8"):
            self.assertEqual(validate(gcp_doc({"machine_type": t})), "", t)

    def test_no_local_ssd_or_ami(self):
        doc = gcp_doc({"data_disk": "instance-store"})
        del doc["worker_pools"][0]["data_disk_gb"]
        self.assertIn("not supported on GCP pools yet", validate(doc))
        self.assertIn(".ami is for AWS", validate(gcp_doc({"ami": "ami-0123456789abcdef0"})))

    def test_zones_in_the_region(self):
        self.assertIn("is not a zone of [gcp].region us-east1",
                      validate(gcp_doc(worker_zones=["us-east1-b", "us-west1-a"])))
        self.assertIn("has a zone twice",
                      validate(gcp_doc(worker_zones=["us-east1-b", "us-east1-b"])))
        self.assertIn("worker_zones must be a non-empty list", validate(gcp_doc(worker_zones=[])))

    def test_names_fit_gce(self):
        doc = gcp_doc()
        doc["cluster"]["name"] = "c" * 42
        self.assertIn("at most 41 characters", validate(doc))
        doc = gcp_doc({"name": "p" * 31})
        doc["cluster"]["name"] = "a" * 20
        self.assertIn("(the instance template is named", validate(doc))

    def test_no_node_in_the_autoscaler_s_names(self):
        doc = gcp_doc()
        doc["nodes"][0]["name"] = "boxd-boxd-gcp-demo-control-0"
        self.assertIn("the autoscaler may delete the instances named so", validate(doc))

    def test_needs_the_storage_bucket(self):
        self.assertIn("needs the storage bucket terraform makes",
                      validate(gcp_doc(auto_storage_bucket=False)))

    def test_a_combined_control_worker_needs_a_key_file(self):
        doc = gcp_doc()
        doc["nodes"][0]["roles"].append("worker")
        doc["nodes"][0]["data_disk_gb"] = 100
        self.assertIn("set [gcp] autoscaler_key_file", validate(doc))

    def test_storage_key_file(self):
        self.assertEqual(validate(gcp_doc(storage_key_file="storage.json")), "")
        self.assertIn("must be the path of a service account key",
                      validate(gcp_doc(storage_key_file="")))
        doc = gcp_doc(storage_key_file="storage.json", static_worker=True)
        del doc["storage_engine"]
        del doc["worker_pools"]
        self.assertIn("storage_key_file is for the bucket terraform makes", validate(doc))

    def test_a_combined_control_worker_may_use_a_storage_key(self):
        doc = gcp_doc(storage_key_file="storage.json")
        doc["nodes"][0]["roles"].append("worker")
        self.assertNotIn("autoscaler_key_file", validate(doc))

    def test_node_min_cpu_platform(self):
        doc = gcp_doc(static_worker=True)
        doc["nodes"][1]["min_cpu_platform"] = "Intel Ice Lake"
        self.assertEqual(validate(doc), "")
        doc["nodes"][1]["min_cpu_platform"] = ""
        self.assertIn("min_cpu_platform must be a CPU platform name", validate(doc))


class Settings(unittest.TestCase):
    def test_pinned_to_ice_lake_with_a_pd_data_disk(self):
        p = worker_pools.pool(config.Config(gcp_doc()))
        self.assertEqual(p["min_cpu_platform"], "Intel Ice Lake")
        self.assertEqual(p["data_disk"], "pd-ssd:500")
        self.assertEqual(worker_pools.memory_gib("n2-standard-32"), 128)
        self.assertEqual(worker_pools.memory_gib("n2-highmem-16"), 128)
        self.assertEqual(worker_pools.memory_gib("n2-highcpu-64"), 64)
        self.assertEqual(worker_pools.launch_inputs(p, "img")["min_cpu_platform"],
                         "Intel Ice Lake")
        self.assertEqual(worker_pools.infra_spec(p, "6.17")["min_cpu_platform"],
                         "Intel Ice Lake")

    def test_aws_hashes_have_no_new_key(self):
        p = worker_pools.pool(config.Config(pool_doc()))
        self.assertNotIn("min_cpu_platform", p)
        self.assertEqual(set(worker_pools.launch_inputs(p, "ami-1")),
                         {"ami", "machine_type", "data_disk", "boot_disk_gb"})
        self.assertNotIn("min_cpu_platform", worker_pools.infra_spec(p, "6.17"))

    def test_zones_default_to_the_zone(self):
        self.assertEqual(worker_pools.worker_zones(gcp_doc()), ["us-east1-b"])
        self.assertEqual(worker_pools.worker_zones(gcp_doc(worker_zones=["us-east1-c"])),
                         ["us-east1-c"])

    def test_backends(self):
        from boxd_installer import ami, aws_pool
        self.assertIs(worker_pools.backend(config.Config(gcp_doc())), gcp_pool)
        self.assertIs(worker_pools.images(config.Config(gcp_doc())), gce_image)
        self.assertIs(worker_pools.backend(config.Config(pool_doc())), aws_pool)
        self.assertIs(worker_pools.images(config.Config(pool_doc())), ami)


class GcpRenderBase(RenderBase):
    def setUp(self):
        super().setUp()
        self.state.storage_prefix = lambda: "p0"

    def renderer(self, doc=None, alloc=None, tf_out=None):
        cfg = config.Config(doc or gcp_doc())
        out = {"nodes": {n.name: {"internal_ip": n.internal_ip, "external_ip": "203.0.113.1"}
                         for n in cfg.nodes},
               "storage_bucket": {"kind": "gcs", "bucket": "p-boxd-gcp-demo-storage"},
               **(TF_OUT if tf_out is None else tf_out)}
        return render.Renderer(cfg, alloc or GcpAlloc(), out, self.state)


class GcpRender(GcpRenderBase):
    def test_no_autoscaler_before_the_template(self):
        self.assertIsNone(self.renderer().autoscaler_toml())

    def test_autoscaler_toml_names_the_project_and_zones(self):
        self.state.worker_pools()["general"] = {"template": "boxd-gcp-demo-general-abc"}
        r = self.renderer(gcp_doc(worker_zones=["us-east1-b", "us-east1-c", "us-east1-d"]))
        pool = tomllib.loads(r.autoscaler_toml())["pools"][0]
        self.assertEqual(pool["provider"], "gcp")
        self.assertEqual(pool["gcp"], {"project": "my-gcp-project", "region": "us-east1",
                                       "zones": ["us-east1-b", "us-east1-c", "us-east1-d"],
                                       "cluster_tag": "boxd-gcp-demo"})
        self.assertNotIn("aws", pool)
        inv = r.group_vars()
        self.assertIn("boxd_autoscaler: true", inv)
        self.assertIn("boxd_autoscaler_cloud: gcp", inv)
        self.assertIn("boxd_autoscaler_gcp_key: false", inv)

    def test_a_key_file_goes_to_the_controls(self):
        self.state.worker_pools()["general"] = {"template": "boxd-gcp-demo-general-abc"}
        doc = gcp_doc(autoscaler_key_file="scaler.json")
        r = self.renderer(doc)
        key = json.dumps({"type": "service_account", "client_email": "s@p.iam.gserviceaccount.com"})
        with mock.patch("builtins.open", mock.mock_open(read_data=key)):
            files = r.deploy_configs()
        self.assertEqual(files[f"deploy-config/{CTL}/autoscaler-gcp.json"], key)
        pool = tomllib.loads(files[f"deploy-config/{CTL}/autoscaler.toml"])["pools"][0]
        self.assertEqual(pool["gcp"]["credentials_file"], worker_pools.GCP_KEY_PATH)

    def test_a_storage_key_goes_to_the_static_workers_only(self):
        doc = gcp_doc(static_worker=True, storage_key_file="storage.json")
        r = self.renderer(doc)
        key = json.dumps({"type": "service_account", "client_email": "w@p.iam.gserviceaccount.com"})
        with mock.patch("builtins.open", mock.mock_open(read_data=key)):
            files = r.deploy_configs()
            inv = r.group_vars()
            spec_store = r.storage_store()
        self.assertEqual(files[f"deploy-config/{W0}/storage-gcp.json"], key)
        bucket = tomllib.loads(files[f"deploy-config/{W0}/bucket.toml"])
        self.assertEqual(bucket["service_account"], gcp_cloud.STORAGE_KEY_PATH)
        self.assertEqual(bucket["bucket"], "p-boxd-gcp-demo-storage")
        self.assertNotIn(f"deploy-config/{CTL}/storage-gcp.json", files)
        self.assertIn("boxd_storage_gcp_key: true", inv)
        # The pool's spec carries storage_store(): no key (its workers run as the account).
        self.assertNotIn("service_account", spec_store)

    def test_no_storage_key_by_default(self):
        r = self.renderer(gcp_doc(static_worker=True))
        files = r.deploy_configs()
        self.assertNotIn("service_account", tomllib.loads(files[f"deploy-config/{W0}/bucket.toml"]))
        self.assertFalse(any(k.endswith("storage-gcp.json") for k in files))
        self.assertIn("boxd_storage_gcp_key: false", r.group_vars())

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_the_spec_says_a_pd_data_disk(self):
        r = self.renderer()
        values = worker_pools.spec_values(r, worker_pools.pool(r.cfg))
        self.assertEqual(values["data-disk"], "pd")
        self.assertLessEqual(len(gcp_pool.spec_payload(values)), gcp_pool.SECRET_MAX)


class GcpAlloc(Alloc):
    def __init__(self):
        self.ids = {(CTL, "control"): 1, (CTL, "proxy"): 3}


class Tfvars(unittest.TestCase):
    def test_pool_and_node_platform(self):
        doc = gcp_doc(static_worker=True)
        doc["nodes"][1]["min_cpu_platform"] = "Intel Ice Lake"
        cfg = config.Config(doc)
        st = State(tempfile.mkdtemp(prefix="gcp-tfvars-"))
        st.deploy_pubkey = lambda: "ssh-ed25519 AAAA deploy\n"
        nodes = [{"name": n.name} for n in cfg.nodes]
        with mock.patch.object(gcp_cloud, "_resolve_boot_image", return_value="img"):
            tv = gcp_cloud.tfvars(cfg, st, nodes)
        self.assertTrue(tv["worker_pools_on"])
        self.assertEqual(tv["autoscaler_member"], "")
        self.assertEqual(tv["state_bucket"], "boxd-gcp-demo-state")
        self.assertEqual([n["min_cpu_platform"] for n in tv["nodes"]], [None, "Intel Ice Lake"])

    def test_the_key_file_s_account(self):
        d = tempfile.mkdtemp(prefix="gcp-key-")
        with open(os.path.join(d, "k.json"), "w") as fh:
            json.dump({"type": "service_account", "client_email": "s@p.iam.gserviceaccount.com"}, fh)
        cfg = config.Config(gcp_doc(autoscaler_key_file="k.json"))
        cfg.base_dir = d
        self.assertEqual(gcp_cloud.autoscaler_member(cfg), "serviceAccount:s@p.iam.gserviceaccount.com")
        with open(os.path.join(d, "k.json"), "w") as fh:
            json.dump({"type": "authorized_user"}, fh)
        with self.assertRaises(InstallError):
            gcp_cloud.autoscaler_member(cfg)

    def test_the_storage_key_s_account(self):
        d = tempfile.mkdtemp(prefix="gcp-key-")
        with open(os.path.join(d, "s.json"), "w") as fh:
            json.dump({"type": "service_account", "client_email": "w@p.iam.gserviceaccount.com"}, fh)
        cfg = config.Config(gcp_doc(static_worker=True, storage_key_file="s.json"))
        cfg.base_dir = d
        st = State(tempfile.mkdtemp(prefix="gcp-tfvars-"))
        st.deploy_pubkey = lambda: "ssh-ed25519 AAAA deploy\n"
        with mock.patch.object(gcp_cloud, "_resolve_boot_image", return_value="img"):
            tv = gcp_cloud.tfvars(cfg, st, [{"name": n.name} for n in cfg.nodes])
        self.assertEqual(tv["storage_key_member"], "serviceAccount:w@p.iam.gserviceaccount.com")
        self.assertEqual(tv["autoscaler_member"], "")


class Gcloud:
    """Answers gcp_pool's and gce_image's gcloud calls from a table, and records them."""
    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, cmd, capture=False, check=True, quiet=False, **kw):
        self.calls.append(cmd)
        key = " ".join(cmd[1:4])
        out, rc = self.answers.get(key, ("[]", 0))
        if rc and check:
            raise InstallError(f"{key} failed")
        return subprocess.CompletedProcess(cmd, rc, out, "")


class Spec(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(gcp_doc())

    def test_written_once(self):
        g = Gcloud({"secrets versions list": ("", 1)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            self.assertEqual(gcp_pool.publish_spec(self.cfg, "a" * 16, {"x": "1"}), 1)
        verbs = [" ".join(c[1:4]) for c in g.calls]
        self.assertEqual(verbs, ["secrets versions list", "secrets create boxd-boxd-gcp-demo-spec-"
                                 + "a" * 16, "secrets versions add"])
        self.assertIn("--locations=us-east1", g.calls[1])
        g = Gcloud({"secrets versions list": ('[{"name": "1"}]', 0)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            self.assertEqual(gcp_pool.publish_spec(self.cfg, "a" * 16, {"x": "1"}), 0)
        self.assertEqual(len(g.calls), 1)

    def test_prune_keeps_the_current_and_those_in_use(self):
        listing = json.dumps([{"name": f"projects/1/secrets/boxd-boxd-gcp-demo-spec-{h}"}
                              for h in ("cur", "used", "old")])
        g = Gcloud({"secrets list --filter=labels.boxd-cluster=boxd-gcp-demo": (listing, 0)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            self.assertEqual(gcp_pool.prune_specs(self.cfg, {"cur"}, {"used"}), 1)
            self.assertEqual(gcp_pool.prune_specs(self.cfg, {"cur"}, None), 0)
        deleted = [c[3] for c in g.calls if c[1:3] == ["secrets", "delete"]]
        self.assertEqual(deleted, ["boxd-boxd-gcp-demo-spec-old"])

    def test_too_big(self):
        with self.assertRaises(InstallError):
            gcp_pool.spec_payload({"x": "y" * gcp_pool.SECRET_MAX})


class Template(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(gcp_doc())
        self.p = worker_pools.pool(self.cfg)
        self.state = State(tempfile.mkdtemp(prefix="gcp-tpl-"))
        self.state.deploy_pubkey = lambda: "ssh-ed25519 AAAA deploy\n"

    def test_made_once_named_by_its_inputs(self):
        g = Gcloud({"compute instance-templates describe": ("", 1)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            name = gcp_pool.ensure_template(self.cfg, self.state, self.p, "img-1", TF_OUT)
        self.assertRegex(name, r"^boxd-gcp-demo-general-[0-9a-f]{12}$")
        self.assertEqual(self.state.worker_pools()["general"]["template"], name)
        create = next(c for c in g.calls if c[1:4] == ["compute", "instance-templates", "create"])
        for flag in ("--instance-template-region=us-east1", "--machine-type=n2-standard-32",
                     "--min-cpu-platform=Intel Ice Lake", "--enable-nested-virtualization",
                     "--can-ip-forward", "--no-address", "--maintenance-policy=MIGRATE",
                     "--metadata=enable-oslogin=FALSE", "--image=projects/my-gcp-project/global/images/img-1",
                     "--create-disk=device-name=boxd-data,size=500GB,type=pd-ssd,auto-delete=yes",
                     f"--service-account={TF_OUT['worker_pool_gcp']['service_account']}",
                     "--labels=boxd-cluster=boxd-gcp-demo,boxd-pool=general"):
            self.assertIn(flag, create)
        other = gcp_pool.template_name(self.cfg, self.p, gcp_pool.template_inputs(
            self.cfg, self.state, self.p, "img-2", TF_OUT))
        self.assertNotEqual(other, name)
        g = Gcloud()
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            self.assertEqual(gcp_pool.ensure_template(self.cfg, self.state, self.p, "img-1",
                                                      TF_OUT), name)
        self.assertFalse(any("create" in c for c in g.calls))

    def test_needs_terraform_s_output(self):
        with self.assertRaises(InstallError):
            gcp_pool.template_inputs(self.cfg, self.state, self.p, "img", {})

    def test_prune_keeps_the_named_one(self):
        listing = json.dumps([{"name": "boxd-gcp-demo-general-aaa"},
                              {"name": "boxd-gcp-demo-general-bbb"},
                              {"name": "boxd-gcp-demo-other-ccc"}])
        g = Gcloud({"compute instance-templates list": (listing, 0)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            self.assertEqual(gcp_pool.prune_templates(self.cfg, "general",
                                                      "boxd-gcp-demo-general-bbb"), 1)
        deleted = [c[4] for c in g.calls if c[1:4] == ["compute", "instance-templates", "delete"]]
        self.assertEqual(deleted, ["boxd-gcp-demo-general-aaa"])


class Instances(unittest.TestCase):
    LISTING = json.dumps([
        {"name": "boxd-boxd-gcp-demo-1", "status": "RUNNING",
         "zone": "https://x/projects/p/zones/us-east1-c", "creationTimestamp": "2026-12-29T02",
         "networkInterfaces": [{"networkIP": "10.60.0.31"}], "labels": {"boxd-pool": "general"},
         "metadata": {"items": [{"key": "boxd-launch-id", "value": "l-1"}]}},
        {"name": "boxd-boxd-gcp-demo-0", "status": "STAGING",
         "zone": "https://x/projects/p/zones/us-east1-b", "creationTimestamp": "2026-12-29T01",
         "networkInterfaces": [{"networkIP": "10.60.0.30"}], "labels": {"boxd-pool": "general"}},
        {"name": "boxd-boxd-gcp-demo-2", "status": "TERMINATED",
         "zone": "https://x/projects/p/zones/us-east1-d", "creationTimestamp": "2026-12-29T03"}])

    def test_as_apply_sees_them(self):
        cfg = config.Config(gcp_doc())
        g = Gcloud({"compute instances list": (self.LISTING, 0)})
        with mock.patch.object(gcp_pool, "run", g):
            found = gcp_pool.instances(cfg)
            running = gcp_pool.instances(cfg, "general", states="running")
        self.assertEqual([(i["id"], i["state"]) for i in found],
                         [("us-east1-b/boxd-boxd-gcp-demo-0", "pending"),
                          ("us-east1-c/boxd-boxd-gcp-demo-1", "running"),
                          ("us-east1-d/boxd-boxd-gcp-demo-2", "stopped")])
        self.assertEqual(found[1]["launch_id"], "l-1")
        self.assertEqual(found[1]["ip"], "10.60.0.31")
        self.assertEqual([i["name"] for i in running], ["boxd-boxd-gcp-demo-1"])
        flt = next(a for a in g.calls[-1] if a.startswith("--filter="))
        self.assertIn("labels.boxd-cluster=boxd-gcp-demo", flt)
        self.assertIn("labels.boxd-managed=boxd-autoscaler", flt)
        self.assertIn("labels.boxd-pool=general", flt)

    def test_terminate_all_deletes_by_zone(self):
        cfg = config.Config(gcp_doc())
        g = Gcloud({"compute instances list": (self.LISTING, 0)})
        real = g.__call__

        def gcloud(cmd, **kw):
            if cmd[1:4] == ["compute", "instances", "delete"]:
                g.answers["compute instances list"] = ("[]", 0)
            return real(cmd, **kw)
        with mock.patch.object(gcp_pool, "run", gcloud), mock.patch.object(gcp_pool, "log"), \
                mock.patch.object(apply.cluster, "ctl"), mock.patch.object(gcp_pool.time, "sleep"):
            self.assertEqual(gcp_pool.terminate_all(cfg, yes=True), 3)
        deletes = [c for c in g.calls if c[1:4] == ["compute", "instances", "delete"]]
        self.assertEqual(sorted((c[4], next(a for a in c if a.startswith("--zone="))) for c in deletes),
                         [("boxd-boxd-gcp-demo-0", "--zone=us-east1-b"),
                          ("boxd-boxd-gcp-demo-1", "--zone=us-east1-c"),
                          ("boxd-boxd-gcp-demo-2", "--zone=us-east1-d")])

    def test_terminate_lists_without_yes(self):
        cfg = config.Config(gcp_doc())
        g = Gcloud({"compute instances list": (self.LISTING, 0)})
        with mock.patch.object(gcp_pool, "run", g), mock.patch.object(gcp_pool, "log"):
            with self.assertRaises(InstallError):
                gcp_pool.terminate_all(cfg, yes=False)


class FirstApply(unittest.TestCase):
    def test_no_gcloud_before_terraform_on_a_new_pool(self):
        cfg = config.Config(gcp_doc())
        st = State(tempfile.mkdtemp(prefix="gcp-first-"))
        with mock.patch.object(gcp_pool, "run", side_effect=AssertionError("gcloud called")):
            self.assertFalse(apply.pause_for_upgrade(cfg, st, worker_pools.pool(cfg)))

    def test_plan_says_what_apply_does_outside_terraform(self):
        cfg = config.Config(gcp_doc())
        st = State(tempfile.mkdtemp(prefix="gcp-plan-"))
        note = apply.gcp_pool_plan_note(cfg, st)
        self.assertIn("builds the worker image boxd-gcp-demo-worker-<hash>", note)
        self.assertIn("boxd-boxd-gcp-demo-spec-<hash>", note)
        with mock.patch.object(st, "worker_pools", return_value={
                "general": {"image": "boxd-gcp-demo-worker-abc", "template": "t-1"}}):
            note = apply.gcp_pool_plan_note(cfg, st)
        self.assertIn("keeps the worker image boxd-gcp-demo-worker-abc", note)
        self.assertIn("(now t-1, kept unless its inputs change)", note)

    @staticmethod
    def _node(index, actions, before, after, unknown=None):
        return {"type": "google_compute_instance", "name": "node", "index": index,
                "change": {"actions": actions,
                           "before": {"service_account": before},
                           "after": {"service_account": after},
                           "after_unknown": {"service_account": unknown or False}}}

    def test_warns_only_when_the_plan_changes_an_account(self):
        from boxd_installer import control_carry
        sa = [{"email": "c-scaler@p.iam.gserviceaccount.com", "scopes": ["cloud-platform"]}]
        plan = {"resource_changes": [
            self._node("c-control-1", ["update"], [], sa),
            self._node("c-control-0", ["update"], [], None, unknown=[{"email": True}]),
            self._node("c-worker-0", ["update"], sa, sa),
            self._node("c-worker-1", ["no-op"], [], []),
            self._node("c-control-2", ["create"], None, sa),
            {"type": "google_service_account", "name": "node", "index": "x",
             "change": {"actions": ["update"], "before": {}, "after": {}}},
        ]}
        self.assertEqual(control_carry.account_changes(plan), ["c-control-0", "c-control-1"])
        why = control_carry.account_change_warning(plan)
        self.assertIn("c-control-0, c-control-1", why)
        self.assertIn("stops and starts them, all at once", why)
        # A plan that changes no account (a new cluster, a second apply): nothing.
        self.assertIsNone(control_carry.account_change_warning(
            {"resource_changes": plan["resource_changes"][2:]}))
        self.assertIsNone(control_carry.account_change_warning({}))
        # Not a validate warning any more: it depends on what the instances have.
        self.assertFalse(any("stops and starts" in w
                             for w in worker_pools.warnings(config.Config(gcp_doc()))))


class Upgrade(unittest.TestCase):
    def test_ssh_goes_through_the_first_control(self):
        conf = gcp_pool.ssh_config(config.Config(gcp_doc()), "/keys")
        self.assertIn(f"Host boxd-control\n  HostName {CTL}\n", conf)
        self.assertIn("start-iap-tunnel %h %p --listen-on-stdin --project=my-gcp-project "
                      "--zone=us-east1-b", conf)
        self.assertIn("Host *\n  ProxyJump boxd-control\n", conf)
        self.assertIn("IdentityFile /keys/boxd-deploy", conf)

    def test_the_worker_pulls_the_payload_itself(self):
        lines = gcp_pool.upgrade_command("state-b", {"key": "c/releases/r/p.tar.gz",
                                                     "sha256": "ab" * 32})
        self.assertIn("/usr/local/sbin/boxd-gcp gcs-get state-b c/releases/r/p.tar.gz "
                      "\"$d/payload.tar.gz\"", lines)

    def test_payload_has_the_gcp_scripts(self):
        from test_worker_pools import fake_assets
        d = tempfile.mkdtemp(prefix="gcp-payload-")
        files = gcp_pool.payload_files(fake_assets(d))
        self.assertEqual(os.path.realpath(files["sbin/boxd-gcp"]), os.path.join(IMAGE, "boxd-gcp"))
        self.assertEqual(os.path.realpath(files["sbin/boxd-worker-bootstrap"]),
                         os.path.join(IMAGE, "boxd-worker-bootstrap"))
        self.assertNotIn("sbin/boxd-aws", files)
        self.assertTrue(files["upgrade.sh"].endswith("aws-worker/upgrade.sh"))


class Finish(GcpRenderBase):
    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_sets_the_spec_with_the_template(self):
        r = self.renderer()
        self.state.worker_pools()["general"] = {"template": "boxd-gcp-demo-general-abc",
                                                "image": "boxd-gcp-demo-worker-123"}
        ctl = []
        with mock.patch.object(apply.cluster, "ctl", side_effect=lambda cfg, c, **kw: ctl.append(c)), \
                mock.patch.object(apply.assets, "host_kernel_release", return_value="6.17.0-boxd"), \
                mock.patch.object(gcp_pool, "publish_spec") as publish, \
                mock.patch.object(gcp_pool, "prune_specs"), \
                mock.patch.object(gcp_pool, "hashes_in_use", return_value=set()), \
                mock.patch.object(gcp_pool, "instances", return_value=[]), \
                mock.patch.object(gcp_pool, "images_in_use", return_value={"img-old"}), \
                mock.patch.object(gcp_pool, "prune_templates") as prune_templates, \
                mock.patch.object(gce_image, "prune") as prune_images, \
                mock.patch.object(apply, "log"):
            notes = apply.finish_pools(r.cfg, self.state, r, r.tf, tempfile.mkdtemp(dir=self.d))
        self.assertEqual(notes, [])
        publish.assert_called_once()
        self.assertIn('"launch_template_version":"boxd-gcp-demo-general-abc"', ctl[1])
        prune_images.assert_called_once_with(r.cfg, "boxd-gcp-demo-worker-123", {"img-old"})
        prune_templates.assert_called_once_with(r.cfg, "general", "boxd-gcp-demo-general-abc")

    def test_without_a_template_it_stops(self):
        r = self.renderer()
        with mock.patch.object(apply.assets, "host_kernel_release", return_value="6.17.0-boxd"):
            with self.assertRaises(InstallError):
                apply.finish_pools(r.cfg, self.state, r, r.tf, self.d)


class Images(unittest.TestCase):
    def test_names_fit(self):
        cfg = config.Config(gcp_doc())
        self.assertEqual(gce_image.image_name(cfg, "0123456789abcdef"),
                         "boxd-gcp-demo-worker-0123456789ab")
        self.assertEqual(gce_image.label_value("6.17.0-boxd+"), "6_17_0-boxd_")

    def test_inputs_cover_the_gcp_scripts(self):
        self.assertIn("images/gcp-worker", gce_image.BUILD_INPUTS)
        self.assertNotEqual(gce_image.ami.build_inputs_hash(inputs=gce_image.BUILD_INPUTS),
                            gce_image.ami.build_inputs_hash())


class BootScripts(unittest.TestCase):
    def test_bootstrap_parses(self):
        subprocess.run(["bash", "-n", os.path.join(IMAGE, "boxd-worker-bootstrap")], check=True)

    def test_bootstrap_reads_google(self):
        with open(os.path.join(IMAGE, "boxd-worker-bootstrap")) as fh:
            s = fh.read()
        for want in ("boxd-gcp metadata", "instance/attributes/boxd-bootstrap-hash",
                     'secret-get "boxd-$CLUSTER-spec-$BHASH"', "IID=$ZONE/$NAME",
                     "/dev/disk/by-id/google-boxd-data", "-d 169.254.169.254 -j DROP"):
            self.assertIn(want, s)
        self.assertNotIn("boxd-aws", s)
        self.assertIn('hostnamectl set-hostname "$NAME"', s)

    def test_helper_compiles(self):
        subprocess.run(["python3", "-I", "-m", "py_compile", os.path.join(IMAGE, "boxd-gcp")],
                       check=True, env={**os.environ, "PYTHONPYCACHEPREFIX": tempfile.mkdtemp()})


if __name__ == "__main__":
    unittest.main()
