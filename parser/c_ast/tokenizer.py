"""parser/c_ast/tokenizer.py - Fast Ctypes Tokenizer & Line Coordinate Carriers.

Provides slot-optimized Line spatial coordinate carrier, fast-path token extraction,
direct Latin-1 line array slicing, and underlying memory retention via cc.TokenGroup.
"""
from __future__ import annotations

import bisect
import ctypes
import os
from typing import Any
import clang.cindex as cc

from parser.c_ast.ctypes_bindings import (
    AST_KIND,
    _CLANG_GET_CURSOR_EXTENT,
    _CLANG_GET_CURSOR_LOC,
    _CLANG_GET_FILE_NAME,
    _CLANG_GET_NULL_CURSOR,
    _CLANG_GET_RANGE_START,
    _CLANG_GET_RANGE_END,
    _CLANG_GET_SPELLING_LOC,
    _CLANG_GET_FILE_LOC,
    _CLANG_GET_TOKEN_KIND,
    _CLANG_RANGE_IS_NULL,
    _CLANG_TOKENIZE,
    _CLANG_TOKEN_KIND_MAP,
    _CLANG_VISIT_CHILDREN,
    _CLANG_GET_EXTENT,
    _BYREF_F_PTR,
    _BYREF_S_LINE,
    _BYREF_S_COL,
    _BYREF_S_OFF,
    _BYREF_E_LINE,
    _BYREF_E_COL,
    _BYREF_E_OFF,
    _CTYPES_S_LINE,
    _CTYPES_E_LINE,
    _CTYPES_S_COL,
    _CTYPES_E_COL,
    _CTYPES_REUSABLE_LOC,
    safe_spelling,
)


class Line:
    """Slot-optimized spatial coordinate carrier across source code files."""

    __slots__ = ("line_pos", "char_pos", "code")

    def __init__(
        self,
        arg0: Any = 0,
        arg1: Any = 0,
        arg2: Any = 0,
        arg3: Any = 0,
    ) -> None:
        self.code: str = ""
        if type(arg0) is int:
            self.line_pos = (arg0, int(arg1))
            self.char_pos = (int(arg2), int(arg3))
            return
        if isinstance(arg0, Line):
            self.line_pos = arg0.line_pos
            self.char_pos = arg0.char_pos
            self.code = arg0.code
            return
        elif isinstance(arg0, cc.SourceRange):
            st = _CLANG_GET_RANGE_START(arg0)
            en = _CLANG_GET_RANGE_END(arg0)
            _CLANG_GET_SPELLING_LOC(st, _BYREF_F_PTR, _BYREF_S_LINE, _BYREF_S_COL, _BYREF_S_OFF)
            _CLANG_GET_SPELLING_LOC(en, _BYREF_F_PTR, _BYREF_E_LINE, _BYREF_E_COL, _BYREF_E_OFF)
            self.line_pos = (_CTYPES_S_LINE.value, _CTYPES_E_LINE.value)
            self.char_pos = (_CTYPES_S_COL.value, _CTYPES_E_COL.value)
            return
        elif hasattr(arg0, "line") and isinstance(getattr(arg0, "line"), Line):
            l = getattr(arg0, "line")
            self.line_pos = l.line_pos
            self.char_pos = l.char_pos
            self.code = l.code
            return

        if isinstance(arg0, (tuple, list)):
            self.line_pos = (int(arg0[0]), int(arg0[1]))
            if isinstance(arg1, (tuple, list)):
                self.char_pos = (int(arg1[0]), int(arg1[1]))
            else:
                self.char_pos = (0, 0)
        else:
            self.line_pos = (int(arg0), int(arg1))
            self.char_pos = (int(arg2), int(arg3))

    def cc(self, rawfile: tuple[str, ...]) -> Line:
        """Extract exact raw source string from line array using 1-based coordinates."""
        if not rawfile:
            self.code = ""
            return self

        s_l, e_l = self.line_pos
        s_c, e_c = self.char_pos

        if s_l <= 0 or e_l <= 0:
            self.code = ""
            return self

        raw_len = len(rawfile)
        if s_l > raw_len:
            self.code = ""
            return self

        if s_l == e_l:
            line_str = rawfile[s_l - 1]
            line_len = len(line_str)
            s_idx = max(0, s_c - 1)
            e_idx = min(line_len, e_c - 1) if e_c > 0 else line_len
            self.code = line_str[s_idx:e_idx]
            return self

        slices = []
        for l_num in range(s_l, min(e_l + 1, raw_len + 1)):
            line_str = rawfile[l_num - 1]
            line_len = len(line_str)
            if l_num == s_l:
                s_idx = max(0, s_c - 1)
                slices.append(line_str[s_idx:])
            elif l_num == e_l:
                e_idx = min(line_len, e_c - 1) if e_c > 0 else line_len
                slices.append(line_str[:e_idx])
            else:
                slices.append(line_str)

        self.code = "\n".join(slices)
        return self

    def new_end(self, target: Any) -> Line:
        """Update ending coordinates to match target range."""
        if type(target) is Line:
            self.line_pos = (self.line_pos[0], target.line_pos[1])
            self.char_pos = (self.char_pos[0], target.char_pos[1])
        elif isinstance(target, cc.SourceRange):
            en = _CLANG_GET_RANGE_END(target)
            _CLANG_GET_SPELLING_LOC(en, _BYREF_F_PTR, _BYREF_E_LINE, _BYREF_E_COL, _BYREF_E_OFF)
            self.line_pos = (self.line_pos[0], _CTYPES_E_LINE.value)
            self.char_pos = (self.char_pos[0], _CTYPES_E_COL.value)
        elif hasattr(target, "line") and type(getattr(target, "line")) is Line:
            l = getattr(target, "line")
            self.line_pos = (self.line_pos[0], l.line_pos[1])
            self.char_pos = (self.char_pos[0], l.char_pos[1])
        return self

    def new_end_reversed(self, target: Any) -> Line:
        """Update ending coordinates using the START position of target range."""
        if type(target) is Line:
            self.line_pos = (self.line_pos[0], target.line_pos[0])
            self.char_pos = (self.char_pos[0], target.char_pos[0])
        elif isinstance(target, cc.SourceRange):
            st = _CLANG_GET_RANGE_START(target)
            _CLANG_GET_SPELLING_LOC(st, _BYREF_F_PTR, _BYREF_S_LINE, _BYREF_S_COL, _BYREF_S_OFF)
            self.line_pos = (self.line_pos[0], _CTYPES_S_LINE.value)
            self.char_pos = (self.char_pos[0], _CTYPES_S_COL.value)
        elif hasattr(target, "line") and type(getattr(target, "line")) is Line:
            l = getattr(target, "line")
            self.line_pos = (self.line_pos[0], l.line_pos[0])
            self.char_pos = (self.char_pos[0], l.char_pos[0])
        return self

    def grow(self, target: Any) -> Line:
        """Expand bounding box coordinates to enclose target range."""
        if target is None:
            return self

        ttype = type(target)
        if ttype is Line:
            ts_l, te_l = target.line_pos
            ts_c, te_c = target.char_pos
        else:
            t = getattr(target, "line", None)
            if type(t) is Line:
                ts_l, te_l = t.line_pos
                ts_c, te_c = t.char_pos
            elif isinstance(target, cc.SourceRange):
                t = Line(target)
                ts_l, te_l = t.line_pos
                ts_c, te_c = t.char_pos
            else:
                return self

        if ts_l == 0 and te_l == 0:
            return self

        s_l, e_l = self.line_pos
        if s_l == 0 and e_l == 0:
            self.line_pos = (ts_l, te_l)
            self.char_pos = (ts_c, te_c)
            return self

        s_c, e_c = self.char_pos

        # Short-circuit if already enclosed
        if ts_l > s_l and te_l < e_l:
            return self
        if ts_l == s_l and te_l == e_l and s_c <= ts_c and e_c >= te_c:
            return self

        # Min start
        if ts_l < s_l:
            new_sl, new_sc = ts_l, ts_c
        elif ts_l == s_l:
            new_sl = s_l
            new_sc = min(s_c, ts_c) if s_c > 0 and ts_c > 0 else max(s_c, ts_c)
        else:
            new_sl, new_sc = s_l, s_c

        # Max end
        if te_l > e_l:
            new_el, new_ec = te_l, te_c
        elif te_l == e_l:
            new_el = e_l
            new_ec = max(e_c, te_c)
        else:
            new_el, new_ec = e_l, e_c

        if new_sl != s_l or new_el != e_l:
            self.line_pos = (new_sl, new_el)
        if new_sc != s_c or new_ec != e_c:
            self.char_pos = (new_sc, new_ec)
        return self

    def is_inside(self, extent: Line) -> bool:
        """Check if target extent is completely enclosed within self boundaries."""
        s_l0, s_l1 = self.line_pos
        e_l0, e_l1 = extent.line_pos
        if s_l0 < e_l0 and s_l1 > e_l1:
            return True
        s_c0, s_c1 = self.char_pos
        e_c0, e_c1 = extent.char_pos
        if s_l0 == e_l0 and s_l1 > e_l1:
            return s_c0 <= e_c0
        if s_l0 < e_l0 and s_l1 == e_l1:
            return s_c1 >= e_c1
        if s_l0 == e_l0 and s_l1 == e_l1:
            return s_c0 <= e_c0 and s_c1 >= e_c1
        return False

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Line):
            return self.line_pos == other.line_pos and self.char_pos == other.char_pos
        return False

    def __repr__(self) -> str:
        return f"Line({self.line_pos[0]}:{self.char_pos[0]}..{self.line_pos[1]}:{self.char_pos[1]})"


def get_cursor_line(cursor: cc.Cursor) -> Line:
    """Fast-path ctypes Line extraction from Clang Cursor with in-place caching."""
    cl = getattr(cursor, "_cached_line", None)
    if cl is not None:
        return cl
    raw_cursor = cursor._def_cursor if isinstance(cursor, _MacroBodyRefCursor) else cursor
    ext = _CLANG_GET_CURSOR_EXTENT(raw_cursor)
    st = _CLANG_GET_RANGE_START(ext)
    en = _CLANG_GET_RANGE_END(ext)
    _CLANG_GET_FILE_LOC(st, None, _BYREF_S_LINE, _BYREF_S_COL, None)
    _CLANG_GET_FILE_LOC(en, None, _BYREF_E_LINE, _BYREF_E_COL, None)
    cl = Line.__new__(Line)
    cl.code = ""
    s_l = _CTYPES_S_LINE.value
    e_l = _CTYPES_E_LINE.value
    s_c = _CTYPES_S_COL.value
    e_c = _CTYPES_E_COL.value
    cl.line_pos = (s_l, max(s_l, e_l))
    cl.char_pos = (s_c, e_c if e_l > s_l else max(s_c, e_c))
    cursor._cached_line = cl
    return cl


def _get_tok_start_line(t: Any) -> int:
    return t.line.line_pos[0]


def encapsulate_trailing_delimiter(
    tokens: list[Any], extent: Line, delimiters: tuple[str, ...] = (";", ",")
) -> Line:
    """Expand extent to encapsulate trailing punctuation delimiter on the same line or immediate next line."""
    if not tokens:
        return extent
    e_l, e_c = extent.line_pos[1], extent.char_pos[1]
    idx = bisect.bisect_left(tokens, e_l, key=_get_tok_start_line)
    n = len(tokens)
    for i in range(idx, n):
        tok = tokens[i]
        tl = tok.line
        if tl.line_pos[0] == e_l:
            if tl.char_pos[0] >= e_c:
                if tok.spelling_str in delimiters:
                    extent.grow(tl)
                break
        elif tl.line_pos[0] > e_l:
            if tl.line_pos[0] == e_l + 1 and tl.char_pos[0] <= 2 and tok.spelling_str in delimiters:
                extent.grow(tl)
            break
    return extent


class ParsedToken:
    """Slot-optimized token carrier eliminating ctypes dynamic dict allocations.

    `called`: an identifier whose next token (comments skipped) is `(`, i.e. the name of a call `f(...)`. A function
    named without it (`.read = foo`, `&foo`, `register(foo)`) is a reference, not a call (`mark_calls()`).
    """

    __slots__ = ("line", "spelling_str", "ast_kind", "_cursor", "called")

    def __init__(
        self,
        line: Line,
        spelling_str: str,
        ast_kind: int,
        cursor: Any,
        called: bool = False,
    ) -> None:
        self.line = line
        self.spelling_str = spelling_str
        self.ast_kind = ast_kind
        self._cursor = cursor
        self.called = called

    @property
    def spelling(self) -> str:
        return self.spelling_str

    @property
    def _tu(self) -> Any:
        return getattr(self._cursor, "_tu", None)


def mark_calls(tokens: list[ParsedToken]) -> None:
    """Set `called` on every identifier token followed by `(` (comment tokens in between are skipped)."""
    nxt: ParsedToken | None = None
    ident, comment = AST_KIND.identifier, AST_KIND.comment
    for tok in reversed(tokens):
        if tok.ast_kind == comment:
            continue
        if tok.ast_kind == ident:
            tok.called = nxt is not None and nxt.spelling_str == "("
        nxt = tok


_MAX_ANNOTATE_NODES_PER_LINE = 2_000
_PP_KIND_DIR = 500
_PP_KIND_DEF = 501
_PP_KIND_INST = 502
_PP_KIND_INC = 503
_TYPE_REF_KIND = 43
_TAG_DECL_KINDS = frozenset({2, 3, 5})  # STRUCT_DECL, UNION_DECL, ENUM_DECL
_UNEXPOSED_ATTR_KIND = 401
_CPP_DIRECTIVE_NAMES = frozenset({
    "include",
    "include_next",
    "define",
    "undef",
    "if",
    "ifdef",
    "ifndef",
    "else",
    "elif",
    "elifdef",
    "elifndef",
    "endif",
    "pragma",
    "error",
    "warning",
    "line",
    "ident",
})


class _MacroBodyRefCursor:
    """Lightweight MACRO_INSTANTIATION stand-in for macro names referenced inside `#define` bodies."""

    __slots__ = ("_cached_line", "_def_cursor", "_kind_id", "_spelling_str", "_tu", "kind", "spelling")

    def __init__(self, name: str, def_cursor: Any, tu: Any) -> None:
        self._cached_line: Line | None = None
        self._kind_id = _PP_KIND_INST
        self.kind = cc.CursorKind.MACRO_INSTANTIATION
        self.spelling = name
        self._spelling_str = name
        self._def_cursor = def_cursor
        self._tu = tu

    @property
    def referenced(self) -> Any:
        return self._def_cursor

    @property
    def location(self) -> Any:
        return self._def_cursor.location

    @property
    def extent(self) -> Any:
        return self._def_cursor.extent

    @property
    def type(self) -> Any:
        return self._def_cursor.type

    @property
    def result_type(self) -> Any:
        return self._def_cursor.result_type

    def is_definition(self) -> bool:
        return False

    def get_definition(self) -> Any:
        return self._def_cursor

    def get_children(self) -> Any:
        return iter(())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._def_cursor, name)

    def __bytes__(self) -> bytes:
        return b"MREF:" + self.spelling.encode("latin-1", "ignore")


def _top_annotate_visitor(c: Any, parent: Any, state: Any) -> int:
    (
        f_ref,
        f_ptr,
        target_box,
        matches_target,
        get_cursor_loc,
        get_file_loc,
        ast_roots,
        pp_defs,
        pp_insts,
        pp_incs,
        macro_defs,
    ) = state
    k_id = c._kind_id
    if k_id == _PP_KIND_DEF:
        sp = c.spelling
        if sp:
            macro_defs[sp] = c
    get_file_loc(get_cursor_loc(c), f_ref, None, None, None)
    f_val = f_ptr.value
    target_ptr = target_box[0]
    if f_val != target_ptr and (target_ptr is not None or not matches_target(f_val)):
        return 1  # CXChildVisit_Continue
    if k_id == _PP_KIND_DEF:
        pp_defs.append(c)
    elif k_id == _PP_KIND_INST:
        pp_insts.append(c)
    elif k_id == _PP_KIND_INC:
        pp_incs.append(c)
    elif k_id != _PP_KIND_DIR:
        ast_roots.append(c)
    return 1  # CXChildVisit_Continue


_CB_TOP_ANNOTATE = cc.cursor_visit_callback(_top_annotate_visitor)


def _visit_ast_annotate_node(c: Any, state: Any) -> int:
    (
        cursors,
        spans,
        tok_starts,
        n,
        target_box,
        matches_target,
        line_visits,
        get_cursor_loc,
        get_cursor_extent,
        get_range_start,
        get_range_end,
        get_spelling_loc,
        get_file_loc,
        bisect_left,
        lfsf_ref,
        lfsf_ptr,
        lfl_ref,
        lfl_buf,
        lfc_ref,
        lfc_buf,
        lsf_ref,
        lsf_ptr,
        lsl_ref,
        lsl_buf,
        lsc_ref,
        lsc_buf,
        sf_ref,
        sf_ptr,
        sl_ref,
        sl_buf,
        sc_ref,
        sc_buf,
        ef_ref,
        ef_ptr,
        el_ref,
        el_buf,
        ec_ref,
        ec_buf,
        fsf_ref,
        fsf_ptr,
        fsl_ref,
        fsl_buf,
        fsc_ref,
        fsc_buf,
        fef_ref,
        fef_ptr,
        fel_ref,
        fel_buf,
        fec_ref,
        fec_buf,
    ) = state

    c_loc = get_cursor_loc(c)
    get_file_loc(c_loc, lfsf_ref, lfl_ref, lfc_ref, None)
    lfsf_val = lfsf_ptr.value
    target_ptr = target_box[0]
    in_main_loc = lfsf_val == target_ptr or (target_ptr is None and matches_target(lfsf_val))
    if in_main_loc:
        fl_line = lfl_buf.value
        cnt = line_visits.get(fl_line, 0) + 1
        line_visits[fl_line] = cnt
        if cnt > _MAX_ANNOTATE_NODES_PER_LINE:
            return 1  # CXChildVisit_Continue

    k_id = c._kind_id
    if k_id != _UNEXPOSED_ATTR_KIND:
        cext = get_cursor_extent(c)
        st = get_range_start(cext)
        en = get_range_end(cext)
        get_spelling_loc(st, sf_ref, sl_ref, sc_ref, None)
        get_spelling_loc(en, ef_ref, el_ref, ec_ref, None)
        sf_val = sf_ptr.value
        ef_val = ef_ptr.value
        target_ptr = target_box[0]
        if (sf_val == target_ptr and ef_val == target_ptr) or (
            target_ptr is None and matches_target(sf_val) and matches_target(ef_val)
        ):
            get_file_loc(st, fsf_ref, fsl_ref, fsc_ref, None)
            get_file_loc(en, fef_ref, fel_ref, fec_ref, None)
            sl = sl_buf.value
            sc = sc_buf.value
            el = el_buf.value
            ec = ec_buf.value
            if (
                fsf_ptr.value == sf_val
                and fef_ptr.value == ef_val
                and sl == fsl_buf.value
                and sc == fsc_buf.value
                and el == fel_buf.value
                and ec == fec_buf.value
            ):
                lo = bisect_left(tok_starts, (sl, sc))
                hi = bisect_left(tok_starts, (el, ec))
                span = hi - lo
                if span > 0:
                    if k_id == _TYPE_REF_KIND and span == 1 and cursors[lo]._kind_id in _TAG_DECL_KINDS:
                        return 2  # CXChildVisit_Recurse
                    for idx in range(lo, hi):
                        if span <= spans[idx]:
                            cursors[idx] = c
                            spans[idx] = span
                return 2  # CXChildVisit_Recurse

        # Macro-expanded node whose own cursor location is spelled directly in the main file
        # (e.g. `current->personality` MEMBER_REF_EXPR, `DECLARE_PER_CPU(..., name)`).
        # Skip broken error-recovery declarations with null extent (`0:0..0:0`).
        if in_main_loc and (sf_val or ef_val):
            get_spelling_loc(c_loc, lsf_ref, lsl_ref, lsc_ref, None)
            fl_l = lfl_buf.value
            fl_c = lfc_buf.value
            if lsf_ptr.value == lfsf_val and lsl_buf.value == fl_l and lsc_buf.value == fl_c:
                pos = bisect_left(tok_starts, (fl_l, fl_c))
                if (
                    pos < n
                    and tok_starts[pos] == (fl_l, fl_c)
                    and not (k_id == _TYPE_REF_KIND and cursors[pos]._kind_id in _TAG_DECL_KINDS)
                ):
                    cursors[pos] = c
                    spans[pos] = 1

    return 2  # CXChildVisit_Recurse


def _ast_annotate_visitor(c: Any, parent: Any, state: Any) -> int:
    return _visit_ast_annotate_node(c, state)


_CB_AST_ANNOTATE = cc.cursor_visit_callback(_ast_annotate_visitor)


def _annotate_tokens_from_cursors(
    parsed_tu: cc.TranslationUnit,
    fullfilename: str,
    tok_starts: list[tuple[int, int]],
    tok_spellings: list[str],
    tok_kinds: list[int],
    tok_lines: list[Line],
) -> list[Any]:
    """Annotate tokens via bounded AST traversal + preprocessing cursor intervals."""
    n = len(tok_starts)
    cc.Cursor._tu = parsed_tu
    null_cursor = _CLANG_GET_NULL_CURSOR()
    cursors: list[Any] = [null_cursor] * n
    if n == 0:
        return cursors

    spans: list[int] = [n + 1] * n
    target_real = os.path.realpath(fullfilename)
    target_file = cc.File.from_name(parsed_tu, fullfilename) or cc.File.from_name(parsed_tu, target_real)
    target_box: list[int | None] = [
        ctypes.cast(target_file._as_parameter_, ctypes.c_void_p).value if target_file else None
    ]
    real_cache: dict[int, bool] = {}

    def matches_target(file_ptr_val: int | None) -> bool:
        if not file_ptr_val:
            return False
        tptr = target_box[0]
        if tptr is not None:
            return file_ptr_val == tptr
        cached = real_cache.get(file_ptr_val)
        if cached is not None:
            return cached
        try:
            fname = str(cc._CXString.from_result(_CLANG_GET_FILE_NAME(file_ptr_val)) or "")
        except Exception:  # noqa: BLE001
            fname = ""
        is_match = bool(fname) and (fname == fullfilename or os.path.realpath(fname) == target_real)
        real_cache[file_ptr_val] = is_match
        if is_match:
            target_box[0] = file_ptr_val
        return is_match

    ast_roots: list[Any] = []
    pp_defs: list[Any] = []
    pp_insts: list[Any] = []
    pp_incs: list[Any] = []
    macro_defs: dict[str, Any] = {}

    get_cursor_loc = _CLANG_GET_CURSOR_LOC
    get_cursor_extent = _CLANG_GET_CURSOR_EXTENT
    get_range_start = _CLANG_GET_RANGE_START
    get_range_end = _CLANG_GET_RANGE_END
    get_spelling_loc = _CLANG_GET_SPELLING_LOC
    get_file_loc = _CLANG_GET_FILE_LOC
    bisect_left = bisect.bisect_left

    f_ptr = ctypes.c_void_p()
    f_ref = ctypes.byref(f_ptr)
    top_state = (
        f_ref,
        f_ptr,
        target_box,
        matches_target,
        get_cursor_loc,
        get_file_loc,
        ast_roots,
        pp_defs,
        pp_insts,
        pp_incs,
        macro_defs,
    )
    _CLANG_VISIT_CHILDREN(parsed_tu.cursor, _CB_TOP_ANNOTATE, top_state)

    lfsf_ptr = ctypes.c_void_p()
    lsf_ptr = ctypes.c_void_p()
    sf_ptr = ctypes.c_void_p()
    ef_ptr = ctypes.c_void_p()
    fsf_ptr = ctypes.c_void_p()
    fef_ptr = ctypes.c_void_p()
    lfl_buf = cc.c_uint()
    lfc_buf = cc.c_uint()
    lsl_buf = cc.c_uint()
    lsc_buf = cc.c_uint()
    sl_buf = cc.c_uint()
    sc_buf = cc.c_uint()
    el_buf = cc.c_uint()
    ec_buf = cc.c_uint()
    fsl_buf = cc.c_uint()
    fsc_buf = cc.c_uint()
    fel_buf = cc.c_uint()
    fec_buf = cc.c_uint()

    lfsf_ref = ctypes.byref(lfsf_ptr)
    lsf_ref = ctypes.byref(lsf_ptr)
    sf_ref = ctypes.byref(sf_ptr)
    ef_ref = ctypes.byref(ef_ptr)
    fsf_ref = ctypes.byref(fsf_ptr)
    fef_ref = ctypes.byref(fef_ptr)
    lfl_ref = ctypes.byref(lfl_buf)
    lfc_ref = ctypes.byref(lfc_buf)
    lsl_ref = ctypes.byref(lsl_buf)
    lsc_ref = ctypes.byref(lsc_buf)
    sl_ref = ctypes.byref(sl_buf)
    sc_ref = ctypes.byref(sc_buf)
    el_ref = ctypes.byref(el_buf)
    ec_ref = ctypes.byref(ec_buf)
    fsl_ref = ctypes.byref(fsl_buf)
    fsc_ref = ctypes.byref(fsc_buf)
    fel_ref = ctypes.byref(fel_buf)
    fec_ref = ctypes.byref(fec_buf)

    line_visits: dict[int, int] = {}
    ast_state = (
        cursors,
        spans,
        tok_starts,
        n,
        target_box,
        matches_target,
        line_visits,
        get_cursor_loc,
        get_cursor_extent,
        get_range_start,
        get_range_end,
        get_spelling_loc,
        get_file_loc,
        bisect_left,
        lfsf_ref,
        lfsf_ptr,
        lfl_ref,
        lfl_buf,
        lfc_ref,
        lfc_buf,
        lsf_ref,
        lsf_ptr,
        lsl_ref,
        lsl_buf,
        lsc_ref,
        lsc_buf,
        sf_ref,
        sf_ptr,
        sl_ref,
        sl_buf,
        sc_ref,
        sc_buf,
        ef_ref,
        ef_ptr,
        el_ref,
        el_buf,
        ec_ref,
        ec_buf,
        fsf_ref,
        fsf_ptr,
        fsl_ref,
        fsl_buf,
        fsc_ref,
        fsc_buf,
        fef_ref,
        fef_ptr,
        fel_ref,
        fel_buf,
        fec_ref,
        fec_buf,
    )

    # Pass 1: AST cursors (preorder, bounded per source line to defeat macro blowups)
    for root in ast_roots:
        if _visit_ast_annotate_node(root, ast_state) == 2:
            _CLANG_VISIT_CHILDREN(root, _CB_AST_ANNOTATE, ast_state)

    # Pass 2a: Preprocessor directive lines (`#ifdef`, `#endif`, `#define`, etc.)
    pp_dir_cursor = _CLANG_GET_NULL_CURSOR()
    pp_dir_cursor._kind_id = _PP_KIND_DIR
    comment_kind = AST_KIND.comment
    ident_kind = AST_KIND.identifier
    for idx in range(n):
        if tok_spellings[idx] != "#":
            continue
        line_no = tok_starts[idx][0]
        is_line_start = True
        j = idx - 1
        while j >= 0 and tok_lines[j].line_pos[1] >= line_no:
            if tok_kinds[j] != comment_kind:
                is_line_start = False
                break
            j -= 1
        if (
            is_line_start
            and idx + 1 < n
            and tok_starts[idx + 1][0] == line_no
            and tok_spellings[idx + 1] in _CPP_DIRECTIVE_NAMES
        ):
            cursors[idx] = pp_dir_cursor
            cursors[idx + 1] = pp_dir_cursor
            if tok_spellings[idx + 1] not in ("include", "include_next", "define"):
                k = idx + 2
                while k < n and tok_starts[k][0] == line_no:
                    cursors[k] = pp_dir_cursor
                    k += 1

    # Pass 2b: MACRO_DEFINITION (501) and INCLUSION_DIRECTIVE (503)
    for c in pp_defs:
        cext = get_cursor_extent(c)
        get_spelling_loc(get_range_start(cext), sf_ref, sl_ref, sc_ref, None)
        get_spelling_loc(get_range_end(cext), ef_ref, el_ref, ec_ref, None)
        sf_val = sf_ptr.value
        ef_val = ef_ptr.value
        target_ptr = target_box[0]
        if (sf_val == target_ptr and ef_val == target_ptr) or (
            target_ptr is None and matches_target(sf_val) and matches_target(ef_val)
        ):
            lo = bisect_left(tok_starts, (sl_buf.value, sc_buf.value))
            hi = bisect_left(tok_starts, (el_buf.value, ec_buf.value))
            for idx in range(lo, hi):
                cursors[idx] = c
            if hi > lo:
                def_name = c.spelling
                body_start = lo + 1
                params: set[str] = set()
                if (
                    body_start < hi
                    and tok_spellings[body_start] == "("
                    and tok_lines[body_start].line_pos[0] == tok_lines[lo].line_pos[1]
                    and tok_lines[body_start].char_pos[0] == tok_lines[lo].char_pos[1]
                ):
                    k = body_start + 1
                    while k < hi and tok_spellings[k] != ")":
                        if tok_kinds[k] == ident_kind:
                            params.add(tok_spellings[k])
                        k += 1
                    body_start = k + 1
                for k in range(body_start, hi):
                    if tok_kinds[k] == ident_kind:
                        sp = tok_spellings[k]
                        if sp != def_name and sp not in params and sp in macro_defs:
                            cursors[k] = _MacroBodyRefCursor(sp, macro_defs[sp], parsed_tu)

    for c in pp_incs:
        cext = get_cursor_extent(c)
        get_spelling_loc(get_range_start(cext), sf_ref, sl_ref, sc_ref, None)
        get_spelling_loc(get_range_end(cext), ef_ref, el_ref, ec_ref, None)
        sf_val = sf_ptr.value
        ef_val = ef_ptr.value
        target_ptr = target_box[0]
        if (sf_val == target_ptr and ef_val == target_ptr) or (
            target_ptr is None and matches_target(sf_val) and matches_target(ef_val)
        ):
            sl = sl_buf.value
            lo = bisect_left(tok_starts, (sl, sc_buf.value))
            hi = bisect_left(tok_starts, (el_buf.value, ec_buf.value))
            if lo > 0 and tok_spellings[lo - 1] == "#" and tok_starts[lo - 1][0] == sl:
                lo -= 1
            for idx in range(lo, hi):
                cursors[idx] = c

    # Pass 2c: MACRO_INSTANTIATION (502)
    for c in pp_insts:
        st = get_range_start(get_cursor_extent(c))
        get_spelling_loc(st, sf_ref, sl_ref, sc_ref, None)
        sf_val = sf_ptr.value
        target_ptr = target_box[0]
        if sf_val == target_ptr or (target_ptr is None and matches_target(sf_val)):
            get_file_loc(st, fsf_ref, fsl_ref, fsc_ref, None)
            sl = sl_buf.value
            sc = sc_buf.value
            if fsf_ptr.value == sf_val and sl == fsl_buf.value and sc == fsc_buf.value:
                pos = bisect_left(tok_starts, (sl, sc))
                if pos < n and tok_starts[pos] == (sl, sc):
                    cursors[pos] = c

    return cursors


class TokenStream:
    """High-speed token and cursor streaming engine backed by direct ctypes calls."""

    def __init__(
        self,
        parsed_tu: cc.TranslationUnit,
        fullfilename: str,
        rawfile: tuple[str, ...] | None = None,
        file_size: int | None = None,
    ) -> None:
        self.parsed_tu = parsed_tu
        self.fullfilename = fullfilename
        self.count = 0
        self.tokens_array: list[ParsedToken] = []

        extent = _CLANG_GET_CURSOR_EXTENT(parsed_tu.cursor)
        if _CLANG_RANGE_IS_NULL(extent):
            return

        tokens_memory = ctypes.POINTER(cc.Token)()
        tokens_count = ctypes.c_uint()
        _CLANG_TOKENIZE(
            parsed_tu._as_parameter_,
            extent,
            ctypes.byref(tokens_memory),
            ctypes.byref(tokens_count),
        )

        self.count = int(tokens_count.value)
        if self.count < 1:
            return

        # Set class-level _tu so cursors don't require per-instance dynamic dict allocation
        cc.Cursor._tu = parsed_tu

        temp_tokens_array = ctypes.cast(
            tokens_memory,
            ctypes.POINTER(cc.Token * self.count),
        ).contents

        rawfile_len = len(rawfile) if rawfile else 0
        get_extent = _CLANG_GET_EXTENT
        get_spelling_loc = _CLANG_GET_SPELLING_LOC
        token_kind_map = _CLANG_TOKEN_KIND_MAP
        byref_s_l = _BYREF_S_LINE
        byref_s_c = _BYREF_S_COL
        byref_e_l = _BYREF_E_LINE
        byref_e_c = _BYREF_E_COL
        s_l_val = _CTYPES_S_LINE
        e_l_val = _CTYPES_E_LINE
        s_c_val = _CTYPES_S_COL
        e_c_val = _CTYPES_E_COL

        loc = _CTYPES_REUSABLE_LOC
        loc_ptr = loc.ptr_data
        parsed_tu_ptr = parsed_tu._as_parameter_

        tok_starts: list[tuple[int, int]] = []
        tok_lines: list[Line] = []
        tok_spellings: list[str] = []
        tok_kinds: list[int] = []
        starts_append = tok_starts.append
        lines_append = tok_lines.append
        spellings_append = tok_spellings.append
        kinds_append = tok_kinds.append

        prev_s_l = -1
        prev_e_l = -1
        prev_line_pos = (0, 0)
        prev_raw_line = ""
        prev_line_idx = -1

        for token in temp_tokens_array:
            # Direct SourceLocation configuration (bypasses 2 C-calls + 2 struct allocs + from_param)
            ext = get_extent(parsed_tu_ptr, token)
            p0, p1 = ext.ptr_data[0], ext.ptr_data[1]
            loc_ptr[0] = p0
            loc_ptr[1] = p1
            loc.int_data = ext.begin_int_data
            get_spelling_loc(loc, None, byref_s_l, byref_s_c, None)

            loc.int_data = ext.end_int_data
            get_spelling_loc(loc, None, byref_e_l, byref_e_c, None)

            s_line = s_l_val.value
            e_line = e_l_val.value
            s_col = s_c_val.value
            e_col = e_c_val.value

            if s_line == prev_s_l and e_line == prev_e_l:
                line_pos = prev_line_pos
            else:
                line_pos = (s_line, e_line)
                prev_s_l = s_line
                prev_e_l = e_line
                prev_line_pos = line_pos

            l = Line.__new__(Line)
            l.code = ""
            l.line_pos = line_pos
            l.char_pos = (s_col, e_col)

            if s_line == e_line and 0 < s_line <= rawfile_len:
                if s_line != prev_line_idx:
                    prev_line_idx = s_line
                    prev_raw_line = rawfile[s_line - 1]
                spelling_str = prev_raw_line[s_col - 1 : e_col - 1]
            else:
                try:
                    token._tu = parsed_tu
                    spelling_str = token.spelling or ""
                except (UnicodeDecodeError, Exception):
                    spelling_str = ""
                if "\\" in spelling_str and ("\\\n" in spelling_str or "\\\r\n" in spelling_str):
                    spelling_str = spelling_str.replace("\\\r\n", "").replace("\\\n", "")

            starts_append((s_line, s_col))
            lines_append(l)
            spellings_append(spelling_str)
            kinds_append(token_kind_map[token.int_data[0]])

        raw_cursors = _annotate_tokens_from_cursors(
            parsed_tu,
            fullfilename,
            tok_starts,
            tok_spellings,
            tok_kinds,
            tok_lines,
        )

        tokens_array: list[ParsedToken] = []
        tokens_append = tokens_array.append
        prev_cursor = None
        prev_bytes = b""
        prev_kind = -1
        for i in range(self.count):
            raw_c = raw_cursors[i]
            k_id = raw_c._kind_id
            if prev_cursor is not None and k_id == prev_kind and bytes(raw_c) == prev_bytes:
                cursor = prev_cursor
            else:
                cursor = raw_c
                prev_cursor = cursor
                prev_kind = k_id
                prev_bytes = bytes(raw_c)
            tokens_append(ParsedToken(tok_lines[i], tok_spellings[i], tok_kinds[i], cursor))

        mark_calls(tokens_array)
        self.tokens_array = tokens_array
        # Retain token memory pointer to prevent premature garbage collection
        self.token_group = cc.TokenGroup(parsed_tu, tokens_memory, tokens_count)

    @property
    def cursors_array(self) -> list[Any]:
        """Backward-compatibility property returning cursors matching tokens_array."""
        return [t._cursor for t in self.tokens_array]
