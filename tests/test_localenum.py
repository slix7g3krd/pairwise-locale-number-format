import pytest
import web.localenum as mod

CASES = [
    ("lcn_precision_setting", (1,)),
    ("lcn_date_locale", (1,)),
    ("lcn_parse_sep", (1,)),
    ("lcn_bignum_string", (1,)),
    ("lcn_repaint_all", (1,)),
    ("lcn_single_source", (1,)),
    ("load_localenum", (1,)),
    ("build_localenum", (1,)),
    ("render_localenum", (1,)),
    ("validate_localenum", (1,)),
    ("metrics_localenum", (1,)),
    ("audit_localenum", (1,)),
    ("fallback_localenum", (1,)),
    ("determinism_localenum", (1,)),
    ("replay_localenum", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
