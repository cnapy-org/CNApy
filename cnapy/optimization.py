"""Flux and yield optimization without GUI dependencies (same computations as the corresponding dialogs).

The functions expect a COBRApy model into which the scenario has already been loaded (typically inside
``with model:``), see CnaApi.optimize_flux / CnaApi.optimize_yield. straindesign is imported lazily inside the
functions because importing it is slow and has side effects that should not happen at module import time.
"""
import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

import pandas as pd

SENSES = ("maximize", "minimize")


@dataclass(repr=False)
class OptimizationResult:
    """Result of a flux or yield optimization"""
    status: str  # solver status as reported by straindesign
    optimal: bool  # an optimum was found
    unbounded: bool  # unbounded (the flux distribution is then only an example) or, for yields, undefined
    objective_value: float  # nan if not available, +-inf if unbounded
    fluxes: pd.Series  # example/optimal flux distribution (empty if there is none)
    scalable: Optional[bool]  # yield optimization: can the flux distribution be scaled indefinitely?
    message: str  # human-readable summary, the text the dialogs show in their message boxes
    raw: Any  # the unmodified straindesign solution

    def __repr__(self) -> str:
        return f"OptimizationResult(status={self.status!r}, objective_value={self.objective_value}, " \
               f"message={self.message!r})"


def _check_sense(sense: str):
    if sense not in SENSES:
        raise ValueError(f"sense must be one of {SENSES}, got {sense!r}")


def _expression(expr, reaction_ids: Optional[Iterable[str]]) -> str:
    """expr is a string like "1.0 R1 - R2" or a dict {reaction_id: coefficient}; returns a validated string"""
    from straindesign import linexpr2dict, linexprdict2str
    if not isinstance(expr, str):
        expr = linexprdict2str(dict(expr))
    if reaction_ids is not None:
        try:
            return linexprdict2str(linexpr2dict(expr, list(reaction_ids)))
        except Exception as e:  # straindesign raises various unspecified exception types for bad expressions
            raise ValueError(f"Invalid expression {expr!r}: {e}") from e
    return expr


def _to_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _fluxes(sol) -> pd.Series:
    fluxes = getattr(sol, "fluxes", None)
    return pd.Series(dict(fluxes) if fluxes else {}, dtype=float)


def optimize_flux_expression(model, expr, sense: str = "maximize",
                             reaction_ids: Optional[Iterable[str]] = None) -> OptimizationResult:
    """Maximize or minimize a linear flux expression (see FluxOptimizationDialog)."""
    from straindesign import fba
    from straindesign.names import OPTIMAL, UNBOUNDED
    _check_sense(sense)
    expr = _expression(expr, reaction_ids)
    sol = fba(model, obj=expr, obj_sense=sense)
    objective = _to_float(sol.objective_value)
    optimal = sol.status == OPTIMAL
    unbounded = sol.status == UNBOUNDED
    if unbounded:
        message = f'Flux expression "{expr}" is unbounded, the flux distribution is only an example ' \
                  "(parts of it can be scaled indefinitely)."
    elif optimal:
        message = f"Optimum ({expr}): {round(objective, 9)}"
    else:
        message = f"No solution found (solver status: {sol.status}), the scenario may be infeasible."
    return OptimizationResult(sol.status, optimal, unbounded, objective, _fluxes(sol), None, message, sol)


def _solver_name(model) -> Optional[str]:
    from straindesign import avail_solvers
    found = re.search("(" + "|".join(avail_solvers) + ")", model.solver.interface.__name__)
    return found[0] if found is not None else None


def optimize_yield(model, numerator, denominator, sense: str = "maximize",
                   reaction_ids: Optional[Iterable[str]] = None) -> OptimizationResult:
    """Maximize or minimize the yield numerator/denominator of two linear flux expressions
    (see YieldOptimizationDialog)."""
    from straindesign import yopt
    from straindesign.names import OPTIMAL, UNBOUNDED
    _check_sense(sense)
    numerator = _expression(numerator, reaction_ids)
    denominator = _expression(denominator, reaction_ids)
    sol = yopt(model, obj_num=numerator, obj_den=denominator, obj_sense=sense, solver=_solver_name(model))
    objective = _to_float(sol.objective_value)
    optimal = sol.status == OPTIMAL
    unbounded = sol.status == UNBOUNDED
    scalable = getattr(sol, "scalable", None)
    example = " The shown example flux distribution can be scaled indefinitely."
    if unbounded and math.isinf(objective):
        message = f'{sense.capitalize()} yield is unbounded: the numerator "{numerator}" is unbounded.' + example
    elif unbounded:  # nan
        message = f'{sense.capitalize()} yield is undefined: the denominator "{denominator}" can take the value 0, ' \
                  "as in the shown example flux distribution."
    elif optimal:
        message = f"{sense.capitalize()} yield ({numerator}) / ({denominator}): {round(objective, 9)}"
        if scalable:
            message += "\n" + example.strip()
    else:
        message = f"No solution found (solver status: {sol.status}), the scenario may be infeasible."
    return OptimizationResult(sol.status, optimal, unbounded, objective, _fluxes(sol), scalable, message, sol)
