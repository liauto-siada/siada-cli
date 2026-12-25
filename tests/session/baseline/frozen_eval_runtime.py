"""Load frozen Python method bodies for same-process, interleaved SDK comparisons."""
import hashlib
import importlib
import subprocess
import sys
import types
from pathlib import Path

BASELINE = "7084b9c2410038561de0aecb4c6dd558b199f158"
CLASSES = {
    "siada.foundation.agent_logging": "LoggingRunner",
    "siada.services.file_session": "FileSession",
    "siada.services.model_wrapper": "ModelWrapper",
    "siada.services.siada_runner": "SiadaRunner",
    "siada.agent_hub.siada_agent": "SiadaAgent",
    "siada.agent_hub.hooks.siada_run_hooks": "SiadaRunHooks",
}


class _RemovedWaitingSpinner:
    """Stand-in for the console spinner removed after the pinned baseline.

    The historical ``siada_runner`` imports ``WaitingSpinner`` at module level.
    Only that import must resolve to replay its class bodies; the frozen
    methods under test never start a spinner.
    """

    def __init__(self, *args, **kwargs):
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class _RemovedRepoMapDependency:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Frozen session replay cannot run the removed repo-map feature")


def frozen_switch(monkeypatch):
    root = Path(__file__).resolve().parents[3]
    # Keep the baseline's module-level import resolvable without reintroducing
    # the removed class into the production module.
    from siada.support import spinner as spinner_module

    monkeypatch.setattr(
        spinner_module, "WaitingSpinner", _RemovedWaitingSpinner, raising=False
    )
    # The removed repo-map imports are required to load the pinned class.
    # An attempted repo-map call makes the offline replay fail explicitly.
    for suffix, symbol in (("repo_map", "RepoMap"), ("token_counter", "TokenCounterModel"), ("io", "SilentIO")):
        module_name = f"siada.tools.coder.repo_map.{suffix}"
        try:
            spec = importlib.util.find_spec(module_name)
        except ModuleNotFoundError:
            spec = None
        if spec is None:
            placeholder = types.ModuleType(module_name)
            setattr(placeholder, symbol, _RemovedRepoMapDependency)
            monkeypatch.setitem(sys.modules, module_name, placeholder)
    changes, hashes = [], {}
    for module_name, class_name in CLASSES.items():
        path = module_name.replace(".", "/") + ".py"
        source = subprocess.check_output(["git", "show", f"{BASELINE}:{path}"], cwd=root)
        hashes[path] = hashlib.sha256(source).hexdigest()
        name = f"{module_name}_frozen_review"
        module = types.ModuleType(name)
        module.__package__ = module_name.rpartition(".")[0]
        module.__file__ = f"{BASELINE}:{path}"
        monkeypatch.setitem(sys.modules, name, module)
        exec(compile(source, module.__file__, "exec"), module.__dict__)
        current = getattr(importlib.import_module(module_name), class_name)
        frozen = getattr(module, class_name)
        # Original method globals must refer to the same runtime class.
        setattr(module, class_name, current)
        for attr, value in frozen.__dict__.items():
            if isinstance(value, (types.FunctionType, staticmethod, classmethod)) and attr in current.__dict__:
                function = value.__func__ if isinstance(value, (staticmethod, classmethod)) else value
                # Zero-argument super() carries a __class__ closure in Python.
                while function is not None:
                    for freevar, cell in zip(function.__code__.co_freevars, function.__closure__ or ()):
                        if freevar == "__class__":
                            cell.cell_contents = current
                    function = getattr(function, "__wrapped__", None)
                original = current.__dict__[attr]
                monkeypatch.setattr(current, attr, original)
                changes.append((current, attr, original, value))

    def select(original):
        for cls, name, current, frozen in changes:
            setattr(cls, name, frozen if original else current)
    return select, {"commit": BASELINE, "method_source_sha256": hashes}