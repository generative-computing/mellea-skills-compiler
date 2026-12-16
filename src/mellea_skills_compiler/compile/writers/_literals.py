"""Python string-literal rendering shared by the deterministic writers."""


def _triple_quote_safe(value: str) -> bool:
    """True if a triple-quoted literal of `value` evaluates back to exactly `value` once written to a source file."""
    return (
        '"""' not in value
        # a backslash would be read as an escape sequence
        and "\\" not in value
        # a trailing quote would run into the closing quotes
        and not value.endswith('"')
        # carriage returns and other control characters do not survive the source file
        and all(c in "\n\t" or c.isprintable() for c in value)
    )


def str_literal(value: str) -> str:
    """Render `value` as a Python literal that evaluates back to exactly `value`.

    Multi-line strings are triple-quoted for readability when that is safe;
    everything else uses repr().
    """
    if "\n" in value and _triple_quote_safe(value):
        return f'"""{value}"""'
    return repr(value)
