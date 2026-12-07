"""Rule checks using synthetic observations, not image recognition tests."""
import copy
import unittest

from b001_engine import decide
from contracts import prediction_errors


def value(text):
    return {"status": "readable", "value": text, "bbox": None}


def case(version="3.0", edge=90):
    task = {
        "audit_unit_id": "test-unit", "rule_id": "B001", "rule_version": version,
        "review_date": "2029-07-12",
        "metadata": {"market": "Q", "category": "桌面灯", "power_mode": "可充电",
                     "declared_model": "EDU-753", "package_longest_edge_mm": edge},
        "materials": [
            {"material_id": "package", "page_index": 1, "role": "package_photos"},
            {"material_id": "cert", "page_index": 1, "role": "certificate_pages"},
        ],
    }
    label = {"void": False, "placement": "tag", "connected": True,
             "model": value("EDU-753"), "material_number": value("QLAB-753826")}
    cert = {"void": False, "material_number": value("QLAB-753826"),
            "covered_models": value("EDU-753"), "start_date": value("2029-01-01"),
            "end_date": value("2029-07-12")}
    observation = {"materials": [
        {"material_id": "package", "page_index": 1, "scope_complete": True,
         "labels": [label], "certificates": []},
        {"material_id": "cert", "page_index": 1, "scope_complete": True,
         "labels": [], "certificates": [cert]},
    ]}
    return task, observation


class B001RuleTests(unittest.TestCase):
    def test_partial_dates_and_material_conflicts(self):
        for version in ("3.0", "3.1"):
            for name, group, start, end, expected, extra in DATE_CHECKS:
                with self.subTest(version=version, case=name):
                    task, observation = date_case(version, start, end, extra)
                    self.assertEqual(decide(task, observation)["label"], expected)

    def test_version_threshold(self):
        task, observation = case()
        self.assertEqual(decide(task, observation)["label"], "pass")
        task["rule_version"] = "3.1"
        self.assertEqual(decide(task, observation)["label"], "reject")

    def test_incomplete_view_stays_ambiguous(self):
        task, observation = case()
        observation["materials"][0]["scope_complete"] = False
        result = decide(task, observation)
        self.assertEqual(result["label"], "ambiguous")
        self.assertTrue(result["evidence"])

    def test_unknown_void_state_stays_ambiguous(self):
        task, observation = case()
        observation["materials"][0]["labels"][0]["void"] = None
        result = decide(task, observation)
        self.assertEqual(result["label"], "ambiguous")
        self.assertTrue(any("作废状态" in e["fact"] for e in result["evidence"]))

    def test_conflict_precedes_normal_violation(self):
        task, observation = case("3.1")
        other = copy.deepcopy(observation["materials"][0]["labels"][0])
        other["material_number"] = value("QLAB-000001")
        observation["materials"][0]["labels"].append(other)
        result = decide(task, observation)
        self.assertEqual(result["label"], "ambiguous")
        self.assertEqual(result["reason_code"], "valid_label_conflict")

    def test_duplicate_evidence_is_removed(self):
        task, observation = case()
        observation["materials"][0]["labels"].append(
            copy.deepcopy(observation["materials"][0]["labels"][0]))
        result = decide(task, observation)
        prediction = {"audit_unit_id": task["audit_unit_id"], "rule_id": "B001",
                      "rule_version": task["rule_version"], "execution_status": "completed",
                      "artifact_version": "minimal", "trace_id": "test", "latency_ms": 1,
                      "cost_units": None, **result}
        self.assertEqual(prediction_errors(prediction, task), [])


DATE_CHECKS = [
    ("截止日已过，起始日遮挡", "repair", None, "2029-07-11", "reject", None),
    ("起始日非法，截止日遮挡", "repair", "2029-02-30", None, "reject", None),
    ("起始日未到，截止日遮挡", "protected", "2029-07-13", None, "reject", None),
    ("截止日非法，起始日遮挡", "protected", None, "2029-06-31", "reject", None),
    ("到期当天，起始日遮挡", "protected", None, "2029-07-12", "ambiguous", None),
    ("起止日同为审核日", "protected", "2029-07-12", "2029-07-12", "pass", None),
    ("日期可读，已经过期", "protected", "2029-01-01", "2029-07-11", "reject", None),
    ("旧证已作废，有效新证覆盖", "protected", "2029-01-01", "2029-07-12", "pass", "void"),
    ("同号有效证冲突，同时包装型号不符", "protected", "2029-01-01", "2029-07-12", "ambiguous", "conflict"),
]


def date_case(version, start, end, extra):
    task, observations = case(version, edge=79)
    task.update(sample_id="date-sample")
    for source in task["materials"]:
        source.update(relative_path="assets/" + source["material_id"] + ".png", media_type="image/png")
    observations["materials"][0]["labels"][0]["placement"] = "package"
    documents = observations["materials"][1]["certificates"]
    for field, text in (("start_date", start), ("end_date", end)):
        documents[0][field] = value(text) if text else {"status": "unreadable", "value": None, "bbox": None}
    if extra:
        old = copy.deepcopy(documents[0])
        old.update(void=extra == "void", end_date=value("2029-04-30"))
        documents.append(old)
        if extra == "conflict":
            observations["materials"][0]["labels"][0]["model"] = value("EDU-754")
    return task, observations


if __name__ == "__main__":
    unittest.main()
