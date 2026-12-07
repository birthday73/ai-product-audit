"""B001 decision logic over facts extracted from the current task's materials.

The vision adapter supplies observations. This module never reads reference labels.
"""

import datetime
import re
import unicodedata


FIELD_NAMES = {
    "model": "型号",
    "material_number": "材料编号",
    "covered_models": "覆盖型号",
    "start_date": "有效起始日",
    "end_date": "有效截止日",
}


def normalized_text(value):
    return unicodedata.normalize("NFKC", value).strip()


def valid_material_number(value):
    return re.fullmatch(r"QLAB-[0-9]{6}", normalized_text(value)) is not None


def normalized_model(value):
    text = normalized_text(value).lower()
    return re.sub(r"[ -]", "", text)


def date_value(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def field(item, name):
    value = item.get(name, {})
    if not isinstance(value, dict) or value.get("status") not in ("readable", "missing", "unreadable"):
        raise ValueError("invalid_vision_field:" + name)
    if value["status"] == "readable" and not isinstance(value.get("value"), str):
        raise ValueError("invalid_vision_value:" + name)
    return value


def field_citation(material, name, entry):
    status = entry.get("status")
    if status == "readable":
        fact = name + "：" + entry["value"]
    elif status == "missing":
        fact = "完整可见的目标区域没有" + name
    elif status == "unreadable":
        fact = name + "区域不可读"
    else:
        return None
    citation = {"material_id": material["material_id"], "page_index": material["page_index"], "fact": fact}
    bbox = entry.get("bbox")
    if bbox is not None:
        if (isinstance(bbox, list) and len(bbox) == 4
                and all(type(x) in (int, float) for x in bbox)
                and 0 <= bbox[0] < bbox[2] <= 1
                and 0 <= bbox[1] < bbox[3] <= 1):
            citation["bbox"] = bbox
        else:
            citation["fact"] += "（坐标不可用，引用整页）"
    return citation


def evidence_for(task, observation):
    materials = {m["material_id"]: m for m in task["materials"]}
    result = []
    for item in observation.get("materials", []):
        material_id = item.get("material_id")
        if material_id not in materials:
            raise ValueError("unknown_material_id")
        material = materials[material_id]
        if item.get("page_index") != material["page_index"]:
            raise ValueError("wrong_source_page")
        if item.get("scope_complete") is False and material["role"] in (
                "package_photos", "tag_photos", "certificate_pages"):
            result.append({"material_id": material_id, "page_index": material["page_index"],
                           "fact": "目标检查范围不完整或不清晰，无法确认全部必要内容"})
        if (material["role"] == "package_photos" and item.get("scope_complete") is True
                and not item.get("labels")):
            result.append({"material_id": material_id, "page_index": material["page_index"],
                           "fact": "完整可见的包装检查范围中未见标签"})
        for group in ("labels", "certificates"):
            for object_ in item.get(group, []):
                if object_.get("void") is None:
                    result.append({"material_id": material_id, "page_index": material["page_index"],
                                   "fact": "标签或证明文件的作废状态无法辨认"})
                if group == "labels" and object_.get("placement") in ("package", "tag"):
                    location = "外包装" if object_["placement"] == "package" else "附签"
                    connection = object_.get("connected")
                    fact = "标签位于" + location
                    if connection is True:
                        fact += "，可见与包装固定连接"
                    elif connection is False:
                        fact += "，可见未与包装固定连接"
                    result.append({"material_id": material_id, "page_index": material["page_index"], "fact": fact})
                for name in ("model", "material_number", "covered_models", "start_date", "end_date"):
                    entry = object_.get(name)
                    if not isinstance(entry, dict):
                        continue
                    citation = field_citation(material, FIELD_NAMES[name], entry)
                    if citation is not None:
                        result.append(citation)
    unique = []
    seen = set()
    for citation in result:
        key = (citation["material_id"], citation["page_index"], citation["fact"],
               tuple(citation.get("bbox", [])))
        if key not in seen:
            seen.add(key)
            unique.append(citation)
    return unique


def decide(task, observation):
    """Return label, applicability, reason, reason_code and evidence for B001."""
    if task["rule_id"] != "B001" or task["rule_version"] not in ("3.0", "3.1"):
        raise ValueError("unsupported_rule_version")
    if not isinstance(observation, dict) or not isinstance(observation.get("materials"), list):
        raise ValueError("invalid_vision_observation")

    evidence = evidence_for(task, observation)
    labels = []
    certificates = []
    material_by_id = {m["material_id"]: m for m in task["materials"]}
    package_view_uncertain = False
    certificate_view_uncertain = False
    void_status_uncertain = False
    for material in observation["materials"]:
        labels.extend(x for x in material.get("labels", []) if x.get("void") is False)
        certificates.extend(x for x in material.get("certificates", []) if x.get("void") is False)
        void_status_uncertain |= any(x.get("void") is None for x in material.get("labels", []) + material.get("certificates", []))
        role = material_by_id[material["material_id"]]["role"]
        if material.get("scope_complete") is not True and role in ("package_photos", "tag_photos"):
            package_view_uncertain = True
        if material.get("scope_complete") is not True and role == "certificate_pages":
            certificate_view_uncertain = True

    # B001's specified conflicts take precedence over ordinary violations.
    numbers = [normalized_text(field(x, "material_number")["value"])
               for x in labels if field(x, "material_number")["status"] == "readable"]
    if len(set(numbers)) > 1:
        return result("ambiguous", "valid_label_conflict", "同一包装的有效标签材料编号冲突。", evidence)
    by_number = {}
    for document in certificates:
        number = field(document, "material_number")
        start = field(document, "start_date")
        end = field(document, "end_date")
        if all(x["status"] == "readable" for x in (number, start, end)):
            key = normalized_text(number["value"])
            by_number.setdefault(key, set()).add((start["value"], end["value"]))
    if any(len(periods) > 1 for periods in by_number.values()):
        return result("ambiguous", "valid_document_conflict", "同号有效证明文件的有效期冲突。", evidence)
    if void_status_uncertain:
        return result("ambiguous", "void_status_unknown", "材料的作废状态无法确认，可能影响有效证据或冲突判断。", evidence)

    violations = []
    unknowns = []
    if not labels:
        (unknowns if package_view_uncertain else violations).append("无法确认有效包装标签" if package_view_uncertain else "缺少有效包装标签")
    if not certificates:
        (unknowns if certificate_view_uncertain else violations).append("无法确认有效关联证明文件" if certificate_view_uncertain else "缺少有效关联证明文件")
    if package_view_uncertain:
        unknowns.append("包装或附签检查范围不完整，无法排除其他有效标签或冲突")
    if certificate_view_uncertain:
        unknowns.append("证明文件检查范围不完整，无法确认全部字段或文件冲突")

    edge = task["metadata"].get("package_longest_edge_mm")
    threshold = 100 if task["rule_version"] == "3.0" else 80
    declared_model = task["metadata"].get("declared_model")
    review_date = date_value(task.get("review_date"))
    if review_date is None:
        violations.append("审核基准日期不是合法公历日期")

    for label in labels:
        model = field(label, "model")
        number = field(label, "material_number")
        for name, observed in (("型号", model), ("材料编号", number)):
            if observed["status"] == "missing":
                violations.append("包装标签缺少" + name)
            elif observed["status"] == "unreadable":
                unknowns.append("包装标签" + name + "不可读")
        if model["status"] == "readable":
            if not isinstance(declared_model, str):
                unknowns.append("申报型号缺失")
            elif normalized_model(model["value"]) != normalized_model(declared_model):
                violations.append("包装型号与申报型号不一致")
        if number["status"] == "readable" and not valid_material_number(number["value"]):
            violations.append("材料编号格式不符")

        placement = label.get("placement")
        if placement == "package":
            pass
        elif placement == "tag":
            if type(edge) not in (int, float):
                unknowns.append("包装申报尺寸未知")
            elif edge >= threshold:
                violations.append("当前版本要求标签位于外包装")
            elif label.get("connected") is False:
                violations.append("附签未固定连接包装")
            elif label.get("connected") is not True:
                unknowns.append("附签连接关系未知")
        else:
            unknowns.append("标签载体无法确认")

    label_numbers = {normalized_text(field(x, "material_number")["value"])
                     for x in labels if field(x, "material_number")["status"] == "readable"}
    for document in certificates:
        number = field(document, "material_number")
        covered = field(document, "covered_models")
        start = field(document, "start_date")
        end = field(document, "end_date")
        for name, observed in (("材料编号", number), ("覆盖型号", covered),
                               ("有效起始日", start), ("有效截止日", end)):
            if observed["status"] == "missing":
                violations.append("证明文件缺少" + name)
            elif observed["status"] == "unreadable":
                unknowns.append("证明文件" + name + "不可读")
        if number["status"] == "readable" and label_numbers and normalized_text(number["value"]) not in label_numbers:
            violations.append("包装与证明文件材料编号不一致")
        if covered["status"] == "readable":
            if not isinstance(declared_model, str):
                unknowns.append("申报型号缺失")
            elif normalized_model(declared_model) not in {
                    normalized_model(v) for v in re.split(r"[,，;；、]", covered["value"]) if v.strip()}:
                violations.append("证明文件未覆盖完整申报型号")
        begin = date_value(start["value"]) if start["status"] == "readable" else None
        finish = date_value(end["value"]) if end["status"] == "readable" else None
        if start["status"] == "readable" and begin is None:
            violations.append("证明文件起始日不是合法日期")
        if end["status"] == "readable" and finish is None:
            violations.append("证明文件截止日不是合法日期")
        if begin and finish and begin > finish:
            violations.append("证明文件起始日晚于截止日")
        if review_date and begin and review_date < begin:
            violations.append("审核日早于证明文件起始日")
        if review_date and finish and review_date > finish:
            violations.append("审核日已超过证明文件截止日")

    if violations:
        return result("reject", "confirmed_violation", "；".join(dict.fromkeys(violations)), evidence)
    if unknowns:
        return result("ambiguous", "insufficient_evidence", "；".join(dict.fromkeys(unknowns)), evidence)
    return result("pass", "requirements_satisfied", "B001 的包装标签、关联证明和有效期要求均满足。", evidence)


def result(label, reason_code, reason, evidence):
    return {"label": label, "applicability": "applicable", "reason_code": reason_code,
            "reason": reason, "evidence": evidence}
