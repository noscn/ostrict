"""Read semantic-view raw material from a dbt project — metadata only, no dbt run.

Two inputs for ``--from-dbt``:

- a compiled ``target/manifest.json`` (preferred when a ``.json`` file is
  passed): model names, schemas/aliases, descriptions, column types/meta/tags,
  plus ``unique``, ``relationships`` and ``accepted_values`` tests
  (``test_metadata`` + ``attached_node``, dbt >= 1.4 shapes);
- a dbt project directory: ``models/**/*.yml`` for descriptions, tests
  (``tests:`` and dbt 1.8's ``data_tests:``), column ``meta`` and model tags,
  and each model's ``.sql`` for ``{{ config(...) }}`` keys — ``schema``,
  ``alias`` and ``partition_by`` (dict ``{'field': ...}`` or plain string).
  ``{{ doc("name") }}`` descriptions are resolved from the project's
  ``{% docs name %}`` blocks (``.md`` files under the model and docs paths).

Column types come from (in order): an explicit ``data_type`` in the yml, then
``catalog.json`` — auto-discovered next to the manifest or under the project's
``target/`` (or passed explicitly) — dbt's standard artifact from
``dbt docs generate``, which carries real warehouse types with zero scanning.
The catalog is also the list of columns the built model really has: a column
documented in the yml but absent from it is left out of the draft, and a
column the model has but nobody documented is added, each with a note.

The primary key is the earliest column (in declared order) carrying a
``unique`` test; models without one fall back to the name-convention guess,
with a note. ``relationships`` tests become child -> parent edges, and
``accepted_values`` lists become ``Values:`` enumerations.

``--models`` accepts exact names, ``fnmatch`` globs (``int_dw_*``) and dbt
tags (``tag:semantic``); tokens that match nothing are refused.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import yaml

from ..models.errors import ERR_PARSE, CompilerError
from .generator import ColumnDraft, RelDraft, TableDraft, guess_primary_key

_REF = re.compile(r"ref\(\s*['\"]([\w.]+)['\"]")
_SCHEMA = re.compile(r"\bschema\s*=\s*['\"](\w+)['\"]")
_ALIAS = re.compile(r"\balias\s*=\s*['\"](\w+)['\"]")
_DOCS_BLOCK = re.compile(r"\{%-?\s*docs\s+(\w+)\s*-?%\}(.*?)\{%-?\s*enddocs\s*-?%\}", re.S)
_DOC_REF = re.compile(r"\{\{\s*doc\(\s*['\"](\w+)['\"]\s*\)\s*\}\}")
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
_LAYER_PREFIXES = ("stg_", "int_", "base_")  # dbt's staging / intermediate / base naming convention
_PARTITION = re.compile(r"partition_by\s*=\s*(?:\{[^}]*?['\"]field['\"]\s*:\s*['\"](\w+)['\"]|['\"](\w+)['\"])")

MAX_UNFILTERED_MODELS = 10  # SV-R2.5's table cap: beyond it, --models is required


def read_dbt(
    path: str | Path, models: list[str] | None = None, catalog: str | Path | None = None
) -> tuple[list[TableDraft], str, list[str]]:
    """Return (table drafts, project name, notes) from a manifest.json or a project directory."""
    p = Path(path)
    if p.is_file() and p.suffix.lower() == ".json":
        metas, project = _from_manifest(p)
        catalog_path = Path(catalog) if catalog else p.parent / "catalog.json"
    elif p.is_dir():
        metas, project = _from_project(p)
        catalog_path = Path(catalog) if catalog else p / "target" / "catalog.json"
    else:
        raise CompilerError(ERR_PARSE, f"{p}: --from-dbt needs a manifest.json or a dbt project directory")
    notes = _apply_catalog(metas, catalog_path, explicit=catalog is not None)
    tables = _assemble(metas, models, str(p))
    if not models and (hint := layer_hint([t.name for t in tables])):
        notes.insert(0, hint)
    return tables, project, notes


# ---- project directory --------------------------------------------------------


def _from_project(root: Path) -> tuple[list[dict], str]:
    proj_file = root / "dbt_project.yml"
    proj = (yaml.safe_load(proj_file.read_text(encoding="utf-8")) or {}) if proj_file.is_file() else {}
    project = str(proj.get("name") or root.name)
    model_dirs = [root / d for d in (proj.get("model-paths") or ["models"])]
    doc_dirs = model_dirs + [root / d for d in (proj.get("docs-paths") or [])]
    docs: dict[str, str] = {}
    for d in doc_dirs:
        if d.is_dir():
            for md in sorted(d.rglob("*.md")):
                for block, body in _DOCS_BLOCK.findall(md.read_text(encoding="utf-8")):
                    docs[block] = body.strip()

    def text(value) -> str:
        return _render_docs(str(value or ""), docs)

    metas: dict[str, dict] = {}
    for d in model_dirs:
        if not d.is_dir():
            continue
        for doc_path in sorted([*d.rglob("*.yml"), *d.rglob("*.yaml")]):
            doc = yaml.safe_load(doc_path.read_text(encoding="utf-8")) or {}
            for m in doc.get("models") or []:
                meta = _blank(str(m["name"]), text(m.get("description")))
                meta["tags"] = list((m.get("config") or {}).get("tags") or m.get("tags") or [])
                for item in m.get("tests") or m.get("data_tests") or []:
                    if isinstance(item, dict):
                        for name, cfg in item.items():
                            if str(name).rpartition(".")[2] == "unique_combination_of_columns":
                                cfg = cfg or {}
                                combo = cfg.get("combination_of_columns") or (cfg.get("arguments") or {}).get(
                                    "combination_of_columns"
                                )
                                if isinstance(combo, list) and combo:
                                    meta["combos"].append([str(c) for c in combo])
                yml_cols = {str(c["name"]): c for c in m.get("columns") or []}
                meta["pk_constraint"] = _pk_constraint(m.get("constraints"), yml_cols)
                for c in m.get("columns") or []:
                    cname = str(c["name"])
                    meta["columns"].append(
                        ColumnDraft(
                            name=cname,
                            data_type=c.get("data_type"),
                            description=text(c.get("description")),
                            meta=c.get("meta") if isinstance(c.get("meta"), dict) else None,
                        )
                    )
                    for item in c.get("tests") or c.get("data_tests") or []:
                        if item == "unique":
                            meta["uniques"].append(cname)
                        elif isinstance(item, dict) and "relationships" in item:
                            cfg = item["relationships"] or {}
                            cfg = {**cfg, **(cfg.get("arguments") or {})}  # dbt >= 1.10 nests them
                            to = str(cfg.get("to") or "")
                            ref = _REF.search(to)
                            meta["rels"].append(
                                RelDraft(column=cname, parent=ref.group(1) if ref else to,
                                         parent_column=str(cfg.get("field") or cname))
                            )
                        elif isinstance(item, dict) and "accepted_values" in item:
                            av = item["accepted_values"] or {}
                            vals = av.get("values", (av.get("arguments") or {}).get("values"))
                            if isinstance(vals, list):
                                meta["colvalues"][cname] = [str(v) for v in vals]
                metas[meta["name"]] = meta

    for name, meta in metas.items():
        sql = next((f for d in model_dirs if d.is_dir() for f in sorted(d.rglob(f"{name}.sql"))), None)
        if sql is None:
            continue
        text = sql.read_text(encoding="utf-8")
        schema = (m.group(1) if (m := _SCHEMA.search(text)) else None)
        alias = (m.group(1) if (m := _ALIAS.search(text)) else None)
        part = _PARTITION.search(text)
        meta["partition"] = (part.group(1) or part.group(2)) if part else None
        meta["source"] = f"{schema}.{alias or name}" if schema else (alias or name)
    return list(metas.values()), project


# ---- manifest.json ------------------------------------------------------------


def _from_manifest(path: Path) -> tuple[list[dict], str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise CompilerError(ERR_PARSE, f"{path.name}: invalid manifest JSON: {e}") from None
    project = str((data.get("metadata") or {}).get("project_name") or path.stem)
    nodes = data.get("nodes") or {}

    metas: dict[str, dict] = {}
    for node in nodes.values():
        if node.get("resource_type") != "model":
            continue
        meta = _blank(str(node["name"]), str(node.get("description") or ""))
        meta["tags"] = list(node.get("tags") or [])
        schema, alias = node.get("schema"), node.get("alias") or node["name"]
        meta["source"] = f"{schema}.{alias}" if schema else alias
        part = (node.get("config") or {}).get("partition_by")
        meta["partition"] = part.get("field") if isinstance(part, dict) else part
        for c in (node.get("columns") or {}).values():
            meta["columns"].append(
                ColumnDraft(
                    name=str(c["name"]),
                    data_type=c.get("data_type"),
                    description=str(c.get("description") or ""),
                    meta=c.get("meta") if isinstance(c.get("meta"), dict) else None,
                )
            )
        meta["pk_constraint"] = _pk_constraint(node.get("constraints"), node.get("columns") or {})
        metas[meta["name"]] = meta

    for node in nodes.values():
        tm = node.get("test_metadata")
        if node.get("resource_type") != "test" or not tm:
            continue
        kwargs = tm.get("kwargs") or {}
        attached = str(node.get("attached_node") or "")
        ref = _REF.search(str(kwargs.get("model") or ""))
        model = attached.rpartition(".")[2] if attached else (ref.group(1) if ref else "")
        meta = metas.get(model)
        if meta is not None and tm.get("name") == "unique_combination_of_columns":
            combo = kwargs.get("combination_of_columns")
            if isinstance(combo, list) and combo:
                meta["combos"].append([str(c) for c in combo])
            continue
        col = kwargs.get("column_name")
        if meta is None or not col:
            continue
        if tm.get("name") == "unique":
            meta["uniques"].append(str(col))
        elif tm.get("name") == "relationships":
            to = _REF.search(str(kwargs.get("to") or ""))
            if to:
                meta["rels"].append(
                    RelDraft(column=str(col), parent=to.group(1), parent_column=str(kwargs.get("field") or col))
                )
        elif tm.get("name") == "accepted_values" and isinstance(kwargs.get("values"), list):
            meta["colvalues"][str(col)] = [str(v) for v in kwargs["values"]]
    return list(metas.values()), project


# ---- catalog.json (dbt docs generate): real column types, zero scanning -------


def _apply_catalog(metas: list[dict], path: Path, *, explicit: bool) -> list[str]:
    if not path.is_file():
        if explicit:
            raise CompilerError(ERR_PARSE, f"{path}: --catalog file not found")
        return []
    try:
        nodes = (json.loads(path.read_text(encoding="utf-8")) or {}).get("nodes") or {}
    except json.JSONDecodeError as e:
        raise CompilerError(ERR_PARSE, f"{path.name}: invalid catalog JSON: {e}") from None
    by_model: dict[str, dict[str, str]] = {}
    for unique_id, node in nodes.items():
        cols = {str(c.get("name")): str(c.get("type") or "") for c in (node.get("columns") or {}).values()}
        by_model[unique_id.rpartition(".")[2]] = cols
    filled = 0
    for meta in metas:
        cols = by_model.get(meta["name"])
        if not cols:
            continue
        meta["catalog"] = cols
        folded = {k.lower(): v for k, v in cols.items()}
        for c in meta["columns"]:
            if c.data_type:
                continue  # an explicit yml data_type wins
            t = cols.get(c.name) or folded.get(c.name.lower())
            if t:
                c.data_type = t
                filled += 1
    return [f"{filled} column type(s) read from {path.name} (dbt docs generate)"] if filled else []


# ---- shared assembly ----------------------------------------------------------


def _render_docs(text: str, docs: dict[str, str]) -> str:
    """Resolve ``{{ doc("x") }}`` from the project's docs blocks; drop any other Jinja."""
    text = _DOC_REF.sub(lambda m: docs.get(m.group(1), ""), text)
    return _JINJA.sub("", text).strip()


def _blank(name: str, description: str) -> dict:
    return {"name": name, "description": description, "source": name, "tags": [],
            "columns": [], "uniques": [], "combos": [], "pk_constraint": None, "rels": [],
            "colvalues": {}, "partition": None, "catalog": None}


def _pk_constraint(constraints, columns: dict) -> list[str] | None:
    """A declared primary-key constraint (dbt model contracts), model- or column-level."""
    for c in constraints or []:
        if isinstance(c, dict) and c.get("type") == "primary_key" and c.get("columns"):
            return [str(x) for x in c["columns"]]
    for name, col in columns.items():
        for c in (col or {}).get("constraints") or []:
            if isinstance(c, dict) and c.get("type") == "primary_key":
                return [str((col or {}).get("name") or name)]
    return None


def _primary_key(meta: dict, order: dict[str, int]) -> tuple[list[str], str | None]:
    """The model's key, from what the project declares; a name-convention guess is the last resort.

    A declared primary-key constraint wins, then a column with a ``unique`` test, then the
    smallest ``unique_combination_of_columns`` (dbt_utils), whose columns all exist.
    """
    pk = meta["pk_constraint"]
    if pk and all(c in order for c in pk):
        return list(pk), None
    uniques = sorted((u for u in set(meta["uniques"]) if u in order), key=order.__getitem__)
    if uniques:
        return [uniques[0]], None
    combos = [c for c in meta["combos"] if all(x in order for x in c)]
    if combos:
        return list(min(combos, key=len)), None
    return guess_primary_key(meta["name"], list(order))


def _reconcile(meta: dict) -> list[str]:
    """Make the draft's columns the built model's columns (catalog.json), with notes."""
    real = meta["catalog"]
    if not real:
        return []
    folded = {k.lower() for k in real}
    documented = {c.name.lower() for c in meta["columns"]}
    ghosts = [c.name for c in meta["columns"] if c.name.lower() not in folded]
    meta["columns"] = [c for c in meta["columns"] if c.name.lower() in folded]
    added = [ColumnDraft(name=n, data_type=t or None) for n, t in real.items() if n.lower() not in documented]
    meta["columns"].extend(added)
    notes = []
    if ghosts:
        notes.append(
            f"column(s) {', '.join(ghosts)} are documented in dbt but not in the built model "
            f"(catalog.json); left out — fix or remove them in the dbt yml"
        )
    if added:
        notes.append(
            f"column(s) {', '.join(c.name for c in added)} are in the built model but have no dbt docs; "
            f"drafted from catalog.json — add descriptions"
        )
    return notes


def _marts_hint(metas: list[dict]) -> str:
    marts = sorted(m["name"] for m in metas if not m["name"].startswith(_LAYER_PREFIXES))
    if not marts or len(marts) == len(metas):
        return ""
    shown = ", ".join(marts[:12]) + (f", ... ({len(marts)} in all)" if len(marts) > 12 else "")
    return f"; models outside staging/intermediate: {shown}"


def _select(metas: list[dict], selected: list[str] | None, origin: str) -> list[dict]:
    if not selected:
        if len(metas) > MAX_UNFILTERED_MODELS:
            raise CompilerError(
                ERR_PARSE,
                f"{origin}: {len(metas)} models in the project; pass --models to pick the view's "
                f"tables (SV-R2.5 caps a view at {MAX_UNFILTERED_MODELS})" + _marts_hint(metas),
            )
        return metas
    names = {m["name"]: m for m in metas}
    picked: set[str] = set()
    unmatched = []
    for tok in selected:
        if tok.startswith("tag:"):
            hits = [m["name"] for m in metas if tok[4:] in m["tags"]]
        elif any(ch in tok for ch in "*?["):
            hits = [m["name"] for m in metas if fnmatch.fnmatch(m["name"], tok)]
        else:
            hits = [tok] if tok in names else []
        if hits:
            picked.update(hits)
        else:
            unmatched.append(tok)
    if unmatched:
        raise CompilerError(
            ERR_PARSE,
            f"{origin}: --models matched no models for: {', '.join(unmatched)}; "
            f"available: {', '.join(sorted(names))}",
        )
    return [m for m in metas if m["name"] in picked]


def layer_hint(names: list[str]) -> str | None:
    """With no --models, point at the marts when staging/intermediate models came along."""
    layers = sorted(n for n in names if n.lower().startswith(_LAYER_PREFIXES))
    marts = sorted(n for n in names if not n.lower().startswith(_LAYER_PREFIXES))
    if not layers or not marts:
        return None
    return (
        f"{len(layers)} staging/intermediate model(s) were included ({', '.join(layers)}); "
        f"a view usually covers the marts only: rerun with --models {','.join(marts)}"
    )


def _assemble(metas: list[dict], selected: list[str] | None, origin: str) -> list[TableDraft]:
    if not metas:
        raise CompilerError(ERR_PARSE, f"{origin}: no dbt models found")
    metas = _select(metas, selected, origin)
    chosen = {m["name"] for m in metas}
    tables = []
    for m in metas:
        notes = _reconcile(m)
        for c in m["columns"]:
            if c.name in m["colvalues"]:
                c.values = m["colvalues"][c.name]
        order = {c.name: i for i, c in enumerate(m["columns"])}
        pk, note = _primary_key(m, order)
        if note:
            notes.append(note)
        rels = [r for r in m["rels"] if r.parent in chosen and r.column in order]
        for r in m["rels"]:
            if r.parent not in chosen:
                notes.append(f"relationship on '{r.column}' skipped: parent model '{r.parent}' not selected")
            elif r.column not in order:
                notes.append(f"relationship on '{r.column}' skipped: the column is not in the built model")
        tables.append(
            TableDraft(name=m["name"], source=m["source"], columns=list(m["columns"]),
                       description=m["description"], primary_key=pk, partition_column=m["partition"],
                       relationships=rels, notes=notes)
        )
    return tables
