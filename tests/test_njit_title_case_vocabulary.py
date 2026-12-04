"""Synthetic vocabulary and boundary tests for the NJIT title-case policy."""

import pytest

from njit_auditor.njit_title_case_words import (
    ARTICLES,
    CONJUNCTIONS,
    MULTIWORD_PREPOSITIONS,
    SINGLE_WORD_PREPOSITIONS,
)
from njit_auditor.rules.pdf_title_capitalization import (
    check_njit_title_case_phrase,
    lowercase_njit_title_minor_words,
)


@pytest.mark.parametrize("word", sorted(SINGLE_WORD_PREPOSITIONS | ARTICLES | CONJUNCTIONS))
def test_single_word_vocabulary(word: str) -> None:
    compliant = f"Measurements {word} the Reference Sample"
    incorrect = f"Measurements {word.title()} the Reference Sample"
    assert check_njit_title_case_phrase(compliant) == []
    assert lowercase_njit_title_minor_words(incorrect) == compliant


@pytest.mark.parametrize("phrase", sorted(MULTIWORD_PREPOSITIONS))
def test_multiword_vocabulary(phrase: str) -> None:
    compliant = f"Measurements {phrase} the Reference Sample"
    incorrect = f"Measurements {phrase.title()} the Reference Sample"
    assert check_njit_title_case_phrase(compliant) == []
    assert lowercase_njit_title_minor_words(incorrect) == compliant


@pytest.mark.parametrize(
    ("title", "corrected"),
    [
        ("Across Test Sets and Runs", "Across Test Sets and Runs"),
        ("Measurements\nAcross Test Sets", "Measurements\nacross Test Sets"),
        ("Results (Under the Baseline)", "Results (under the Baseline)"),
        ("Results According\nto the Baseline", "Results according\nto the Baseline"),
        ("Results: Across All Trials", "Results: Across All Trials"),
        ("Results with State-of-the-Art Tools", "Results with State-of-the-Art Tools"),
        ("Results with State‑of‑the‑Art Tools", "Results with State‑of‑the‑Art Tools"),
        ("Results with α-After Markers", "Results with α-After Markers"),
        ("Results with iPhone and DNA", "Results with iPhone and DNA"),
        ("Results for a Sample (n = 3)", "Results for a Sample (n = 3)"),
        ("Results After All Trials", "Results after All Trials"),
    ],
)
def test_title_token_boundaries(title: str, corrected: str) -> None:
    assert lowercase_njit_title_minor_words(title) == corrected


def test_explicit_name_protection() -> None:
    assert check_njit_title_case_phrase(
        "Measurements with Inside Software", protected_words=frozenset({"inside"})
    ) == []


def test_following_as_an_adjective_is_not_a_preposition() -> None:
    assert not check_njit_title_case_phrase("Review of the Following Steps")
    assert lowercase_njit_title_minor_words("Review Following the Trial") == (
        "Review following the Trial"
    )
