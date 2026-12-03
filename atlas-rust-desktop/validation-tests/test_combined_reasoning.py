"""Guards two local features that must survive the merge with integration.

1. The chat page reads a reasoning delta under both server field names
   (`reasoning_content`, and `reasoning` as OpenRouter and DeepSeek name it).
2. The model's own reasoning is labelled "TRUE REASONING".
"""
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


class CombinedReasoningTests(unittest.TestCase):
    def test_every_stream_reader_accepts_both_reasoning_field_names(self):
        # The chat reader and the stage reader both take either name, and neither takes only the first.
        both = re.findall(r"const rd = dl\.reasoning_content \|\| dl\.reasoning;", PAGE)
        self.assertEqual(len(both), 2)
        self.assertEqual(len(re.findall(r"work\.reason\(rd\)", PAGE)), 2)
        self.assertNotIn("work.reason(dl.reasoning_content)", PAGE)

    def test_reasoning_row_is_labelled_true_reasoning(self):
        row = re.search(r"function ahReasoningRowHtml\(.*?\n}", PAGE, re.S).group(0)
        self.assertIn('<span class="ah-action">TRUE REASONING</span>', row)


if __name__ == "__main__":
    unittest.main()
