"""Title based role filter for the published listing.

The relevance scorer accepts any posting whose text contains words like "ai",
"systems" or "engineering", which let through "Legal AI Enablement Intern" and
"HR Operations & AI Intern". This filter looks at the title only and has to
find an actual software role in it.
"""

from __future__ import annotations

import re

_FLAGS = re.I

_SOFTWARE_TITLE = re.compile(
    r"\bsoftware\b|\bsw(?:e|dev)\b|\bsde\b|\bdevelopers?\b|\bprogrammer\b"
    r"|\bback[\s-]?end\b|\bfront[\s-]?end\b|\bfull[\s-]?stack\b|\bweb (?:dev|engineer)"
    r"|\bmobile\b|\bios\b|\bandroid\b|\bui engineer"
    r"|\binfra(?:structure)?\b|\bplatforms? engineer|\bdevops\b|\bsre\b|\bsite reliability\b"
    r"|\bcloud\b.*\bengineer|\bnetwork(?:ing)? (?:software|engineer)"
    r"|\bcompilers?\b|\bkernel\b|\boperating systems?\b|\bdistributed\b"
    r"|\bdatabases?\b|\bdata (?:platform|infrastructure|systems)\b|\bdata engineer"
    r"|\bml ?ops\b|\bml systems?\b|\bmachine learning systems?\b|\binference\b"
    r"|\b(?:machine learning|ml) intern"
    r"|\bforward deployed\b|\bmember of technical staff\b"
    r"|\b(?:application|product|cloud|cyber|information)? ?security (?:software )?engineer"
    r"|\b(?:computer vision|perception|autonomy|robotics|simulation|graphics|game|systems|"
    r"automation|algorithms?|build|release|performance|reliability|productivity|research)"
    r" engineer",
    _FLAGS,
)
# "AI Engineer", "Engineer Intern - RL Post-Training for LLMs": either order.
_ML_ENGINEER = re.compile(
    r"^(?=.*\b(?:machine learning|ml|ai|aiml|llms?|rl|reinforcement learning|deep learning)\b)"
    r"(?=.*\bengineer)",
    _FLAGS,
)
_GENERIC_ENGINEER = re.compile(r"\bengineer(?:ing)?\b|\btechnology\b", _FLAGS)
_SOFTWARE_CORE = re.compile(
    r"\bsoftware (?:development |developer )?(?:engineer|develop)|\bswe\b|\bsde\b"
    r"|\bdata engineer",
    _FLAGS,
)
_FEED_SOFTWARE_CATEGORIES = frozenset({"software", "software engineering"})

# Checked in order; the first hit names the drop reason. `unless_software`
# rules give way to an explicit software engineering title, so "Software
# Engineer, Hardware Test Tools" and "Software Engineer - Sales Platform" stay.
_DROP_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    (
        "phd_or_research_scientist",
        re.compile(
            r"\bph\.? ?d\b|\bdoctoral\b|\bpost[\s-]?doc|\bresearch scien|(?<!data )\bscientists?\b"
            r"|\bresearchers?\b|\bresearch (?:intern|associate|assistant|fellow|co-?op)\b",
            _FLAGS,
        ),
        False,
    ),
    (
        "senior",
        re.compile(
            r"(?<!rising )\bsenior\b|\bsr\.?\b|\bstaff (?:software|engineer|machine)|\bprincipal\b"
            r"|\bengineering manager\b|\b(?:tech|team|shift) lead\b|^lead\b"
            r"|\b(?:engineer|developer) (?:3|4|5|iii|iv|v)\b",
            _FLAGS,
        ),
        False,
    ),
    (
        "hardware",
        re.compile(
            r"\bfirmware\b|\bfpga\b|\basic\b|\brtl\b|\bverilog\b|\bvlsi\b|\bpcb\b"
            r"|\bmechanical\b|\bmechatronics?\b|\bdesign verification\b",
            _FLAGS,
        ),
        False,
    ),
    (
        "hardware",
        re.compile(
            r"\bhardware\b|\belectrical\b|\belectronics?\b|\bsilicon\b|\banalog\b|\bcircuits?\b"
            r"|\bcivil engineer|\bchemical\b|\bmanufacturing\b|\bcae\b|\bwireless\b|\brf\b",
            _FLAGS,
        ),
        True,
    ),
    (
        "product_or_program_management",
        re.compile(
            r"\b(?:product|program|programme|project) (?:manage\w*|owner)\b"
            r"|\b(?:product|program) (?:intern|analyst)\b|\btpm\b|\bscrum\b",
            _FLAGS,
        ),
        False,
    ),
    (
        "design",
        re.compile(
            r"\bdesigners?\b|\bux\b|\buser experience\b|\bgraphic design|\b(?<!software )design\b",
            _FLAGS,
        ),
        True,
    ),
    (
        "data_science",
        re.compile(
            r"\bdata (?:&|and) ?ai\b(?!.*engineer)|\b(?:data|decision) scien|\bdata analy"
            r"|\banaly(?:st|tics?|sts)\b|\bbusiness intelligence\b|\bdata (?:governance|quality)\b",
            _FLAGS,
        ),
        True,
    ),
    (
        "sales",
        re.compile(
            r"\bsales\b|\bmarketing\b|\bgtm\b|\bgo[\s-]to[\s-]market\b|\baccount (?:exec|manag)"
            r"|\bbusiness development\b|\bcustomer success\b",
            _FLAGS,
        ),
        True,
    ),
)


def drop_reason(title: str | None, *, degrees: list[str] | None = None) -> str | None:
    """Name the exclusion rule that a title trips, or None."""
    if degrees and {d.strip().lower() for d in degrees} == {"phd"}:
        return "phd_or_research_scientist"
    text = title or ""
    is_core = bool(_SOFTWARE_CORE.search(text))
    for reason, pattern, unless_software in _DROP_RULES:
        if unless_software and is_core:
            continue
        if pattern.search(text):
            return reason
    return None


def classify(
    title: str | None, *, category: str | None = None, degrees: list[str] | None = None
) -> str | None:
    """Return why a role is excluded, or None when it belongs in the listing."""
    reason = drop_reason(title, degrees=degrees)
    if reason:
        return reason
    text = title or ""
    if _SOFTWARE_TITLE.search(text) or _ML_ENGINEER.search(text):
        return None
    # "Engineering Intern" says nothing on its own, so trust the feed's own
    # Software category for generic engineering titles only.
    if (category or "").lower() in _FEED_SOFTWARE_CATEGORIES and _GENERIC_ENGINEER.search(text):
        return None
    return "not_software"
