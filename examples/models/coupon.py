"""The reviewed model of the code of a coupon."""


def normalize(text: str) -> str:
    """Remove the spaces at both ends, and use capital letters."""
    first, last = 0, len(text)
    while first < last and text[first] == " ":
        first += 1
    while first < last and text[last - 1] == " ":
        last -= 1
    return text[first:last].upper()
