from pathlib import Path

TRACKER = Path(__file__).resolve().parents[1] / "src" / "pages" / "networth_tracker.py"


def test_unselected_tab_labels_have_explicit_contrast():
    css = TRACKER.read_text()
    assert '.stTabs [data-baseweb="tab"]' in css
    assert "color: #31333F !important;" in css
    assert '.stTabs [data-baseweb="tab"] p' in css
    assert '.stTabs [aria-selected="true"] p' in css
    assert "color: white !important;" in css
