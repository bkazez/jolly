"""A module that loads at its first use. Most `board` commands need few of the modules the program lists at its top,
and every import costs processor time at every start."""
import importlib.util
import sys


def lazy(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.find_spec(name)
    spec.loader = importlib.util.LazyLoader(spec.loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
