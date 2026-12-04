"""parser/c_ast/cursor_tree.py - Semantic Cursor Tree Partitioner & AST Resolver.

Provides:
- SemanticPartitioner: High-fidelity partitioning of tokens and cursors into AST nodes.
- Zone & Zone_Type: Scope boundary management (functions, structs, enums, statements).
- C_Type: Semantic parsing and extraction of C types, specifiers, qualifiers, and declarations.
- resolve_cursor_type_ast: Relational symbol resolution from Clang cursors.
- resolve_cppro_scopes: Preprocessor conditional branch coordinate linking.
"""
from __future__ import annotations
import logging
from collections import deque
from pathlib import Path
import ctypes
import os
import re
from typing import Any, Callable
import clang.cindex as cc

from core.globalstuff import (
    G,
    ASTT,
    REF_POS,
    REF_MULTI,
    REF_NO_REF,
    REF_ROOT,
    REF_FILE,
    SymbolRole,
    SymbolLinkage,
    OP_REF,
    STANDARD_C_KEYWORDS,
    normalize_repo_path,
)
from core.DBLayout import (
    m_file,
    m_ast,
    m_ast_container,
    m_ast_include,
    m_file_name,
    m_ast_attribute,
)
from core.SymbolRows import (
    record_def as record_symbol_def,
    record_ref as record_symbol_ref,
)
from parser.c_ast.ctypes_bindings import (
    AST_KIND,
    safe_spelling,
    safe_cursor_spelling,
    _CLANG_VISIT_CHILDREN,
    _CLANG_GET_CURSOR_LOC,
    _CLANG_GET_FILE_LOC,
    _CLANG_GET_CURSOR_REFERENCED,
    _CLANG_CURSOR_IS_NULL,
    _CLANG_MACRO_IS_FUNCTION_LIKE,
)
from parser.c_ast.tokenizer import (
    Line,
    get_cursor_line,
    encapsulate_trailing_delimiter,
)
from parser.c_ast.ast_nodes import (
    Ast,
    End_Mode,
    Zone_Type,
    CQual,
    TypeToken,
    TypeSegment,
    TSRef,
    get_notbind_type,
    Ast_Comment,
    Ast_ASM_Directive,
    Ast_ASM_Macro,
    Ast_ASM_Instruction,
    Ast_ASM_Label,
    Ast_ASM_Comment,
    CPPro,
    CPPro_if,
    CPPro_elif,
    CPPro_else,
    CPPro_endif,
    CPPro_ifdef,
    CPPro_ifndef,
    CPPro_elifdef,
    CPPro_elifndef,
    CPPro_define,
    CPPro_undef,
    CPPro_include,
    CPPro_include_next,
    CPPro_ident,
    CPPro_embed,
    CPPro_line,
    CPPro_error,
    CPPro_warning,
    CPPro_pragma,
    CPPro_defined,
    Ast_CallExpr,
    Ast_MemberRefExpr,
    Ast_DeclRefExpr,
    Ast_MacroRefExpr,
    Ast_TypeRefExpr,
)

logger = logging.getLogger(__name__)

_DEF_TYPES = frozenset({ASTT.C_struct, ASTT.C_functionproto, ASTT.C_union, ASTT.C_enum})
_PUNCT_IGNORED = frozenset({",", ";"})
_BRACE_ZONE_TYPES = frozenset({Zone_Type.Compound_Stmt, Zone_Type.Declared_Args, Zone_Type.Enum_Content})
_VALID_TOP_KINDS = frozenset({
    cc.CursorKind.STRUCT_DECL,
    cc.CursorKind.UNION_DECL,
    cc.CursorKind.ENUM_DECL,
    cc.CursorKind.FUNCTION_DECL,
    cc.CursorKind.CXX_METHOD,
    cc.CursorKind.VAR_DECL,
    cc.CursorKind.TYPEDEF_DECL,
    cc.CursorKind.STATIC_ASSERT,
    cc.CursorKind.ASM_STMT,
})
_NON_NAME_TOKENS = frozenset({"struct", "union", "enum", "(", "*", ""})
_NAMED_TYPE_TOKENS = frozenset({ASTT.C_struct, ASTT.C_union, ASTT.C_enum, ASTT.C_SCtypedef})
_VAR_DECL_MACROS = frozenset({
    "DEFINE_SPINLOCK",
    "DEFINE_RAW_SPINLOCK",
    "DEFINE_RWLOCK",
    "DEFINE_MUTEX",
    "DEFINE_SEQLOCK",
    "DECLARE_RWSEM",
    "DECLARE_MUTEX",
    "DECLARE_SEMAPHORE",
    "DECLARE_BITMAP",
    "LIST_HEAD",
    "HLIST_HEAD",
    "BLOCKING_NOTIFIER_HEAD",
    "RAW_NOTIFIER_HEAD",
    "ATOMIC_NOTIFIER_HEAD",
    "SRCU_NOTIFIER_HEAD",
    "DEFINE_TIMER",
    "DECLARE_WORK",
    "DECLARE_DELAYED_WORK",
    "DECLARE_TASKLET",
    "DECLARE_WAIT_QUEUE_HEAD",
    "DECLARE_WAITQUEUE",
    "DEFINE_WAIT",
    "DEFINE_IDR",
    "DEFINE_IDA",
    "DECLARE_COMPLETION",
    "DECLARE_COMPLETION_ONSTACK",
    "DEFINE_SIMPLE_ATTRIBUTE",
    "DEFINE_KTHREAD_WORK",
    "DEFINE_KTHREAD_WORKER",
    "DEFINE_KTHREAD_WORKER_ONSTACK",
    "DEFINE_KTHREAD_WORK_ONSTACK",
    "DECLARE_DEFERRED_WORK",
    "DECLARE_TASKLET_DISABLED",
    "DEFINE_STATIC_KEY_TRUE",
    "DEFINE_STATIC_KEY_FALSE",
    "DECLARE_STATIC_KEY_TRUE",
    "DECLARE_STATIC_KEY_FALSE",
    "DEFINE_SRCU",
    "DEFINE_STATIC_SRCU",
    "DECLARE_WAIT_QUEUE_HEAD_ONSTACK",
    "DECLARE_KFIFO",
    "DECLARE_KFIFO_PTR",
    "DEFINE_KFIFO",
    "DEFINE_WW_MUTEX",
    "DEFINE_STATIC_CALL",
    "DEFINE_STATIC_CALL_NULL",
    "DECLARE_STATIC_CALL",
    "DEFINE_STATIC_KEY_TRUE_RO",
    "DEFINE_STATIC_KEY_FALSE_RO",
    "DECLARE_STATIC_KEY_TRUE_RO",
    "DECLARE_STATIC_KEY_FALSE_RO",
    "DEFINE_GUARD",
    "DEFINE_LOCK_GUARD_1",
    "DEFINE_LOCK_GUARD_2",
    "DEFINE_SHOW_ATTRIBUTE",
    "DEFINE_PROC_SHOW_ATTRIBUTE",
    "DEFINE_DEBUGFS_ATTRIBUTE",
    "DEVICE_ATTR",
    "DEVICE_ATTR_RO",
    "DEVICE_ATTR_WO",
    "DEVICE_ATTR_RW",
    "DEVICE_ATTR_ADMIN_RO",
    "DEVICE_ATTR_ADMIN_RW",
    "DRIVER_ATTR",
    "DRIVER_ATTR_RO",
    "DRIVER_ATTR_WO",
    "DRIVER_ATTR_RW",
    "CLASS_ATTR",
    "CLASS_ATTR_RO",
    "CLASS_ATTR_WO",
    "CLASS_ATTR_RW",
    "CLASS_ATTR_STRING",
    "BUS_ATTR",
    "BUS_ATTR_RO",
    "BUS_ATTR_WO",
    "BUS_ATTR_RW",
    "BIN_ATTR",
    "BIN_ATTR_RO",
    "BIN_ATTR_WO",
    "BIN_ATTR_RW",
    "BIN_ATTR_ADMIN_RO",
    "BIN_ATTR_ADMIN_RW",
})
_LOCK_MACROS = _VAR_DECL_MACROS
_TRACE_MACROS_ARG0 = frozenset({
    "TRACE_EVENT",
    "TRACE_EVENT_CONDITION",
    "TRACE_EVENT_FLAGS",
    "TRACE_EVENT_FN",
    "DECLARE_EVENT_CLASS",
    "DECLARE_TRACE",
    "DECLARE_TRACE_NOARGS",
    "DECLARE_TRACE_CONDITION",
    "DEFINE_TRACE",
    "DEFINE_TRACE_NOARGS",
    "DEFINE_WBC_EVENT",
    "DEFINE_WRITEBACK_EVENT",
    "DEFINE_WRITEBACK_WORK_EVENT",
})
_TRACE_MACROS_ARG1 = frozenset({
    "DEFINE_EVENT",
    "DEFINE_EVENT_CONDITION",
    "DEFINE_EVENT_PRINT",
})
_TRACE_MACROS = _TRACE_MACROS_ARG0 | _TRACE_MACROS_ARG1
_MODULE_PARAM_MACROS = frozenset({
    "module_param",
    "module_param_named",
    "module_param_array",
    "module_param_array_named",
    "module_param_string",
    "core_param",
    "early_param",
    "__setup",
})
_ASM_ENTRY_MACROS = frozenset({
    "ENTRY",
    "GLOBAL",
    "DO_ERROR",
    "DO_ERROR_INFO",
})
_PERCPU_MACROS = frozenset({
    "DEFINE_PER_CPU",
    "DEFINE_PER_CPU_SHARED_ALIGNED",
    "DEFINE_PER_CPU_ALIGNED",
    "DEFINE_PER_CPU_PAGE_ALIGNED",
    "DEFINE_PER_CPU_READ_MOSTLY",
    "DEFINE_PER_CPU_FIRST",
    "DEFINE_PER_CPU_SECTION",
    "DECLARE_PER_CPU",
    "DECLARE_PER_CPU_SHARED_ALIGNED",
    "DECLARE_PER_CPU_ALIGNED",
    "DECLARE_PER_CPU_PAGE_ALIGNED",
    "DECLARE_PER_CPU_READ_MOSTLY",
    "DECLARE_PER_CPU_FIRST",
    "DECLARE_PER_CPU_SECTION",
})
_EXPORT_MACROS = frozenset({
    "EXPORT_SYMBOL",
    "EXPORT_SYMBOL_GPL",
    "EXPORT_UNUSED_SYMBOL",
    "EXPORT_UNUSED_SYMBOL_GPL",
    "EXPORT_TRACEPOINT_SYMBOL",
    "EXPORT_TRACEPOINT_SYMBOL_GPL",
    "EXPORT_PER_CPU_SYMBOL",
    "EXPORT_PER_CPU_SYMBOL_GPL",
    "EXPORT_SYMBOL_NS",
    "EXPORT_SYMBOL_NS_GPL",
})
_INITCALL_MACROS = frozenset({
    "module_init",
    "module_exit",
    "subsys_initcall",
    "fs_initcall",
    "device_initcall",
    "late_initcall",
    "core_initcall",
    "postcore_initcall",
    "arch_initcall",
    "console_initcall",
    "security_initcall",
    "early_initcall",
    "__initcall",
})
_DEVICE_TABLE_MACROS = frozenset({
    "MODULE_DEVICE_TABLE",
})
_SYSFS_ATTR_MACROS = frozenset({
    "DEVICE_ATTR",
    "DEVICE_ATTR_RO",
    "DEVICE_ATTR_RW",
    "DEVICE_ATTR_WO",
    "SYSFS_ATTR_RO",
    "SYSFS_ATTR_RW",
    "CLASS_ATTR_RW",
    "CLASS_ATTR_RO",
    "BUS_ATTR_RO",
    "BUS_ATTR_RW",
    "DRIVER_ATTR_RO",
    "DRIVER_ATTR_RW",
    "__ATTR",
    "__ATTR_RO",
    "__ATTR_RW",
    "__ATTR_NULL",
    "BIN_ATTR",
    "BIN_ATTR_RO",
    "BIN_ATTR_RW",
    "BIN_ATTR_WO",
    "SENSOR_ATTR",
    "SENSOR_ATTR_2",
    "SENSOR_DEVICE_ATTR",
    "SENSOR_DEVICE_ATTR_2",
    "IIO_DEVICE_ATTR",
    "IIO_DEVICE_ATTR_RO",
    "IIO_DEVICE_ATTR_RW",
    "SYSDEV_ATTR",
    "SYSDEV_CLASS_ATTR",
    "CLASS_ATTR_WO",
    "DEVICE_ATTR_ADMIN_RO",
    "DEVICE_ATTR_ADMIN_RW",
    "DRIVER_ATTR_WO",
    "BUS_ATTR_WO",
})
# Kernel macros that name the declaration they open (`extract()` reads the defined name from their first argument)
_NAMING_KERNEL_MACROS = _EXPORT_MACROS | _SYSFS_ATTR_MACROS
_KNOWN_MACRO_FUNCS = frozenset({
    "MODULE_AUTHOR",
    "MODULE_DESCRIPTION",
    "MODULE_LICENSE",
    "MODULE_VERSION",
    "MODULE_ALIAS",
    "MODULE_FIRMWARE",
    "MODULE_INFO",
    "MODULE_PARM_DESC",
    "RESERVE_BRK",
    "LOOP_ATTR_RO",
    "ENDPROC",
    "END",
    "WEAK",
    "guard",
    "scoped_guard",
    *_LOCK_MACROS,
    *_TRACE_MACROS,
    *_MODULE_PARAM_MACROS,
    *_ASM_ENTRY_MACROS,
    *_PERCPU_MACROS,
    *_EXPORT_MACROS,
    *_INITCALL_MACROS,
    *_DEVICE_TABLE_MACROS,
    *_SYSFS_ATTR_MACROS,
})

_TYPE_REF_TARGET_KINDS = frozenset({2, 3, 5, 20})  # STRUCT_DECL, UNION_DECL, ENUM_DECL, TYPEDEF_DECL


def _get_cursor_referenced(cursor: Any) -> Any:
    """Return the referenced `cc.Cursor`, unwrapping `_MacroBodyRefCursor` without ctypes FFI error."""
    def_cursor = getattr(cursor, "_def_cursor", None)
    if def_cursor is not None:
        return def_cursor
    return _CLANG_GET_CURSOR_REFERENCED(cursor)


def _type_ref_target(cursor: Any) -> bool:
    """True when a `TYPE_REF` cursor names a resolved record / enum / typedef (unresolved names: lexical_refs.py)."""
    try:
        ref = _get_cursor_referenced(cursor)
        return not _CLANG_CURSOR_IS_NULL(ref) and ref._kind_id in _TYPE_REF_TARGET_KINDS
    except Exception:  # noqa: BLE001
        return False


def _is_renamed_function_name(token: Any, cursor: Any, fn_cur: Any) -> bool:
    """True when `token` is the declarator name of `fn_cur` spelled through an object-like macro: its cursor is the
    `MACRO_INSTANTIATION` at the function's location (function-like wrappers such as `SYSCALL_DEFINE3` excluded)."""
    try:
        if getattr(cursor, "_kind_id", None) != 502:  # MACRO_INSTANTIATION
            return False
        loc = fn_cur.location
        if (loc.line, loc.column) != (int(token.line.line_pos[0]), int(token.line.char_pos[0])):
            return False
        macro = _get_cursor_referenced(cursor)
        return not _CLANG_CURSOR_IS_NULL(macro) and not _CLANG_MACRO_IS_FUNCTION_LIKE(macro)
    except Exception:  # noqa: BLE001
        return False


_DECL_EXPR_REF_KINDS = frozenset({101, 102, 103, 502})  # DECL_REF_EXPR, MEMBER_REF_EXPR, CALL_EXPR, MACRO_INSTANTIATION
_DECL_KIND_IDS = frozenset({6, 8, 9, 20})  # FIELD_DECL, FUNCTION_DECL, VAR_DECL, TYPEDEF_DECL
_DECLARATOR_KIND_IDS = frozenset({6, 7, 8, 9, 10, 20})  # ... ENUM_CONSTANT_DECL, PARM_DECL
_SYSCALL_PREFIXES = ("SYSCALL_DEFINE", "COMPAT_SYSCALL_DEFINE")
_SKIP_REF_KINDS = frozenset({
    cc.CursorKind.MACRO_INSTANTIATION,
    cc.CursorKind.INVALID_FILE,
    cc.CursorKind.PREPROCESSING_DIRECTIVE,
    cc.CursorKind.MACRO_DEFINITION,
    cc.CursorKind.INCLUSION_DIRECTIVE,
})
_DIRECTIVE_KINDS = frozenset({
    cc.CursorKind.PREPROCESSING_DIRECTIVE,
    cc.CursorKind.MACRO_DEFINITION,
    cc.CursorKind.INCLUSION_DIRECTIVE,
})
_tu_foreign_type_cache: dict[tuple[str, str], tuple[str | None, str | None]] = {}
_tu_typedef_cache = _tu_foreign_type_cache


def clear_tu_caches() -> None:
    """Clear per-translation-unit caches to prevent cross-file state leakage."""
    _tu_foreign_type_cache.clear()

_PARAM_KERNEL_ATTRIBUTES = frozenset({
    "__aligned",
    "aligned",
    "__section",
    "__alias",
    "__printf",
    "__scanf",
    "__alloc_size",
    "__assume_aligned",
    "__cleanup",
    "__free",
})
_KNOWN_KERNEL_ATTRIBUTES = frozenset({
    "__func__",
    "__FUNCTION__",
    "__PRETTY_FUNCTION__",
    "__bitwise",
    "__bitwise__",
    "__force",
    "__user",
    "__kernel",
    "__safe",
    "__rcu",
    "__percpu",
    "__nocast",
    "__iomem",
    "__section",
    "__aligned",
    "aligned",
    "__alias",
    "__printf",
    "__scanf",
    "__alloc_size",
    "__assume_aligned",
    "__cleanup",
    "__free",
    "__attribute_const__",
    "__attribute_pure__",
    "__visible",
    "__must_check",
    "__deprecated",
    "__init",
    "__initdata",
    "__initconst",
    "__exit",
    "__exitdata",
    "__meminit",
    "__meminitdata",
    "__sched",
    "__maybe_unused",
    "__always_unused",
    "__cacheline_aligned",
    "__cacheline_aligned_in_smp",
    "____cacheline_aligned",
    "____cacheline_aligned_in_smp",
    "__read_mostly",
    "__used",
    "noinline",
    "__always_inline",
    "notrace",
    "__kprobes",
    "__ref",
    "__weak",
    "__pure",
    "__const",
    "__cold",
    "__hot",
    "asmlinkage",
    "FASTCALL",
    "fastcall",
    "ACPI_SYSTEM_XFACE",
    "__devinit",
    "__devinitdata",
    "__devinitconst",
    "__devexit",
    "__devexitdata",
    "__devexitconst",
    "__cpuinit",
    "__cpuinitdata",
    "__net_init",
    "__net_initdata",
    "__net_exit",
    "__net_exitdata",
    "__paginginit",
    "__init_refok",
    "__initdata_refok",
    "dotraplinkage",
    "__irq_entry",
})


def filter_enclosing_cursors(cursors: list[cc.Cursor]) -> list[cc.Cursor]:
    """Filter out cursors whose source extents are strictly contained within another cursor."""
    if len(cursors) <= 1:
        return cursors
    items = []
    for idx, c in enumerate(cursors):
        ext = get_cursor_line(c)
        items.append((ext.line_pos[0], ext.char_pos[0], ext.line_pos[1], ext.char_pos[1], idx, c))

    # Sort primarily by start pos ascending, then by end pos descending
    items.sort(key=lambda x: (x[0], x[1], -x[2], -x[3]))

    filtered = []
    active_enclosing = []
    for s_l, s_c, e_l, e_c, idx, c in items:
        # Prune candidates that end before current start
        active_enclosing = [
            (ae_l, ae_c, as_l, as_c) for ae_l, ae_c, as_l, as_c in active_enclosing
            if ae_l > s_l or (ae_l == s_l and ae_c > s_c)
        ]
        is_enclosed = False
        for ae_l, ae_c, as_l, as_c in active_enclosing:
            if (as_l < s_l or (as_l == s_l and as_c < s_c)) and (ae_l > e_l or (ae_l == e_l and ae_c > e_c)):
                is_enclosed = True
                break
        if not is_enclosed:
            filtered.append((idx, c))
            active_enclosing.append((e_l, e_c, s_l, s_c))

    filtered.sort(key=lambda x: x[0])
    return [c for _, c in filtered]


def get_top_level_cursors(parsed_tu: cc.TranslationUnit | None, fullfilename: str) -> list[cc.Cursor]:
    """Filter translation unit top-level declarations belonging to target source file."""
    if parsed_tu is None or not fullfilename:
        return []
    target_file = cc.File.from_name(parsed_tu, fullfilename)
    target_ptr = ctypes.cast(target_file._as_parameter_, ctypes.c_void_p).value if target_file else None

    from parser.c_ast.ctypes_bindings import _CLANG_GET_CURSOR_LOC, _CLANG_GET_FILE_LOC
    f_ptr = ctypes.c_void_p()
    u_val = ctypes.c_uint()
    get_loc = _CLANG_GET_CURSOR_LOC
    get_file_loc = _CLANG_GET_FILE_LOC

    top_cursors: list[cc.Cursor] = []
    top_append = top_cursors.append

    if target_ptr is not None:
        for c in parsed_tu.cursor.get_children():
            if c.kind in _VALID_TOP_KINDS:
                loc = get_loc(c)
                get_file_loc(loc, ctypes.byref(f_ptr), ctypes.byref(u_val), ctypes.byref(u_val), ctypes.byref(u_val))
                if f_ptr.value == target_ptr:
                    top_append(c)
    else:
        resolved_full = Path(fullfilename).resolve()
        resolved_cache: dict[str, bool] = {fullfilename: True}
        for c in parsed_tu.cursor.get_children():
            if c.kind in _VALID_TOP_KINDS:
                loc = c.location
                ext_st = getattr(c.extent, "start", None)
                f = getattr(loc, "file", None) or getattr(ext_st, "file", None)
                if f:
                    fname = f.name
                    if fname == fullfilename:
                        top_append(c)
                    else:
                        is_match = resolved_cache.get(fname)
                        if is_match is None:
                            try:
                                is_match = (Path(fname).resolve() == resolved_full)
                            except Exception:
                                is_match = False
                            resolved_cache[fname] = is_match
                        if is_match:
                            top_append(c)
    return filter_enclosing_cursors(top_cursors)



def get_decl_type(ast_type: int) -> int:
    """Map base AST type to declaration type (e.g. C_struct -> C_structdecl)."""
    match ast_type:
        case ASTT.C_struct:
            return ASTT.C_structdecl
        case ASTT.C_union:
            return ASTT.C_uniondecl
        case ASTT.C_enum:
            return ASTT.C_enumdecl
        case ASTT.C_functionproto:
            return ASTT.C_functionprotodecl
        case ASTT.C_SCtypedef:
            return ASTT.C_SCtypedef
        case _:
            return ast_type + 1


_SYSCALL_MACRO_RE = re.compile(r"\b(COMPAT_)?SYSCALL_DEFINE(\d?)\s*\(")
_SYSCALL_MACRO_NAME_RE = re.compile(r"^(?:COMPAT_)?SYSCALL_DEFINE\d?$")
_SIG_TOKEN_RE = re.compile(r"[A-Za-z_]\w*|\S")
_SIG_IDENT_RE = re.compile(r"[A-Za-z_]\w*$")
_C_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)


def _split_paren_group(clean: str, pos: int) -> tuple[list[list[tuple[str, int]]], int] | None:
    """Top-level comma-separated `(word, offset)` lists of the parenthesized group opened just before `pos`."""
    depth = 1
    args: list[list[tuple[str, int]]] = [[]]
    for tm in _SIG_TOKEN_RE.finditer(clean, pos):
        tok = tm.group(0)
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
            if depth == 0:
                return args, tm.end()
        elif tok == "," and depth == 1:
            args.append([])
            continue
        args[-1].append((tok, tm.start()))
    return None


def split_syscall_macro(text: str) -> tuple[int, bool, tuple[str, int], list[tuple[list[tuple[str, int]], tuple[str, int]]]] | None:
    """Split a syscall definition macro invocation (pure).

    Handles `SYSCALL_DEFINE<n>(name, type, arg, ...)` / `COMPAT_SYSCALL_DEFINE<n>(...)` and the
    `SYSCALL_DEFINE(name)(type arg, ...)` form used for syscalls with 64-bit arguments. Returns
    `(macro_offset, is_compat, (name, offset), [(type_words, (param, offset)), ...])` with the character offsets of
    every word in `text` (`type_words` is a list of `(word, offset)`), or None when `text` holds no well-formed
    invocation (unbalanced parentheses, a parameter count that disagrees with `<n>`, or a parameter name that is not
    a single identifier).
    """
    clean = _C_COMMENT_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    m = _SYSCALL_MACRO_RE.search(clean)
    if not m:
        return None
    group = _split_paren_group(clean, m.end())
    if group is None or len(group[0][0]) != 1 or not _SIG_IDENT_RE.match(group[0][0][0][0]):
        return None
    args, end = group
    params = []
    if m.group(2):
        n_params = int(m.group(2))
        if len(args) != 1 + 2 * n_params:
            return None
        for i in range(n_params):
            type_words, name_words = args[1 + 2 * i], args[2 + 2 * i]
            if not type_words or len(name_words) != 1 or not _SIG_IDENT_RE.match(name_words[0][0]):
                return None
            params.append((type_words, name_words[0]))
        return m.start(), bool(m.group(1)), args[0][0], params
    # SYSCALL_DEFINE(name)(type arg, ...): a regular parameter list follows the name
    if len(args) != 1:
        return None
    lst = re.compile(r"\s*\(").match(clean, end)
    plist = _split_paren_group(clean, lst.end()) if lst else None
    if plist is None:
        return None
    decls = plist[0]
    if decls == [[]] or (len(decls) == 1 and [w for w, _ in decls[0]] == ["void"]):
        return m.start(), bool(m.group(1)), args[0][0], params
    for decl in decls:
        if len(decl) < 2 or not _SIG_IDENT_RE.match(decl[-1][0]):
            return None
        params.append((decl[:-1], decl[-1]))
    return m.start(), bool(m.group(1)), args[0][0], params


# Type words of a syscall parameter: (ASTT, closes the type segment), mirroring `C_Type.keyword_parse`
_SYSCALL_TYPE_KEYWORDS = {
    "void": (ASTT.C_void, False),
    "unsigned": (ASTT.C_unsigned, False),
    "signed": (ASTT.C_signed, False),
    "char": (ASTT.C_char, True),
    "short": (ASTT.C_short, True),
    "int": (ASTT.C_int, True),
    "long": (ASTT.C_long, True),
    "_Bool": (ASTT.C_bool, True),
    "bool": (ASTT.C_bool, True),
    "float": (ASTT.C_float, True),
    "double": (ASTT.C_double, True),
}
_SYSCALL_TAG_KEYWORDS = {"struct": ASTT.C_struct, "union": ASTT.C_union, "enum": ASTT.C_enum}

_CLEAN_TYPE_CACHE: dict[str, str] = {}


def _clean_type_name(t_name: str) -> str:
    cached = _CLEAN_TYPE_CACHE.get(t_name)
    if cached is not None:
        return cached
    if not t_name:
        _CLEAN_TYPE_CACHE[t_name] = ""
        return ""
    clean = t_name.strip()
    for prefix in ("const ", "volatile ", "restrict ", "struct ", "union ", "enum "):
        if clean.startswith(prefix):
            clean = clean[len(prefix):].strip()
    clean = clean.split()[0].rstrip("*[]() ")
    _CLEAN_TYPE_CACHE[t_name] = clean
    return clean


def _inspect_used_types_node(c: Any, tu: Any, used_types: set[str]) -> None:
    c._tu = tu
    k_id = getattr(c, "_kind_id", None)
    if k_id == 43:  # cc.CursorKind.TYPE_REF
        sp = getattr(c, "spelling", "")
        if sp:
            clean = _clean_type_name(sp)
            if clean:
                used_types.add(clean)
    elif k_id in (9, 10):  # cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL
        t = getattr(c, "type", None)
        if t is not None:
            sp = getattr(t, "spelling", "")
            clean = _clean_type_name(sp)
            if clean:
                used_types.add(clean)
            can = getattr(t, "get_canonical", None)
            if callable(can):
                can_t = can()
                can_sp = getattr(can_t, "spelling", "")
                can_clean = _clean_type_name(can_sp)
                if can_clean:
                    used_types.add(can_clean)
            pt = getattr(t, "get_pointee", None)
            if callable(pt):
                p = pt()
                p_sp = getattr(p, "spelling", "")
                p_clean = _clean_type_name(p_sp)
                if p_clean:
                    used_types.add(p_clean)
    elif k_id == 102:  # cc.CursorKind.MEMBER_REF_EXPR
        for child in c.get_children():
            ct = getattr(child, "type", None)
            if ct is not None:
                sp = getattr(ct, "spelling", "")
                clean = _clean_type_name(sp)
                if clean:
                    used_types.add(clean)
                can = getattr(ct, "get_canonical", None)
                if callable(can):
                    can_t = can()
                    can_sp = getattr(can_t, "spelling", "")
                    can_clean = _clean_type_name(can_sp)
                    if can_clean:
                        used_types.add(can_clean)
    elif k_id == 103:  # cc.CursorKind.CALL_EXPR
        ref = getattr(c, "referenced", None)
        if ref is not None:
            rt = getattr(ref, "result_type", None)
            if rt is not None:
                sp = getattr(rt, "spelling", "")
                clean = _clean_type_name(sp)
                if clean:
                    used_types.add(clean)


_MAX_USED_TYPES_NODES_PER_LINE = 2_000


def _visit_collect_used_types(cursor: Any, parent: Any, client_data: Any) -> int:
    tu, used_types, line_counts = client_data
    line_buf = cc.c_uint()
    _CLANG_GET_FILE_LOC(_CLANG_GET_CURSOR_LOC(cursor), None, ctypes.byref(line_buf), None, None)
    line = line_buf.value
    cnt = line_counts.get(line, 0) + 1
    line_counts[line] = cnt
    if cnt > _MAX_USED_TYPES_NODES_PER_LINE:
        return 1  # CXChildVisit_Continue
    _inspect_used_types_node(cursor, tu, used_types)
    return 2  # CXChildVisit_Recurse


_CB_COLLECT_USED_TYPES = cc.cursor_visit_callback(_visit_collect_used_types)


def collect_cursor_used_types(cursor: Any, used_types: set[str] | None = None) -> set[str]:
    """Recursively collect distinct type names used within a Clang cursor subtree."""
    if used_types is None:
        used_types = set()
    if cursor is None or getattr(cursor, "_def_cursor", None) is not None:
        return used_types
    try:
        tu = getattr(cursor, "_tu", None)
        line_counts: dict[int, int] = {}
        _inspect_used_types_node(cursor, tu, used_types)
        _CLANG_VISIT_CHILDREN(cursor, _CB_COLLECT_USED_TYPES, (tu, used_types, line_counts))
    except Exception:
        pass
    return used_types


def get_rel_file_for_cursor(CS: Any, cursor: Any) -> str | None:
    """Extract relative repository file path for a Clang cursor, ignoring host system headers."""
    if cursor is None:
        return None
    try:
        loc = getattr(cursor, "location", None)
        if loc is None or loc.file is None:
            return None
        file_path = loc.file.name
        if not file_path:
            return None
    except Exception:
        return None

    cache = getattr(CS, "_rel_file_cache", None) if CS is not None else None
    if cache is None and CS is not None:
        cache = CS._rel_file_cache = {}

    if cache is not None:
        cached = cache.get(file_path)
        if cached is not None or file_path in cache:
            return cached

    # The compilation environment knows the tree and the build directory (symlinks, wrappers, generated headers)
    env = getattr(CS, "compile_env", None) if CS is not None else None
    if env is not None and os.path.isabs(file_path):
        res = env.repo_path(file_path)
        if cache is not None:
            cache[file_path] = res
        return res

    # Exclude host system headers (server include directories)
    if file_path.startswith(("/usr/", "/etc/", "/opt/", "/var/", "/lib/", "/bin/", "/dev/")):
        # Exception: /dev/shm workspace used for repository checkouts
        if not file_path.startswith("/dev/shm/"):
            if cache is not None:
                cache[file_path] = None
            return None

    # Resolve via MasterFile temp dir (without a ChangeSet: the directory of the version being parsed)
    mf = (getattr(CS, "mf", None) if CS is not None else None) or getattr(G, "MF", None)
    gp = (getattr(CS, "gp", None) if CS is not None else None) or getattr(G, "GP", None)
    v_name = getattr(gp, "Version_Name", None) if gp is not None else getattr(G, "VERSION_NAME", "v3.0")
    mfdir = ""
    if mf is not None and hasattr(mf, "version_dict") and v_name in mf.version_dict and gp is not None:
        mfdir = mf.version_dict.get(v_name, "")
    if not mfdir:
        mfdir = getattr(G, "CURRENT_PARSING_DIR", None) or ""
    if not mfdir and mf is not None and hasattr(mf, "version_dict"):
        mfdir = mf.version_dict.get(v_name, "")
    if mfdir:
        if file_path.startswith(mfdir):
            rel = file_path[len(mfdir):].lstrip("/")
            res = None if rel.startswith(("usr/", "etc/", "opt/", "var/", "lib/")) else (rel if rel else None)
            if cache is not None:
                cache[file_path] = res
            return res

    cur_p = getattr(G, "CURRENT_PARSING_FILE", None) or (getattr(CS, "current_path", None) if CS is not None else None)
    if cur_p and (file_path == cur_p or file_path.endswith("/" + cur_p)):
        if cache is not None:
            cache[file_path] = cur_p
        return cur_p

    # If within a local git repository path containing /linux/
    if "/linux/" in file_path and not file_path.startswith(("/usr/", "/etc/", "/opt/", "/var/", "/lib/")):
        rel = file_path.split("/linux/", 1)[1]
        if rel and not rel.startswith(("usr/", "etc/", "opt/", "var/", "lib/")):
            if cache is not None:
                cache[file_path] = rel
            return rel

    # Reject any absolute path outside the repository workspace
    if os.path.isabs(file_path):
        if cache is not None:
            cache[file_path] = None
        return None

    # Reject relative paths that refer to system-like directories
    if file_path.startswith(("usr/", "etc/", "opt/", "var/", "lib/")):
        if cache is not None:
            cache[file_path] = None
        return None

    res = file_path.lstrip("/")
    if cache is not None:
        cache[file_path] = res
    return res


def resolve_cursor_foreign_info(tspelling: str, cursor: Any, cur_f: str) -> tuple[str | None, str | None]:
    """Resolve and cache foreign file and spelling for a type declarator cursor."""
    cache_key = (tspelling, cur_f)
    cached = _tu_foreign_type_cache.get(cache_key)
    if cached is not None:
        return cached

    foreign_file = None
    foreign_name = None
    try:
        decl = getattr(cursor, "type", None)
        while decl is not None and getattr(decl, "kind", None) in (
            cc.TypeKind.POINTER,
            cc.TypeKind.CONSTANTARRAY,
            cc.TypeKind.INCOMPLETEARRAY,
        ):
            decl = decl.get_pointee()
        decl = decl.get_declaration() if decl is not None and hasattr(decl, "get_declaration") else None
        decl_loc = getattr(decl, "location", None) if decl is not None else None
        if decl is None or decl_loc is None or getattr(decl_loc, "file", None) is None:
            decl = getattr(cursor, "referenced", None) or cursor.get_definition()
            decl_loc = getattr(decl, "location", None) if decl is not None else None

        if decl is not None and decl_loc is not None and getattr(decl_loc, "file", None) is not None:
            rf = get_rel_file_for_cursor(None, decl)
            if rf and rf != cur_f:
                foreign_file = rf
                foreign_name = safe_cursor_spelling(decl) or tspelling
        _tu_foreign_type_cache[cache_key] = (foreign_file, foreign_name)
    except Exception:
        _tu_foreign_type_cache[cache_key] = (None, None)

    return _tu_foreign_type_cache[cache_key]


def resolve_cursor_type_ast(CS: Any, cursor: Any) -> tuple[int, Any]:
    """Resolve a Clang cursor's referenced symbol/type to an AST type ID and relational reference."""
    if cursor is None:
        return (ASTT.Undefined, 0)

    try:
        ref = _get_cursor_referenced(cursor)
        if not _CLANG_CURSOR_IS_NULL(ref):
            ref._tu = getattr(cursor, "_tu", None)
            ref_cursor = ref
        else:
            defn = cursor.get_definition()
            ref_cursor = defn if defn is not None else cursor
    except Exception:
        ref_cursor = cursor

    cur_file = getattr(CS, "current_path", "") or getattr(G, "CURRENT_PARSING_FILE", "")

    k_id = getattr(ref_cursor, "_kind_id", None)
    if k_id in (501, 502):  # cc.CursorKind.MACRO_DEFINITION, cc.CursorKind.MACRO_INSTANTIATION
        spelling = safe_cursor_spelling(ref_cursor) or getattr(cursor, "spelling", "")
        if spelling:
            safe_name = str(spelling)[:255]
            macro_cache = getattr(CS, "_macro_ast_cache", None)
            if macro_cache is None:
                macro_cache = {}
                CS._macro_ast_cache = macro_cache
            if safe_name in macro_cache:
                return macro_cache[safe_name]

            rel_file = get_rel_file_for_cursor(CS, ref_cursor)
            if rel_file and rel_file != cur_file:
                res = (ASTT.CPPro_define, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.CPPro_define)))
                macro_cache[safe_name] = res
                return res
            if hasattr(CS, "symbol_dict"):
                if (safe_name, ASTT.CPPro_define) in CS.symbol_dict:
                    res = (ASTT.CPPro_define, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.CPPro_define)]))
                    macro_cache[safe_name] = res
                    return res
                if (safe_name, ASTT.CPPro_define_macro) in CS.symbol_dict:
                    res = (ASTT.CPPro_define_macro, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.CPPro_define_macro)]))
                    macro_cache[safe_name] = res
                    return res
            if rel_file:
                res = (ASTT.CPPro_define, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.CPPro_define)))
                macro_cache[safe_name] = res
                return res

            return (ASTT.Undefined, 0)

    if k_id in (8, 21):  # cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD
        spelling = safe_cursor_spelling(ref_cursor)
        if spelling:
            safe_name = str(spelling)[:255]
            rel_file = get_rel_file_for_cursor(CS, ref_cursor)
            if rel_file and rel_file != cur_file:
                return (ASTT.C_functionproto, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.C_functionproto)))
            if hasattr(CS, "symbol_dict"):
                if (safe_name, ASTT.C_functionproto) in CS.symbol_dict:
                    return (ASTT.C_functionproto, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_functionproto)]))
                if (safe_name, ASTT.C_functionprotodecl) in CS.symbol_dict:
                    return (ASTT.C_functionproto, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_functionprotodecl)]))
            op_idx = len(CS.cs)
            with CS(REF_NO_REF):
                CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, ASTT.C_functionprotnotbind))
            return (ASTT.C_functionproto, CS.ref(m_ast.ast_id, REF_POS, op_idx))

    if k_id == 6:  # cc.CursorKind.FIELD_DECL
        # Members are a name space of their own: the field's declaration (registered as `(name, C_MemberRefExpr)`),
        # else an unbound member `m_ast.view(name, C_MemberRefExpr)` - never a tag, variable or macro of that name
        spelling = safe_cursor_spelling(ref_cursor)
        if spelling:
            safe_name = str(spelling)[:255]
            rel_file = get_rel_file_for_cursor(CS, ref_cursor)
            if rel_file and rel_file != cur_file:
                return (ASTT.C_struct, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.C_MemberRefExpr)))
            if hasattr(CS, "symbol_dict") and (safe_name, ASTT.C_MemberRefExpr) in CS.symbol_dict:
                return (ASTT.C_struct, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_MemberRefExpr)]))
            op_idx = len(CS.cs)
            with CS(REF_NO_REF):
                CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, ASTT.C_MemberRefExpr))
            return (ASTT.C_struct, CS.ref(m_ast.ast_id, REF_POS, op_idx))

    if k_id == 7:  # cc.CursorKind.ENUM_CONSTANT_DECL
        spelling = safe_cursor_spelling(ref_cursor)
        if spelling:
            safe_name = str(spelling)[:255]
            rel_file = get_rel_file_for_cursor(CS, ref_cursor)
            if rel_file and rel_file != cur_file:
                return (ASTT.C_enumequal, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.C_enumequal)))
            if hasattr(CS, "symbol_dict"):
                if (safe_name, ASTT.C_enumequal) in CS.symbol_dict:
                    return (ASTT.C_enumequal, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_enumequal)]))
            op_idx = len(CS.cs)
            with CS(REF_NO_REF):
                CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, ASTT.C_enumequal))
            return (ASTT.C_enumequal, CS.ref(m_ast.ast_id, REF_POS, op_idx))

    if k_id in (9, 10):  # cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL
        type_obj = getattr(ref_cursor, "type", None)
        t_spelling = safe_cursor_spelling(ref_cursor)
        ref_ast_id = 0
        if t_spelling:
            safe_var_name = str(t_spelling)[:255]
            rel_file = get_rel_file_for_cursor(CS, ref_cursor)
            if rel_file and rel_file != cur_file:
                ref_ast_id = CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_var_name, int(ASTT.C_DeclRefExpr))
            elif hasattr(CS, "symbol_dict"):
                if (safe_var_name, ASTT.C_DeclRefExpr) in CS.symbol_dict:
                    ref_ast_id = CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_var_name, ASTT.C_DeclRefExpr)])
                elif rel_file and rel_file == cur_file:
                    # A variable of this file the parser registered no declaration for (a C99 `for (T x = ...)`
                    # local, a parameter of a macro-spelled function, a name a macro generates): an unbound
                    # ordinary identifier of its name
                    op_idx = len(CS.cs)
                    with CS(REF_NO_REF):
                        CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_var_name, ASTT.C_DeclRefExpr))
                    ref_ast_id = CS.ref(m_ast.ast_id, REF_POS, op_idx)

        if type_obj is not None:
            t_kind = getattr(type_obj, "kind", None)
            if t_kind in (getattr(cc.TypeKind, "ELABORATED", None), getattr(cc.TypeKind, "ATTRIBUTED", None)):
                try:
                    type_obj = type_obj.get_named_type() if hasattr(type_obj, "get_named_type") else type_obj.get_canonical()
                    t_kind = getattr(type_obj, "kind", t_kind)
                except Exception:
                    pass

            if t_kind in (cc.TypeKind.INT, getattr(cc.TypeKind, "UINT", cc.TypeKind.INT)):
                return (ASTT.C_int, ref_ast_id)
            elif t_kind in (
                cc.TypeKind.CHAR_S,
                cc.TypeKind.CHAR_U,
                getattr(cc.TypeKind, "SCHAR", cc.TypeKind.CHAR_S),
                getattr(cc.TypeKind, "UCHAR", cc.TypeKind.CHAR_U),
            ):
                return (ASTT.C_char, ref_ast_id)
            elif t_kind in (cc.TypeKind.LONG, getattr(cc.TypeKind, "ULONG", cc.TypeKind.LONG)):
                return (ASTT.C_long, ref_ast_id)
            elif t_kind in (cc.TypeKind.LONGLONG, getattr(cc.TypeKind, "ULONGLONG", cc.TypeKind.LONGLONG)):
                return (ASTT.C_longlong, ref_ast_id)
            elif t_kind in (getattr(cc.TypeKind, "INT128", None), getattr(cc.TypeKind, "UINT128", None)):
                return (ASTT.C_int128, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "WCHAR", None):
                return (ASTT.C_wchar, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "CHAR16", None):
                return (ASTT.C_char16, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "CHAR32", None):
                return (ASTT.C_char32, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "COMPLEX", None):
                return (ASTT.C_complex, ref_ast_id)
            elif t_kind in (cc.TypeKind.SHORT, getattr(cc.TypeKind, "USHORT", cc.TypeKind.SHORT)):
                return (ASTT.C_short, ref_ast_id)
            elif t_kind == cc.TypeKind.FLOAT:
                return (ASTT.C_float, ref_ast_id)
            elif t_kind == cc.TypeKind.DOUBLE:
                return (ASTT.C_double, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "LONGDOUBLE", None):
                return (ASTT.C_longdouble, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "FLOAT128", None):
                return (ASTT.C_float128, ref_ast_id)
            elif t_kind in (getattr(cc.TypeKind, "HALF", None), getattr(cc.TypeKind, "FLOAT16", None)):
                return (ASTT.C_float16, ref_ast_id)
            elif t_kind == cc.TypeKind.BOOL:
                return (ASTT.C_bool, ref_ast_id)
            elif t_kind == cc.TypeKind.VOID:
                return (ASTT.C_void, ref_ast_id)
            elif t_kind in (
                cc.TypeKind.POINTER,
                getattr(cc.TypeKind, "BLOCKPOINTER", None),
                getattr(cc.TypeKind, "LVALUEREFERENCE", None),
                getattr(cc.TypeKind, "RVALUEREFERENCE", None),
                getattr(cc.TypeKind, "MEMBERPOINTER", None),
            ):
                return (ASTT.C_pointer, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "CONSTANTARRAY", None):
                return (ASTT.C_array, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "INCOMPLETEARRAY", None):
                return (ASTT.C_arrayempty, ref_ast_id)
            elif t_kind in (getattr(cc.TypeKind, "VARIABLEARRAY", None), getattr(cc.TypeKind, "DEPENDENTSIZEDARRAY", None)):
                return (ASTT.C_vla, ref_ast_id)
            elif t_kind in (getattr(cc.TypeKind, "VECTOR", None), getattr(cc.TypeKind, "EXTVECTOR", None)):
                return (ASTT.C_Vector, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "ATOMIC", None):
                return (ASTT.C_Q_Atomic, ref_ast_id)
            elif t_kind in (getattr(cc.TypeKind, "FUNCTIONPROTO", None), getattr(cc.TypeKind, "FUNCTIONNOPROTO", None)):
                return (ASTT.C_functionproto, ref_ast_id)
            elif t_kind == getattr(cc.TypeKind, "TYPEDEF", None):
                return (ASTT.C_SCtypedef, ref_ast_id)
            elif t_kind == cc.TypeKind.RECORD:
                try:
                    d_cur = type_obj.get_declaration()
                    if d_cur and getattr(d_cur, "kind", None) == cc.CursorKind.UNION_DECL:
                        return (ASTT.C_union, ref_ast_id)
                except Exception:
                    pass
                return (ASTT.C_struct, ref_ast_id)
            elif t_kind == cc.TypeKind.ENUM:
                return (ASTT.C_enum, ref_ast_id)
        return (ASTT.C_DeclRefExpr, ref_ast_id)

    type_obj = getattr(ref_cursor, "type", None)
    if type_obj is not None:
        t_kind = getattr(type_obj, "kind", None)
        if t_kind in (getattr(cc.TypeKind, "ELABORATED", None), getattr(cc.TypeKind, "ATTRIBUTED", None)):
            try:
                type_obj = type_obj.get_named_type() if hasattr(type_obj, "get_named_type") else type_obj.get_canonical()
                t_kind = getattr(type_obj, "kind", t_kind)
            except Exception:
                pass
        t_spelling = safe_cursor_spelling(ref_cursor)
        if t_kind == cc.TypeKind.RECORD:
            try:
                decl_cursor = type_obj.get_declaration()
                tag_name = safe_cursor_spelling(decl_cursor) or t_spelling
            except Exception:
                decl_cursor = None
                tag_name = t_spelling
            is_union = bool(decl_cursor and getattr(decl_cursor, "kind", None) == cc.CursorKind.UNION_DECL)
            rec_astt = ASTT.C_union if is_union else ASTT.C_struct
            rec_decl_astt = ASTT.C_uniondecl if is_union else ASTT.C_structdecl
            rec_notbind_astt = ASTT.C_unionnotbind if is_union else ASTT.C_structnotbind
            if tag_name:
                safe_name = str(tag_name)[:255]
                rel_file = get_rel_file_for_cursor(CS, decl_cursor)
                if rel_file and rel_file != cur_file:
                    return (rec_astt, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(rec_decl_astt)))
                if hasattr(CS, "symbol_dict"):
                    if (safe_name, rec_decl_astt) in CS.symbol_dict:
                        return (rec_astt, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, rec_decl_astt)]))
                    if (safe_name, rec_astt) in CS.symbol_dict:
                        return (rec_astt, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, rec_astt)]))
                op_idx = len(CS.cs)
                with CS(REF_NO_REF):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, rec_notbind_astt))
                return (rec_astt, CS.ref(m_ast.ast_id, REF_POS, op_idx))
        elif t_kind == cc.TypeKind.ENUM:
            try:
                decl_cursor = type_obj.get_declaration()
                tag_name = safe_cursor_spelling(decl_cursor) or t_spelling
            except Exception:
                decl_cursor = None
                tag_name = t_spelling
            if tag_name:
                safe_name = str(tag_name)[:255]
                rel_file = get_rel_file_for_cursor(CS, decl_cursor)
                if rel_file and rel_file != cur_file:
                    return (ASTT.C_enum, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.C_enumdecl)))
                if hasattr(CS, "symbol_dict"):
                    if (safe_name, ASTT.C_enumdecl) in CS.symbol_dict:
                        return (ASTT.C_enum, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_enumdecl)]))
                    if (safe_name, ASTT.C_enum) in CS.symbol_dict:
                        return (ASTT.C_enum, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_enum)]))
                op_idx = len(CS.cs)
                with CS(REF_NO_REF):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, ASTT.C_enumnotbind))
                return (ASTT.C_enum, CS.ref(m_ast.ast_id, REF_POS, op_idx))
        elif t_kind == getattr(cc.TypeKind, "TYPEDEF", None):
            try:
                decl_cursor = type_obj.get_declaration()
                tag_name = safe_cursor_spelling(decl_cursor) or t_spelling
            except Exception:
                decl_cursor = None
                tag_name = t_spelling
            if tag_name:
                safe_name = str(tag_name)[:255]
                rel_file = get_rel_file_for_cursor(CS, decl_cursor)
                if rel_file and rel_file != cur_file:
                    return (ASTT.C_SCtypedef, CS.ref(m_ast.ast_id, REF_FILE, rel_file, safe_name, int(ASTT.C_SCtypedef)))
                if hasattr(CS, "symbol_dict"):
                    if (safe_name, ASTT.C_SCtypedef) in CS.symbol_dict:
                        return (ASTT.C_SCtypedef, CS.ref(m_ast.ast_id, REF_POS, CS.symbol_dict[(safe_name, ASTT.C_SCtypedef)]))
                op_idx = len(CS.cs)
                with CS(REF_NO_REF):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_name, ASTT.C_SCtypedef))
                return (ASTT.C_SCtypedef, CS.ref(m_ast.ast_id, REF_POS, op_idx))

    return (ASTT.Undefined, 0)


def _tu_cursor_at(CS: Any, extent: Any) -> Any:
    """The libclang cursor at the start of `extent` in the file being parsed (None outside a live C parse)."""
    am = getattr(CS, "parsers", {}).get("C_AM") if CS is not None else None
    tl = getattr(am, "TL", None)
    tu = getattr(tl, "parsed_tu", None)
    if tu is None or extent is None:
        return None
    try:
        line, col = extent.line_pos[0], extent.char_pos[0]
        loc = tu.get_location(am.fullfilename, (int(line), int(col)))
        cursor = cc.Cursor.from_location(tu, loc)
    except Exception:  # noqa: BLE001
        return None
    if cursor is None or cursor.kind == cc.CursorKind.NO_DECL_FOUND:
        return None
    cursor._tu = tu
    return cursor


def _own_file_name_pos(CS: Any) -> int | None:
    """Root position of the parsed file's own m_file_name operation (the file prelude stages it, first in the
    pipeline's `default_processing()`), None when the ChangeSet has none."""
    pos = getattr(CS, "_own_fnid_pos", -1)
    if pos != -1:
        return pos
    found = None
    for idx, op in enumerate(getattr(CS, "cs", ()) or ()):
        target = op[0] if isinstance(op, tuple) and op else None
        table_id = target if type(target) is int else (target[0][0][0] if isinstance(target, tuple) and target and
                                                       isinstance(target[0], tuple) and target[0] and
                                                       isinstance(target[0][0], tuple) else None)
        if table_id == m_file_name.table_id:
            found = idx
            break
    CS._own_fnid_pos = found
    return found


def get_target_fnid_for_cursor(CS: Any, cursor: Any) -> Any:
    """Resolve the target repository file name ID (fnid) for a referenced cursor."""
    if cursor is None:
        return 0
    try:
        ref = getattr(cursor, "referenced", None) or cursor.get_definition() or cursor
    except Exception:
        ref = cursor
    rel_path = get_rel_file_for_cursor(CS, ref)
    if not rel_path:
        return 0
    cur_path = getattr(CS, "current_path", "")
    if rel_path == cur_path:
        pos = _own_file_name_pos(CS)
        return CS.ref(m_file_name.fnid, REF_POS, pos) if pos is not None else 0

    if not hasattr(CS, "_target_fnid_cache"):
        CS._target_fnid_cache = {}
    if rel_path in CS._target_fnid_cache:
        return CS._target_fnid_cache[rel_path]

    if G.TE:
        row = G.TE.get(m_file_name.table_id, (None, rel_path[:255]))
        if row is not None:
            CS._target_fnid_cache[rel_path] = row[0]
            return row[0]

    target_idx = len(CS.cs)
    with CS(REF_NO_REF):
        CS.store(m_file_name.get_set(None, rel_path[:255]))
    ref_val = CS.ref(m_file_name.fnid, REF_POS, target_idx)
    CS._target_fnid_cache[rel_path] = ref_val
    return ref_val


def resolve_linkage(node: Any, default_linkage: int = SymbolLinkage.ExternalDef) -> int:
    """Determine the SymbolLinkage (ExternalDef, InternalStaticDef, PrototypeDecl, InlineHeaderDef, WeakOrAliasDef, MacroOrKernelDef)."""
    if default_linkage == SymbolLinkage.MacroOrKernelDef:
        return int(SymbolLinkage.MacroOrKernelDef)
    attrs = getattr(node, "attributes", ())
    attr_names = {a[0] for a in attrs} if attrs else set()
    if "weak" in attr_names or "__weak" in attr_names or "alias" in attr_names or "__alias" in attr_names:
        return int(SymbolLinkage.WeakOrAliasDef)

    cur_path = getattr(G, "CURRENT_PARSING_FILE", "")
    is_header = cur_path.endswith((".h", ".hpp", ".hxx", ".inc"))

    has_inline = False
    has_static = False
    if hasattr(node, "storage_class") and node.storage_class:
        if node.storage_class.type == ASTT.C_SCstatic:
            has_static = True
    if hasattr(node, "typedata"):
        for ts in node.typedata:
            for tok in getattr(ts, "content", ()):
                if getattr(tok, "type", 0) == ASTT.C_SCstatic:
                    has_static = True
                elif getattr(tok, "type", 0) == ASTT.C_FSinline:
                    has_inline = True
    if hasattr(node, "content") and getattr(node.content, "content", None):
        for tok in node.content.content:
            if getattr(tok, "type", 0) == ASTT.C_SCstatic:
                has_static = True
            elif getattr(tok, "type", 0) == ASTT.C_FSinline:
                has_inline = True

    if is_header and (has_inline or (has_static and has_inline)):
        return int(SymbolLinkage.InlineHeaderDef)
    if has_static:
        return int(SymbolLinkage.InternalStaticDef)

    is_def = getattr(node, "is_definition", True)
    if hasattr(node, "cursor") and node.cursor is not None:
        try:
            if hasattr(node.cursor, "is_definition"):
                is_def = node.cursor.is_definition()
        except Exception:
            pass
    if not is_def:
        return int(SymbolLinkage.PrototypeDecl)

    return int(SymbolLinkage.ExternalDef)


def _collect_expr_ref(node: Any, token: Any, cursor: Any) -> None:
    """Queue the reference an identifier token of an expression makes on `node` (`call_exprs`, `member_refs`,
    `decl_refs`, `macro_refs`, `type_refs`; staged by `_extract_expr_refs()`): a call, a member, a variable /
    parameter / enumerator / function named without a call, a macro expansion, or a type."""
    k = getattr(cursor, "kind", None)
    if k == cc.CursorKind.CALL_EXPR:
        node.call_exprs.append(Ast_CallExpr(token.line, token.spelling_str, cursor=cursor))
        node.call_exprs[-1].callee_cursor = cursor
    elif k == cc.CursorKind.MEMBER_REF_EXPR:
        node.member_refs.append(Ast_MemberRefExpr(token.line, token.spelling_str, cursor=cursor))
        node.member_refs[-1].member_cursor = cursor
    elif k == cc.CursorKind.MACRO_INSTANTIATION:
        if token.spelling_str == getattr(cursor, "spelling", ""):
            node.macro_refs.append(Ast_MacroRefExpr(token.line, token.spelling_str, cursor=cursor))
    elif k == cc.CursorKind.TYPE_REF:
        # A type named in an expression: sizeof(struct T), (T *)x, offsetof(struct T, f), (struct T){...}
        if _type_ref_target(cursor):
            node.type_refs.append(Ast_TypeRefExpr(token.line, token.spelling_str, cursor=cursor))
    elif k is not None and k not in _SKIP_REF_KINDS:
        if getattr(cursor, "_kind_id", None) in _DECLARATOR_KIND_IDS:
            # A declaration's cursor: the name it introduces (`for (int i = 0; ...)`), or a name libclang could not
            # resolve inside it (`a[UNDEFINED]`, error recovery): no reference to that declaration (an
            # unresolved name is `lexical_refs.py`'s)
            return
        ref = getattr(cursor, "referenced", None)
        ref_k = getattr(ref, "kind", None) if ref is not None else None
        if ref_k in (cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD) and getattr(token, "called", True):
            node.call_exprs.append(Ast_CallExpr(token.line, token.spelling_str, cursor=cursor))
            node.call_exprs[-1].callee_cursor = cursor
        elif ref_k in (cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD):
            # Named, not called (`.read = foo`, `&foo`, a callback argument): a reference (SymbolRole.DeclRef)
            node.decl_refs.append(Ast_DeclRefExpr(token.line, token.spelling_str, cursor=cursor))
            node.decl_refs[-1].decl_cursor = cursor
        elif ref_k == cc.CursorKind.FIELD_DECL:
            node.member_refs.append(Ast_MemberRefExpr(token.line, token.spelling_str, cursor=cursor))
            node.member_refs[-1].member_cursor = cursor
        elif ref_k in (cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL, cc.CursorKind.ENUM_CONSTANT_DECL) or k == cc.CursorKind.DECL_REF_EXPR:
            node.decl_refs.append(Ast_DeclRefExpr(token.line, token.spelling_str, cursor=cursor))
            node.decl_refs[-1].decl_cursor = cursor


def _init_expr_refs(node: Any) -> None:
    """Give `node` the reference queues `_collect_expr_ref()` fills."""
    node.call_exprs = []
    node.member_refs = []
    node.decl_refs = []
    node.macro_refs = []
    node.type_refs = []


def _extract_expr_refs(node: Any, CS: Any) -> None:
    """Stage the references `_collect_expr_ref()` queued on `node`."""
    for group in (node.call_exprs, node.member_refs, node.decl_refs, node.macro_refs, node.type_refs):
        for ref in group:
            with CS(REF_NO_REF):
                ref.extract(CS)


class Ast_Statement(Ast):
    """Base class for C statement AST nodes."""
    type_id: int = ASTT.C_CompoundStmt

    def __init__(self, extent: Line, name: str = "", end_mode: int = End_Mode.Auto, cursor: Any = None) -> None:
        super().__init__(extent, end_mode)
        self.type_id: int = getattr(self.__class__, "type_id", ASTT.C_CompoundStmt)
        self.name = name
        self.cursor = cursor
        self.ast_ref: Any = None
        self.operands: list[str] = []
        self.zones: list[Any] = []
        self.call_exprs: list[Any] = []
        self.member_refs: list[Any] = []
        self.decl_refs: list[Any] = []
        self.macro_refs: list[Any] = []
        self.type_refs: list[Any] = []
        self._compound_kids: list[Any] = []

        if cursor is not None:
            try:
                self._compound_kids = [k for k in cursor.get_children() if k.kind == cc.CursorKind.COMPOUND_STMT]
            except Exception:
                pass

    def within_range(self, token: Any, ast_kind: int) -> bool:
        if not self.need_processing:
            return False
        tline = token.line
        tspelling = token.spelling_str
        if ast_kind == AST_KIND.punctuation:
            if tspelling == "(":
                self.paren_depth += 1
            elif tspelling == ")":
                self.paren_depth = max(0, self.paren_depth - 1)
            elif tspelling == "{":
                self.brace_depth += 1
            elif tspelling == "}":
                self.brace_depth = max(0, self.brace_depth - 1)
                if self.brace_depth <= 0 and (not self.zones or self.zones[-1].completed):
                    self.extent.grow(tline)
                    self.need_processing = False
                    return True

        if self.end_mode == End_Mode.Extent:
            if not self.extent.is_inside(tline):
                self.need_processing = False
                return False
            self.extent.grow(tline)
            return True
        elif self.end_mode in (End_Mode.Auto, End_Mode.Semicolon):
            if ast_kind == AST_KIND.punctuation and tspelling == ";":
                if self.paren_depth <= 0 and self.brace_depth <= 0:
                    self.extent.grow(tline)
                    self.need_processing = False
                    return True
        self.extent.grow(tline)
        return True

    def exec_comment(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.comment):
                return

    def exec_punctuation(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.punctuation):
                return
        tspelling = token.spelling_str
        if tspelling == "{" and (not self.zones or self.zones[-1].completed):
            kids = self._compound_kids if self._compound_kids else (cursor,)
            self.zones.append(Zone(Zone_Type.Compound_Stmt, kids))
            return
        self.operands.append(tspelling)

    def exec_keyword(self, token: Any, cursor: Any) -> None:
        if not self.name:
            self.name = token.spelling_str
            self.operands.append(token.spelling_str)
            return
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.keyword):
                return
        self.operands.append(token.spelling_str)

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.identifier):
                return
        _collect_expr_ref(self, token, cursor)
        self.operands.append(token.spelling_str)

    def exec_literal(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.literal):
                return
        self.operands.append(token.spelling_str)

    def exec_filter(self, token: Any, cursor: Any, kind: int) -> None:
        match kind:
            case AST_KIND.comment:
                self.exec_comment(token, cursor)
            case AST_KIND.punctuation:
                self.exec_punctuation(token, cursor)
            case AST_KIND.keyword:
                self.exec_keyword(token, cursor)
            case AST_KIND.identifier:
                self.exec_identifier(token, cursor)
            case AST_KIND.literal:
                self.exec_literal(token, cursor)

    def _extract_nested(self, CS: Any, create_tags: bool = False) -> None:
        if self.zones:
            with CS(REF_MULTI):
                for zone in self.zones:
                    zone.extract(CS, create_tags=create_tags)
        for call_expr in self.call_exprs:
            with CS(REF_NO_REF):
                call_expr.extract(CS, create_tag=create_tags)
        for member_ref in self.member_refs:
            with CS(REF_NO_REF):
                member_ref.extract(CS, create_tag=create_tags)
        for decl_ref in self.decl_refs:
            with CS(REF_NO_REF):
                decl_ref.extract(CS, create_tag=create_tags)
        for macro_ref in self.macro_refs:
            with CS(REF_NO_REF):
                macro_ref.extract(CS, create_tag=create_tags)
        for type_ref in self.type_refs:
            with CS(REF_NO_REF):
                type_ref.extract(CS)

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        stmt_name = str(self.name)[:255] if self.name else ""
        self.extract_1arg(CS, self.type_id, stmt_name, self.extent, create_tag=create_tag)


class Ast_Expression(Ast):
    """Base class for C expression AST nodes."""
    pass


AST_Expression = Ast_Expression


class Ast_CompoundStmt(Ast_Statement):
    """AST node for compound block statements ({ ... })."""
    type_id = ASTT.C_CompoundStmt

    def __init__(self, extent: Line, name: str = "{}", end_mode: int = End_Mode.Auto, cursor: Any = None) -> None:
        super().__init__(extent, name, end_mode, cursor)
        self.type_id = ASTT.C_CompoundStmt
        self.used_types: set[str] = set()

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        with CS(REF_POS):
            CS.store(m_ast.view(((m_ast.ast_id,),), None, "{}", ASTT.C_CompoundStmt))
            ast_id_route = CS.get_route_parse()
        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
        if create_tag:
            with CS(REF_NO_REF):
                if G.OVERRIDE_FORCE_AST_DEBUG:
                    self.ast_debug(CS, ast_id_route)
                self.tag(CS, ast_id_route, self.extent, ast_name="{}", ast_type=ASTT.C_CompoundStmt)
        if self.cursor is not None:
            collect_cursor_used_types(self.cursor, self.used_types)


class Ast_IfStmt(Ast_Statement):
    """AST node for if statements."""
    type_id = ASTT.C_IfStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_SwitchStmt(Ast_Statement):
    """AST node for switch statements."""
    type_id = ASTT.C_SwitchStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_CaseStmt(Ast_Statement):
    """AST node for case statements."""
    type_id = ASTT.C_CaseStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        case_val = " ".join([op for op in self.operands if op != "case" and op != ":"]).strip()[:255]
        self.extract_1arg(CS, self.type_id, case_val, self.extent, create_tag=create_tag)


class Ast_DefaultStmt(Ast_Statement):
    """AST node for default statements."""
    type_id = ASTT.C_DefaultStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_WhileStmt(Ast_Statement):
    """AST node for while statements."""
    type_id = ASTT.C_WhileStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_DoStmt(Ast_Statement):
    """AST node for do-while statements."""
    type_id = ASTT.C_DoStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_ForStmt(Ast_Statement):
    """AST node for for loops."""
    type_id = ASTT.C_ForStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_ReturnStmt(Ast_Statement):
    """AST node for return statements."""
    type_id = ASTT.C_ReturnStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        expr_str = " ".join([op for op in self.operands if op != "return"]).strip()[:255]
        self.extract_1arg(CS, self.type_id, expr_str, self.extent, create_tag=create_tag)


class Ast_BreakStmt(Ast_Statement):
    """AST node for break statements."""
    type_id = ASTT.C_BreakStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_ContinueStmt(Ast_Statement):
    """AST node for continue statements."""
    type_id = ASTT.C_ContinueStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        self.extract_1arg(CS, self.type_id, "", self.extent, create_tag=create_tag)


class Ast_GotoStmt(Ast_Statement):
    """AST node for goto statements."""
    type_id = ASTT.C_GotoStmt

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        if not getattr(self, "target_label", ""):
            self.target_label = token.spelling_str
        super().exec_identifier(token, cursor)

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        target = getattr(self, "target_label", "") or (self.operands[-1] if self.operands and self.operands[-1] != "goto" else "")
        self.extract_1arg(CS, self.type_id, target[:255], self.extent, create_tag=create_tag)
        if target:
            tag_ref = getattr(self, "tag_ref", 0)
            if tag_ref:
                with CS(REF_POS):
                    record_symbol_ref(CS, tag_ref, target, 0, int(SymbolRole.DeclRef), self.extent.line_pos[0], self.extent.char_pos[0])


class Ast_AsmStmt(Ast_Statement):
    """AST node for inline asm statements."""
    type_id = ASTT.C_AsmStmt

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        asm_code = " ".join([op for op in self.operands if op not in {"asm", "__asm__", "volatile", "__volatile__"}])[:255]
        self.extract_1arg(CS, self.type_id, asm_code, self.extent, create_tag=create_tag)


class Ast_LabelStmt(Ast_Statement):
    """AST node for goto jump labels."""
    type_id = ASTT.C_LabelStmt

    def __init__(self, extent: Line, name: str = "", end_mode: int = End_Mode.Extent, cursor: Any = None) -> None:
        if not name and cursor is not None:
            name = safe_cursor_spelling(cursor)
        super().__init__(extent, name=name, end_mode=end_mode, cursor=cursor)

    def exec_keyword(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.keyword):
                return
        self.operands.append(token.spelling_str)

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        for zone in reversed(self.zones):
            if not zone.completed and zone.check_exec(token, cursor, AST_KIND.identifier):
                return
        if not self.name:
            self.name = token.spelling_str
        super().exec_identifier(token, cursor)

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        label_name = str(self.name)[:255] if self.name else "label"
        self.extract_1arg(CS, self.type_id, label_name, self.extent, create_tag=create_tag)


class Ast_BinaryOperator(Ast_Statement):
    """AST node for binary operators in statement contexts."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        op_name = str(self.name)[:255] if self.name else "op"
        self.extract_1arg(CS, ASTT.C_BinaryOperator, op_name, self.extent, create_tag=create_tag)


class Ast_UnaryOperator(Ast_Statement):
    """AST node for unary operators in statement contexts."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        op_name = str(self.name)[:255] if self.name else "op"
        self.extract_1arg(CS, ASTT.C_UnaryOperator, op_name, self.extent, create_tag=create_tag)


class Ast_CastExpr(Ast_Statement):
    """AST node for C-style cast expressions ((type)expr)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        cast_type = getattr(getattr(self.cursor, "type", None), "spelling", "") or "cast"
        name = str(self.name or cast_type)[:255]
        self.extract_1arg(CS, ASTT.C_CastExpr, name, self.extent, create_tag=create_tag)


class Ast_ConditionalOperator(Ast_Statement):
    """AST node for conditional ternary operators (? :)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        op_name = str(self.name)[:255] if self.name else "?:"
        self.extract_1arg(CS, ASTT.C_ConditionalOperator, op_name, self.extent, create_tag=create_tag)


class Ast_ArraySubscriptExpr(Ast_Statement):
    """AST node for array subscript expressions (a[i])."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        arr_name = str(self.name)[:255] if self.name else "[]"
        self.extract_1arg(CS, ASTT.C_ArraySubscriptExpr, arr_name, self.extent, create_tag=create_tag)


class Ast_DesignatedInitExpr(Ast_Statement):
    """AST node for designated initializer expressions (.field = val)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        init_name = str(self.name)[:255] if self.name else ".="
        self.extract_1arg(CS, ASTT.C_DesignatedInitExpr, init_name, self.extent, create_tag=create_tag)


class Ast_CompoundAssignOperator(Ast_Statement):
    """AST node for compound assignment operators (+=, -=, etc.)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        op_name = str(self.name)[:255] if self.name else "op="
        self.extract_1arg(CS, ASTT.C_CompoundAssignOperator, op_name, self.extent, create_tag=create_tag)


class Ast_CompoundLiteralExpr(Ast_Statement):
    """AST node for compound literal expressions ((type){ ... })."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        lit_name = str(self.name)[:255] if self.name else "literal"
        self.extract_1arg(CS, ASTT.C_CompoundLiteralExpr, lit_name, self.extent, create_tag=create_tag)


class Ast_IndirectGotoStmt(Ast_Statement):
    """AST node for indirect/computed goto statements (goto *expr;)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "*goto"
        self.extract_1arg(CS, ASTT.C_IndirectGotoStmt, name, self.extent, create_tag=create_tag)


class Ast_AddrLabelExpr(Ast_Statement):
    """AST node for address of label expressions (&&label)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "&&"
        self.extract_1arg(CS, ASTT.C_AddrLabelExpr, name, self.extent, create_tag=create_tag)


class Ast_NullStmt(Ast_Statement):
    """AST node for null/empty statements (;)."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else ";"
        self.extract_1arg(CS, ASTT.C_NullStmt, name, self.extent, create_tag=create_tag)


class Ast_ParenExpr(Ast_Statement):
    """AST node for parenthesized expressions ((expr))."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "()"
        self.extract_1arg(CS, ASTT.C_ParenExpr, name, self.extent, create_tag=create_tag)


class Ast_SizeofExpr(Ast_Statement):
    """AST node for sizeof/alignof expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "sizeof"
        self.extract_1arg(CS, ASTT.C_SizeofExpr, name, self.extent, create_tag=create_tag)


class Ast_StmtExpr(Ast_Statement):
    """AST node for GNU statement expressions (({ ... }))."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "({ ... })"
        self.extract_1arg(CS, ASTT.C_StmtExpr, name, self.extent, create_tag=create_tag)


class Ast_GenericSelectionExpr(Ast_Statement):
    """AST node for C11 _Generic expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "_Generic"
        self.extract_1arg(CS, ASTT.C_GenericSelectionExpr, name, self.extent, create_tag=create_tag)


class Ast_VaArgExpr(Ast_Statement):
    """AST node for va_arg expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "va_arg"
        self.extract_1arg(CS, ASTT.C_VaArgExpr, name, self.extent, create_tag=create_tag)


class Ast_LabelRef(Ast_Statement):
    """AST node for label references in goto/&&."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "label"
        self.extract_1arg(CS, ASTT.C_LabelRef, name, self.extent, create_tag=create_tag)


class Ast_IntegerLiteral(Ast_Statement):
    """AST node for integer literal expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "0"
        self.extract_1arg(CS, ASTT.C_IntegerLiteral, name, self.extent, create_tag=create_tag)


class Ast_FloatingLiteral(Ast_Statement):
    """AST node for floating-point literal expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "0.0"
        self.extract_1arg(CS, ASTT.C_FloatingLiteral, name, self.extent, create_tag=create_tag)


class Ast_StringLiteral(Ast_Statement):
    """AST node for string literal expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else '""'
        self.extract_1arg(CS, ASTT.C_StringLiteral, name, self.extent, create_tag=create_tag)


class Ast_CharacterLiteral(Ast_Statement):
    """AST node for character literal expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "''"
        self.extract_1arg(CS, ASTT.C_CharacterLiteral, name, self.extent, create_tag=create_tag)


class Ast_MacroParam(Ast_Statement):
    """AST node for macro parameters."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "param"
        self.extract_1arg(CS, ASTT.C_MacroParam, name, self.extent, create_tag=create_tag)


class Ast_StaticAssert(Ast_Statement):
    """AST node for static_assert / _Static_assert declarations."""
    type_id = ASTT.C_StaticAssert

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "static_assert"
        self.extract_1arg(CS, ASTT.C_StaticAssert, name, self.extent, create_tag=create_tag)


class Ast_TypeofExpr(Ast_Statement):
    """AST node for GNU C typeof expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "typeof"
        res_type, res_ref = (0, 0)
        if self.cursor is not None:
            try:
                res_type, res_ref = resolve_cursor_type_ast(CS, self.cursor)
            except Exception:
                res_type, res_ref = (0, 0)

        if res_ref != 0:
            with CS(REF_POS):
                CS.store(m_ast.view(((m_ast.ast_id, m_ast_container.ast_id, 1),), None, name, ASTT.C_TypeofExpr, None, 0, int(res_type), res_ref))
                ast_id_route = CS.get_route_parse()
        else:
            with CS(REF_POS):
                CS.store(m_ast.view(((m_ast.ast_id,),), None, name, ASTT.C_TypeofExpr))
                ast_id_route = CS.get_route_parse()
        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
        if create_tag:
            with CS(REF_NO_REF):
                if G.OVERRIDE_FORCE_AST_DEBUG:
                    self.ast_debug(CS, ast_id_route)
                self.tag(CS, ast_id_route, self.extent, ast_name=name, ast_type=ASTT.C_TypeofExpr)


class Ast_OffsetofExpr(Ast_Statement):
    """AST node for __builtin_offsetof expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "offsetof"
        self.extract_1arg(CS, ASTT.C_OffsetofExpr, name, self.extent, create_tag=create_tag)


class Ast_TypesCompatiblePExpr(Ast_Statement):
    """AST node for __builtin_types_compatible_p expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "types_compatible_p"
        self.extract_1arg(CS, ASTT.C_TypesCompatiblePExpr, name, self.extent, create_tag=create_tag)


class Ast_ChooseExpr(Ast_Statement):
    """AST node for __builtin_choose_expr expressions."""

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "choose_expr"
        self.extract_1arg(CS, ASTT.C_ChooseExpr, name, self.extent, create_tag=create_tag)


class Ast_AlignofExpr(Ast_Statement):
    """AST node for alignof / _Alignof / __alignof__ expressions."""
    type_id = ASTT.C_AlignofExpr

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "alignof"
        self.extract_1arg(CS, ASTT.C_AlignofExpr, name, self.extent, create_tag=create_tag)


class Ast_AtomicExpr(Ast_Statement):
    """AST node for C11 _Atomic operations."""
    type_id = ASTT.C_AtomicExpr

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        self._extract_nested(CS, create_tags=False)
        name = str(self.name)[:255] if self.name else "_Atomic"
        self.extract_1arg(CS, ASTT.C_AtomicExpr, name, self.extent, create_tag=create_tag)


class AST_Array(AST_Expression):
    """AST container for array dimension extents ([...])."""

    def __init__(self, extent: Line, end_mode: int = End_Mode.Extent) -> None:
        super().__init__(extent, end_mode=end_mode)
        self.data: list[str] = []
        self.bracket_depth = 1
        self.ast_ref: Any = None
        _init_expr_refs(self)

    def within_range(self, token: Any, ast_kind: int) -> bool:
        if not self.need_processing:
            return False
        if ast_kind == AST_KIND.punctuation:
            spelling = token.spelling_str
            if spelling == "[":
                self.bracket_depth += 1
            elif spelling == "]":
                self.bracket_depth -= 1
                if self.bracket_depth <= 0:
                    self.extent.new_end_reversed(token.line)
                    self.need_processing = False
                    return True
        self.extent.grow(token.line)
        return True

    def exec_filter(self, token: Any, cursor: Any, ast_kind: int) -> None:
        if ast_kind == AST_KIND.comment:
            return
        self.data.append(token.spelling_str)
        if ast_kind == AST_KIND.identifier:
            _collect_expr_ref(self, token, cursor)  # `int a[MAX_FOO]`, `u8 b[sizeof(struct T)]`

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        _extract_expr_refs(self, CS)
        dim_expr = "".join(self.data).strip()[:255]
        t_id = int(ASTT.C_vla) if getattr(self, "is_vla", False) else (int(ASTT.C_arrayempty) if not dim_expr else int(ASTT.C_array))
        with CS(REF_POS):
            CS.store(m_ast.view(
                ((m_ast.ast_id,),),
                None,
                dim_expr,
                t_id,
            ))
            ast_id_route = CS.get_route_parse()
            self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
        if create_tag:
            with CS(REF_NO_REF):
                if G.OVERRIDE_FORCE_AST_DEBUG:
                    self.ast_debug(CS, ast_id_route)
                self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=dim_expr,
                    ast_type=t_id,
                )


class InitializerEntry:
    """Designated member assignment within an initializer list expression."""

    def __init__(self, member_name: str, member_line: Line, member_cursor: Any = None) -> None:
        self.member_name = member_name
        self.member_line = Line(member_line)
        self.member_cursor = member_cursor
        self.value_tokens: list[tuple[Any, Any, int]] = []
        self.value_extent: Line | None = None


class AST_Initializer(AST_Expression):
    """AST container for variable and struct initializer expressions."""

    def __init__(self, extent: Line, end_mode: int = End_Mode.Extent) -> None:
        super().__init__(extent, end_mode=end_mode)
        self.type_id = ASTT.C_InitListExpr
        self.data: list[str] = []
        self.brace_depth = 0
        self.paren_depth = 0
        self.bracket_depth = 0
        self.call_exprs: list[Ast_CallExpr] = []
        self.member_refs: list[Ast_MemberRefExpr] = []
        self.decl_refs: list[Ast_DeclRefExpr] = []
        self.macro_refs: list[Ast_MacroRefExpr] = []
        self.type_refs: list[Ast_TypeRefExpr] = []
        self.entries: list[InitializerEntry] = []
        self.cur_entry: InitializerEntry | None = None
        self.entry_state: int = 0
        self.has_braces: bool = False
        self.init_extent: Line | None = None
        # The previous significant token: a designator starts an element (after `{` or `,`)
        self._prev_spelling: str = ""
        # The open `[...]` subscript continues the current entry (`[a][b] = v`) instead of starting one
        self._desig_extend: bool = False
        self._directive_line: int = -1

    def within_range(self, token: Any, ast_kind: int) -> bool:
        if not self.need_processing:
            return False
        if ast_kind == AST_KIND.punctuation:
            spelling = token.spelling_str
            if spelling == "{":
                self.brace_depth += 1
                self.has_braces = True
                if self.init_extent is None:
                    self.init_extent = Line(token.line)
                else:
                    self.init_extent.grow(token.line)
            elif spelling == "}":
                self.brace_depth = max(0, self.brace_depth - 1)
                if self.init_extent is not None:
                    self.init_extent.grow(token.line)
            elif spelling == "(":
                self.paren_depth += 1
            elif spelling == ")":
                self.paren_depth = max(0, self.paren_depth - 1)
            elif spelling == "[":
                self.bracket_depth += 1
            elif spelling == "]":
                self.bracket_depth = max(0, self.bracket_depth - 1)
            elif spelling in {";", ","}:
                if self.brace_depth == 0 and self.paren_depth == 0 and self.bracket_depth == 0:
                    self.extent.new_end_reversed(token.line)
                    self.need_processing = False
                    return False
        self.extent.grow(token.line)
        return True

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        _collect_expr_ref(self, token, cursor)
        self.data.append(token.spelling_str)

    def exec_filter(self, token: Any, cursor: Any, ast_kind: int) -> None:
        if ast_kind == AST_KIND.comment:
            return

        spelling = token.spelling_str
        # Directive lines inside the braces (`#ifdef CONFIG_X`, a `#define` body) are no initializer elements: they
        # neither open an entry nor hide the element start of the designator after them. The directive's own tokens
        # carry a directive cursor, the rest of its line (the macro of `#ifdef X`) does not: the line counts too
        in_directive = getattr(cursor, "kind", None) in _DIRECTIVE_KINDS
        line_no = int(token.line.line_pos[0])
        if in_directive and spelling == "#":
            self._directive_line = line_no
        elif line_no == self._directive_line:
            in_directive = True
        prev_spelling = self._prev_spelling
        if not in_directive:
            self._prev_spelling = spelling

        if self.brace_depth >= 1 and not in_directive:
            # A designator (`.member` / `[index]`) opens an element or follows another designator (`[0].x`,
            # `[a][b]`); a `.` or `[` inside a value (`= s.x`, `= tbl[3]`, positional `a[0]`) is part of the value
            desig_pos = prev_spelling in ("{", ",", "=") or (self.entry_state == 2 and self.cur_entry is not None)
            if spelling == "." and self.paren_depth == 0 and self.bracket_depth == 0 and desig_pos:
                if self.cur_entry is not None:
                    self.entries.append(self.cur_entry)
                    self.cur_entry = None
                self.entry_state = 1
                return

            if spelling == "[" and self.paren_depth == 0 and self.bracket_depth == 1 and desig_pos:
                # `[a][b] = v` designates one element of a multi-dimensional array: one entry, not one per subscript
                self._desig_extend = (
                    self.entry_state == 2 and self.cur_entry is not None and self.cur_entry.member_name.endswith("]")
                )
                if self.cur_entry is not None and not self._desig_extend:
                    self.entries.append(self.cur_entry)
                    self.cur_entry = None
                self.entry_state = 4
                self._array_desig_tokens = []
                return

            if self.entry_state == 4:
                if spelling == "]" and self.bracket_depth == 0:
                    desig_name = "[" + "".join(getattr(self, "_array_desig_tokens", [])) + "]"
                    if self._desig_extend and self.cur_entry is not None:
                        self.cur_entry.member_name += desig_name
                    else:
                        self.cur_entry = InitializerEntry(desig_name, token.line, cursor)
                    self._desig_extend = False
                    self.entry_state = 2
                    return
                if not hasattr(self, "_array_desig_tokens"):
                    self._array_desig_tokens = []
                self._array_desig_tokens.append(spelling)
                if ast_kind == AST_KIND.identifier:
                    _collect_expr_ref(self, token, cursor)  # `[IDX] = val`
                return

            if self.entry_state == 1:
                if ast_kind == AST_KIND.identifier:
                    self.cur_entry = InitializerEntry(spelling, token.line, cursor)
                    self.entry_state = 2
                    return

            if self.entry_state == 2:
                if spelling == "=":
                    self.entry_state = 3
                    return

            if self.entry_state == 3:
                if self.paren_depth == 0 and self.bracket_depth == 0 and spelling in (",", "}"):
                    if self.cur_entry is not None:
                        self.entries.append(self.cur_entry)
                        self.cur_entry = None
                    self.entry_state = 0
                    return
                if self.cur_entry is not None:
                    self.cur_entry.value_tokens.append((token, cursor, ast_kind))
                    if self.cur_entry.value_extent is None:
                        self.cur_entry.value_extent = Line(token.line)
                    else:
                        self.cur_entry.value_extent.grow(token.line)

        if ast_kind == AST_KIND.identifier:
            self.exec_identifier(token, cursor)
            return
        self.data.append(spelling)

    def extract(self, CS: Any, create_tag: bool = False) -> None:
        if self.cur_entry is not None:
            self.entries.append(self.cur_entry)
            self.cur_entry = None

        if self.entries:
            ext = self.init_extent or self.extent
            container_items = []
            p = 0
            for entry in self.entries:
                member_node = Ast_MemberRefExpr(entry.member_line, entry.member_name, cursor=entry.member_cursor)
                member_node.extract(CS, create_tag=False)
                container_items.append((p, int(ASTT.C_MemberRefExpr), member_node.ast_ref))
                p += 1

                if entry.value_tokens:
                    val_tok = None
                    val_cur = None
                    for vt, vc, vk in entry.value_tokens:
                        if vk == AST_KIND.identifier:
                            val_tok, val_cur = vt, vc
                            break
                    if val_tok is None:
                        for vt, vc, vk in entry.value_tokens:
                            if vk == AST_KIND.literal:
                                val_tok, val_cur = vt, vc
                                break
                    if val_tok is None and entry.value_tokens:
                        val_tok, val_cur, _ = entry.value_tokens[-1]

                    val_name = str(val_tok.spelling_str)[:255] if val_tok is not None else ""
                    val_ext = entry.value_extent or (val_tok.line if val_tok is not None else entry.member_line)
                    val_node = Ast_DeclRefExpr(val_ext, val_name, cursor=val_cur)
                    # The value's references are the identifiers' own (`exec_identifier()`, at their positions):
                    # the value node is structure, not a second reference at the value's first token (`&x`) or
                    # a DeclRef of a macro (`= MAX_FOO`)
                    val_node.record_ref = False
                    val_node.extract(CS, create_tag=False)
                    container_items.append((p, int(val_node.type_id), val_node.ast_ref))
                    p += 1

            total_containers = len(container_items)
            if total_containers == 0:
                with CS(REF_POS):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, "{}", ASTT.C_InitListExpr))
                    init_route = CS.get_route_parse()
            else:
                container_args = []
                for priority, t_code, ref_ast_id in container_items:
                    container_args.extend((None, priority, t_code, ref_ast_id))
                with CS(REF_POS):
                    CS.store(m_ast.view(
                        ((m_ast.ast_id, m_ast_container.ast_id, total_containers),),
                        None,
                        "{}",
                        ASTT.C_InitListExpr,
                        *container_args,
                    ))
                    init_route = CS.get_route_parse()

            self.ast_ref = CS.ref(m_ast.ast_id, *init_route)
            if create_tag:
                with CS(REF_NO_REF):
                    if G.OVERRIDE_FORCE_AST_DEBUG:
                        self.ast_debug(CS, init_route)
                    self.tag(CS, init_route, ext, ast_name="{}", ast_type=ASTT.C_InitListExpr)

        for call_expr in self.call_exprs:
            with CS(REF_NO_REF):
                try:
                    call_expr.extract(CS, create_tag=False)
                except TypeError:
                    call_expr.extract(CS)
        for member_ref in self.member_refs:
            with CS(REF_NO_REF):
                try:
                    member_ref.extract(CS, create_tag=False)
                except TypeError:
                    member_ref.extract(CS)
        for decl_ref in self.decl_refs:
            with CS(REF_NO_REF):
                try:
                    decl_ref.extract(CS, create_tag=False)
                except TypeError:
                    decl_ref.extract(CS)
        for macro_ref in self.macro_refs:
            with CS(REF_NO_REF):
                try:
                    macro_ref.extract(CS, create_tag=False)
                except TypeError:
                    macro_ref.extract(CS)
        for type_ref in self.type_refs:
            with CS(REF_NO_REF):
                type_ref.extract(CS)


class AST_Enum_Equal(AST_Expression):
    """AST container for enum constant value assignments (= expr)."""

    def __init__(self, extent: Line, end_mode: int = End_Mode.Extent) -> None:
        super().__init__(extent, end_mode=end_mode)
        self.data: list[str] = []
        _init_expr_refs(self)

    def within_range(self, token: Any, ast_kind: int) -> bool:
        if not self.need_processing:
            return False
        if ast_kind == AST_KIND.punctuation:
            if token.spelling_str in ("}", ","):
                self.need_processing = False
                return False
        self.extent.grow(token.line)
        return True

    def exec_filter(self, token: Any, cursor: Any, ast_kind: int) -> None:
        if ast_kind == AST_KIND.comment:
            return
        self.data.append(token.spelling_str)
        if ast_kind == AST_KIND.identifier:
            _collect_expr_ref(self, token, cursor)  # `A = BIT(3)`, `B = A + 1`

    def extract(self, CS: Any, create_tag: bool = False) -> None:
        _extract_expr_refs(self, CS)
        expr_str = " ".join(self.data).lstrip("= ").strip()[:255]
        if expr_str:
            with CS(REF_POS):
                CS.store(m_ast.view(((m_ast.ast_id,),), None, expr_str, int(ASTT.C_enumequal)))
                ast_id_route = CS.get_route_parse()
            self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)


class C_Type(Ast):
    """Represent C type declarations, specifiers, qualifiers, and declarators."""

    def __init__(self, extent: Line, end_mode: int = End_Mode.Auto, cursor: Any = None) -> None:
        super().__init__(extent, end_mode=end_mode)
        self.cursor = cursor
        self.zones: list[Zone] = []
        self.content = TypeSegment()
        self.typedata: list[TypeSegment] = []
        self.func_proto = False
        self.paren_depth = 0
        self.storage_class: TypeToken | None = None
        self.has_functionproto: bool = False
        self.struct_union_enum_type: ASTT | None = None
        self.sig_extent: Line | None = None
        self.ast_ref: Any = None
        self.in_attribute: bool = False
        self.attribute_paren_depth: int = 0
        self._macro_paren_opened: bool = False
        self.attributes: list[tuple[str, str]] = []
        self._current_attr_tokens: list[str] = []
        self.in_bitfield: bool = False
        self.bitfield_tokens: list[str] = []
        self.bitfield_width: str = ""
        self.syscall_name: str = ""
        # References of the expression tokens a declaration carries outside its zones (macro expansions, the
        # arguments of a declaration macro, bitfield widths, attribute arguments; `_collect_expr_ref()`)
        _init_expr_refs(self)
        # A declaration spelled through a function-like macro (`DECLARE_BITMAP(map, BITS)`, `BTF_ID(func, f)`):
        # paren depth of its argument list while inside it (0 outside), see `_lead_macro_arg()`
        self._lead_macro_pending: bool = False
        self._lead_macro_depth: int = 0
        self._lead_macro_name: str = ""
        self._lead_macro_arg_idx: int = 0
        self._lead_macro_arg_named: bool = False
        # Definitions a typedef of a tag body carries, recorded with the typedef's tag (`_queue_typedef_tag_defs()`)
        self._typedef_tag_defs: list[tuple[Any, str, int, int, int, int]] = []

    def _parse_attribute_tokens(self) -> None:
        tokens = getattr(self, "_current_attr_tokens", None)
        if not tokens:
            return
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("(", ")", ","):
                i += 1
                continue
            attr_name = tok.strip("_")
            attr_val = ""
            if i + 1 < len(tokens) and tokens[i + 1] == "(":
                depth = 1
                j = i + 2
                vals = []
                while j < len(tokens):
                    if tokens[j] == "(":
                        depth += 1
                    elif tokens[j] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    vals.append(tokens[j])
                    j += 1
                attr_val = " ".join(vals).strip('"\'')
                i = j + 1
            else:
                i += 1
            if not hasattr(self, "attributes"):
                self.attributes = []
            if (attr_name, attr_val) not in self.attributes:
                self.attributes.append((attr_name[:64], attr_val[:255]))
        self._current_attr_tokens = []

    def within_range(self, token: Any, ast_kind: int) -> bool:
        if not self.need_processing:
            return False

        tline = token.line
        tspelling = token.spelling_str

        if self.in_attribute or getattr(self, "in_bitfield", False):
            self.extent.grow(tline)
            return True

        if ast_kind == AST_KIND.punctuation and tspelling == ";":
            if self.paren_depth <= 0 and self.brace_depth <= 0:
                zones = getattr(self, "zones", ())
                has_active_brace_init = False
                for z in zones:
                    if getattr(z, "brace_depth", 0) > 0:
                        has_active_brace_init = True
                        break
                if not has_active_brace_init:
                    for z in zones:
                        if not getattr(z, "completed", True):
                            z.completed = True
                            z.paren_depth = 0
                            z.brace_depth = 0
                            ch_list = getattr(z, "children", None)
                            if ch_list:
                                for ch in ch_list:
                                    if hasattr(ch, "need_processing"):
                                        ch.need_processing = False
                    self.extent.grow(tline)
                    self.need_processing = False
                    return False

        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed:
                if ast_kind == AST_KIND.punctuation:
                    if tspelling in (",", "}") and last_z.zone_type == Zone_Type.Enum_Equal:
                        last_z.completed = True
                        if last_z.children and last_z.children[-1].need_processing:
                            last_z.children[-1].need_processing = False
                    elif tspelling in (";", ",") and last_z.zone_type == Zone_Type.Initializer_Expr:
                        child_brace = getattr(last_z.children[-1], "brace_depth", 0) if last_z.children else 0
                        if (
                            last_z.brace_depth <= 0
                            and child_brace <= 0
                            and last_z.paren_depth <= 0
                            and last_z.bracket_depth <= 0
                        ):
                            last_z.completed = True
                            if last_z.children and last_z.children[-1].need_processing:
                                last_z.children[-1].need_processing = False
                if last_z.children and not last_z.children[-1].need_processing:
                    if last_z.zone_type in (
                        Zone_Type.Array_Content,
                        Zone_Type.Enum_Equal,
                        Zone_Type.Initializer_Expr,
                    ):
                        last_z.completed = True
                if not last_z.completed:
                    self.extent.grow(tline)
                    return True
            else:
                for z in reversed(self.zones[:-1]):
                    if not z.completed:
                        self.extent.grow(tline)
                        return True

        if self.paren_depth > 0:
            self.extent.grow(tline)
            return True

        if (
            getattr(self, "name", "") in _KNOWN_MACRO_FUNCS
            and getattr(self, "_macro_paren_opened", False)
            and self.paren_depth <= 0
        ):
            if ast_kind == AST_KIND.punctuation and tspelling == ";":
                self.extent.grow(tline)
                self.need_processing = False
                return False
            else:
                self.need_processing = False
                return False

        match self.end_mode:
            case End_Mode.No_Check:
                self.extent.grow(tline)
                return True
            case End_Mode.Auto | End_Mode.Semicolon:
                if ast_kind != AST_KIND.punctuation:
                    self.extent.grow(tline)
                    return True
                if tspelling == ";":
                    if self.paren_depth <= 0 and self.brace_depth <= 0:
                        for z in getattr(self, "zones", ()):
                            if not getattr(z, "completed", True):
                                z.completed = True
                                z.paren_depth = 0
                                z.brace_depth = 0
                                if getattr(z, "children", None):
                                    for ch in z.children:
                                        if hasattr(ch, "need_processing"):
                                            ch.need_processing = False
                    self.extent.grow(tline)
                    self.need_processing = False
                    return False
            case End_Mode.Comma:
                if ast_kind != AST_KIND.punctuation:
                    self.extent.grow(tline)
                    return True
                if tspelling in (",", ")", "}"):
                    self.need_processing = False
                    return False
            case End_Mode.Extent:
                if not self.extent.is_inside(tline):
                    if ast_kind == AST_KIND.punctuation and tspelling == "=":
                        self.end_mode = End_Mode.Auto
                        self.extent.grow(tline)
                        return True
                    self.need_processing = False
                    return False
                if ast_kind == AST_KIND.punctuation and tspelling == ";":
                    if self.paren_depth <= 0 and self.brace_depth <= 0:
                        for z in getattr(self, "zones", ()):
                            if not getattr(z, "completed", True):
                                z.completed = True
                                z.paren_depth = 0
                                z.brace_depth = 0
                                if getattr(z, "children", None):
                                    for ch in z.children:
                                        if hasattr(ch, "need_processing"):
                                            ch.need_processing = False
                    self.extent.grow(tline)
                    self.need_processing = False
                    return False

        self.extent.grow(tline)
        return True

    def swap_out(self) -> None:
        """Move accumulated tokens from content into structured typedata."""
        if self.content.content:
            last_type = self.content.content[-1].type
            if last_type in {ASTT.C_struct, ASTT.C_union, ASTT.C_enum}:
                if self.struct_union_enum_type is None:
                    self.struct_union_enum_type = last_type
            elif last_type == ASTT.C_functionproto:
                self.has_functionproto = True
        self.typedata.append(self.content)
        self.content = TypeSegment()

    def keyword_parse(self, token: Any, cursor: Any) -> None:
        tspelling = token.spelling_str
        match tspelling:
            case "auto":
                self.storage_class = TypeToken(token, ASTT.C_SCauto)
            case "register":
                self.storage_class = TypeToken(token, ASTT.C_SCregister)
            case "static":
                self.storage_class = TypeToken(token, ASTT.C_SCstatic)
            case "extern":
                self.storage_class = TypeToken(token, ASTT.C_SCextern)
            case "_Thread_local" | "thread_local" | "__thread":
                self.storage_class = TypeToken(token, ASTT.C_SC_Thread_local)
            case "typedef":
                self.storage_class = TypeToken(token, ASTT.C_SCtypedef)
            case "constexpr":
                self.storage_class = TypeToken(token, ASTT.C_SCconstexpr)

            # Qualifiers
            case "const" | "__const" | "__const__":
                if CQual.const in self.content.cqual:
                    self.swap_out()
                self.content.cqual = self.content.cqual | CQual.const
                self.content.cqual_content.append(TypeToken(token, ASTT.C_Qconst))
            case "volatile" | "__volatile" | "__volatile__":
                if CQual.volatile in self.content.cqual:
                    self.swap_out()
                self.content.cqual = self.content.cqual | CQual.volatile
                self.content.cqual_content.append(TypeToken(token, ASTT.C_Qvolatile))
            case "restrict" | "__restrict" | "__restrict__":
                if CQual.restrict in self.content.cqual:
                    self.swap_out()
                self.content.cqual = self.content.cqual | CQual.restrict
                self.content.cqual_content.append(TypeToken(token, ASTT.C_Qrestrict))
            case "_Atomic":
                if CQual._Atomic in self.content.cqual:
                    self.swap_out()
                self.content.cqual = self.content.cqual | CQual._Atomic
                self.content.cqual_content.append(TypeToken(token, ASTT.C_Q_Atomic))

            # Function Specifiers
            case "inline" | "__inline" | "__inline__" | "__always_inline" | "__gnu_inline":
                self.content.append(TypeToken(token, ASTT.C_FSinline))
            case "_Noreturn":
                self.content.append(TypeToken(token, ASTT.C_FS_Noreturn))

            # Alignment & Size Specifiers
            case "_Alignas" | "alignas":
                self.content.append(TypeToken(token, ASTT.C_AS__Alignas))
            case "sizeof" | "_Alignof" | "alignof" | "__alignof__" | "__alignof":
                return
            case "typeof" | "__typeof__" | "__typeof":
                return
            case "__attribute__" | "__attribute" | "__declspec":
                return
            case "__extension__":
                return
            case "asm" | "__asm__" | "__asm":
                return
            case "_Generic":
                return
            case "_Static_assert" | "static_assert":
                return

            # Built-in operators and compiler intrinsics
            case (
                "__builtin_types_compatible_p"
                | "__builtin_choose_expr"
                | "__builtin_offsetof"
                | "__builtin_constant_p"
                | "__builtin_expect"
                | "__builtin_unreachable"
                | "__builtin_alloca"
                | "__builtin_prefetch"
                | "__builtin_assume_aligned"
                | "__builtin_convertvector"
                | "__builtin_bit_cast"
                | "__builtin_va_start"
                | "__builtin_va_end"
                | "__builtin_va_arg"
                | "__builtin_va_copy"
            ):
                return

            # Type specifiers
            case "struct":
                self.content.append(TypeToken(token, ASTT.C_struct))
            case "union":
                self.content.append(TypeToken(token, ASTT.C_union))
            case "enum":
                self.content.append(TypeToken(token, ASTT.C_enum))
            case "void":
                self.content.append(TypeToken(token, ASTT.C_void))
            case "unsigned" | "__unsigned" | "__unsigned__":
                self.content.append(TypeToken(token, ASTT.C_unsigned))
            case "signed" | "__signed" | "__signed__":
                self.content.append(TypeToken(token, ASTT.C_signed))
            case "char":
                self.content.append(TypeToken(token, ASTT.C_char))
                self.swap_out()
            case "short":
                self.content.append(TypeToken(token, ASTT.C_short))
                self.swap_out()
            case "int":
                if not self.content.content and self.typedata and self.typedata[-1].content and getattr(self.typedata[-1].content[-1], "type", None) in (ASTT.C_long, ASTT.C_longlong, ASTT.C_short):
                    return
                elif self.content.content and getattr(self.content.content[-1], "type", None) in (ASTT.C_long, ASTT.C_longlong, ASTT.C_short):
                    self.swap_out()
                    return
                self.content.append(TypeToken(token, ASTT.C_int))
                self.swap_out()
            case "long":
                if not self.content.content and self.typedata and self.typedata[-1].content and getattr(self.typedata[-1].content[-1], "type", None) == ASTT.C_long:
                    self.typedata[-1].content[-1].type = ASTT.C_longlong
                    return
                elif self.content.content and getattr(self.content.content[-1], "type", None) == ASTT.C_long:
                    self.content.content[-1].type = ASTT.C_longlong
                    self.swap_out()
                    return
                self.content.append(TypeToken(token, ASTT.C_long))
                self.swap_out()
            case "Bool" | "_Bool" | "bool":
                self.content.append(TypeToken(token, ASTT.C_bool))
                self.swap_out()
            case "float":
                self.content.append(TypeToken(token, ASTT.C_float))
                self.swap_out()
            case "double":
                if not self.content.content and self.typedata and self.typedata[-1].content and getattr(self.typedata[-1].content[-1], "type", None) == ASTT.C_long:
                    self.typedata[-1].content[-1].type = ASTT.C_longdouble
                    return
                elif self.content.content and getattr(self.content.content[-1], "type", None) == ASTT.C_long:
                    self.content.content[-1].type = ASTT.C_longdouble
                    self.swap_out()
                    return
                self.content.append(TypeToken(token, ASTT.C_double))
                self.swap_out()
            case "_Complex" | "_Imaginary":
                self.content.append(TypeToken(token, ASTT.C_complex))
                self.swap_out()
            case "wchar_t":
                self.content.append(TypeToken(token, ASTT.C_wchar))
                self.swap_out()
            case "char16_t":
                self.content.append(TypeToken(token, ASTT.C_char16))
                self.swap_out()
            case "char32_t":
                self.content.append(TypeToken(token, ASTT.C_char32))
                self.swap_out()
            case "_Float128" | "__float128":
                self.content.append(TypeToken(token, ASTT.C_float128))
                self.swap_out()
            case "_Float16" | "__fp16":
                self.content.append(TypeToken(token, ASTT.C_float16))
                self.swap_out()
            case "__int128" | "__int128_t" | "__uint128_t":
                self.content.append(TypeToken(token, ASTT.C_int128))
                self.swap_out()
            case "__builtin_va_list":
                self.swap_out()
            case "__func__" | "__FUNCTION__" | "__PRETTY_FUNCTION__":
                return
            case "if" | "else" | "return" | "switch" | "case" | "default" | "break" | "continue" | "for" | "while" | "do" | "goto":
                return
            case _:
                return

    def exec_comment(self, token: Any, cursor: Any) -> None:
        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed and last_z.check_exec(token, cursor, AST_KIND.comment):
                return
            for zone in reversed(self.zones[:-1]):
                if not zone.completed and zone.check_exec(token, cursor, AST_KIND.comment):
                    return

    def exec_punctuation(self, token: Any, cursor: Any) -> None:
        tspelling = token.spelling_str
        if tspelling == "(":
            self.paren_depth += 1
            if getattr(self, "name", "") in _KNOWN_MACRO_FUNCS:
                self._macro_paren_opened = True
        elif tspelling == ")":
            self.paren_depth = max(0, self.paren_depth - 1)
        if self._lead_macro_pending:
            self._lead_macro_pending = False
            if tspelling == "(":
                self._lead_macro_depth = self.paren_depth
                self._lead_macro_arg_idx = 0
                self._lead_macro_arg_named = False
                return
        elif self._lead_macro_depth:
            if self.paren_depth < self._lead_macro_depth:
                self._lead_macro_depth = 0
            elif tspelling == "," and self.paren_depth == self._lead_macro_depth:
                self._lead_macro_arg_idx += 1
            return

        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed and last_z.check_exec(token, cursor, AST_KIND.punctuation):
                if tspelling == "}" and last_z.zone_type == Zone_Type.Compound_Stmt and last_z.completed:
                    self.need_processing = False
                return
            for zone in reversed(self.zones[:-1]):
                if not zone.completed and zone.check_exec(token, cursor, AST_KIND.punctuation):
                    if tspelling == "}" and zone.zone_type == Zone_Type.Compound_Stmt and zone.completed:
                        self.need_processing = False
                    return

        match tspelling:
            case ":":
                is_field = bool(
                    (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.FIELD_DECL)
                    or (cursor is not None and getattr(cursor, "kind", None) == cc.CursorKind.FIELD_DECL)
                )
                if is_field and self.paren_depth == 0 and self.brace_depth == 0:
                    self.in_bitfield = True
                    self.bitfield_tokens = []
                    return
            case "*":
                self.content.append(TypeToken(token, ASTT.C_pointer))
                if self.func_proto:
                    self.name = ""
                    for ts in self.typedata:
                        for tok in ts.content:
                            if tok.type == 0:
                                tok.type = ASTT.C_SCtypedef
                    self.content.append(TypeToken(token, ASTT.C_functionproto))
                    self.has_functionproto = True
                    self.func_proto = False
                    return
                self.swap_out()
            case "(":
                has_func_proto = self.has_functionproto or (
                    bool(self.content.content) and self.content.content[-1].type == ASTT.C_functionproto
                )
                if not has_func_proto and (self.name and (self.func_proto or getattr(cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL or (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.INVALID_FILE))):
                    has_func_proto = True
                    self.content.append(TypeToken(token, ASTT.C_functionproto))
                    self.has_functionproto = True
                    self.func_proto = False

                if not has_func_proto:
                    if cursor.kind not in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD}:
                        if not (self.content.cqual & CQual._Atomic):
                            self.func_proto = True
                    return
                if self.func_proto:
                    self.func_proto = False

                fn_cursor = (
                    self.cursor
                    if (
                        self.cursor is not None
                        and getattr(self.cursor, "kind", None)
                        in {
                            cc.CursorKind.FUNCTION_DECL,
                            cc.CursorKind.CXX_METHOD,
                            cc.CursorKind.FIELD_DECL,
                            cc.CursorKind.VAR_DECL,
                            cc.CursorKind.TYPEDEF_DECL,
                        }
                    )
                    else cursor
                )
                children = tuple(fn_cursor.get_children())
                arg_children = [
                    kids for kids in children
                    if kids.kind == cc.CursorKind.PARM_DECL
                    and (not self.name or safe_cursor_spelling(kids) != self.name)
                ]
                tokens_arr = getattr(self, "tokens_array", None)
                if arg_children:
                    self.zones.append(Zone(Zone_Type.Function_Args, arg_children, tokens_array=tokens_arr))
                elif not self.zones:
                    self.zones.append(Zone(Zone_Type.Function_Args, (), tokens_array=tokens_arr))
            case "{":
                kind = cursor.kind
                if kind == cc.CursorKind.COMPOUND_STMT:
                    if self.sig_extent is None:
                        self.sig_extent = Line(self.extent).new_end_reversed(token.line)
                    self.zones.append(Zone(Zone_Type.Compound_Stmt, (cursor,)))
                    return

                children = tuple(cursor.get_children())
                compound_kids = [k for k in children if k.kind == cc.CursorKind.COMPOUND_STMT]
                if compound_kids:
                    if self.sig_extent is None:
                        self.sig_extent = Line(self.extent).new_end_reversed(token.line)
                    self.zones.append(Zone(Zone_Type.Compound_Stmt, compound_kids))
                    return

                if kind in (cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD):
                    if self.sig_extent is None:
                        self.sig_extent = Line(self.extent).new_end_reversed(token.line)
                    self.zones.append(Zone(Zone_Type.Compound_Stmt, (cursor,)))
                    return

                if kind == cc.CursorKind.ENUM_DECL:
                    zone_type = Zone_Type.Enum_Content
                elif kind in {cc.CursorKind.STRUCT_DECL, cc.CursorKind.UNION_DECL, cc.CursorKind.CLASS_DECL}:
                    zone_type = Zone_Type.Declared_Args
                else:
                    return

                cur_file = cursor.extent.start.file.name if cursor.extent.start.file else None
                filtered_children = []
                for kids in children:
                    kid_file = kids.extent.start.file.name if kids.extent.start.file else None
                    if cur_file and kid_file and cur_file != kid_file:
                        continue
                    if (
                        zone_type == Zone_Type.Declared_Args
                        and kids.kind in {cc.CursorKind.STRUCT_DECL, cc.CursorKind.UNION_DECL, cc.CursorKind.ENUM_DECL}
                        and not kids.is_definition()
                    ):
                        continue
                    filtered_children.append(kids)

                if filtered_children:
                    self.zones.append(Zone(zone_type, filtered_children))
                elif zone_type == Zone_Type.Enum_Content:
                    self.zones.append(Zone(zone_type, (cursor,)))
            case "}":
                for zone in self.zones:
                    if zone.zone_type == Zone_Type.Compound_Stmt:
                        if not any(ch.need_processing for ch in zone.children):
                            self.need_processing = False
                            return
                    elif zone.zone_type in {Zone_Type.Declared_Args, Zone_Type.Enum_Content}:
                        zone.completed = True
                        zone.preset_extents.clear()
            case "[":
                array_children = tuple(cursor.get_children())
                if array_children:
                    self.content.append(TypeToken(token, ASTT.C_array))
                    self.zones.append(Zone(Zone_Type.Array_Content, array_children))
                else:
                    self.content.append(TypeToken(token, ASTT.C_arrayempty))
                self.swap_out()
            case "=":
                kids = tuple(cursor.get_children())
                if cursor.kind in {cc.CursorKind.ENUM_DECL, cc.CursorKind.ENUM_CONSTANT_DECL}:
                    self.content.append(TypeToken(token, ASTT.C_enumequal))
                    self.swap_out()
                    if kids:
                        self.zones.append(Zone(Zone_Type.Enum_Equal, kids))
                    else:
                        self.zones.append(Zone(Zone_Type.Enum_Equal, (cursor,)))
                else:
                    if kids:
                        self.zones.append(Zone(Zone_Type.Initializer_Expr, kids))
                    else:
                        self.zones.append(Zone(Zone_Type.Initializer_Expr, (cursor,)))

    def exec_keyword(self, token: Any, cursor: Any) -> None:
        if self._lead_macro_depth and not self.zones:
            return
        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed and last_z.check_exec(token, cursor, AST_KIND.keyword):
                return
            for zone in reversed(self.zones[:-1]):
                if not zone.completed and zone.check_exec(token, cursor, AST_KIND.keyword):
                    return
        self.keyword_parse(token, cursor)

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed and last_z.check_exec(token, cursor, AST_KIND.identifier):
                return
            for zone in reversed(self.zones[:-1]):
                if not zone.completed and zone.check_exec(token, cursor, AST_KIND.identifier):
                    return

        tspelling = token.spelling_str
        kind_id = getattr(cursor, "_kind_id", None)
        if kind_id in _DECL_EXPR_REF_KINDS and not (kind_id == 101 and self._declares_here(cursor)):
            # A macro expansion (`__user`, `__init`, `DECLARE_BITMAP`, an attribute or array-size macro) or an
            # expression token (`__initcall(fn)`, `typeof(x)`): referenced where it is spelled
            _collect_expr_ref(self, token, cursor)
        if self._lead_macro_depth and self._lead_macro_arg(token, cursor, kind_id):
            return
        if kind_id == 502 and self._starts_lead_macro(tspelling, cursor):
            self._lead_macro_pending = True
            self._lead_macro_name = tspelling
            if getattr(self, "name", "") == safe_cursor_spelling(self.cursor):
                self.name = ""  # a name the expansion generates (`__mod_alias385`) is none of the file's tokens

        if tspelling in _PARAM_KERNEL_ATTRIBUTES:
            self.in_attribute = True
            self.attribute_paren_depth = 0
            self._current_attr_tokens = [tspelling]
            return

        if tspelling in _KNOWN_KERNEL_ATTRIBUTES:
            attr_name = tspelling.lstrip("_") or tspelling
            if not hasattr(self, "attributes"):
                self.attributes = []
            if (attr_name, "") not in self.attributes:
                self.attributes.append((attr_name[:64], ""))
            return

        if tspelling in _KNOWN_MACRO_FUNCS and not getattr(self, "name", ""):
            self.name = tspelling
        elif (tspelling in _NAMING_KERNEL_MACROS and kind_id == 502 and not self.content.content
              and not any(seg.content for seg in self.typedata)):
            # An export / sysfs attribute macro opening the declaration names it, also when its expansion's
            # cursor preset the name (`EXPORT_SYMBOL(f)`'s `extern typeof(f) f;`, `dev_attr_x`)
            self.name = tspelling

        # Function declaration identifier check
        fn_cur = (
            self.cursor
            if (self.cursor is not None and getattr(self.cursor, "kind", None) in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD})
            else cursor
        )
        if fn_cur.kind in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD} and (
            tspelling == safe_cursor_spelling(fn_cur) or _is_renamed_function_name(token, cursor, fn_cur)
        ) and getattr(self, "name", "") not in _EXPORT_MACROS:
            # (`EXPORT_SYMBOL(f)` expanding to `extern typeof(f) f;` redeclares `f`: an export, not a prototype)
            # Also the name of a function an object-like macro renames (`#define vnic_set_nic_cfg fnic_set_nic_cfg`)
            self.name = tspelling
            tt = TypeToken(token, ASTT.C_functionproto)
            tt.is_definition = True
            self.content.append(tt)
            self.content.content[-1].is_definition = fn_cur.is_definition()
            self.swap_out()
            self.has_functionproto = True
            return

        if kind_id == 502 and not self._macro_names_declarator(token, cursor):
            # A macro that names no declarator (`} __packed;`, `x __read_mostly`, `MPI_POINTER p`): its
            # expansion is referenced, it adds no type token and no declarator name; the arguments of a
            # function-like one (`__releases(rq->lock)`) are referenced like a declaration macro's
            if self._is_function_like(cursor):
                self._lead_macro_pending = True
                self._lead_macro_name = tspelling
            return

        if self.content.content:
            if self.content.content[-1].type in {
                ASTT.C_struct,
                ASTT.C_union,
                ASTT.C_enum,
                ASTT.C_functionproto,
            }:
                if (
                    cursor.kind not in {cc.CursorKind.FIELD_DECL, cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL}
                    and getattr(self.cursor, "kind", None) not in {cc.CursorKind.FIELD_DECL, cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL}
                    and getattr(self, "name", "") not in _KNOWN_MACRO_FUNCS
                ):
                    self.name = tspelling
                tt = TypeToken(token, self.content.content[-1].type, cursor=cursor)
                cur_f = getattr(G, "CURRENT_PARSING_FILE", "")
                tt.foreign_file, tt.foreign_name = resolve_cursor_foreign_info(tspelling, cursor, cur_f)
                self.content.append(tt)
                self.swap_out()
                return

        # Declarator identifier check (field, variable, parameter, or typedef declaration)
        if (
            cursor.kind in {cc.CursorKind.FIELD_DECL, cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL, cc.CursorKind.TYPEDEF_DECL}
            and tspelling == safe_cursor_spelling(cursor)
            and getattr(self, "name", "") not in _KNOWN_MACRO_FUNCS
        ):
            self.name = tspelling
            self.content.append(TypeToken(token, cursor=cursor))
            self.swap_out()
            return

        if self.struct_union_enum_type is not None:
            tt = TypeToken(token, self.struct_union_enum_type, cursor=cursor)
            cur_f = getattr(G, "CURRENT_PARSING_FILE", "")
            tt.foreign_file, tt.foreign_name = resolve_cursor_foreign_info(tspelling, cursor, cur_f)
            self.content.append(tt)
            self.swap_out()
            return

        if cursor.type.kind == cc.TypeKind.TYPEDEF or (
            cursor.kind in {cc.CursorKind.FIELD_DECL, cc.CursorKind.VAR_DECL, cc.CursorKind.PARM_DECL}
            and tspelling != safe_cursor_spelling(cursor)
        ):
            tt = TypeToken(token, ASTT.C_SCtypedef, cursor=cursor)
            cur_f = getattr(G, "CURRENT_PARSING_FILE", "")
            tt.foreign_file, tt.foreign_name = resolve_cursor_foreign_info(tspelling, cursor, cur_f)
            self.content.append(tt)
            self.swap_out()
            return

        self.content.append(TypeToken(token))
        self.swap_out()

    def exec_literal(self, token: Any, cursor: Any) -> bool:
        if self.zones:
            last_z = self.zones[-1]
            if not last_z.completed and last_z.check_exec(token, cursor, AST_KIND.literal):
                return True
            for zone in reversed(self.zones[:-1]):
                if not zone.completed and zone.check_exec(token, cursor, AST_KIND.literal):
                    return True
        if self._lead_macro_depth:
            return True
        self.content.append(TypeToken(token, ASTT.Undefined))
        return True

    def exec_filter(self, token: Any, cursor: Any, kind: int) -> None:
        tspelling = token.spelling_str
        if getattr(self, "in_bitfield", False):
            if tspelling in (";", ","):
                self.in_bitfield = False
                self.bitfield_width = "".join(self.bitfield_tokens).strip()
            else:
                if kind != AST_KIND.comment:
                    self.bitfield_tokens.append(tspelling)
                    if kind == AST_KIND.identifier:
                        _collect_expr_ref(self, token, cursor)  # `int x : WIDTH;`
                return

        if tspelling in ("__attribute__", "__attribute", "__declspec"):
            self.in_attribute = True
            self.attribute_paren_depth = 0
            self._current_attr_tokens = []
            return
        if self.in_attribute:
            is_param_macro = bool(self._current_attr_tokens and self._current_attr_tokens[0] in _PARAM_KERNEL_ATTRIBUTES)
            if tspelling == "(":
                self.attribute_paren_depth += 1
                if is_param_macro or self.attribute_paren_depth > 2:
                    self._current_attr_tokens.append(tspelling)
            elif tspelling == ")":
                if is_param_macro or self.attribute_paren_depth > 2:
                    self._current_attr_tokens.append(tspelling)
                self.attribute_paren_depth -= 1
                if self.attribute_paren_depth <= 0:
                    self.in_attribute = False
                    self._parse_attribute_tokens()
            elif self.attribute_paren_depth == 0 and kind != AST_KIND.comment:
                self.in_attribute = False
                self._parse_attribute_tokens()
                self.exec_filter(token, cursor, kind)
                return
            else:
                self._current_attr_tokens.append(tspelling)
                if kind == AST_KIND.identifier:
                    _collect_expr_ref(self, token, cursor)  # `__aligned(SMP_CACHE_BYTES)`
                return
            return

        match kind:
            case AST_KIND.comment:
                self.exec_comment(token, cursor)
            case AST_KIND.punctuation:
                self.exec_punctuation(token, cursor)
            case AST_KIND.keyword:
                self.exec_keyword(token, cursor)
            case AST_KIND.identifier:
                self.exec_identifier(token, cursor)
            case AST_KIND.literal:
                self.exec_literal(token, cursor)

    def _starts_lead_macro(self, tspelling: str, cursor: Any) -> bool:
        """True when the macro instantiation `tspelling` opens a declaration spelled through a function-like macro
        whose arguments are no declarators: a `_VAR_DECL_MACROS` member (`DECLARE_BITMAP(name, bits)`) or a macro
        the parser has no rule for (`BTF_ID(func, f)`, `DEFINE_SIMPLE_DEV_PM_OPS(ops, s, r)`), as the first name of a
        declaration that is no function (the kernel macros with a rule of their own, `SYSCALL_DEFINE<n>`, and
        function wrappers keep theirs)."""
        name = getattr(self, "name", "")
        if (name and name != safe_cursor_spelling(self.cursor)) or self.content.content or any(seg.content for seg in self.typedata):
            return False  # (a name preset from the declaration's cursor is no token of it)
        if (tspelling in _KNOWN_MACRO_FUNCS and tspelling not in _VAR_DECL_MACROS) or tspelling.startswith(_SYSCALL_PREFIXES):
            return False
        if getattr(self.cursor, "kind", None) in (cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD):
            return False
        return self._is_function_like(cursor)

    @staticmethod
    def _is_function_like(cursor: Any) -> bool:
        """True when the `MACRO_INSTANTIATION` `cursor` expands a function-like macro."""
        try:
            macro = _get_cursor_referenced(cursor)
            return not _CLANG_CURSOR_IS_NULL(macro) and bool(_CLANG_MACRO_IS_FUNCTION_LIKE(macro))
        except Exception:  # noqa: BLE001
            return False

    def _lead_macro_arg(self, token: Any, cursor: Any, kind_id: Any) -> bool:
        """Handle an identifier inside the argument list of a declaration macro (`_starts_lead_macro()`): only the
        name the declaration introduces (its cursor is that declaration) stays a declarator; any other argument
        (`bits`, `NR_CPUS`, a callback, a type) is referenced and adds nothing to the declaration. True when consumed."""
        if self.paren_depth < self._lead_macro_depth:
            self._lead_macro_depth = 0
            return False
        if (self._lead_macro_name in _VAR_DECL_MACROS and self._lead_macro_arg_idx == 0
                and not self._lead_macro_arg_named and self.paren_depth == self._lead_macro_depth):
            # A kernel declaration macro names its object with its first argument (`DEFINE_RWLOCK(tasklist_lock)`,
            # whose expansion may give that token an initializer's cursor)
            self._lead_macro_arg_named = True
            return False
        if token.spelling_str == safe_cursor_spelling(cursor) and (
                kind_id in _DECL_KIND_IDS or (kind_id == 101 and self._declares_here(cursor))):
            return False
        if kind_id == 43:  # TYPE_REF: a type argument (`DEFINE_FREE(name, struct T *, ...)`)
            _collect_expr_ref(self, token, cursor)
        return True

    def _queue_typedef_tag_defs(self, CS: Any, item: Any, safe_item_name: str, decl_type: int, ast_id_route: Any) -> None:
        """Queue the definitions a typedef of a tag body carries (`typedef struct s {...} s_t;`, `typedef enum {
        A, B } e_t;`): the named tag, and every enumerator; they are recorded with the typedef's tag
        (`_typedef_tag_defs`). An anonymous body defines no tag name."""
        declared_zone = next((z for z in self.zones if z.zone_type in (Zone_Type.Declared_Args, Zone_Type.Enum_Content)), None)
        line_s = self.extent.line_pos[0]
        line_e = declared_zone.extent.line_pos[1] if declared_zone else self.extent.line_pos[1]
        linkage = resolve_linkage(self)
        typedef_name = safe_cursor_spelling(self.cursor) if getattr(self.cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL else ""
        # An anonymous body takes the typedef's name (`typedef enum { ... } e_t;`): no tag of its own
        if item.code not in _NON_NAME_TOKENS and item.code == safe_item_name and item.code != (typedef_name or self.name):
            self._typedef_tag_defs.append((CS.ref(m_ast.ast_id, *ast_id_route), safe_item_name, int(decl_type), linkage, line_s, line_e))
        if decl_type == ASTT.C_enumdecl:
            enum_zone = next((z for z in self.zones if z.zone_type == Zone_Type.Enum_Content), None)
            for ch in getattr(enum_zone, "children", ()):
                ch_name = getattr(ch, "name", "")
                ch_ast_ref = getattr(ch, "ast_ref", None)
                if ch_name and ch_ast_ref is not None:
                    ch_ext = getattr(ch, "extent", self.extent)
                    self._typedef_tag_defs.append((ch_ast_ref, str(ch_name)[:255], int(ASTT.C_enumequal), linkage,
                                                   ch_ext.line_pos[0], ch_ext.line_pos[1]))

    def _declares_here(self, cursor: Any) -> bool:
        """True when the `DECL_REF_EXPR` `cursor` names a variable / field this declaration introduces (the name
        argument a declaration macro also passes to its initializer: `DEFINE_MUTEX(m)` is
        `struct mutex m = __MUTEX_INITIALIZER(m)`)."""
        try:
            ref = _get_cursor_referenced(cursor)
            if _CLANG_CURSOR_IS_NULL(ref) or ref._kind_id not in (6, 9):  # FIELD_DECL, VAR_DECL
                return False
            line = ref.location.line
        except Exception:  # noqa: BLE001
            return False
        return self.extent.line_pos[0] <= line <= self.extent.line_pos[1]

    def _macro_names_declarator(self, token: Any, cursor: Any) -> bool:
        """True when the macro instantiation `token` stays a type / declarator token: a kernel macro with a rule
        (`_KNOWN_MACRO_FUNCS`), a token of a function declaration (function-like wrappers such as `SYSCALL_DEFINE3`),
        a tag name after `struct` / `union` / `enum`, or the declarator name of `self.cursor` spelled through an
        object-like macro."""
        tspelling = token.spelling_str
        if tspelling in _KNOWN_MACRO_FUNCS or getattr(self, "name", "") in _KNOWN_MACRO_FUNCS:
            return True
        if tspelling.startswith(_SYSCALL_PREFIXES) or getattr(self.cursor, "kind", None) in (cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD):
            return True  # function wrappers (`SYSCALL_DEFINE3(...)`, `BPF_CALL_2(...)`) keep their shape
        last = self.content.content[-1] if self.content.content else None
        if last is not None and last.code in ("struct", "union", "enum"):
            return True
        return self.cursor is not None and _is_renamed_function_name(token, cursor, self.cursor)

    def _split_root_declarator(self) -> None:
        """Give the first declarator of a multi-declarator declaration its own segment.

        A specifier that does not close its segment (`unsigned`, `signed`) keeps the first declarator in the root
        segment (`unsigned a, b;` is `[unsigned a] [b]`), which every later declarator inherits as its type; the
        root becomes `[unsigned] [a] [b]` so `a` is a declaration of its own and `b` is typed `unsigned`. A lone
        root name whose cursor declares it (one declaration macro after another without `;`) splits the same way."""
        data = self.typedata
        if len(data) < 2:
            return
        root = data[0]
        content = root.content
        if (not content or root.ref_type != TSRef.No_Ref or content[-1].type != 0 or not content[-1].code
                or not (content[-1].code[0].isalpha() or content[-1].code[0] == "_")
                or any(tok.type == 0 for tok in content[:-1])):
            return
        if len(content) == 1:
            # A lone root name is a declarator only when its cursor declares that name (the object of a
            # declaration macro, `BTF_SET_START(set)`); an unresolved type name (`UNKNOWN_T a, b;`) stays the type
            cur = getattr(content[0], "cursor", None)
            if getattr(cur, "_kind_id", None) not in _DECL_KIND_IDS or safe_cursor_spelling(cur) != content[0].code:
                return
        if not any(seg.content and seg.content[-1].type == 0 for seg in data[1:]):
            return
        head = TypeSegment()
        head.content = content[:-1]
        head.cqual = root.cqual
        head.cqual_content = root.cqual_content
        name = TypeSegment()
        name.content = [content[-1]]
        self.typedata = [head, name, *data[1:]]

    def _normalize_syscall_macro(self) -> bool:
        """Rewrite a `SYSCALL_DEFINE<n>` / `COMPAT_SYSCALL_DEFINE<n>` definition into a regular function shape.

        The macro's tokens carry no usable declarator structure (isolated mode sees one argument per macro
        argument, full mode sees the expanded `sys_*` FUNCTION_DECL whose tokens all map to the invocation), so
        the signature is rebuilt from the source text: the return type is `long` (`asmlinkage long sys_<name>`),
        the macro name becomes the C_functionproto declarator, and each `type, name` argument pair becomes a
        parameter node in a fresh `Zone_Type.Function_Args`. Typedef / struct names of the parameters resolve to
        their foreign headers through the matching PARM_DECL cursor when libclang expanded the macro. Returns False
        (leaving the node untouched) when the node is not a well-formed syscall invocation.
        """
        first = next((tok for ts in self.typedata for tok in ts.content), None)
        if first is None or not _SYSCALL_MACRO_NAME_RE.match(first.code or ""):
            return False
        rawfile = getattr(G, "CURRENT_RAWFILE", None)
        if not rawfile:
            return False
        s_l, s_c = self.extent.line_pos[0], self.extent.char_pos[0]
        text = Line(self.extent).cc(rawfile).code
        parsed = split_syscall_macro(text)
        if parsed is None:
            return False
        macro_off, is_compat, (sys_raw, _name_off), params = parsed
        if text[macro_off:macro_off + len(first.code)] != first.code:
            return False

        def pos(off: int) -> tuple[int, int]:
            nl = text.rfind("\n", 0, off)
            if nl < 0:
                return s_l, s_c + off
            return s_l + text.count("\n", 0, off), off - nl

        def mk(word: str, off: int, asttype: int) -> TypeToken:
            tok = TypeToken(None, asttype)
            tok.code = word
            line, col = pos(off)
            tok.extent = Line(line, line, col, col + len(word))
            return tok

        parm_cursors: list[Any] = []
        if self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.FUNCTION_DECL:
            try:
                parm_cursors = [k for k in self.cursor.get_children() if k.kind == cc.CursorKind.PARM_DECL]
            except ValueError:  # cindex raises ValueError on cursor kinds unknown to the bindings
                parm_cursors = []
        if len(parm_cursors) != len(params):
            parm_cursors = []
        cur_f = getattr(G, "CURRENT_PARSING_FILE", "")

        def type_segments(type_words: list[tuple[str, int]], parm_cursor: Any) -> tuple[list[TypeSegment], list[tuple[str, str]]] | None:
            segs: list[TypeSegment] = []
            attrs: list[tuple[str, str]] = []
            cur = TypeSegment()
            tag_type = None

            def flush() -> None:
                nonlocal cur
                if cur.content or cur.cqual != CQual.Empty:
                    segs.append(cur)
                cur = TypeSegment()

            def named(word: str, off: int, asttype: int) -> TypeToken:
                tok = mk(word, off, asttype)
                if parm_cursor is not None:
                    f_file, f_name = resolve_cursor_foreign_info(word, parm_cursor, cur_f)
                    if f_file and f_name == word:
                        tok.foreign_file, tok.foreign_name = f_file, f_name
                return tok

            for word, off in type_words:
                if tag_type is not None:
                    if not _SIG_IDENT_RE.match(word):
                        return None
                    cur.append(named(word, off, tag_type))
                    flush()
                    tag_type = None
                elif word in ("const", "__const", "__const__", "volatile", "__volatile", "__volatile__"):
                    flag, q_type = (CQual.const, ASTT.C_Qconst) if "const" in word else (CQual.volatile, ASTT.C_Qvolatile)
                    if flag in cur.cqual:
                        flush()
                    cur.cqual = cur.cqual | flag
                    cur.cqual_content.append(mk(word, off, q_type))
                elif word in _SYSCALL_TAG_KEYWORDS:
                    tag_type = _SYSCALL_TAG_KEYWORDS[word]
                    cur.append(mk(word, off, tag_type))
                elif word == "*":
                    cur.append(mk(word, off, ASTT.C_pointer))
                    flush()
                elif word in _SYSCALL_TYPE_KEYWORDS:
                    asttype, closes = _SYSCALL_TYPE_KEYWORDS[word]
                    prev = cur.content[-1] if cur.content else (segs[-1].content[-1] if segs and segs[-1].content else None)
                    prev_t = getattr(prev, "type", None)
                    if word == "int" and prev_t in (ASTT.C_long, ASTT.C_longlong, ASTT.C_short):
                        flush()
                        continue
                    if word in ("long", "double") and prev is not None and prev_t == ASTT.C_long:
                        prev.type = ASTT.C_longlong if word == "long" else ASTT.C_longdouble
                        flush()
                        continue
                    cur.append(mk(word, off, asttype))
                    if closes:
                        flush()
                elif word in _KNOWN_KERNEL_ATTRIBUTES:
                    attr = (word.lstrip("_") or word)[:64]
                    if (attr, "") not in attrs:
                        attrs.append((attr, ""))
                elif word in _PARAM_KERNEL_ATTRIBUTES or not _SIG_IDENT_RE.match(word):
                    return None
                else:
                    cur.append(named(word, off, ASTT.C_SCtypedef))
                    flush()
            if tag_type is not None:
                return None
            flush()
            return segs, attrs

        param_nodes: list[C_Type] = []
        for idx, (type_words, (p_name, p_off)) in enumerate(params):
            typed = type_segments(type_words, parm_cursors[idx] if parm_cursors else None)
            if typed is None:
                return False
            segs, attrs = typed
            if not segs:
                return False
            name_seg = TypeSegment()
            name_seg.append(mk(p_name, p_off, 0))
            segs.append(name_seg)

            s_line, s_col = pos(type_words[0][1])
            e_line, e_col = pos(p_off)
            node = C_Type(Line(s_line, e_line, s_col, e_col + len(p_name)), end_mode=End_Mode.Comma)
            node.name = p_name
            node.typedata = segs
            node.attributes = attrs
            node.need_processing = False
            param_nodes.append(node)

        macro_tok = mk(first.code, macro_off, ASTT.C_functionproto)
        macro_tok.is_definition = any(z.zone_type == Zone_Type.Compound_Stmt for z in self.zones)
        ret_seg = TypeSegment()
        ret_seg.append(mk("long", macro_off, ASTT.C_long))
        name_seg = TypeSegment()
        name_seg.append(macro_tok)
        self.typedata = [ret_seg, name_seg]
        self.content = TypeSegment()
        self.has_functionproto = True
        self.syscall_name = sys_raw if sys_raw.startswith(("sys_", "compat_sys_")) else ("compat_sys_" if is_compat else "sys_") + sys_raw

        args_zone = Zone(Zone_Type.Function_Args)
        args_zone.children = list(param_nodes)
        args_zone.completed = True
        if param_nodes:
            args_zone.extent = Line(param_nodes[0].extent.line_pos[0], param_nodes[-1].extent.line_pos[1], param_nodes[0].extent.char_pos[0], param_nodes[-1].extent.char_pos[1])
        kept = [z for z in self.zones if z.zone_type != Zone_Type.Function_Args]
        body_idx = next((i for i, z in enumerate(kept) if z.zone_type == Zone_Type.Compound_Stmt), len(kept))
        kept.insert(body_idx, args_zone)
        self.zones = kept
        return True

    def extract(self, CS: Any, create_tag: bool = True) -> None:
        if self.content:
            self.swap_out()
        # The declaration's own expression references, attributed with the tag it stages (pending refs)
        _extract_expr_refs(self, CS)

        # Trace macro extraction (TRACE_EVENT, DECLARE_EVENT_CLASS, DEFINE_EVENT, etc.)
        if getattr(self, "name", "") in _TRACE_MACROS:
            target_idx = 1 if self.name in _TRACE_MACROS_ARG1 else 0
            p_tp = ""
            if getattr(self, "typedata", None) and len(self.typedata) > target_idx + 1:
                for tok in self.typedata[target_idx + 1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_tp = tok.code
                        break

            if not p_tp and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                ch = self.zones[0].children[target_idx]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code
                                break
                        if ch_n:
                            break
                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                    for tok in ch.content.content:
                        if tok.code and tok.code != self.name:
                            ch_n = tok.code
                            break
                if ch_n and ch_n != self.name:
                    p_tp = ch_n

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_tp:
                tp_type = getattr(ASTT, "C_TracepointDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_tp)[:255],
                        int(tp_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_tp)[:255], int(tp_type))] = pos_idx
                    CS.symbol_dict[(str(p_tp)[:255], int(ASTT.C_DeclRefExpr))] = pos_idx
            return

        # Module and boot parameter extraction (module_param, early_param, __setup, etc.)
        if getattr(self, "name", "") in _MODULE_PARAM_MACROS:
            p_name = ""
            if getattr(self, "typedata", None) and len(self.typedata) > 1:
                for tok in self.typedata[1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_name = tok.code.strip('"\'')
                        break

            if not p_name and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > 0:
                ch = self.zones[0].children[0]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                    for tok in ch.content.content:
                        if tok.code and tok.code != self.name:
                            ch_n = tok.code.strip('"\'')
                            break
                if ch_n and ch_n != self.name:
                    p_name = ch_n.strip('"\'')

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_name:
                param_type = getattr(ASTT, "C_ModuleParamDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_name)[:255],
                        int(param_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_name)[:255], int(param_type))] = pos_idx
                    CS.symbol_dict[(str(p_name)[:255], int(ASTT.C_DeclRefExpr))] = pos_idx
            return

        # Assembly entry point extraction (ENTRY, GLOBAL, DO_ERROR, DO_ERROR_INFO)
        if getattr(self, "name", "") in _ASM_ENTRY_MACROS:
            p_entry = ""
            target_idx = 3 if self.name in ("DO_ERROR", "DO_ERROR_INFO") else 0
            if getattr(self, "typedata", None) and len(self.typedata) > target_idx + 1:
                for tok in self.typedata[target_idx + 1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_entry = tok.code.strip('"\'')
                        break

            if not p_entry and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                ch = self.zones[0].children[target_idx]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                    for tok in ch.content.content:
                        if tok.code and tok.code != self.name:
                            ch_n = tok.code.strip('"\'')
                            break
                if ch_n and ch_n != self.name:
                    p_entry = ch_n.strip('"\'')

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )


            if p_entry:
                entry_type = getattr(ASTT, "C_AsmEntry", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_entry)[:255],
                        int(entry_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_entry)[:255], int(entry_type))] = pos_idx
                    CS.symbol_dict[(str(p_entry)[:255], int(ASTT.C_DeclRefExpr))] = pos_idx
            return

        # Initcall macro extraction (module_init, module_exit, fs_initcall, etc.)
        if getattr(self, "name", "") in _INITCALL_MACROS:
            p_init = ""
            target_idx = 0
            if getattr(self, "typedata", None) and len(self.typedata) > target_idx + 1:
                for tok in self.typedata[target_idx + 1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_init = tok.code.strip('"\'')
                        break

            if not p_init and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                ch = self.zones[0].children[target_idx]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                    for tok in ch.content.content:
                        if tok.code and tok.code != self.name:
                            ch_n = tok.code.strip('"\'')
                            break
                if ch_n and ch_n != self.name:
                    p_init = ch_n.strip('"\'')

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_init:
                entry_type = getattr(ASTT, "C_InitcallDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_init)[:255],
                        int(entry_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_init)[:255], int(entry_type))] = pos_idx
            return

        # Export symbol macro extraction (EXPORT_SYMBOL, EXPORT_SYMBOL_GPL, etc.)
        if getattr(self, "name", "") in _EXPORT_MACROS:
            p_sym = ""
            target_idx = 0
            if getattr(self, "typedata", None) and len(self.typedata) > target_idx + 1:
                for tok in self.typedata[target_idx + 1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_sym = tok.code.strip('"\'')
                        break

            if not p_sym and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                ch = self.zones[0].children[target_idx]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                    for tok in ch.content.content:
                        if tok.code and tok.code != self.name:
                            ch_n = tok.code.strip('"\'')
                            break
                if ch_n and ch_n != self.name:
                    p_sym = ch_n.strip('"\'')

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_sym:
                entry_type = getattr(ASTT, "C_ExportSymbolDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_sym)[:255],
                        int(entry_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_sym)[:255], int(entry_type))] = pos_idx
            return

        # Device table macro extraction (MODULE_DEVICE_TABLE)
        if getattr(self, "name", "") in _DEVICE_TABLE_MACROS:
            p_sym = ""
            if hasattr(self, "zones") and self.zones and len(self.zones[0].children) > 1:
                ch = self.zones[0].children[1]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if ch_n:
                    p_sym = ch_n.strip('"\'')

            if not p_sym and getattr(self, "typedata", None) and len(self.typedata) > 2:
                for tok in self.typedata[2].content:
                    if tok.code and tok.code != self.name:
                        p_sym = tok.code.strip('"\'')
                        break

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_sym:
                entry_type = getattr(ASTT, "C_DeviceTableDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_sym)[:255],
                        int(entry_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_sym)[:255], int(entry_type))] = pos_idx
            return

        # Sysfs attribute macro extraction (DEVICE_ATTR_RO, DEVICE_ATTR_RW, SYSFS_ATTR_RO, etc.)
        if getattr(self, "name", "") in _SYSFS_ATTR_MACROS:
            p_sym = ""
            target_idx = 0
            if getattr(self, "typedata", None) and len(self.typedata) > target_idx + 1:
                for tok in self.typedata[target_idx + 1].content:
                    if tok.code and tok.code != self.name and tok.code not in _KNOWN_MACRO_FUNCS:
                        p_sym = tok.code.strip('"\'')
                        break

            if not p_sym and hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                ch = self.zones[0].children[target_idx]
                ch_n = getattr(ch, "name", "")
                if not ch_n and getattr(ch, "typedata", None):
                    for ts in ch.typedata:
                        for tok in ts.content:
                            if tok.code and tok.code != self.name:
                                ch_n = tok.code.strip('"\'')
                                break
                        if ch_n:
                            break
                if ch_n and ch_n != self.name:
                    p_sym = ch_n.strip('"\'')

            with CS(REF_POS):
                CS.store(m_ast.view(
                    ((m_ast.ast_id,),),
                    None,
                    str(self.name)[:255],
                    int(ASTT.C_functionproto),
                ))
                ast_id_route = CS.get_route_parse()
                self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                self.type_id = int(ASTT.C_functionproto)

            with CS(REF_NO_REF):
                tag_ref = self.tag(
                    CS,
                    ast_id_route,
                    self.extent,
                    ast_name=str(self.name)[:255],
                    ast_type=int(ASTT.C_functionproto),
                )

            if p_sym:
                entry_type = getattr(ASTT, "C_SysfsAttrDef", ASTT.C_Compound)
                with CS(REF_POS):
                    record_symbol_def(
                        CS,
                        tag_ref or getattr(self, "tag_ref", 0),
                        self.ast_ref,
                        str(p_sym)[:255],
                        int(entry_type),
                        int(SymbolLinkage.MacroOrKernelDef),
                        self.extent.line_pos[0],
                        self.extent.line_pos[1],
                    )
                if hasattr(CS, "symbol_dict"):
                    pos_idx = ast_id_route[-1]
                    CS.symbol_dict[(str(p_sym)[:255], int(entry_type))] = pos_idx
            return

        # 0. SYSCALL_DEFINE* / COMPAT_SYSCALL_DEFINE* definitions take a regular function shape
        self._normalize_syscall_macro()

        # 1. Process Child Zones by Category
        has_fn_args = any(z.zone_type == Zone_Type.Function_Args for z in self.zones)
        if (
            not has_fn_args
            and self.cursor is not None
            and getattr(self.cursor, "kind", None) in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD}
        ):
            arg_kids = [k for k in self.cursor.get_children() if k.kind == cc.CursorKind.PARM_DECL]
            if arg_kids:
                synth_zone = Zone(Zone_Type.Function_Args, arg_kids)
                for pk in arg_kids:
                    pext = Line(get_cursor_line(pk))
                    pnode = synth_zone._create_child_node(pk, pext)
                    synth_zone.children.append(pnode)
                self.zones.append(synth_zone)

        declared_args_link = ()
        enum_content_link = ()
        function_args_link = ()
        compound_stmt_link = ()
        initializer_ref = None

        for zone in self.zones:
            with CS(REF_MULTI):
                zone.extract(CS, create_tags=False)
                link = tuple(CS.route[-2:])
                if zone.zone_type == Zone_Type.Declared_Args:
                    declared_args_link = link
                elif zone.zone_type == Zone_Type.Enum_Content:
                    enum_content_link = link
                elif zone.zone_type == Zone_Type.Function_Args:
                    function_args_link = link
                elif zone.zone_type == Zone_Type.Compound_Stmt:
                    compound_stmt_link = link
                elif zone.zone_type == Zone_Type.Initializer_Expr:
                    initializer_ref = getattr(zone, "initializer_ref", None)

        # 2. Parse self.typedata into distinct declarations (final_types)
        root_type = None
        type_constructor = []
        final_types = []

        self._split_root_declarator()
        for typesegment in self.typedata:
            if not root_type:
                root_type = typesegment

            type_constructor.append(typesegment)

            if typesegment is not root_type and typesegment.content and typesegment.content[-1].type == 0:
                final_types.append(tuple(type_constructor))
                type_constructor = [root_type]

        if not final_types and type_constructor:
            final_types.append(tuple(type_constructor))

        # 3. Zone Handling for Type Definitions (struct/union/enum/functionproto declarations)
        for final_type in final_types:
            has_var = any(
                token.type == 0 for ts in final_type for token in ts.content
            )
            has_pointer = any(
                token.type == ASTT.C_pointer for ts in final_type for token in ts.content
            )
            # A tag in a function's return type (`static enum E f(void)`) is a use, never a tag declaration
            returns_tag = any(token.type == ASTT.C_functionproto for ts in final_type for token in ts.content)
            # A declaration starting with a macro that expands to nothing or an attribute (`NORET_TYPE void
            # panic(...)`, `EXPORT_SYMBOL`-style prefixes) carries the macro's cursor: its function name token
            # carries the declaration's own FUNCTION_DECL cursor
            if self.cursor is None or getattr(self.cursor, "kind", None) == cc.CursorKind.MACRO_INSTANTIATION:
                for ts in final_type:
                    for tok in ts.content:
                        if tok.type != ASTT.C_functionproto or not tok.code:
                            continue
                        tok_cursor = getattr(tok, "cursor", None) or _tu_cursor_at(CS, tok.extent)
                        if (tok_cursor is not None and getattr(tok_cursor, "kind", None) == cc.CursorKind.FUNCTION_DECL
                                and safe_cursor_spelling(tok_cursor) == tok.code):
                            self.cursor = tok_cursor
                            break
                    else:
                        continue
                    break
            is_func_decl = (
                self.cursor is not None
                and getattr(self.cursor, "kind", None) in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD}
            )
            is_typedef_def = (
                (self.storage_class is not None and self.storage_class.type == ASTT.C_SCtypedef)
                or (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL)
            )

            for typesegment in final_type:
                # Check definition and type categories in a single pass
                is_def = False
                has_struct = False
                has_enum = False
                has_func = False
                target_link = ()

                for it in typesegment.content:
                    t = it.type
                    if not is_def and t in _DEF_TYPES and getattr(it, "is_definition", False):
                        is_def = True
                    if t in (ASTT.C_struct, ASTT.C_union):
                        has_struct = True
                    elif t == ASTT.C_enum:
                        has_enum = True
                    elif t == ASTT.C_functionproto:
                        has_func = True

                if has_struct:
                    if declared_args_link:
                        is_def = True
                        target_link = declared_args_link
                    elif not has_var and not has_pointer and not returns_tag and self.end_mode != End_Mode.Comma:
                        is_def = True
                        target_link = ()
                elif has_enum:
                    if enum_content_link:
                        is_def = True
                        target_link = enum_content_link
                    elif not has_var and not has_pointer and not returns_tag and self.end_mode != End_Mode.Comma:
                        is_def = True
                        target_link = ()
                elif has_func:
                    if is_func_decl or function_args_link or compound_stmt_link or (not has_var and self.end_mode != End_Mode.Comma):
                        is_def = True
                        target_link = function_args_link

                if is_def:
                    is_typedef_def = (
                        (self.storage_class is not None and self.storage_class.type == ASTT.C_SCtypedef)
                        or (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL)
                    )
                    def_candidates = [item for item in typesegment.content if item.type in _DEF_TYPES]
                    named_candidates = [
                        item for item in def_candidates 
                        if item.code not in _NON_NAME_TOKENS
                    ]
                    def_items = named_candidates if named_candidates else def_candidates[:1]
                    for item in def_items:
                        if item.type in (ASTT.C_struct, ASTT.C_union) and not declared_args_link:
                            decl_type = item.type
                        elif item.type == ASTT.C_enum and not enum_content_link:
                            decl_type = item.type
                        else:
                            decl_type = get_decl_type(item.type)

                        safe_item_name = str(item.code)[:255]
                        if safe_item_name in _NON_NAME_TOKENS:
                            safe_item_name = str(self.name)[:255]
                        if not safe_item_name:
                            safe_item_name = str(self.name)[:255]

                        ast_staging_name = safe_item_name
                        ast_staging_type = decl_type
                        is_syscall = safe_item_name.startswith("SYSCALL_DEFINE") or safe_item_name.startswith("COMPAT_SYSCALL_DEFINE")
                        if is_syscall and self.syscall_name:
                            ast_staging_name = self.syscall_name
                            ast_staging_type = ASTT.C_SyscallDef
                        elif is_syscall:
                            sys_raw = ""
                            args_zone = next((z for z in getattr(self, "zones", ()) if getattr(z, "zone_type", None) == Zone_Type.Function_Args), None)
                            if args_zone and args_zone.children:
                                first_k = args_zone.children[0]
                                raw = Line(first_k.extent).cc(getattr(G, "CURRENT_RAWFILE", None)).code.strip(" ,;\t\n\r") if getattr(G, "CURRENT_RAWFILE", None) else ""
                                if not raw:
                                    raw = getattr(first_k, "name", "")
                                sys_raw = raw.split()[0] if raw else ""
                            if not sys_raw and self.cursor is not None:
                                sp = safe_cursor_spelling(self.cursor)
                                if sp and sp.startswith(("sys_", "compat_sys_")):
                                    sys_raw = sp
                            if sys_raw:
                                if sys_raw.startswith(("sys_", "compat_sys_")):
                                    ast_staging_name = sys_raw
                                else:
                                    prefix = "compat_sys_" if "COMPAT" in safe_item_name else "sys_"
                                    ast_staging_name = prefix + sys_raw
                                ast_staging_type = ASTT.C_SyscallDef

                        if item.type == ASTT.C_functionproto:
                            ret_idx = final_type.index(typesegment)
                            item_idx = (
                                typesegment.content.index(item)
                                if item in typesegment.content
                                else len(typesegment.content)
                            )
                            pre_tokens = [
                                tok
                                for tok in typesegment.content[:item_idx]
                                if tok.type != 0 and tok.type != ASTT.Undefined
                            ]

                            valid_prev_segs = [
                                seg
                                for seg in final_type[:ret_idx]
                                if seg.cqual != CQual.Empty
                                or seg.ref_type != TSRef.No_Ref
                                or any(tok.type != 0 and tok.type != ASTT.Undefined for tok in seg.content)
                            ]

                            if pre_tokens:
                                ret_seg = TypeSegment()
                                for seg in valid_prev_segs:
                                    ret_seg.content.extend(seg.content)
                                ret_seg.content.extend(pre_tokens)
                                ret_seg.generate_ast(CS)
                            elif len(valid_prev_segs) == 1:
                                ret_seg = valid_prev_segs[0]
                                ret_seg.generate_ast(CS)
                            elif len(valid_prev_segs) > 1:
                                ret_seg = TypeSegment()
                                for seg in valid_prev_segs:
                                    ret_seg.content.extend(seg.content)
                                ret_seg.generate_ast(CS)
                            else:
                                ret_seg = TypeSegment()
                                ret_seg.content.append(TypeToken(item, ASTT.C_void))
                                ret_seg.generate_ast(CS)

                            if getattr(ret_seg, "symbol_refs", None) and hasattr(CS, "pending_symbol_refs"):
                                for sym_ref, s_line, s_col in ret_seg.symbol_refs:
                                    CS.pending_symbol_refs.append((sym_ref, int(SymbolRole.TypeUsage), s_line, s_col))

                            ret_t_id = ret_seg.type_id
                            if ret_t_id is None or ret_t_id == 0 or ret_t_id == ASTT.Undefined:
                                valid_toks = [
                                    t for t in ret_seg.content if t.type != 0 and t.type != ASTT.Undefined
                                ]
                                if ret_seg.ref_type == TSRef.Route_Ref and not valid_toks:
                                    ret_t_id = ASTT.C_Compound
                                elif valid_toks:
                                    ret_t_id = valid_toks[0].type
                                else:
                                    ret_t_id = ASTT.C_void

                            if ret_seg.ref_type == TSRef.Route_Ref:
                                ret_ref_ast_id = CS.ref(m_ast.ast_id, *ret_seg.ref)
                            elif ret_seg.ref_type == TSRef.AST_Ref:
                                ret_ref_ast_id = ret_seg.ref
                            else:
                                ret_ref_ast_id = (
                                    ret_seg.ref_ast_id if ret_seg.ref_ast_id is not None else 0
                                )

                            trailing_items = ()
                            if self.zones:
                                for zone in self.zones:
                                    if zone.zone_type == Zone_Type.Compound_Stmt and getattr(zone, "compound_ref", None) is not None:
                                        trailing_items = (
                                            (
                                                ((m_ast.ast_id, m_ast_container.ast_id, 1),),
                                                (None, ("rank",), int(ASTT.C_CompoundStmt), zone.compound_ref),
                                            ),
                                        )
                                        break

                            if target_link or trailing_items:
                                with CS(REF_POS):
                                    CS.store(m_ast.ref_view(
                                        ((m_ast.ast_id, m_ast_container.ast_id, 1),),
                                        None,
                                        ast_staging_name,
                                        ast_staging_type,
                                        None,
                                        0,
                                        ret_t_id,
                                        ret_ref_ast_id,
                                        (
                                            ((m_ast.ast_id, None),),
                                            (
                                                (
                                                    ((m_ast.ast_id, m_ast_container.ast_id, 1),),
                                                    (None, ("rank",), m_ast.type_id, m_ast.ast_id),
                                                ),
                                            ),
                                            tuple(target_link),
                                            1,
                                            trailing_items,
                                        ),
                                    ))
                                    ast_id_route = CS.get_route_parse()
                                    self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                                    typesegment.ref_type = TSRef.Route_Ref
                                    typesegment.ref = ast_id_route
                                attrs = getattr(self, "attributes", ())
                                for idx, (a_name, a_val) in enumerate(attrs):
                                    with CS(REF_POS):
                                        CS.store(m_ast_attribute.set(self.ast_ref, idx, str(a_name)[:64], str(a_val)[:255]))
                            else:
                                attrs = getattr(self, "attributes", ())
                                flat_attrs = [val for idx, (a_name, a_val) in enumerate(attrs) for val in (None, idx, str(a_name)[:64], str(a_val)[:255])]
                                with CS(REF_POS):
                                    if attrs:
                                        fn_joins = (
                                            (m_ast.ast_id, m_ast_container.ast_id, 1),
                                            (m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),
                                        )
                                        fn_data = [None, ast_staging_name, ast_staging_type, None, 0, ret_t_id, ret_ref_ast_id, *flat_attrs]
                                    else:
                                        fn_joins = ((m_ast.ast_id, m_ast_container.ast_id, 1),)
                                        fn_data = [None, ast_staging_name, ast_staging_type, None, 0, ret_t_id, ret_ref_ast_id]
                                    CS.store(m_ast.view(fn_joins, *fn_data))
                                    ast_id_route = CS.get_route_parse()
                                    self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                                    typesegment.ref_type = TSRef.Route_Ref
                                    typesegment.ref = ast_id_route
                        else:
                            if ast_staging_type in (ASTT.C_struct, ASTT.C_union) and self.cursor is not None:
                                try:
                                    cur_t = getattr(self.cursor, "type", None)
                                    if cur_t is not None:
                                        sz = cur_t.get_size()
                                        if sz >= 0 and ("size_bytes", str(sz)) not in self.attributes:
                                            self.attributes.append(("size_bytes", str(sz)))
                                        al = cur_t.get_align()
                                        if al >= 0 and ("align_bytes", str(al)) not in self.attributes:
                                            self.attributes.append(("align_bytes", str(al)))
                                except Exception:
                                    pass
                            if target_link:
                                with CS(REF_POS):
                                    CS.store(m_ast.ref_view(
                                        ((m_ast.ast_id,),),
                                        None,
                                        ast_staging_name,
                                        ast_staging_type,
                                        (
                                            ((m_ast.ast_id, None),),
                                            (
                                                (
                                                    ((m_ast.ast_id, m_ast_container.ast_id, 1),),
                                                    (None, ("rank",), m_ast.type_id, m_ast.ast_id),
                                                ),
                                            ),
                                            tuple(target_link),
                                        ),
                                    ))
                                    ast_id_route = CS.get_route_parse()
                                    self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                                    typesegment.ref_type = TSRef.Route_Ref
                                    typesegment.ref = ast_id_route
                                attrs = getattr(self, "attributes", ())
                                for idx, (a_name, a_val) in enumerate(attrs):
                                    with CS(REF_POS):
                                        CS.store(m_ast_attribute.set(self.ast_ref, idx, str(a_name)[:64], str(a_val)[:255]))
                            else:
                                attrs = getattr(self, "attributes", ())
                                flat_attrs = [val for idx, (a_name, a_val) in enumerate(attrs) for val in (None, idx, str(a_name)[:64], str(a_val)[:255])]
                                with CS(REF_POS):
                                    if attrs:
                                        fn_joins = ((m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),)
                                        fn_data = [None, ast_staging_name, ast_staging_type, *flat_attrs]
                                    else:
                                        fn_joins = ((m_ast.ast_id,),)
                                        fn_data = [None, ast_staging_name, ast_staging_type]
                                    CS.store(m_ast.view(fn_joins, *fn_data))
                                    ast_id_route = CS.get_route_parse()
                                    self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                                    typesegment.ref_type = TSRef.Route_Ref
                                    typesegment.ref = ast_id_route
                        self.type_id = ast_staging_type

                        has_var = any(
                            token.type == 0 for ts in final_type for token in ts.content
                        )
                        if safe_item_name and hasattr(CS, "symbol_dict") and getattr(self.cursor, "kind", None) == cc.CursorKind.FIELD_DECL and item.type == ASTT.C_functionproto:
                            # A function-pointer field (`int (*open)(int);`) is a member name
                            CS.symbol_dict[(safe_item_name, ASTT.C_MemberRefExpr)] = ast_id_route[1]
                        elif safe_item_name and hasattr(CS, "symbol_dict"):
                            CS.symbol_dict[(safe_item_name, decl_type)] = ast_id_route[1]
                            CS.symbol_dict[(safe_item_name, item.type)] = ast_id_route[1]
                            if ast_staging_name != safe_item_name:
                                CS.symbol_dict[(ast_staging_name, ast_staging_type)] = ast_id_route[1]
                                CS.symbol_dict[(ast_staging_name, decl_type)] = ast_id_route[1]

                        if create_tag and is_typedef_def and decl_type in (ASTT.C_structdecl, ASTT.C_uniondecl, ASTT.C_enumdecl):
                            self._queue_typedef_tag_defs(CS, item, safe_item_name, decl_type, ast_id_route)

                        if create_tag and not is_typedef_def:
                            if has_var and item.type != ASTT.C_functionproto:
                                declared_zone = next((z for z in self.zones if z.zone_type in (Zone_Type.Declared_Args, Zone_Type.Enum_Content)), None)
                                def_end_line = declared_zone.extent.line_pos[1] if declared_zone else self.extent.line_pos[1]
                                def_end_char = declared_zone.extent.char_pos[1] if declared_zone else self.extent.char_pos[1]
                                def_extent = Line(self.extent.line_pos[0], def_end_line, self.extent.char_pos[0], def_end_char)
                                with CS(REF_NO_REF):
                                    if G.OVERRIDE_FORCE_AST_DEBUG:
                                        self.ast_debug(CS, ast_id_route)
                                    def_tag_ref = self.tag(
                                        CS,
                                        ast_id_route,
                                        def_extent,
                                        ast_name=safe_item_name,
                                        ast_type=decl_type,
                                    )
                                if not (decl_type == ASTT.C_enumdecl and ("(unnamed at " in safe_item_name or "(anonymous at " in safe_item_name or not safe_item_name)):
                                    with CS(REF_POS):
                                        record_symbol_def(
                                            CS,
                                            def_tag_ref or getattr(self, "tag_ref", 0),
                                            self.ast_ref,
                                            safe_item_name,
                                            decl_type,
                                            resolve_linkage(self),
                                            def_extent.line_pos[0],
                                            def_extent.line_pos[1],
                                        )
                                if decl_type == ASTT.C_enumdecl:
                                    active_enum_tag = def_tag_ref or getattr(self, "tag_ref", 0)
                                    enum_zone = next((z for z in self.zones if z.zone_type == Zone_Type.Enum_Content), None)
                                    if enum_zone and active_enum_tag:
                                        for ch in enum_zone.children:
                                            ch_name = getattr(ch, "name", "")
                                            ch_ast_ref = getattr(ch, "ast_ref", None)
                                            ch_ext = getattr(ch, "extent", self.extent)
                                            if ch_name and ch_ast_ref is not None:
                                                safe_ch_name = str(ch_name)[:255]
                                                with CS(REF_POS):
                                                    record_symbol_def(
                                                        CS,
                                                        active_enum_tag,
                                                        ch_ast_ref,
                                                        safe_ch_name,
                                                        int(ASTT.C_enumequal),
                                                        resolve_linkage(self),
                                                        ch_ext.line_pos[0],
                                                        ch_ext.line_pos[1],
                                                    )
                            else:
                                with CS(REF_NO_REF):
                                    if G.OVERRIDE_FORCE_AST_DEBUG:
                                        self.ast_debug(CS, ast_id_route)
                                    tag_ref = self.tag(
                                        CS,
                                        ast_id_route,
                                        self.extent,
                                        ast_name=ast_staging_name,
                                        ast_type=ast_staging_type,
                                    )
                                is_percpu = safe_item_name.startswith("DEFINE_PER_CPU") or safe_item_name.startswith("DECLARE_PER_CPU")
                                is_lock = safe_item_name in _VAR_DECL_MACROS
                                is_trace = safe_item_name in _TRACE_MACROS
                                if (
                                    decl_type in (ASTT.C_structdecl, ASTT.C_uniondecl, ASTT.C_enumdecl)
                                    or is_percpu
                                    or is_lock
                                    or is_trace
                                    or (item.type == ASTT.C_functionproto and (compound_stmt_link or is_func_decl))
                                ):
                                    if not (decl_type == ASTT.C_enumdecl and ("(unnamed at " in safe_item_name or "(anonymous at " in safe_item_name or not safe_item_name)):
                                        if is_percpu or is_lock:
                                            p_var = ""
                                            if self.cursor is not None:
                                                for kid in self.cursor.get_children():
                                                    sp = safe_cursor_spelling(kid)
                                                    if sp and sp != safe_item_name:
                                                        p_var = sp
                                                        break
                                            if not p_var and hasattr(self, "zones") and self.zones:
                                                target_children = getattr(self.zones[0], "children", ())
                                                if is_percpu and len(target_children) > 1:
                                                    target_children = target_children[1:]
                                                for ch in target_children:
                                                    ch_n = getattr(ch, "name", "")
                                                    if not ch_n and getattr(ch, "typedata", None):
                                                        for ts in ch.typedata:
                                                            for tok in ts.content:
                                                                if tok.code and tok.code != safe_item_name and tok.code not in _NON_NAME_TOKENS:
                                                                    ch_n = tok.code
                                                                    break
                                                            if ch_n:
                                                                break
                                                    if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                                                        for tok in ch.content.content:
                                                            if tok.code and tok.code != safe_item_name and tok.code not in _NON_NAME_TOKENS:
                                                                ch_n = tok.code
                                                                break
                                                    if ch_n and ch_n != safe_item_name:
                                                        p_var = ch_n
                                                        break
                                            if p_var:
                                                v_type = getattr(ASTT, "C_PerCpuVarDef", ASTT.C_MacroVarDef) if is_percpu else getattr(ASTT, "C_MacroVarDef", ASTT.C_Compound)
                                                with CS(REF_POS):
                                                    record_symbol_def(
                                                        CS,
                                                        tag_ref or getattr(self, "tag_ref", 0),
                                                        self.ast_ref,
                                                        str(p_var)[:255],
                                                        int(v_type),
                                                        int(SymbolLinkage.MacroOrKernelDef),
                                                        self.extent.line_pos[0],
                                                        self.extent.line_pos[1],
                                                    )
                                                if hasattr(CS, "symbol_dict"):
                                                    pos_idx = ast_id_route[-1]
                                                    CS.symbol_dict[(str(p_var)[:255], int(v_type))] = pos_idx
                                                    CS.symbol_dict[(str(p_var)[:255], int(ASTT.C_DeclRefExpr))] = pos_idx
                                        elif is_trace:
                                            p_tp = ""
                                            target_idx = 1 if safe_item_name in _TRACE_MACROS_ARG1 else 0
                                            if hasattr(self, "zones") and self.zones and len(self.zones[0].children) > target_idx:
                                                ch = self.zones[0].children[target_idx]
                                                ch_n = getattr(ch, "name", "")
                                                if not ch_n and getattr(ch, "typedata", None):
                                                    for ts in ch.typedata:
                                                        for tok in ts.content:
                                                            if tok.code and tok.code != safe_item_name:
                                                                ch_n = tok.code
                                                                break
                                                        if ch_n:
                                                            break
                                                if not ch_n and getattr(ch, "content", None) and getattr(ch.content, "content", None):
                                                    for tok in ch.content.content:
                                                        if tok.code and tok.code != safe_item_name:
                                                            ch_n = tok.code
                                                            break
                                                if ch_n and ch_n != safe_item_name:
                                                    p_tp = ch_n
                                            if p_tp:
                                                tp_type = getattr(ASTT, "C_TracepointDef", ASTT.C_Compound)
                                                with CS(REF_POS):
                                                    record_symbol_def(
                                                        CS,
                                                        tag_ref or getattr(self, "tag_ref", 0),
                                                        self.ast_ref,
                                                        str(p_tp)[:255],
                                                        int(tp_type),
                                                        int(SymbolLinkage.MacroOrKernelDef),
                                                        self.extent.line_pos[0],
                                                        self.extent.line_pos[1],
                                                    )
                                                if hasattr(CS, "symbol_dict"):
                                                    pos_idx = ast_id_route[-1]
                                                    CS.symbol_dict[(str(p_tp)[:255], int(tp_type))] = pos_idx
                                                    CS.symbol_dict[(str(p_tp)[:255], int(ASTT.C_DeclRefExpr))] = pos_idx
                                        elif is_syscall and ast_staging_name:
                                            with CS(REF_POS):
                                                record_symbol_def(
                                                    CS,
                                                    tag_ref or getattr(self, "tag_ref", 0),
                                                    self.ast_ref,
                                                    str(ast_staging_name)[:255],
                                                    int(ASTT.C_SyscallDef),
                                                    int(SymbolLinkage.MacroOrKernelDef),
                                                    self.extent.line_pos[0],
                                                    self.extent.line_pos[1],
                                                )
                                            if hasattr(CS, "symbol_dict"):
                                                pos_idx = ast_id_route[-1]
                                                CS.symbol_dict[(str(ast_staging_name)[:255], int(ASTT.C_SyscallDef))] = pos_idx
                                                CS.symbol_dict[(str(ast_staging_name)[:255], int(ASTT.C_functionprotodecl))] = pos_idx
                                        elif safe_item_name not in _KNOWN_MACRO_FUNCS and not is_typedef_def:
                                            with CS(REF_POS):
                                                record_symbol_def(
                                                    CS,
                                                    tag_ref or getattr(self, "tag_ref", 0),
                                                    self.ast_ref,
                                                    safe_item_name,
                                                    decl_type,
                                                    resolve_linkage(self),
                                                    self.extent.line_pos[0],
                                                    self.extent.line_pos[1],
                                                )
                                    if decl_type == ASTT.C_enumdecl:
                                        active_enum_tag = tag_ref or getattr(self, "tag_ref", 0)
                                        enum_zone = next((z for z in self.zones if z.zone_type == Zone_Type.Enum_Content), None)
                                        if enum_zone and active_enum_tag:
                                            for ch in enum_zone.children:
                                                ch_name = getattr(ch, "name", "")
                                                ch_ast_ref = getattr(ch, "ast_ref", None)
                                                ch_ext = getattr(ch, "extent", self.extent)
                                                if ch_name and ch_ast_ref is not None:
                                                    safe_ch_name = str(ch_name)[:255]
                                                    with CS(REF_POS):
                                                        record_symbol_def(
                                                            CS,
                                                            active_enum_tag,
                                                            ch_ast_ref,
                                                            safe_ch_name,
                                                            int(ASTT.C_enumequal),
                                                            resolve_linkage(self),
                                                            ch_ext.line_pos[0],
                                                            ch_ext.line_pos[1],
                                                        )
                                elif item.type == ASTT.C_functionproto and not compound_stmt_link and not is_typedef_def and not is_trace:
                                    with CS(REF_POS):
                                        record_symbol_ref(
                                            CS,
                                            tag_ref or getattr(self, "tag_ref", 0),
                                            self.ast_ref,
                                            get_target_fnid_for_cursor(CS, getattr(self, "cursor", None)),
                                            int(SymbolRole.Declaration),
                                            self.extent.line_pos[0],
                                            self.extent.char_pos[0],
                                        )
                                elif decl_type in (ASTT.C_struct, ASTT.C_union, ASTT.C_enum) and not has_var and not declared_args_link and not enum_content_link:
                                    with CS(REF_POS):
                                        record_symbol_ref(
                                            CS,
                                            tag_ref or getattr(self, "tag_ref", 0),
                                            self.ast_ref,
                                            get_target_fnid_for_cursor(CS, getattr(self, "cursor", None)),
                                            int(SymbolRole.Declaration),
                                            self.extent.line_pos[0],
                                            self.extent.char_pos[0],
                                        )

        # 4. Insert Variable / Declarator ASTs into ChangeSet
        if self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.FIELD_DECL:
            if not hasattr(self, "attributes"):
                self.attributes = []
            try:
                offset_bits = self.cursor.get_field_offsetof()
                if offset_bits >= 0:
                    self.attributes.append(("offset_bits", str(offset_bits)))
            except Exception:
                pass
            try:
                cur_t = getattr(self.cursor, "type", None)
                if cur_t is not None:
                    sz = cur_t.get_size()
                    if sz >= 0:
                        self.attributes.append(("size_bytes", str(sz)))
                    spelling = getattr(cur_t, "spelling", None)
                    if spelling:
                        clean_spelling = re.sub(r"\((?:unnamed|anonymous)[^)]*at [^)]+\)", "(anonymous)", spelling)
                        self.attributes.append(("type_str", str(clean_spelling)[:255]))
            except Exception:
                pass
            bf_width = 0
            try:
                bf_width = self.cursor.get_bitfield_width()
            except Exception:
                pass
            if not bf_width and getattr(self, "bitfield_width", ""):
                try:
                    bf_width = int(self.bitfield_width)
                except Exception:
                    pass
            if bf_width > 0 or getattr(self, "bitfield_width", ""):
                width_str = str(bf_width if bf_width > 0 else self.bitfield_width)
                if ("bitfield_width", width_str) not in self.attributes:
                    self.attributes.append(("bitfield_width", width_str))

        for final_type in final_types:
            if not final_type:
                continue

            has_var = any(token.type == 0 for ts in final_type for token in ts.content)
            is_type_def = any(
                any(it.type in _DEF_TYPES for it in ts.content) for ts in final_type
            )
            is_func_decl = (
                self.cursor is not None
                and getattr(self.cursor, "kind", None) in {cc.CursorKind.FUNCTION_DECL, cc.CursorKind.CXX_METHOD}
            )
            is_param = self.end_mode == End_Mode.Comma or (
                self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.PARM_DECL
            )
            is_typedef_def = (
                (self.storage_class is not None and self.storage_class.type == ASTT.C_SCtypedef)
                or (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL)
            )
            if not is_param and (
                is_func_decl
                or (any(any(it.type == ASTT.C_functionproto for it in ts.content) for ts in final_type) and not is_typedef_def)
                or (is_type_def and not has_var and not is_typedef_def)
            ):
                continue

            cs_inserter = []
            name = ""

            for typesegment in final_type:
                typesegment.generate_ast(CS)

            for typesegment in final_type:
                for item in typesegment.content:
                    if item.type == 0 or item.type == ASTT.Undefined:
                        name = item.code

            type_segments = [
                ts
                for ts in final_type
                if ts.cqual != CQual.Empty
                or ts.ref_type != TSRef.No_Ref
                or any(item.type != 0 and item.type != ASTT.Undefined for item in ts.content)
            ]

            if self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.FIELD_DECL:
                bf_width = 0
                try:
                    bf_width = self.cursor.get_bitfield_width()
                except Exception:
                    pass
                if not bf_width and getattr(self, "bitfield_width", ""):
                    try:
                        bf_width = int(self.bitfield_width)
                    except Exception:
                        pass
                if bf_width > 0 or getattr(self, "bitfield_width", ""):
                    width_str = str(bf_width if bf_width > 0 else self.bitfield_width)
                    bf_ts = TypeSegment()
                    bf_ts.type_id = ASTT.C_Bitfield
                    tok = TypeToken(None, ASTT.C_Bitfield)
                    tok.code = width_str
                    bf_ts.content.append(tok)
                    type_segments.append(bf_ts)

            for i, typesegment in enumerate(type_segments):
                t_id = typesegment.type_id
                if t_id is None:
                    if typesegment.ref_type == TSRef.Route_Ref and not typesegment.content:
                        t_id = ASTT.C_Compound
                    elif typesegment.content:
                        t_id = typesegment.content[0].type
                    else:
                        t_id = 0

                if typesegment.ref_type == TSRef.Route_Ref:
                    ref_ast_id = CS.ref(m_ast.ast_id, *typesegment.ref)
                elif typesegment.ref_type == TSRef.AST_Ref:
                    ref_ast_id = typesegment.ref
                else:
                    ref_ast_id = typesegment.ref_ast_id if typesegment.ref_ast_id is not None else 0

                cs_inserter.extend((None, i, t_id, ref_ast_id))

            if not name:
                cur_spelling = safe_cursor_spelling(self.cursor) if self.cursor is not None else ""
                name = cur_spelling if (is_param and cur_spelling) else (self.name if not (is_param and not has_var) else "")
            safe_name = str(name)[:255]

            is_typedef_def = (
                (self.storage_class is not None and self.storage_class.type == ASTT.C_SCtypedef)
                or (self.cursor is not None and getattr(self.cursor, "kind", None) == cc.CursorKind.TYPEDEF_DECL)
            )

            if is_typedef_def:
                main_t_id = ASTT.C_SCtypedef
            elif getattr(self.cursor, "kind", None) == cc.CursorKind.ENUM_CONSTANT_DECL:
                main_t_id = ASTT.C_enumequal
            elif type_segments:
                if len(type_segments) == 1:
                    main_t_id = type_segments[0].type_id
                    if main_t_id is None:
                        if type_segments[0].content:
                            main_t_id = type_segments[0].content[0].type
                        else:
                            main_t_id = ASTT.C_Compound
                else:
                    main_t_id = ASTT.C_Compound
            else:
                main_t_id = ASTT.C_enumequal if getattr(self.cursor, "kind", None) == cc.CursorKind.ENUM_CONSTANT_DECL else ASTT.C_Compound

            self.type_id = main_t_id

            if type_segments:
                # Invariant E: Simple primitive struct members generate NO m_ast_container records (never for typedefs)
                is_simple_type = (
                    not is_typedef_def
                    and len(type_segments) == 1
                    and type_segments[0].ref_type == TSRef.No_Ref
                    and type_segments[0].cqual == CQual.Empty
                    and main_t_id != ASTT.C_Compound
                    and main_t_id != 0
                    and not getattr(self, "in_bitfield", False)
                    and not getattr(self, "bitfield_width", "")
                )

                if initializer_ref is not None:
                    init_priority = len(type_segments)
                    cs_inserter.extend((None, init_priority, int(ASTT.C_InitListExpr), initializer_ref))
                    total_containers = len(type_segments) + 1
                else:
                    total_containers = len(type_segments)

                attrs = getattr(self, "attributes", ())
                flat_attrs = [val for idx, (a_name, a_val) in enumerate(attrs) for val in (None, idx, str(a_name)[:64], str(a_val)[:255])]

                if is_simple_type and initializer_ref is None:
                    if attrs:
                        joins = ((m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),)
                        data = [None, safe_name, main_t_id, *flat_attrs]
                    else:
                        joins = ((m_ast.ast_id,),)
                        data = [None, safe_name, main_t_id]
                    with CS(REF_POS):
                        CS.store(m_ast.view(joins, *data))
                        ast_id_route = CS.get_route_parse()
                        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                else:
                    if attrs:
                        joins = (
                            (m_ast.ast_id, m_ast_container.ast_id, total_containers),
                            (m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),
                        )
                        data = [None, safe_name, main_t_id, *cs_inserter, *flat_attrs]
                    else:
                        joins = ((m_ast.ast_id, m_ast_container.ast_id, total_containers),)
                        data = [None, safe_name, main_t_id, *cs_inserter]
                    with CS(REF_POS):
                        CS.store(m_ast.view(joins, *data))
                        ast_id_route = CS.get_route_parse()
                        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
            else:
                main_t_id = ASTT.C_SCtypedef if is_typedef_def else (ASTT.C_enumequal if getattr(self.cursor, "kind", None) == cc.CursorKind.ENUM_CONSTANT_DECL else ASTT.C_Compound)
                attrs = getattr(self, "attributes", ())
                flat_attrs = [val for idx, (a_name, a_val) in enumerate(attrs) for val in (None, idx, str(a_name)[:64], str(a_val)[:255])]
                if initializer_ref is not None:
                    cs_inserter = [None, 0, int(ASTT.C_InitListExpr), initializer_ref]
                    if attrs:
                        joins = (
                            (m_ast.ast_id, m_ast_container.ast_id, 1),
                            (m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),
                        )
                        data = [None, safe_name, main_t_id, *cs_inserter, *flat_attrs]
                    else:
                        joins = ((m_ast.ast_id, m_ast_container.ast_id, 1),)
                        data = [None, safe_name, main_t_id, *cs_inserter]
                    with CS(REF_POS):
                        CS.store(m_ast.view(joins, *data))
                        ast_id_route = CS.get_route_parse()
                        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)
                else:
                    if attrs:
                        joins = ((m_ast.ast_id, m_ast_attribute.ast_id, len(attrs)),)
                        data = [None, safe_name, main_t_id, *flat_attrs]
                    else:
                        joins = ((m_ast.ast_id,),)
                        data = [None, safe_name, main_t_id]
                    with CS(REF_POS):
                        CS.store(m_ast.view(joins, *data))
                        ast_id_route = CS.get_route_parse()
                        self.ast_ref = CS.ref(m_ast.ast_id, *ast_id_route)

            is_demoted_macro = (
                getattr(self, "name", "") in _KNOWN_MACRO_FUNCS
                and getattr(self, "name", "") not in _VAR_DECL_MACROS
                and getattr(self, "name", "") not in _TRACE_MACROS
                and getattr(self, "name", "") not in _MODULE_PARAM_MACROS
                and getattr(self, "name", "") not in _ASM_ENTRY_MACROS
                and getattr(self, "name", "") not in _PERCPU_MACROS
                and getattr(self, "name", "") not in _INITCALL_MACROS
                and getattr(self, "name", "") not in _EXPORT_MACROS
            )

            if safe_name and hasattr(CS, "symbol_dict") and not is_demoted_macro and getattr(self.cursor, "kind", None) == cc.CursorKind.FIELD_DECL:
                # A field is a member name: it answers member references only (`resolve_cursor_type_ast()`)
                CS.symbol_dict[(safe_name, ASTT.C_MemberRefExpr)] = ast_id_route[-1]
            elif safe_name and hasattr(CS, "symbol_dict") and not is_demoted_macro:
                pos_idx = ast_id_route[-1]
                CS.symbol_dict[(safe_name, main_t_id)] = pos_idx
                CS.symbol_dict[(safe_name, ASTT.C_DeclRefExpr)] = pos_idx
                if is_typedef_def:
                    CS.symbol_dict[(safe_name, ASTT.C_SCtypedef)] = pos_idx
                if getattr(self.cursor, "kind", None) == cc.CursorKind.ENUM_CONSTANT_DECL:
                    CS.symbol_dict[(safe_name, ASTT.C_enumequal)] = pos_idx

            tag_ref = None
            if create_tag:
                is_co_decl = is_type_def and any(z.zone_type in (Zone_Type.Declared_Args, Zone_Type.Enum_Content) for z in self.zones)
                if is_co_decl:
                    declared_zone = next((z for z in self.zones if z.zone_type in (Zone_Type.Declared_Args, Zone_Type.Enum_Content)), None)
                    v_start_l = declared_zone.extent.line_pos[1] if declared_zone else self.extent.line_pos[0]
                    v_start_c = (declared_zone.extent.char_pos[1] + 1) if declared_zone else self.extent.char_pos[0]
                    var_extent = Line(v_start_l, self.extent.line_pos[1], v_start_c, self.extent.char_pos[1])
                else:
                    var_extent = self.extent

                with CS(REF_NO_REF):
                    if G.OVERRIDE_FORCE_AST_DEBUG:
                        self.ast_debug(CS, ast_id_route)
                    tag_ref = self.tag(
                        CS,
                        ast_id_route,
                        var_extent,
                        ast_name=safe_name,
                        ast_type=main_t_id,
                    )
                # A declarator names an identifier: a literal split off as one (the `128` of
                # `extern DECLARE_BITMAP(map, 128);`) defines nothing
                if not is_param and safe_name and not is_demoted_macro and (safe_name[0].isalpha() or safe_name[0] == "_"):
                    with CS(REF_POS):
                        record_symbol_def(
                            CS,
                            tag_ref or getattr(self, "tag_ref", 0),
                            self.ast_ref,
                            safe_name,
                            main_t_id,
                            resolve_linkage(self),
                            var_extent.line_pos[0],
                            var_extent.line_pos[1],
                        )
                for ast_ref, d_name, d_type, d_linkage, d_line_s, d_line_e in self._typedef_tag_defs:
                    with CS(REF_POS):
                        record_symbol_def(CS, tag_ref or getattr(self, "tag_ref", 0), ast_ref, d_name, d_type, d_linkage, d_line_s, d_line_e)
                self._typedef_tag_defs = []
            else:
                var_extent = self.extent

            # Record TypeUsages across final_type
            for ts in final_type:
                if getattr(ts, "symbol_refs", None):
                    for sym_ref, s_line, s_col in ts.symbol_refs:
                        if create_tag and (tag_ref or getattr(self, "tag_ref", None)):
                            active_tag = tag_ref or getattr(self, "tag_ref", 0)
                            with CS(REF_POS):
                                record_symbol_ref(
                                    CS,
                                    active_tag,
                                    sym_ref,
                                    0,
                                    int(SymbolRole.TypeUsage),
                                    s_line,
                                    s_col,
                                )
                        elif hasattr(CS, "pending_symbol_refs"):
                            CS.pending_symbol_refs.append((sym_ref, int(SymbolRole.TypeUsage), s_line, s_col))
                elif is_type_def and hasattr(self, "ast_ref"):
                    # A function-pointer declarator (`int (*cb)(int)`, `typedef void (*fn_t)(void)`)
                    # owns its function type, and a pointer / qualifier segment (`* const`) names no type: neither
                    # is a use of a named type
                    if (ts.ref_type in (TSRef.Route_Ref, TSRef.AST_Ref) and ts.ref is not None
                            and not any(tok.type == ASTT.C_functionproto for tok in ts.content)
                            and any(tok.type in _NAMED_TYPE_TOKENS and tok.code not in _NON_NAME_TOKENS and tok.code != "typedef"
                                    for tok in ts.content)):
                        type_ast_ref = CS.ref(m_ast.ast_id, *ts.ref) if ts.ref_type == TSRef.Route_Ref else ts.ref
                        if create_tag and (tag_ref or getattr(self, "tag_ref", None)):
                            active_tag = tag_ref or getattr(self, "tag_ref", 0)
                            with CS(REF_POS):
                                record_symbol_ref(
                                    CS,
                                    active_tag,
                                    type_ast_ref,
                                    0,
                                    int(SymbolRole.TypeUsage),
                                    var_extent.line_pos[0],
                                    var_extent.char_pos[0],
                                )
                        elif hasattr(CS, "pending_symbol_refs"):
                            CS.pending_symbol_refs.append((type_ast_ref, int(SymbolRole.TypeUsage), var_extent.line_pos[0], var_extent.char_pos[0]))
                        break
def resolve_cppro_scopes(children: list[Any]) -> None:
    """Resolve preprocessor conditional branch bounds linking to terminating endif."""
    cpp_stack: list[list[Any]] = []
    for item in children:
        if isinstance(item, (CPPro_if, CPPro_ifdef, CPPro_ifndef)) and not isinstance(
            item, (CPPro_elif, CPPro_elifdef, CPPro_elifndef)
        ):
            cpp_stack.append([item])
        elif isinstance(item, (CPPro_elif, CPPro_elifdef, CPPro_elifndef)):
            if cpp_stack:
                prev_branch = cpp_stack[-1][-1]
                end_l = max(prev_branch.extent.line_pos[0], item.extent.line_pos[0] - 1)
                prev_branch.endif = Line(end_l, end_l)
                cpp_stack[-1].append(item)
        elif isinstance(item, CPPro_else):
            if cpp_stack:
                prev_branch = cpp_stack[-1][-1]
                end_l = max(prev_branch.extent.line_pos[0], item.extent.line_pos[0] - 1)
                prev_branch.endif = Line(end_l, end_l)
                cpp_stack[-1].append(item)
        elif isinstance(item, CPPro_endif):
            if cpp_stack:
                branches = cpp_stack.pop()
                for branch in branches:
                    if getattr(branch, "endif", None) is None or branch.endif.line_pos[0] == 0:
                        branch.endif = item.extent


class Zone:
    """Scope boundary manager for token dispatch, nested AST tracking, and spatial extents."""

    def __init__(
        self,
        zone_type: int = Zone_Type.Full_File,
        cursors_array: Any = None,
        tokens_array: Any = None,
    ) -> None:
        self.children: list[Ast] = []
        self.zone_type = zone_type
        self.extent = Line(0, 0)
        self.preset_extents: deque = deque()
        self.tokens_array = tokens_array
        self.paren_depth = 1 if zone_type == Zone_Type.Function_Args else 0
        self.brace_depth = 1 if zone_type in _BRACE_ZONE_TYPES else 0
        self.bracket_depth = 1 if zone_type == Zone_Type.Array_Content else 0
        self.completed = False
        self.ast_type = C_Type
        self.end_mode = End_Mode.Auto
        self.compound_stmt: Ast_CompoundStmt | None = None
        self.compound_ref: Any = None

        if cursors_array is None:
            cursors_array = ()

        if cursors_array and isinstance(cursors_array, (tuple, list)):
            def _get_cur_file_name(c: Any) -> str:
                f = getattr(c, "_file_name", None)
                if f is None:
                    file_obj = getattr(getattr(c, "extent", None), "start", None)
                    f_obj = getattr(file_obj, "file", None)
                    f = f_obj.name if f_obj else ""
                    c._file_name = f
                return f

            cur_file = None
            for c in cursors_array:
                fn = _get_cur_file_name(c)
                if fn:
                    cur_file = fn
                    break
            if cur_file:
                cursors_array = tuple(
                    c for c in cursors_array if not _get_cur_file_name(c) or _get_cur_file_name(c) == cur_file
                )

        if zone_type == Zone_Type.Compound_Stmt:
            self.compound_stmt = Ast_CompoundStmt(self.extent, end_mode=End_Mode.Extent)
            if cursors_array:
                self.compound_stmt.cursor = cursors_array[0]
            for cursor in cursors_array:
                self.extent.grow(get_cursor_line(cursor))
                try:
                    for child in cursor.get_children():
                        child_ext = Line(get_cursor_line(child))
                        if tokens_array is not None:
                            encapsulate_trailing_delimiter(tokens_array, child_ext)
                        if child_ext.line_pos[0] > 0:
                            self.preset_extents.append((child_ext, child))
                except Exception:
                    pass

        elif zone_type == Zone_Type.Full_File:
            pe_list = []
            for cursor in cursors_array:
                temp_ext = Line(get_cursor_line(cursor))
                if tokens_array is not None:
                    encapsulate_trailing_delimiter(tokens_array, temp_ext)
                if temp_ext.line_pos[0] > 0:
                    self.extent.grow(temp_ext)
                    pe_list.append((temp_ext, cursor))
            pe_list.sort(key=lambda item: (item[0].line_pos[0], item[0].char_pos[0], -item[0].line_pos[1], -item[0].char_pos[1]))
            self.preset_extents = deque(pe_list)

        elif zone_type == Zone_Type.Enum_Equal:
            for cursor in cursors_array:
                self.extent.grow(get_cursor_line(cursor))
            self.children.append(AST_Enum_Equal(self.extent))

        elif zone_type == Zone_Type.Initializer_Expr:
            for cursor in cursors_array:
                self.extent.grow(get_cursor_line(cursor))
            self.children.append(AST_Initializer(self.extent))

        elif zone_type == Zone_Type.Array_Content:
            for cursor in cursors_array:
                self.extent.grow(get_cursor_line(cursor))
            self.children.append(AST_Array(self.extent))

        else:
            for cursor in cursors_array:
                temp_ext = Line(get_cursor_line(cursor))
                if tokens_array is not None:
                    encapsulate_trailing_delimiter(tokens_array, temp_ext)
                self.extent.grow(temp_ext)
                self.preset_extents.append((temp_ext, cursor))

        if zone_type in (Zone_Type.Enum_Content, Zone_Type.Function_Args):
            self.end_mode = End_Mode.Comma

    def _create_child_node(self, cursor: Any, extent: Line) -> Ast:
        sp = safe_cursor_spelling(cursor)
        if self.zone_type in (Zone_Type.Function_Args, Zone_Type.Enum_Content):
            node = self.ast_type(extent, End_Mode.Comma, cursor=cursor)
            node.cursor = cursor
            node.tokens_array = self.tokens_array
            if sp:
                node.name = sp
            return node
        factory = _child_node_factories().get(getattr(cursor, "kind", None) if cursor is not None else None)
        if factory is not None:
            return factory(extent, cursor, sp)
        node = self.ast_type(extent, End_Mode.Extent, cursor=cursor)
        if sp:
            node.name = sp
        return node

    def check_exec(self, token: Any, cursor: Any, ast_kind: int) -> bool:
        """Check if token is part of this Zone and execute/absorb. Return True on exec."""
        if self.completed:
            return False

        tline = token.line
        tspelling = token.spelling_str

        # Macro Optimization: Zone_Type.Full_File fast child dispatch
        if self.zone_type == Zone_Type.Full_File and self.children:
            last_child = self.children[-1]
            if last_child.within_range(token, ast_kind):
                last_child.exec_filter(token, cursor, ast_kind)
                return True
            if ast_kind == AST_KIND.punctuation and tspelling == "*":
                last_child.extent.grow(tline)
                last_child.need_processing = True
                last_child.exec_filter(token, cursor, ast_kind)
                return True

        if ast_kind == AST_KIND.punctuation:
            last_ch = self.children[-1] if self.children else None
            ch_zones = last_ch.zones if last_ch else ()
            has_active_child_zones = bool(ch_zones and not ch_zones[-1].completed)
            child_paren = last_ch.paren_depth if last_ch else 0

            if self.zone_type == Zone_Type.Function_Args:
                if tspelling == "(":
                    if not (last_ch and last_ch.within_range(token, ast_kind)):
                        self.paren_depth += 1
                elif tspelling == ")":
                    if not has_active_child_zones and child_paren <= 0 and self.paren_depth <= 1:
                        self.paren_depth = 0
                        self.extent.grow(tline)
                        self.preset_extents.clear()
                        self.completed = True
                        if last_ch and last_ch.need_processing:
                            last_ch.need_processing = False
                        return True
                    elif not has_active_child_zones and child_paren <= 0:
                        self.paren_depth -= 1
            elif self.zone_type == Zone_Type.Enum_Content:
                if tspelling == "{":
                    if not (last_ch and last_ch.within_range(token, ast_kind)):
                        self.brace_depth += 1
                elif tspelling == "}":
                    if self.brace_depth <= 1:
                        self.brace_depth = 0
                        self.extent.grow(tline)
                        self.preset_extents.clear()
                        self.completed = True
                        if last_ch and last_ch.need_processing:
                            last_ch.need_processing = False
                        return True
                    else:
                        self.brace_depth -= 1
            elif self.zone_type in _BRACE_ZONE_TYPES:
                if tspelling == "}":
                    if not has_active_child_zones and self.brace_depth <= 1:
                        self.brace_depth = 0
                        self.extent.grow(tline)
                        self.preset_extents.clear()
                        self.completed = True
                        if last_ch and last_ch.need_processing:
                            last_ch.need_processing = False
                        return True
                    elif not has_active_child_zones:
                        self.brace_depth -= 1
            elif self.zone_type == Zone_Type.Array_Content:
                if tspelling == "[":
                    if not (last_ch and last_ch.within_range(token, ast_kind)):
                        self.bracket_depth += 1
                elif tspelling == "]":
                    if not has_active_child_zones and self.bracket_depth <= 1:
                        self.bracket_depth = 0
                        self.extent.grow(tline)
                        self.preset_extents.clear()
                        self.completed = True
                        if last_ch and last_ch.need_processing:
                            last_ch.need_processing = False
                        return True
                    elif not has_active_child_zones:
                        self.bracket_depth -= 1
            elif self.zone_type == Zone_Type.Initializer_Expr:
                if tspelling == "{":
                    self.brace_depth += 1
                elif tspelling == "}":
                    self.brace_depth = max(0, self.brace_depth - 1)
                elif tspelling == "(":
                    self.paren_depth += 1
                elif tspelling == ")":
                    self.paren_depth = max(0, self.paren_depth - 1)
                elif tspelling == "[":
                    self.bracket_depth += 1
                elif tspelling == "]":
                    self.bracket_depth = max(0, self.bracket_depth - 1)

        if self.children:
            last_child = self.children[-1]
            if last_child.within_range(token, ast_kind):
                last_child.exec_filter(token, cursor, ast_kind)
                return True
            if ast_kind == AST_KIND.punctuation:
                if tspelling == "*":
                    last_child.extent.grow(tline)
                    last_child.need_processing = True
                    last_child.exec_filter(token, cursor, ast_kind)
                    return True

        if ast_kind == AST_KIND.comment:
            self.children.append(Ast_Comment(tline, tspelling))
            return True

        if ast_kind == AST_KIND.punctuation:
            if self.zone_type == Zone_Type.Function_Args:
                if tspelling == "(":
                    self.paren_depth += 1
                elif tspelling == ")":
                    self.paren_depth -= 1
                    if self.paren_depth <= 0:
                        self.extent.grow(tline)
                        self.preset_extents.clear()
                        self.completed = True
                        if self.children and self.children[-1].need_processing:
                            self.children[-1].need_processing = False
                        return True
            elif self.zone_type == Zone_Type.Initializer_Expr:
                if tspelling == ";":
                    if self.brace_depth <= 0:
                        self.completed = True
                        self.preset_extents.clear()
                        return False
                elif tspelling == ",":
                    if self.brace_depth <= 0 and self.paren_depth <= 0 and self.bracket_depth <= 0:
                        self.completed = True
                        self.preset_extents.clear()
                        return False
            elif self.zone_type == Zone_Type.Enum_Equal:
                if tspelling in (",", "}"):
                    self.completed = True
                    self.preset_extents.clear()
            elif tspelling == "{":
                if self.zone_type not in _BRACE_ZONE_TYPES:
                    self.brace_depth += 1
            elif tspelling == "}":
                if self.zone_type not in _BRACE_ZONE_TYPES:
                    self.brace_depth -= 1
                elif self.brace_depth <= 0:
                    self.extent.grow(tline)
                    self.preset_extents.clear()
                    self.completed = True
                    if self.children:
                        self.children[-1].extent.grow(tline)
                    return True

        if (
            (not self.extent.is_inside(tline))
            and (self.zone_type != Zone_Type.Full_File)
            and (self.zone_type not in _BRACE_ZONE_TYPES)
            and (self.zone_type != Zone_Type.Function_Args)
        ):
            if not (self.children and self.children[-1].need_processing):
                if self.zone_type == Zone_Type.Initializer_Expr:
                    self.completed = True
                return False

        if self.zone_type in _BRACE_ZONE_TYPES or self.zone_type == Zone_Type.Function_Args:
            self.extent.grow(tline)

        if ast_kind == AST_KIND.punctuation:
            if tspelling in _PUNCT_IGNORED:
                if self.children:
                    self.children[-1].extent.grow(tline)
                return True

            if tspelling == "#":
                node = CPPro(tline)
                if cursor.kind == cc.CursorKind.INCLUSION_DIRECTIVE:
                    try:
                        inc_file = cursor.get_included_file()
                        if inc_file is not None and inc_file.name:
                            node.a_include = normalize_repo_path(inc_file.name, getattr(G, "CURRENT_PARSING_DIR", None))
                    except Exception:
                        pass
                self.children.append(node)
                return True
            if tspelling == "." and self.zone_type == Zone_Type.Full_File:
                self.children.append(Ast_ASM_Directive(tline, "."))
                return True

        # Check preset_extents
        if self.preset_extents:
            while (
                self.preset_extents
                and (
                    self.preset_extents[0][0]
                    if isinstance(self.preset_extents[0], tuple)
                    else self.preset_extents[0]
                ).line_pos[1]
                < tline.line_pos[0]
            ):
                self.preset_extents.popleft()

            for i, p_item in enumerate(self.preset_extents):
                p_extent = p_item[0] if isinstance(p_item, tuple) else p_item
                p_cursor = p_item[1] if isinstance(p_item, tuple) else cursor
                if p_extent.line_pos[0] > tline.line_pos[1]:
                    break
                if p_extent.is_inside(tline):
                    node = self._create_child_node(p_cursor, p_extent)
                    self.children.append(node)
                    self.children[-1].exec_filter(token, cursor, ast_kind)
                    del self.preset_extents[i]
                    return True

        # Check statement keywords
        if ast_kind == AST_KIND.keyword:
            match tspelling:
                case "if":
                    self.children.append(Ast_IfStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "return":
                    self.children.append(Ast_ReturnStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "while":
                    self.children.append(Ast_WhileStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "for":
                    self.children.append(Ast_ForStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "do":
                    self.children.append(Ast_DoStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "switch":
                    self.children.append(Ast_SwitchStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "case":
                    self.children.append(Ast_CaseStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "default":
                    self.children.append(Ast_DefaultStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "break":
                    self.children.append(Ast_BreakStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "continue":
                    self.children.append(Ast_ContinueStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "goto":
                    self.children.append(Ast_GotoStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "asm" | "__asm__" | "__asm":
                    self.children.append(Ast_AsmStmt(tline))
                    self.children[-1].exec_keyword(token, cursor)
                    return True
                case "_Static_assert" | "static_assert":
                    return True
                case "alignof" | "_Alignof" | "__alignof__" | "__alignof":
                    return True

        self.children.append(self.ast_type(tline, self.end_mode))
        self.children[-1].exec_filter(token, cursor, ast_kind)
        return True

    def gen_lined_dict(self) -> None:
        """Bypass dead line indexing to conserve memory and execution time."""
        pass

    def resolve_cppro_scopes(self) -> None:
        """Resolve preprocessor conditional branch bounds linking to terminating endif."""
        resolve_cppro_scopes(self.children)

    def extract(self, CS: Any, create_tags: bool = True) -> None:
        """Stage all child AST nodes into ChangeSet operations."""
        if self.zone_type == Zone_Type.Function_Args and len(self.children) == 1:
            ch = self.children[0]
            if isinstance(ch, C_Type):
                if ch.content:
                    ch.swap_out()
                is_void = any(
                    tok.type == ASTT.C_void
                    for ts in ch.typedata
                    for tok in ts.content
                ) and not ch.name
                if is_void:
                    return
        for item in self.children:
            if isinstance(item, (C_Type, AST_Initializer)):
                item.extract(CS, create_tag=create_tags)
            elif isinstance(item, CPPro):
                with CS(REF_NO_REF):
                    try:
                        item.extract(CS, create_tag=create_tags)
                    except TypeError:
                        item.extract(CS)
            else:
                with CS(REF_NO_REF):
                    try:
                        item.extract(CS, create_tag=create_tags)
                    except TypeError:
                        item.extract(CS)

        if self.zone_type == Zone_Type.Initializer_Expr:
            for item in self.children:
                if isinstance(item, AST_Initializer) and getattr(item, "ast_ref", None) is not None:
                    self.initializer_ref = item.ast_ref
                    break

        if self.zone_type == Zone_Type.Compound_Stmt and self.compound_stmt is not None:
            self.compound_stmt.extent = Line(self.extent)
            if self.compound_stmt.cursor is not None:
                collect_cursor_used_types(self.compound_stmt.cursor, self.compound_stmt.used_types)

            container_items = []
            stmt_priority = 1
            for child in self.children:
                c_ref = getattr(child, "ast_ref", None)
                c_type = getattr(child, "type_id", getattr(child, "ast_type", ASTT.C_CompoundStmt))
                if c_type == 0 or c_type == ASTT.Undefined:
                    c_type = getattr(child, "ast_type", ASTT.C_CompoundStmt)
                    if c_type == 0 or c_type == ASTT.Undefined:
                        c_type = ASTT.C_CompoundStmt
                if c_ref is not None:
                    container_items.append((stmt_priority, int(c_type), c_ref))
                    stmt_priority += 1

            for t_name in sorted(self.compound_stmt.used_types):
                safe_t = str(t_name)[:255]
                with CS(REF_POS):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, safe_t, ASTT.C_structnotbind))
                    type_route = CS.get_route_parse()
                    type_ast_ref = CS.ref(m_ast.ast_id, *type_route)
                container_items.append((stmt_priority, int(ASTT.C_TypeRef), type_ast_ref))
                stmt_priority += 1

            total_containers = len(container_items)
            if total_containers == 0:
                with CS(REF_POS):
                    CS.store(m_ast.view(((m_ast.ast_id,),), None, "{}", ASTT.C_CompoundStmt))
                    ast_id_route = CS.get_route_parse()
            else:
                container_args = []
                for priority, t_code, ref_ast_id in container_items:
                    container_args.extend((None, priority, t_code, ref_ast_id))
                with CS(REF_POS):
                    CS.store(m_ast.view(
                        ((m_ast.ast_id, m_ast_container.ast_id, total_containers),),
                        None,
                        "{}",
                        ASTT.C_CompoundStmt,
                        *container_args,
                    ))
                    ast_id_route = CS.get_route_parse()

            self.compound_ref = CS.ref(m_ast.ast_id, *ast_id_route)
            self.compound_stmt.ast_ref = self.compound_ref
            if create_tags:
                with CS(REF_NO_REF):
                    if G.OVERRIDE_FORCE_AST_DEBUG:
                        self.compound_stmt.ast_debug(CS, ast_id_route)
                    self.compound_stmt.tag(CS, ast_id_route, self.extent, ast_name="{}", ast_type=ASTT.C_CompoundStmt)


class SemanticPartitioner:
    """Partitions tokens and annotated cursors into structured AST trees."""

    def __init__(self, token_stream: Any, rawfile: tuple[str, ...]) -> None:
        self.stream = token_stream
        self.rawfile = rawfile
        parsed_tu = getattr(token_stream, "parsed_tu", None)
        fullfilename = getattr(token_stream, "fullfilename", "")
        top_cursors = get_top_level_cursors(parsed_tu, fullfilename)
        self.main_zone = Zone(Zone_Type.Full_File, top_cursors, tokens_array=getattr(token_stream, "tokens_array", None))

    def process(self, CS: Any) -> Zone:
        check_exec = self.main_zone.check_exec
        tokens_array = self.stream.tokens_array
        cursors_array = self.stream.cursors_array

        for token, cursor in zip(tokens_array, cursors_array):
            check_exec(token, cursor, token.ast_kind)

        self.main_zone.gen_lined_dict()
        self.main_zone.resolve_cppro_scopes()
        return self.main_zone


def _first_token_spelling(cursor: Any) -> str:
    for t in cursor.get_tokens():
        return t.spelling
    return ""


def _named_node(cls: type) -> Callable[[Line, Any, str], Ast]:
    """Factory of a literal node named after its spelling (or its first token)."""
    def make(extent: Line, cursor: Any, sp: str) -> Ast:
        node = cls(extent, end_mode=End_Mode.Extent, cursor=cursor)
        name = sp or (_first_token_spelling(cursor) if cls is not Ast_StringLiteral and cursor is not None else "")
        if name:
            node.name = name
        return node
    return make


class Ast_CallStmt(Ast_CallExpr):
    """A call that is a statement of a compound statement (`Zone` child of `CALL_EXPR`): the `C_CallExpr` node and
    `SymbolRole.Call` reference of `Ast_CallExpr`, plus the references of the argument tokens (`_collect_expr_ref()`)."""

    def __init__(self, extent: Line, callee: str = "", end_mode: int = End_Mode.Extent, cursor: Any = None) -> None:
        super().__init__(extent, end_mode=end_mode, cursor=cursor)
        self.callee = callee
        self.call_exprs: list[Any] = []
        self.member_refs: list[Any] = []
        self.decl_refs: list[Any] = []
        self.macro_refs: list[Any] = []
        self.type_refs: list[Any] = []
        self._callee_seen = False

    def exec_identifier(self, token: Any, cursor: Any) -> None:
        if not self._callee_seen and token.spelling_str == self.callee:
            self._callee_seen = True  # the callee: the call's own reference (Ast_CallExpr.extract), at its token
            self.ref_extent = token.line  # (`p->ops->open(x)` calls at `open`, not at `p`)
            return
        _collect_expr_ref(self, token, cursor)

    def extract(self, CS: Any, create_tag: bool = False) -> None:
        super().extract(CS, create_tag=create_tag)
        _extract_expr_refs(self, CS)


def _unary_expr_node(extent: Line, cursor: Any, sp: str) -> Ast:
    """sizeof / alignof (`UNARY_EXPR`): alignof when the spelling or the first token says so."""
    if cursor is not None:
        if "alignof" in (safe_cursor_spelling(cursor) or "").lower():
            return Ast_AlignofExpr(extent, end_mode=End_Mode.Extent, cursor=cursor)
        if "alignof" in _first_token_spelling(cursor).lower():
            return Ast_AlignofExpr(extent, end_mode=End_Mode.Extent, cursor=cursor)
    return Ast_SizeofExpr(extent, end_mode=End_Mode.Extent, cursor=cursor)


_CHILD_NODE_FACTORIES: dict[Any, Callable[[Line, Any, str], Ast]] | None = None


def _child_node_factories() -> dict[Any, Callable[[Line, Any, str], Ast]]:
    """CursorKind -> child node factory for `Zone._create_child_node()` (built once; kinds the installed
    cindex lacks are skipped)."""
    global _CHILD_NODE_FACTORIES
    if _CHILD_NODE_FACTORIES is not None:
        return _CHILD_NODE_FACTORIES

    def plain(cls: type) -> Callable[[Line, Any, str], Ast]:
        return lambda extent, cursor, sp: cls(extent, end_mode=End_Mode.Extent, cursor=cursor)

    by_name: dict[str, Callable[[Line, Any, str], Ast]] = {
        "IF_STMT": plain(Ast_IfStmt),
        "SWITCH_STMT": plain(Ast_SwitchStmt),
        "CASE_STMT": plain(Ast_CaseStmt),
        "DEFAULT_STMT": plain(Ast_DefaultStmt),
        "WHILE_STMT": plain(Ast_WhileStmt),
        "DO_STMT": plain(Ast_DoStmt),
        "FOR_STMT": plain(Ast_ForStmt),
        "RETURN_STMT": plain(Ast_ReturnStmt),
        "BREAK_STMT": plain(Ast_BreakStmt),
        "CONTINUE_STMT": plain(Ast_ContinueStmt),
        "GOTO_STMT": plain(Ast_GotoStmt),
        "LABEL_STMT": plain(Ast_LabelStmt),
        "CALL_EXPR": lambda extent, cursor, sp: Ast_CallStmt(extent, sp, end_mode=End_Mode.Extent, cursor=cursor),
        "MEMBER_REF_EXPR": plain(Ast_MemberRefExpr),
        "DECL_REF_EXPR": plain(Ast_DeclRefExpr),
        "MACRO_INSTANTIATION": lambda extent, cursor, sp: Ast_MacroRefExpr(extent, sp, end_mode=End_Mode.Extent, cursor=cursor),
        "BINARY_OPERATOR": plain(Ast_BinaryOperator),
        "UNARY_OPERATOR": plain(Ast_UnaryOperator),
        "COMPOUND_STMT": plain(Ast_CompoundStmt),
        "CSTYLE_CAST_EXPR": plain(Ast_CastExpr),
        "CONDITIONAL_OPERATOR": plain(Ast_ConditionalOperator),
        "ARRAY_SUBSCRIPT_EXPR": plain(Ast_ArraySubscriptExpr),
        "DESIGNATED_INIT_EXPR": plain(Ast_DesignatedInitExpr),
        "COMPOUND_ASSIGNMENT_OPERATOR": plain(Ast_CompoundAssignOperator),
        "COMPOUND_LITERAL_EXPR": plain(Ast_CompoundLiteralExpr),
        "INDIRECT_GOTO_STMT": plain(Ast_IndirectGotoStmt),
        "ADDR_LABEL_EXPR": plain(Ast_AddrLabelExpr),
        "NULL_STMT": plain(Ast_NullStmt),
        "PAREN_EXPR": plain(Ast_ParenExpr),
        "CXX_UNARY_EXPR": _unary_expr_node,
        "UNARY_EXPR": _unary_expr_node,
        "ATOMIC_EXPR": plain(Ast_AtomicExpr),
        "StmtExpr": plain(Ast_StmtExpr),
        "STMT_EXPR": plain(Ast_StmtExpr),
        "GENERIC_SELECTION_EXPR": plain(Ast_GenericSelectionExpr),
        "VA_ARG_EXPR": plain(Ast_VaArgExpr),
        "STATIC_ASSERT": plain(Ast_StaticAssert),
        "LABEL_REF": plain(Ast_LabelRef),
        "INTEGER_LITERAL": _named_node(Ast_IntegerLiteral),
        "FLOATING_LITERAL": _named_node(Ast_FloatingLiteral),
        "STRING_LITERAL": _named_node(Ast_StringLiteral),
        "CHARACTER_LITERAL": _named_node(Ast_CharacterLiteral),
    }
    table: dict[Any, Callable[[Line, Any, str], Ast]] = {
        kind: (lambda extent, cursor, sp: C_Type(extent, End_Mode.Extent, cursor=cursor))
        for kind in (cc.CursorKind.DECL_STMT, cc.CursorKind.VAR_DECL, cc.CursorKind.FIELD_DECL, cc.CursorKind.PARM_DECL)
    }
    for name, factory in by_name.items():
        kind = getattr(cc.CursorKind, name, None)
        if kind is not None:
            table.setdefault(kind, factory)
    # Every inline assembly statement kind (ASM_STMT, MS_ASM_STMT, ...)
    for kind in cc.CursorKind:
        if kind.name.endswith("ASM_STMT"):
            table.setdefault(kind, plain(Ast_AsmStmt))
    _CHILD_NODE_FACTORIES = table
    return table
