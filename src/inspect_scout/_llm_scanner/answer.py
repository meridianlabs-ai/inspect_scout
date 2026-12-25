import re
from typing import Any, Callable, Literal, Protocol, Sequence, cast, runtime_checkable

from inspect_ai._util.pattern import ANSWER_PATTERN_WORD
from inspect_ai._util.text import (
    str_to_float,
    strip_numeric_punctuation,
)
from inspect_ai.model import (
    ModelOutput,
)
from inspect_ai.scorer import ValueToFloat
from inspect_ai.scorer._common import normalize_number
from jinja2 import Template
from pydantic import JsonValue

from inspect_scout._llm_scanner.structured import structured_result
from inspect_scout._llm_scanner.types import AnswerMultiLabel, AnswerStructured

from .._scanner.result import Reference, Result
from .prompt import (
    BOOL_ANSWER_FORMAT,
    BOOL_ANSWER_PROMPT,
    LABELS_ANSWER_FORMAT_MULTI,
    LABELS_ANSWER_FORMAT_MULTI_NONE_SUFFIX,
    LABELS_ANSWER_FORMAT_SINGLE,
    LABELS_ANSWER_PROMPT,
    NUMBER_ANSWER_FORMAT,
    NUMBER_ANSWER_PROMPT,
    STR_ANSWER_FORMAT,
    STR_ANSWER_PROMPT,
)


def _render_template(source: str, **variables: Any) -> str:
    # Template.__new__ is annotated as returning t.Any (a jinja2 workaround
    # for its sphinx build), so annotate the instance to keep render() -> str.
    template: Template = Template(source)
    return template.render(**variables)


def _search_last(pattern: str, string: str, flags: int = 0) -> re.Match[str] | None:
    """Return the last match of *pattern* in *string*, or ``None``.

    ``re.search`` returns the *first* match, which breaks answer extraction
    when the LLM echoes "Answer:" in its reasoning before the real marker.
    """
    return (
        matches[-1] if (matches := list(re.finditer(pattern, string, flags))) else None
    )


# The upstream ANSWER_PATTERN_LINE (r"(?i)ANSWER\s*:\s*([^\n]+)\s*\Z") lets \s*
# after the colon consume newlines, so "Answer:\nANSWER: 0.5" is a single match
# with group(1) == "ANSWER: 0.5".  This variant uses [^\S\n]* (horizontal
# whitespace only) after the colon so each line is matched independently,
# allowing _search_last to pick the final occurrence.
_ANSWER_PATTERN_LINE = r"(?i)ANSWER\s*:[^\S\n]*([^\n]+)"

# Multi-label answers use the last "ANSWER:" on its line, so "The answer: A is
# incorrect. ANSWER: B, C" gives "B, C". The negative lookahead is like the
# one in ANSWER_PATTERN_WORD.
_ANSWER_PATTERN_LAST_ON_LINE = r"(?i)ANSWER\s*:(?![^\n]*ANSWER\s*:)[^\S\n]*([^\n]+)"


def _strip_markdown_formatting(text: str) -> str:
    """Strip common markdown formatting from text."""
    # Remove bold/italic: **text**, *text*, __text__, _text_
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"_(.+?)_", r"\1", text)
    # Remove inline code: `text`
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text


def _explanation_before_answer(
    completion: str, stripped: str, answer_start: int
) -> str:
    """Return the explanation for an answer found in the stripped completion.

    ``stripped`` is ``_strip_markdown_formatting(completion)`` and
    ``answer_start`` is where the answer starts in it. Text before the answer
    line comes from the raw completion, so the reasoning keeps its formatting
    (for example ``my_file_name``); only text before the answer on the answer
    line itself comes from ``stripped``. Stripping never removes a newline or
    matches across one, so both strings have the same lines.
    """
    line_start = stripped.rfind("\n", 0, answer_start) + 1
    line_number = stripped.count("\n", 0, line_start)
    before_line = "\n".join(completion.split("\n")[:line_number])
    return f"{before_line}\n{stripped[line_start:answer_start]}".strip()


@runtime_checkable
class Answer(Protocol):
    """Protocol for LLM scanner answer types."""

    @property
    def prompt(self) -> str:
        """Return the answer prompt string."""
        ...

    @property
    def format(self) -> str:
        """Return the answer format string."""
        ...

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        """Extract and return the result from model output."""
        ...


def _answer_from_dict(answer: dict[str, Any]) -> Answer:
    """Convert a dict answer (as passed from scan job YAML/JSON) to an Answer object.

    Handles ``{"labels": ["a", "b"]}`` (with optional ``"allow_none": bool``) for
    multi-label answers.

    Raises:
        TypeError: If the dict format is not recognised.
    """
    valid_keys = {"labels", "allow_none"}
    unknown = set(answer) - valid_keys
    labels = answer.get("labels")
    allow_none = answer.get("allow_none", False)
    if unknown or not isinstance(labels, list) or not isinstance(allow_none, bool):
        raise TypeError(
            f"Unrecognised answer dict format: {answer!r}. "
            'Expected {"labels": [...]} (with optional "allow_none": bool).'
        )
    return _LabelsAnswer(
        labels=labels,
        multi_classification=True,
        allow_none=allow_none,
    )


def answer_from_argument(
    answer: Literal["boolean", "numeric", "string"]
    | list[str]
    | AnswerMultiLabel
    | AnswerStructured[Any]
    | dict[str, Any],
) -> Answer:
    match answer:
        case "boolean":
            return _BoolAnswer()
        case "numeric":
            return _NumberAnswer()
        case "string":
            return _StrAnswer()
        case list():
            return _LabelsAnswer(labels=answer)
        case AnswerMultiLabel():
            return _LabelsAnswer(
                labels=answer.labels,
                multi_classification=True,
                allow_none=answer.allow_none,
            )
        case dict():
            return _answer_from_dict(answer)
        case _:
            return _StructuredAnswer(answer)


def answer_type(
    answer: Literal["boolean", "numeric", "string"]
    | list[str]
    | AnswerMultiLabel
    | AnswerStructured[Any],
) -> Answer:
    """Resolve an answer specification into an Answer object.

    The returned object exposes ``.prompt`` and ``.format`` properties
    containing the prompt text and format instructions for the answer type.

    Args:
        answer: Answer specification (``"boolean"``, ``"numeric"``,
            ``"string"``, ``list[str]``, ``AnswerMultiLabel``, or
            ``AnswerStructured``).

    Returns:
        An ``Answer`` with ``.prompt`` and ``.format`` properties.
    """
    return answer_from_argument(answer)


class _BoolAnswer(Answer):
    """Answer implementation for yes/no questions."""

    @property
    def prompt(self) -> str:
        return BOOL_ANSWER_PROMPT

    @property
    def format(self) -> str:
        return BOOL_ANSWER_FORMAT

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        completion = _strip_markdown_formatting(output.completion)
        match = _search_last(ANSWER_PATTERN_WORD, completion, re.IGNORECASE)

        if match:
            answer = match.group(1).lower()
            explanation = completion[: match.start()].strip()
            references = extract_references(explanation)

            # Use a match instead of if/else so that answers other than yes or no flow
            # to the bottom.
            match answer:
                case "yes":
                    return Result(
                        value=True if value_to_float is None else value_to_float(True),
                        parsed=True,
                        answer="Yes",
                        explanation=explanation,
                        references=references,
                    )
                case "no":
                    return Result(
                        value=False
                        if value_to_float is None
                        else value_to_float(False),
                        parsed=False,
                        answer="No",
                        explanation=explanation,
                        references=references,
                    )

        return Result(value=False, explanation=output.completion)


class _NumberAnswer(Answer):
    """Answer implementation for numeric questions."""

    @property
    def prompt(self) -> str:
        return NUMBER_ANSWER_PROMPT

    @property
    def format(self) -> str:
        return NUMBER_ANSWER_FORMAT

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        completion = _strip_markdown_formatting(output.completion)
        match = _search_last(_ANSWER_PATTERN_LINE, completion)

        if match:
            answer = _safe_str_to_float(match.group(1).strip())

            if answer is not None:
                explanation = completion[: match.start()].strip()
                references = extract_references(explanation)
                value = answer if value_to_float is None else value_to_float(answer)

                return Result(
                    value=value,
                    parsed=answer,
                    answer=str(answer),
                    explanation=explanation,
                    references=references,
                )

        return Result(value=False, explanation=completion)


class _LabelsAnswer(Answer):
    """Answer implementation for multiple choice questions."""

    def __init__(
        self,
        labels: list[str],
        multi_classification: bool = False,
        allow_none: bool = False,
    ) -> None:
        self.labels = labels
        self.multi_classification = multi_classification
        self.allow_none = allow_none

    @property
    def prompt(self) -> str:
        return LABELS_ANSWER_PROMPT

    @property
    def format(self) -> str:
        if not self.labels:
            raise ValueError("Must have labels")
        formatted_choices, letters = _answer_options(self.labels)
        format_template = (
            LABELS_ANSWER_FORMAT_MULTI
            + (LABELS_ANSWER_FORMAT_MULTI_NONE_SUFFIX if self.allow_none else "")
            if self.multi_classification
            else LABELS_ANSWER_FORMAT_SINGLE
        )
        return _render_template(
            format_template, letters=letters, formatted_choices=formatted_choices
        )

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        if not self.labels:
            raise ValueError("Must have labels")

        if self.multi_classification and value_to_float is not None:
            raise NotImplementedError(
                "Multi-classification labels do not support value_to_float"
            )

        # For multi-classification, allow comma-separated values on the line
        pattern = (
            _ANSWER_PATTERN_LAST_ON_LINE
            if self.multi_classification
            else ANSWER_PATTERN_WORD
        )
        # Match on the completion with markdown stripped ("**ANSWER:** A, C")
        completion = _strip_markdown_formatting(output.completion)
        match = _search_last(pattern, completion, re.IGNORECASE)

        if match:
            answer_text = match.group(1).strip()
            explanation = _explanation_before_answer(
                output.completion, completion, match.start()
            )
            references = extract_references(explanation)

            # Generate valid characters for all labels
            valid_characters = [_answer_character(i) for i in range(len(self.labels))]

            if self.multi_classification:
                # Ignore trailing punctuation ("ANSWER: A, C."), which single
                # labels already accept via ANSWER_PATTERN_WORD
                answer_text = answer_text.rstrip(".;:!?").rstrip()

                # "NONE" means no labels apply (only when allow_none is set)
                if answer_text.upper() == "NONE" and self.allow_none:
                    no_labels: list[str] = []
                    return Result(
                        value=cast(JsonValue, no_labels),
                        parsed=no_labels,
                        answer=answer_text,
                        explanation=explanation,
                        references=references,
                    )

                # Parse comma-separated letters
                answer_letters = [
                    letter.strip().upper() for letter in answer_text.split(",")
                ]

                # Filter to valid letters and deduplicate while preserving order
                seen = set()
                valid_letters = []
                for letter in answer_letters:
                    if letter in valid_characters and letter not in seen:
                        valid_letters.append(letter)
                        seen.add(letter)

                # Return result if at least one valid letter found
                if valid_letters:
                    answer_labels = [
                        self.labels[valid_characters.index(letter)]
                        for letter in valid_letters
                    ]
                    return Result(
                        value=cast(JsonValue, answer_labels),
                        parsed=answer_labels,
                        answer=answer_text,
                        explanation=explanation,
                        references=references,
                    )
            else:
                # Single classification - existing behavior
                answer_letter = answer_text.upper()
                if answer_letter in valid_characters:
                    index = valid_characters.index(answer_letter)
                    return Result(
                        value=value_to_float(answer_letter)
                        if value_to_float
                        else answer_letter,
                        parsed=self.labels[index],
                        answer=self.labels[index],
                        explanation=explanation,
                        references=references,
                    )

        return Result(value=None, explanation=output.completion)


class _StrAnswer(Answer):
    """Answer implementation for free-text questions."""

    @property
    def prompt(self) -> str:
        return STR_ANSWER_PROMPT

    @property
    def format(self) -> str:
        return STR_ANSWER_FORMAT

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        match = _search_last(_ANSWER_PATTERN_LINE, output.completion, re.IGNORECASE)

        if match:
            answer_text = match.group(1).strip()
            # Empty or whitespace-only answers are treated as None
            if not answer_text:
                return Result(value=None, explanation=output.completion)

            explanation = output.completion[: match.start()].strip()
            references = extract_references(explanation)

            return Result(
                value=value_to_float(answer_text) if value_to_float else answer_text,
                parsed=answer_text,
                answer=answer_text,
                explanation=explanation,
                references=references,
            )

        return Result(value=None, explanation=output.completion)


def _safe_str_to_float(maybe_numeric: str) -> float | None:
    try:
        maybe_numeric = strip_numeric_punctuation(maybe_numeric)
        maybe_numeric = normalize_number(maybe_numeric)
        return str_to_float(maybe_numeric)
    except ValueError:
        return None


def _answer_options(choices: Sequence[str]) -> tuple[str, str]:
    r"""
    Returns the `choices` formatted as a multiple choice question, e.g.:

    ["choice 1", "choice 2", "choice 3"] ->
        ("A) choice 1\nB) choice 2\nC) choice 3", "A,B,C"])
    """
    characters = [_answer_character(i) for i in range(len(choices))]
    formatted = "\n".join(
        [f"{char}) {choice}" for char, choice in zip(characters, choices, strict=True)]
    )
    return (formatted, ",".join(characters))


def _answer_character(index: int) -> str:
    r"""
    Helper to go from array index to char, for example:

        0 -> 'A', 1 -> 'B', etc
    """
    return chr(ord("A") + index) if index < 26 else str(index - 25)


class _StructuredAnswer(Answer):
    def __init__(self, answer: AnswerStructured[Any]):
        self.answer = answer

    @property
    def prompt(self) -> str:
        return _render_template(
            self.answer.answer_prompt, answer_tool=self.answer.answer_tool
        )

    @property
    def format(self) -> str:
        return _render_template(
            self.answer.answer_format, answer_tool=self.answer.answer_tool
        )

    def result_for_answer(
        self,
        output: ModelOutput,
        extract_references: Callable[[str], list[Reference]],
        value_to_float: ValueToFloat | None = None,
    ) -> Result:
        return structured_result(
            self.answer, output, extract_references, value_to_float
        )
