import pytest
import web.mention as mod

CASES = [
    ("mnt_recent_rank", (1,)),
    ("mnt_struct_node", (1,)),
    ("mnt_caret_rect", (1,)),
    ("mnt_range_delete", (1,)),
    ("mnt_backspace_priority", (1,)),
    ("mnt_request_gen", (1,)),
    ("load_mention", (1,)),
    ("build_mention", (1,)),
    ("render_mention", (1,)),
    ("validate_mention", (1,)),
    ("metrics_mention", (1,)),
    ("audit_mention", (1,)),
    ("fallback_mention", (1,)),
    ("determinism_mention", (1,)),
    ("replay_mention", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
