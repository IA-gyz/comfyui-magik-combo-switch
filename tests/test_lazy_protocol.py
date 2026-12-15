"""Lazy-evaluation protocol tests for comfyui-magik-combo-switch (MagikComboSwitch).

Exercises the pack's real backend code against the REAL ComfyUI execution
engine. Dev environment only — never run against production ComfyUI:

  - comfy_execution.graph.DynamicPrompt / ExecutionList / NodeInputError
  - execution.get_input_data / _async_map_node_over_list /
    resolve_map_node_over_list_results
  - ExecutionList.make_input_strong_link

The lazy block of map_node_over_list (the
"get_input_data -> check_lazy_status -> filter -> make_input_strong_link"
sequence) is replicated here except for its three-line filter:

    required_inputs = [x for x in required_inputs if isinstance(x, str) and (
        x not in input_data_all or x in missing_keys)]

ExecutionList is built via __new__ + field injection, the same construction
pattern ComfyUI's own tests-unit/execution_test/test_execution_list.py uses.
Cached-link values use the post-merge_result_data shape (per-socket batch
lists, e.g. [[222]]), matching CacheEntry.outputs in execution.py.

Requires torch and an isolated ComfyUI checkout (COMFYUI_ROOT env var
overrides the .dev-comfyui default):

    .dev-comfyui/dev-venv/bin/python -m unittest discover \
        -s comfyui-magik-combo-switch/tests -v

Covers: pack registration/schema, lazy selection (only the branch selected by
`switch` is requested and its upstream scheduled), unconnected selected
branches degrading to a None output instead of NodeInputError (regression
tests for the check_lazy_status `name in kwargs` fix), pairs exceeding the
wiring, explicit-null prompt inputs, and pairs clamping.
"""

import asyncio
import importlib.util
import os
import sys
import unittest
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = PKG_DIR.parent


def _find_comfyui_root():
    candidates = [
        os.environ.get("COMFYUI_ROOT", ""),
        os.path.join(WORKSPACE_DIR, ".dev-comfyui", "ComfyUI"),
    ]
    for cand in candidates:
        if cand and os.path.exists(os.path.join(cand, "folder_paths.py")):
            return os.path.abspath(cand)
    raise RuntimeError("No ComfyUI checkout found for the test suite; set COMFYUI_ROOT.")


COMFYUI_ROOT = _find_comfyui_root()
if COMFYUI_ROOT not in sys.path:
    sys.path.insert(0, COMFYUI_ROOT)

# Force the CPU code path before comfy.cli_args is imported (headless dev box).
sys.argv = ["test_lazy_protocol", "--cpu"]
import comfy.options

comfy.options.args_parsing = True

import execution
import nodes
from comfy_execution.graph import DynamicPrompt, ExecutionList, NodeInputError


def _load_pack():
    """Load the pack through its real __init__.py entry point."""
    name = "comfyui_magik_combo_switch_under_test"
    spec = importlib.util.spec_from_file_location(
        name,
        PKG_DIR / "__init__.py",
        submodule_search_locations=[str(PKG_DIR)],
    )
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[name] = pkg
    spec.loader.exec_module(pkg)
    return pkg


PACK = _load_pack()
MAGIK_COMBO_SWITCH = PACK.NODE_CLASS_MAPPINGS["MagikComboSwitch"]


class TestSource:
    """Stand-in for upstream nodes feeding the switch."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"value": ("INT", {"default": 7})}}

    RETURN_TYPES = ("*",)
    FUNCTION = "run"

    def run(self, value):
        return (value,)


nodes.NODE_CLASS_MAPPINGS["MagikComboSwitch"] = MAGIK_COMBO_SWITCH
nodes.NODE_CLASS_MAPPINGS["TestSource"] = TestSource


# ------------------------------------------------------------------ fixtures
# Upstream sources: node "10" -> 111, "11" -> 222, "12" -> 333.
T1, T2 = ["10", 0], ["10", 0]
F1, F2 = ["11", 0], ["12", 0]
ALL_NODE_IDS = ["10", "11", "12", "42"]


class FakeCached:
    """Mimics CacheEntry: .outputs is the post-merge per-socket batch list."""

    def __init__(self, outputs):
        self.outputs = outputs


class FakeOutputCache:
    def __init__(self):
        self.store = {}

    def set_local(self, node_id, value):
        self.store[node_id] = value

    def get_local(self, node_id):
        return self.store.get(node_id)


def make_prompt(inputs42):
    return {
        "10": {"class_type": "TestSource", "inputs": {"value": 111}},
        "11": {"class_type": "TestSource", "inputs": {"value": 222}},
        "12": {"class_type": "TestSource", "inputs": {"value": 333}},
        "42": {"class_type": "MagikComboSwitch", "inputs": inputs42},
    }


def build_execution_list(dynprompt):
    el = ExecutionList.__new__(ExecutionList)
    el.dynprompt = dynprompt
    el.pendingNodes = {"42": True}
    el.blockCount = {n: 0 for n in ALL_NODE_IDS}
    el.blocking = {n: {} for n in ALL_NODE_IDS}
    el.execution_cache = {n: {} for n in ALL_NODE_IDS}
    el.execution_cache_listeners = {n: set() for n in ALL_NODE_IDS}
    el.externalBlocks = 0
    el.externalBlockResults = {}
    el.unblockedEvent = asyncio.Event()
    el.output_cache = FakeOutputCache()
    el.output_link_callback = None
    el.force_rerun = None
    el.staged_node_id = None
    return el


async def _lazy_pass(el, dynprompt, inputs):
    """One pass of the engine's lazy protocol (see module docstring)."""
    input_data_all, missing_keys, _v3 = execution.get_input_data(
        inputs, MAGIK_COMBO_SWITCH, "42", el, dynprompt, {}
    )
    obj = MAGIK_COMBO_SWITCH()
    raw = await execution._async_map_node_over_list(
        "test", "42", obj, input_data_all, "check_lazy_status", allow_interrupt=False
    )
    resolved = await execution.resolve_map_node_over_list_results(raw)
    needed = set(sum([r for r in resolved if isinstance(r, list)], []))
    # --- replicated engine filter (execution.py, map_node_over_list) ---
    filtered = [
        x
        for x in sorted(needed)
        if isinstance(x, str) and (x not in input_data_all or x in missing_keys)
    ]
    # --- end replication ---
    error = None
    for name in filtered:
        try:
            el.make_input_strong_link("42", name)
        except NodeInputError as exc:
            error = exc
            break
    return {"needed": sorted(needed), "filtered": filtered, "error": error}


async def _execute_pass(el, dynprompt, inputs):
    """Run the node's FUNCTION through the real argument mapping."""
    input_data_all, _mk, _v3 = execution.get_input_data(
        inputs, MAGIK_COMBO_SWITCH, "42", el, dynprompt, {}
    )
    obj = MAGIK_COMBO_SWITCH()
    raw = await execution._async_map_node_over_list(
        "test", "42", obj, input_data_all, obj.FUNCTION, allow_interrupt=False
    )
    resolved = await execution.resolve_map_node_over_list_results(raw)
    return resolved[0]


# -------------------------------------------------------------------- tests
class TestRegistrationAndSchema(unittest.TestCase):
    def test_entrypoint_mappings(self):
        self.assertIn("MagikComboSwitch", PACK.NODE_CLASS_MAPPINGS)
        self.assertEqual(
            PACK.NODE_DISPLAY_NAME_MAPPINGS["MagikComboSwitch"], "Magik Combo Switch"
        )
        self.assertEqual(PACK.WEB_DIRECTORY, "./js")

    def test_input_types_shape(self):
        spec = MAGIK_COMBO_SWITCH.INPUT_TYPES()
        self.assertEqual(sorted(spec["required"]), ["pairs", "switch"])
        self.assertEqual(len(spec["optional"]), 16)
        for i in range(1, 9):
            for branch in ("on_true", "on_false"):
                entry = spec["optional"][f"{branch}_{i}"]
                self.assertTrue(entry[1].get("lazy"))
        self.assertEqual(
            MAGIK_COMBO_SWITCH.RETURN_NAMES, tuple(f"out_{i}" for i in range(1, 9))
        )
        self.assertEqual(len(MAGIK_COMBO_SWITCH.RETURN_TYPES), 8)
        self.assertEqual(MAGIK_COMBO_SWITCH.CATEGORY, "Magik/switch")


class TestCheckLazyStatusUnit(unittest.TestCase):
    """Pure-unit tests of the fixed check_lazy_status contract."""

    def test_connected_unevaluated_selected_inputs_are_requested(self):
        obj = MAGIK_COMBO_SWITCH()
        self.assertEqual(
            obj.check_lazy_status(True, 2, on_true_1=None, on_true_2=None),
            ["on_true_1", "on_true_2"],
        )

    def test_resolved_values_are_not_requested_again(self):
        obj = MAGIK_COMBO_SWITCH()
        self.assertEqual(obj.check_lazy_status(True, 2, on_true_1="x", on_true_2="y"), [])

    def test_unconnected_inputs_are_never_requested(self):
        """Regression: absent keys (unconnected) must not be treated as
        connected-but-unevaluated; requesting them makes the engine raise
        NodeInputError and fail the whole prompt."""
        obj = MAGIK_COMBO_SWITCH()
        # Nothing connected: nothing may be requested (the old code requested
        # every selected-branch name, since absent keys also read as None).
        self.assertEqual(obj.check_lazy_status(True, 2), [])
        self.assertEqual(obj.check_lazy_status(False, 2), [])
        # A present-but-None key means connected-but-unevaluated: requested.
        self.assertEqual(obj.check_lazy_status(True, 2, on_true_1=None), ["on_true_1"])

    def test_only_selected_branch_is_considered(self):
        obj = MAGIK_COMBO_SWITCH()
        self.assertEqual(
            obj.check_lazy_status(True, 2, on_false_1=None, on_false_2=None), []
        )


class TestPairsClamping(unittest.TestCase):
    """Out-of-range pairs values (reachable only via API-submitted prompts;
    the widget clamps to 1-8)."""

    def test_check_lazy_status_out_of_range_pairs(self):
        obj = MAGIK_COMBO_SWITCH()
        self.assertEqual(obj.check_lazy_status(False, 0), [])
        self.assertEqual(obj.check_lazy_status(False, -3), [])
        self.assertEqual(obj.check_lazy_status(False, 9), [])
        # pairs=9 clamps to MAX_PAIRS; connected-unevaluated still requested
        self.assertEqual(obj.check_lazy_status(False, 9, on_false_1=None), ["on_false_1"])

    def test_switch_clamps_and_returns_eight_slots(self):
        obj = MAGIK_COMBO_SWITCH()
        out = obj.switch(False, 0)
        self.assertEqual(out, (None,) * 8)
        out = obj.switch(True, 99, on_true_1="a", on_true_2="b")
        self.assertEqual(len(out), 8)
        self.assertEqual(out[0], "a")
        self.assertEqual(out[1], "b")
        self.assertEqual(out[2:], (None,) * 6)


class TestLazyProtocol(unittest.IsolatedAsyncioTestCase):
    """Engine-level scenarios against the real lazy machinery."""

    async def test_unselected_branch_never_requested_or_scheduled(self):
        inputs = {
            "switch": False, "pairs": 2,
            "on_true_1": T1, "on_true_2": T2,
            "on_false_1": F1, "on_false_2": F2,
        }
        dynprompt = DynamicPrompt(make_prompt(inputs))
        el = build_execution_list(dynprompt)
        r = await _lazy_pass(el, dynprompt, inputs)
        self.assertIsNone(r["error"])
        self.assertEqual(r["needed"], ["on_false_1", "on_false_2"])
        self.assertIn("11", el.pendingNodes)
        self.assertIn("12", el.pendingNodes)
        self.assertNotIn("10", el.pendingNodes)  # unselected upstream stays put
        # simulate upstream execution + caching, then run the node
        el.execution_cache["42"]["11"] = FakeCached([[222]])
        el.execution_cache["42"]["12"] = FakeCached([[333]])
        out = await _execute_pass(el, dynprompt, inputs)
        self.assertEqual(out, (222, 333, None, None, None, None, None, None))

    async def test_switch_true_symmetric(self):
        inputs = {
            "switch": True, "pairs": 2,
            "on_true_1": T1, "on_true_2": T2,
            "on_false_1": F1, "on_false_2": F2,
        }
        dynprompt = DynamicPrompt(make_prompt(inputs))
        el = build_execution_list(dynprompt)
        r = await _lazy_pass(el, dynprompt, inputs)
        self.assertIsNone(r["error"])
        self.assertEqual(r["needed"], ["on_true_1", "on_true_2"])
        self.assertIn("10", el.pendingNodes)
        self.assertNotIn("11", el.pendingNodes)
        self.assertNotIn("12", el.pendingNodes)
        el.execution_cache["42"]["10"] = FakeCached([[111]])
        out = await _execute_pass(el, dynprompt, inputs)
        self.assertEqual(out, (111, 111, None, None, None, None, None, None))

    async def test_unconnected_selected_branch_degrades_to_none(self):
        """Regression: on_false_2 unconnected (omitted from the prompt, as the
        UI serializes it) must not raise NodeInputError; out_2 evaluates None."""
        inputs = {
            "switch": False, "pairs": 2,
            "on_true_1": T1, "on_true_2": T2,
            "on_false_1": F1,
            # on_false_2 intentionally omitted
        }
        dynprompt = DynamicPrompt(make_prompt(inputs))
        el = build_execution_list(dynprompt)
        r = await _lazy_pass(el, dynprompt, inputs)
        self.assertEqual(r["needed"], ["on_false_1"])  # unconnected never requested
        self.assertIsNone(r["error"])
        el.execution_cache["42"]["11"] = FakeCached([[222]])
        out = await _execute_pass(el, dynprompt, inputs)
        self.assertEqual(out, (222, None, None, None, None, None, None, None))

    async def test_pairs_exceeding_wiring_degrades_to_none(self):
        inputs = {
            "switch": False, "pairs": 4,
            "on_true_1": T1, "on_true_2": T2, "on_true_3": T1, "on_true_4": T2,
            "on_false_1": F1, "on_false_2": F2,
            # on_false_3 / on_false_4 intentionally omitted
        }
        dynprompt = DynamicPrompt(make_prompt(inputs))
        el = build_execution_list(dynprompt)
        r = await _lazy_pass(el, dynprompt, inputs)
        self.assertEqual(r["needed"], ["on_false_1", "on_false_2"])
        self.assertIsNone(r["error"])
        el.execution_cache["42"]["11"] = FakeCached([[222]])
        el.execution_cache["42"]["12"] = FakeCached([[333]])
        out = await _execute_pass(el, dynprompt, inputs)
        self.assertEqual(out, (222, 333, None, None, None, None, None, None))

    async def test_explicit_null_prompt_input_yields_none_output(self):
        """Synthetic: an API prompt carrying on_false_2: null (not what the UI
        sends) is filtered out by the engine and yields a None output — no
        strong link, no error."""
        inputs = {
            "switch": False, "pairs": 2,
            "on_true_1": T1, "on_true_2": T2,
            "on_false_1": F1, "on_false_2": None,
        }
        dynprompt = DynamicPrompt(make_prompt(inputs))
        el = build_execution_list(dynprompt)
        r = await _lazy_pass(el, dynprompt, inputs)
        self.assertIsNone(r["error"])
        self.assertNotIn("on_false_2", r["filtered"])
        el.execution_cache["42"]["11"] = FakeCached([[222]])
        out = await _execute_pass(el, dynprompt, inputs)
        self.assertEqual(out, (222, None, None, None, None, None, None, None))


if __name__ == "__main__":
    unittest.main()