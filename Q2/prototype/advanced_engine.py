"""Deterministic decisions for selected advanced rules using current image observations."""

import re
from fractions import Fraction
from itertools import combinations


def material_observations(observation, sources):
    if not isinstance(observation, dict) or not isinstance(observation.get("materials"), list):
        raise ValueError("advanced_observation_shape")
    expected = {source["material_id"]: source["page_index"] for source in sources}
    by_id = {}
    for material in observation["materials"]:
        if not isinstance(material, dict):
            raise ValueError("advanced_observation_material")
        uid = material.get("material_id")
        page = material.get("page_index")
        if (not isinstance(uid, str) or uid in by_id or type(page) is not int
                or expected.get(uid) != page):
            raise ValueError("advanced_material_coverage")
        by_id[uid] = material
    if by_id.keys() != expected.keys():
        raise ValueError("advanced_material_coverage")
    return by_id


def validate_materials(observation, sources, fields, common):
    by_id = {}
    for uid, material in material_observations(observation, sources).items():
        observed = material.get("fields")
        if not isinstance(observed, dict) or set(observed) != set(fields):
            raise ValueError("advanced_observation_fields")
        for name in fields:
            entry = common.field(observed, name)
            if entry["status"] == "readable" and not common.normalized_text(entry["value"]):
                raise ValueError("advanced_empty_readable_field")
        by_id[uid] = observed
    return by_id


def readable(entries):
    return [entry["value"] for entry in entries if entry["status"] == "readable"]


def all_missing(entries):
    return bool(entries) and all(entry["status"] == "missing" for entry in entries)


def supplement_view(task, observations, spec, common):
    target = task["metadata"].get(spec["target_metadata_key"])
    if not isinstance(target, str) or not target.strip() or not observations:
        return "ambiguous", "applicable", "缺少目标字段名称或无法获取对应的包装视图。"
    target_name, model_name, number_name, blocked_name = spec["fields"]
    clear, blocked, unclear = [], [], []
    for fields in observations.values():
        obstruction = fields[blocked_name]
        state = obstruction.get("value") if obstruction["status"] == "readable" else None
        if state not in (None, "有遮挡", "无遮挡"):
            raise ValueError("advanced_occlusion_value")
        if state == "有遮挡":
            blocked.append(fields)
        elif fields[target_name]["status"] == "readable":
            (clear if state == "无遮挡" else unclear).append(fields)
    if not blocked:
        if clear:
            return "pass", "applicable", "可读视图未显示目标字段被遮挡，无需补图。"
        return "ambiguous", "applicable", "无法确认目标字段或是否存在可见遮挡。"

    comparison = {
        model_name: ("型号", common.normalized_model),
        number_name: ("材料编号", common.normalized_text),
    }
    unknown = False
    for main in blocked:
        possible = False
        confirmed = False
        for candidate in clear + unclear:
            links = [
                convert(main[key]["value"]) == convert(candidate[key]["value"])
                for key, (field_name, convert) in comparison.items()
                if common.normalized_text(target) != field_name
                and main[key]["status"] == candidate[key]["status"] == "readable"
            ]
            if False in links:
                continue
            if links and candidate in clear:
                confirmed = True
                break
            possible = True
        if not confirmed and not possible:
            return "reject", "applicable", "存在可见遮挡，且没有可读、能对应同一目标字段的补图。"
        unknown |= not confirmed
    if unknown:
        return "ambiguous", "applicable", "补图可读，但无法用同一标签的业务字段确认对应关系。"
    return "pass", "applicable", "可见业务字段一致，补图提供了同一目标字段的无遮挡证据。"


def primary_model(task, observations, spec, common):
    primary, compatible = ([fields[name] for fields in observations.values()] for name in spec["fields"])
    if all_missing(primary) or all_missing(compatible):
        return "pass", "not_applicable", "包装未同时列出主型号和兼容型号，规则未触发。"
    declared = task["metadata"].get(spec["declared_key"])
    models = {common.normalized_model(value) for value in readable(primary)}
    if len(models) != 1 or not isinstance(declared, str) or not common.normalized_model(declared):
        return "ambiguous", "applicable", "主型号不可读、存在冲突或缺少申报型号。"
    if common.normalized_model(declared) in models:
        return "pass", "applicable", "包装主型号与申报型号一致。"
    return "reject", "applicable", "包装主型号与申报型号不一致，兼容型号不能替代主型号。"


def batch_number(_task, observations, spec, common):
    entries = [fields[spec["fields"][0]] for fields in observations.values()]
    values = readable(entries)
    if not values:
        if all_missing(entries):
            return "reject", "applicable", "完整的包装检查区域缺少批次号。"
        return "ambiguous", "applicable", "批次号不可读或缺少可供检查的包装图。"
    for value in values:
        match = re.fullmatch(r"([0-9]{8})-([0-9]+)", common.normalized_text(value))
        if not match or len(match[2]) != spec["sequence_digits"]:
            return "reject", "applicable", "批次号结构不符，须为 YYYYMMDD、半角连字符和指定长度的流水号。"
        date = match[1]
        if common.date_value(f"{date[:4]}-{date[4:6]}-{date[6:]}") is None:
            return "reject", "applicable", "批次号包含不存在的公历日期。"
    return "pass", "applicable", "批次号的公历日期和流水号格式均有效。"


def material_number(_task, observations, spec, common):
    entries = [fields[spec["fields"][0]] for fields in observations.values()]
    values = readable(entries)
    if any(not common.valid_material_number(text) for text in values):
        return "reject", "applicable", "材料编号须为大写 QLAB- 后接六位数字，并保留前导零。"
    if values:
        return "pass", "applicable", "可读的材料编号符合规定格式。"
    if all_missing(entries):
        return "reject", "applicable", "完整的包装检查范围内缺少材料编号。"
    return "ambiguous", "applicable", "缺少可供核验的编号或编号不可读。"


def same_label(_task, observations, spec, common):
    model_name, number_name, boundary_name = spec["fields"]
    allowed = spec["boundary_values"]
    same = False
    unknown = False
    separate = False
    for fields in observations.values():
        boundary = fields[boundary_name]
        if boundary["status"] == "readable":
            relation = common.normalized_text(boundary["value"])
            if relation not in allowed.values():
                raise ValueError("advanced_label_boundary_value")
        else:
            relation = None
        target_missing = any(fields[name]["status"] == "missing" for name in (model_name, number_name))
        if target_missing:
            if relation == allowed["same"]:
                raise ValueError("advanced_label_boundary_inconsistent")
            continue
        same |= relation == allowed["same"]
        separate |= relation == allowed["separate"]
        unknown |= relation is None
    if same:
        return "pass", "applicable", "型号和材料编号位于同一条可辨认的标签边框内。"
    if unknown or not observations:
        return "ambiguous", "applicable", "标签边界无法辨认，不能确认型号与材料编号是否位于同一标签。"
    if separate:
        return "reject", "applicable", "型号与材料编号分别位于独立标签边框内。"
    return "reject", "applicable", "已看清的范围内缺少所需字段，或两字段没有同一张可辨认标签。"


def triangle_dot(_task, observations, spec, common):
    unknown = not observations
    for fields in observations.values():
        boundary, inside, outside = (fields[name] for name in spec["fields"])
        border = common.normalized_text(boundary["value"]) if boundary["status"] == "readable" else None
        if border not in (None, "闭合", "不闭合"):
            raise ValueError("advanced_triangle_boundary")
        count = []
        for entry in (inside, outside):
            if entry["status"] != "readable":
                count.append(None)
                continue
            value = common.normalized_text(entry["value"])
            if not re.fullmatch(r"[0-9]+", value):
                raise ValueError("advanced_solid_point_count")
            count.append(int(value))
        if (boundary["status"] == "missing" or border == "不闭合"
                or (count[0] is not None and count[0] != 1)
                or (count[1] is not None and count[1] != 0)):
            continue
        if border == "闭合" and count == [1, 0]:
            return "pass", "applicable", "存在闭合三角边框，框内恰好一个实心点，框外无实心点。"
        unknown = True
    if unknown:
        return "ambiguous", "applicable", "无法确认闭合边框或实心点的数量和位置。"
    return "reject", "applicable", "可见图标缺少闭合三角边框，或实心点数量、位置不符合要求。"


def exact_warning_by_language(task, observations, spec, common):
    mode = task["metadata"].get(spec["language_key"])
    required = spec["required_by_mode"].get(mode) if isinstance(mode, str) else None
    if not required:
        return "ambiguous", "applicable", "申报语言模式无法确认。"
    unknown = []
    for name in required:
        expected = spec["expected_text"][name]
        entries = [fields[name] for fields in observations.values()]
        values = [common.normalized_text(value) for value in readable(entries)]
        if expected in values:
            continue
        if not entries or any(entry["status"] == "unreadable" for entry in entries):
            unknown.append(name)
        elif values:
            return "reject", "applicable", f"{name}与规定的“{expected}”字面不一致。"
        else:
            return "reject", "applicable", f"完整可见的检查范围内缺少“{expected}”。"
    if unknown:
        return "ambiguous", "applicable", "无法读清以下必需提示：" + "、".join(unknown)
    return "pass", "applicable", "包装上的必需提示与所申报语言模式和指定原文一致。"


def fixed_warning(_task, observations, spec, common):
    name = spec["fields"][0]
    expected = spec["expected_text"]
    entries = [fields[name] for fields in observations.values()]
    for text in readable(entries):
        visible = re.sub(r"[^\S\r\n]*(?:\r\n|[\r\n])[^\S\r\n]*", "", common.normalized_text(text))
        if expected in visible:
            return "pass", "applicable", f"包装上的警示语完整出现“{expected}”。"
    if not entries or any(entry["status"] == "unreadable" for entry in entries):
        return "ambiguous", "applicable", f"现有包装材料无法确认是否完整出现“{expected}”。"
    return "reject", "applicable", f"清晰可见的包装检查范围内未完整出现“{expected}”。"


def mass_grams(value, units, common):
    match = re.fullmatch(r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+))\s*([A-Za-z克千]+)",
                         common.normalized_text(value))
    if not match or match[2] not in units:
        return None
    return Fraction(match[1]) * Fraction(units[match[2]])


def compare_mass(task, observations, spec, common):
    metadata = task["metadata"].get("material_context")
    if not isinstance(metadata, dict):
        metadata = {}
    known_faces = {mid: context.get("face_id") for mid, context in metadata.items()
                   if isinstance(context, dict)}
    name = spec["fields"][0]
    by_face = {
        face: [fields[name] for mid, fields in observations.items()
               if known_faces.get(mid) == face]
        for face in spec["faces"]
    }
    values = {}
    for face, entries in by_face.items():
        if all_missing(entries):
            return "reject", "applicable", f"{face} 面的完整检查区域没有标称重量。"
        values[face] = {mass_grams(value, spec["unit_to_g"], common) for value in readable(entries)}
        if any(weight is not None and weight <= 0 for weight in values[face]):
            return "reject", "applicable", f"{face} 面标称重量不是正数。"
    if any(len(weights) != 1 or None in weights for weights in values.values()):
        return "ambiguous", "applicable", "无法从明确的正面和背面证据各确认一个可换算的重量。"
    front, back = (next(iter(values[face])) for face in spec["faces"])
    limit = Fraction(spec["max_fraction"])
    if abs(front - back) <= max(front, back) * limit:
        return "pass", "applicable", "两面重量换算为克后，差值在允许范围内（含边界）。"
    return "reject", "applicable", f"两面重量换算为克后，差值超过较大值的 {limit * 100}%。"


def height_range_mm(text, units, common):
    number = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
    match = re.fullmatch(rf"({number})\s*([A-Za-z厘米毫米]+)?\s*[-–—~至到]\s*"
                         rf"({number})\s*([A-Za-z厘米毫米]+)?", common.normalized_text(text))
    if not match:
        return None
    lower, lower_unit, upper, upper_unit = match.groups()
    shared = lower_unit or upper_unit
    if not shared:
        return None
    lower_unit, upper_unit = lower_unit or shared, upper_unit or shared
    if lower_unit not in units or upper_unit not in units:
        return "unsupported_unit"
    return Fraction(lower)*units[lower_unit], Fraction(upper)*units[upper_unit]


def height_range_contains(task, observations, spec, common):
    entries = [fields[spec["fields"][0]] for fields in observations.values()]
    if all_missing(entries):
        return "reject", "applicable", "完整可见的包装没有可调高度区间。"
    ranges = {height_range_mm(value, spec["unit_to_mm"], common) for value in readable(entries)}
    if ranges == {"unsupported_unit"}:
        return "reject", "applicable", "包装标注的可调高度单位不在规则允许的厘米或毫米范围内。"
    if len(ranges) != 1 or not isinstance(bounds := next(iter(ranges)), tuple):
        return "ambiguous", "applicable", "无法从包装确认一个可换算的高度区间。"
    lower, upper = bounds
    if lower > upper:
        return "reject", "applicable", "包装标注的高度下限大于上限。"
    declared = task["metadata"].get(spec["declared_key"])
    if type(declared) not in (int, float):
        return "ambiguous", "applicable", "缺少可用的申报高度。"
    try:
        claimed = Fraction(str(declared))*10
    except ValueError:
        return "ambiguous", "applicable", "缺少可用的申报高度。"
    label = "pass" if lower <= claimed <= upper else "reject"
    comparison = "包含" if label == "pass" else "不包含"
    return label, "applicable", f"按毫米比较，包装区间 [{lower}, {upper}] {comparison}申报值 {claimed} mm（含边界）。"


def withdrawal_date(task, observations, spec, common):
    withdrawal_value = task["metadata"].get(spec["withdrawal_key"])
    if withdrawal_value is None:
        return "pass", "not_applicable", "任务没有提供撤回日期，本条规则未触发。"
    withdrawn = common.date_value(withdrawal_value)
    review = common.date_value(task.get("review_date"))
    if withdrawn is None or review is None:
        return "ambiguous", "applicable", "撤回日期或审核基准日期无法确认。"
    issued, start, end = ([fields[name] for fields in observations.values()] for name in spec["fields"])
    issued_dates = {common.date_value(value) for value in readable(issued)}
    if len(issued_dates) != 1 or None in issued_dates:
        return "ambiguous", "applicable", "签发日无法确认，不能排除撤回早于签发的情形。"
    if withdrawn < next(iter(issued_dates)):
        return "ambiguous", "applicable", "撤回日期早于签发日，属于 R048 明确规定的时间矛盾。"
    if review >= withdrawn:
        return "reject", "applicable", "审核日已到或晚于撤回日期。"
    if all_missing(start) or all_missing(end):
        return "reject", "applicable", "证明文件的有效期字段缺失。"
    starts, ends = ({common.date_value(value) for value in readable(entries)} for entries in (start, end))
    if len(starts) != 1 or len(ends) != 1:
        return "ambiguous", "applicable", "撤回前仍需检查有效期，但有效期读不清或日期有冲突。"
    first, last = next(iter(starts)), next(iter(ends))
    if first is None or last is None or not first <= review <= last:
        return "reject", "applicable", "审核日在撤回日前，但证明文件的有效期无效或未覆盖审核日。"
    return "pass", "applicable", "审核日早于撤回日，并落在证明文件的有效期内。"


def proof_contact_conflict(_task, observations, spec, common):
    number_name, contact_name, status_name = spec["fields"]
    documents = []
    for fields in observations.values():
        number, contact, status = (next(iter(readable([fields[name]])), None)
                                   for name in (number_name, contact_name, status_name))
        status = common.normalized_text(status) if status else None
        if status == "作废":
            continue
        documents.append((common.normalized_text(number) if number else None,
                          common.normalized_text(contact) if contact else None, status == "未作废"))
    if not observations:
        return "ambiguous", "applicable", "缺少可核对的证明文件。"
    possible_conflict = False
    for (left_number, left_contact, left_active), (right_number, right_contact, right_active) in combinations(documents, 2):
        if left_number and right_number and left_number != right_number:
            continue
        if left_contact and right_contact and left_contact == right_contact:
            continue
        if all((left_number, right_number, left_contact, right_contact, left_active, right_active)):
            return ("ambiguous", "applicable",
                    f"材料编号 {left_number} 的两份未作废证明分别列有联系方 {left_contact} 和 {right_contact}。",
                    "proof_contact_conflict")
        possible_conflict = True
    if possible_conflict:
        return "ambiguous", "applicable", "部分材料编号、联系方或作废状态无法确认，无法排除同号证明冲突。"
    return "pass", "applicable", "核对所提交的证明文件后，未发现未作废的同号证明出现不同联系方。"


def number_on_package_or_tag(_task, observations, spec, common):
    package_name, tag_name, connection_name = spec["fields"]
    if any(fields[package_name]["status"] == "readable" for fields in observations.values()):
        return "pass", "applicable", "包装表面可直接读到材料编号，包装方案完整。"
    if not observations:
        return "ambiguous", "applicable", "缺少可核对包装和附签的材料。"
    uncertain = False
    for fields in observations.values():
        tag, connection = fields[tag_name], fields[connection_name]
        connection_value = common.normalized_text(connection["value"]) if connection["status"] == "readable" else None
        if tag["status"] == "readable" and connection_value == "已连接":
            return "pass", "applicable", "同一视图可读到附签材料编号，并能确认附签固定在包装上。"
        if fields[package_name]["status"] == "unreadable":
            uncertain = True
        if tag["status"] != "missing" and connection_value != "已断开":
            uncertain = True
    if uncertain:
        return "ambiguous", "applicable", "可见材料尚不能确认任一完整方案，包装编号或附签连接证据仍有缺口。"
    return "reject", "applicable", "完整可见的包装没有编号，附签也没有同时满足编号可见及固定连接。"


def undefined_size(_task, observations, spec, _common):
    package, tag = ([fields[name] for fields in observations.values()] for name in spec["fields"])
    if readable(package):
        return "pass", "applicable", "外包装上能读到型号，这种情况无需判断包装是否“较小”。"
    if readable(tag) and all_missing(package):
        return ("ambiguous", "applicable", "型号只在附签上，R060 未定义“较小”的尺寸范围。",
                "undefined_size_threshold")
    if all_missing(package) and all_missing(tag):
        return "reject", "applicable", "已看清的外包装和附签路径均没有型号。"
    return "ambiguous", "applicable", "无法确认外包装是否有可读型号，或者附签检查范围不完整。"


def component_key(value, normalize):
    if value is None:
        return None
    if not isinstance(value, str) or not normalize(value):
        raise ValueError("advanced_invalid_component_key")
    return normalize(value)


def table_records(table, common):
    if not isinstance(table, dict) or type(table.get("complete")) is not bool:
        raise ValueError("advanced_component_table_shape")
    layout = table.get("layout")
    complete = table["complete"]
    if layout == "unknown":
        return [], False
    if layout == "list":
        rows = table.get("rows")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("advanced_component_list_shape")
        return [(row["component_id"], row["model"], "1", row.get("bbox")) for row in rows], complete
    if layout != "matrix":
        raise ValueError("advanced_component_table_layout")
    ids, models, cells = (table.get(key) for key in ("row_ids", "column_models", "cells"))
    if not all(isinstance(item, list) and item for item in (ids, models, cells)) or len(ids) != len(cells):
        raise ValueError("advanced_component_matrix_shape")
    row_keys = [component_key(value, common.normalized_text) for value in ids]
    column_keys = [component_key(value, common.normalized_model) for value in models]
    for keys in (row_keys, column_keys):
        known = [key for key in keys if key is not None]
        if len(known) != len(set(known)):
            raise ValueError("advanced_component_matrix_duplicate_header")
    if any(not isinstance(row, str) or len(row) != len(models) or set(row) - set("01?")
           for row in cells):
        raise ValueError("advanced_component_matrix_cells")
    return [(cid, model, state, None) for cid, row in zip(ids, cells)
            for model, state in zip(models, row)], complete


def component_pairs(task, observation, sources, spec, common):
    tables = material_observations(observation, sources)
    declared = task["metadata"].get(spec["declared_key"])
    expected = {}
    if isinstance(declared, list) and declared:
        for entry in declared:
            if (not isinstance(entry, dict) or not isinstance(entry.get("component_id"), str)
                    or not isinstance(entry.get("model"), str)):
                expected.clear()
                break
            cid = common.normalized_text(entry["component_id"])
            model = common.normalized_model(entry["model"])
            if not cid or not model or cid in expected:
                expected.clear()
                break
            expected[cid] = model

    evidence = []
    confirmed, possible = set(), set()
    complete = bool(sources)
    for source in sources:
        table = tables[source["material_id"]].get("table")
        records, page_complete = table_records(table, common)
        complete &= page_complete
        if not records:
            fact = "完整检查范围内无组件记录" if page_complete else "组件表内容或范围无法确认"
            evidence.append(dict(material_id=source["material_id"], page_index=source["page_index"], fact=fact))
        for cid, model, state, bbox in records:
            pair = (component_key(cid, common.normalized_text), component_key(model, common.normalized_model))
            if state == "1" and None not in pair:
                confirmed.add(pair)
            elif state != "0":
                possible.add(pair)
            state_text = {"1": "有记录", "0": "无记录", "?": "单元格遮挡"}[state]
            if state != "0" or (None not in pair and expected.get(pair[0]) == pair[1]):
                fact = f"{cid or '组件编号不可读'} → {model or '型号不可读'}（{state_text}）"
                entry = {"status": "readable", "value": fact, "bbox": bbox}
                item = common.field_citation(source, "组件表", entry)
                if item not in evidence:
                    evidence.append(item)
        if not any(item["material_id"] == source["material_id"] for item in evidence):
            evidence.append(dict(material_id=source["material_id"], page_index=source["page_index"],
                                 fact="可见矩阵单元格无记录"))
    if not expected:
        return "ambiguous", "applicable", "申报组件清单缺失、不可用或组件编号重复。", evidence
    expected_pairs = set(expected.items())
    mismatches = confirmed - expected_pairs
    if mismatches:
        ids = "、".join(sorted({cid for cid, _ in mismatches}))
        return "reject", "applicable", f"证明文件有不符合申报的组件配对：{ids}。", evidence
    missing = expected_pairs - confirmed
    if complete:
        for cid, model in sorted(missing):
            if not any(a in (None, cid) and b in (None, model) for a, b in possible):
                return "reject", "applicable", f"完整组件表缺少申报组件 {cid} 的型号配对。", evidence
    if missing or possible or not complete:
        return "ambiguous", "applicable", "部分组件、型号或对应单元格不可读，无法确认完整配对。", evidence
    return "pass", "applicable", "组件编号与型号的配对逐项匹配申报清单。", evidence


def model_specifications(task, observation, sources, spec, common):
    by_id = material_observations(observation, sources)
    raw_declared = task["metadata"].get(spec["declared_key"])
    declared = component_key(raw_declared, common.normalized_model)
    evidence, packages = [], []
    matched_specs = set()
    proof_count = 0
    complete_proof = True
    unreadable_match = False
    for source in sources:
        material = by_id[source["material_id"]]
        if source["role"] != "certificate_pages":
            entry = common.field(material, "specification")
            if entry["status"] == "readable" and not common.normalized_text(entry["value"]):
                raise ValueError("empty_package_specification")
            packages.append(entry)
            evidence.append(common.field_citation(source, "包装规格", entry))
            continue

        proof_count += 1
        table = material.get("table")
        if (not isinstance(table, dict) or type(table.get("complete")) is not bool
                or not isinstance(table.get("rows"), list)):
            raise ValueError("invalid_model_specification_table")
        page_complete = table["complete"]
        page_matches = []
        for row in table["rows"]:
            if not isinstance(row, dict) or not {"model", "specification"} <= row.keys():
                raise ValueError("invalid_model_specification_row")
            model = component_key(row["model"], common.normalized_model)
            if model is None:
                page_complete = False
            if model is None or model != declared:
                continue
            specification = component_key(row["specification"], common.normalized_text)
            if specification is None:
                unreadable_match = True
            else:
                matched_specs.add(specification)
            entry = {"status":"readable", "value":f"{row['model']} → {row['specification'] or '规格不可读'}",
                     "bbox":row.get("bbox")}
            citation = common.field_citation(source, "证明表型号与规格", entry)
            if citation not in page_matches:
                page_matches.append(citation)
        complete_proof &= page_complete
        if page_matches:
            evidence.extend(page_matches)
        else:
            fact = ("完整可见的型号规格表中未找到申报型号" if declared and page_complete
                    else "该页未提供可核对的申报型号规格")
            evidence.append(dict(material_id=source["material_id"], page_index=source["page_index"], fact=fact))

    if declared is None:
        return "ambiguous", "applicable", "申报型号缺失或不可用。", evidence
    if all_missing(packages):
        return "reject", "applicable", "完整可见的包装没有规格字段。", evidence
    if proof_count and complete_proof and not matched_specs and not unreadable_match:
        return "reject", "applicable", f"完整可见的证明表缺少申报型号 {raw_declared}。", evidence
    package_values = {common.normalized_text(value) for value in readable(packages)}
    if len(package_values) != 1 or len(matched_specs) != 1:
        return "ambiguous", "applicable", "无法唯一确认包装规格或证明表中申报型号对应的规格。", evidence
    package_value, proof_value = next(iter(package_values)), next(iter(matched_specs))
    if package_value != proof_value:
        return ("reject", "applicable",
                f"申报型号 {raw_declared} 的证明规格为 {proof_value}，与包装规格 {package_value} 不一致。", evidence)
    if unreadable_match:
        return "ambiguous", "applicable", "证明表还有申报型号的规格不可读，无法确认对应关系一致。", evidence
    return "pass", "applicable", f"申报型号 {raw_declared} 的证明规格与包装一致，均为 {package_value}。", evidence


OPERATIONS = {
    "supplement_view": supplement_view,
    "primary_model": primary_model,
    "batch_number": batch_number,
    "material_number": material_number,
    "same_label": same_label,
    "triangle_dot": triangle_dot,
    "fixed_warning": fixed_warning,
    "exact_warning_by_language": exact_warning_by_language,
    "compare_mass": compare_mass,
    "height_range_contains": height_range_contains,
    "withdrawal_date": withdrawal_date,
    "proof_contact_conflict": proof_contact_conflict,
    "number_on_package_or_tag": number_on_package_or_tag,
    "undefined_size": undefined_size,
}


def decide(task, observation, sources, spec, common):
    override_code = []
    if spec.get("observation_type") == "component_table":
        label, applicability, reason, evidence = component_pairs(task, observation, sources, spec, common)
    elif spec.get("observation_type") == "specification_table":
        label, applicability, reason, evidence = model_specifications(task, observation, sources, spec, common)
    else:
        observations = validate_materials(observation, sources, spec["fields"], common)
        evidence = [
            common.field_citation(source, name, observations[source["material_id"]][name])
            for source in sources for name in spec["fields"]
        ]
        label, applicability, reason, *override_code = OPERATIONS[spec["operation"]](task, observations, spec, common)
    if not sources and task["materials"]:
        evidence = [{"material_id": item["material_id"], "page_index": item["page_index"],
                     "fact": "该页的材料角色为 " + item["role"] + "，无法以此核对指定字段"}
                    for item in task["materials"]]
    codes = {"pass": "requirements_satisfied", "reject": "confirmed_violation", "ambiguous": "insufficient_evidence"}
    if applicability == "not_applicable":
        code = "rule_not_applicable"
    else:
        code = override_code[0] if override_code else codes[label]
    return {
        "label": label, "applicability": applicability, "reason": reason,
        "reason_code": code, "evidence": evidence,
    }
