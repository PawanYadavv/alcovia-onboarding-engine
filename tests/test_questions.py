import copy

import pytest

from app.questions import DEFAULT_TREE, apply_answer, content_for, next_question, validate

TREE = DEFAULT_TREE


def run(answers_in_order):
    """Answer whatever is asked, using the given choice per key. Returns keys asked."""
    answers, asked = {}, []
    while (q := next_question(TREE, answers)) is not None:
        asked.append(q["key"])
        answers = apply_answer(TREE, answers, q["key"], answers_in_order[q["key"]])
    return asked, answers


def test_not_preparing_never_sees_exam_questions():
    asked, answers = run({"grade": "9", "exam_prep": "no", "interest": "arts", "struggle": "time"})
    assert "exam_name" not in asked and "exam_hours" not in asked
    titles = [c["key"] for c in content_for(TREE, answers)]
    assert "exam_planner" not in titles and "school_planner" in titles


def test_preparing_sees_exam_questions():
    asked, _ = run({"grade": "11", "exam_prep": "yes", "exam_name": "jee", "exam_hours": "gt4",
                    "interest": "tech", "struggle": "focus"})
    assert "exam_name" in asked and "exam_hours" in asked and "business_idea" not in asked


def test_cannot_skip_ahead():
    with pytest.raises(ValueError):
        apply_answer(TREE, {}, "exam_name", "jee")


def test_validate_rejects_rule_pointing_forward():
    bad = copy.deepcopy(TREE)
    bad["questions"][0]["show_if"] = [{"q": "exam_prep", "in": ["yes"]}]  # grade depends on a later question
    assert validate(bad)
    assert validate(TREE) == []
