import unittest
from pathlib import Path

from .app import validate_workflow_definition
from .workflow_runtime import WorkflowExecutor


class WorkflowConditionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.executor = WorkflowExecutor(None)  # type: ignore[arg-type]

    @staticmethod
    def _packet() -> dict:
        return {
            "frame_index": 12,
            "timestamp_ms": 480.0,
            "result": {
                "detections": [
                    {"label": "low", "confidence": 0.2},
                    {"label": "equal", "confidence": 0.4},
                    {"label": "high", "confidence": 0.7},
                ]
            },
        }

    @staticmethod
    def _labels(branch: list) -> list:
        if not branch:
            return []
        return [item["label"] for item in branch[0]["result"]["detections"]]

    @staticmethod
    def _definition(operator: str = ">", threshold: float = 0.4) -> dict:
        def node(node_id: str, title: str, kind: str, input_type: str, output_type: str, config: dict) -> dict:
            return {
                "id": node_id,
                "data": {
                    "title": title,
                    "kind": kind,
                    "meta": "测试配置",
                    "inputType": input_type,
                    "outputType": output_type,
                    "config": config,
                },
            }

        return {
            "nodes": [
                node("source", "检测结果输入", "source", "", "Detection[]", {}),
                node("threshold", "阈值判断", "logic", "Detection[]", "Detection[]", {
                    "operation": "threshold",
                    "operator": operator,
                    "confidence": threshold,
                }),
                node("event", "事件输出", "output", "Detection[]", "Event", {"operation": "event"}),
                node("trace", "低置信度留样", "output", "Detection[]", "JSON", {"operation": "trace"}),
            ],
            "edges": [
                {"source": "source", "target": "threshold"},
                {"source": "threshold", "target": "event", "sourceHandle": "true"},
                {"source": "threshold", "target": "trace", "sourceHandle": "false"},
            ],
        }

    def test_threshold_operators_include_or_exclude_equal_boundary(self) -> None:
        expected = {
            ">": (["high"], ["low", "equal"]),
            ">=": (["equal", "high"], ["low"]),
            "<": (["low"], ["equal", "high"]),
            "<=": (["low", "equal"], ["high"]),
        }
        for operator, (matched, unmatched) in expected.items():
            with self.subTest(operator=operator):
                result = self.executor._logic_node(
                    "阈值判断",
                    "threshold",
                    {"operator": operator, "confidence": 0.4},
                    [self._packet()],
                )
                self.assertEqual(matched, self._labels(result["__branch_outputs__"]["true"]))
                self.assertEqual(unmatched, self._labels(result["__branch_outputs__"]["false"]))

    def test_validation_accepts_complete_true_and_false_branches(self) -> None:
        result = validate_workflow_definition(self._definition())
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(1, result["branch_coverage"]["fully_connected"])
        self.assertEqual(1.0, result["branch_coverage"]["coverage_rate"])

    def test_validation_rejects_invalid_operator(self) -> None:
        result = validate_workflow_definition(self._definition("==", 0.4))
        self.assertFalse(result["valid"])
        self.assertIn("INVALID_CONDITION_OPERATOR", {item["code"] for item in result["errors"]})

    def test_validation_rejects_threshold_outside_probability_range(self) -> None:
        for threshold in (-0.01, 1.01):
            with self.subTest(threshold=threshold):
                result = validate_workflow_definition(self._definition(">", threshold))
                self.assertFalse(result["valid"])
                self.assertIn("INVALID_CONDITION_THRESHOLD", {item["code"] for item in result["errors"]})

    def test_validation_rejects_edges_into_nodes_without_input_ports(self) -> None:
        definition = self._definition()
        definition["edges"].append({"source": "trace", "target": "source"})
        result = validate_workflow_definition(definition)
        self.assertFalse(result["valid"])
        self.assertIn("MISSING_INPUT_PORT", {item["code"] for item in result["errors"]})

    def test_validation_rejects_unreachable_and_dead_end_components(self) -> None:
        unreachable = self._definition()
        unreachable["nodes"].extend([
            {"id": "orphan-process", "data": {"title": "孤立处理", "kind": "process", "meta": "测试配置", "inputType": "JSON", "outputType": "JSON"}},
            {"id": "orphan-output", "data": {"title": "孤立输出", "kind": "output", "meta": "测试配置", "inputType": "JSON", "outputType": "Event"}},
        ])
        unreachable["edges"].append({"source": "orphan-process", "target": "orphan-output"})
        unreachable_result = validate_workflow_definition(unreachable)
        self.assertIn("UNREACHABLE_FROM_SOURCE", {item["code"] for item in unreachable_result["errors"]})

        dead_end = self._definition()
        dead_end["nodes"].append({
            "id": "dead-end",
            "data": {"title": "无输出去向", "kind": "process", "meta": "测试配置", "inputType": "Event", "outputType": "JSON"},
        })
        dead_end["edges"].append({"source": "event", "target": "dead-end"})
        dead_end_result = validate_workflow_definition(dead_end)
        self.assertIn("DEAD_END_NODE", {item["code"] for item in dead_end_result["errors"]})

    def test_edge_transfer_summary_keeps_each_threshold_branch_count(self) -> None:
        definition = self._definition()
        validation = validate_workflow_definition(definition)
        threshold_output = self.executor._logic_node(
            "阈值判断",
            "threshold",
            {"operator": ">", "confidence": 0.4},
            [self._packet()],
        )
        normalized_nodes = {node["id"]: node for node in validation["nodes"]}
        transfers = self.executor._edge_transfers(
            definition,
            {"source": [self._packet()], "threshold": threshold_output, "event": [], "trace": []},
            normalized_nodes,
        )
        by_branch = {item["source_handle"]: item for item in transfers if item["source"] == "threshold"}
        self.assertEqual(1, by_branch["true"]["records"])
        self.assertEqual(1, by_branch["false"]["records"])
        self.assertEqual("Detection[]", by_branch["true"]["data_type"])

    def test_trace_output_keeps_review_sample_without_creating_alarm(self) -> None:
        records = self.executor._output_node(
            "低置信度留样",
            "trace",
            {"trace_action": "review_sample", "trace_label": "置信度不高于 0.4"},
            [self._packet()],
            {},
        )
        self.assertEqual("review_sample", records[0]["trace_action"])
        self.assertEqual([], self.executor._events(records))

    def test_frontend_fire_template_wires_both_threshold_outputs(self) -> None:
        workflow_source = (Path(__file__).parents[1] / "src" / "pages" / "Workflow.tsx").read_text(encoding="utf-8")
        self.assertIn('connect("threshold", "window", "true")', workflow_source)
        self.assertIn('connect("threshold", "trace", "false")', workflow_source)
        self.assertIn("isWorkflowPortCompatible", workflow_source)
        self.assertIn("displayEdges", workflow_source)
        self.assertIn("workflow-node-condition-summary", workflow_source)


if __name__ == "__main__":
    unittest.main()
