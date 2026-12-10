"""Extract the ETROC name used for interactive measurements."""


def canonical_sample_name(value: str) -> str:
    """Preserve the ETROC spelling in a bare name, Gel-Pak label, or BBQC label."""
    name = value.split(":", 1)[0].split(" + ", 1)[0].strip()
    if not name:
        raise ValueError("Enter an ETROC name, for example W15-19")
    return name
