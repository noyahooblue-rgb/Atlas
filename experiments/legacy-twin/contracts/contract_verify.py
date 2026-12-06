#!/usr/bin/env python3
"""纯 Python 标准库 JSON Schema 消费方契约生成与校验工具（替代已停维 JDK 8 分支的 Pact JVM）。

用法：
  1. 无参数（默认自检基线）：python contracts/contract_verify.py
     自动校验 contracts/scenarios_22.json 中的 22 个场景契约定义与 7 通道覆盖，
     并运行消费方契约通过/改坏变红自检。
  2. 指定文件校验：python contracts/contract_verify.py <schema.json> <payload.json>
"""

import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCENARIOS_FILE = os.path.join(SCRIPT_DIR, "scenarios_22.json")
EXPECTED_CHANNELS = {"core_tcp", "http_a", "http_b", "smtp", "declarative", "mq", "raw_tcp"}


def infer_schema(sample):
    """从录制报文自动推导轻量 JSON Schema 消费方契约。"""
    props = {}
    required = []
    for k, v in sorted(sample.items()):
        required.append(k)
        if isinstance(v, bool):
            t = "boolean"
        elif isinstance(v, int):
            t = "integer"
        elif isinstance(v, float):
            t = "number"
        elif isinstance(v, list):
            t = "array"
        elif isinstance(v, dict):
            t = "object"
        else:
            t = "string"
        props[k] = {"type": t}
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "required": required,
        "properties": props,
        "additionalProperties": False,
    }


def validate_against_schema(payload, schema):
    """按 JSON Schema 校验下游报文，返回错误列表（非空即变红）。"""
    errors = []
    if not isinstance(payload, dict):
        return ["顶层响应必须为 JSON 对象"]

    type_map = {
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "array": list,
        "object": dict,
    }

    for req_key in schema.get("required", []):
        if req_key not in payload:
            errors.append("缺少必选下游字段：%s" % req_key)

    props = schema.get("properties", {})
    for key, val in payload.items():
        if key not in props:
            if schema.get("additionalProperties") is False:
                errors.append("发现未在契约中声明的下游字段：%s" % key)
            continue
        expected_type = props[key].get("type")
        py_type = type_map.get(expected_type)
        if expected_type == "integer" and isinstance(val, bool):
            errors.append("字段 %s 类型不匹配（期望 integer，实际 boolean）" % key)
        elif py_type and not isinstance(val, py_type):
            errors.append("字段 %s 类型不匹配（期望 %s，实际 %s）" % (key, expected_type, type(val).__name__))
    return errors


def verify_baseline_scenarios(scenarios_path=DEFAULT_SCENARIOS_FILE):
    """校验 scenarios_22.json 基线契约完整性（22 场景 × 7 通道 + 改坏变红自检）。"""
    errors = []
    if not os.path.isfile(scenarios_path):
        return ["缺少场景契约基线文件: %s" % scenarios_path]

    with open(scenarios_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    scenarios = data.get("scenarios", [])
    if len(scenarios) != 22:
        errors.append("场景数量应为 22，实际为 %d" % len(scenarios))

    entry_schema = {
        "type": "object",
        "required": ["id", "channel", "mode", "expect_status"],
        "properties": {
            "id": {"type": "string"},
            "channel": {"type": "string"},
            "mode": {"type": "string"},
            "expect_status": {"type": "string"},
        },
        "additionalProperties": False,
    }

    seen_ids = set()
    seen_channels = set()
    for idx, item in enumerate(scenarios, 1):
        item_errs = validate_against_schema(item, entry_schema)
        if item_errs:
            errors.append("场景 #%d 契约失败: %s" % (idx, "; ".join(item_errs)))
            continue
        seen_ids.add(item["id"])
        seen_channels.add(item["channel"])

    missing_channels = sorted(EXPECTED_CHANNELS - seen_channels)
    if missing_channels:
        errors.append("场景契约未覆盖通道: %s" % ", ".join(missing_channels))

    if len(seen_ids) != len(scenarios):
        errors.append("场景 ID 存在重复")

    # 消费方响应契约正向与负向（改坏必红）校验
    baseline_resp = {"code": "0000", "status": "OK", "channel": "core_tcp", "scenario": "SC-01"}
    resp_schema = infer_schema(baseline_resp)
    if validate_against_schema(baseline_resp, resp_schema):
        errors.append("基线响应契约自检未通过")
    broken_resp = {"result_code": "0000", "status": "OK", "channel": "core_tcp", "scenario": "SC-01"}
    if not validate_against_schema(broken_resp, resp_schema):
        errors.append("改坏字段后契约未变红")

    return errors


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = sys.argv[1:] if argv is None else argv
    if len(args) == 0 or (len(args) == 1 and args[0] == "--self-check"):
        errs = verify_baseline_scenarios()
        if errs:
            print("CONTRACT_FAIL: " + "; ".join(errs))
            return 1
        print("CONTRACT_PASS: baseline verified (22 scenarios, 7 channels, negative mutation red)")
        return 0

    if len(args) == 2:
        with open(args[0], "r", encoding="utf-8") as f1, open(args[1], "r", encoding="utf-8") as f2:
            errs = validate_against_schema(json.load(f2), json.load(f1))
        if errs:
            print("CONTRACT_FAIL: " + "; ".join(errs))
            return 1
        print("CONTRACT_PASS")
        return 0

    sys.stderr.write("Usage: contract_verify.py [--self-check | <schema.json> <payload.json>]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
