"""GitHub Actions supply-chain pins: every uses: is a full commit SHA.

The publish workflow previously pinned actions/download-artifact to the
vulnerable v4 commit d3f86a10 (GHSA-cxww-7g56-2vh6); every action reference
must stay pinned to a 40-hex commit SHA so a moving tag cannot change what
runs in CI.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([A-Za-z0-9_./-]+)")
SHA = re.compile(r"^[0-9a-f]{40}$")
VULNERABLE_DOWNLOAD_ARTIFACT = "d3f86a106a0bac45b974a628896c90dbdf5c8093"


def workflow_files():
    files = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    files += sorted((ROOT / ".github" / "actions").glob("*/action.yml"))
    return files


class TestWorkflowPins(unittest.TestCase):
    def test_every_action_is_pinned_to_a_full_commit_sha(self):
        unpinned = []
        for path in workflow_files():
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                match = USES.match(line)
                if match and not SHA.match(match.group(2)):
                    unpinned.append(f"{path.relative_to(ROOT)}:{lineno}: {match.group(0).strip()}")
        self.assertEqual(unpinned, [])

    def test_publish_workflow_does_not_pin_the_vulnerable_download_artifact_commit(self):
        publish = (ROOT / ".github" / "workflows" / "publish-pypi.yml").read_text()
        self.assertNotIn(VULNERABLE_DOWNLOAD_ARTIFACT, publish)
        self.assertRegex(publish, r"actions/download-artifact@[0-9a-f]{40}")


if __name__ == "__main__":
    unittest.main()
