"""源码索引。解析成功的符号是事实，方法调用在没有类型绑定前标成推测。"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import xml.etree.ElementTree as ET

import javalang
import sqlglot
from javalang.parser import JavaSyntaxError
from sqlglot import exp
from sqlglot.errors import ParseError

def _extended_names(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [item.name for item in raw if getattr(item, "name", None)]
    name = getattr(raw, "name", None)
    return [name] if name else []


ROLE_ANNOTATIONS = {
    "RestController": "controller",
    "Controller": "controller",
    "Service": "service",
    "Repository": "repository",
    "Mapper": "mapper",
    "Configuration": "configuration",
    "Component": "component",
    "org.springframework.web.bind.annotation.RestController": "controller",
    "org.springframework.stereotype.Controller": "controller",
    "org.springframework.stereotype.Service": "service",
    "org.springframework.stereotype.Repository": "repository",
    "org.apache.ibatis.annotations.Mapper": "mapper",
    "org.springframework.context.annotation.Configuration": "configuration",
    "org.springframework.stereotype.Component": "component",
}


class ParseIssue:
    def __init__(self, path: str, message: str):
        self.path = path
        self.message = message

    def to_dict(self) -> dict:
        return {"path": self.path, "message": self.message, "status": "error"}


def _retention_policy(annotation) -> str | None:
    """只认写出来的 RetentionPolicy.SOURCE、CLASS、RUNTIME。认不出就不记。"""
    name = _annotation_name(annotation)
    if name not in {"Retention", "java.lang.annotation.Retention"}:
        return None
    element = getattr(annotation, "element", None)
    if isinstance(element, list):
        chosen = None
        for pair in element:
            if getattr(pair, "name", None) in {None, "value"}:
                chosen = getattr(pair, "value", None)
                break
        element = chosen
    member = getattr(element, "member", None)
    qualifier = getattr(element, "qualifier", None)
    if member not in {"SOURCE", "CLASS", "RUNTIME"}:
        return None
    if qualifier not in {None, "", "RetentionPolicy", "java.lang.annotation.RetentionPolicy"}:
        return None
    return member


def _annotation_name(annotation) -> str:
    name = getattr(annotation, "name", "")
    return name if isinstance(name, str) else str(name)


def _java_markers(node) -> dict[str, bool]:
    """只记录源码里写出来的 @Override 和 @Deprecated。没有注解就是 false，不补。"""
    names = [_annotation_name(item) for item in (getattr(node, "annotations", None) or [])]

    def has(simple: str) -> bool:
        return any(name == simple or name.endswith("." + simple) for name in names if isinstance(name, str))

    return {"override": has("Override"), "deprecated": has("Deprecated")}


def _line(node) -> int | None:
    position = getattr(node, "position", None)
    return position.line if position else None


def _type_members(node):
    """枚举的常量在 body.constants，方法和字段在 body.declarations。"""
    if isinstance(node, javalang.tree.EnumDeclaration):
        body = node.body
        constants = list(getattr(body, "constants", None) or [])
        declarations = list(getattr(body, "declarations", None) or [])
        return declarations, constants
    return list(node.body or []), []


SYMBOL_KINDS = ("class", "interface", "enum", "record", "method", "field", "constructor", "constant")


_RECORD_MODIFIERS = {"public", "protected", "private", "static", "final", "transient"}


def _skip_java_string(source: str, start: int) -> int:
    quote = source[start]
    i = start + 1
    while i < len(source):
        if source[i] == "\\":
            i += 2
            continue
        if source[i] == quote:
            return i + 1
        i += 1
    return len(source)


def _match_closer(source: str, open_at: int, opener: str, closer: str) -> int | None:
    depth = 0
    i = open_at
    while i < len(source):
        if source.startswith("//", i):
            newline = source.find("\n", i)
            i = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = len(source) if end < 0 else end + 2
            continue
        if source[i] in "\"'":
            i = _skip_java_string(source, i)
            continue
        if source[i] == opener:
            depth += 1
        elif source[i] == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _split_record_params(params: str) -> list[str] | None:
    if not params.strip():
        return []
    parts = []
    depth = 0
    start = 0
    i = 0
    while i < len(params):
        if params.startswith("//", i):
            newline = params.find("\n", i)
            i = len(params) if newline < 0 else newline + 1
            continue
        if params[i] in "\"'":
            i = _skip_java_string(params, i)
            continue
        if params[i] in "<([":
            depth += 1
        elif params[i] in ">)]":
            depth -= 1
            if depth < 0:
                return None
        elif params[i] == "," and depth == 0:
            piece = params[start:i].strip()
            if not piece:
                return None
            parts.append(piece)
            start = i + 1
        i += 1
    if depth != 0:
        return None
    piece = params[start:].strip()
    if not piece:
        return None
    parts.append(piece)
    return parts


def _strip_annotation(text: str) -> str | None:
    if not text.startswith("@"):
        return text
    i = 1
    while i < len(text) and (text[i].isalnum() or text[i] in "._"):
        i += 1
    if i < len(text) and text[i] == "(":
        end = _match_closer(text, i, "(", ")")
        if end is None:
            return None
        i = end + 1
    return text[i:]


def _component_name(text: str) -> str | None:
    current = text.strip()
    if not current:
        return None
    while True:
        current = current.strip()
        if current.startswith("@"):
            current = _strip_annotation(current)
            if current is None:
                return None
            continue
        pieces = current.split(None, 1)
        if pieces and pieces[0] in _RECORD_MODIFIERS and len(pieces) == 2:
            current = pieces[1]
            continue
        break
    if current.endswith("..."):
        current = current[:-3].strip()
    matched = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", current)
    if not matched:
        return None
    name = matched.group(1)
    if name in _RECORD_MODIFIERS or not current[: matched.start()].strip():
        return None
    return name


def _record_components(params: str, source: str, params_offset: int) -> list[dict] | None:
    parts = _split_record_params(params)
    if parts is None:
        return None
    components = []
    cursor = params_offset
    for part in parts:
        idx = source.find(part, cursor)
        if idx < 0:
            return None
        name = _component_name(part)
        if name is None:
            return None
        name_at = part.rfind(name)
        components.append(
            {
                "name": name,
                "line": source.count("\n", 0, idx + name_at) + 1,
                "status": "exact",
                "component": True,
            }
        )
        cursor = idx + len(part)
    return components


def _lift_records(source: str) -> tuple[str, list[dict]] | None:
    """把 record 头换成同等长度的 class，并单独记下组件。认不出组件时返回 None，不编造。"""
    chars = list(source)
    records = []
    i = 0
    n = len(source)
    changed = False
    while i < n:
        if source.startswith("//", i):
            newline = source.find("\n", i)
            i = n if newline < 0 else newline + 1
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if source[i] in "\"'":
            i = _skip_java_string(source, i)
            continue
        if source[i].isalpha() or source[i] == "_":
            start = i
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            if source[start:i] != "record":
                continue
            if start > 0 and (source[start - 1].isalnum() or source[start - 1] == "_"):
                continue
            j = i
            while j < n and source[j] in " \t\r\n":
                j += 1
            name_start = j
            if j >= n or not (source[j].isalpha() or source[j] == "_"):
                continue
            while j < n and (source[j].isalnum() or source[j] == "_"):
                j += 1
            name = source[name_start:j]
            k = j
            while k < n and source[k] in " \t\r\n":
                k += 1
            if k >= n or source[k] != "(":
                continue
            end_paren = _match_closer(source, k, "(", ")")
            if end_paren is None:
                return None
            components = _record_components(source[k + 1 : end_paren], source, k + 1)
            if components is None:
                return None
            records.append({"name": name, "line": source.count("\n", 0, name_start) + 1, "components": components})
            chars[start : start + 6] = list("class ")
            for pos in range(k, end_paren + 1):
                if chars[pos] != "\n":
                    chars[pos] = " "
            changed = True
            i = end_paren + 1
            continue
        i += 1
    if not changed:
        return None
    return "".join(chars), records


def parse_java(path: str, source: str) -> tuple[dict, list[dict]]:
    """返回一个文件的符号和关系。解析失败时不编造符号。"""
    lifted: list[dict] = []
    try:
        tree = javalang.parse.parse(source)
    except (JavaSyntaxError, javalang.tokenizer.LexerError, TypeError, ValueError) as exc:
        lifted_try = _lift_records(source)
        rewritten = None
        if lifted_try is not None:
            rewritten, lifted = lifted_try
            try:
                tree = javalang.parse.parse(rewritten)
            except (JavaSyntaxError, javalang.tokenizer.LexerError, TypeError, ValueError):
                tree = None
        else:
            tree = None
        if tree is None:
            return {"path": path, "parsed": False, "types": []}, [ParseIssue(path, (str(exc).splitlines() or [exc.__class__.__name__])[0]).to_dict()]

    types = []
    relations = []
    classes = [node for _, node in tree.filter(javalang.tree.ClassDeclaration)]
    interfaces = [node for _, node in tree.filter(javalang.tree.InterfaceDeclaration)]
    enums = [node for _, node in tree.filter(javalang.tree.EnumDeclaration)]
    type_nodes = classes + interfaces + enums
    methods_by_type, duplicate_types = _methods_in_file(type_nodes)
    for node in type_nodes:
        if isinstance(node, javalang.tree.InterfaceDeclaration):
            kind = "interface"
        elif isinstance(node, javalang.tree.EnumDeclaration):
            kind = "enum"
        else:
            kind = "class"
        annotations = [_annotation_name(item) for item in (node.annotations or [])]
        roles = sorted({ROLE_ANNOTATIONS[name] for name in annotations if name in ROLE_ANNOTATIONS})
        members, constant_nodes = _type_members(node)
        methods = []
        fields = []
        constructors = []
        constants = [{"name": item.name, "line": _line(item), "status": "exact"} for item in constant_nodes]
        for member in members:
            if isinstance(member, javalang.tree.ConstructorDeclaration):
                constructors.append({"name": member.name, "line": _line(member), "status": "exact"})
        for member in members:
            if isinstance(member, javalang.tree.FieldDeclaration):
                for declarator in member.declarators or []:
                    fields.append({"name": declarator.name, "line": _line(member), "status": "exact"})
        for method in members:
            if not isinstance(method, javalang.tree.MethodDeclaration):
                continue
            http, route = _mapping(method)
            markers = _java_markers(method)
            methods.append({
                "name": method.name,
                "line": _line(method),
                "status": "exact",
                "http": http,
                "route": route,
                "override": markers["override"],
                "deprecated": markers["deprecated"],
                "private": "private" in set(method.modifiers or []),
                "static": "static" in set(method.modifiers or []),
            })
        entry = {
            "kind": kind,
            "name": node.name,
            "line": _line(node),
            "annotations": annotations,
            "roles": roles,
            "implements": [item.name for item in (getattr(node, "implements", None) or [])],
            "methods": methods,
            "fields": fields,
            "constructors": constructors,
            "constants": constants,
            "status": "exact",
        }
        extended = _extended_names(getattr(node, "extends", None))
        if len(extended) == 1:
            entry["extends"] = extended[0]
        elif extended:
            entry["extends"] = extended
        else:
            entry["extends"] = None
        types.append(entry)
        for name in extended:
            relations.append(_rel(path, node.name, "extends", name, _line(node), "exact"))
        for name in entry["implements"]:
            relations.append(_rel(path, node.name, "implements", name, _line(node), "exact"))
        for method in members:
            if not isinstance(method, javalang.tree.MethodDeclaration):
                continue
            for _, call in method.filter(javalang.tree.MethodInvocation):
                target, status = _call_edge(node.name, call, methods_by_type, duplicate_types)
                if target is None:
                    continue
                relations.append(
                    _rel(path, f"{node.name}.{method.name}", "calls", target, _line(call), status)
                )
    package_node = getattr(tree, "package", None)
    package_name = getattr(package_node, "name", None)
    if not isinstance(package_name, str) or not package_name:
        package_name = None
    package_deps: list[str] = []
    wildcard_imports: list[dict] = []
    for imp in tree.imports or []:
        target = getattr(imp, "path", None)
        if isinstance(target, str) and target:
            relations.append(_rel(path, path, "imports", target, _line(imp), "exact"))
            if getattr(imp, "wildcard", False):
                wildcard_imports.append(
                    {
                        "target": target,
                        "line": _line(imp),
                        "static": bool(getattr(imp, "static", False)),
                    }
                )
            if getattr(imp, "wildcard", False):
                dep = target
            elif "." in target:
                dep = target.rsplit(".", 1)[0]
            else:
                dep = ""
            if dep and dep != package_name and dep not in package_deps:
                package_deps.append(dep)
    if lifted:
        replaced = []
        for record in lifted:
            previous = next((item for item in types if item["name"] == record["name"]), None)
            component_names = {item["name"] for item in record["components"]}
            extra_fields = []
            if previous:
                extra_fields = [
                    field
                    for field in previous.get("fields") or []
                    if field.get("name") not in component_names
                ]
            entry = {
                "kind": "record",
                "name": record["name"],
                "line": record["line"],
                "annotations": (previous or {}).get("annotations") or [],
                "roles": (previous or {}).get("roles") or [],
                "implements": (previous or {}).get("implements") or [],
                "methods": (previous or {}).get("methods") or [],
                "fields": list(record["components"]) + extra_fields,
                "constructors": (previous or {}).get("constructors") or [],
                "constants": (previous or {}).get("constants") or [],
                "status": "exact",
                "extends": None if previous is None else previous.get("extends"),
            }
            replaced.append(entry)
        names = {item["name"] for item in lifted}
        types = [item for item in types if item["name"] not in names]
        types.extend(replaced)
    annotation_retentions = []
    for _, node in tree.filter(javalang.tree.AnnotationDeclaration):
        policy = None
        for ann in node.annotations or []:
            policy = _retention_policy(ann)
            if policy:
                break
        if not policy or not isinstance(node.name, str) or not node.name:
            continue
        annotation_retentions.append({"name": node.name, "line": _line(node), "retention": policy})
    return {
        "path": path,
        "parsed": True,
        "types": types,
        "relations": relations,
        "package": package_name,
        "package_deps": package_deps,
        "wildcard_imports": wildcard_imports,
        "annotation_retentions": annotation_retentions,
    }, []


def _methods_in_file(type_nodes) -> tuple[dict[str, set[str]], set[str]]:
    methods_by_type: dict[str, set[str]] = {}
    duplicate_types: set[str] = set()
    for node in type_nodes:
        names = {
            member.name
            for member in _type_members(node)[0]
            if isinstance(member, javalang.tree.MethodDeclaration) and isinstance(member.name, str)
        }
        if node.name in methods_by_type:
            duplicate_types.add(node.name)
        methods_by_type.setdefault(node.name, set()).update(names)
    return methods_by_type, duplicate_types


def _same_file_method(owner: str, member: str, qualifier, methods_by_type: dict[str, set[str]], duplicate_types: set[str]) -> str | None:
    """没有别的限定名时，方法名若只落到本文件的一个类型上，就写成 类型.方法。"""
    if qualifier not in (None, "this"):
        return None
    if owner in duplicate_types or owner not in methods_by_type:
        return None
    if member in methods_by_type[owner]:
        return f"{owner}.{member}"
    hits = [
        name
        for name, methods in methods_by_type.items()
        if name not in duplicate_types and member in methods
    ]
    if len(hits) == 1:
        return f"{hits[0]}.{member}"
    return None


def _call_edge(owner: str, call, methods_by_type: dict[str, set[str]], duplicate_types: set[str]) -> tuple[str | None, str]:
    member = getattr(call, "member", None)
    if not isinstance(member, str) or not member:
        return None, "inferred"
    qualifier = getattr(call, "qualifier", None)
    if isinstance(qualifier, str):
        qualifier = qualifier.strip() or None
    elif qualifier is not None:
        return member, "inferred"
    resolved = _same_file_method(owner, member, qualifier, methods_by_type, duplicate_types)
    if resolved:
        return resolved, "exact"
    target = f"{qualifier}.{member}" if qualifier else member
    return target, "inferred"


def _decorator_name(node) -> str | None:
    current = node.func if isinstance(node, ast.Call) else node
    if isinstance(current, ast.Name):
        return current.id
    if isinstance(current, ast.Attribute):
        return current.attr
    return None


def _dotted_name(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix:
            return f"{prefix}.{node.attr}"
    return None


def _base_name(node) -> str | None:
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return _dotted_name(node)


def _frozen_flag(decorator) -> bool:
    """只有字面量 frozen=True 记成冻结。其他写法不当成冻结。"""
    if not isinstance(decorator, ast.Call):
        return False
    for keyword in decorator.keywords:
        if keyword.arg != "frozen":
            continue
        value = keyword.value
        return isinstance(value, ast.Constant) and value.value is True
    return False


_ENUM_BASES = {
    "Enum",
    "enum.Enum",
    "IntEnum",
    "enum.IntEnum",
    "StrEnum",
    "enum.StrEnum",
    "Flag",
    "enum.Flag",
    "IntFlag",
    "enum.IntFlag",
}


def _is_python_enum(node: ast.ClassDef) -> bool:
    """只认写出来的 enum 基类。同名普通类不算。"""
    for base in node.bases:
        if _base_name(base) in _ENUM_BASES:
            return True
    return False


def _enum_member_spelling(name: str) -> bool:
    # Dunder metadata, private class attributes and Enum's reserved _sunder_
    # controls aren't members. A plain leading underscore *can* be a member.
    if name.startswith("__") and not name.endswith("__"):
        return False
    if len(name) > 4 and name.startswith("__") and name.endswith("__"):
        return name[2] == "_" or name[-3] == "_"
    return not (len(name) > 2 and name[0] == name[-1] == "_" and name[1] != "_" and name[-2] != "_")


def _enum_ignored_names(node: ast.ClassDef) -> set[str]:
    """Recognize literal Enum._ignore_ declarations without executing source."""
    ignored = {"_ignore_"}
    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "_ignore_" for t in targets):
            continue
        value = stmt.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            ignored.update(value.value.replace(",", " ").split())
        elif isinstance(value, (ast.List, ast.Tuple)):
            ignored.update(item.value for item in value.elts
                           if isinstance(item, ast.Constant) and isinstance(item.value, str))
    return ignored


def _is_protocol(node: ast.ClassDef) -> bool:
    """只认写出来的 Protocol 基类。同名普通类不算。"""
    for base in node.bases:
        label = _base_name(base)
        if label in {"Protocol", "typing.Protocol", "typing_extensions.Protocol"}:
            return True
    return False


_NON_INSTANCE_ANNOTATIONS = {
    "ClassVar", "typing.ClassVar", "typing_extensions.ClassVar",
    "InitVar", "dataclasses.InitVar",
}


def _annotation_skipped(annotation, *, dataclass_field: bool = False) -> bool:
    if annotation is None:
        return True
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        # Inspect the named outer type only, without evaluating a forward reference.
        name = annotation.value.partition("[")[0].strip()
    else:
        name = _base_name(annotation)
    return name in _NON_INSTANCE_ANNOTATIONS or (
        dataclass_field and name in {"KW_ONLY", "dataclasses.KW_ONLY"}
    )


def parse_python(path: str, source: str) -> tuple[dict, list[dict]]:
    """只记录源码里写出来的 dataclass 字段。语法错误不编造符号。"""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        message = getattr(exc, "msg", None) or (str(exc).splitlines() or [exc.__class__.__name__])[0]
        return {"path": path, "parsed": False, "types": [], "relations": []}, [ParseIssue(path, message).to_dict()]
    types = []
    relations = []
    wildcard_imports = []
    protocols = []
    python_enums = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if not any(alias.name == "*" for alias in (node.names or [])):
            continue
        module = "." * node.level + (node.module or "")
        if not module:
            continue
        wildcard_imports.append({"target": module, "line": node.lineno, "static": False})
    for node in [item for item in ast.walk(tree) if isinstance(item, ast.ClassDef)]:
        if _is_protocol(node):
            fields = []
            for stmt in node.body:
                if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                    continue
                if _annotation_skipped(stmt.annotation):
                    continue
                fields.append({"name": stmt.target.id, "line": stmt.lineno, "status": "exact"})
            protocols.append({"name": node.name, "line": node.lineno, "fields": fields, "status": "exact"})
        if _is_python_enum(node):
            ignored = _enum_ignored_names(node)
            members = []
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    targets = stmt.targets
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    targets = [stmt.target]
                else:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in ignored and _enum_member_spelling(target.id):
                        members.append({"name": target.id, "line": stmt.lineno, "status": "exact"})
            python_enums.append({"name": node.name, "line": node.lineno, "members": members, "status": "exact"})
        annotations = []
        for decorator in node.decorator_list:
            name = _decorator_name(decorator)
            if name and name not in annotations:
                annotations.append(name)
        if "dataclass" not in annotations:
            continue
        frozen = any(
            _decorator_name(decorator) == "dataclass" and _frozen_flag(decorator)
            for decorator in node.decorator_list
        )
        fields = []
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            if _annotation_skipped(stmt.annotation, dataclass_field=True):
                continue
            fields.append({"name": stmt.target.id, "line": stmt.lineno, "status": "exact", "frozen": frozen})
        extended = []
        for base in node.bases:
            label = _base_name(base)
            if label and label not in extended:
                extended.append(label)
        if len(extended) == 1:
            extends = extended[0]
        elif extended:
            extends = extended
        else:
            extends = None
        types.append({
            "kind": "class",
            "name": node.name,
            "line": node.lineno,
            "annotations": annotations,
            "roles": ["dataclass"],
            "implements": [],
            "methods": [],
            "fields": fields,
            "constructors": [],
            "constants": [],
            "status": "exact",
            "extends": extends,
        })
        for name in extended:
            relations.append(_rel(path, node.name, "extends", name, node.lineno, "exact"))
    return {
        "path": path,
        "parsed": True,
        "types": types,
        "relations": relations,
        "wildcard_imports": wildcard_imports,
        "protocols": protocols,
        "python_enums": python_enums,
    }, []


def _symbol(kind: str, name: str, owner: str | None, path: str, line: int | None) -> dict:
    return {"kind": kind, "name": name, "owner": owner, "path": path, "line": line, "status": "exact"}


def _rel(path: str, source: str, kind: str, target: str, line: int | None, status: str) -> dict:
    return {
        "path": path,
        "line": line,
        "source": source,
        "kind": kind,
        "target": target,
        "status": status,
    }


class CodeIndex:
    def __init__(self):
        self.files: list[dict] = []
        self.issues: list[dict] = []

    def add_file(self, path: str, source: str) -> None:
        if path.endswith(".java"):
            parsed, issues = parse_java(path, source)
            parsed.setdefault("relations", [])
        elif path.endswith(".py"):
            parsed, issues = parse_python(path, source)
            parsed.setdefault("relations", [])
        elif path.endswith(".xml"):
            parsed, issues = parse_mapper_xml(path, source)
        else:
            self.files.append({"path": path, "parsed": False, "types": [], "relations": [], "skipped": "不是 Java、Python 或 Mapper XML"})
            return
        if parsed.get("parsed"):
            parsed["lines"] = 0 if source == "" else len(source.splitlines())
        self.files.append(parsed)
        self.issues.extend(issues)

    def types(self) -> list[dict]:
        rows = []
        for file in self.files:
            for item in file.get("types") or []:
                rows.append({**item, "path": file["path"]})
        return rows

    def relations(self, status: str | None = None) -> list[dict]:
        rows = [rel for file in self.files for rel in file.get("relations") or []]
        rows.extend(self._statement_links())
        if status:
            return [row for row in rows if row["status"] == status]
        return rows

    def _statement_links(self) -> list[dict]:
        # A MyBatis namespace names a Java type, not the last simple name
        # encountered across every indexed source language and package.
        methods_by_namespace = {}
        for file in self.files:
            if not file["path"].endswith(".java"):
                continue
            package = file.get("package")
            for item in file.get("types") or []:
                name = f"{package}.{item['name']}" if package else item["name"]
                if name in methods_by_namespace:
                    methods_by_namespace[name] = set()  # ambiguous source roots
                else:
                    methods_by_namespace[name] = {m["name"] for m in item["methods"]}
        links = []
        for file in self.files:
            for stmt in file.get("statements") or []:
                namespace = stmt.get("namespace") or ""
                if stmt["id"] in methods_by_namespace.get(namespace, ()):
                    simple = namespace.rsplit(".", 1)[-1]
                    links.append(_rel(file["path"], f"{simple}.{stmt['id']}", "maps", stmt["id"], stmt["line"], "exact"))
        return links

    def find_type(self, name: str) -> list[dict]:
        return [item for item in self.types() if item["name"] == name]

    def symbols(self, kind: str | None = None) -> list[dict]:
        """按符号类型列出已经解析到的声明。未知类型直接拒绝，不返回空列表冒充结果。"""
        if kind is not None and kind not in SYMBOL_KINDS:
            raise ValueError(f"未知符号类型 {kind}")
        rows = []
        for item in self.types():
            rows.append(_symbol(item["kind"], item["name"], None, item["path"], item["line"]))
            grouped = (
                ("constructor", item.get("constructors") or []),
                ("field", item.get("fields") or []),
                ("method", item.get("methods") or []),
                ("constant", item.get("constants") or []),
            )
            for member_kind, members in grouped:
                for member in members:
                    row = _symbol(member_kind, member["name"], item["name"], item["path"], member.get("line"))
                    if "frozen" in member:
                        row["frozen"] = bool(member["frozen"])
                    if member.get("component") is True:
                        row["component"] = True
                    rows.append(row)
        if kind is None:
            return rows
        return [row for row in rows if row["kind"] == kind]

    def line_ranking(self) -> list[dict]:
        """按源码行数从多到少列出已经解析的文件。解析失败或跳过的文件不计入，也不写成 0。"""
        rows = []
        for file in self.files:
            if not file.get("parsed") or "lines" not in file:
                continue
            rows.append({"path": file["path"], "lines": file["lines"], "status": "exact"})
        rows.sort(key=lambda row: (-row["lines"], row["path"]))
        return rows

    def import_degrees(self) -> list[dict]:
        """按本文件写出的 import 条数从多到少列出已解析的 Java 文件。解析失败的文件不计入。"""
        rows = []
        for file in self.files:
            if not file.get("parsed") or not str(file.get("path") or "").endswith(".java"):
                continue
            count = sum(1 for rel in file.get("relations") or [] if rel.get("kind") == "imports")
            rows.append({"path": file["path"], "imports": count, "status": "exact"})
        rows.sort(key=lambda row: (-row["imports"], row["path"]))
        return rows

    def find_symbols(self, prefix: str, kind: str | None = None) -> list[dict]:
        """按符号名的前缀返回已经解析到的符号。比较区分大小写。空前缀或不是标识符时拒绝，不把全部符号当成结果。"""
        if not isinstance(prefix, str) or not prefix.isidentifier():
            raise ValueError("符号前缀必须是标识符")
        return [row for row in self.symbols(kind) if row["name"].startswith(prefix)]

    def uncalled_methods(self) -> list[dict]:
        """没有调用边指向的已解析方法。目标写成类型.方法，或没有限定名的方法名，都算被调用。"""
        targets = {
            rel["target"]
            for rel in self.relations()
            if rel.get("kind") == "calls" and isinstance(rel.get("target"), str)
        }
        rows = []
        for item in self.types():
            owner = item["name"]
            for method in item.get("methods") or []:
                name = method.get("name")
                if not isinstance(name, str) or not name:
                    continue
                if f"{owner}.{name}" in targets or name in targets:
                    continue
                rows.append(
                    {
                        "kind": "method",
                        "name": name,
                        "owner": owner,
                        "path": item["path"],
                        "line": method.get("line"),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["owner"], row["line"] or 0, row["name"]))
        return rows

    def unused_private_methods(self) -> list[dict]:
        """private 方法里，没有调用边指向的那些。公开方法和包内方法不算。解析失败的文件不补方法。"""
        targets = {
            rel["target"]
            for rel in self.relations()
            if rel.get("kind") == "calls" and isinstance(rel.get("target"), str)
        }
        rows = []
        for item in self.types():
            owner = item["name"]
            for method in item.get("methods") or []:
                if method.get("private") is not True:
                    continue
                name = method.get("name")
                if not isinstance(name, str) or not name:
                    continue
                if f"{owner}.{name}" in targets or name in targets:
                    continue
                rows.append(
                    {
                        "kind": "method",
                        "name": name,
                        "owner": owner,
                        "path": item["path"],
                        "line": method.get("line"),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["owner"], row["line"] or 0, row["name"]))
        return rows

    def duplicate_methods(self) -> list[dict]:
        """方法名出现在两个及以上已解析类型上时，列出这些方法。同一类型里的重载只算一次。解析失败的文件不补方法。"""
        grouped: dict[str, list[dict]] = {}
        for item in self.types():
            owner = item.get("name")
            path = item.get("path")
            if not isinstance(owner, str) or not owner or not isinstance(path, str):
                continue
            seen: set[str] = set()
            for method in item.get("methods") or []:
                name = method.get("name")
                if not isinstance(name, str) or not name or name in seen:
                    continue
                seen.add(name)
                grouped.setdefault(name, []).append(
                    {
                        "kind": "method",
                        "name": name,
                        "owner": owner,
                        "path": path,
                        "line": method.get("line"),
                        "status": "exact",
                    }
                )
        rows = []
        for items in grouped.values():
            owners = {(item["path"], item["owner"]) for item in items}
            if len(owners) < 2:
                continue
            rows.extend(items)
        rows.sort(key=lambda row: (row["name"], row["path"], row["owner"], row["line"] or 0))
        return rows

    def package_cycles(self) -> list[dict]:
        """已解析 Java 包之间的 import 如果绕回来，给出提示。没写 package、解析失败，或指向索引里没有的包，都不参与。"""
        known: set[str] = set()
        graph: dict[str, set[str]] = {}
        for file in self.files:
            if not file.get("parsed") or not str(file.get("path") or "").endswith(".java"):
                continue
            name = file.get("package")
            if isinstance(name, str) and name:
                known.add(name)
                graph.setdefault(name, set())
        for file in self.files:
            name = file.get("package")
            if name not in graph:
                continue
            for dep in file.get("package_deps") or []:
                if isinstance(dep, str) and dep in known and dep != name:
                    graph[name].add(dep)
        found = []
        seen = set()

        def walk(node: str, stack: list[str]) -> None:
            if node in stack:
                cycle = stack[stack.index(node) :] + [node]
                key = tuple(sorted(set(cycle)))
                if key not in seen and len(key) >= 2:
                    seen.add(key)
                    found.append({"packages": cycle, "status": "hint"})
                return
            for nxt in sorted(graph.get(node, ())):
                walk(nxt, stack + [node])

        for node in sorted(graph):
            walk(node, [])
        found.sort(key=lambda row: tuple(row["packages"]))
        return found

    def deprecated_types(self) -> list[dict]:
        """列出类型上写了 @Deprecated 的已解析类型。只标在方法上的不算。解析失败的文件不补。"""
        rows = []
        for item in self.types():
            names = item.get("annotations") or []
            if not any(isinstance(name, str) and (name == "Deprecated" or name.endswith(".Deprecated")) for name in names):
                continue
            owner = item.get("name")
            if not isinstance(owner, str) or not owner:
                continue
            rows.append(
                {
                    "kind": item.get("kind"),
                    "name": owner,
                    "path": item["path"],
                    "line": item.get("line"),
                    "status": "exact",
                }
            )
        rows.sort(key=lambda row: (row["path"], row["line"] or 0, row["name"]))
        return rows

    def python_enums(self) -> list[dict]:
        """列出已经解析的 Python 枚举和它的赋值成员。方法不算成员。解析失败的文件不补。"""
        rows = []
        for file in self.files:
            if not file.get("parsed"):
                continue
            for item in file.get("python_enums") or []:
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                rows.append(
                    {
                        "kind": "enum",
                        "name": name,
                        "path": file["path"],
                        "line": item.get("line"),
                        "members": list(item.get("members") or []),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["line"] or 0, row["name"]))
        return rows

    def static_methods(self) -> list[dict]:
        """列出已经解析的 static 方法。实例方法不算。解析失败的文件不补方法。"""
        rows = []
        for item in self.types():
            owner = item.get("name")
            if not isinstance(owner, str) or not owner:
                continue
            for method in item.get("methods") or []:
                if method.get("static") is not True:
                    continue
                name = method.get("name")
                if not isinstance(name, str) or not name:
                    continue
                rows.append(
                    {
                        "kind": "method",
                        "name": name,
                        "owner": owner,
                        "path": item["path"],
                        "line": method.get("line"),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["owner"], row["line"] or 0, row["name"]))
        return rows

    def annotation_retentions(self) -> list[dict]:
        """列出已经解析的 Java 注解类型上写明的保留策略。没写或认不出的不补，解析失败的文件也不补。"""
        rows = []
        for file in self.files:
            if not file.get("parsed"):
                continue
            for item in file.get("annotation_retentions") or []:
                name = item.get("name")
                retention = item.get("retention")
                if not isinstance(name, str) or not name or retention not in {"SOURCE", "CLASS", "RUNTIME"}:
                    continue
                rows.append(
                    {
                        "kind": "annotation",
                        "name": name,
                        "path": file["path"],
                        "line": item.get("line"),
                        "retention": retention,
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["line"] or 0, row["name"]))
        return rows

    def protocols(self) -> list[dict]:
        """列出已经解析文件里继承 Protocol 的类。语法错误的文件不补。"""
        rows = []
        for file in self.files:
            if not file.get("parsed"):
                continue
            for item in file.get("protocols") or []:
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                rows.append(
                    {
                        "kind": "protocol",
                        "name": name,
                        "path": file["path"],
                        "line": item.get("line"),
                        "fields": list(item.get("fields") or []),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["line"] or 0, row["name"]))
        return rows

    def wildcard_imports(self) -> list[dict]:
        """列出已经解析文件里的通配符 import。解析失败的文件不补。"""
        rows = []
        for file in self.files:
            if not file.get("parsed"):
                continue
            for item in file.get("wildcard_imports") or []:
                target = item.get("target")
                if not isinstance(target, str) or not target:
                    continue
                rows.append(
                    {
                        "path": file["path"],
                        "target": target,
                        "line": item.get("line"),
                        "static": bool(item.get("static")),
                        "status": "exact",
                    }
                )
        rows.sort(key=lambda row: (row["path"], row["line"] or 0, row["target"]))
        return rows

    def callers(self, name: str) -> list[dict]:
        """谁调用了这个名字。同一文件里对上方法名的是精确边，其余仍是推测。"""
        suffix = "." + name
        return [
            rel
            for rel in self.relations()
            if rel["kind"] == "calls" and (rel["target"] == name or rel["target"].endswith(suffix))
        ]

    def routes(self) -> list[dict]:
        """只返回注解里写明的路径，不猜测未标注的接口。"""
        rows = []
        for item in self.types():
            for method in item["methods"]:
                if not method.get("route"):
                    continue
                rows.append(
                    {
                        "http": method.get("http"),
                        "path": method["route"],
                        "type": item["name"],
                        "method": method["name"],
                        "file": item["path"],
                        "line": method["line"],
                        "status": "exact",
                    }
                )
        return rows

    def implementations(self, name: str) -> list[dict]:
        """只返回解析到的 extends 或 implements，不补没有写出来的实现类。"""
        return [
            rel
            for rel in self.relations("exact")
            if rel["kind"] in {"extends", "implements"} and rel["target"] == name
        ]

    def cycles(self) -> list[dict]:
        """只在精确的继承和实现关系里找环，不把推测调用算进去。"""
        graph: dict[str, list[str]] = {}
        for rel in self.relations("exact"):
            if rel["kind"] in {"extends", "implements"}:
                graph.setdefault(rel["source"], []).append(rel["target"])
        found = []
        seen = set()

        def walk(node: str, stack: list[str]) -> None:
            if node in stack:
                cycle = stack[stack.index(node) :] + [node]
                key = tuple(sorted(set(cycle)))
                if key not in seen:
                    seen.add(key)
                    found.append({"nodes": cycle, "status": "exact"})
                return
            for nxt in graph.get(node, []):
                walk(nxt, stack + [node])

        for node in graph:
            walk(node, [])
        return found

    def summary(self) -> dict:
        types = self.types()
        relations = self.relations()
        roles: dict[str, int] = {}
        for item in types:
            for role in item["roles"]:
                roles[role] = roles.get(role, 0) + 1
        return {
            "files": len(self.files),
            "parsed_files": sum(1 for file in self.files if file.get("parsed")),
            "parse_errors": len(self.issues),
            "types": len(types),
            "exact_relations": sum(row["status"] == "exact" for row in relations),
            "inferred_relations": sum(row["status"] == "inferred" for row in relations),
            "roles": roles,
        }


def context_for_task(index: CodeIndex, task: str, limit: int = 8) -> dict:
    """只挑选任务文本里点名的类型，不把整个项目塞进上下文。"""
    picked = [item for item in index.types() if item["name"] in task]
    if not picked:
        tokens = [part for part in task.replace("，", " ").replace(",", " ").split() if len(part) > 2]
        picked = [item for item in index.types() if any(token in item["name"] for token in tokens)]
    picked = picked[:limit]
    names = {item["name"] for item in picked}
    relations = [
        rel
        for rel in index.relations()
        if any(rel["source"].startswith(name) or rel["target"].startswith(name) for name in names)
    ]
    lines = ["以下内容来自解析结果。status=inferred 的调用没有做类型绑定，不能当成精确调用链。"]
    for item in picked:
        methods = ", ".join(method["name"] for method in item["methods"]) or "无"
        lines.append(
            f"- {item['path']}:{item['line']} {item['kind']} {item['name']} 角色 {item['roles'] or ['未标注']} 方法 {methods}"
        )
    for rel in relations[:20]:
        lines.append(
            f"- {rel['path']}:{rel['line']} {rel['source']} {rel['kind']} {rel['target']} [{rel['status']}]"
        )
    if not picked:
        lines.append("任务文本没有命中已解析的类型。不要凭空补文件。")
    return {"files": [item["path"] for item in picked], "prompt": "\n".join(lines)}


def answer(index: CodeIndex, question: str) -> dict:
    """只根据索引回答。找不到就说明没有证据。"""
    evidence = []
    for item in index.types():
        if item["name"] in question:
            evidence.append(f"{item['path']}:{item['line']} 定义了 {item['kind']} {item['name']}")
            for rel in index.relations():
                if rel["source"].startswith(item["name"] + ".") or rel["source"] == item["name"]:
                    evidence.append(
                        f"{rel['path']}:{rel['line']} {rel['source']} {rel['kind']} {rel['target']} [{rel['status']}]"
                    )
    for route in index.routes():
        if route["path"] and route["path"] in question:
            evidence.append(
                f"{route['file']}:{route['line']} {route['http']} {route['path']} -> {route['type']}.{route['method']} [exact]"
            )
    if not evidence:
        return {
            "answer": "索引里没有这个问题点名的类型或路径，不能把推测写成事实。",
            "evidence": [],
            "certainty": "unknown",
        }
    return {
        "answer": "下面是解析到的定义和关系。带 inferred 的调用只说明源码里出现了这个调用表达式。",
        "evidence": evidence[:30],
        "certainty": "parsed",
    }


def parse_mapper_xml(path: str, source: str) -> tuple[dict, list[dict]]:
    """解析 MyBatis Mapper XML。SQL 解析失败时不编造表关系。"""
    cleaned = re.sub(r"<!DOCTYPE[^>]*>", "", source, count=1)
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        return {"path": path, "parsed": False, "types": [], "relations": [], "statements": []}, [
            ParseIssue(path, str(exc).splitlines()[0]).to_dict()
        ]
    if root.tag.rsplit("}", 1)[-1] != "mapper":
        return {"path": path, "parsed": False, "types": [], "relations": [], "statements": []}, [
            ParseIssue(path, "根节点不是 mapper").to_dict()
        ]
    namespace = root.get("namespace") or ""
    relations = []
    statements = []
    issues = []
    lines = source.splitlines()
    for child in list(root):
        tag = child.tag.split("}")[-1]
        if tag not in {"select", "insert", "update", "delete"}:
            continue
        stmt_id = child.get("id") or ""
        sql = "".join(child.itertext())
        line = _xml_line(lines, tag, stmt_id)
        tables, columns, where_columns, parsed = _sql_facts(sql)
        statements.append({
            "id": stmt_id,
            "namespace": namespace,
            "operation": tag,
            "sql": sql.strip(),
            "line": line,
            "tables": tables,
            "columns": columns,
            "where_columns": where_columns,
        })
        if not parsed:
            issues.append(ParseIssue(path, f"{stmt_id or tag} 的 SQL 未能解析，没有记录表关系").to_dict())
            continue
        kind = "reads_table" if tag == "select" else "writes_table"
        for table in tables:
            relations.append(_rel(path, f"{namespace}#{stmt_id}", kind, table, line, "exact"))
        for column in where_columns:
            relations.append(_rel(path, f"{namespace}#{stmt_id}", "filters_column", column, line, "exact"))
    return {
        "path": path,
        "parsed": True,
        "types": [],
        "relations": relations,
        "statements": statements,
    }, issues


def _xml_line(lines: list[str], tag: str, stmt_id: str) -> int | None:
    needle = f'id="{stmt_id}"'
    for index, line in enumerate(lines, start=1):
        if f"<{tag}" in line and needle in line:
            return index
    return None


def _sql_facts(sql: str) -> tuple[list[str], list[str], list[str], bool]:
    normalized = re.sub(r"#\{[^}]+\}|\$\{[^}]+\}", "?", sql)
    try:
        parsed = sqlglot.parse_one(normalized, read="postgres")
    except ParseError:
        return [], [], [], False
    if not isinstance(parsed, (exp.Select, exp.Insert, exp.Update, exp.Delete)):
        return [], [], [], False
    tables = sorted({table.name for table in parsed.find_all(exp.Table)})
    columns = sorted({column.name for column in parsed.find_all(exp.Column)})
    where = parsed.args.get("where")
    where_columns = sorted({column.name for column in where.find_all(exp.Column)}) if where else []
    return tables, columns, where_columns, True


def _mapping(method) -> tuple[str | None, str | None]:
    http_methods = {
        "GetMapping": "GET",
        "PostMapping": "POST",
        "PutMapping": "PUT",
        "DeleteMapping": "DELETE",
        "PatchMapping": "PATCH",
        "RequestMapping": "REQUEST",
    }
    for annotation in method.annotations or []:
        name = _annotation_name(annotation).removeprefix("org.springframework.web.bind.annotation.")
        if name in http_methods:
            return http_methods[name], _annotation_text(annotation.element)
    return None, None


def _annotation_text(element) -> str | None:
    if isinstance(element, javalang.tree.Literal) and isinstance(element.value, str):
        value = element.value
        return value[1:-1] if value.startswith('"') and value.endswith('"') else None
    if isinstance(element, javalang.tree.ElementArrayValue):
        values = element.values or []
        # The API represents a single route. Do not silently discard alternatives.
        return _annotation_text(values[0]) if len(values) == 1 else None
    if isinstance(element, list):
        for pair in element:
            if getattr(pair, "name", None) in {"value", "path"}:
                return _annotation_text(getattr(pair, "value", None))
    return None


def outline(index: CodeIndex) -> str:
    """按文件列出已经解析到的类型和成员。解析失败或跳过的文件不补符号。"""
    lines = ["# 模块大纲", ""]
    if not index.files:
        lines.append("没有已提交的文件。")
        lines.append("")
        return "\n".join(lines)
    for file in index.files:
        lines.append(f"## {file['path']}")
        lines.append("")
        if not file.get("parsed"):
            if file.get("skipped"):
                lines.append(f"- 未解析：{file['skipped']}")
            else:
                lines.append("- 解析失败，没有记录符号")
            lines.append("")
            continue
        wrote = False
        for item in file.get("types") or []:
            wrote = True
            lines.append(f"- {item['kind']} `{item['name']}`")
            for label, key in (
                ("constant", "constants"),
                ("constructor", "constructors"),
                ("field", "fields"),
                ("method", "methods"),
            ):
                for member in item.get(key) or []:
                    marks = []
                    if member.get("override"):
                        marks.append("@Override")
                    if member.get("deprecated"):
                        marks.append("@Deprecated")
                    if member.get("frozen") is True:
                        marks.append("frozen")
                    shown = "component" if key == "fields" and member.get("component") is True else label
                    suffix = f" {' '.join(marks)}" if marks else ""
                    lines.append(f"  - {shown} `{member['name']}`{suffix}")
        for stmt in file.get("statements") or []:
            wrote = True
            lines.append(f"- {stmt['operation']} `{stmt['id']}`")
        if not wrote:
            lines.append("- 没有解析到类型")
        lines.append("")
    return "\n".join(lines)


def structure(index: CodeIndex) -> dict:
    """只返回已经解析到的类型和关系，不补不存在的节点。"""
    nodes = [
        {"id": f"{item['path']}::{item['name']}", "name": item["name"], "status": "exact", "path": item["path"]}
        for item in index.types()
    ]
    edges = [
        {"source": rel["source"], "target": rel["target"], "kind": rel["kind"], "status": rel["status"], "path": rel["path"], "line": rel["line"]}
        for rel in index.relations()
    ]
    return {"nodes": nodes, "edges": edges}


class ScanStore:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("CREATE TABLE IF NOT EXISTS scans (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def ids(self) -> list[str]:
        return [row[0] for row in self.conn.execute("SELECT id FROM scans")]

    def save(self, scan_id: str, index: CodeIndex) -> None:
        payload = json.dumps({"files": index.files, "issues": index.issues}, ensure_ascii=False)
        self.conn.execute("INSERT OR REPLACE INTO scans VALUES (?, ?)", (scan_id, payload))
        self.conn.commit()

    def load(self, scan_id: str) -> CodeIndex | None:
        row = self.conn.execute("SELECT payload FROM scans WHERE id=?", (scan_id,)).fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        index = CodeIndex()
        index.files = data["files"]
        index.issues = data["issues"]
        return index
