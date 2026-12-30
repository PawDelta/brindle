"""Declarative coding CLI definitions and their launch terms."""

from importlib import import_module
from pkgutil import iter_modules

from .provider import CodingProvider, ComplianceError, ToolSpec


def _discover() -> tuple[ToolSpec, ...]:
    specs = []
    names = {"claude", "codex", "antigravity", "agy", "opencode", "native", "shell", "subagent"}
    # The CLI also receives unqualified events such as pre-tool and permission-request.
    names.update({"await", "pre", "permission", "prompt", "session", "stop", "tool"})
    for module in sorted(iter_modules(__path__), key=lambda item: item.name):
        if module.name.startswith("_") or module.name == "provider":
            continue
        spec = import_module(f".{module.name}", __name__).SPEC
        if (not isinstance(spec, ToolSpec) or not spec.name or spec.name in names
                or spec.name.startswith(("agy-", "opencode-", "codex-"))
                or (spec.hook_main is not None and not callable(spec.hook_main))):
            raise ValueError(f"Invalid or duplicate coding tool in {module.name}")
        try:
            CodingProvider(spec).check_terms()
        except ComplianceError as exc:
            raise ComplianceError(f"{module.name}: {exc}") from exc
        names.add(spec.name)
        specs.append(spec)
    return tuple(specs)


SPECS = _discover()
