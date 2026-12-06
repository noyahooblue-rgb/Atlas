#!/usr/bin/env python3
"""纯 Python 标准库 JSON Schema 消费方契约生成与校验工具（替代已停维 JDK 8 分支的 Pact JVM）。"""

import json
import os
import sys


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


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.stderr.write("用法: contract_verify.py <schema.json> <payload.json>\n")
        sys.exit(2)
    with open(sys.argv[1], "r", encoding="utf-8") as f1, open(sys.argv[2], "r", encoding="utf-8") as f2:
        errs = validate_against_schema(json.load(f2), json.load(f1))
    if errs:
        print("CONTRACT_FAIL: " + "; ".join(errs))
        sys.exit(1)
    print("CONTRACT_PASS")
    sys.exit(0)
