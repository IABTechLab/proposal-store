"""The conformance kit: one check per interface outside companies build against.

Each check plugs the candidate into a store, runs it the way the store does and returns a list
of problems; an empty list means it conforms. `proposal-store conformance` runs them from the
command line. See CONFORMANCE.md at the repository root for what each one checks.
"""

from .adapter import check_adapter, check_record_adapter
from .agents import check_agent
from .demand import check_demand_adapter, standard_reports
from .execution import check_execution_adapter
from .modules import check_module

__all__ = [
    "check_adapter",
    "check_agent",
    "check_demand_adapter",
    "check_execution_adapter",
    "check_module",
    "check_record_adapter",
    "standard_reports",
]
