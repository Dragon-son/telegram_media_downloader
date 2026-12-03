"""Restricted rule language shared by host validation and isolated workers.

This reduces capabilities; it is NOT a hostile-code sandbox or an OS boundary.
"""
import ast
import hashlib
import html
import re
import unicodedata

MAX_CODE_BYTES = 65536
ALLOWED_MODULES = {"json": {"dumps", "loads"}, "re": {"compile", "escape", "findall", "finditer", "fullmatch", "match", "search", "split", "sub", "subn", "IGNORECASE", "MULTILINE", "DOTALL", "I", "M", "S"}, "math": {"ceil", "floor", "sqrt", "isfinite", "fabs", "log", "log10", "pow", "pi", "e"}}
FORBIDDEN_NAMES = {
    "open", "exec", "eval", "compile", "input", "breakpoint", "help", "exit", "quit",
    "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr", "hasattr",
    "type", "object", "super", "classmethod", "staticmethod", "property", "memoryview",
    "print", "__import__", "builtins", "os", "sys", "subprocess", "importlib",
}
# A positive list is intentional: public generator/frame/traceback attributes
# (gi_frame, f_back, tb_frame, ...) can escape dunder-only deny lists.
SAFE_ATTRIBUTES = set("""
capitalize casefold center count encode decode endswith expandtabs find index
isalnum isalpha isascii isdecimal isdigit isidentifier islower isnumeric
isprintable isspace istitle isupper join ljust lower lstrip maketrans partition
removeprefix removesuffix replace rfind rindex rjust rpartition rsplit rstrip
split splitlines startswith strip swapcase title translate upper zfill
clear copy fromkeys get items keys pop popitem setdefault update values
append extend insert remove reverse sort add difference difference_update
discard intersection intersection_update isdisjoint issubset issuperset
symmetric_difference symmetric_difference_update union hex fromhex
group groups groupdict start end span regs lastgroup lastindex string pattern flags
real imag conjugate numerator denominator bit_count bit_length to_bytes from_bytes
as_integer_ratio is_integer args add_note
""".split()) | set().union(*ALLOWED_MODULES.values())
ALLOWED_NODES = {
    "Module", "Import", "ImportFrom", "alias", "FunctionDef", "arguments", "arg",
    "Return", "Assign", "AnnAssign", "AugAssign", "Expr", "Pass", "If", "IfExp",
    "For", "While", "Break", "Continue", "Try", "ExceptHandler", "Raise", "Assert",
    "Name", "Load", "Store", "Constant", "List", "Tuple", "Dict", "Set", "Subscript",
    "Slice", "Attribute", "Call", "keyword", "BinOp", "UnaryOp", "BoolOp", "Compare",
    "JoinedStr", "FormattedValue", "ListComp", "SetComp", "DictComp", "GeneratorExp",
    "comprehension", "Lambda", "Starred", "NamedExpr", "Add", "Sub", "Mult", "Div",
    "FloorDiv", "Mod", "Pow", "LShift", "RShift", "BitOr", "BitXor", "BitAnd", "MatMult",
    "Invert", "Not", "UAdd", "USub", "And", "Or", "Eq", "NotEq", "Lt", "LtE", "Gt",
    "GtE", "Is", "IsNot", "In", "NotIn",
}


def validate_code(code):
    errors = []
    try:
        valid_size = isinstance(code, str) and len(code.encode("utf-8")) <= MAX_CODE_BYTES
    except UnicodeError:
        valid_size = False
    if not valid_size:
        return {"valid": False, "errors": ["Script must be UTF-8 text of at most 65536 bytes"]}
    try:
        tree = ast.parse(code, filename="<organizer-rule>")
        nodes = list(ast.walk(tree))
        if len(nodes) > 12000:
            return {"valid": False, "errors": ["Script AST is too large"]}
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        return {"valid": False, "errors": ["Invalid Python syntax: " + str(error)[:300]]}
    for node in nodes:
        kind = node.__class__.__name__
        if kind not in ALLOWED_NODES:
            errors.append("Forbidden syntax: " + kind)
        if isinstance(node, ast.Name) and (node.id.startswith("__") or node.id in FORBIDDEN_NAMES):
            errors.append("Forbidden capability/name: " + node.id)
        if isinstance(node, ast.Attribute) and node.attr not in SAFE_ATTRIBUTES:
            errors.append("Forbidden attribute: " + node.attr)
        if isinstance(node, (ast.FunctionDef, ast.arg)):
            name = node.name if isinstance(node, ast.FunctionDef) else node.arg
            if name.startswith("__") or name in FORBIDDEN_NAMES:
                errors.append("Forbidden binding: " + name)
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            errors.append("Function decorators are not supported")
        if isinstance(node, ast.comprehension) and node.is_async:
            errors.append("Async comprehensions are not supported")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    errors.append("Import not permitted: " + alias.name)
                if alias.asname and (alias.asname.startswith("__") or alias.asname in FORBIDDEN_NAMES):
                    errors.append("Forbidden import alias")
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in ALLOWED_MODULES:
                errors.append("Import not permitted: " + str(node.module))
            else:
                for alias in node.names:
                    if alias.name not in ALLOWED_MODULES[node.module] or (alias.asname and (alias.asname.startswith("__") or alias.asname in FORBIDDEN_NAMES)):
                        errors.append("Imported capability not permitted: " + alias.name)
    definitions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    signatures = [(["parse"], 2), (["plan", "organize_plan"], 3)]
    if "match" in definitions:
        signatures.append((["match"], 2))
    for names, arity in signatures:
        function = next((definitions[name] for name in names if name in definitions), None)
        if function is None:
            errors.append("Missing function: " + names[0])
        elif len(function.args.posonlyargs) + len(function.args.args) != arity or function.args.vararg or function.args.kwarg or function.args.kwonlyargs:
            errors.append(names[0] + " must accept exactly " + str(arity) + " positional arguments")
    return {"valid": not errors, "errors": list(dict.fromkeys(errors))[:30]}


def supports_match(code):
    """Discover an optional entry point without importing/executing the rule."""
    return any(isinstance(node, ast.FunctionDef) and node.name == "match"
               for node in ast.parse(code).body)


def normalize_match(value):
    """Strict bounded decision contract shared by worker and host transport."""
    if not isinstance(value, dict) or set(value) - {"status", "reason", "metadata"}:
        raise ValueError("match must return {status, reason, metadata?}")
    status, reason = value.get("status"), value.get("reason")
    if not isinstance(status, str) or status not in {"matched", "unmatched", "rejected"}:
        raise ValueError("Invalid match status")
    if (not isinstance(reason, str) or len(reason.encode("utf-8")) > 512
            or any(ord(c) < 32 or ord(c) == 127 for c in reason)):
        raise ValueError("match.reason must be safe text of at most 512 bytes")
    result = {"status": status, "reason": reason}
    if "metadata" in value:
        metadata = value["metadata"]
        if not isinstance(metadata, dict) or set(metadata) - {"title", "author", "plot"}:
            raise ValueError("Invalid match metadata fields")
        for key, item in metadata.items():
            if not isinstance(item, str) or len(item.encode("utf-8")) > 65536:
                raise ValueError("match metadata must be bounded text")
        result["metadata"] = dict(metadata)
    return result


def safe_component(value, fallback="untitled", max_bytes=180):
    """Portable Unicode filename component with collision-aware byte truncation."""
    max_bytes = max(24, min(int(max_bytes), 240))
    value = unicodedata.normalize("NFC", str(value))
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", value).strip(" .")
    if not value or value in {".", ".."}:
        value = str(fallback)
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", value).strip(" .") or "untitled"
    if value.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(n) for n in range(1, 10)), *("LPT" + str(n) for n in range(1, 10))}:
        value = "_" + value
    data = value.encode("utf-8")
    if len(data) > max_bytes:
        suffix = "~" + hashlib.sha256(data).hexdigest()[:10]
        value = data[:max_bytes - len(suffix)].decode("utf-8", errors="ignore").rstrip(" .") + suffix
    return value


def xml_escape(value):
    text = "".join(c for c in str(value) if c in "\t\n\r" or 0x20 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF)
    return html.escape(text, quote=True)
