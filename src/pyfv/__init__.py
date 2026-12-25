"""Prove that Python code gives the same result as a reviewed model."""

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pyfv.isolation import Untranslatable
    from pyfv.proving import Report, prove
    from pyfv.solve import Answer, Check, Status

__all__ = ["Answer", "Check", "Report", "Status", "Untranslatable", "prove"]

PLACES = {"Untranslatable": "isolation", "Report": "proving", "prove": "proving"}


def __getattr__(name: str) -> object:
    """Import a part of py-fv when somebody uses it.

    The command `pyfv` must start without any other module. See `cli`.
    """
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{PLACES.get(name, 'solve')}"), name)
