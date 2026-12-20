"""Run `ostrict scaffold --from-dbt` over public dbt projects and report what breaks.

Not part of the test suite: it clones projects from GitHub and runs dbt, so it is
slow and needs the network. Run it after changing the dbt scaffold:

    python scripts/dbt_corpus.py --dbt path/to/dbt --work path/to/empty/dir

Each project is pinned to a commit and licensed Apache 2.0. For every project the
script writes a DuckDB profile, runs `dbt deps`, then either `dbt seed`, `dbt run`
and `dbt docs generate` (projects whose sample data builds on DuckDB) or
`dbt parse` (the rest), scaffolds a view from the manifest and checks it:

- the scaffold and lint results;
- no Jinja left in the draft;
- with a built database: every drafted column exists (`SELECT ... LIMIT 0` per
  table), and every metric compiles and runs on its own.

Each selection is a group of marts that join (after pasting the joins the draft
suggests), as a user would pick them: a view whose tables do not connect refuses
every metric, and lint says so. Nothing it downloads is copied into this repository.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

from ostrict.compiler import compile_semantic_query
from ostrict.models.errors import CompilerError
from ostrict.models.query import SemanticQueryRequest
from ostrict.scaffold import scaffold_view

PROJECTS = [
    {
        "name": "jaffle_shop_duckdb",
        "repo": "dbt-labs/jaffle_shop_duckdb",
        "ref": "20cc904370818ceab08cf19f8fd196e9e81def88",
        "dir": ".",
        "models": "customers,orders",
        "build": True,
    },
    {
        "name": "stripe",
        "repo": "fivetran/dbt_stripe",
        "ref": "348c8954b5517995e3e0a90e21b7ab2fc59d3bf2",
        "dir": "integration_tests",
        "models": "stripe__invoice_details,stripe__balance_transactions",
        "build": True,
    },
    {
        "name": "shopify",
        "repo": "fivetran/dbt_shopify",
        "ref": "e67c95872197fac89d26efbacdd58e593059cf1a",
        "dir": "integration_tests",
        "models": "shopify__orders,shopify__customers",
        "build": True,
    },
    {
        "name": "hubspot",
        "repo": "fivetran/dbt_hubspot",
        "ref": "f8448af0eb72709e2cfb1c30445253ba77bbf987",
        "dir": "integration_tests",
        "models": "hubspot__deals",
        "build": True,
    },
    {
        "name": "github",
        "repo": "fivetran/dbt_github",
        "ref": "14ea5cc2166b8e61b29756459fdb31f8df240087",
        "dir": "integration_tests",
        "models": "github__issues,github__pull_requests",
        "build": True,
    },
    # Tuva's git packages have file names past Windows' path limit; run it on Linux or macOS
    {
        "name": "tuva",
        "repo": "tuva-health/tuva-core",
        "ref": "599e953e10fba61352bfb6e7d64c2a9b58335fb1",
        "dir": "integration_tests",
        "models": "core__patient,core__encounter,core__condition,core__medical_claim,core__pharmacy_claim,"
        "core__eligibility,core__procedure,core__practitioner",
        "build": False,
    },
]

_JINJA = re.compile(r"\{\{|\{%")


def sh(cmd: list[str], cwd: Path, timeout: int = 1800) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env={**__import__("os").environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false", "DO_NOT_TRACK": "1"},
        )
        return p.returncode, (p.stdout + p.stderr)[-4000:]
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def checkout(proj: dict, work: Path) -> Path:
    repo = work / "src" / proj["name"]
    if not (repo / ".git").is_dir():
        repo.mkdir(parents=True, exist_ok=True)
        sh(["git", "init", "-q"], repo)
        sh(["git", "config", "core.longpaths", "true"], repo)  # some projects have very long file names
        sh(["git", "remote", "add", "origin", f"https://github.com/{proj['repo']}"], repo)
        code, out = sh(["git", "fetch", "-q", "--depth", "1", "origin", proj["ref"]], repo)
        if code:
            raise RuntimeError(f"fetch {proj['repo']}@{proj['ref']} failed: {out[-300:]}")
        sh(["git", "checkout", "-q", "FETCH_HEAD"], repo)
    return repo / proj["dir"]


def _detach_local_parent(root: Path, copy: Path) -> None:
    """Point `local: ../` at a copy of the package that does not contain the test project.

    A package's integration_tests project usually installs the package with `local: ../`. dbt
    copies a local package on Windows, and `../` contains the test project itself, so the copy
    recurses forever. A copy of the package without `integration_tests` breaks the loop.
    """
    pk = root / "packages.yml"
    if not pk.is_file():
        return
    data = yaml.safe_load(pk.read_text(encoding="utf-8")) or {}
    changed = False
    for entry in data.get("packages") or []:
        if isinstance(entry, dict) and str(entry.get("local", "")).rstrip("/\\") == "..":
            if not copy.is_dir():
                shutil.copytree(
                    root.parent,
                    copy,
                    ignore=shutil.ignore_patterns(root.name, ".git", "dbt_packages", "target", "logs"),
                )
            entry["local"] = str(copy)
            changed = True
    if changed:
        pk.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def dbt(proj: dict, root: Path, dbt_exe: str, work: Path) -> tuple[Path | None, Path | None, str]:
    profile = (yaml.safe_load((root / "dbt_project.yml").read_text(encoding="utf-8")) or {}).get("profile")
    db = work / "db" / f"{proj['name']}.duckdb"
    db.parent.mkdir(parents=True, exist_ok=True)
    prof_dir = work / "profiles" / proj["name"]
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / "profiles.yml").write_text(
        yaml.safe_dump({profile: {"target": "dev", "outputs": {"dev": {"type": "duckdb", "path": str(db), "threads": 4}}}}),
        encoding="utf-8",
    )
    common = ["--profiles-dir", str(prof_dir), "--target-path", str(work / "target" / proj["name"])]
    log = []
    _detach_local_parent(root, work / "pkg" / proj["name"])
    if (root / "packages.yml").is_file() or (root / "dependencies.yml").is_file():
        code, out = sh([dbt_exe, "deps", *common[:2]], root)
        log.append(f"deps={code}")
        if code:
            return None, None, f"dbt deps failed: {out[-600:]}"
    target = work / "target" / proj["name"]
    if proj["build"]:
        for step in (["seed", "--full-refresh"], ["run"], ["docs", "generate"]):
            code, out = sh([dbt_exe, *step, *common], root)
            log.append(f"{step[0]}={code}")
            if code:
                break
        if code == 0:
            return target / "manifest.json", db, " ".join(log)
        log.append("(build failed, parse only)")
        db = None
    code, out = sh([dbt_exe, "parse", *common], root)
    log.append(f"parse={code}")
    if code:
        return None, None, f"dbt parse failed: {out[-600:]}"
    return target / "manifest.json", db, " ".join(log)


def probe(res, db: Path) -> dict:
    """Every drafted column exists; every metric compiles and runs on its own."""
    import duckdb

    con = duckdb.connect(str(db), read_only=True)
    view = res.view
    missing, metric_errors, refused = [], [], []
    for tname, table in view.tables.items():
        exprs = [d.expr for d in view.dimensions if d.table == tname] + [f.expr for f in view.facts if f.table == tname]
        src = table.source if not table.source.lstrip().upper().startswith("SELECT") else f"({table.source})"
        for e in exprs:
            try:
                con.execute(f"SELECT {e} FROM {src} AS t LIMIT 0")
            except Exception as ex:  # noqa: BLE001 - report, don't stop
                missing.append(f"{tname}.{e}: {str(ex).splitlines()[0][:120]}")
    for m in view.metrics:
        try:
            q = compile_semantic_query(view, SemanticQueryRequest(metrics=[m.name], limit=5), dialect="duckdb")
        except CompilerError as e:
            refused.append(f"{m.name}: {e.code}")
            continue
        try:
            con.execute(q.sql).fetchall()
        except Exception as ex:  # noqa: BLE001
            metric_errors.append(f"{m.name}: {str(ex).splitlines()[0][:120]}")
    con.close()
    return {"missing_columns": missing, "metric_errors": metric_errors, "metric_refusals": refused}


def suggested_joins(text: str) -> list[dict]:
    """The candidate joins the draft's header suggests (commented YAML)."""
    out, cur = [], None
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        body = line.lstrip("#").strip()
        if body.startswith("- name: "):
            cur = {"name": body[8:]}
            out.append(cur)
        elif cur is not None and body.startswith(("from: ", "to: ")):
            key, _, val = body.partition(": ")
            cur[key] = val
        else:
            cur = None
    return [j for j in out if "from" in j and "to" in j]


def with_joins(text: str, joins: list[dict], db: Path) -> dict:
    """Paste the suggested joins as a user would, then lint and run every metric again."""
    from ostrict.linter import lint
    from ostrict.parsers import parse_yaml_view
    from ostrict.scaffold.generator import ScaffoldResult

    raw = yaml.safe_load(text)
    raw["relationships"] = [*(raw.get("relationships") or []), *joins]
    try:
        view = parse_yaml_view(yaml.safe_dump(raw, sort_keys=False))
    except Exception as e:  # noqa: BLE001
        return {"parse_error": str(e)[:200]}
    report = lint(view)
    out = {"lint_errors": sorted({f.code for f in report.errors}), "n_errors": len(report.errors)}
    out.update(probe(ScaffoldResult(text, (), report, view), db))
    return out


def ok_metrics(s: dict, w: dict) -> str:
    if "metric_refusals" not in w:
        return "-"
    total = s.get("metrics", 0)
    return f"{total - len(w['metric_refusals']) - len(w['metric_errors'])}/{total}"


def run(proj: dict, dbt_exe: str, work: Path) -> dict:
    t0 = time.time()
    out = {"project": proj["name"], "repo": f"{proj['repo']}@{proj['ref'][:7]}"}
    root = checkout(proj, work)
    manifest, db, log = dbt(proj, root, dbt_exe, work)
    out["dbt"] = log
    if manifest is None:
        out["error"] = log
        return out
    out["models_in_manifest"] = sum(
        1 for n in json.loads(manifest.read_text(encoding="utf-8"))["nodes"].values() if n.get("resource_type") == "model"
    )
    for label, models in (("selected", proj["models"]), ("unfiltered", None)):
        try:
            res = scaffold_view(from_dbt=str(manifest), models=models, dialect="duckdb")
        except Exception as e:  # noqa: BLE001
            out[label] = {"crash": f"{type(e).__name__}: {e}"[:300]}
            continue
        body = "\n".join(ln for ln in res.text.splitlines() if not ln.startswith("#"))
        entry = {
            "tables": len(res.view.tables),
            "relationships": len(res.view.relationships),
            "dimensions": len(res.view.dimensions),
            "facts": len(res.view.facts),
            "metrics": len(res.view.metrics),
            "lint_errors": sorted({f.code for f in res.report.errors}),
            "n_errors": len(res.report.errors),
            "n_warnings": len(res.report.warnings),
            "notes": list(res.notes),
            "jinja_left": bool(_JINJA.search(body)),
        }
        if label == "selected":
            joins = suggested_joins(res.text)
            entry["suggested_joins"] = [f"{j['from']} -> {j['to']}" for j in joins]
            if joins and db is not None:
                entry["with_suggested_joins"] = with_joins(res.text, joins, db)
            (work / "drafts").mkdir(exist_ok=True)
            (work / "drafts" / f"{proj['name']}.yml").write_text(res.text, encoding="utf-8")
            if db is not None:
                entry.update(probe(res, db))
        out[label] = entry
    out["seconds"] = round(time.time() - t0)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dbt", required=True, help="the dbt executable (with dbt-duckdb installed)")
    ap.add_argument("--work", required=True, help="a working directory for clones, databases and results")
    ap.add_argument("--only", action="append", help="run only these project names")
    args = ap.parse_args()
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    results = []
    for proj in PROJECTS:
        if args.only and proj["name"] not in args.only:
            continue
        print(f"== {proj['name']}", flush=True)
        r = run(proj, args.dbt, work)
        results.append(r)
        print(json.dumps(r, indent=1)[:3000], flush=True)
    (work / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(
        "\n| project | models | dbt | tables | rels | lint errors | jinja | missing cols | metric errors "
        "| suggested joins | lint errors with them | metrics that run with them |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        s = r.get("selected") or {}
        w = s.get("with_suggested_joins") or {}
        print(
            f"| {r['project']} | {r.get('models_in_manifest', '-')} | {r.get('dbt', '')[:40]} | {s.get('tables', '-')} "
            f"| {s.get('relationships', '-')} | {s.get('n_errors', s.get('crash', '-'))} | {s.get('jinja_left', '-')} "
            f"| {len(s.get('missing_columns', [])) if 'missing_columns' in s else 'n/a'} "
            f"| {len(s.get('metric_errors', [])) if 'metric_errors' in s else 'n/a'} "
            f"| {len(s.get('suggested_joins', []))} | {w.get('n_errors', '-')} | {ok_metrics(s, w)} |"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
