"""Stage 5 decision model. Rule-based on purpose: predictable, testable, editable by admin.

Each question / content card may have `show_if`: a list of rules, ALL must be true.
A rule looks like {"q": "exam_prep", "in": ["yes"]}.
A rule may only point to an EARLIER question. So when we decide, every answer it needs is
already known -> we can never show something that contradicts an answer.
"""

DEFAULT_TREE = {
    "questions": [
        {"key": "grade", "text": "Which grade are you in?",
         "options": [{"value": v, "label": f"Grade {v}"} for v in ["8", "9", "10", "11", "12"]]},
        {"key": "exam_prep", "text": "Are you preparing for a competitive exam?",
         "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]},
        {"key": "exam_name", "text": "Which exam?", "show_if": [{"q": "exam_prep", "in": ["yes"]}],
         "options": [{"value": "jee", "label": "JEE"}, {"value": "neet", "label": "NEET"},
                     {"value": "olympiad", "label": "Olympiad"}, {"value": "other", "label": "Other"}]},
        {"key": "exam_hours", "text": "How many hours a day do you study for it?",
         "show_if": [{"q": "exam_prep", "in": ["yes"]}],
         "options": [{"value": "lt2", "label": "Less than 2"}, {"value": "2to4", "label": "2 to 4"},
                     {"value": "gt4", "label": "More than 4"}]},
        {"key": "interest", "text": "What excites you the most?",
         "options": [{"value": "business", "label": "Starting a business"}, {"value": "tech", "label": "Tech / coding"},
                     {"value": "arts", "label": "Arts"}, {"value": "sports", "label": "Sports"}]},
        {"key": "business_idea", "text": "Do you already have a business idea?",
         "show_if": [{"q": "interest", "in": ["business"]}],
         "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "Not yet"}]},
        {"key": "struggle", "text": "What is your biggest study struggle?",
         "options": [{"value": "focus", "label": "Staying focused"}, {"value": "time", "label": "Managing time"},
                     {"value": "motivation", "label": "Motivation"}]},
    ],
    # What the app shows after onboarding. Same rule format.
    "content": [
        {"key": "exam_planner", "title": "Exam prep planner", "show_if": [{"q": "exam_prep", "in": ["yes"]}]},
        {"key": "school_planner", "title": "School study planner", "show_if": [{"q": "exam_prep", "in": ["no"]}]},
        {"key": "founder_track", "title": "Founder track: launch your first business",
         "show_if": [{"q": "interest", "in": ["business"]}]},
        {"key": "idea_lab", "title": "Idea lab: find your business idea",
         "show_if": [{"q": "business_idea", "in": ["no"]}]},
        {"key": "focus_tools", "title": "Focus timer", "show_if": [{"q": "struggle", "in": ["focus"]}]},
        {"key": "mentor_intro", "title": "Meet your mentor", "show_if": []},
    ],
}


def is_visible(item: dict, answers: dict) -> bool:
    # A rule about an unanswered (skipped) question is FALSE -> item hidden. Safe default.
    return all(answers.get(r["q"]) in r["in"] for r in item.get("show_if", []))


def next_question(tree: dict, answers: dict):
    """First question, in order, that is not answered yet and whose rules pass."""
    for q in tree["questions"]:
        if q["key"] not in answers and is_visible(q, answers):
            return q
    return None  # onboarding finished


def apply_answer(tree: dict, answers: dict, key: str, value: str) -> dict:
    """Server decides the order: you can only answer the question we are showing now."""
    q = next_question(tree, answers)
    if q is None or q["key"] != key:
        raise ValueError("This is not the current question")
    if value not in [o["value"] for o in q["options"]]:
        raise ValueError("Invalid option")
    return {**answers, key: value}


def content_for(tree: dict, answers: dict) -> list:
    return [c for c in tree.get("content", []) if is_visible(c, answers)]


def validate(tree: dict) -> list[str]:
    """Checks run before the admin can save a tree. Returns a list of errors (empty = OK)."""
    errors, seen = [], {}
    for q in tree.get("questions", []):
        k = q.get("key")
        if not k or k in seen:
            errors.append(f"Missing or duplicate key: {k}")
            continue
        if not q.get("text") or not q.get("options"):
            errors.append(f"{k}: needs text and options")
        errors += _check_rules(k, q.get("show_if", []), seen)
        seen[k] = {o["value"] for o in q.get("options", [])}
    for c in tree.get("content", []):
        errors += _check_rules(c.get("key"), c.get("show_if", []), seen)
    return errors


def _check_rules(owner, rules, earlier):
    errs = []
    for r in rules:
        if r.get("q") not in earlier:
            errs.append(f"{owner}: rule points to '{r.get('q')}', which is not an earlier question")
        elif not set(r.get("in", [])) <= earlier[r["q"]]:
            errs.append(f"{owner}: rule uses values not in '{r['q']}' options")
    return errs
