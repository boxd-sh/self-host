"""[worker] spawn_concurrency, respawn_concurrency and warm_slots (BOX-971): boxd's
ranges checked by validate, the keys passed to worker.toml, and a worker restart
that replaces the warm pool. Run: python3 -m unittest discover -s tests"""
import _isolation  # noqa: F401  (first: the tests never read the real customer defaults)
import os
import re
import unittest

from test_machine_sizes import ROOT, aws_doc, validate
from test_worker_ksm_swap import renderer, worker_doc, worker_tomls

HANDLERS = os.path.join(ROOT, "ansible", "roles", "boxd-worker", "handlers", "main.yml")
TASKS = os.path.join(ROOT, "ansible", "roles", "boxd-worker", "tasks", "main.yml")

class Validation(unittest.TestCase):
    def test_boxd_ranges(self):
        for key in ("spawn_concurrency", "respawn_concurrency"):
            for ok in (1, 16, 64):
                self.assertEqual(validate(worker_doc(**{key: ok})), "", (key, ok))
            for bad in (0, 65, -1, "16", 16.0, True):
                self.assertIn(f"[worker].{key} must be a whole number from 1 to 64",
                              validate(worker_doc(**{key: bad})), (key, bad))

    def test_warm_slots(self):
        for ok in (0, 2, 24):
            self.assertEqual(validate(worker_doc(warm_slots=ok)), "", ok)
        for bad in (-1, "2", 2.5, True):
            self.assertIn("[worker].warm_slots must be a whole number, 0 or more",
                          validate(worker_doc(warm_slots=bad)), bad)

    def test_warm_slots_per_node(self):
        doc = aws_doc()
        worker = next(n for n in doc["nodes"] if "worker" in n["roles"])
        worker["warm_slots"] = 12
        self.assertEqual(validate(doc), "")
        worker["warm_slots"] = "12"
        self.assertIn(f"{worker['name']}: warm_slots must be a whole number, 0 or more",
                      validate(doc))

class Render(unittest.TestCase):
    def test_passed_to_boxd_worker(self):
        doc = worker_doc(spawn_concurrency=32, respawn_concurrency=4, warm_slots=24)
        for worker in worker_tomls(renderer(doc)):
            self.assertEqual((worker["spawn_concurrency"], worker["respawn_concurrency"],
                              worker["warm_slots"]), (32, 4, 24))

    def test_absent_is_boxds_default(self):
        for worker in worker_tomls(renderer(aws_doc())):
            self.assertNotIn("spawn_concurrency", worker)
            self.assertNotIn("respawn_concurrency", worker)

def handlers() -> list[dict]:
    """The worker role's handlers as written: name, listen, and the text of each."""
    with open(HANDLERS) as fh:
        text = fh.read()
    out = []
    for block in re.split(r"(?m)^(?=- name: )", text)[1:]:
        name = re.match(r"- name: (.*)", block).group(1).strip()
        listen = re.search(r"(?m)^  listen: (.*)$", block)
        out.append({"name": name, "listen": listen and listen.group(1).strip(), "text": block})
    return out

class PoolRecycle(unittest.TestCase):
    """A worker restart retires the pool supervisor first: KillMode=process leaves
    it running otherwise, and the restarted worker would reuse the old pool."""

    def restart(self) -> list[dict]:
        return [h for h in handlers()
                if h["name"] == "restart boxd service" or h["listen"] == "restart boxd service"]

    def test_the_pool_goes_right_before_the_restart(self):
        names = [h["name"] for h in self.restart()]
        self.assertEqual(names, ["retire the warm pool", "restart boxd-worker"])
        all_names = [h["name"] for h in handlers()]
        i = all_names.index("retire the warm pool")
        self.assertEqual(all_names[i + 1], "restart boxd-worker")

    def test_only_the_supervisor_anchored(self):
        retire = self.restart()[0]["text"]
        # boxd's recycle-pool.sh pattern: anchored, so it matches the supervisor's command
        # line only, never a boxd-vmm (a machine) and never a shell that mentions the path.
        self.assertIn("command: pkill -f '^/usr/local/bin/boxd-vmm-pool'", retire)
        self.assertNotRegex(retire, r"pkill[^\n]*boxd-vmm'")
        pattern = re.compile(r"^/usr/local/bin/boxd-vmm-pool")
        self.assertTrue(pattern.search("/usr/local/bin/boxd-vmm-pool --socket /run/boxd/pool.sock"))
        for other in ("/usr/local/bin/boxd-vmm --vm-id x", "bash -c pkill -f /usr/local/bin/boxd-vmm-pool",
                      "/usr/local/bin/boxd-worker --config=/etc/boxd/worker.toml"):
            self.assertIsNone(pattern.search(other), other)

    def test_no_pool_running_is_fine(self):
        retire = self.restart()[0]["text"]
        self.assertIn("failed_when: boxd_pool_retired.rc not in [0, 1]", retire)

    def test_the_binaries_restart_the_worker(self):
        with open(TASKS) as fh:
            tasks = fh.read()
        for name in ("Copy boxd-vmm-pool", "Copy boxd-vmm"):
            block = tasks[tasks.index(f"- name: {name}\n"):]
            block = block[:block.index("\n- name:")]
            self.assertIn("notify: restart boxd service", block, name)

if __name__ == "__main__":
    unittest.main()
