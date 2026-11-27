"""Capture installed script code and validate its execution metadata."""

from __future__ import annotations

import builtins
import hashlib
import inspect
import marshal
import re
import sys
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from uuid import uuid4

from phone_agent.common.errors import AgentError
from phone_agent.knowledge.markdown import ScriptExecutionBinding, contract_hash


def _code(code):
    return code.replace(
        co_filename="<skill>",
        co_consts=tuple(_code(value) if isinstance(value, CodeType) else value for value in code.co_consts),
    )


def _loaded_identity(modules):
    facts = {}
    owners = {module.__name__: original for original, module in modules.items()}
    for original, module in modules.items():
        facts[original + ":aliases"] = {
            name: (owners[value.__module__], value.__name__)
            for name, value in vars(module).items()
            if isinstance(value, FunctionType)
            and value.__module__ in owners
            and value.__module__ != module.__name__
        }
        functions = []
        for value in vars(module).values():
            if inspect.isclass(value) and value.__module__ == module.__name__:
                functions.extend(vars(value).values())
            else:
                functions.append(value)
        for value in functions:
            if isinstance(value, (classmethod, staticmethod)):
                value = value.__func__
            if isinstance(value, FunctionType) and value.__module__ == module.__name__:
                if value.__globals__ is not vars(module):
                    raise AgentError("E_SKILL_CODE_IDENTITY", "Script function globals changed")
                facts[original + ":" + value.__qualname__] = {
                    "code": hashlib.sha256(marshal.dumps(_code(value.__code__), 2)).hexdigest(),
                    "defaults": value.__defaults__,
                    "kwdefaults": value.__kwdefaults__,
                }
        facts[original + ":constants"] = {
            key: value
            for key, value in vars(module).items()
            if not key.startswith("__") and isinstance(value, (str, int, float, bool, type(None)))
        }
    return contract_hash(facts)


def _sources(script_path, modules):
    path = Path(script_path).resolve(strict=True)
    scripts = next((p for p in path.parents if p.name == "scripts"), None)
    if scripts is None or path.suffix != ".py":
        raise AgentError("E_INVALID_PATH", "Skill entry must be a Python file under scripts/")
    entry_key = "script:" + path.relative_to(scripts.parent).as_posix()
    package_root = Path(__file__).resolve().parents[2]
    sources, paths = {}, {}
    for name in modules:
        if name in sources or not re.fullmatch(r"phone_agent(?:\.[A-Za-z_]\w*)+", name):
            raise AgentError("E_SKILL_BINDING", "Invalid or duplicate packaged dependency")
        source = (package_root / (name.replace(".", "/") + ".py")).resolve()
        if not source.is_relative_to(package_root):
            raise AgentError("E_INVALID_PATH", "Packaged dependency escapes the software root")
        paths[name], sources[name] = source, source.read_bytes()
    paths[entry_key], sources[entry_key] = path, path.read_bytes()
    return entry_key, paths, sources


@dataclass(frozen=True)
class FrozenScript:
    modules: dict[str, ModuleType]
    source_manifest: dict[str, str]
    code_identity: str
    params_schema: dict
    script_path: Path
    entry_key: str
    params_model: object = None
    verifier: object = None
    session_requirement: object = None

    @property
    def entry(self):
        return self.modules[self.entry_key]

    @property
    def function(self):
        return self.entry.run

    def validate(self, binding):
        binding = ScriptExecutionBinding.model_validate(binding)
        if (
            self.params_model is None
            or self.verifier is None
            or binding.source_manifest != self.source_manifest
            or binding.code_identity != self.code_identity
            or _loaded_identity(self.modules) != self.code_identity
            or binding.params_schema != self.params_schema
            or getattr(self.entry, "PARAMS_MODEL", None) is not self.params_model
            or getattr(self.entry, "VERIFIER", None) is not self.verifier
            or getattr(self.entry, "REQUIRES_SESSION", None) is not self.session_requirement
            or self.params_model.model_json_schema() != self.params_schema
        ):
            raise AgentError("E_SKILL_CODE_IDENTITY", "Loaded script code/schema differs from its metadata")
        for module in self.modules.values():
            for value in vars(module).values():
                if isinstance(value, FunctionType):
                    if value.__module__ in self.modules:
                        raise AgentError(
                            "E_SKILL_CODE_IDENTITY", "Script dependency escaped its captured bundle"
                        )
                    owner = next((m for m in self.modules.values() if m.__name__ == value.__module__), None)
                    if owner is not None and getattr(owner, value.__name__, None) is not value:
                        raise AgentError("E_SKILL_CODE_IDENTITY", "Script dependency alias changed")
        self.verifier.validate_policy(deepcopy(binding.policy), deepcopy(self.params_schema))
        return binding

    def parse_params(self, binding, params):
        if binding is not None:
            binding = self.validate(binding)
        elif self.params_model is not None and (
            getattr(self.entry, "PARAMS_MODEL", None) is not self.params_model
            or self.params_model.model_json_schema() != self.params_schema
        ):
            raise AgentError("E_SKILL_CODE_IDENTITY", "Loaded script parameter model/schema changed")
        if self.params_model is None:
            return params
        try:
            normalized = self.params_model.model_validate(params).model_dump(mode="json")
        except Exception as exc:
            raise AgentError(
                "E_INVALID_SKILL_PARAMS", "Invalid script Skill parameters", reason=str(exc)
            ) from exc
        if binding is not None:
            self.verifier.validate_invocation(deepcopy(binding.policy), normalized)
        return normalized

    def requires_session(self, params):
        if getattr(self.entry, "REQUIRES_SESSION", None) is not self.session_requirement:
            raise AgentError("E_SKILL_CODE_IDENTITY", "Script session requirement changed")
        if self.session_requirement is None:
            return False
        required = self.session_requirement(deepcopy(params))
        if not isinstance(required, bool):
            raise AgentError("E_SKILL_BINDING", "REQUIRES_SESSION must return a boolean")
        return required


def freeze_script(script_path, *, modules=()) -> FrozenScript:
    """Compile the real entry and explicit packaged dependencies once per session.

    Bound scripts export PARAMS_MODEL and VERIFIER. Ordinary scripts only need
    async run(runtime, params), including an imported run as in existing Skills.
    Dependency resolution is lazy and independent of manifest key order.
    """
    entry_key, paths, sources = _sources(script_path, modules)
    loaded, loading = {}, set()
    prefix = "_phone_skill_" + uuid4().hex

    def captured_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 0 and name in sources:
            if not fromlist:
                raise AgentError("E_SKILL_BINDING", "Captured dependencies require from-import")
            return load_module(name)
        children = [name + "." + child for child in fromlist or ()]
        if level == 0 and any(child in sources for child in children):
            proxy = ModuleType(name)
            for child, full in zip(fromlist, children, strict=True):
                if full not in sources:
                    raise AgentError("E_SKILL_BINDING", "Uncaptured script dependency")
                setattr(proxy, child, load_module(full))
            return proxy
        if modules and level == 0 and name.startswith("phone_agent.skills."):
            raise AgentError("E_SKILL_BINDING", "Business dependency is missing from the source manifest")
        return builtins.__import__(name, globals, locals, fromlist, level)

    def load_module(name):
        if name in loading:
            raise AgentError("E_SKILL_BINDING", "Circular captured dependency")
        if name in loaded:
            return loaded[name]
        module = ModuleType(f"{prefix}_{len(loaded)}")
        module.__package__ = "" if name == entry_key else name.rsplit(".", 1)[0]
        module.__file__ = str(paths[name])
        module.__dict__["__builtins__"] = {**vars(builtins), "__import__": captured_import}
        loaded[name] = module
        loading.add(name)
        sys.modules[module.__name__] = module
        try:
            exec(compile(sources[name], str(paths[name]), "exec", dont_inherit=True), vars(module))
        finally:
            loading.remove(name)
        return module

    try:
        for name in sources:
            load_module(name)
        entry = loaded[entry_key]
        function = getattr(entry, "run", None)
        if not function or not inspect.iscoroutinefunction(function):
            raise AgentError("E_SKILL", "Skill script must define async def run(runtime, params)")
        model, verifier = getattr(entry, "PARAMS_MODEL", None), getattr(entry, "VERIFIER", None)
        session_requirement = getattr(entry, "REQUIRES_SESSION", None)
        if session_requirement is not None and not callable(session_requirement):
            raise AgentError("E_SKILL_BINDING", "REQUIRES_SESSION must be callable")
        schema = model.model_json_schema() if model is not None else {}
        if verifier is not None and verifier not in loaded.values():
            raise AgentError("E_SKILL_BINDING", "Verifier must be included in captured dependencies")
        return FrozenScript(
            loaded,
            {name: hashlib.sha256(source).hexdigest() for name, source in sources.items()},
            _loaded_identity(loaded),
            schema,
            Path(script_path).resolve(),
            entry_key,
            model,
            verifier,
            session_requirement,
        )
    finally:
        for module in loaded.values():
            sys.modules.pop(module.__name__, None)
