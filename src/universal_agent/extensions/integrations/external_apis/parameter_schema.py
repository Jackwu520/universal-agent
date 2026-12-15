"""Connector 的入参契约：把声明的 JSON Schema 真的用在调用入口上。

审计结论 P2-01：`HttpToolSpec.parameters` 曾经只是"给模型看的说明书"——它被原样塞进
`ToolDefinition.parameters` 供提示词与 UI 展示，而工具真正接受的入参由
`_passthrough_model()` 生成的 `extra="allow"` 空模型把关，那个模型**什么都放行**。
于是"必填缺失""类型不对""枚举越界"全部顺利走到 handler，真的发出了 HTTP 请求。
声明与执行不一致比没有声明更坏：模型会以为自己被约束住了。

这里补的只是**校验**这一环，不换执行链：

- 校验发生在 `args_model` 的 `model_validator(mode="before")`，也就是
  `ToolExecutor` 现有的第一次 `model_validate()` 里。失败被 pydantic 包成
  `ValidationError`，执行器早已把它翻成 `TOOL_INVALID_ARGUMENTS` 并直接拒绝，
  handler 与 HTTP 都不会被触达。`tools/pre-execute` 改写参数后的二次校验走的是
  同一个 `model_validate()`，因此自动复用，不需要新钩子、也不需要改执行器。
- 校验对象是**原始 dict**，不是 pydantic 处理过的模型。`extra="allow"` 空模型保证
  参数逐字透传（`"42"` 仍是字符串、`1.0` 仍是浮点、显式 `null` 与缺省可区分），
  所以这里看到的实例就是模型给出的 JSON，没有被隐式类型转换"洗干净"。

三条与安全有关的取舍，写在这里免得以后被"简化"掉：

1. **方言白名单，不猜。** 未声明 `$schema` 按 Draft 2020-12 处理（`DEFAULT_DIALECT`）。
   声明了但不在白名单里的方言**直接拒绝**：jsonschema 的 `validator_for()` 遇到不认识
   的 `$schema` 会静默按最新草案跑（只给一个 DeprecationWarning），那等于用错规则
   还报告"校验通过"。
2. **只允许同文档引用，并且把取指能力本身摘掉。** `$ref` / `$dynamicRef` /
   `$recursiveRef` 必须以 `#` 开头，远程 URL 与 `file://` 在加载期就拒绝；构造校验器
   时再显式传一个空的 `referencing.Registry`。两道闸都要：jsonschema 的默认 registry
   **真的会用 `builtins.open` 去读 `file://` 指向的本地文件**（三种受支持方言实测如此），
   只有 `http(s)` 才是"没有取指器 → 拒绝"。只防远程的写法看着安全，实际留了一条
   任意文件读取的路。解析不了的引用一律拒绝：加载期预检指针，校验期 fail-closed；
   唯一例外是文档里有嵌套 `$id` 时不预检——那时引用的基点是各资源自己的根，手工按
   文档根走指针会把合法 Schema 误拒，交给库按资源解析才是对的。
3. **错误信息只带路径与关键字，不带值。** jsonschema 的 `ValidationError.message`
   会把实例值原样拼进文案，而 Connector 的参数里可能就有 token。所以这里只取
   `validator` 与 `absolute_path` 自己拼，最多 5 条。

`format` 保持 jsonschema 的默认语义：**注解，不校验**。要断言 `format` 得显式传
`FormatChecker`，本项目不传——`format` 的取值集合本身没有稳定标准（`email`、`uri`
各实现不同），拿它当硬约束只会在合法参数上误报。

支持范围按"三类"划分，避免"写了但没生效"的错觉：

- **校验关键字**：`type` / `enum` / `const` / `required` / `properties` /
  `patternProperties` / `additionalProperties` / `items` / `prefixItems` /
  `minimum` `maximum` `exclusiveMinimum` `exclusiveMaximum` `multipleOf` /
  `minLength` `maxLength` `pattern` / `minItems` `maxItems` `uniqueItems` /
  `minProperties` `maxProperties` / `allOf` `anyOf` `oneOf` `not` / `if-then-else` /
  `$ref`（同文档）/ `dependentRequired` / `unevaluatedProperties`。
- **注解关键字**：`title` `description` `default` `examples` `$comment` `format`
  `contentMediaType` `contentEncoding` 以及任意 `x-` 开头的扩展。它们**不参与判定**，
  也不改参数（`default` 不会被填进请求）。
- **`nullable`**：这是 OpenAPI 的写法，不是 JSON Schema 的。Connector 配置默认翻译成
  `type: [..., "null"]` 再校验，配置里写的意图因此不会落空；但 MCP 的 `inputSchema`
  是标准 JSON Schema，那里 `nullable` 只该被当未知注解忽略，所以 MCP 调用
  `compile_parameters_schema(..., nullable_compat=False)`，不混淆两套语义。

方言白名单是 Draft 2020-12（默认）/ 2019-09 / draft-07。draft-04、draft-06 以及任何
自定义 metaschema 一律拒绝——它们的 `exclusiveMinimum`、`id`、布尔 Schema 语义互不
相同，混着用得到的"通过"没有意义。

Connector 与 MCP 共用本模块（`checked_args_model` 是两者共用的 pydantic 适配层），
不允许各自复制一套校验/引用解析实现。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any, Final
from urllib.parse import unquote

from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator, SchemaError
from pydantic import ConfigDict, create_model, model_validator
from referencing import Registry

# 未声明 `$schema` 时的默认方言。选 2020-12 而不是 draft-07：`$defs`、`$anchor`、
# `unevaluatedProperties` 这些现代写法在 2020-12 里才有，而新写的 Connector 配置
# 更可能用它们；反过来用 2020-12 去校验 draft-07 写的 Schema，绝大多数关键字语义一致。
DEFAULT_DIALECT: Final = "https://json-schema.org/draft/2020-12/schema"

# 键是去掉 scheme 与尾部 `#` 的 URI：`http://` 与 `https://`、带不带 `#` 都见过，
# 但它们指的是同一个方言，不该因为写法不同就被判成"不支持"。
_DIALECTS: Final[dict[str, Any]] = {
    "json-schema.org/draft/2020-12/schema": Draft202012Validator,
    "json-schema.org/draft/2019-09/schema": Draft201909Validator,
    "json-schema.org/draft-07/schema": Draft7Validator,
}

# 这些关键字下面是**数据**而不是子 Schema：`{"default": {"nullable": true}}` 里的
# `nullable` 是一个普通字段，不是"这个默认值可以为 null"的声明。递归时要绕开它们，
# 否则会把用户的数据改写掉。
_OPAQUE_KEYWORDS: Final = frozenset({"enum", "const", "default", "examples"})

# 这些关键字下面是"名字 → 子 Schema"的**字典**，字典本身不是 Schema。
# 区分这一点是为了防止一个**叫 `nullable` 或 `$ref` 的参数名**被当成关键字：
# `properties: {"nullable": {...}}` 里那个 `nullable` 是参数名，不是声明。
_SCHEMA_MAPS: Final = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)

_REF_KEYWORDS: Final = ("$ref", "$dynamicRef", "$recursiveRef")

# 一次校验最多报几条。报全量没有意义：模型改完要重新调用，而 20 条错误只会
# 把上下文塞满。5 条足够定位"缺字段"与"类型错"这两类最常见的失败。
_MAX_ERRORS: Final = 5

# 关键字 → 人话。**不读 `ValidationError.message`**：那段文案由 jsonschema 拼装，
# 会把实例值原样带出来（例如 "'sk-live-...' is not of type 'integer'"）。
_HINTS: Final[dict[str, str]] = {
    "required": "missing required property",
    "type": "wrong type",
    "enum": "not one of the allowed values",
    "const": "does not match the declared constant",
    "additionalProperties": "property is not allowed",
    "minLength": "string is shorter than the allowed minimum",
    "maxLength": "string is longer than the allowed maximum",
    "minimum": "number is below the allowed minimum",
    "maximum": "number is above the allowed maximum",
    "exclusiveMinimum": "number is not above the exclusive minimum",
    "exclusiveMaximum": "number is not below the exclusive maximum",
    "minItems": "array has fewer items than allowed",
    "maxItems": "array has more items than allowed",
    "uniqueItems": "array items are not unique",
    "minProperties": "object has fewer properties than allowed",
    "maxProperties": "object has more properties than allowed",
    "pattern": "string does not match the required pattern",
    "multipleOf": "number is not a multiple of the required value",
    "oneOf": "matches none or several of the oneOf branches",
    "anyOf": "matches none of the anyOf branches",
    "allOf": "does not satisfy every allOf branch",
    "not": "matches a schema it must not match",
}

# 引用解析失败的类型名。**按名字认而不是 import**：`referencing` 是 jsonschema 的
# 传递依赖，直接 import 等于把一个间接依赖变成直接依赖；而
# `jsonschema.exceptions.RefResolutionError` 这个别名在 4.18 之后"被访问时"就会发
# DeprecationWarning。两个都不想要，所以比对 MRO 里的类名。
_REFERENCE_FAILURE_NAMES: Final = frozenset(
    {
        "Unresolvable",
        "NoSuchResource",
        "CannotDetermineSpecification",
        "RefResolutionError",
        "_RefResolutionError",
    }
)


class ParameterSchemaError(ValueError):
    """Schema 本身不可用：未知方言、非法关键字、解析不了的引用。

    这类问题属于**配置错误**，在加载期就该炸：让一个坏 Schema 在第一次调用时才
    报错，等于把配置问题伪装成偶发的工具失败。
    """


class InvalidArgumentsError(ValueError):
    """参数不满足 Schema。

    必须是 `ValueError`：pydantic 只把 `ValueError` 包成 `ValidationError`，而执行器
    认的正是 `ValidationError` → `TOOL_INVALID_ARGUMENTS`。换成别的异常类型会被
    `except Exception` 兜成 `TOOL_FAILED`，语义就丢了。
    """


class ParametersSchema:
    """编译好的入参契约。`validate()` 只做一件事：不合法就抛。"""

    __slots__ = ("_dialect", "_validator")

    def __init__(self, dialect: str, validator: Any) -> None:
        self._dialect = dialect
        self._validator = validator

    @property
    def dialect(self) -> str:
        return self._dialect

    def validate(self, instance: Any) -> None:
        errors = self._errors(instance)
        if errors:
            raise InvalidArgumentsError(_summarize(errors))

    def _errors(self, instance: Any) -> list[Any]:
        try:
            return list(self._validator.iter_errors(instance))
        except Exception as exc:
            # 走到这里只剩引用解析失败这一种可预期的原因（其他关键字不会抛异常）。
            # 但**不能把原始异常漏给上层**：那会变成 TOOL_FAILED，读起来像"工具坏了"，
            # 而真实原因是"这份 Schema 指了个解析不了的地方"——仍然是拒绝这次调用。
            if _is_reference_failure(exc):
                raise InvalidArgumentsError(
                    "arguments cannot be validated: a schema reference cannot be resolved"
                ) from exc
            raise InvalidArgumentsError(
                "arguments cannot be validated: schema evaluation failed"
            ) from exc


def compile_parameters_schema(
    parameters: Mapping[str, Any],
    *,
    tool: str,
    nullable_compat: bool = True,
) -> ParametersSchema:
    """把声明编译成可执行的契约。`tool` 只用于错误信息，不会出现在参数里。

    `nullable_compat` 只服务于 OpenAPI 风格的 Connector 配置（`nullable: true`
    翻译成 `type: [..., "null"]`）。MCP 的工具 Schema 是标准 JSON Schema，那里
    `nullable` 是一个未定义的注解、**不该**被翻译成类型规则，所以 MCP 传 False，
    让它保持 jsonschema 的默认语义（未知关键字忽略）。
    """
    if not isinstance(parameters, Mapping):
        raise ParameterSchemaError(
            f"{tool}: parameters must be a JSON object, got {type(parameters).__name__}"
        )
    dialect = _dialect_of(parameters, tool=tool)
    # 深拷贝一份再改：`ToolDefinition.parameters` 要用**原样**的 Schema 给模型看，
    # 归一化（`nullable` → `type: [..., "null"]`）只服务于校验。
    document = _with_nullable(dict(parameters)) if nullable_compat else dict(parameters)
    _require_local_references(document, tool=tool)
    factory = _DIALECTS[_dialect_key(dialect)]
    try:
        factory.check_schema(document)
    except SchemaError as exc:
        raise ParameterSchemaError(f"{tool}: invalid JSON Schema ({_schema_problem(exc)})") from exc
    # **显式传一个空 registry**，这是第二道闸。jsonschema 的默认 registry 带 `file`
    # 取指器：`{"$ref": "file:///C:/Windows/win.ini"}` 在三种方言下都真的去读了磁盘
    # （实测：`builtins.open` 被调用），远程 URL 才是不取。上面的 `_require_local_references`
    # 已经挡掉了非 `#` 引用，这里再把取指能力本身摘掉——万一那道闸以后被改松，
    # 解析器也没有能力去拿任何外部资源，而不会退化成"静默读盘"。
    # `referencing` 是 jsonschema 的硬依赖（`jsonschema>=4.21` 要求 `referencing>=0.28.4`），
    # 所以这里直接用它的 `Registry` 而不是自己造解析器。
    return ParametersSchema(dialect, factory(document, registry=Registry()))


def checked_args_model(
    name: str,
    parameters: Mapping[str, Any],
    *,
    tool: str,
    nullable_compat: bool = True,
) -> type[Any]:
    """生成一个**什么都不声明**、但会先过 JSON Schema 的参数模型。

    这是 Connector 与 MCP 共用的适配层：两者都已有外部提供的 Schema，不能再用
    pydantic 字段去声明（那会顺手做类型转换，`"42"` 变成 `42`、`1.0` 变成 `1`）。
    所以字段表留空、`extra="allow"` 逐字透传，校验交给 before-validator 里的
    JSON Schema。失败抛 `InvalidArgumentsError`（`ValueError` 子类），pydantic 会
    把它包成 `ValidationError`，`ToolExecutor` 据此返回 `TOOL_INVALID_ARGUMENTS`
    并直接拒绝——handler 不会被触达，外部请求也不会发出。
    """
    compiled = compile_parameters_schema(parameters, tool=tool, nullable_compat=nullable_compat)

    def _check(cls: Any, value: Any) -> Any:
        compiled.validate(value)
        return value

    # `__validators__` 在 pydantic 的类型里写的是 `AnyCallable`，而
    # `model_validator()` 返回的是 `PydanticDescriptorProxy`（运行时才算"可调用"）。
    # 用 `Any` 装一次，比在这个位置挂一个 type: ignore 更不容易误导后来人。
    guards: dict[str, Any] = {
        "check_parameters": model_validator(mode="before")(_check),
    }

    return create_model(
        name,
        __config__=ConfigDict(extra="allow"),
        __validators__=guards,
    )


# —————————————————————————— 方言 ——————————————————————————


def _dialect_key(uri: str) -> str:
    return uri.rstrip("#").split("://", 1)[-1]


def _dialect_of(parameters: Mapping[str, Any], *, tool: str) -> str:
    declared = parameters.get("$schema", DEFAULT_DIALECT)
    if not isinstance(declared, str):
        raise ParameterSchemaError(f"{tool}: $schema must be a string")
    if _dialect_key(declared) not in _DIALECTS:
        supported = ", ".join(sorted(_DIALECTS))
        raise ParameterSchemaError(
            f"{tool}: unsupported $schema {declared!r}; supported dialects: {supported}"
        )
    return declared


# —————————————————————————— 归一化 ——————————————————————————


def _with_nullable(node: Any, *, is_schema: bool = True) -> Any:
    """把 OpenAPI 风格的 `nullable: true` 翻译成 JSON Schema 的 `type: [..., "null"]`。

    `nullable` 不是 JSON Schema 的关键字，2020-12 会把它当未知注解忽略——也就是
    "写了也白写"。既然配置里已经写了，就不能让它变成一句谎话。
    """
    if isinstance(node, dict):
        normalized: dict[str, Any] = {}
        for key, value in node.items():
            if key in _OPAQUE_KEYWORDS:
                # 数据而非 Schema：原样带着，别去解释里面的键。
                normalized[key] = value
            elif key in _SCHEMA_MAPS and isinstance(value, dict):
                # 这一层是"参数名 → 子 Schema"，它自己不是 Schema。
                normalized[key] = {name: _with_nullable(sub) for name, sub in value.items()}
            else:
                normalized[key] = _with_nullable(value)
        if is_schema and normalized.get("nullable") is True:
            del normalized["nullable"]
            declared = normalized.get("type")
            if isinstance(declared, str):
                normalized["type"] = [declared, "null"]
            elif isinstance(declared, list) and "null" not in declared:
                normalized["type"] = [*declared, "null"]
        return normalized
    if isinstance(node, list):
        return [_with_nullable(item) for item in node]
    return node


# —————————————————————————— 引用 ——————————————————————————


def _require_local_references(document: Any, *, tool: str) -> None:
    embedded = _defines_embedded_resources(document)
    for ref in _iter_references(document, tool=tool):
        if not ref.startswith("#"):
            raise ParameterSchemaError(
                f"{tool}: schema references another document; only same-document "
                "'#/...' references are supported (remote $ref is never fetched)"
            )
        if embedded:
            # 有嵌套 `$id` 时，"文档根"不再是引用的基点：同一句 `#/$defs/b` 在
            # `$id: "https://ex/a"` 那个子 Schema 里指向的是**它自己的** `$defs`。
            # 这时候手工走指针必然误判（会把合法 Schema 拒掉），所以这里不做预检，
            # 交给 jsonschema 按资源解析；解析不了时在校验期 fail-closed。
            continue
        _check_pointer(document, ref, tool=tool)


def _defines_embedded_resources(document: Any) -> bool:
    """根以外的任何一层出现 `$id`，就说明文档里不止一个 schema resource。"""
    stack: list[Any] = []
    if not isinstance(document, dict):
        return False
    stack.extend(value for key, value in document.items() if key not in _OPAQUE_KEYWORDS)
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if "$id" in current:
                return True
            for key, value in current.items():
                if key in _SCHEMA_MAPS and isinstance(value, dict):
                    stack.extend(value.values())
                elif key not in _OPAQUE_KEYWORDS:
                    stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
    return False


def _iter_references(node: Any, *, tool: str) -> Iterator[str]:
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if key in _SCHEMA_MAPS and isinstance(value, dict):
                    # "参数名 → 子 Schema"：名字可能是 `$ref`，但它不是关键字。
                    stack.extend(value.values())
                elif key in _REF_KEYWORDS:
                    if not isinstance(value, str):
                        raise ParameterSchemaError(f"{tool}: {key} must be a string")
                    yield value
                elif key not in _OPAQUE_KEYWORDS:
                    stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)


def _check_pointer(document: Any, ref: str, *, tool: str) -> None:
    fragment = unquote(ref[1:])
    if fragment in ("", "/"):
        return
    if not fragment.startswith("/"):
        # `#anchor` 这种片段要靠 `$anchor` 找，jsonschema 自己会做；找不到时会在校验期
        # 抛引用解析失败，由 `_errors()` 安全拒绝。这里不重复实现锚点查找。
        return
    node = document
    for raw in fragment.split("/")[1:]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise ParameterSchemaError(f"{tool}: schema reference {ref!r} does not resolve")


def _is_reference_failure(exc: BaseException) -> bool:
    return any(base.__name__ in _REFERENCE_FAILURE_NAMES for base in type(exc).__mro__)


# —————————————————————————— 报错文案 ——————————————————————————


def _summarize(errors: Iterable[Any]) -> str:
    return "; ".join(_describe(error) for error in list(errors)[:_MAX_ERRORS])


def _describe(error: Any) -> str:
    where = _format_path(list(error.absolute_path))
    keyword = str(error.validator)
    hint = _HINTS.get(keyword, keyword)
    if keyword == "required":
        missing = _missing_names(error)
        if missing:
            hint = f"{hint} {', '.join(missing)}"
    elif keyword == "type":
        expected = _expected_types(error.validator_value)
        if expected:
            hint = f"{hint} (expected {expected})"
    return f"{where}: {hint}"


def _missing_names(error: Any) -> list[str]:
    """只列**没给**的字段名（Schema 里公开的），绝不回显给了什么值。"""
    declared = error.validator_value
    instance = error.instance
    if not isinstance(declared, list) or not isinstance(instance, Mapping):
        return []
    return [str(name) for name in declared if name not in instance][:3]


def _expected_types(declared: Any) -> str:
    if isinstance(declared, str):
        return declared
    if isinstance(declared, list):
        return " | ".join(str(item) for item in declared[:3])
    return ""


def _format_path(parts: Iterable[Any]) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        elif out:
            out += f".{part}"
        else:
            out = str(part)
    return out or "(root)"


def _schema_problem(exc: SchemaError) -> str:
    where = _format_path(list(exc.absolute_schema_path))
    return f"metaschema violation at {where}: {exc.validator}"
