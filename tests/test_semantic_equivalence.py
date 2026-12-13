from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from decompiler import decompile_objects
from decompiler.structured import load_structured_objects
from disassembler.disassembler import parse_disassembly_file
from disassembler.structured import disassembly_to_dict


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "semantic_fixtures"
NODE = shutil.which("node")
FEATURE_CACHE_SUFFIXES = ("", "-10.2.154.26", "-11.3.244.8", "-12.4.254.21")
FIXTURE_MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())

OBSERVE_SCRIPT = r"""
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(0, "utf8");
const sandbox = {};
vm.createContext(sandbox);

async function observe() {
  try {
    vm.runInContext(source, sandbox, { timeout: 2000 });
    return { status: "ok", value: await sandbox.__semantic_result };
  } catch (error) {
    return {
      status: "throw",
      name: error && error.name,
      message: error && error.message,
    };
  }
}
observe().then(report => process.stdout.write(JSON.stringify(report)));
"""


def observe_javascript(source: str) -> dict[str, object]:
    if NODE is None:
        raise unittest.SkipTest("node is required for semantic equivalence tests")
    result = subprocess.run(
        [NODE, "-e", OBSERVE_SCRIPT],
        cwd=ROOT,
        input=source,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=5,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"node observer failed with {result.returncode}: {result.stderr}"
        )
    return json.loads(result.stdout)


def decompile_fixture(name: str) -> str:
    path = FIXTURES / f"{name}.jsc"
    record = FIXTURE_MANIFEST["artifacts"].get(path.name)
    if record:
        for file, expected in ((path, record["cache_sha256"]),
                               (FIXTURES / record["source"], record["source_sha256"])):
            if hashlib.sha256(file.read_bytes()).hexdigest() != expected:
                raise AssertionError(f"stale fixture: {file.name}; regenerate with tests/generate_semantic_fixtures.py")
    parsed = parse_disassembly_file(path, version=record["v8_version"] if record else None)
    document = disassembly_to_dict(parsed)
    return decompile_objects(
        load_structured_objects(document),
        runtime=True,
    )


class SemanticEquivalenceTests(unittest.TestCase):
    def assert_fixture_equivalent(self, name: str, cache_name: str | None = None) -> str:
        source = (FIXTURES / f"{name}.js").read_text(encoding="utf-8")
        recovered = decompile_fixture(cache_name or name)
        self.assertNotIn("// WARNING:", recovered)
        expected = observe_javascript(source)
        self.assertEqual(expected["status"], "ok", expected)
        self.assertIn("value", expected)
        self.assertEqual(
            json.dumps(observe_javascript(recovered)),
            json.dumps(expected),
            msg=f"semantic mismatch for {name}\n\n{recovered}",
        )
        return recovered

    def test_call_receiver_and_evaluation_order(self) -> None:
        for suffix in ("", "-10.2.154.26"):
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("call-order", "call-order" + suffix)

    def test_string_switch_routing_and_fallthrough(self) -> None:
        for suffix in ("", "-10.2.154.26"):
            with self.subTest(version=suffix):
                recovered = self.assert_fixture_equivalent("switch-routing", "switch-routing" + suffix)
                self.assertIn('case "new-item":', recovered)

    def test_property_reads_preserve_getters_and_order(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("property-effects", "property-effects" + suffix)

    def test_literal_content_is_not_register_traffic(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("literal-content", "literal-content" + suffix)

    def test_arithmetic_baseline(self) -> None:
        self.assert_fixture_equivalent("arithmetic")

    def test_numeric_conversion_and_updates(self) -> None:
        for cache in ("numeric-conversion", "numeric-conversion-10.2.154.26"):
            with self.subTest(cache=cache):
                self.assert_fixture_equivalent("numeric-conversion", cache)

    def test_conversion_and_empty_constructor_boundaries(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("conversion-boundaries", "conversion-boundaries" + suffix)

    def test_iterable_spread_protocol_and_copy_identity(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("iterable-spread", "iterable-spread" + suffix)

    def test_numeric_literals_and_sparse_arrays(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("numeric-literals", "numeric-literals" + suffix)

    def test_context_activation_and_closure_lifetimes(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("context-lifetimes", "context-lifetimes" + suffix)

    def test_exception_completions_and_nested_handlers(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("exception-completions", "exception-completions" + suffix)

    def test_async_completion_order_and_errors(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("async-flow", "async-flow" + suffix)

    def test_generator_resume_delegation_and_cleanup(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("generator-flow", "generator-flow" + suffix)

    def test_class_constructor_methods_and_accessors(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                self.assert_fixture_equivalent("class-members", "class-members" + suffix)

    def test_delete_property_modes_and_keys(self) -> None:
        for cache in ("delete-property", "delete-property-10.2.154.26"):
            with self.subTest(cache=cache):
                self.assert_fixture_equivalent("delete-property", cache)

    def test_short_circuit_evaluation(self) -> None:
        self.assert_fixture_equivalent("short-circuit")

    def test_branches_and_loop_transfers(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                recovered = self.assert_fixture_equivalent("control-flow", "control-flow" + suffix)
                # Both paths of the left disjunction share this right operand.
                self.assertEqual(recovered.count('"right-c"'), 1)

    def test_for_in_keys_and_iteration_effects(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                recovered = self.assert_fixture_equivalent("for-in", "for-in" + suffix)
                self.assertRegex(recovered, r"for \([^)]+ in [^)]+\)")

    def test_for_of_exit_values_and_iterator_close(self) -> None:
        for suffix in FEATURE_CACHE_SUFFIXES:
            with self.subTest(version=suffix):
                recovered = self.assert_fixture_equivalent("for-of", "for-of" + suffix)
                self.assertRegex(recovered, r"for \([^)]+ of [^)]+\)")

    def test_optional_chain_and_nullish_evaluation(self) -> None:
        self.assert_fixture_equivalent("optional-nullish")

    def test_default_rest_and_spread_arguments(self) -> None:
        self.assert_fixture_equivalent("default-rest-spread")

    def test_object_rest_and_spread_properties(self) -> None:
        for cache_name in (
            "object-rest-spread",
            "object-rest-spread-10.2.154.26",
            "object-rest-spread-11.3.244.8",
            "object-rest-spread-12.4.254.21",
        ):
            with self.subTest(cache=cache_name):
                self.assert_fixture_equivalent("object-rest-spread", cache_name)

    def test_literal_definition_order_and_function_kinds(self) -> None:
        self.assert_fixture_equivalent("literal-effects")

    def test_discarded_expression_statement_boundaries(self) -> None:
        for cache in ("expression-statements", "expression-statements-10.2.154.26"):
            with self.subTest(cache=cache):
                self.assert_fixture_equivalent("expression-statements", cache)

    def test_object_methods_and_computed_accessors(self) -> None:
        for cache in ("object-members", "object-members-10.2.154.26"):
            with self.subTest(cache=cache):
                self.assert_fixture_equivalent("object-members", cache)

    def test_object_syntax_is_recovered_without_runtime_helpers(self) -> None:
        parsed = parse_disassembly_file(FIXTURES / "object-rest-spread.jsc")
        recovered = decompile_objects(load_structured_objects(disassembly_to_dict(parsed)))
        self.assertIn("get alphaValue() {", recovered)
        self.assertIn("...r6 } = r2", recovered)
        self.assertIn("[r0](arg0) {", recovered)
        for noise in ("ACCU", "ToName(", "define_literal_property(", "CopyDataProperties", "HOLE", "pushContext("):
            self.assertNotIn(noise, recovered)
        self.assertEqual(observe_javascript(recovered), observe_javascript((FIXTURES / "object-rest-spread.js").read_text()))

    def test_try_catch_finally_completion(self) -> None:
        self.assert_fixture_equivalent("try-finally")
        recovered = decompile_fixture("try-finally")
        self.assertIn("  } catch (error) {", recovered)
        self.assertIn("  } finally {", recovered)
        self.assertNotIn("  try {\n    try {", recovered)

    def test_try_catch_completion(self) -> None:
        self.assert_fixture_equivalent("try-catch")

    def test_closure_state_and_shadowing(self) -> None:
        self.assert_fixture_equivalent("closures")

    def test_context_depth_and_shadowing(self) -> None:
        self.assert_fixture_equivalent("context-depth")

    def test_lexical_initialization_and_closure_tdz(self) -> None:
        for cache_name in (
            "lexical-initialization", "lexical-initialization-10.2.154.26",
            "lexical-initialization-11.3.244.8", "lexical-initialization-12.4.254.21",
        ):
            with self.subTest(cache=cache_name):
                self.assert_fixture_equivalent("lexical-initialization", cache_name)

    def test_context_binding_provenance_is_explicit(self) -> None:
        recovered = decompile_fixture("context-depth")
        self.assertIn(
            "Captures: outerBias <- runContextDepth slot=2 defined@21, "
            "value <- middle slot=2 defined@18",
            recovered,
        )
        self.assertIn("function middle(arg0)", recovered)
        self.assertIn("let value = HOLE;", recovered)


if __name__ == "__main__":
    unittest.main()
