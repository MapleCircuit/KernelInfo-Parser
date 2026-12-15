"""webapp/backend/services/symbol_service.py - Semantic Symbol Indexing, XRefs & AST Container Inspection."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from core.globalstuff import ASTT
from db_engine.errors import MissingTableError
from db_engine.spec import Agg, Join, ge, le, like
from webapp.backend.database.helpers import (
    get_version_info,
    safe_decode,
)
from webapp.backend.database.pool import get_reader
from webapp.backend.security.jail import is_safe_rel_path
from webapp.backend.security.sql import is_valid_identifier
from webapp.backend.services.arch_layout_service import arch_layout_service
from webapp.backend.services.imports_service import (
    def_namespace,
    import_kind,
    imports_service,
)
from webapp.backend.services.tree_resolver import (
    DEFAULT_DEFINITION_ARCH,
    best_path,
    definition_arch,
    definition_rank,
    git_tree_resolver,
    is_prototype_or_decl,
    path_rank,
)

# Symbol search (search_symbols) ranks distinct names first, then fetches their definitions in small
# batches: ordering the m_symbol_def view itself by length sorted every prefix match of every indexed
# version (minutes for a one-letter prefix). Names come from the name indexes, NAME_PAGE at a time.
NAME_PAGE = 400
# Names of the first definition batch; each later batch doubles, up to MAX_NAME_BATCH
FIRST_NAME_BATCH = 8
MAX_NAME_BATCH = 128
# Most definition rows one batch reads (symbols of every indexed version share m_symbol_def, so a batch
# can match many blobs that are not in the requested tree)
SEARCH_CANDIDATES = 30000
# Name pages scanned before giving up on filling the answer (names absent from the requested tree)
MAX_NAME_PAGES = 8
# Deepest m_ast_container expansion one request may ask for (see get_ast_tree)
MAX_AST_TREE_DEPTH = 12
# Tree positions (serialized nodes) one answer may carry. Shared subtrees are built once but still
# serialize at every position they occupy, so the response grows multiplicatively with depth even
# when few nodes are distinct: the depth cap alone does not bound the body, this does.
MAX_AST_TREE_NODES = 20000
# AST ids per IN list while get_ast_tree fetches a level of the tree
AST_TREE_CHUNK = 1000
# Most references one xref answer returns when the caller names no limit
MAX_XREF_REFS = 5000
# Most target ASTs one xref answer looks references up for. Only reached at a revision without an in-tree
# definition, where every indexed definition of the name is a target (one per content of the defining file)
MAX_XREF_TARGETS = 64


# m_symbol_def type names of type definitions (struct / union / enum tags are named by the bare tag, typedefs by
# their name): `kind=type` ranks these first (Go to Type Definition, local scope type resolution)
TYPE_DEF_TYPES = {"struct": "C_structdecl", "union": "C_uniondecl", "enum": "C_enumdecl", "typedef": "C_SCtypedef"}
_TYPE_DEF_NAMES = frozenset(TYPE_DEF_TYPES.values())



def _include_category(t_name: str) -> str:
    """Popover category of an included symbol's declaration type."""
    if not t_name:
        return "Symbol"
    tl = t_name.lower()
    if "enumequal" in tl or "enumconstant" in tl:
        return "EnumConstant"
    if "struct" in tl:
        return "Struct"
    if "union" in tl:
        return "Union"
    if "enum" in tl:
        return "Enum"
    if "proto" in tl or "func" in tl:
        return "Function"
    if "typedef" in tl:
        return "Typedef"
    if "define" in tl or "macro" in tl:
        return "Macro"
    if "extern" in tl or "var" in tl:
        return "Variable"
    return "Symbol"

def format_symbol_type(type_name: str) -> str:
    """Format internal AST type names into user-friendly display labels."""
    if type_name == "C_enumequal":
        return "EnumConstant"
    return type_name


def binding_ref_asts(reader: Any, symbol_name: str) -> list[int]:
    """The `Rust_BindingRef` AST of a C symbol: what Rust uses of it through bindgen (`bindings::foo`) reference.

    The AST is a leaf named by the symbol (parser/rust_ast/RUST_API.md §7), one row whatever the file or version,
    found through `m_ast`'s (name, type_id) index.
    """
    rows = reader.select_rows("m_ast", ["ast_id"], {"name": symbol_name, "type_id": int(ASTT.Rust_BindingRef)})
    return [r["ast_id"] for r in rows if r["ast_id"]]


def _symbol_asts(def_rows: list[dict[str, Any]], symbol_name: str) -> list[int]:
    """The ASTs of `def_rows` that are the symbol itself, deduplicated, at most MAX_XREF_TARGETS.

    A marker definition (`EXPORT_SYMBOL(sym)`, an initcall) records the symbol's name against the AST of the
    macro, which is content-addressed and therefore the same node for every symbol the kernel marks that way
    (180k rows share 4 ASTs here). Its references are the references of all of them, so matching `m_ast.name`
    against the symbol's name is what keeps them out of this symbol's cross-references.
    """
    return list(dict.fromkeys(
        d["ast_id"] for d in def_rows
        if d["ast_id"] and safe_decode(d.get("ast_name")) == symbol_name
    ))[:MAX_XREF_TARGETS]


class SymbolService:
    """Service providing symbol searching, definitions, cross-reference index (XRef), and AST container trees."""

    @staticmethod
    def _scope(reader: Any, version_name: str) -> tuple[int | None, str, dict[int, list[str]]]:
        """Resolve (vid, vname, {blob_id: [paths]}) for any revision: tag, branch or arbitrary commit.

        The Git tree is authoritative (works for commits without a checkpoint snapshot, even commits
        that were never ingested); m_bridge_checkpoint is the fallback when Git is unavailable.
        """
        vid, vname = get_version_info(reader, version_name)
        rev = vname if vid is not None else version_name
        blob_paths = git_tree_resolver.blob_paths(reader, rev)
        if blob_paths is None:
            if vid is None:
                raise HTTPException(status_code=404, detail=f"Version '{version_name}' not found.")
            blob_paths = {}
            for r in reader.checkpoint_tree_files(vid):
                blob_paths.setdefault(r["blob_id"], []).append(safe_decode(r["fname"]))
        return vid, rev, blob_paths

    def search_symbols(self, version_name: str, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        """Symbol definitions of the revision whose name starts with `query`: the exact name first, then
        shorter names, then by name."""
        clean_q = (query or "").strip()[:100]
        if not clean_q:
            return []

        with get_reader() as reader:
            _, _, blob_paths = self._scope(reader, version_name)
            cap = max(1, min(limit, 200))
            picked: list[dict[str, Any]] = []
            batch_size = FIRST_NAME_BATCH
            after: tuple[int, str] | None = None
            for _ in range(MAX_NAME_PAGES):
                names = reader.symbol_name_page(clean_q, after=after, limit=NAME_PAGE)
                for i in range(0, len(names), batch_size):
                    picked.extend(self._definitions_in_tree(reader, names[i:i + batch_size], blob_paths))
                    batch_size = min(batch_size * 2, MAX_NAME_BATCH)
                    if len(picked) >= cap:
                        break
                if len(picked) >= cap or len(names) < NAME_PAGE:
                    break
                after = (len(names[-1].encode()), names[-1])

            results = []
            for r in picked[:cap]:
                path = r["file_path"]
                results.append({
                    "def_id": r["def_id"],
                    "name": r["name"],
                    "symbol_name": r["name"],
                    "type_id": r["type_id"],
                    "type_name": format_symbol_type(safe_decode(r["type_name"])),
                    "fid": r["fid"],
                    "file_path": path,
                    "file_name": path,
                    "line_s": r["line_s"],
                    "line_e": r["line_e"],
                    "ast_id": r["ast_id"],
                })
            return results

    @staticmethod
    def _definitions_in_tree(reader: Any, names: list[str], blob_paths: dict[int, list[str]]) -> list[dict[str, Any]]:
        """Definitions of `names` whose blob is in the revision's tree, in the order of `names`, then by path and line."""
        if not names:
            return []
        rank = {n: i for i, n in enumerate(names)}
        found = reader.select_rows(
            ("m_symbol_def", "s"),
            {"def_id": "s.def_id", "name": "s.name", "type_id": "s.type_id", "type_name": "t.name",
             "fid": "s.blob_id", "line_s": "s.line_s", "line_e": "s.line_e", "ast_id": "s.ast_id"},
            {"s.name": list(names)},
            joins=[Join(("m_type_descriptor", "t"), {"t.type_id": "s.type_id"})],
            limit=SEARCH_CANDIDATES,
        )
        rows = []
        for r in found:
            paths = blob_paths.get(r["fid"])
            if not paths:
                continue
            r["name"] = safe_decode(r["name"])
            r["file_path"] = paths[0]
            rows.append(r)
        rows.sort(key=lambda r: (rank.get(r["name"], len(rank)), r["file_path"], r["line_s"] or 0))
        return rows

    @staticmethod
    def _prefer_reachable(rows: list[dict[str, Any]], blob_paths: dict[int, list[str]], rev: str, arch_id: str,
                          from_file: str, scope: Any, bits: int | None) -> None:
        """Put first the definitions the compilation of `from_file` reaches through its #include chain for
        ARCH=<arch_id> (arch_layout_service.reachable); prototypes stay last and weak definitions after
        strong ones. Marks rows `visible` (rows are left untouched when nothing is reached)."""
        reached = arch_layout_service.reachable(rev, arch_id, from_file)
        if not reached:
            return
        for r in rows:
            hit = next((p for p in blob_paths.get(r["fid"]) or () if p in reached), None)
            r["visible"] = hit is not None
            if hit:
                r["fname"] = hit

        def key(r: dict[str, Any]) -> tuple:
            proto_tier = is_prototype_or_decl(
                r.get("type_name"),
                r.get("linkage"),
                path=r.get("fname"),
                line_s=r.get("line_s"),
                line_e=r.get("line_e"),
            )
            dr = definition_rank(r["fname"], r.get("linkage"), r["line_s"], scope, bits)
            if isinstance(dr, tuple) and len(dr) >= 6:
                proto, group, bits_penalty, link_rank, path, line = dr
                return (
                    max(proto_tier, 2 if proto else 0),
                    1 if link_rank == 1 else 0,
                    0 if r["visible"] else 1,
                    group,
                    bits_penalty,
                    link_rank,
                    path,
                    line,
                )
            return (proto_tier, 0 if r["visible"] else 1, dr)

        rows.sort(key=key)

    @staticmethod
    def _kconfig_detail(vname: str, name: str, arch_id: str) -> dict[str, Any] | None:
        """Symbol detail of a Kconfig symbol (CONFIG_ prefix optional) in the ARCH's model, else None."""
        clean_name = name.removeprefix("CONFIG_")
        try:
            from webapp.backend.services.kconfig_service import KconfigService
            k_detail = KconfigService().get_symbol_detail(vname, clean_name, arch_id)
        except Exception:  # noqa: BLE001 - not a Kconfig symbol of this revision and ARCH
            return None
        if not k_detail or not k_detail.get("file_path"):
            return None
        return {
            "version": vname,
            "name": name,
            "symbol_name": name,
            "symbol": name,
            "type_name": "kconfig",
            "file_path": k_detail["file_path"],
            "line": k_detail["line_s"],
            "line_s": k_detail["line_s"],
            "line_e": k_detail["line_e"],
            "definition": {
                "def_id": 0,
                "ast_id": 0,
                "tag_id": 0,
                "type_id": 88,
                "type_name": "kconfig",
                "fid": None,
                "file": k_detail["file_path"],
                "file_path": k_detail["file_path"],
                "line_s": k_detail["line_s"],
                "line_e": k_detail["line_e"],
            },
            "is_kconfig": True,
            "kconfig": k_detail,
            "arch": arch_id,
        }

    @staticmethod
    def _rank_in_tree_rows(
        def_rows: list[dict[str, Any]],
        blob_paths: dict[int, list[str]],
        srcarch: Any,
        bits: int | None,
        kind: str | None,
    ) -> list[dict[str, Any]]:
        in_tree = [r for r in def_rows if r["fid"] in blob_paths]
        for r in in_tree:
            r["fname"] = best_path(blob_paths[r["fid"]], srcarch, bits)
        in_tree.sort(
            key=lambda r: (
                is_prototype_or_decl(
                    r.get("type_name"),
                    r.get("linkage"),
                    path=r.get("fname"),
                    line_s=r.get("line_s"),
                    line_e=r.get("line_e"),
                ),
                definition_rank(r["fname"], r.get("linkage"), r["line_s"], srcarch, bits),
            )
        )
        if kind == "type":
            in_tree.sort(key=lambda r: 0 if safe_decode(r["type_name"]) in _TYPE_DEF_NAMES else 1)
        return in_tree

    def _ranked_definitions(self, reader: Any, name: str, vname: str, blob_paths: dict[int, list[str]],
                            arch_id: str, srcarch: Any, bits: int | None, from_file: str | None,
                            kind: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(in-tree definitions of `name` in rank order, every indexed definition row).

        When `from_file` is omitted, probes `m_blob_symbol_def` first (indexed on `name`, ~4M rows)
        before falling back to the `m_symbol_def` view (which also scans `m_blob_symbol`, ~930M rows).
        Full definitions always rank above forward prototypes/declarations; with `kind="type"`,
        struct / union / enum / typedef definitions come first.
        """
        cols = {
            "def_id": "s.def_id", "ast_id": "s.ast_id", "name": "s.name", "type_id": "s.type_id",
            "type_name": "t.name", "fid": "s.blob_id", "line_s": "s.line_s", "line_e": "s.line_e",
            "tag_id": "s.tag_id", "linkage": "s.linkage",
        }
        joins = [Join(("m_type_descriptor", "t"), {"t.type_id": "s.type_id"})]

        if not from_file:
            fast_rows: list[dict[str, Any]] | None = None
            try:
                fast_rows = reader.select_rows(
                    ("m_blob_symbol_def", "s"),
                    cols,
                    {"s.name": name},
                    joins=joins,
                    order_by=["s.def_id"],
                )
            except MissingTableError:
                fast_rows = None
            if fast_rows:
                fast_in_tree = self._rank_in_tree_rows(fast_rows, blob_paths, srcarch, bits, kind)
                has_full_def = any(
                    is_prototype_or_decl(
                        r.get("type_name"),
                        r.get("linkage"),
                        path=r.get("fname"),
                        line_s=r.get("line_s"),
                        line_e=r.get("line_e"),
                    ) == 0
                    and (kind != "type" or safe_decode(r["type_name"]) in _TYPE_DEF_NAMES)
                    for r in fast_in_tree
                )
                if has_full_def:
                    return fast_in_tree, fast_rows

        def_rows = reader.select_rows(
            ("m_symbol_def", "s"),
            cols,
            {"s.name": name},
            joins=joins,
            order_by=["s.def_id"],
        )
        in_tree = self._rank_in_tree_rows(def_rows, blob_paths, srcarch, bits, kind)
        if from_file and in_tree:
            self._prefer_reachable(in_tree, blob_paths, vname, arch_id, from_file, srcarch, bits)
            if kind == "type":
                in_tree.sort(key=lambda r: 0 if safe_decode(r["type_name"]) in _TYPE_DEF_NAMES else 1)
        return in_tree, def_rows

    def get_definition_by_ast_id(
        self, version_name: str, ast_id: int, arch: str = DEFAULT_DEFINITION_ARCH
    ) -> dict[str, Any]:
        """Resolve source file, line span, and symbol metadata for one `ast_id` (fast `m_blob_symbol_def` path first)."""
        cols = {
            "def_id": "s.def_id", "ast_id": "s.ast_id", "name": "s.name", "type_id": "s.type_id",
            "type_name": "t.name", "fid": "s.blob_id", "line_s": "s.line_s", "line_e": "s.line_e",
            "tag_id": "s.tag_id", "linkage": "s.linkage",
        }
        joins = [Join(("m_type_descriptor", "t"), {"t.type_id": "s.type_id"})]
        with get_reader() as reader:
            _, vname, blob_paths = self._scope(reader, version_name)
            arch_id, srcarch, bits = definition_arch(vname, arch)
            rows: list[dict[str, Any]] = []
            for source in ("m_blob_symbol_def", "m_symbol_def"):
                try:
                    rows = reader.select_rows(
                        (source, "s"),
                        cols,
                        {"s.ast_id": ast_id},
                        joins=joins,
                        order_by=["s.def_id"],
                        limit=50,
                    )
                except MissingTableError:
                    rows = []
                if rows:
                    in_tree = self._rank_in_tree_rows(rows, blob_paths, srcarch, bits, None)
                    if in_tree:
                        s_row = in_tree[0]
                        return {
                            "version": vname,
                            "ast_id": int(s_row["ast_id"]),
                            "name": safe_decode(s_row["name"]),
                            "symbol_name": safe_decode(s_row["name"]),
                            "type_name": format_symbol_type(safe_decode(s_row["type_name"])),
                            "file_path": safe_decode(s_row["fname"]),
                            "line": s_row["line_s"],
                            "line_s": s_row["line_s"],
                            "line_e": s_row["line_e"],
                            "definition": {
                                "def_id": s_row["def_id"],
                                "ast_id": s_row["ast_id"],
                                "tag_id": s_row["tag_id"],
                                "type_id": s_row["type_id"],
                                "type_name": format_symbol_type(safe_decode(s_row["type_name"])),
                                "fid": s_row["fid"],
                                "file": safe_decode(s_row["fname"]),
                                "line_s": s_row["line_s"],
                                "line_e": s_row["line_e"],
                            },
                            "arch": arch_id,
                        }
            # Fallback to tag placement (m_tag + m_bridge_tag + m_ast)
            tag_rows = reader.select_rows(
                ("m_tag", "tg"),
                {"tag_id": "tg.tag_id", "ast_id": "tg.ast_id", "fid": "bt.blob_id",
                 "line_s": "bt.line_s", "line_e": "bt.line_e", "name": "a.name", "type_name": "td.name",
                 "type_id": "a.type_id"},
                {"tg.ast_id": ast_id},
                joins=[
                    Join(("m_bridge_tag", "bt"), {"bt.tag_id": "tg.tag_id"}),
                    Join(("m_ast", "a"), {"a.ast_id": "tg.ast_id"}),
                    Join(("m_type_descriptor", "td"), {"td.type_id": "a.type_id"}, kind="left"),
                ],
                limit=50,
            )
            in_tree_tags = [r for r in tag_rows if r["fid"] in blob_paths]
            if in_tree_tags:
                r = in_tree_tags[0]
                fpath = best_path(blob_paths[r["fid"]], srcarch, bits)
                sym_name = safe_decode(r.get("name"))
                tname = format_symbol_type(safe_decode(r.get("type_name") or ""))
                return {
                    "version": vname,
                    "ast_id": ast_id,
                    "name": sym_name,
                    "symbol_name": sym_name,
                    "type_name": tname,
                    "file_path": safe_decode(fpath),
                    "line": r["line_s"],
                    "line_s": r["line_s"],
                    "line_e": r["line_e"],
                    "definition": {
                        "ast_id": ast_id,
                        "tag_id": r["tag_id"],
                        "type_id": r.get("type_id"),
                        "type_name": tname,
                        "fid": r["fid"],
                        "file": safe_decode(fpath),
                        "line_s": r["line_s"],
                        "line_e": r["line_e"],
                    },
                    "arch": arch_id,
                }
            raise HTTPException(status_code=404, detail=f"AST node {ast_id} not found in version '{version_name}'.")

    def ranked_definitions(self, version_name: str, name: str, arch: str = DEFAULT_DEFINITION_ARCH,
                           from_file: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        """The in-tree definitions of `name` in the order get_symbol_detail() ranks them (no Kconfig lookup):
        `[{file, line_s, line_e, type_name, linkage}]` (`type_name` the raw AST type name, e.g. `C_structdecl`)."""
        with get_reader() as reader:
            _, vname, blob_paths = self._scope(reader, version_name)
            arch_id, srcarch, bits = definition_arch(vname, arch)
            in_tree, _rows = self._ranked_definitions(reader, name, vname, blob_paths, arch_id, srcarch, bits,
                                                      from_file, kind)
        return [{"file": safe_decode(r["fname"]), "line_s": r["line_s"], "line_e": r["line_e"],
                 "type_name": safe_decode(r["type_name"]), "linkage": r.get("linkage")} for r in in_tree]

    def get_symbol_detail(self, version_name: str, name: str, arch: str = DEFAULT_DEFINITION_ARCH,
                          from_file: str | None = None, kind: str | None = None) -> dict[str, Any]:
        """The definition of a symbol in the revision's tree.

        Among several definitions the one for `arch` wins (see `definition_rank`); with `from_file` (the
        file the symbol is used in), the definitions its #include chain reaches for that ARCH come first
        (`_prefer_reachable`); with `kind="type"` struct / union / enum / typedef definitions rank before
        every other kind (a tag shared with a function or variable resolves to the type). Kconfig symbols are
        looked up in that ARCH's model. `definitions` lists every in-tree definition in rank order. References
        are not part of the answer: get_symbol_xref() computes them, only for the views that show them.
        """
        with get_reader() as reader:
            _, vname, blob_paths = self._scope(reader, version_name)
            arch_id, srcarch, bits = definition_arch(vname, arch)

            # A Kconfig configuration symbol (CONFIG_NET, CONFIG_SMP)
            if name.startswith("CONFIG_") and kind != "type":
                k_res = self._kconfig_detail(vname, name, arch_id)
                if k_res is not None:
                    return k_res

            # Authoritative definition: one whose blob is in this revision's tree, ranked for the ARCH
            in_tree, def_rows = self._ranked_definitions(reader, name, vname, blob_paths, arch_id, srcarch, bits,
                                                         from_file, kind)
            s_row = in_tree[0] if in_tree else (def_rows[0] if def_rows else None)
            if s_row is not None and not in_tree:
                s_row["fname"] = None
            if not s_row:
                # A Kconfig symbol named without its CONFIG_ prefix (NET)
                k_res = self._kconfig_detail(vname, name, arch_id) if kind != "type" else None
                if k_res is not None:
                    return k_res
                raise HTTPException(status_code=404, detail=f"Symbol '{name}' not found in version '{version_name}'.")

            attrs = []
            if s_row.get("ast_id"):
                raw_attrs = reader.select_rows(
                    "m_ast_attribute", ["name", "val"], {"ast_id": s_row["ast_id"]}, order_by=["priority"]
                )
                attrs = [
                    {"name": safe_decode(r.get("name")), "val": safe_decode(r.get("val", ""))}
                    for r in raw_attrs
                    if isinstance(r, dict) and "val" in r
                ]

            return {
                "version": vname,
                "name": name,
                "symbol_name": name,
                "symbol": name,
                "type_name": format_symbol_type(safe_decode(s_row["type_name"])),
                "file_path": safe_decode(s_row["fname"]),
                "line": s_row["line_s"],
                "line_s": s_row["line_s"],
                "definition": {
                    "def_id": s_row["def_id"],
                    "ast_id": s_row["ast_id"],
                    "tag_id": s_row["tag_id"],
                    "type_id": s_row["type_id"],
                    "type_name": format_symbol_type(safe_decode(s_row["type_name"])),
                    "fid": s_row["fid"],
                    "file": safe_decode(s_row["fname"]),
                    "line_s": s_row["line_s"],
                    "line_e": s_row["line_e"],
                    "attributes": attrs,
                },
                "definitions": [
                    {
                        "file": safe_decode(r["fname"]),
                        "line_s": r["line_s"],
                        "line_e": r["line_e"],
                        "type_name": format_symbol_type(safe_decode(r["type_name"])),
                        "ast_id": r["ast_id"],
                        "linkage": r.get("linkage"),
                        "visible": r.get("visible"),
                    }
                    for r in in_tree[:50]
                ],
                "arch": arch_id,
                "from_file": from_file,
            }

    def get_symbol_xref(self, version_name: str, symbol_name: str, limit: int | None = None,
                        arch: str = DEFAULT_DEFINITION_ARCH, name_fallback: bool = True) -> dict[str, Any]:
        """Definitions and references of a symbol; each reference carries its role badge (`type`).

        `definitions` are the definitions in this revision's tree, ranked for `arch` (see `definition_rank`);
        `definition` is the first one. References are looked up for every AST that *is* the symbol, in the
        tree or not, so a revision whose copy of the defining file was never parsed still resolves them.
        A name without any m_symbol_def row falls back to the ASTs of that name (`m_ast.name`), unless
        `name_fallback` is False (a name used inside a function body that is no variable there: its same-named
        ASTs elsewhere in the tree are unrelated).
        """
        with get_reader() as reader:
            _, vname, blob_paths = self._scope(reader, version_name)
            arch_id, srcarch, bits = definition_arch(vname, arch)

            # Resolve symbol definition to ast_id. a.name tells the symbol's own AST from the AST of a marker
            # definition (EXPORT_SYMBOL(sym), an initcall): that one is the macro's content-addressed node,
            # shared by every symbol it marks, so it is shown but never a reference target (see ref_targets)
            def_rows = reader.select_rows(
                ("m_symbol_def", "s"),
                {"ast_id": "s.ast_id", "type_id": "s.type_id", "type_name": "t.name", "line_s": "s.line_s",
                 "line_e": "s.line_e", "blob_id": "s.blob_id", "linkage": "s.linkage", "ast_name": "a.name"},
                {"s.name": symbol_name},
                joins=[
                    Join(("m_type_descriptor", "t"), {"t.type_id": "s.type_id"}),
                    Join(("m_ast", "a"), {"a.ast_id": "s.ast_id"}, "left"),
                ],
            )
            in_tree = [d for d in def_rows if d["blob_id"] in blob_paths]
            # Only definitions of this tree are definitions of this revision: an out-of-tree blob sits at no
            # path here, so it has nothing to show and nothing to jump to
            defs = sorted(
                (
                    {
                        "file": best_path(blob_paths.get(d["blob_id"]), srcarch, bits),
                        "line_s": d["line_s"],
                        "line_e": d["line_e"],
                        "type_name": format_symbol_type(safe_decode(d["type_name"])),
                        "ast_id": d["ast_id"],
                        "linkage": d["linkage"],
                    }
                    for d in in_tree
                ),
                key=lambda d: definition_rank(d["file"], d["linkage"], d["line_s"], srcarch, bits),
            )
            # References are resolved against the AST of the definition the referencing blob was parsed
            # with, so without an in-tree definition every indexed AST of the symbol is a candidate target
            ref_targets = _symbol_asts(in_tree, symbol_name) or _symbol_asts(def_rows, symbol_name)

            # Fallback to m_ast lookup if no explicit m_symbol_def record exists
            if not def_rows and name_fallback:
                tag_rows = reader.select_rows(
                    ("m_ast", "a"),
                    {"ast_id": "a.ast_id", "type_id": "a.type_id", "type_name": "t.name",
                     "blob_id": "bt.blob_id", "line_s": "bt.line_s", "line_e": "bt.line_e"},
                    {"a.name": symbol_name},
                    joins=[
                        Join(("m_type_descriptor", "t"), {"t.type_id": "a.type_id"}),
                        Join(("m_tag", "tg"), {"tg.ast_id": "a.ast_id"}),
                        Join(("m_bridge_tag", "bt"), {"bt.tag_id": "tg.tag_id"}),
                    ],
                    limit=200,
                )
                ref_targets = list(dict.fromkeys(r["ast_id"] for r in tag_rows if r["ast_id"]))[:MAX_XREF_TARGETS]
                tag_rows = [r for r in tag_rows if r["blob_id"] in blob_paths]
                tag_rows.sort(key=lambda r: (path_rank(best_path(blob_paths.get(r["blob_id"]), srcarch, bits), srcarch, bits), r["line_s"] or 0))
                for f_row in tag_rows[:5]:
                    defs.append({
                        "file": best_path(blob_paths.get(f_row["blob_id"]), srcarch, bits),
                        "line_s": f_row["line_s"],
                        "line_e": f_row["line_e"],
                        "type_name": safe_decode(f_row["type_name"]),
                        "ast_id": f_row["ast_id"],
                    })

            # Rust uses of a C symbol (`bindings::foo`) reference the symbol's name, not one of its ASTs
            ast_ids = list(dict.fromkeys(ref_targets + binding_ref_asts(reader, symbol_name)))
            targets = set(ast_ids)
            primary_ast_id = next((d["ast_id"] for d in defs if d["ast_id"] in targets), ast_ids[0] if ast_ids else 0)

            ref_rows = []
            if ast_ids:
                # The referencing file is the path of r.blob_id in this revision (target_fnid is the target's file);
                # the caller is the AST of the tag the reference sits in
                refs = reader.symbol_refs_of_targets(ast_ids, with_caller=True)
                ref_rows = [
                    {**r, "fid": r["fid"], "fname": best_path(blob_paths[r["fid"]], srcarch, bits)}
                    for r in refs
                    if r["fid"] in blob_paths
                ]
                ref_rows.sort(key=lambda r: (r["fname"], r["line"] or 0, r["char_s"] or 0))
                # Always capped: without a limit, a symbol like kmalloc returns tens of thousands
                cap = min(limit, MAX_XREF_REFS) if limit and limit > 0 else MAX_XREF_REFS
                ref_rows = ref_rows[:cap]

            # Reference badges by SymbolRole (Decl, TypeUsage, Call, MemberRef, DeclRef, MacroExpansion)
            role_badges = {1: "Decl", 2: "TypeUsage", 3: "Call", 4: "MemberRef", 5: "DeclRef", 6: "MacroExp"}
            references = [
                {
                    "file": r["fname"],
                    "caller": safe_decode(r["caller"]) if r["caller"] else None,
                    "fid": r["fid"],
                    "line": r["line"],
                    "char_s": r["char_s"],
                    "tag_id": r["tag_id"],
                    "type": role_badges.get(r["role"], "Ref"),
                }
                # Grouped by role (unknown roles with DeclRef), file/line order within a role
                for r in sorted(ref_rows, key=lambda r: r["role"] if r["role"] in role_badges else 5)
            ]

            return {
                "version": vname,
                "arch": arch_id,
                "symbol": symbol_name,
                "name": symbol_name,
                "ast_id": primary_ast_id,
                "definitions": defs,
                "definition": defs[0] if defs else None,
                # The index knows this symbol, but no definition of it sits in this revision's tree: the
                # revision's copy of the defining file was never parsed (its references still resolve)
                "definition_unindexed": bool(def_rows) and not defs,
                "references": references,
            }

    def get_ast_tree(self, ast_id: int, depth: int = 3) -> dict[str, Any]:
        """Recursive m_ast_container hierarchy inspection with tag_id annotations and batched queries."""
        # AST nodes are content-addressed, so one subtree is referenced by many parents. Without a
        # bound and without memoizing subtrees, a deep request re-expands every shared subtree once
        # per path through it: queries and response size grow exponentially in the depth.
        depth = max(0, min(int(depth), MAX_AST_TREE_DEPTH))
        with get_reader() as reader:
            node_cache: dict[int, dict[str, Any]] = {}
            # ast_id -> [(child ast_id, priority)] of every node expanded so far
            children_of: dict[int, list[tuple[int, int]]] = {}
            # (ast_id, remaining depth) -> (subtree, positions it serializes to)
            subtree_cache: dict[tuple[int, int], tuple[dict[str, Any], int]] = {}
            # Positions left: the answer never serializes more than MAX_AST_TREE_NODES nodes
            budget = [MAX_AST_TREE_NODES]

            def fetch_batch_nodes(ast_ids: list[int]) -> None:
                missing = list(dict.fromkeys(aid for aid in ast_ids if aid not in node_cache))
                for i in range(0, len(missing), AST_TREE_CHUNK):
                    chunk = missing[i:i + AST_TREE_CHUNK]
                    nodes = reader.select_rows(
                        ("m_ast", "a"),
                        {"ast_id": "a.ast_id", "name": "a.name", "type_id": "a.type_id", "type_name": "t.name"},
                        {"a.ast_id": chunk},
                        joins=[Join(("m_type_descriptor", "t"), {"t.type_id": "a.type_id"})],
                    )
                    tags = reader.select_rows(
                        "m_tag", {"ast_id": "ast_id", "tag_id": Agg("MIN", "tag_id")}, {"ast_id": chunk},
                        group_by=["ast_id"],
                    )
                    tag_of = {t["ast_id"]: t["tag_id"] for t in tags}
                    for r in nodes:
                        node_cache[r["ast_id"]] = {**r, "tag_id": tag_of.get(r["ast_id"])}

            def expand(roots: list[int], levels: int) -> None:
                """Fetch the containers of `roots` and of their descendants `levels` levels down: one query
                per level (and per AST_TREE_CHUNK nodes) instead of one per node. Each node is expanded once,
                at the shallowest level it appears, where it has the most depth left. Stops early once
                MAX_AST_TREE_NODES nodes are known (the budget truncates the answer before using more);
                build_tree expands what it still needs on demand."""
                frontier = [aid for aid in dict.fromkeys(roots) if aid not in children_of]
                for _ in range(levels):
                    if not frontier:
                        return
                    for i in range(0, len(frontier), AST_TREE_CHUNK):
                        chunk = frontier[i:i + AST_TREE_CHUNK]
                        containers = reader.select_rows(
                            "m_ast_container", ["ast_id", "ref_ast_id", "priority"], {"ast_id": chunk},
                            order_by=["ast_id", "priority"],
                        )
                        for r in containers:
                            children_of.setdefault(r["ast_id"], []).append((r["ref_ast_id"], r["priority"]))
                    for aid in frontier:
                        children_of.setdefault(aid, [])
                    found = [child for aid in frontier for child, _ in children_of[aid]]
                    fetch_batch_nodes(found)
                    if len(node_cache) >= MAX_AST_TREE_NODES:
                        return
                    frontier = [aid for aid in dict.fromkeys(found) if aid not in children_of]

            fetch_batch_nodes([ast_id])
            expand([ast_id], depth)

            def build_tree(curr_ast_id: int, curr_depth: int) -> tuple[dict[str, Any], int]:
                """The subtree under curr_ast_id, built fresh, and the number of positions it serializes to.
                Every node built charges one position to the budget; a memoized subtree reused under
                another parent serializes again, so its caller charges its whole size."""
                budget[0] -= 1
                node = node_cache.get(curr_ast_id)
                if not node:
                    return ({"ast_id": curr_ast_id, "tag_id": None, "name": "unknown", "type_id": 0,
                             "children": []}, 1)

                tid = node["tag_id"]
                node_dict: dict[str, Any] = {
                    "ast_id": curr_ast_id,
                    "tag_id": int(tid) if tid is not None else None,
                    "name": safe_decode(node["name"]),
                    "type_id": node["type_id"],
                    "type_name": safe_decode(node["type_name"]),
                    "children": [],
                }
                if curr_depth <= 0:
                    subtree_cache[(curr_ast_id, curr_depth)] = (node_dict, 1)
                    return (node_dict, 1)

                if curr_ast_id not in children_of:
                    expand([curr_ast_id], curr_depth)

                size = 1
                # Children in m_ast_container priority order; the first one that does not fit in the
                # budget cuts the rest
                for child_ast_id, _priority in children_of[curr_ast_id]:
                    memo = subtree_cache.get((child_ast_id, curr_depth - 1))
                    if memo is not None:
                        child_tree, child_size = memo
                        if child_size > budget[0]:
                            node_dict["truncated"] = True
                            break
                        budget[0] -= child_size
                    else:
                        if budget[0] < 1:
                            node_dict["truncated"] = True
                            break
                        child_tree, child_size = build_tree(child_ast_id, curr_depth - 1)
                    size += child_size
                    # Suppress tag_id on untagged sub-expressions if inner statement/expression.
                    # A memoized subtree may also be the root or another parent's child, so the
                    # suppression goes on a shallow copy instead of mutating the shared node.
                    if child_tree["type_id"] > 20 and child_tree["tag_id"] is not None:
                        child_tree = {**child_tree, "tag_id": None}
                    node_dict["children"].append(child_tree)
                subtree_cache[(curr_ast_id, curr_depth)] = (node_dict, size)
                return (node_dict, size)

            return build_tree(ast_id, depth)[0]

    @staticmethod
    def _blob_of(reader: Any, rev: str, path: str | None) -> int | None:
        """Indexed blob_id of `path` in the tree of `rev` (None when absent or never parsed)."""
        clean = (path or "").strip().strip("/")
        tree = git_tree_resolver.list_tree(rev) if clean else None
        sha = tree.get(clean) if tree else None
        meta = git_tree_resolver.map_blob_hashes(reader, [sha]).get(sha) if sha else None
        return meta[0] if meta else None

    def get_include_symbols(
        self,
        version_name: str,
        ast_id: int,
        tag_id: int | None = None,
        file_path: str | None = None,
        line: int | None = None,
        header: str | None = None,
        arch: str | None = None,
    ) -> dict[str, Any]:
        """Imported symbols and target header file path of a CPPro_include AST node.

        The node stores the directive text and its `m_ast_include` target only. The symbols are the Imports
        panel's items of the referring file at this revision (`ImportsService.get_imports()`: the names its blob
        references in `m_symbol_ref`, resolved through its `#include` closure for ARCH=<arch>) whose `#include`
        chain passes through this directive's header. Each definition location resolves through the header's
        reachable `#include` closure for ARCH=<arch>, then the referring file's imports (its own closure and
        context imports), then the revision's tree.
        """
        from core.globalstuff import normalize_repo_path

        arch = str(arch or DEFAULT_DEFINITION_ARCH).strip()
        if not is_valid_identifier(arch) or len(arch) > 32:
            raise HTTPException(status_code=400, detail="Invalid arch")
        clean_file = (file_path or "").strip().strip("/") or None
        if clean_file and not is_safe_rel_path(clean_file):
            raise HTTPException(status_code=400, detail="Invalid file_path")

        with get_reader() as reader:
            _, version_name, blob_paths = self._scope(reader, version_name)

            target_ast_id = ast_id or 0
            if target_ast_id <= 0 and tag_id:
                t_row = reader.select_one("m_tag", ["ast_id"], {"tag_id": tag_id})
                if t_row and t_row["ast_id"]:
                    target_ast_id = t_row["ast_id"]

            # The include directive of the referring file, looked up in that file's blob at this revision
            file_blob = self._blob_of(reader, version_name, clean_file) if clean_file else None
            if target_ast_id <= 0 and file_blob and line:
                f_row = reader.select_one(
                    ("m_bridge_tag", "bt"),
                    {"ast_id": "a.ast_id"},
                    {"bt.blob_id": file_blob, "a.type_id": 78, "bt.line_s": le(line), "bt.line_e": ge(line)},
                    joins=[
                        Join(("m_tag", "t"), {"t.tag_id": "bt.tag_id"}),
                        Join(("m_ast", "a"), {"a.ast_id": "t.ast_id"}),
                    ],
                )
                if f_row and f_row["ast_id"]:
                    target_ast_id = f_row["ast_id"]

            if target_ast_id <= 0 and file_blob and header:
                clean_hdr = header.strip().strip("<>\"' ;")
                h_row = reader.select_one(
                    ("m_bridge_tag", "bt"),
                    {"ast_id": "a.ast_id"},
                    {"bt.blob_id": file_blob, "a.type_id": 78, "a.name": like(clean_hdr, "contains")},
                    joins=[
                        Join(("m_tag", "t"), {"t.tag_id": "bt.tag_id"}),
                        Join(("m_ast", "a"), {"a.ast_id": "t.ast_id"}),
                    ],
                )
                if h_row and h_row["ast_id"]:
                    target_ast_id = h_row["ast_id"]

            ast_row = None
            if target_ast_id and target_ast_id > 0:
                ast_row = reader.select_one(
                    ("m_ast", "a"),
                    {"ast_id": "a.ast_id", "name": "a.name", "type_id": "a.type_id", "type_name": "td.name"},
                    {"a.ast_id": target_ast_id},
                    joins=[Join(("m_type_descriptor", "td"), {"td.type_id": "a.type_id"}, "left")],
                )

            if not ast_row:
                if (target_ast_id and target_ast_id > 0) and not header and not file_path:
                    raise HTTPException(status_code=404, detail=f"Include AST node {target_ast_id} not found")

                # If include AST node is unindexed or queried with fallback parameters, attempt to resolve header target path gracefully
                hdr_file = ""
                if header:
                    from webapp.backend.services.filesystem_service import (
                        filesystem_service,
                    )
                    try:
                        resolved = filesystem_service.resolve_include(version_name, header, current_file=file_path,
                                                                      arch=arch)
                        hdr_file = resolved.get("path", "")
                    except Exception:  # noqa: BLE001 - an unresolvable header keeps its written name
                        hdr_file = header.strip().strip("<>\"' ;")

                return {
                    "ast_id": target_ast_id or 0,
                    "include_text": header or "#include",
                    "header_file": hdr_file,
                    "symbols": [],
                }

            raw_include_text = safe_decode(ast_row["name"])

            inc_row = reader.select_one(
                ("m_ast_include", "ai"),
                {"fnid": "fn.fnid", "fname": "fn.fname"},
                {"ai.ast_id": target_ast_id},
                joins=[Join(("m_file_name", "fn"), {"fn.fnid": "ai.fnid"})],
            )
            raw_header = safe_decode(inc_row["fname"]) if inc_row else ""
            header_file = normalize_repo_path(raw_header)

        header_file = self._include_header(version_name, arch, header_file, raw_include_text, clean_file, blob_paths)

        symbol_rows: list[dict[str, Any]] = []
        file_items: dict[str, dict[str, Any]] = {}
        if clean_file and file_blob:
            try:
                imports = imports_service.get_imports(version_name, clean_file, arch)
            except HTTPException:
                imports = {"items": []}
            listed: set[str] = set()
            for it in imports.get("items") or ():
                if it.get("kind") == "config":
                    continue
                file_items.setdefault(it["name"], it)
                # Names the file imports through this directive: the item's chain starts at the file itself
                # and its first hop is the directive's header
                chain = it.get("chain") or []
                if (it.get("via") == "include" and len(chain) >= 2 and chain[0] == clean_file
                        and chain[1] == header_file and it["name"] not in listed):
                    listed.add(it["name"])
                    type_id = int(ASTT[it["type_name"]]) if it.get("type_name") in ASTT.__members__ else 0
                    symbol_rows.append({"priority": len(symbol_rows), "ast_id": None, "name": it["name"],
                                        "type_id": type_id, "type_name": it.get("type_name") or ""})

        def_map = self._include_symbol_defs(version_name, arch, header_file, clean_file, symbol_rows, file_items,
                                            blob_paths)

        symbols_list = []
        for r in symbol_rows:
            def_info = def_map.get(r["name"])
            symbols_list.append({
                **r,
                "category": _include_category(r["type_name"]),
                "def_file": def_info["def_file"] if def_info else None,
                "def_line_s": def_info["line_s"] if def_info else None,
            })
        return {
            "ast_id": target_ast_id,
            "include_text": raw_include_text,
            "header_file": header_file,
            "arch": arch,
            "symbols": symbols_list,
        }

    @staticmethod
    def _include_header(version_name: str, arch: str, header_file: str, include_text: str, file_path: str | None,
                        blob_paths: dict[int, list[str]]) -> str:
        """Tree path of the directive's header: the parser's resolved target when the tree holds it, else the
        directive resolved for ARCH=<arch> from the referring file."""
        tree = git_tree_resolver.list_tree(version_name) or {}
        if header_file and header_file in tree:
            return header_file
        if not include_text:
            return header_file
        from webapp.backend.services.filesystem_service import filesystem_service
        try:
            resolved = filesystem_service.resolve_include(version_name, include_text, current_file=file_path, arch=arch)
        except Exception:  # noqa: BLE001 - keep the parser's target
            return header_file
        return resolved.get("path") or header_file

    @staticmethod
    def _include_symbol_defs(version_name: str, arch: str, header_file: str, file_path: str | None,
                             symbol_rows: list[dict[str, Any]], file_items: dict[str, dict[str, Any]],
                             blob_paths: dict[int, list[str]]) -> dict[str, dict[str, Any]]:
        """{name: {"def_file", "line_s"}} of the include's symbols: the header's reachable `#include` closure
        for ARCH=<arch> first (C name space of the declaration, full definitions before prototypes and
        forward declarations), then the referring file's import items (its own closure and context imports),
        then the referring file's closure, then the revision's tree ranked for ARCH=<arch>."""
        wanted = {r["name"]: r["type_name"] or "" for r in symbol_rows}
        out: dict[str, dict[str, Any]] = {}

        def take(items: dict[str, dict[str, Any]]) -> None:
            for name, it in items.items():
                if name in wanted and name not in out:
                    out[name] = {"def_file": it["header_path"], "line_s": it["line"]}

        def missing() -> dict[str, str]:
            return {n: t for n, t in wanted.items() if n not in out}

        if header_file and wanted:
            take(imports_service.closure_definitions(version_name, arch, header_file, wanted)[1])
        if missing() and file_items:
            take({n: it for n, it in file_items.items()
                  if n in wanted and (not wanted[n] or def_namespace(it["type_name"]) == def_namespace(wanted[n]))})
        if missing() and file_path:
            take(imports_service.closure_definitions(version_name, arch, file_path, missing())[1])
        rest = missing()
        if rest:
            _, scope, bits = definition_arch(version_name, arch)
            ranked: dict[str, tuple] = {}
            with get_reader() as reader:
                rows = reader.select_rows(
                    ("m_symbol_def", "s"),
                    {"name": "s.name", "fid": "s.blob_id", "line_s": "s.line_s", "line_e": "s.line_e",
                     "linkage": "s.linkage", "type_name": "t.name"},
                    {"s.name": sorted(rest)},
                    joins=[Join(("m_type_descriptor", "t"), {"t.type_id": "s.type_id"}, "left")],
                )
            for d_row in rows:
                paths = blob_paths.get(d_row["fid"])
                if not paths:
                    continue
                d_name = safe_decode(d_row["name"])
                type_name = safe_decode(d_row["type_name"])
                want = rest.get(d_name)
                if want and def_namespace(type_name) != def_namespace(want):
                    continue
                if import_kind(type_name, d_row["linkage"], d_row["line_s"] or 0, d_row["line_e"] or 0) is None:
                    continue
                path = header_file if header_file in paths else best_path(paths, scope, bits)
                rank = (0 if path == header_file else 1, not path.endswith(".h"),
                        definition_rank(path, d_row["linkage"], d_row["line_s"], scope, bits))
                if d_name not in ranked or rank < ranked[d_name]:
                    ranked[d_name] = rank
                    out[d_name] = {"def_file": path, "line_s": d_row["line_s"]}
        return out

