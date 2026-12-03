"""Verification gate: decides if one distilled candidate may be stored. Fail-closed: anything not proven is rejected.

A candidate is what a distiller model proposes after a chat turn:
    {"kind": "fact|rule|heuristic", "statement": "...", "tags": ["..."],
     "evidence": {"type": "tool_quote", "quote": "<verbatim text from a tool result>"}
               | {"type": "expr", "expr": "<pure expression that must evaluate to True>"}}

Checks, in order. The first failure rejects the candidate.
  1. schema       types, lengths, known values                                            (deterministic)
  2. speculation  hedged wording ("probably", "I think", ...) is not knowledge            (deterministic)
  3. evidence     tool_quote: the quote is verbatim in the result of a tool that succeeded
                  in this turn (model text is never evidence);
                  expr: a whitelisted pure expression evaluates to exactly True           (deterministic)
  4. grounding    every number, path, identifier and quoted string in the statement
                  is present in the evidence or in the user's own message                 (deterministic)
  5. cross_model  other models see only statement + evidence. One "refuted" rejects.
                  Policy "strict" (default) needs checks 1-4; policy "quorum" also
                  accepts a candidate without evidence when at least 2 models support it.

Limit, stated plainly: checks 3 and 4 prove that the statement is anchored to real tool output and invents no
specifics. They do not prove logical entailment; check 5 lowers that risk but no gate makes it zero.
"""
from __future__ import annotations

import ast
import json
import operator
import re

from learn_store import KINDS, MAX_STATEMENT, normalize, sha256

MIN_QUOTE, MAX_QUOTE, MAX_EXPR = 20, 600, 300
_HEDGES = re.compile(
    r"\b(probably|maybe|perhaps|might|may be|i think|i believe|i guess|i assume|seems?|appears?|likely|unlikely|"
    r"possibly|presumably|not sure|unclear|should be|could be|as far as i know)\b", re.I)
_SPECIFICS = re.compile(
    r"`([^`]{2,80})`"                             # code spans
    r"|\"([^\"]{2,80})\""                         # quoted strings
    r"|((?:[A-Za-z]:)?[\w.-]*[\\/][\w.\\/-]+)"    # paths
    r"|(\b[A-Za-z_][\w-]*\.[A-Za-z]{1,5}\b)"      # file names
    r"|(\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b)"           # CONSTANT_NAMES
    r"|(\b\w+_\w+\b)"                             # snake_case identifiers
    r"|(\b\d[\d.,:]*\d\b|\b\d\b)")                # numbers, versions, times


def _squash(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def specifics(statement):
    """The checkable tokens of a statement: numbers, paths, identifiers, quoted text."""
    found = []
    for groups in _SPECIFICS.findall(str(statement or "")):
        token = next((g for g in groups if g), "").strip(".,:;")
        if token and token.lower() not in found:
            found.append(token.lower())
    return found


# ---- safe expression check (no eval, no names, no attribute access) ----
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
        ast.Gt: operator.gt, ast.GtE: operator.ge, ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_CALLS = {"len": len, "abs": abs, "min": min, "max": max, "sum": sum, "round": round, "int": int, "float": float,
          "str": str, "sorted": sorted}


def _eval(node, depth=0):
    if depth > 20:
        raise ValueError("expression too deep")
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float)) and abs(node.value) <= 10 ** 12:
            return node.value
        if isinstance(node.value, str) and len(node.value) <= 200:
            return node.value
        raise ValueError("constant not allowed")
    if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) <= 50:
        return [_eval(e, depth + 1) for e in node.elts]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Not)):
        value = _eval(node.operand, depth + 1)
        return (not value) if isinstance(node.op, ast.Not) else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        left, right = _eval(node.left, depth + 1), _eval(node.right, depth + 1)
        if isinstance(node.op, ast.Mult) and not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
            raise ValueError("only numbers can be multiplied")
        result = _BIN[type(node.op)](left, right)
        if isinstance(result, (int, float)) and abs(result) > 10 ** 15:
            raise ValueError("number too large")
        return result
    if isinstance(node, ast.BoolOp):
        values = [_eval(v, depth + 1) for v in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, depth + 1)
        for op, comp in zip(node.ops, node.comparators):
            if type(op) not in _CMP:
                raise ValueError("comparison not allowed")
            right = _eval(comp, depth + 1)
            if not _CMP[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALLS and not node.keywords:
        return _CALLS[node.func.id](*[_eval(a, depth + 1) for a in node.args])
    raise ValueError(f"{type(node).__name__} is not allowed")


def check_expr(expr):
    """(ok, detail). ok only when the expression is pure, allowed, and evaluates to exactly True."""
    expr = str(expr or "").strip()
    if not expr or len(expr) > MAX_EXPR:
        return False, "expression missing or too long"
    try:
        value = _eval(ast.parse(expr, mode="eval").body)
    except Exception as exc:  # noqa: BLE001 - any failure means "not proven"
        return False, f"expression rejected: {type(exc).__name__}: {str(exc)[:80]}"
    return (value is True), f"expression evaluated to {value!r}"


# ---- cross-model verification ----
VERIFY_PROMPT = (
    "You are a strict fact checker. Decide if the STATEMENT is fully supported by the EVIDENCE alone.\n"
    "Use nothing but the evidence. If the evidence does not prove every part of the statement, it is not supported.\n"
    'Answer with one JSON object and nothing else: {{"verdict": "supported"}} or {{"verdict": "refuted"}} '
    'or {{"verdict": "unknown"}}.\n\nSTATEMENT:\n{statement}\n\nEVIDENCE:\n{evidence}\n')


def parse_verdict(text):
    try:
        found = re.search(r"\{[^{}]*\}", str(text or ""))
        verdict = str(json.loads(found.group(0)).get("verdict") or "").lower() if found else ""
    except (ValueError, AttributeError):
        verdict = ""
    return verdict if verdict in ("supported", "refuted") else "unknown"


def cross_model(statement, evidence_text, verifiers):
    """Ask each verifier (name, callable(prompt) -> text). Returns {"supported": n, "refuted": n, "unknown": n, "votes": [...]}."""
    tally = {"supported": 0, "refuted": 0, "unknown": 0, "votes": []}
    prompt = VERIFY_PROMPT.format(statement=statement, evidence=evidence_text or "(none given)")
    for name, ask in verifiers or ():
        try:
            verdict = parse_verdict(ask(prompt))
        except Exception as exc:  # noqa: BLE001 - a verifier that fails has no vote
            verdict = "unknown"
            name = f"{name} ({type(exc).__name__})"
        tally[verdict] += 1
        tally["votes"].append({"model": str(name)[:80], "verdict": verdict})
    return tally


# ---- the gate ----
def verify(candidate, user_text="", tool_outputs=(), verifiers=(), policy="strict", on_check=None):
    """Run every check on one candidate.

    tool_outputs: [{"tool": name, "ok": bool, "text": result text}] of this turn.
    on_check(name, ok, detail) is called after each check (for the live stream).
    Returns {"ok", "reason", "checks": [...], "verified_by": [...], "evidence_sha256", "kind", "statement", "tags"}.
    """
    checks = []

    def step(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)[:240]})
        if callable(on_check):
            on_check(name, bool(ok), str(detail)[:240])
        return bool(ok)

    def result(ok, reason, statement="", kind="", tags=(), evidence_text=""):
        return {"ok": ok, "reason": reason, "checks": checks, "kind": kind, "statement": statement, "tags": list(tags),
                "verified_by": [c["check"] for c in checks if c["ok"]] if ok else [],
                "evidence_sha256": sha256(evidence_text) if ok else ""}

    # 1. schema
    if not isinstance(candidate, dict):
        step("schema", False, "candidate is not an object")
        return result(False, "schema")
    kind = str(candidate.get("kind") or "")
    statement = normalize(candidate.get("statement"))
    tags = [str(t) for t in candidate.get("tags") or [] if isinstance(t, (str, int))][:6] if isinstance(candidate.get("tags"), list) else []
    evidence = candidate.get("evidence") if isinstance(candidate.get("evidence"), dict) else {}
    etype = str(evidence.get("type") or "none")
    problems = []
    if kind not in KINDS:
        problems.append(f"kind must be one of {KINDS}")
    if not 12 <= len(statement) <= MAX_STATEMENT:
        problems.append(f"statement length {len(statement)} is outside 12..{MAX_STATEMENT}")
    if etype not in ("tool_quote", "expr", "none"):
        problems.append("evidence.type must be tool_quote, expr or none")
    if not step("schema", not problems, "; ".join(problems) or "ok"):
        return result(False, "schema")

    # 2. speculation
    hedge = _HEDGES.search(statement)
    if not step("speculation", not hedge, f'hedged wording: "{hedge.group(0)}"' if hedge else "no hedged wording"):
        return result(False, "speculation")

    # 3. evidence
    evidence_text, proven = "", False
    if etype == "tool_quote":
        quote = str(evidence.get("quote") or "")
        needle = _squash(quote)
        if not MIN_QUOTE <= len(needle) <= MAX_QUOTE:
            step("evidence", False, f"quote length {len(needle)} is outside {MIN_QUOTE}..{MAX_QUOTE}")
        else:
            source = next((t for t in tool_outputs or () if t.get("ok") and needle in _squash(t.get("text"))), None)
            proven = step("evidence", source is not None,
                          f"quote found verbatim in result of tool {source.get('tool')}" if source
                          else "quote is not in any successful tool result of this turn")
            evidence_text = quote
    elif etype == "expr":
        ok, detail = check_expr(evidence.get("expr"))
        proven = step("evidence", ok, detail)
        evidence_text = str(evidence.get("expr") or "")
    else:
        step("evidence", False, "no evidence given")
    if not proven and (policy != "quorum" or etype != "none"):
        return result(False, "evidence")

    # 4. grounding
    if proven:
        haystack = _squash(evidence_text) + " \n " + _squash(user_text)
        missing = [tok for tok in specifics(statement) if tok not in haystack]
        if not step("grounding", not missing,
                    "not in evidence or user message: " + ", ".join(missing[:6]) if missing else "all specifics are in the evidence"):
            return result(False, "grounding")

    # 5. cross-model
    if verifiers:
        tally = cross_model(statement, evidence_text, verifiers)
        detail = f"supported {tally['supported']}, refuted {tally['refuted']}, unknown {tally['unknown']}: " + \
                 ", ".join(f"{v['model']}={v['verdict']}" for v in tally["votes"])
        need = 0 if proven else 2  # without deterministic proof, two independent models must agree
        if not step("cross_model", tally["refuted"] == 0 and tally["supported"] >= need, detail):
            return result(False, "cross_model")
    elif not proven:
        step("cross_model", False, "no verifier model is available and there is no deterministic proof")
        return result(False, "cross_model")

    return result(True, "verified", statement, kind, tags, evidence_text)
