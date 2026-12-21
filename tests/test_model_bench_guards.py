"""Unit tests for Model Bench guards (Fail-Closed GPU/War Thunder safety + prompt + extraction)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from crux.model_bench import build_blind_prompt, check_gpu_safe_for_ollama, extract_python_code


class TestModelBenchGuards(unittest.TestCase):
    def test_extract_python_code_prefers_python_fence(self) -> None:
        raw = "Here is the code:\n```python\nprint('hello')\n```\nDone."
        self.assertEqual(extract_python_code(raw), "print('hello')\n")

    def test_blind_prompts_never_leak_fault_plan_or_grader(self) -> None:
        for cond in ("minimal_ops", "harbor_spec"):
            p = build_blind_prompt(cond)
            for forbidden in ("lost_ack", "fail_before_commit", "test_outputs", "s3_lost"):
                self.assertNotIn(forbidden, p, f"{cond} leaked {forbidden}!")

    def test_war_thunder_guard_blocks_ollama_when_aces_active(self) -> None:
        class FakeProc:
            returncode = 0
            stdout = "1069771\n"

        with patch("crux.model_bench.subprocess.run", return_value=FakeProc()):
            safe, reason = check_gpu_safe_for_ollama()
            self.assertFalse(safe)
            self.assertIn("War Thunder", reason)

    def test_gpu_guard_fails_closed_when_pgrep_errors(self) -> None:
        """Astra P1 fix: pgrep errors MUST fail closed instead of silently proceeding."""
        with patch("crux.model_bench.subprocess.run", side_effect=OSError("pgrep missing")):
            safe, reason = check_gpu_safe_for_ollama()
            self.assertFalse(safe)
            self.assertIn("BLOCKED", reason)

        class BadRcProc:
            returncode = 2
            stdout = ""

        with patch("crux.model_bench.subprocess.run", return_value=BadRcProc()):
            safe, reason = check_gpu_safe_for_ollama()
            self.assertFalse(safe)
            self.assertIn("failed closed", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
