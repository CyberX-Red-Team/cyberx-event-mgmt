"""Jinja rendering for email templates synced from the event-email-templates repo.

Sandboxed: templates can't reach Python attributes, call unsafe methods, or read
files. HTML is auto-escaped (a participant's name can't inject markup), matching
Handlebars' {{ }} behaviour; subjects and plain text are not escaped. A variable
that isn't provided renders as empty, as in Handlebars.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from jinja2 import ChainableUndefined, TemplateError
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment


class _Undefined(ChainableUndefined):
    """Missing variables render as "" (like Handlebars), but anything the sandbox
    refused (Python internals such as __class__) raises SecurityError instead of
    quietly rendering empty: such a template is rejected at sync and never sent."""

    __slots__ = ()

    def _unsafe(self) -> None:
        if self._undefined_exception is SecurityError:
            self._fail_with_undefined_error()

    def __str__(self) -> str:
        self._unsafe()
        return super().__str__()

    def __iter__(self):
        self._unsafe()
        return super().__iter__()

    def __bool__(self) -> bool:
        self._unsafe()
        return super().__bool__()


def _env(autoescape: bool) -> SandboxedEnvironment:
    return SandboxedEnvironment(
        autoescape=autoescape,
        undefined=_Undefined,           # missing variables render as ""
        keep_trailing_newline=True,
        finalize=lambda v: "" if v is None else v,
    )


_HTML_ENV = _env(autoescape=True)
_TEXT_ENV = _env(autoescape=False)


def render(subject: str, html: str, text: Optional[str], variables: Dict[str, Any]) -> Tuple[str, str, str]:
    """Render (subject, html, text). Raises jinja2.TemplateError on a broken template."""
    return (
        _TEXT_ENV.from_string(subject or "").render(variables).strip(),
        _HTML_ENV.from_string(html or "").render(variables),
        _TEXT_ENV.from_string(text).render(variables) if text else "",
    )


def validate(subject: str, html: str, text: Optional[str], sample_variables: Dict[str, Any]) -> List[str]:
    """Problems that would stop the template rendering, as readable messages (empty if fine).

    Compiles each part, then renders it with sample variables so errors that only
    show at render time (sandbox violations, bad filters) are caught before saving.
    """
    problems: List[str] = []
    for part, source, env in (("subject", subject, _TEXT_ENV), ("html", html, _HTML_ENV), ("text", text, _TEXT_ENV)):
        if not source:
            continue
        try:
            env.from_string(source).render(sample_variables)
        except TemplateError as exc:
            where = f" (line {exc.lineno})" if getattr(exc, "lineno", None) else ""
            problems.append(f"{part}{where}: {exc.message or exc.__class__.__name__}")
    return problems
