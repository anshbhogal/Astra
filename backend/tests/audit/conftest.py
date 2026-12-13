import sys
import types

def _stub(name, attrs=None):
    if name not in sys.modules:
        m = types.ModuleType(name)
        for k, v in (attrs or {}).items():
            setattr(m, k, v)
        sys.modules[name] = m
    return sys.modules[name]

try:
    import slowapi
except ImportError:
    class _Limiter:
        def __init__(self, *a, **k): pass
        def limit(self, *a, **k): return lambda fn: fn
    _stub("slowapi", {"Limiter": _Limiter, "_rate_limit_exceeded_handler": lambda *a, **k: None})
    _stub("slowapi.util", {"get_remote_address": lambda *a, **k: "127.0.0.1"})
    _stub("slowapi.errors", {"RateLimitExceeded": Exception})

try:
    import xgboost
except ImportError:
    _stub("xgboost", {"XGBClassifier": object, "XGBRegressor": object, "DMatrix": object})
