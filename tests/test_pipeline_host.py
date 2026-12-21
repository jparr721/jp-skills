from pathlib import Path
import unittest


class PipelineHostTests(unittest.TestCase):
    def test_pipeline_and_shared_policy_keep_the_current_harness(self):
        pipeline = Path(__file__).resolve().parents[1] / "skills/jp-pipeline"
        for path in ("SKILL.md", "references/workflow-policy.md"):
            with self.subTest(path=path):
                prompt = (pipeline / path).read_text()
                self.assertIn("current harness", prompt)
                self.assertIn("native", prompt)
                self.assertNotRegex(prompt, r"omp --|(?:claude-)?bounded-entry\.ts|via `hub`")
