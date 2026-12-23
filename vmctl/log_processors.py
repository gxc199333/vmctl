"""日志行处理规则。

采集引擎只负责分段、去重、缓冲和落盘；是否改写日志完全由 profile 中每个日志源的
``processors`` 列表决定。列表为空时原样返回，按声明顺序依次处理。

每条规则都是带 ``type`` 的对象，必要参数显式写出，例如::

    {"type": "drop_lines_containing", "text": "[AUDIT]"}
    {"type": "remove_pattern", "pattern": "\\[pid [0-9]+\\] "}

规则均为无状态的 List[str] -> List[str] 函数；配置在 profile 加载期校验，未知类型、
未知参数、非法正则和类型错误直接报错，避免运行到采集时才静默失效。
"""
import json
import re
from typing import Any, Callable, Dict, List

from .model import ProfileError

LogProcessor = Callable[[List[str]], List[str]]
ProcessorSpec = Dict[str, Any]

_XHH_RE = re.compile(r"\\x([0-9a-fA-F]{2})")

# type -> 除 type 外允许出现的参数名。
_PROCESSOR_KEYS = {
    "drop_lines_containing": {"text"},
    "remove_text": {"text", "first_only"},
    "remove_pattern": {"pattern"},
    "prefix_lines": {"prefix", "skip_if_matches"},
    "decode_hex_escapes": set(),
    "decode_tagged_payload": {"tags", "decode_json"},
}


def identity(lines: List[str]) -> List[str]:
    """不做任何改写。"""
    return list(lines)


def _required_text(spec: ProcessorSpec, key: str) -> str:
    value = spec.get(key)
    if not isinstance(value, str) or not value:
        raise ProfileError(
            "处理规则 %s 的 %s 必须是非空字符串" % (spec.get("type"), key))
    return value


def _optional_bool(spec: ProcessorSpec, key: str, default: bool) -> bool:
    value = spec.get(key, default)
    if not isinstance(value, bool):
        raise ProfileError(
            "处理规则 %s 的 %s 必须是布尔值 true/false"
            % (spec.get("type"), key))
    return value


def _compile_regex(pattern: str, rule_type: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ProfileError(
            "处理规则 %s 的正则 %r 非法: %s" % (rule_type, pattern, exc))


def _unescape_xhh(text: str) -> str:
    """\\xNN 先转成字节字符，再尝试按 UTF-8 重组；失败保留已替换文本。"""
    text = _XHH_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _compile(spec: Any) -> LogProcessor:
    if not isinstance(spec, dict):
        raise ProfileError("每条日志处理规则都必须是对象")
    rule_type = spec.get("type")
    if rule_type not in _PROCESSOR_KEYS:
        raise ProfileError(
            "未知日志处理规则 type: %r（可用: %s）"
            % (rule_type, ", ".join(sorted(_PROCESSOR_KEYS))))
    allowed = _PROCESSOR_KEYS[rule_type] | {"type"}
    unknown = sorted(set(spec) - allowed)
    if unknown:
        raise ProfileError(
            "处理规则 %s 含未知参数: %s" % (rule_type, ", ".join(unknown)))

    if rule_type == "drop_lines_containing":
        text = _required_text(spec, "text")
        return lambda lines: [line for line in lines if text not in line]

    if rule_type == "remove_text":
        text = _required_text(spec, "text")
        first_only = _optional_bool(spec, "first_only", False)
        if first_only:
            return lambda lines: [line.replace(text, "", 1) for line in lines]
        return lambda lines: [line.replace(text, "") for line in lines]

    if rule_type == "remove_pattern":
        pattern = _required_text(spec, "pattern")
        regex = _compile_regex(pattern, rule_type)
        return lambda lines: [regex.sub("", line) for line in lines]

    if rule_type == "prefix_lines":
        prefix = _required_text(spec, "prefix")
        skip_pattern = spec.get("skip_if_matches")
        skip_regex = None
        if skip_pattern is not None:
            if not isinstance(skip_pattern, str) or not skip_pattern:
                raise ProfileError(
                    "prefix_lines 的 skip_if_matches 必须是非空正则字符串")
            skip_regex = _compile_regex(skip_pattern, rule_type)

        def prefix_lines(lines: List[str]) -> List[str]:
            if skip_regex is None:
                return [prefix + line for line in lines]
            return [line if skip_regex.search(line) else prefix + line
                    for line in lines]

        return prefix_lines

    if rule_type == "decode_hex_escapes":
        return lambda lines: [_XHH_RE.sub(
            lambda m: chr(int(m.group(1), 16)), line) for line in lines]

    # decode_tagged_payload：仅处理含任一 tags 的行，并解码首个 "] " 之后的负载。
    tags = spec.get("tags")
    if (not isinstance(tags, list) or not tags
            or not all(isinstance(tag, str) and tag for tag in tags)):
        raise ProfileError(
            "decode_tagged_payload 的 tags 必须是非空字符串列表")
    if len(tags) != len(set(tags)):
        raise ProfileError("decode_tagged_payload 的 tags 不能重复")
    decode_json = _optional_bool(spec, "decode_json", False)
    tag_regex = re.compile("|".join(re.escape(tag) for tag in tags))

    def decode_tagged(lines: List[str]) -> List[str]:
        out: List[str] = []
        for line in lines:
            if not tag_regex.search(line):
                out.append(line)
                continue
            head, sep, payload = line.partition("] ")
            if not sep:
                out.append(line)
                continue
            payload = _unescape_xhh(payload)
            if decode_json and payload.startswith('"'):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    pass
            elif decode_json and payload.startswith("{"):
                try:
                    payload = json.dumps(json.loads(payload), ensure_ascii=False)
                except ValueError:
                    pass
            out.append(head + sep + str(payload))
        return out

    return decode_tagged


def parse_processors(raw: Any, context: str) -> List[ProcessorSpec]:
    """校验 profile 中的 processors 列表并返回可安全保存的副本。"""
    if not isinstance(raw, list):
        raise ProfileError("%s.processors 必须是规则对象列表" % context)
    parsed: List[ProcessorSpec] = []
    for index, spec in enumerate(raw):
        try:
            _compile(spec)
        except ProfileError as exc:
            raise ProfileError(
                "%s.processors[%d]: %s" % (context, index, exc))
        parsed.append(dict(spec))
    return parsed


def resolve_processors(specs: List[ProcessorSpec]) -> LogProcessor:
    """把规则对象列表编译成顺序处理链；空列表返回 identity。"""
    if not specs:
        return identity
    processors = [_compile(spec) for spec in specs]

    def apply_all(lines: List[str]) -> List[str]:
        result = lines
        for processor in processors:
            result = processor(result)
        return result

    return apply_all
