"""Run with FASTGMAD=/path/to/fastgmad python3 -B tests/test_workshop.py."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/workshop"))
import beta

WORKFLOW = (ROOT / ".github/workflows/publish-workshop.yml").read_text()


def script(step):
    block = WORKFLOW.split("      - name: " + step + "\n")[1].split("\n      - name:")[0]
    return block.split("        run: |\n")[1]


class Packing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addon = self.root / "addon"
        self.gma = self.root / "addon.gma"
        self.meta = dict(title="Test", type="tool", tags=["build"], ignore=["*.git*", "*.md"])
        self.write("lua/test.lua", "print(1)")

    def write(self, path, text, folder="addon"):
        file = self.root / folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def pack(self, merged=False, tardis=False):
        self.write("addon.json", json.dumps(self.meta, sort_keys=True))
        folder = self.addon
        if merged:
            folder = self.root / "merged"
            merge = script("Pack the addon into a .gma").split("          else")[0] + "\nfi"
            subprocess.run(["bash", "-ec", merge.replace("/tmp/content", str(folder))],
                           cwd=self.root, env=dict(os.environ, MERGE_REPO="example", CONTENT_FOLDER="."), check=True)
        subprocess.run([os.environ["FASTGMAD"], "create", "-folder", ".", "-out", self.gma],
                       cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
        before = self.gma.read_bytes()
        result = beta.fingerprint(self.gma, tardis)
        self.assertEqual(before, self.gma.read_bytes())
        return result

    def test_noop_metadata_and_assets(self):
        a = self.pack()
        data = bytearray(self.gma.read_bytes())
        data[13] ^= 1
        self.gma.write_bytes(data)
        self.assertEqual(a, beta.fingerprint(self.gma))
        self.write(".github/workflows/ci.yml", "workflow")
        self.write("README.md", "ignored")
        self.meta["ignore"].append("unused/*")
        self.assertEqual(a, self.pack())
        self.write("materials/icon.vmt", "asset")
        b = self.pack()
        self.assertNotEqual(a, b)
        self.write("materials/icon.vmt", "changed")
        self.assertNotEqual(b, self.pack())
        self.meta["ignore"].append("materials/*")
        self.assertEqual(a, self.pack())
        for key, value in [("type", "vehicle"), ("title", "other"), ("tags", ["fun"])]:
            old = self.meta[key]
            self.meta[key] = value
            self.assertNotEqual(a, self.pack())
            self.meta[key] = old
        (self.addon / "lua/test.lua").rename(self.addon / "lua/other.lua")
        self.assertNotEqual(a, self.pack())

    def test_order_and_json_format(self):
        import struct

        def digest(entries, metadata):
            header = b"GMAD\x03" + bytes(17) + b"Test\0" + metadata + bytes(2) + struct.pack("<I", 1)
            index = b"".join(struct.pack("<I", i) + path + b"\0" + struct.pack("<QI", len(data), 0)
                             for i, (path, data) in enumerate(entries, 1))
            self.gma.write_bytes(header + index + bytes(4) + b"".join(data for _, data in entries))
            return beta.fingerprint(self.gma)

        files = [(b"lua/a.lua", b"a"), (b"lua/b.lua", b"bbb")]
        self.assertEqual(digest(files, b'{"title":"Test","type":"tool"}'),
                         digest(files[::-1], b'{ "type": "tool", "title": "Test" }'))

    def test_stamp(self):
        def stamp(version=1, channel="beta", count=2, sha="abcd123"):
            self.write(beta.VERSION_FILE, f'    Major = {version},\n    Channel = "{channel}",\n'
                       f'    Commits = {count},\n    Sha = "{sha}"\n')
            return self.pack(tardis=True)
        a = stamp()
        self.assertEqual(a, stamp(count=100, sha="fedcba98"))
        self.assertNotEqual(a, beta.fingerprint(self.gma))
        self.assertNotEqual(a, stamp(version=2))
        self.assertNotEqual(a, stamp(channel="release"))

    def test_doors_wins(self):
        self.write("lua/wp.lua", "a", "merge")
        self.write("lua/test.lua", "hidden", "merge")
        a = self.pack(True)
        self.write("lua/test.lua", "still hidden", "merge")
        self.assertEqual(a, self.pack(True))
        self.write("lua/wp.lua", "b", "merge")
        self.assertNotEqual(a, self.pack(True))


class Receipts(unittest.TestCase):
    def setUp(self):
        self.repo = "AmyJeanes/Doors"
        self.env = dict(GITHUB_REPOSITORY=self.repo, WORKSHOP_ID="42", GITHUB_EVENT_NAME="push",
                        GITHUB_REF="refs/heads/main", FORCE="false", MERGE_REPO="AmyJeanes/world-portals",
                        GITHUB_RUN_ID="12", GITHUB_RUN_ATTEMPT="1")
        self.artifacts = []
        self.responses = {}
        self.checked = {"addon": "abc", "merge": "abc"}
        self.passed = True
        for mock in [patch.object(beta, "api", self.api),
                     patch.object(subprocess, "check_output", lambda cmd, **kw: self.checked[cmd[2]])]:
            mock.start()
            self.addCleanup(mock.stop)

    def api(self, url):
        if "artifacts?" in url:
            start = (int(url.split("=")[-1]) - 1) * 100
            return {"artifacts": self.artifacts[start:start+100]}
        if "git/ref" in url:
            return {"object": {"sha": "abc"}}
        if "ci.yml/runs?" in url:
            return {"workflow_runs": [{"id": 5}]}
        if url.endswith("/jobs"):
            return {"jobs": [dict(name=n, conclusion="success" if self.passed else "failure")
                             for n in ["GLua Check", "Typing Check"]]}
        return self.responses[url]

    def decide(self, letter):
        with patch.object(beta, "fingerprint", return_value=letter * 64):
            digest = beta.evaluate(self.env, "archive")
            return beta.receipt(self.env, digest) if digest else None

    def save(self, receipt, path=".github/workflows/ci.yml"):
        idx = len(self.artifacts) + 1
        run, attempt = receipt["run_id"], receipt["run_attempt"]
        source = dict(id=run, head_branch="main", head_sha="abc")
        self.artifacts.append(dict(name=f"workshop-beta-42-{run}-{attempt}", id=idx,
                                   workflow_run=source, created_at=str(idx), expired=False, size_in_bytes=250))
        base = f"repos/{self.repo}/actions"
        repo = dict(full_name=self.repo)
        self.responses[f"{base}/runs/{run}/attempts/{attempt}"] = dict(
            **source, path=path, event="workflow_dispatch", repository=repo, head_repository=repo,
            referenced_workflows=[dict(path=beta.PUBLISHER + "a"*40, sha="a"*40)], run_attempt=attempt)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("receipt.json", json.dumps(receipt))
        self.responses[f"{base}/artifacts/{idx}/zip"] = buf.getvalue()

    def test_duplicate_rollback_expiry_and_force(self):
        self.save(self.decide("a"))
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ID="10", GITHUB_RUN_ATTEMPT="2")
        self.assertIsNone(self.decide("a"))
        self.save(self.decide("b"))
        self.assertTrue(self.decide("a"))
        self.assertIsNone(self.decide("b"))
        self.env["FORCE"] = "true"
        self.assertTrue(self.decide("b"))
        self.env["FORCE"] = "false"
        self.artifacts[-1]["expired"] = True
        self.assertTrue(self.decide("a"))
        self.assertTrue(self.decide("b"))

    def test_provenance_and_pagination(self):
        self.save(self.decide("a"))
        self.env["GITHUB_RUN_ID"] = "13"
        self.save(self.decide("b"), ".github/workflows/unrelated.yml")
        self.artifacts[:0] = [dict(name="unrelated")] * 100
        self.assertIsNone(self.decide("a"))
        self.artifacts[-1]["workflow_run"]["head_branch"] = "other"
        self.assertTrue(self.decide("b"))
        self.artifacts[-2]["size_in_bytes"] = 100000
        self.assertTrue(self.decide("a"))

    def test_untrusted_or_incompatible(self):
        receipt = self.decide("a")
        self.save(receipt)
        run = self.responses[f"repos/{self.repo}/actions/runs/12/attempts/1"]
        for change in [dict(event="pull_request"), dict(head_branch="other"),
                       dict(referenced_workflows=[]), dict(head_repository=None)]:
            with patch.dict(run, change):
                self.assertTrue(self.decide("a"))
        self.save(dict(receipt, schema=0))
        self.assertTrue(self.decide("a"))
        self.responses[f"repos/{self.repo}/actions/artifacts/2/zip"] = b"corrupt"
        self.assertTrue(self.decide("a"))

    def test_stale_or_unchecked(self):
        self.checked["addon"] = "old"
        self.assertIsNone(self.decide("a"))
        self.checked = {"addon": "abc", "merge": "abc"}
        self.checked["merge"] = "old"
        self.env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        self.assertIsNone(self.decide("a"))
        self.checked["merge"] = "abc"
        self.passed = False
        self.assertIsNone(self.decide("a"))
        self.env.update(GITHUB_EVENT_NAME="workflow_dispatch", FORCE="true")
        self.assertTrue(self.decide("a"))

    def test_failed_upload_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steam = root / "Steam/steamcmd.sh"
            steam.parent.mkdir()
            steam.write_text('#!/bin/bash\n[[ "$*" != *workshop_build_item* ]]\n')
            steam.chmod(0o700)
            (root / "addon").mkdir()
            (root / "changenote.txt").touch()
            output = root / "output"
            output.touch()
            env = dict(HOME=tmp, STEAM_USERNAME="test", STEAM_PASSWORD="test", MFA="false",
                       WORKSHOP_ID="42", GITHUB_OUTPUT=str(output))
            upload = script("Publish to Steam Workshop").replace("/tmp/", tmp+"/")
            result = subprocess.run(["bash", "-e", "-c", upload], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((root / "addon/addon.vdf").exists())
            self.assertEqual("", output.read_text())
            steam.write_text("#!/bin/bash\nexit 0\n")
            subprocess.run(["bash", "-e", "-c", upload], env=env, check=True)
            self.assertEqual("uploaded=true\n", output.read_text())
            output.write_text("")
            subprocess.run(["bash", "-e", "-c", upload], env=dict(env, DRY_RUN="true"), check=True)
            self.assertEqual("", output.read_text())
            self.assertIn("steps.upload.outputs.uploaded == 'true'", WORKFLOW.split("id: receipt")[1].split("env:")[0])
            self.assertIn("if: steps.receipt.outcome == 'success'", WORKFLOW)
            write = WORKFLOW.split("id: receipt")[1].split("        run: ")[1].splitlines()[0]
            broken = subprocess.run(["bash", "-ec", write], capture_output=True,
                                    env=dict(RUNNER_TEMP=str(root / "missing")))
            self.assertNotEqual(broken.returncode, 0)
            (root / "tools").symlink_to(ROOT)
            subprocess.run(["bash", "-ec", write], cwd=root, check=True,
                           env=dict(self.env, RUNNER_TEMP=tmp, FINGERPRINT="a"*64))
            self.assertEqual(json.loads((root / "receipt.json").read_text()), self.decide("a"))
            failure = subprocess.run(["bash", "-c", script("Report missing beta receipt")], capture_output=True)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn(b"Steam upload succeeded", failure.stdout)


if __name__ == "__main__":
    unittest.main()
