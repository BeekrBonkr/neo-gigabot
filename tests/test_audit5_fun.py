

def test_F_269_the_memorial_style_carries_its_photo_credit():
    """Audit 5, F-269: the memorial photo is CC BY 2.0; its credit goes with every quote made in the style."""
    from utils import quote_styles

    assert "Jules & Jenny" in quote_styles.STYLES["plaque"].credit and "CC BY 2.0" in quote_styles.STYLES["plaque"].credit
    assert all(not style.credit for key, style in quote_styles.STYLES.items() if key != "plaque")
