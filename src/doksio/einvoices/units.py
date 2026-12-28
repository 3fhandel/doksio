"""UN/ECE codes remain the stored and compared values."""

UNIT_LABELS = {
    "H87": ("ST", "Stück"),
    "C62": ("ST", "Einheit"),
    "XPK": ("PK", "Packung"),
    "XPA": ("PK", "Päckchen"),
    "XCT": ("KA", "Karton"),
    "XCR": ("KI", "Kiste"),
    "XBC": ("KI", "Flaschenkiste"),
    "XBO": ("FL", "Flasche"),
    "XBJ": ("EI", "Eimer"),
    "XPL": ("EI", "Eimer"),
    "XCA": ("DS", "Dose"),
    "XCX": ("DS", "Dose"),
    "XSA": ("SA", "Sack"),
    "XBG": ("BT", "Beutel"),
    "XBX": ("BX", "Box"),
    "XJR": ("GL", "Glas"),
    "XPU": ("TR", "Tray"),
    "XPX": ("PA", "Palette"),
    "XTU": ("TB", "Tube"),
    "XRO": ("RL", "Rolle"),
    "XBE": ("BD", "Bündel"),
    "KGM": ("kg", "Kilogramm"),
    "GRM": ("g", "Gramm"),
    "TNE": ("TO", "Tonne"),
    "LTR": ("LT", "Liter"),
    "MLT": ("ml", "Milliliter"),
    "MTQ": ("m³", "Kubikmeter"),
    "MTR": ("m", "Meter"),
    "CMT": ("cm", "Zentimeter"),
    "KMT": ("km", "Kilometer"),
    "MTK": ("m²", "Quadratmeter"),
    "HUR": ("Std.", "Stunde"),
    "DAY": ("Tg.", "Tag"),
    "PR": ("Paar", "Paar"),
}


def display_unit(code, settings):
    labels = UNIT_LABELS.get(code)
    if not labels or settings.unit_format == "original":
        return code
    return labels[1 if settings.unit_format == "long" else 0]


def matching_codes(term):
    return [
        code
        for code, labels in UNIT_LABELS.items()
        if any(label.casefold() == term.casefold() for label in labels)
    ]
