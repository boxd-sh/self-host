"""The node's own copy of the assets bundle (ansible.node_assets_vars and
boxd-common's boxd-assets-unpack.py). Run: python3 -m unittest discover -s tests"""
import _isolation  # noqa: F401  (first: the tests never read the real customer defaults)
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from boxd_installer import ansible, config

ROOT = os.path.join(os.path.dirname(__file__), "..")
UNPACK = os.path.join(ROOT, "ansible", "roles", "boxd-common", "files", "boxd-assets-unpack.py")
SHA = "a" * 40

def open_text(path):
    with open(path) as fh:
        return fh.read()

class NodeAssetsVars(unittest.TestCase):
    def test_hashes_only_for_dirs_boxd_copy_ships(self):
        files = {"bin/boxd-worker": "h1", "kernel/k.deb": "h2", "cli/boxd-linux-amd64": "h3",
                 "automations/registry.tar.gz": "h4", "console/index.html": "h5"}
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "MANIFEST.json"), "w") as fh:
                json.dump({"files": files}, fh)
            cfg = mock.Mock(spec=config.Config, assets_version=SHA)
            with mock.patch.dict(os.environ, {"BOXD_PRODUCT_LICENSE": "0" * 64}):
                got = ansible.node_assets_vars(cfg, root)
        self.assertEqual(got["boxd_assets_sha"], SHA)
        self.assertTrue(got["boxd_assets_url"].endswith(f"/{'0' * 64}/boxd-assets-{SHA}.zip"))
        self.assertEqual(got["boxd_asset_hashes"],
                         {k: v for k, v in files.items() if not k.startswith("console/")})

class Unpack(unittest.TestCase):
    def bundle(self, root, tamper=False):
        """ROOT/SHA.zip + ROOT/SHA.hashes.json for a two-file bundle."""
        files = {"bin/boxd-worker": (b"worker", 0o755), "kernel/k.deb": (b"kernel", 0o644)}
        with zipfile.ZipFile(os.path.join(root, SHA + ".zip"), "w") as zf:
            for rel, (data, mode) in files.items():
                info = zipfile.ZipInfo("boxd-assets/" + rel)
                info.external_attr = mode << 16
                zf.writestr(info, data + (b"!" if tamper and rel == "kernel/k.deb" else b""))
        with open(os.path.join(root, SHA + ".hashes.json"), "w") as fh:
            json.dump({rel: hashlib.sha256(d).hexdigest() for rel, (d, _) in files.items()}, fh)

    def unpack(self, root):
        return subprocess.run([sys.executable, UNPACK, root, SHA], capture_output=True, text=True)

    def test_unpacks_keeps_modes_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "b" * 40))  # an older version
            self.bundle(root)
            self.assertEqual(self.unpack(root).returncode, 0)
            self.assertEqual(sorted(os.listdir(root)), [SHA])
            dest = os.path.join(root, SHA)
            self.assertTrue(os.path.exists(os.path.join(dest, ".verified")))
            self.assertEqual(os.stat(os.path.join(dest, "bin/boxd-worker")).st_mode & 0o777, 0o755)
            with open(os.path.join(dest, "kernel/k.deb"), "rb") as fh:
                self.assertEqual(fh.read(), b"kernel")

    def test_checksum_mismatch_fails_unverified(self):
        with tempfile.TemporaryDirectory() as root:
            self.bundle(root, tamper=True)
            res = self.unpack(root)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("checksum mismatch on kernel/k.deb", res.stderr)
            self.assertFalse(os.path.exists(os.path.join(root, SHA, ".verified")))

class RepeatApply(unittest.TestCase):
    """An apply with nothing new changes no file, so no service restarts."""

    def tasks(self):
        """(file, name, text) of every task in the roles."""
        for path in glob.glob(os.path.join(ROOT, "ansible", "roles", "*", "tasks", "*.yml")):
            with open(path) as fh:
                for block in re.split(r"(?m)^ *- name: ", fh.read())[1:]:
                    name, _, text = block.partition("\n")
                    yield os.path.relpath(path, ROOT), name.strip('"'), text

    def test_a_kept_mode_is_never_set_again(self):
        """`mode: preserve` plus a `file` task on the same path: each undoes the
        other's mode, and both report a change on every apply."""
        kept, set_by_file = {}, set()
        for path, name, text in self.tasks():
            target = re.search(r'(?m)^ *(?:dest|path): "?([^"\n]+)"?$', text)
            if not target:
                continue
            if re.search(r"(?m)^ *mode: preserve$", text):
                kept[target[1]] = f"{path}: {name}"
            elif re.search(r"(?m)^ *file:$", text) and re.search(r"(?m)^ *mode: ", text):
                set_by_file.add(target[1])
        self.assertTrue(kept)
        self.assertEqual({t: where for t, where in kept.items() if t in set_by_file}, {})

    def test_binaries_from_the_bundle_have_a_fixed_mode(self):
        """The bundle's modes come from the build machine's umask."""
        loose = [f"{path}: {name}" for path, name, text in self.tasks()
                 if "boxd_copy:" in text and re.search(r'dest: "?/usr/local/bin/', text)
                 and 'mode: "0755"' not in text]
        self.assertEqual(loose, [])

class Reboot(unittest.TestCase):
    def test_runtime_directories_come_back(self):
        """/run is empty after a boot, and boxd-control can't create its socket's
        directory: every /run directory the roles make is in a tmpfiles.d file too."""
        with open(os.path.join(ROOT, "ansible", "roles", "boxd-common", "tasks", "main.yml")) as fh:
            text = fh.read()
        made = set(re.findall(r'(?m)^ +- "(\{\{ boxd_run_dir \}\}[^"]*)"$', text))
        self.assertIn("{{ boxd_run_dir }}", made)
        self.assertIn("dest: /etc/tmpfiles.d/boxd-run.conf", text)
        at_boot = set(re.findall(r"(?m)^ +d (\{\{ boxd_run_dir \}\}\S*) 0755 "
                                 r"\{\{ boxd_user \}\} \{\{ boxd_group \}\} -$", text))
        self.assertEqual(at_boot, made)

    def test_a_proxys_firewall_rule_comes_back(self):
        """Nothing on a proxy node saves iptables rules, so each one its tasks
        add has a service that adds it at boot."""
        d = os.path.join(ROOT, "ansible", "roles", "boxd-proxy", "tasks")
        text = "".join(open_text(os.path.join(d, f)) for f in sorted(os.listdir(d)))
        ports = re.findall(r'(?m)^ +iptables:\n(?: {4,}.*\n)*? +destination_port: "(\d+)"', text)
        self.assertEqual(ports, ["6081"])
        for port in ports:
            self.assertRegex(text, rf"ExecStart=.*--dport {port} -j ACCEPT")

if __name__ == "__main__":
    unittest.main()
