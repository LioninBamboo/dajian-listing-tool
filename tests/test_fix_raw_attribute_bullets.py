from scripts.fix_raw_attribute_bullets_20261213 import plan, strip_raw_attribute_bullets


def test_strip_removes_only_raw_rows():
    desc = (
        '<ul><li style="margin-bottom:10px">Gliding side trays keep essentials close.</li>\n'
        '<li style="margin-bottom:10px">Assembled Length (in.): 93.70</li>\n'
        '<li style="margin-bottom:10px">Assembled Width (in.): 82.28</li></ul>'
        "<table><tr><td>Assembled Length (in.)</td><td>93.7</td></tr></table>"
    )
    out, removed = strip_raw_attribute_bullets(desc)
    assert removed == ["Assembled Length (in.): 93.70", "Assembled Width (in.): 82.28"]
    assert "Gliding side trays" in out and "<td>93.7</td>" in out
    assert "(in.): 93.70" not in out


def test_plan_blocks_when_list_would_be_empty():
    p = plan({"offer": "<ul><li>Assembled Length (in.): 93.70</li></ul>"})
    assert p["problems"] == ["offer: a bullet list would become empty"]


def test_plan_noop_on_clean_description():
    p = plan({"offer": "<ul><li>Sturdy steel frame holds 1100 lb.</li></ul>"})
    assert p["new"] == {} and p["problems"] == []
