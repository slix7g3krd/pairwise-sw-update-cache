import pytest
import web.swupdate as mod

CASES = [
    ("swu_waiting_takeover", (1,)),
    ("swu_activate_prompt", (1,)),
    ("swu_rollback", (1,)),
    ("swu_request_version", (1,)),
    ("swu_build_fingerprint", (1,)),
    ("swu_cache_purge", (1,)),
    ("load_swupdate", (1,)),
    ("build_swupdate", (1,)),
    ("render_swupdate", (1,)),
    ("validate_swupdate", (1,)),
    ("metrics_swupdate", (1,)),
    ("audit_swupdate", (1,)),
    ("fallback_swupdate", (1,)),
    ("determinism_swupdate", (1,)),
    ("replay_swupdate", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
