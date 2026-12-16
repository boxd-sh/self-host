"""[acme] ca = "cert-manager" and [gke] cloud_dns_forwarding: validation, the
rendered control config and Kubernetes objects (control's ServiceAccount, the
cert namespace with its Role and RoleBinding), the installer's preflight,
prune and cleanup against a fake kubectl, and the DNS setup apply prints.
Run: python3 -m unittest discover -s tests"""
import _isolation  # noqa: F401  (first: the tests never read the real customer defaults)
import json
import shutil
import unittest
from unittest import mock

from boxd_installer import config, kube, kube_render, render
from boxd_installer.clouds import gke
from boxd_installer.util import InstallError

from test_gke_config import FakeState, gke_doc, validate
from test_gke_kube import FakeKube
from test_gke_render import TF_OUT, by_kind, renderer, toml

def cm_doc(acme: dict | None = None, **gke_keys) -> dict:
    doc = gke_doc(**gke_keys)
    doc["acme"] = {"ca": "cert-manager", "issuer_name": "corp-ca", **(acme or {})}
    return doc

def internal_doc(acme: dict | None = None, **gke_keys) -> dict:
    return cm_doc(acme, ingress="internal", **gke_keys)

class Validation(unittest.TestCase):
    def test_minimal_is_valid_without_contact_email(self):
        self.assertEqual(validate(cm_doc()), "")
        self.assertEqual(validate(internal_doc()), "")

    def test_defaults(self):
        cm = config.cert_manager_settings(cm_doc())
        self.assertEqual(cm, {"issuer_name": "corp-ca", "issuer_kind": "ClusterIssuer",
                              "issuer_group": "cert-manager.io", "cert_namespace": "boxd-certs",
                              "duration_hours": None, "renew_before_hours": None,
                              "set_common_name": False})
        self.assertEqual(config.cert_manager_settings(cm_doc(namespace="corp"))["cert_namespace"],
                         "corp-certs")
        self.assertTrue(config.cluster_issuer(cm))
        self.assertFalse(config.cluster_issuer({**cm, "issuer_kind": "Issuer"}))

    def test_every_option(self):
        doc = cm_doc({"issuer_kind": "Issuer", "cert_namespace": "pki", "duration_hours": 168,
                      "renew_before_hours": 48, "set_common_name": True})
        self.assertEqual(validate(doc), "")
        # With CertificateRequests, boxd-control has zero Secret access, so cert_namespace
        # may even be [gke].namespace (e.g. a customer's namespaced Issuer in boxd).
        self.assertEqual(validate(cm_doc({"issuer_kind": "Issuer", "cert_namespace": "boxd"})), "")
        ext = cm_doc({"issuer_kind": "GoogleCASClusterIssuer",
                      "issuer_group": "cas-issuer.jetstack.io"})
        self.assertEqual(validate(ext), "")

    def test_gke_only(self):
        doc = cm_doc()
        doc.pop("gke")
        errs: list[str] = []
        config._validate_cert_manager(doc, errs)
        self.assertEqual(errs, ['[acme].ca = "cert-manager" needs [gke]: boxd-control asks the '
                                "cert-manager of the Kubernetes cluster it runs in"])

    def test_refusals(self):
        cases = {
            "issuer_name required": cm_doc({"issuer_name": ""}),
            '"ClusterIssuer" or "Issuer" for cert-manager.io': cm_doc({"issuer_kind": "CAIssuer"}),
            "external issuer's kind": cm_doc({"issuer_group": "x.io", "issuer_kind": "lower"}),
            "issuer_group must be an API group": cm_doc({"issuer_group": ""}),
            "cert_namespace must be a Kubernetes namespace": cm_doc({"cert_namespace": "Certs"}),
            "not kube-*": cm_doc({"cert_namespace": "kube-certs"}),
            "duration_hours must be a whole number": cm_doc({"duration_hours": 0}),
            "renew_before_hours must be a whole number": cm_doc({"renew_before_hours": True}),
            "must be less than duration_hours": cm_doc({"duration_hours": 24,
                                                        "renew_before_hours": 24}),
            "set_common_name must be true or false": cm_doc({"set_common_name": "yes"}),
            "[acme].cert_manager is forced by the installer": cm_doc({"cert_manager": {}}),
        }
        for want, doc in cases.items():
            with self.subTest(want):
                self.assertIn(want, validate(doc))

    def test_cert_manager_keys_need_cert_manager(self):
        doc = gke_doc()
        doc["acme"] = {"ca": "local", "issuer_name": "x"}
        self.assertIn('[acme].issuer_name is only for ca = "cert-manager"', validate(doc))

    def test_internal_ingress_takes_local_or_cert_manager(self):
        doc = gke_doc(ingress="internal")
        doc["acme"] = {"ca": "gts", "contact_email": "a@b.c"}
        self.assertIn('requires [acme] ca = "local" or "cert-manager"', validate(doc))
        doc["acme"] = {"ca": "local"}
        self.assertEqual(validate(doc), "")

class CloudDnsForwarding(unittest.TestCase):
    def test_internal_only(self):
        self.assertEqual(validate(internal_doc(cloud_dns_forwarding=True)), "")
        self.assertIn('cloud_dns_forwarding is only for ingress = "internal"',
                      validate(cm_doc(cloud_dns_forwarding=True)))
        self.assertIn("cloud_dns_forwarding must be true or false",
                      validate(internal_doc(cloud_dns_forwarding="yes")))

    def test_project(self):
        self.assertEqual(validate(internal_doc(cloud_dns_forwarding=True,
                                               cloud_dns_project="host-proj-1")), "")
        self.assertIn("cloud_dns_project must be a GCP project id",
                      validate(internal_doc(cloud_dns_forwarding=True, cloud_dns_project="X")))
        self.assertIn("cloud_dns_project is only for cloud_dns_forwarding = true",
                      validate(internal_doc(cloud_dns_project="host-proj-1")))

    def test_tfvars(self):
        cfg = config.Config(internal_doc(cloud_dns_forwarding=True,
                                         cloud_dns_project="host-proj-1"))
        v = gke.tfvars(cfg, FakeState({"gke": {"kms_suffix": "abc", "hold_start": "x"}}))
        self.assertEqual((v["zone"], v["cloud_dns_forwarding"], v["cloud_dns_project"]),
                         (cfg.zone, True, "host-proj-1"))
        v = gke.tfvars(config.Config(cm_doc()),
                       FakeState({"gke": {"kms_suffix": "abc", "hold_start": "x"}}))
        self.assertEqual((v["cloud_dns_forwarding"], v["cloud_dns_project"]), (False, ""))

class Render(unittest.TestCase):
    def r(self, doc):
        r = renderer(doc)
        self.addCleanup(shutil.rmtree, r.state.dir, True)
        return r

    def test_control_config(self):
        r = self.r(cm_doc({"duration_hours": 168, "renew_before_hours": 48,
                           "set_common_name": True}))
        files, _ = r.config_files(range(1))
        acme = toml(files, "control-0.toml")["acme"]
        self.assertEqual(acme, {"cert_manager": {
            "issuer_name": "corp-ca", "issuer_kind": "ClusterIssuer",
            "issuer_group": "cert-manager.io", "namespace": "boxd-certs",
            "set_common_name": True, "duration_hours": 168, "renew_before_hours": 48}})
        # No public CA's keys, so an older boxd-control refuses to start.
        self.assertNotIn("contact_email", acme)
        minimal = toml(self.r(cm_doc()).config_files(range(1))[0], "control-0.toml")["acme"]
        self.assertNotIn("duration_hours", minimal["cert_manager"])

    def test_rbac_lives_in_the_cert_namespace(self):
        r = self.r(cm_doc())
        objs = r.base_objects()
        sa = by_kind(objs, "ServiceAccount", "boxd-control")
        self.assertEqual(sa["metadata"]["namespace"], "boxd")
        ns = by_kind(objs, "Namespace", "boxd-certs")
        self.assertEqual(ns["metadata"]["labels"][kube_render.CERT_NS_LABEL], "true")
        self.assertEqual(ns["metadata"]["labels"]["boxd.sh/install"], "boxd")
        role = by_kind(objs, "Role", "boxd-control")
        binding = by_kind(objs, "RoleBinding", "boxd-control")
        self.assertEqual(role["metadata"]["namespace"], "boxd-certs")
        self.assertEqual(binding["metadata"]["namespace"], "boxd-certs")
        self.assertEqual(role["rules"], [
            {"apiGroups": ["cert-manager.io"], "resources": ["certificaterequests"],
             "verbs": ["get", "list", "create", "delete"]}])
        # Zero Secret and zero Certificate access anywhere.
        all_resources = [res for rule in role["rules"] for res in rule["resources"]]
        self.assertNotIn("secrets", all_resources)
        self.assertNotIn("certificates", all_resources)
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "boxd-control",
                                                "namespace": "boxd"}])
        self.assertEqual(binding["roleRef"]["kind"], "Role")
        # Nothing grants control anything in boxd's namespace or cluster-wide.
        for o in objs:
            if o["kind"] in ("Role", "RoleBinding"):
                self.assertNotEqual(o["metadata"]["namespace"], "boxd")
            if o["kind"] in ("ClusterRoleBinding",):
                self.assertNotIn("boxd-control", json.dumps(o["subjects"]))
        # The Namespace comes before what is in it (one server-side apply List).
        kinds = [o["kind"] for o in objs if o["metadata"].get("namespace") == "boxd-certs"
                 or o["metadata"]["name"] == "boxd-certs"]
        self.assertEqual(kinds, ["Namespace", "Role", "RoleBinding"])
        sts = by_kind(r.control_objects("h"), "StatefulSet", "boxd-control")
        self.assertEqual(sts["spec"]["template"]["spec"]["serviceAccountName"], "boxd-control")

    def test_same_namespace_does_not_duplicate_namespace_object(self):
        r = self.r(cm_doc({"issuer_kind": "Issuer", "cert_namespace": "boxd"}))
        objs = r.base_objects()
        namespaces = [o["metadata"]["name"] for o in objs if o["kind"] == "Namespace"]
        self.assertEqual(namespaces, ["boxd"])
        role = by_kind(objs, "Role", "boxd-control")
        self.assertEqual(role["metadata"]["namespace"], "boxd")
        self.assertEqual(role["rules"], [
            {"apiGroups": ["cert-manager.io"], "resources": ["certificaterequests"],
             "verbs": ["get", "list", "create", "delete"]}])

    def test_nothing_without_cert_manager(self):
        r = self.r(gke_doc())
        objs = r.base_objects()
        self.assertEqual([o for o in objs if o["kind"] in ("Role", "RoleBinding")], [])
        self.assertEqual([o for o in objs if o["kind"] == "Namespace"
                          and o["metadata"]["name"] != "boxd"], [])
        sts = by_kind(r.control_objects("h"), "StatefulSet", "boxd-control")
        self.assertNotIn("serviceAccountName", sts["spec"]["template"]["spec"])

    def test_dns_setup_with_and_without_the_forwarding_zone(self):
        tf = {**TF_OUT, "edges": [{"ip": "10.60.0.10"}, {"ip": "10.60.0.11"}]}
        r = renderer(internal_doc(), tf_out=tf)
        self.addCleanup(shutil.rmtree, r.state.dir, True)
        out = render.private_dns_setup(r.cfg, r)
        self.assertIn("Conditional forwarder", out)
        self.assertIn("35.199.192.0/19", out)
        tf = {**tf, "cloud_dns_zone": {"name": "mycluster-boxd", "project": "host-proj",
                                       "dns_name": f"{r.cfg.zone}."}}
        r2 = renderer(internal_doc(cloud_dns_forwarding=True), tf_out=tf)
        self.addCleanup(shutil.rmtree, r2.state.dir, True)
        out = render.private_dns_setup(r2.cfg, r2)
        self.assertIn("Cloud DNS forwarding zone mycluster-boxd (project host-proj)", out)
        self.assertIn("10.60.0.10, 10.60.0.11", out)
        # The VPN/interconnect note stays: a private zone serves only the VPCs it's bound to.
        self.assertIn("Clients off the VPC (VPN, interconnect) still need their DNS", out)
        self.assertIn("inbound server policy", out)

class Kube(unittest.TestCase):
    def setUp(self):
        self.fake = FakeKube()
        for p in (mock.patch.object(kube, "kubectl", self.fake),
                  mock.patch.object(kube.time, "sleep"),
                  mock.patch.object(kube, "log")):
            p.start()
            self.addCleanup(p.stop)

    def ready_issuer(self, ready="True", kind="clusterissuer", name="corp-ca"):
        self.fake.objects[(f"{kind}.cert-manager.io", name)] = {
            "status": {"conditions": [{"type": "Ready", "status": ready,
                                       "message": "Signing CA verified"}]}}

    def test_preflight_passes_with_the_crd_and_the_issuer(self):
        self.fake.missing_crds.add(kube.APPROVER_POLICY_CRD)
        self.ready_issuer()
        kube.cert_manager_preflight(config.Config(cm_doc()))
        logs = " ".join(str(c) for c in kube.log.call_args_list)
        self.assertIn("is Ready", logs)
        self.assertNotIn("approver-policy", logs)

    def test_preflight_notes_approver_policy_when_present(self):
        self.ready_issuer()
        kube.cert_manager_preflight(config.Config(cm_doc()))
        logs = " ".join(str(c) for c in kube.log.call_args_list)
        self.assertIn("approver-policy", logs)
        self.assertIn("system:serviceaccount:boxd:boxd-control", logs)

    def test_preflight_without_cert_manager(self):
        self.fake.missing_crds.add(kube.CERT_REQUEST_CRD)
        with self.assertRaisesRegex(InstallError, "install cert-manager"):
            kube.cert_manager_preflight(config.Config(cm_doc()))

    def test_preflight_without_the_issuer(self):
        with self.assertRaisesRegex(InstallError, "no ClusterIssuer 'corp-ca'"):
            kube.cert_manager_preflight(config.Config(cm_doc()))

    def test_a_namespaced_issuer_is_looked_for_in_the_cert_namespace(self):
        cfg = config.Config(cm_doc({"issuer_kind": "Issuer"}))
        with self.assertRaisesRegex(InstallError, "in the namespace boxd-certs"):
            kube.cert_manager_preflight(cfg)
        self.fake.ns_objects[("boxd-certs", "issuer.cert-manager.io", "corp-ca")] = {
            "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        kube.cert_manager_preflight(cfg)

    def test_an_issuer_not_ready_is_a_warning(self):
        self.ready_issuer(ready="False")
        kube.cert_manager_preflight(config.Config(cm_doc()))
        logs = " ".join(str(c) for c in kube.log.call_args_list)
        self.assertIn("warning: ClusterIssuer corp-ca is not Ready", logs)

    def test_an_external_issuer_kind(self):
        cfg = config.Config(cm_doc({"issuer_kind": "GoogleCASClusterIssuer",
                                    "issuer_group": "cas-issuer.jetstack.io"}))
        self.fake.objects[("googlecasclusterissuer.cas-issuer.jetstack.io", "corp-ca")] = {
            "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        kube.cert_manager_preflight(cfg)

    def test_apply_puts_the_cert_namespace_objects_in_a_call_of_their_own(self):
        import tempfile
        r = renderer(cm_doc())
        self.addCleanup(shutil.rmtree, r.state.dir, True)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        kube.apply(r.cfg, r.base_objects(), d, "base")
        self.assertEqual([ns for ns, _ in self.fake.applied], ["boxd", "boxd-certs"])
        first, second = (kinds for _, kinds in self.fake.applied)
        self.assertIn("Namespace", first)   # boxd-certs exists before its Role
        self.assertEqual(second, ["Role", "RoleBinding"])

    def managed(self, ns, kind, name, labels):
        self.fake.ns_objects[(ns, kind, name)] = {"metadata": {"name": name, "labels": labels}}

    def test_cleanup_takes_only_what_control_labelled(self):
        cfg = config.Config(gke_doc())
        ours = {"boxd.sh/managed-by": "boxd-control"}
        ours_cr = {**ours, "boxd.sh/zone": cfg.zone}
        other_cluster_cr = {**ours, "boxd.sh/zone": "other-cluster.example"}
        self.managed("boxd-certs", kube.CERT_REQUEST_CRD, "boxd-cert-a-1234", ours_cr)
        self.managed("boxd-certs", kube.CERT_REQUEST_CRD, "other-cluster-cr", other_cluster_cr)
        self.managed("boxd-certs", kube.CERTIFICATE_CRD, "boxd-cert-a", ours)
        self.managed("boxd-certs", "secrets", "boxd-cert-a", ours)
        self.managed("boxd-certs", "secrets", "corp-root", {})
        self.managed("boxd-certs", kube.CERTIFICATE_CRD, "theirs", {"app": "x"})
        kube.cert_manager_cleanup(cfg, ["boxd-certs"])
        self.assertEqual(sorted(k[2] for k in self.fake.ns_objects),
                         ["corp-root", "other-cluster-cr", "theirs"])
        logs = [str(c) for c in kube.log.call_args_list]
        self.assertEqual([ln for ln in logs if "cleanup" in ln],
                         ["call('cert-manager cleanup in boxd-certs: 1 "
                          "certificaterequests.cert-manager.io deleted')",
                          "call('cert-manager cleanup in boxd-certs: 1 "
                          "certificates.cert-manager.io deleted')",
                          "call('cert-manager cleanup in boxd-certs: 1 secrets deleted')"])
        kube.log.reset_mock()
        kube.cert_manager_cleanup(cfg, ["boxd-certs"])
        self.assertFalse(any("cleanup" in str(c) for c in kube.log.call_args_list),
                         "nothing deleted, nothing said")
        # Legacy Certificates go before their Secrets (cert-manager would make a Secret again).
        deletes = [c[1] for c, ns in self.fake.ns_calls if c[0] == "delete"]
        self.assertEqual(deletes[:3], [kube.CERT_REQUEST_CRD, kube.CERTIFICATE_CRD, "secrets"])

    def test_legacy_cleanup_keeps_live_certificaterequests(self):
        ours = {"boxd.sh/managed-by": "boxd-control"}
        self.managed("boxd-certs", kube.CERT_REQUEST_CRD, "boxd-cert-live-1", ours)
        self.managed("boxd-certs", kube.CERTIFICATE_CRD, "boxd-cert-old", ours)
        self.managed("boxd-certs", "secrets", "boxd-cert-old", ours)
        self.managed("boxd-certs", "secrets", "issuer-ca", {})
        kube.cert_manager_cleanup_legacy(config.Config(cm_doc()), ["boxd-certs"])
        self.assertEqual(sorted(k[2] for k in self.fake.ns_objects),
                         ["boxd-cert-live-1", "issuer-ca"])

    def test_cleanup_without_cert_manager_is_a_no_op(self):
        self.fake.missing_crds.update({kube.CERT_REQUEST_CRD, kube.CERTIFICATE_CRD})
        kube.cert_manager_cleanup(config.Config(gke_doc()), ["boxd-certs"])
        self.assertEqual(self.fake.ns_calls, [])

    def test_stale_cert_namespaces(self):
        st = FakeState({"gke": {"cert_namespace": "boxd-certs"}})
        self.assertEqual(kube.stale_cert_namespaces(config.Config(cm_doc()), st), [])
        self.assertEqual(kube.stale_cert_namespaces(
            config.Config(cm_doc({"cert_namespace": "pki"})), st), ["boxd-certs"])
        self.assertEqual(kube.stale_cert_namespaces(config.Config(gke_doc()), st),
                         ["boxd-certs", "boxd"])
        self.assertEqual(kube.stale_cert_namespaces(config.Config(gke_doc()), FakeState()), [])

    def test_prune_takes_the_role_when_the_cluster_leaves_cert_manager(self):
        labels = {"app.kubernetes.io/managed-by": "boxd-install", "boxd.sh/install": "boxd"}
        for kind in ("roles.rbac.authorization.k8s.io", "rolebindings.rbac.authorization.k8s.io"):
            self.managed("boxd-certs", kind, "boxd-control", labels)
        st = FakeState({"gke": {"cert_namespace": "boxd-certs"}})
        # Still on cert-manager: the rendered Role and RoleBinding stay.
        r = renderer(cm_doc())
        self.addCleanup(shutil.rmtree, r.state.dir, True)
        cfg = r.cfg
        self.assertEqual(kube.prune_namespaces(cfg, st), ["boxd", "boxd-certs"])
        self.assertEqual(kube.prune(cfg, r.base_objects(), kube.prune_namespaces(cfg, st)), [])
        # Left it: both go, the namespace stays.
        cfg = config.Config(gke_doc())
        deleted = kube.prune(cfg, [], kube.prune_namespaces(cfg, st))
        self.assertEqual(sorted(deleted), ["Role/boxd-control@boxd-certs",
                                           "RoleBinding/boxd-control@boxd-certs"])
        self.assertFalse(any(c[0] == "delete" and "namespace" in c[1]
                             for c, _ in self.fake.ns_calls))

    def test_teardown_cleans_the_cert_namespace_and_keeps_it(self):
        ours = {"boxd.sh/managed-by": "boxd-control"}
        install = {"app.kubernetes.io/managed-by": "boxd-install", "boxd.sh/install": "boxd"}
        self.managed("boxd-certs", kube.CERTIFICATE_CRD, "boxd-cert-a", ours)
        self.managed("boxd-certs", "secrets", "boxd-cert-a", ours)
        self.managed("boxd-certs", "roles.rbac.authorization.k8s.io", "boxd-control", install)
        self.managed("boxd-certs", "rolebindings.rbac.authorization.k8s.io", "boxd-control",
                     install)
        self.managed("boxd-certs", "issuer.cert-manager.io", "corp-ca", {})
        kube.teardown(config.Config(cm_doc()), FakeState({"gke": {"cert_namespace": "boxd-certs"}}))
        self.assertEqual(list(self.fake.ns_objects), [("boxd-certs", "issuer.cert-manager.io",
                                                       "corp-ca")])
        deleted_ns = [c for c in self.fake.calls if c[:2] == ["delete", "namespace"]]
        self.assertEqual([c[2] for c in deleted_ns], ["boxd"])

    def test_record_keeps_the_cert_namespace(self):
        st = FakeState({})
        gke.record(config.Config(cm_doc({"cert_namespace": "pki"})), st)
        self.assertEqual(st.data["gke"]["cert_namespace"], "pki")
        gke.record(config.Config(gke_doc()), st)
        self.assertNotIn("cert_namespace", st.data["gke"])

class Example(unittest.TestCase):
    def test_example_mentions_the_keys(self):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "examples", "gke", "cluster.toml")) as fh:
            text = fh.read()
        for key in ("cert-manager", "issuer_name", "cert_namespace", "set_common_name",
                    "cloud_dns_forwarding"):
            self.assertIn(key, text)


if __name__ == "__main__":
    unittest.main()
