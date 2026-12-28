"""Generate checked Vela calls from local providers. No application code runs here."""

import re


def service(spec, requires):
    if not isinstance(spec, dict) or set(spec) - {"type", "lifetime", "inject"}:
        raise ValueError("Expected a service with type, lifetime and optional inject")
    name = spec.get("type")
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Za-z0-9_]{0,63}", name)
            or name in ("Result", "Blob")):
        raise ValueError("Use a service record name starting with a capital letter")
    lifetime = spec.get("lifetime", "scoped")
    if lifetime not in ("scoped", "singleton", "transient"):
        raise ValueError("Expected a scoped, singleton or transient service")
    inject = spec.get("inject", sorted(requires))
    if (not isinstance(inject, list) or not all(isinstance(k, str) and k in requires for k in inject)
            or len(set(inject)) != len(inject)):
        raise ValueError("Service dependencies must be distinct names listed in requires")
    return {"type": name, "lifetime": lifetime, "inject": inject}


def compatible(items):
    for item in items.values():
        spec = item.get("service")
        if not spec:
            continue
        for key in spec["inject"]:
            other = items.get(key, {}).get("service")
            if not other or (spec["lifetime"] == "singleton" and other["lifetime"] != "singleton"):
                return False
    return True


def bindings(items):
    typed = {key: item["service"] for key, item in items.items() if "service" in item}
    if not typed:
        return ""
    if not compatible(items):
        raise ValueError("Missing or incompatible service dependency")
    code = ""
    if any(v["lifetime"] != "transient" for v in typed.values()):
        code = """
extern fn containerRead(name: string, scope: u64) -> Result
extern fn containerWrite(name: string, scope: u64, encoded: string) -> Result
"""
    for key, spec in typed.items():
        name = f'{key}.{spec["type"]}'
        single = spec["lifetime"] == "singleton"
        scope = 2 if single else 1
        cached = spec["lifetime"] != "transient"
        signature = "" if single else "request: web.Request"
        args = [] if single else ["request"]
        code += f"\nfn resolve_{key}({signature}) -> Result<{name}> {{\n"
        if cached:
            code += f'''    cached = containerRead("{key}", {scope})?
    if cached != "" {{ return {key}.decodeService(slice(cached, 1, cached.len)?) }}
'''
        for dep in spec["inject"]:
            param = "" if typed[dep]["lifetime"] == "singleton" else "request"
            code += f"    dep_{dep} = resolve_{dep}({param})?\n"
            args.append(f"dep_{dep}")
        call = f'{key}.resolve({", ".join(args)})'
        if cached:
            code += f'''    value = {call}?
    containerWrite("{key}", {scope}, {key}.encodeService(value)?)?
    return success(value)
}}

fn replace_{key}(value: {name}) -> Result {{
    return containerWrite("{key}", 3, {key}.encodeService(value)?)
}}
'''
        else:
            code += f"    return {call}\n}}\n"
        prefix, request = ("", "") if single else ("request: web.Request, ", "request")
        code += f'''
fn inject_{key}({prefix}action: scoped fn({name}) -> web.Response) -> web.Response {{
    service = resolve_{key}({request})
    if !service.ok {{ return web.error(503, "Service unavailable") }}
    return action(service.value)
}}
'''
    return code


def scaffold(provider, spec):
    name = spec["type"]
    signature = "" if spec["lifetime"] == "singleton" else "request: web.Request"
    code = "import context\n" + ("import web\n" if signature else "")
    code += f'''
struct {name} {{
    label: string
}}

fn register() -> Result {{
    return success("")
}}

fn resolve({signature}) -> Result<{name}> {{
    return success({name}(context.configValue("{provider.upper()}", "ready")))
}}
'''
    if spec["lifetime"] != "transient":
        code += f'''
fn encodeService(value: {name}) -> Result {{
    return success(value.label)
}}

fn decodeService(label: string) -> Result<{name}> {{
    return success({name}(label))
}}
'''
    return code
