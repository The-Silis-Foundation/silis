"""
Silis CLI Package
Contains headless command-line flow, project wizards, and terminal user interfaces.
"""

from .main import handle_cli
from .project import run_interactive_init, run_cli_init, create_project_structure

_FLOW_EXPORTS = {"HeadlessASICRunner", "find_project_file", "resolve_tcl_input"}


def __getattr__(name):
    if name in _FLOW_EXPORTS:
        from . import flow as _flow
        return getattr(_flow, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "handle_cli",
    "HeadlessFlowRunner",
    "find_project_file",
    "resolve_tcl_input",
    "run_interactive_init",
    "run_cli_init",
    "create_project_structure",
]
