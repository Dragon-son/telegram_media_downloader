"""Private isolated-process entry point. Never import rule code into the host."""
import builtins
import importlib
import importlib.util
import json
from pathlib import Path
import resource
import sys
import types


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    if hasattr(resource, "RLIMIT_NPROC"):
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    spec = importlib.util.spec_from_file_location("rule_policy", Path(__file__).with_name("_policy.py"))
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load trusted rule policy")
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    request = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024 + 1))
    checked = policy.validate_code(request["code"])
    if not checked["valid"]:
        raise ValueError("; ".join(checked["errors"]))
    modules = {}
    for name, fields in policy.ALLOWED_MODULES.items():
        module = importlib.import_module(name)
        modules[name] = types.SimpleNamespace(**{key: getattr(module, key) for key in fields})

    def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name not in modules:
            raise ImportError("Module is not permitted")
        return modules[name]

    names = ("abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "frozenset", "int", "isinstance", "len", "list", "map", "max", "min", "next", "ord", "chr", "range", "repr", "reversed", "round", "set", "slice", "sorted", "str", "sum", "tuple", "zip", "Exception", "ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError", "AssertionError", "StopIteration")
    safe_builtins = {name: getattr(builtins, name) for name in names}
    safe_builtins["__import__"] = safe_import
    scope = {"__builtins__": safe_builtins, "safe_component": policy.safe_component, "xml_escape": policy.xml_escape}
    exec(compile(request["code"], "<organizer-rule>", "exec"), scope, scope)
    action = request.get("action", "plan")
    if action not in ("match", "plan"):
        raise ValueError("Invalid worker action")
    if policy.supports_match(request["code"]):
        matcher = scope.get("match")
        if not callable(matcher):
            raise ValueError("Missing match function")
        decision = policy.normalize_match(matcher(request["message"], request["options"]))
        if action == "match" or decision["status"] != "matched":
            sys.stdout.write(json.dumps({"decision": decision}, ensure_ascii=False, allow_nan=False))
            return
    elif action == "match":
        sys.stdout.write(json.dumps({"decision": {"status": "unsupported", "reason": "Rule has no match entry point"}}))
        return
    parsed = scope["parse"](request["message"], request["options"])
    if not isinstance(parsed, dict):
        raise ValueError("parse must return a JSON object")
    # A JSON roundtrip prevents live Python capabilities from crossing phases.
    parsed = json.loads(json.dumps(parsed, ensure_ascii=False, allow_nan=False))
    planner = scope.get("plan", scope.get("organize_plan"))
    if not callable(planner):
        raise ValueError("Missing plan function")
    planned = planner(request["message"], parsed, request["options"])
    encoded = json.dumps({"parsed": parsed, "plan": planned}, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("Rule result exceeds 2 MiB")
    sys.stdout.write(encoded)


if __name__ == "__main__":
    try:
        main()
    except BaseException as error:
        # No tracebacks, paths, environment or local values leave the worker.
        sys.stdout.write(json.dumps({"error": type(error).__name__ + ": " + str(error)[:400]}, ensure_ascii=True))
        sys.exit(1)
