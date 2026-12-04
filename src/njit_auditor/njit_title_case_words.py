"""NJIT title-case vocabulary from the December 4, 2026 Graduate Studies review."""

SINGLE_WORD_PREPOSITIONS = frozenset(
    "aboard about above across after against along alongside amid amidst among amongst anti "
    "around as astride at atop before behind below beneath beside besides between beyond but "
    "by circa concerning despite down during except excepting excluding failing following "
    "for from in including inside into less like minus near nearby next notwithstanding of "
    "off on onto opposite out outside over pending per plus pro qua re regarding respecting "
    "round sans since than through throughout till to toward towards under underneath unlike "
    "until unto up upon versus via with within without"
    .split()
)

MULTIWORD_PREPOSITIONS = frozenset(
    (
        "according to",
        "ahead of",
        "along with",
        "apart from",
        "as for",
        "as of",
        "as per",
        "as regards",
        "aside from",
        "away from",
        "because of",
        "by means of",
        "by reason of",
        "by virtue of",
        "by way of",
        "close to",
        "contrary to",
        "depending on",
        "due to",
        "except for",
        "far from",
        "for lack of",
        "forward of",
        "in accordance with",
        "in addition to",
        "in back of",
        "in behalf of",
        "in case of",
        "in front of",
        "in lieu of",
        "in light of",
        "in place of",
        "in regard to",
        "in spite of",
        "inside of",
        "instead of",
        "near to",
        "next to",
        "on account of",
        "on behalf of",
        "on top of",
        "opposite to",
        "out of",
        "outside of",
        "owing to",
        "preparatory to",
        "prior to",
        "regardless of",
        "relative to",
        "subsequent to",
        "thanks to",
        "together with",
        "up against",
        "up to",
        "up until",
        "with reference to",
        "with regard to",
        "with respect to",
    )
)

ARTICLES = frozenset(
    "a the"
    .split()
)

CONJUNCTIONS = frozenset(
    "for and nor but or yet so"
    .split()
)

# Keep the ordinary article and the established abbreviation from the existing policy.
NJIT_MINOR_WORDS = SINGLE_WORD_PREPOSITIONS | ARTICLES | CONJUNCTIONS | {"an", "vs"}
