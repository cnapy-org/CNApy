"""API for CNApy's integrated IPython console.

The object ``cna`` in the console is a :class:`CnaApi`. It gives console users a small, documented and stable
entry point to the currently loaded project (model, scenario, results) and keeps the GUI in sync when they
change something. Attributes that are not defined here are forwarded to the MainWindow so that everything
that worked with the old ``cna`` (which was the MainWindow itself) keeps working.

This module deliberately imports no Qt code, so that it can be tested without a GUI.
"""
import ast
import importlib
import inspect
import math
import pickle
from collections.abc import Mapping, MutableMapping
from contextlib import contextmanager
from numbers import Real
from typing import Any, Dict, List, Tuple

_COLORINGS = {"default": "Default Coloring", "heat": "Heatmap coloring", "onoff": "On/Off coloring"}


def _parse_range(value) -> Tuple[float, float]:
    """number -> (x, x); (lb, ub) -> (lb, ub); strings like "5" or "(0, 5)" are accepted, too"""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            value = ast.literal_eval(value)
    if isinstance(value, Real):
        lb = ub = float(value)
    else:
        try:
            lb, ub = value
            lb, ub = float(lb), float(ub)
        except (TypeError, ValueError):
            raise ValueError(f"Cannot interpret {value!r} as a number or a (lower, upper) pair") from None
    if math.isnan(lb) or math.isnan(ub):
        raise ValueError("NaN is not a valid flux value")
    if lb > ub:
        raise ValueError(f"Lower value {lb} is larger than upper value {ub}")
    return (lb, ub)


class ScenarioProxy(MutableMapping):
    """Dictionary-like access to the flux values of the scenario, e.g. ``cna.scenario["R1"] = (0, 10)``.

    Changes go through AppData, so undo/redo, the unsaved-changes marker and Auto FBA behave as in the GUI.
    Use ``with cna.batch():`` to update the GUI only once after several changes.
    """

    def __init__(self, api: "CnaApi"):
        self._api = api

    @property
    def raw(self):
        """the underlying Scenario object (also holds scenario reactions, constraints, objective, ...)"""
        return self._api.appdata.project.scen_values

    def __getitem__(self, reac_id: str) -> Tuple[float, float]:
        return self.raw[reac_id]

    def __iter__(self):
        return iter(self.raw)

    def __len__(self) -> int:
        return len(self.raw)

    def __repr__(self) -> str:
        return "Scenario(" + repr(dict(self.raw)) + ")"

    def __setitem__(self, reac_id: str, value):
        self._api._check_reaction_ids([reac_id])
        self._api.appdata.scen_values_set(reac_id, _parse_range(value))
        self._api._scenario_changed()

    def __delitem__(self, reac_id: str):
        if reac_id not in self.raw:
            raise KeyError(reac_id)
        self._api.appdata.scen_values_pop(reac_id)
        self._api.project.comp_values.pop(reac_id, None)
        self._api._scenario_changed()

    def update(self, other=(), **kwargs):
        """set several values at once (one undo step); accepts a mapping or (id, value) pairs"""
        items = dict(other.items() if isinstance(other, Mapping) else other)
        items.update(kwargs)
        if len(items) == 0:
            return
        self._api._check_reaction_ids(items)
        parsed = {r: _parse_range(v) for r, v in items.items()}  # validate everything before changing anything
        self._api.appdata.scen_values_set_multiple(list(parsed.keys()), list(parsed.values()))
        self._api._scenario_changed()

    def clear(self):
        """remove all flux values (scenario reactions, constraints and objective are kept)"""
        if len(self.raw) > 0:
            self._api.appdata.scen_values_clear()
            self._api._scenario_changed()

    def load(self, path: str, merge: bool = False):
        """load a .scen, .xlsx spreadsheet (or CellNetAnalyzer .val) file"""
        self._api._w.load_scenario_file(path, merge=merge)

    def save(self, path: str = None):
        """save to path (.scen or .xlsx), or to the file the scenario was loaded from / last saved to"""
        w = self._api._w
        if path is not None:
            self.raw.file_name = path
        elif len(self.raw.file_name) == 0:
            raise ValueError("No scenario file yet, give a path")
        self.raw.save(self.raw.file_name)
        w.update_scenario_file_name()


class CnaApi:
    """Entry point for working with the current CNApy project from the console (available as ``cna``)."""

    def __init__(self, window):
        self._w = window
        self.scenario = ScenarioProxy(self)
        self._batch_depth = 0
        self._pending_scenario_update = False
        self._bound_model = None  # the object the console variable "model" was last bound to by us
        self._auto_refresh = False
        self._signature = None
        self._shell = None

    # ------------------------------------------------------------------ access to project data
    @property
    def appdata(self):
        """the AppData object (shared mutable application state)"""
        return self._w.appdata

    @property
    def project(self):
        """the current ProjectData (model, scenario, maps, computed values)"""
        return self._w.appdata.project

    @property
    def model(self):
        """the currently loaded COBRApy model; always the current one, even after a project was opened"""
        return self._w.appdata.project.cobra_py_model

    @property
    def central(self):
        """the CentralWidget"""
        return self._w.centralWidget()

    # ------------------------------------------------------------------ results
    @property
    def ranges(self):
        """the values shown in the GUI as pandas DataFrame with columns lb and ub (flux distribution: lb == ub)"""
        return self._ranges_frame(self.project.comp_values)

    @property
    def flux(self):
        """the values shown in the GUI as pandas Series (lower value; use .ranges for FVA results)"""
        return self.ranges["lb"].rename("flux")

    @staticmethod
    def _ranges_frame(values: Dict[str, Tuple[float, float]]):
        import pandas
        return pandas.DataFrame.from_dict(values, orient="index", columns=["lb", "ub"], dtype=float)

    def show(self, values, coloring: str = None):
        """Display values on the maps and in the lists.

        values: a dict or pandas Series {reaction_id: number or (lb, ub)}, or a DataFrame whose first two
                columns are lb and ub. IDs that are not in the model are ignored with a message.
        coloring: None (keep current), "default", "heat" or "onoff"
        Ranges are only shown on the maps, the reaction list shows plain fluxes.
        """
        if coloring is not None and coloring not in _COLORINGS:
            raise ValueError(f"coloring must be None or one of {list(_COLORINGS)}")
        ranges = self._collect_ranges(values)
        known = self._known_reaction_ids()
        skipped = [r for r in ranges if r not in known]
        if len(skipped) > 0:
            print(f"Ignoring {len(skipped)} IDs that are not in the model, e.g. {skipped[:3]}")
        project = self.project
        project.comp_values = {r: v for r, v in ranges.items() if r in known}
        project.comp_values_type = 1 if any(lb != ub for lb, ub in project.comp_values.values()) else 0
        self._w.clear_status_bar()
        if coloring is not None:
            for action in self._w.colorings.actions():
                if action.text() == _COLORINGS[coloring]:
                    action.setChecked(True)
                    break
        self.central.update()
        if coloring == "heat":
            self._w.set_heaton()
        elif coloring == "onoff":
            self._w.set_onoff()

    @staticmethod
    def _collect_ranges(values) -> Dict[str, Tuple[float, float]]:
        if hasattr(values, "columns"):  # DataFrame
            if len(values.columns) < 2:
                raise ValueError("A DataFrame needs (at least) two columns: lb and ub")
            pairs = zip(values.index, values.iloc[:, 0], values.iloc[:, 1])
            items = ((r, (lb, ub)) for r, lb, ub in pairs)
        else:  # dict, Series
            items = values.items()
        ranges = {}
        for reac_id, value in items:
            try:
                ranges[str(reac_id)] = _parse_range(value)
            except ValueError:
                pass  # NaN or invalid entries are left out
        return ranges

    def _known_reaction_ids(self) -> set:
        return {r.id for r in self.model.reactions} | set(self.project.scen_values.reactions)

    def _check_reaction_ids(self, reac_ids):
        known = self.model.reactions
        scenario_reactions = self.project.scen_values.reactions
        for reac_id in reac_ids:
            if reac_id not in known and reac_id not in scenario_reactions:
                raise KeyError(f"Unknown reaction ID {reac_id!r}")

    # ------------------------------------------------------------------ analyses returning results
    def fba(self):
        """Run FBA for the current scenario (shown in the GUI); returns the cobra Solution."""
        self._w.fba()
        return self.project.solution

    def pfba(self):
        """Run parsimonious FBA for the current scenario (shown in the GUI); returns the cobra Solution,
        or None if there is no solution (infeasible scenario or solver error)."""
        previous = self.project.solution
        self.project.solution = None
        self._w.pfba()  # stores the solution in project.solution
        solution = self.project.solution
        if solution is None:
            self.project.solution = previous  # keep the last FBA solution if this run failed
        return solution

    def fva(self):
        """Run FVA for the current scenario (shown in the GUI); returns a DataFrame with columns lb and ub,
        or None if the FVA did not produce a result."""
        before = self.project.fva_values
        self._w.fva()
        after = self.project.fva_values
        if after is before:  # MainWindow.fva() assigns a new dict on success
            return None
        return self._ranges_frame(after)

    @contextmanager
    def _with_scenario(self):
        """the model with the scenario loaded; cobra undoes all these changes when the block ends"""
        with self.model as model:
            self.project.load_scenario_into_model(model)
            yield model

    def optimize_flux(self, expr, sense: str = "maximize", show: bool = True):
        """Maximize/minimize a linear flux expression, e.g. cna.optimize_flux("R1 - 2 R2", "minimize"),
        for the current scenario. expr: string or {reaction_id: coefficient}.
        Returns an OptimizationResult (.optimal, .objective_value, .fluxes as Series, .message, ...);
        with show=True the flux distribution is displayed in the GUI."""
        from cnapy.optimization import optimize_flux_expression  # imports straindesign
        with self._with_scenario() as model:
            result = optimize_flux_expression(model, expr, sense, self.project.reaction_ids.id_list)
        return self._finish_optimization(result, show)

    def optimize_yield(self, numerator, denominator, sense: str = "maximize", show: bool = True):
        """Maximize/minimize the yield numerator/denominator for the current scenario, e.g.
        cna.optimize_yield("EX_etoh", "-EX_glc"). Expressions: string or {reaction_id: coefficient}.
        Returns an OptimizationResult (also .scalable); with show=True the flux distribution is displayed."""
        from cnapy.optimization import optimize_yield as _optimize_yield  # imports straindesign
        with self._with_scenario() as model:
            result = _optimize_yield(model, numerator, denominator, sense, self.project.reaction_ids.id_list)
        return self._finish_optimization(result, show)

    def _finish_optimization(self, result, show: bool):
        print(result.message)
        if show and (result.optimal or result.unbounded) and len(result.fluxes) > 0:
            self.show(result.fluxes)
        return result

    # ------------------------------------------------------------------ keeping the GUI in sync
    @contextmanager
    def batch(self):
        """``with cna.batch():`` - defer GUI updates (and Auto FBA) after scenario changes until the block ends"""
        self._batch_depth += 1
        try:
            yield self
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0 and self._pending_scenario_update:
                self._pending_scenario_update = False
                self._apply_scenario_change()

    @contextmanager
    def edit(self):
        """``with cna.edit() as model:`` - edit the model and refresh everything (see refresh) when the block ends"""
        try:
            yield self.model
        finally:
            self.refresh()

    def refresh(self, model_changed: bool = True):
        """Bring caches and GUI up to date after the model was changed from the console.

        Rebuilds the lists and the CNApy maps (boxes of reactions that no longer exist are dropped) and marks the
        project as modified. Escher maps are not re-synchronized. With model_changed=False only the views are updated.
        """
        if model_changed:
            self.project.update_reaction_id_lists()
            known = self._known_reaction_ids()
            central = self.central
            for idx in range(central.map_tabs.count()):
                map_view = central.map_tabs.widget(idx)
                if hasattr(map_view, "rebuild_scene"):  # CNApy map
                    boxes = self.project.maps[map_view.name]["boxes"]
                    for reac_id in [r for r in boxes if r not in known]:
                        del boxes[reac_id]
                    map_view.rebuild_scene()
            central.update(rebuild_all_tabs=True)
            central.update_maps()
            self._w.unsaved_changes()
        else:
            self.central.update()
        if self.appdata.auto_fba:
            self._w.fba()

    def _scenario_changed(self):
        if self._batch_depth > 0:
            self._pending_scenario_update = True
        else:
            self._apply_scenario_change()

    def _apply_scenario_change(self):
        if self.appdata.auto_fba:
            self._w.fba()  # also updates the views
        else:
            self.central.update()

    # ------------------------------------------------------------------ console integration
    @property
    def auto_refresh(self) -> bool:
        """If True, the GUI is refreshed after every console command that changed reaction IDs, bounds,
        the objective or stoichiometries of the model (costs a little time per command in large models)."""
        return self._auto_refresh

    @auto_refresh.setter
    def auto_refresh(self, enable: bool):
        self._auto_refresh = bool(enable)

    def _model_signature(self) -> bytes:
        from cobra.util.solver import linear_reaction_coefficients
        from cnapy.cobra_cnapy import stoichiometry_hash
        model = self.model
        signature = stoichiometry_hash(model)
        # reading all objective coefficients at once is much faster than r.objective_coefficient per reaction
        signature.update(pickle.dumps((len(model.metabolites),
            sorted((r.id, c) for r, c in linear_reaction_coefficients(model).items()))))
        return signature.digest()

    def _pre_run_cell(self, *_args):
        shell = self._shell
        # keep the console variable "model" pointing to the current model unless the user has reassigned it
        current = shell.user_ns.get("model", None)
        if "model" not in shell.user_ns or current is self._bound_model:
            self._bound_model = self.model
            shell.user_ns["model"] = self._bound_model
        if self._auto_refresh:
            self._signature = self._model_signature()

    def _post_run_cell(self, *_args):
        if self._auto_refresh and self._signature is not None:
            signature, self._signature = self._signature, None
            if self._model_signature() != signature:
                self.refresh()

    def install(self, shell):
        """put ``cna`` and some convenient names into the console namespace and register the event hooks"""
        self._shell = shell
        names: Dict[str, Any] = {"cna": self}
        for alias, module in (("np", "numpy"), ("pd", "pandas"), ("cobra", "cobra")):
            try:
                names[alias] = importlib.import_module(module)
            except ImportError:
                pass
        shell.push(names)
        shell.events.register("pre_run_cell", self._pre_run_cell)
        shell.events.register("post_run_cell", self._post_run_cell)
        self._pre_run_cell()  # bind "model" right away

    # ------------------------------------------------------------------ discoverability
    def help(self):
        """print an overview of the available commands"""
        lines = ["CNApy console: 'cna' gives access to the current project, 'model' is the current COBRApy model."]
        for name, member in sorted(inspect.getmembers(type(self))):
            if name.startswith("_") or name in ("appdata", "project", "central"):
                continue
            doc = inspect.getdoc(member)
            if doc:
                lines.append(f"  cna.{name}{'()' if callable(member) else ''}: " + doc.splitlines()[0])
        lines.append("  cna.scenario: dict-like, e.g. cna.scenario['R1'] = (0, 10); del cna.scenario['R1']")
        lines.append("Everything else of the main window (cna.fba, cna.appdata, ...) is still reachable via 'cna'.")
        print("\n".join(lines))

    def banner(self):
        """print a short welcome text"""
        print("CNApy console - type cna.help() for an overview. Available: cna, model, np, pd, cobra, plt")

    def __getattr__(self, name: str):
        # only called when normal lookup fails: forward to the MainWindow for backwards compatibility
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._w, name)


def install_console_api(window, shell, kernel_client=None, show_banner: bool = True) -> CnaApi:
    """Create the CnaApi for window and install it in the console's kernel shell (call once at start-up)."""
    api = CnaApi(window)
    api.install(shell)
    if show_banner and kernel_client is not None:
        kernel_client.execute("cna.banner()", store_history=False)
    return api
