"""Вывод тестов скрыт при успехе и доступен при настоящем падении или явной отладке."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import logging
import sys
import unittest

from run_tests import run_suite


class TestRunnerOutputTests(unittest.TestCase):
    def run_example(self, *, failure=None, verbose=False, show_output=False):
        stdout, stderr = StringIO(), StringIO()
        logger = logging.Logger("test-output-fixture", level=logging.WARNING)

        def noisy_example():
            print("fixture stdout")
            print("fixture stderr", file=sys.stderr)
            logger.warning("fixture warning")
            parser = argparse.ArgumentParser(prog="fixture-worker")
            with self.assertRaises(SystemExit) as exit_info:
                parser.parse_args(["--invalid-fixture-option"])
            self.assertEqual(exit_info.exception.code, 2)
            if failure is not None:
                raise failure("fixture failure details")

        suite = unittest.TestSuite([unittest.FunctionTestCase(noisy_example)])
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = run_suite(suite, verbose=verbose, show_output=show_output)
            self.assertIs(sys.stdout, stdout)
            self.assertIs(sys.stderr, stderr)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_passing_test_hides_prints_logging_and_expected_argument_errors(self):
        result, stdout, stderr = self.run_example()
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(stdout, "")
        self.assertIn("OK", stderr)
        for value in ("fixture stdout", "fixture stderr", "fixture warning", "unrecognized arguments"):
            self.assertNotIn(value, stderr)

    def test_failures_and_errors_preserve_traceback_and_captured_output(self):
        for failure in (AssertionError, RuntimeError):
            with self.subTest(failure=failure.__name__):
                result, stdout, stderr = self.run_example(failure=failure)
                self.assertFalse(result.wasSuccessful())
                self.assertEqual(len(result.failures) + len(result.errors), 1)
                self.assertIn("FAILED", stderr)
                self.assertIn("Traceback", stderr)
                self.assertIn("fixture failure details", stderr)
                self.assertIn("fixture stdout", stderr)
                self.assertIn("fixture stderr", stderr)
                self.assertIn("fixture warning", stderr)
                self.assertIn("unrecognized arguments", stderr)

    def test_show_output_keeps_successful_output_visible(self):
        result, stdout, stderr = self.run_example(show_output=True)
        self.assertTrue(result.wasSuccessful())
        self.assertIn("fixture stdout", stdout)
        self.assertIn("fixture stderr", stderr)
        self.assertIn("fixture warning", stderr)
        self.assertIn("unrecognized arguments", stderr)

    def test_verbose_mode_keeps_test_names_without_successful_noise(self):
        result, stdout, stderr = self.run_example(verbose=True)
        self.assertTrue(result.wasSuccessful())
        self.assertIn("noisy_example", stderr)
        self.assertIn("ok", stderr)
        self.assertNotIn("fixture stdout", stdout + stderr)
        self.assertNotIn("fixture warning", stdout + stderr)
