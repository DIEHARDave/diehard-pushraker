# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/noon92/pushraker
# SPDX-FileCopyrightText: Copyright (c) 2026 @noon92

"""Notification templates: stock Jinja, the language Klipper macros use,
sandboxed, with Klipper's values (printer.*), pushraker's (job, extruders,
event, machine) and a few filters of pushraker's own.

    {{ printer.extruder1.temperature|round(0) }}
    {% if job.queue.remaining %}...{% endif %}
    {# a comment #}

A missing value reads "n/a" and is false in an {% if %}. A line holding only
{% %} tags leaves nothing behind (no blank line from a false if); blank
lines written in the template stay.
"""

import ast
import functools
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, \
    Set, Tuple

import jinja2
import jinja2.compiler
from jinja2 import nodes
from jinja2.sandbox import SandboxedEnvironment
from jinja2.utils import Namespace

from . import templating as tp

# The names a template starts from
ROOTS = ("printer", "job", "extruders", "event", "machine", "pushraker")
MAX_OUTPUT = 20000          # characters: a runaway loop stops here
MAX_RANGE = 1000            # range() in a template (Jinja's own: 100000)
MAX_POWER = 100             # the largest exponent ** takes
# A template can come from a G-code file someone shared: nothing it does may
# hold up Moonraker or use up the printer's memory
RENDER_SECONDS = 1.5        # then the render stops itself
MAX_SIZE = 100000           # a string or list built: characters / items
MAX_ARG = 100000            # a number passed to a filter or method
MAX_BITS = 4096             # an integer computed (about 1200 digits)
MAX_WIDTH = 1000            # a width or precision in a format string


class NA(jinja2.ChainableUndefined):
    """A value that isn't there: reads "n/a", is false, compares false,
    and stays n/a through arithmetic and further attributes."""
    __slots__ = ()

    def __str__(self) -> str:
        return tp.NA

    def _same(self, *_a: Any, **_k: Any) -> "NA":
        return self

    def _false(self, *_a: Any) -> bool:
        return False

    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _same
    __truediv__ = __rtruediv__ = __floordiv__ = __rfloordiv__ = _same
    __mod__ = __rmod__ = __pow__ = __rpow__ = __neg__ = __pos__ = _same
    __lt__ = __le__ = __gt__ = __ge__ = _false
    __round__ = _same


def raw(value: Any) -> Any:
    """A View's value; None for n/a; anything else as is."""
    if isinstance(value, View):
        return value._value()
    if isinstance(value, jinja2.Undefined):
        return None
    return value


class View:
    """pushraker's values under a name (job, extruders): looked up when a
    template reads them, so a notification computes only what its template
    uses. A path can be a value and have values under it at once:
    {{ job.time.remaining }} and {{ job.time.remaining.blend }}."""
    __slots__ = ("_look", "_branch", "_items", "_path", "_name")

    def __init__(self, look: Callable[[List[str]], Any],
                 branch: Callable[[List[str]], bool],
                 items: Callable[[List[str]], Optional[list]],
                 path: List[str], name: str) -> None:
        self._look, self._branch, self._items = look, branch, items
        self._path, self._name = path, name

    def _value(self) -> Any:
        return self._look(self._path) if self._path else None

    def _child(self, key: str) -> Any:
        path = self._path + [key]
        name = f"{self._name}.{key}"
        if self._branch(path):
            return View(self._look, self._branch, self._items, path, name)
        value = self._look(path)
        if value is None:
            return NA(name=name)
        return value

    def __getattr__(self, key: str) -> Any:
        if key.startswith("_"):
            raise AttributeError(key)
        return self._child(key)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            seq = self._items(self._path)
            if seq is None:
                value = self._value()
                seq = value if isinstance(value, (list, tuple)) else None
            if seq is not None and -len(seq) <= key < len(seq):
                return seq[key]
            return NA(name=f"{self._name}[{key}]")
        return self._child(str(key))

    def __iter__(self) -> Iterator[Any]:
        seq = self._items(self._path)
        if seq is None:
            value = self._value()
            seq = value if isinstance(value, (list, tuple)) else []
        return iter(seq)

    def __len__(self) -> int:
        return len(list(self.__iter__()))

    def __bool__(self) -> bool:
        value = self._value()
        if isinstance(value, tp.Duration):
            return True         # 0m left is still something to say
        if value is None:
            return self._items(self._path) is not None and \
                bool(self._items(self._path))
        return bool(value)

    def __str__(self) -> str:
        return tp.fmt_value(self._value(), "")

    # Comparisons and arithmetic work on the value; n/a when there's none
    def _op(self, other: Any, fn: Callable[[Any, Any], Any],
            missing: Any) -> Any:
        a, b = self._value(), raw(other)
        if a is None or (b is None and not isinstance(other, (str,))
                         and other is not None):
            return missing
        try:
            return fn(a, b)
        except TypeError:
            return missing

    def __eq__(self, other: Any) -> bool:   # type: ignore[override]
        return self._value() == raw(other)

    def __ne__(self, other: Any) -> bool:   # type: ignore[override]
        return self._value() != raw(other)

    __hash__ = None  # type: ignore[assignment]

    def __lt__(self, o: Any) -> bool:
        return self._op(o, lambda a, b: a < b, False)

    def __le__(self, o: Any) -> bool:
        return self._op(o, lambda a, b: a <= b, False)

    def __gt__(self, o: Any) -> bool:
        return self._op(o, lambda a, b: a > b, False)

    def __ge__(self, o: Any) -> bool:
        return self._op(o, lambda a, b: a >= b, False)

    def __add__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a + b, NA(name=self._name))

    def __radd__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: b + a, NA(name=self._name))

    def __sub__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a - b, NA(name=self._name))

    def __rsub__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: b - a, NA(name=self._name))

    def __mul__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a * b, NA(name=self._name))

    __rmul__ = __mul__

    def __truediv__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a / b, NA(name=self._name))

    def __rtruediv__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: b / a, NA(name=self._name))

    def __floordiv__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a // b, NA(name=self._name))

    def __mod__(self, o: Any) -> Any:
        return self._op(o, lambda a, b: a % b, NA(name=self._name))

    def __neg__(self) -> Any:
        value = self._value()
        return -value if isinstance(value, (int, float)) else \
            NA(name=self._name)

    def __abs__(self) -> Any:
        value = self._value()
        return abs(value) if isinstance(value, (int, float)) else \
            NA(name=self._name)

    def __contains__(self, item: Any) -> bool:
        return raw(item) in list(self.__iter__())

    def __int__(self) -> int:
        return int(self._value() or 0)

    def __float__(self) -> float:
        return float(self._value() or 0.)

    def __round__(self, n: int = 0) -> Any:
        value = self._value()
        return round(value, n) if isinstance(value, (int, float)) else \
            NA(name=self._name)


# ---- filters: pushraker's own (Jinja's own work as in Klipper) --------------

def _duration(value: Any, pattern: str = "") -> str:
    """57h 22m, or a pattern of D/H/M: |duration("H:MM") -> 57:22."""
    return tp.fmt_value(raw(value), pattern)


def _clock(value: Any, pattern: str = "") -> str:
    """A clock time (an ETA): |clock("H:MM") -> 9:05, "+1d " tomorrow."""
    return tp.fmt_value(raw(value), pattern)


def _toolhead(value: Any, pattern: str = "Toolhead #") -> str:
    """A toolhead name (extruder1), or a list of them, by number from 1:
    |toolhead("T#") -> T2."""
    return tp.fmt_value(raw(value), pattern)


def _pct(value: Any, decimals: int = 0) -> str:
    """A 0-1 fraction as a percentage: 0.42 -> 42% (each, for a list)."""
    v = raw(value)
    if isinstance(v, (list, tuple)):
        return ", ".join(_pct(x, decimals) for x in v if x is not None)
    try:
        return f"{float(v) * 100.:.{int(decimals)}f}%"
    except (TypeError, ValueError):
        return tp.NA


def _plural(value: Any, one: str, many: str) -> str:
    """|plural("a pause", "pauses"): 1 -> a pause, 3 -> 3 pauses."""
    v = raw(value)
    try:
        n = int(v)
    except (TypeError, ValueError):
        return tp.NA
    return one if n == 1 else f"{n} {many}"


def _ordinal(value: Any) -> str:
    """2 -> 2nd."""
    v = raw(value)
    try:
        n = int(v)
    except (TypeError, ValueError):
        return tp.NA
    suffix = "th" if 10 <= n % 100 <= 20 else \
        {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _lines(value: Any) -> str:
    """A list, one item per line."""
    return tp.fmt_value(raw(value) if isinstance(value, View)
                        else list(value) if not isinstance(value, str)
                        else value, "line")


FILTERS = {"duration": _duration, "clock": _clock, "toolhead": _toolhead,
           "pct": _pct, "plural": _plural, "ordinal": _ordinal,
           "lines": _lines}


def _finalize(value: Any) -> Any:
    """How a value reads when printed: pushraker's formats (57h 22m, 220
    for 220.0, lists with commas); n/a for nothing."""
    if isinstance(value, (str, jinja2.Undefined, View)):
        return value
    return tp.fmt_value(value, "")


def _limit(text: str) -> jinja2.exceptions.SecurityError:
    return jinja2.exceptions.SecurityError(text)


def _sized(value: Any) -> Any:
    """A string, list or dict no longer than MAX_SIZE."""
    if isinstance(value, (str, list, tuple, dict, set)) and \
            len(value) > MAX_SIZE:
        raise _limit(f"a text or list is limited to {MAX_SIZE} "
                     "characters or items")
    if isinstance(value, int) and not isinstance(value, bool) and \
            value.bit_length() > MAX_BITS:
        raise _limit("a number is limited to about 1200 digits")
    return value


# What one template may make in all (characters and items of every new text
# and list), and how much the memory in use may grow meanwhile: each of them
# within MAX_SIZE, and all of them kept, they were gigabytes in seconds
BUILD_MAX = 20000000
GROWTH_MAX = 60 * 1024 * 1024
LINES_LOOK = 16             # template lines between two looks at the memory
_RUN = threading.local()


def _made(value: Any) -> Any:
    if isinstance(value, (str, list, tuple)) and len(value) >= 200:
        _RUN.built = getattr(_RUN, "built", 0) + len(value)
        if _RUN.built > BUILD_MAX:
            raise _limit(f"a template may build up to {BUILD_MAX // 1000000} "
                         "million characters and items in all (a loop that "
                         "adds too much?)")
    return value


def _memory() -> int:
    """This program's memory, in bytes (0: not known here)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        return 0


def _arg(value: Any) -> None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and abs(value) > MAX_ARG:
        raise _limit(f"a size given to a filter or method is limited to "
                     f"{MAX_ARG}")


# What makes its result as big as a number it's given
SIZE_METHODS = ("ljust", "rjust", "center", "zfill", "expandtabs")
SIZE_FILTERS = ("center", "indent", "tojson", "slice", "batch")


def _replace_ok(text: Any, old: Any, new: Any) -> None:
    if isinstance(text, str) and isinstance(old, str) and \
            isinstance(new, str):
        n = text.count(old) if old else len(text) + 1
        if len(text) + n * max(0, len(new) - len(old)) > MAX_SIZE:
            raise _limit(f"a text or list is limited to {MAX_SIZE} "
                         "characters or items")


def _join_ok(sep: Any, items: Any) -> None:
    if isinstance(items, (list, tuple)) and sum(
            len(i) if isinstance(i, str) else 1 for i in items) + \
            len(str(sep)) * len(items) > MAX_SIZE:
        raise _limit(f"a text or list is limited to {MAX_SIZE} "
                     "characters or items")


def _call_ok(obj: Any, args: List[Any], kwargs: List[Any]) -> None:
    """Only what can blow up is bounded: not every number passed."""
    name = getattr(obj, "__name__", "")
    owner = getattr(obj, "__self__", None)
    if isinstance(owner, str):
        if name in SIZE_METHODS:
            for v in args + kwargs:
                _arg(v)
        elif name == "replace" and len(args) >= 2:
            _replace_ok(owner, args[0], args[1])
        elif name == "join" and args:
            _join_ok(owner, args[0])
    elif isinstance(owner, (list, dict, set)) and args and \
            name in ("extend", "update"):
        try:
            more = len(args[0])
        except TypeError:
            return
        if len(owner) + more > MAX_SIZE:
            raise _limit(f"a text or list is limited to {MAX_SIZE} "
                         "characters or items")


# A width or precision in "%9999d" or "{:9999}"
RX_WIDTH = re.compile(r"(?:%[-+ #0]*|\{[^{}]*:[^{}]*?)(\d+)(?:\.(\d+))?|"
                      r"%[-+ #0]*\.(\d+)")


def _format_ok(text: Any) -> None:
    if not isinstance(text, str):
        return
    for m in RX_WIDTH.finditer(text):
        for g in m.groups():
            if g and int(g) > MAX_WIDTH:
                raise _limit(f"a width in a format is limited to {MAX_WIDTH}")


class _Namespace(Namespace):
    """namespace(): what a loop builds up in it stays within MAX_SIZE."""

    def __setitem__(self, name: str, value: Any) -> None:
        super().__setitem__(name, _sized(value))


class _CodeGenerator(jinja2.compiler.CodeGenerator):
    """Jinja's, with slices (t[1:]) and ~ counted: it writes both past the
    sandbox."""

    def visit_Getitem(self, node: Any, frame: Any) -> None:
        if not isinstance(node.arg, nodes.Slice):
            return super().visit_Getitem(node, frame)
        self.write("environment.made(")
        super().visit_Getitem(node, frame)
        self.write(")")

    def visit_Concat(self, node: Any, frame: Any) -> None:
        self.write("environment.made(")
        super().visit_Concat(node, frame)
        self.write(")")


class _Sandbox(SandboxedEnvironment):
    """Jinja's sandbox (no _attributes, no unsafe callables, str.format
    checked), with limits on what a template can make: range() up to
    MAX_RANGE, ** up to MAX_POWER, strings, lists and dicts up to MAX_SIZE
    (also as a template adds to them), integers up to MAX_BITS, sizes
    given to what pads or repeats up to MAX_ARG, format widths up to
    MAX_WIDTH. Other numbers passed to a call are free (a timestamp)."""
    intercepted_binops = frozenset(["**", "*", "%", "+"])
    code_generator_class = _CodeGenerator

    @staticmethod
    def made(value: Any) -> Any:
        return _made(_sized(value))

    def call_binop(self, context: Any, operator: str, left: Any,
                   right: Any) -> Any:
        a, b = raw(left), raw(right)
        if operator == "**":
            try:
                if abs(float(b)) > MAX_POWER:
                    raise _limit(f"** is limited to powers up to "
                                 f"{MAX_POWER}")
            except (TypeError, ValueError):
                pass
            if isinstance(a, int) and isinstance(b, int) and b > 0 and \
                    a.bit_length() * b > MAX_BITS:
                raise _limit("a number is limited to about 1200 digits")
            return _sized(a ** b)
        if operator == "*":
            for seq, n in ((a, b), (b, a)):
                if isinstance(seq, (str, list, tuple)) and \
                        isinstance(n, int) and len(seq) * n > MAX_SIZE:
                    raise _limit(f"a text or list is limited to {MAX_SIZE} "
                                 "characters or items")
            if isinstance(a, int) and isinstance(b, int) and \
                    a.bit_length() + b.bit_length() > MAX_BITS:
                raise _limit("a number is limited to about 1200 digits")
        if operator == "%" and isinstance(a, str):
            _format_ok(a)
        return _made(super().call_binop(context, operator, left, right))

    def call(__self, __context: Any, __obj: Any, *args: Any,
             **kwargs: Any) -> Any:
        _call_ok(__obj, [raw(v) for v in args],
                 [raw(v) for v in kwargs.values()])
        out = super().call(__context, __obj, *args, **kwargs)
        owner = getattr(__obj, "__self__", None)
        if isinstance(owner, (list, dict, set)):
            _sized(owner)       # what a loop adds to it
        return _made(_sized(out))

    def wrap_str_format(self, value: Any) -> Any:
        """"{:9999}".format(): its widths checked when it's read."""
        if getattr(value, "__name__", "") in ("format", "format_map"):
            _format_ok(getattr(value, "__self__", None))
        return super().wrap_str_format(value)


def _range(*args: int) -> range:
    r = range(*args)
    if len(r) > MAX_RANGE:
        raise jinja2.exceptions.SecurityError(
            f"range() is limited to {MAX_RANGE} items")
    return r


ENV = _Sandbox(undefined=NA, keep_trailing_newline=False,
               autoescape=False, finalize=_finalize)
ENV.globals["range"] = _range
ENV.globals["namespace"] = _Namespace
ENV.globals.pop("lipsum", None)


def _guarded(name: str, f: Callable[..., Any]) -> Callable[..., Any]:
    """A filter that can't blow up: the sizes of those that pad or split
    within MAX_ARG, what replace and join make within MAX_SIZE, a format
    string's widths within MAX_WIDTH."""
    skip = 2 if getattr(f, "jinja_pass_arg", None) else 1

    @functools.wraps(f)
    def run(*args: Any, **kwargs: Any) -> Any:
        rest = [raw(v) for v in args[skip:]]
        if name in SIZE_FILTERS:
            for v in rest + [raw(v) for v in kwargs.values()]:
                _arg(v)
        value = raw(args[skip - 1]) if len(args) >= skip else None
        if name == "format":
            _format_ok(value)
        elif name == "replace" and len(rest) >= 2:
            _replace_ok(str(value), rest[0], rest[1])
        elif name == "join":
            _join_ok(rest[0] if rest else kwargs.get("d", ""), value)
        return f(*args, **kwargs)
    return run

# A line holding only {% %} tags and {# #} comments (and spaces)
RX_TAG_LINE = re.compile(
    r"[ \t]*(?:(?:\{%(?:(?!%\}).)*%\}|\{#(?:(?!#\}).)*#\})[ \t]*)+")


RX_RAW = re.compile(r"\{%-?\s*raw\s*-?%\}")
RX_ENDRAW = re.compile(r"\{%-?\s*endraw\s*-?%\}")


def _tag_lines(text: str) -> str:
    """A line holding only tags leaves nothing behind: its spaces go and its
    line break moves into a comment (so error line numbers still match).
    Tags in a line with text keep the line as written."""
    lines = (text or "").split("\n")
    out = []
    in_raw = False
    for i, line in enumerate(lines):
        last = i == len(lines) - 1
        # {% raw %} ... {% endraw %}: kept exactly as written
        starts = [m.end() for m in RX_RAW.finditer(line)]
        ends = [m.end() for m in RX_ENDRAW.finditer(line)]
        if in_raw or starts:
            # A line of only {% raw %} / {% endraw %} leaves no blank line:
            # the tag takes the line break before / after it
            only = line.strip()
            if RX_RAW.fullmatch(only) and "{%-" not in only:
                line = only.replace("{%", "{%-", 1)
            elif RX_ENDRAW.fullmatch(only) and "-%}" not in only:
                line = only[:-2].rstrip() + " -%}"
            out.append(line + ("" if last else "\n"))
            opened = max(starts) if starts else -1
            closed = max(ends) if ends else -1
            in_raw = opened > closed if (starts or ends) else in_raw
            continue
        if RX_TAG_LINE.fullmatch(line):
            out.append(line.strip() + ("" if last else "{#\n#}"))
        else:
            out.append(line + ("" if last else "\n"))
    return "".join(out)
ENV.filters.update(FILTERS)
for _name in list(ENV.filters):
    ENV.filters[_name] = _guarded(_name, ENV.filters[_name])


class TemplateError(Exception):
    """A template that can't be read or run: the message says where."""


def compile_template(text: str) -> jinja2.Template:
    try:
        return ENV.from_string(_tag_lines(text))
    except jinja2.TemplateSyntaxError as e:
        raise TemplateError(f"line {e.lineno}: {e.message}") from None


_EXPORT_CALLS = ("add", "update", "discard")


def exports(text: str) -> Set[str]:
    """The names a template hands back when it runs (render_vars: what a
    notification then reads as its own topic, destinations...), whatever
    in it does the setting. Read off the program Jinja itself makes of the
    template: the same one a send runs, on whichever Jinja this is.
    Raises TemplateError for a text Jinja can't read, and where that
    program names them in a way not known here (so never a guess)."""
    try:
        tree = ast.parse(ENV.compile(_tag_lines(text), raw=True))
    except jinja2.TemplateSyntaxError as e:
        raise TemplateError(f"line {e.lineno}: {e.message}") from None
    except (RecursionError, MemoryError, SyntaxError, ValueError):
        raise TemplateError("too deeply nested to be checked") from None
    names: Set[str] = set()
    known: Set[int] = set()
    try:
        every = list(ast.walk(tree))
    except RecursionError:
        raise TemplateError("too deeply nested to be checked") from None
    for node in every:
        # context.exported_vars.add('a'), .update(('a', 'b')), .discard('a')
        f = node.func if isinstance(node, ast.Call) else None
        if not isinstance(f, ast.Attribute) or f.attr not in _EXPORT_CALLS \
                or not isinstance(f.value, ast.Attribute) \
                or f.value.attr != "exported_vars" \
                or node.keywords or len(node.args) != 1:
            continue
        arg = node.args[0]
        given = arg.elts if f.attr == "update" and isinstance(
            arg, (ast.Tuple, ast.List, ast.Set)) else [arg]
        if not all(isinstance(g, ast.Constant) and isinstance(g.value, str)
                   for g in given):
            continue
        known.add(id(f.value))
        if f.attr != "discard":
            names.update(g.value for g in given)
    for node in every:
        if (isinstance(node, ast.Attribute) and id(node) not in known
                and node.attr == "exported_vars") or (
                isinstance(node, ast.Name) and node.id == "exported_vars"):
            raise TemplateError("too deeply nested to be checked")
    return names


# A value still holding the # placeholder (job.filament#.name): the
# number is to be typed in. Not a # inside a filter's text (|toolhead('T#')).
RX_PLACEHOLDER = re.compile(r"(?<![\w'\"#])[a-z_]+\d*(?:\.\w+)*#[\w.]*")


def check(text: str) -> Optional[str]:
    """None, or what's wrong with a template (for the page and on save)."""
    try:
        compile_template(text)
    except TemplateError as e:
        return str(e)
    return None


def render(text: str, context: Dict[str, Any],
           seconds: float = RENDER_SECONDS) -> str:
    """The template's text. Raises TemplateError on a mistake."""
    return render_vars(text, context, seconds)[0]


class TemplateTimeout(TemplateError):
    """A template that ran past its time."""


def _deadline_tracer(deadline: float) -> Callable[..., Any]:
    """A trace function stopping the template's own code (its lines, not
    the Python it calls) once the deadline passes, or the memory in use
    has grown by GROWTH_MAX."""
    before, lines = _memory(), 0

    def line(frame: Any, event: str, _arg: Any) -> Any:
        nonlocal lines
        if event == "line" and time.monotonic() > deadline:
            raise TemplateTimeout(
                f"took longer than {RENDER_SECONDS:g} seconds (a loop "
                "that runs too long?)")
        lines += 1
        if before and lines % LINES_LOOK == 0 and \
                _memory() - before > GROWTH_MAX:
            raise _limit("the template takes too much memory (a loop that "
                         "adds too much?)")
        return line

    def call(frame: Any, event: str, _arg: Any) -> Any:
        if frame.f_code.co_filename == "<template>":
            return line
        return None
    return call


def _own(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _own(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_own(v) for v in value]
    return value


def whole_text(text: str) -> str:
    """Without the halves of characters that a file name in another encoding
    leaves (from an old .zip): no message can be made of one."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace").decode("utf-8")


def render_vars(text: str, context: Dict[str, Any],
                seconds: float = RENDER_SECONDS
                ) -> Tuple[str, Dict[str, Any]]:
    """The template's text, and the variables it set at its top level
    ({% set priority = "max" %}, also inside an if). Raises TemplateError
    on a mistake; TemplateTimeout when it runs past `seconds`."""
    tpl = compile_template(text)
    # A template can change lists and dicts: its own copy of the values
    ctx = tpl.new_context({k: _own(v) for k, v in context.items()})
    before = sys.gettrace()
    _RUN.built = 0
    sys.settrace(_deadline_tracer(time.monotonic() + seconds))
    try:
        out: List[str] = []
        size = 0
        try:
            for piece in tpl.root_render_func(ctx):
                out.append(piece)
                size += len(piece)
                if size > MAX_OUTPUT:
                    raise TemplateError(
                        f"longer than {MAX_OUTPUT} characters")
        except TemplateError:
            raise
        except Exception:
            # Jinja's own: the error as raised at the template's line
            tpl.environment.handle_exception()
        text = "".join(out)
    except TemplateError:
        raise
    except jinja2.TemplateError as e:
        line = _error_line(e)
        raise TemplateError(f"{line}{e}") from None
    except Exception as e:
        line = _error_line(e)
        raise TemplateError(f"{line}{type(e).__name__}: {e}") from None
    finally:
        sys.settrace(before)
    return whole_text(text.strip("\n")), {k: ctx.vars[k] for k in ctx.exported_vars
                               if k in ctx.vars}


def _error_line(e: BaseException) -> str:
    tb = e.__traceback__
    line = None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<template>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return f"line {line}: " if line else ""


def prune(value: Any) -> Any:
    """Data for a template: None values left out, so they read n/a, are
    false and take |default()."""
    if isinstance(value, dict):
        return {k: prune(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [prune(v) for v in value]
    return value


# ---- what a template reads --------------------------------------------------

def chains(text: str) -> List[Tuple[str, List[str]]]:
    """The names a template reads, as (root, path) with fixed keys:
    printer.extruder1.temperature -> ("printer", ["extruder1",
    "temperature"]); printer["temperature_sensor cavity"].temperature ->
    ("printer", ["temperature_sensor cavity", "temperature"]). A name
    read with a computed key ends where the key is computed."""
    try:
        tree = ENV.parse(_tag_lines(text))
    except jinja2.TemplateSyntaxError:
        return []
    found: List[Tuple[str, List[str]]] = []
    seen: Set[int] = set()

    def walk(node: nodes.Node) -> None:
        if isinstance(node, (nodes.Getattr, nodes.Getitem)) and \
                id(node) not in seen:
            path: List[str] = []
            cur: nodes.Node = node
            while isinstance(cur, (nodes.Getattr, nodes.Getitem)):
                seen.add(id(cur))
                if isinstance(cur, nodes.Getattr):
                    path.insert(0, cur.attr)
                elif isinstance(cur.arg, nodes.Const):
                    path.insert(0, str(cur.arg.value))
                else:
                    path = []           # a computed key: from here on
                    walk(cur.arg)
                cur = cur.node
            if isinstance(cur, nodes.Name) and cur.name in ROOTS:
                found.append((cur.name, path))
            else:
                walk(cur)
            return
        if isinstance(node, nodes.Name) and node.name in ROOTS and \
                node.ctx == "load":
            found.append((node.name, []))
            return
        for child in node.iter_child_nodes():
            walk(child)

    walk(tree)
    return found


def printer_needs(text: str) -> Dict[str, Optional[List[str]]]:
    """The Klipper objects (and fields) a template reads from printer.*:
    one Moonraker query fills them. None: the whole object."""
    need: Dict[str, Optional[List[str]]] = {}
    for root, path in chains(text):
        if root != "printer":
            continue
        if not path:
            need["*"] = None            # printer itself, iterated
            continue
        obj = path[0]
        if len(path) == 1:
            need[obj] = None
            continue
        fields = need.setdefault(obj, [])
        if fields is not None and path[1] not in fields:
            fields.append(path[1])
    return need


def comments(text: str) -> List[str]:
    """The template's {# comments #}, for the page."""
    return [m.strip() for m in re.findall(r"\{#(.*?)#\}", text or "", re.S)]
