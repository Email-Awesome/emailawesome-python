"""Docs contract (contracts/sdk-interface.md, FR-006/FR-007, SC-003).

README section order, first code block is async create with a callback, the realtime caveat, the
bulk limit, no placeholder text, and the docstring phrases on create, create_bulk and every
realtime reference entry.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from emailawesome.realtime import Realtime
from emailawesome.validations import Validations

RECOMMENDED = "Recommended. Most accurate result."
CAVEAT = (
    "Faster, but may be less conclusive than async validation. "
    "Use async validation when accuracy matters."
)

# Heading prefixes (lower case) in the order the contract requires.
SECTION_ORDER = [
    "install",
    "configure",
    "async validation with a callback",
    "async bulk",
    "handling the callback",
    "lists",
    "realtime validation",
    "account status",
    "errors and retries",
    "versioning",
]

ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _headings(md: str) -> list[str]:
    """Level-2 headings outside fenced code blocks, in document order."""
    out: list[str] = []
    fenced = False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            out.append(line[3:].strip())
    return out


def _section(md: str, prefix: str) -> str:
    """Body of the first level-2 section whose heading starts with prefix; fails if blank."""
    body: list[str] = []
    fenced = False
    inside = False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().lower().startswith(prefix)
            continue
        if inside:
            body.append(line)
    text = "\n".join(body)
    assert text.strip() != "", f"README section {prefix!r} missing or empty"
    return text


def _code_blocks(md: str) -> list[str]:
    out: list[str] = []
    current: list[str] | None = None
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            if current is None:
                current = []
            else:
                out.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    return out


def _doc(obj: object) -> str:
    return _collapse(inspect.getdoc(obj) or "")


def _client_realtime_attribute_doc() -> str:
    """Docstring literal directly after the ``self.realtime = ...`` assignment in client.py."""
    tree = ast.parse(_read("src/emailawesome/client.py"))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for current, following in zip(body, body[1:], strict=False):
            if (
                isinstance(current, ast.Assign)
                and any(
                    isinstance(t, ast.Attribute) and t.attr == "realtime" for t in current.targets
                )
                and isinstance(following, ast.Expr)
                and isinstance(following.value, ast.Constant)
                and isinstance(following.value.value, str)
            ):
                return _collapse(inspect.cleandoc(following.value.value))
    return ""


class TestReadme:
    def test_has_the_level_2_sections_in_contract_order(self) -> None:
        found: list[str] = []
        for heading in _headings(_read("README.md")):
            lower = heading.lower()
            match = next((s for s in SECTION_ORDER if lower.startswith(s)), None)
            if match:
                found.append(match)
        assert found == SECTION_ORDER

    def test_opens_with_an_async_create_example_that_passes_a_callback(self) -> None:
        blocks = _code_blocks(_read("README.md"))
        assert blocks, "README has no code blocks"
        first = blocks[0]
        assert ".create(" in first
        assert "callback" in first.lower()
        assert "realtime" not in first.lower()
        assert "create_bulk" not in first

    def test_shows_the_async_example_before_any_realtime_example(self) -> None:
        readme = _read("README.md")
        async_at = readme.find(".create(")
        realtime_at = readme.find("realtime.validate")
        assert async_at >= 0, "no async create example"
        assert realtime_at >= 0, "no realtime example"
        assert async_at < realtime_at

    def test_carries_the_accuracy_caveat_in_the_realtime_section(self) -> None:
        assert CAVEAT in _collapse(_section(_read("README.md"), "realtime validation"))

    def test_mentions_the_200_email_limit_in_the_bulk_section(self) -> None:
        assert re.search(r"\b200\b", _section(_read("README.md"), "async bulk"))

    def test_has_no_ticket_key_or_placeholder_text(self) -> None:
        readme = _read("README.md")
        assert "EMA" + "-883" not in readme
        assert "no functionality yet" not in readme.lower()


class TestDocstrings:
    def test_create_is_marked_recommended(self) -> None:
        assert RECOMMENDED in _doc(Validations.create)

    def test_create_bulk_is_marked_recommended(self) -> None:
        assert RECOMMENDED in _doc(Validations.create_bulk)

    def test_realtime_class_carries_the_caveat(self) -> None:
        assert CAVEAT in _doc(Realtime)

    def test_realtime_validate_carries_the_caveat(self) -> None:
        assert CAVEAT in _doc(Realtime.validate)

    def test_client_realtime_attribute_carries_the_caveat(self) -> None:
        assert CAVEAT in _client_realtime_attribute_doc()


def _print_statements(md: str) -> list[str]:
    """Source of every ``print(...)`` call in the README code blocks."""
    out: list[str] = []
    for block in _code_blocks(md):
        try:
            tree = ast.parse(block)
        except SyntaxError:
            out.extend(re.findall(r"^\s*print\(.*$", block, flags=re.MULTILINE))
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                out.append(ast.get_source_segment(block, node) or "")
    return out


def _printed_values(md: str) -> list[str]:
    """Print statements without string literals and without ``len(...)``/``bool(...)`` summaries."""
    out: list[str] = []
    for statement in _print_statements(md):
        bare = re.sub(r"\"[^\"]*\"|'[^']*'", '""', statement)
        out.append(re.sub(r"\b(?:len|bool)\([^()]*\)", "", bare))
    return out


class TestReadmePrintsNothingSensitive:
    """FR-006, spec "PII handling": no email address, wire object or link is printed."""

    def test_finds_the_print_statements_it_is_meant_to_police(self) -> None:
        assert _print_statements(_read("README.md"))

    def test_prints_no_email_address(self) -> None:
        offenders = [
            s
            for s in _print_statements(_read("README.md"))
            if re.search(r"\bemail_address\b|\.email\b|\bemails?\b|[\w.+-]+@[\w-]+\.[\w.]+", s)
        ]
        assert offenders == []

    def test_prints_no_wire_object(self) -> None:
        offenders = [
            s for s in _printed_values(_read("README.md")) if re.search(r"\braw\b|\brejected\w*", s)
        ]
        assert offenders == []

    def test_prints_no_download_link(self) -> None:
        offenders = [
            s
            for s in _printed_values(_read("README.md"))
            if re.search(r"download_link|\blink\b", s)
        ]
        assert offenders == []


class TestReadmeCallbackExample:
    def _body(self) -> str:
        return _section(_read("README.md"), "handling the callback")

    def test_handles_a_final_status_with_no_email_address_status(self) -> None:
        assert re.search(
            r"if\s+(not\s+)?\w+\.email_address_status\b|email_address_status\s+(is|==|!=)\s*(None|'')",
            self._body(),
        )

    def test_does_not_take_pending_as_a_verdict(self) -> None:
        assert re.search(
            r"PENDING[^.]*\b(not|no)\b[^.]*\b(verdict|result)\b"
            r"|\b(not|no)\b[^.]*\b(verdict|result)\b[^.]*PENDING",
            _collapse(self._body()),
            flags=re.IGNORECASE,
        )


class TestReadmeErrorsAndRetries:
    def test_lists_account_status_among_the_retried_operations(self) -> None:
        text = _collapse(_section(_read("README.md"), "errors and retries"))
        assert re.search(r"Safe operations \([^)]*account\.status", text)


class TestReadmeSmokeNote:
    """D28: the smoke guidance says there is no cleanup and what is left behind."""

    def test_says_a_smoke_run_leaves_data_behind_and_there_is_no_cleanup_step(self) -> None:
        readme = _collapse(_read("README.md"))
        assert re.search(r"\bsmoke\b.*\bno clean-?\s?up\b", readme, flags=re.IGNORECASE)
        assert re.search(
            r"\b(leaves|left|remain)\b[^.]*\b(validations?|lists?)\b"
            r"|\b(validations?|lists?)\b[^.]*\b(left|remain)\b",
            readme,
            flags=re.IGNORECASE,
        )


class TestReadmeFencesCompile:
    """Every python fence parses; top-level await is allowed (the snippets are notebook-style)."""

    def test_finds_python_fences(self) -> None:
        assert _python_fences(_read("README.md"))

    def test_every_python_fence_compiles(self) -> None:
        failures: list[str] = []
        for index, src in enumerate(_python_fences(_read("README.md"))):
            try:
                compile(src, "<readme>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            except SyntaxError as exc:
                failures.append(f"fence {index}: {exc.msg} (line {exc.lineno})")
        assert failures == []


def _python_fences(md: str) -> list[str]:
    out: list[str] = []
    current: list[str] | None = None
    is_python = False
    for line in md.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if current is None:
                current = []
                is_python = re.fullmatch(r"```\s*(python|py)\s*", stripped) is not None
            else:
                if is_python:
                    out.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    return out
