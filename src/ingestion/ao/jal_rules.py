"""Declarative, regression-gated rule engine for self-improving AO JAL OCR extraction.

Safety invariants:
1. LLM teachers NEVER emit executable Python (`eval`/`exec` are forbidden).
2. Rules are strictly declarative JSON schemas validated by Pydantic v2 + ReDoS guards.
3. Text-mode LLM extractions MUST pass verbatim evidence-anchor checks against OCR text.
4. Candidate rules MUST pass (a) triggering self-test AND (b) zero regressions on the
   full golden corpus before entering `rules_registry.json`.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from src.ingestion.ao.spider import _clean_award_winner_text, _parse_mad_amount, extract_ao_award_result_from_text
from src.ingestion.utils import is_non_company_winner

_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_NESTED_QUANT_RE = re.compile(r"\([^)]*[+*][^)]*\)\s*[+*]")
_BACKREF_RE = re.compile(r"\\[1-9]")
_MAX_PATTERN_LEN = 300
_MAX_RULE_MS = 80.0


def normalize_for_match(text: str) -> str:
    """Normalizes OCR text for BiDi-, case-, accent-quote-, and whitespace-safe matching."""
    if not text:
        return ""
    s = _BIDI_RE.sub("", text).replace("\xa0", " ").replace("’", "'").replace("‘", "'")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def validate_safe_regex(pattern: str) -> Tuple[bool, str]:
    """Rejects unsafe or ReDoS-prone regex patterns proposed by an LLM teacher."""
    if not pattern or not isinstance(pattern, str):
        return False, "empty_pattern"
    if len(pattern) > _MAX_PATTERN_LEN:
        return False, f"pattern_too_long:{len(pattern)}"
    if _BACKREF_RE.search(pattern):
        return False, "backreference_disallowed"
    if _NESTED_QUANT_RE.search(pattern):
        return False, "nested_quantifier_redos_risk"
    try:
        re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except re.error as exc:
        return False, f"invalid_regex:{exc}"
    return True, "ok"


class TemplateSignature(BaseModel):
    must_contain_all: List[str] = Field(..., min_length=2, max_length=6)
    must_contain_any: List[str] = Field(default_factory=list, max_length=8)


class PreprocessHints(BaseModel):
    strip_bidi: bool = True
    drop_embedded_text_layer: bool = False
    rotate_deg: Literal[0, 90, 180, 270] = 0
    tesseract_psm: Optional[int] = None


class AnchorEvidence(BaseModel):
    winner_quote: Optional[str] = None
    amount_quote: Optional[str] = None


class JalRule(BaseModel):
    rule_id: str = Field(..., min_length=3, max_length=64, pattern=r"^[a-z0-9_]+$")
    status: Literal["candidate", "promoted", "retired"] = "candidate"
    buyer_hint: Optional[str] = None
    template_signature: TemplateSignature
    preprocess: PreprocessHints = Field(default_factory=PreprocessHints)
    outcome_mode: Literal["attribue", "infructueux", "annule"] = "attribue"
    extraction_strategy: Literal[
        "regex_table_rows",
        "winner_pattern_only",
        "amount_pattern_only",
        "keyword_infructueux",
    ] = "regex_table_rows"
    row_pattern: Optional[str] = None
    winner_pattern: Optional[str] = None
    amount_pattern: Optional[str] = None
    tax_basis_from_header: Literal["ttc", "ht", "unknown"] = "unknown"
    reject_winner_substrings: List[str] = Field(default_factory=list, max_length=20)
    anchor_evidence: AnchorEvidence = Field(default_factory=AnchorEvidence)
    created_from_tender_id: Optional[int] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    hits: int = 1
    conflicts: int = 0
    notes: Optional[str] = None


class JalExtraction(BaseModel):
    outcome: Literal["attribue", "infructueux", "annule", "not_a_result", "unknown"] = "unknown"
    winner_names: List[str] = Field(default_factory=list)
    amount_mad: Optional[float] = None
    tax_basis: Literal["ttc", "ht", "unknown"] = "unknown"
    is_multi_lot: bool = False
    failure_stage: Optional[str] = None
    confidence: float = 0.0
    source: Literal["jal_v3", "learned_rule", "llm_text", "llm_vision"] = "jal_v3"
    rule_id: Optional[str] = None


class GoldenCase(BaseModel):
    tender_id: int
    reference: Optional[str] = None
    ocr_text_sha256: str
    ocr_text: str
    outcome: Literal["attribue", "infructueux", "annule"]
    winner_names: List[str] = Field(default_factory=list)
    amount_mad: Optional[float] = None
    tax_basis: Literal["ttc", "ht", "unknown"] = "unknown"
    source: str = "verified"


class RuleVerificationResult(BaseModel):
    accepted: bool
    reason: str
    self_test_passed: bool = False
    conflicts: List[Dict[str, Any]] = Field(default_factory=list)


def _amount_in_text(ocr_text: str, amount: float) -> bool:
    """Checks that an extracted monetary value appears verbatim (ignoring separators) in OCR text."""
    if amount is None or amount <= 0:
        return True
    digits_only_text = re.sub(r"[^0-9]", "", _BIDI_RE.sub("", ocr_text or ""))
    # Compare integer+2 decimals (e.g. 91354848) or integer only when .00 might be omitted
    int_cents = f"{round(amount * 100):.0f}"
    int_part = f"{int(round(amount))}"
    if int_cents in digits_only_text:
        return True
    if abs(amount - round(amount)) < 0.01 and len(int_part) >= 4 and int_part in digits_only_text:
        return True
    return False


def _winner_in_text(ocr_text: str, winner: str) -> bool:
    """Checks that an extracted winner's distinctive tokens literally exist inside OCR text."""
    norm_txt = normalize_for_match(ocr_text)
    if not winner or not norm_txt:
        return False
    w_norm = normalize_for_match(winner)
    if w_norm in norm_txt:
        return True
    # Allow OCR line-wrap / minor punctuation differences: require >= 75% of tokens >= 2 chars
    toks = [t for t in re.split(r"[^a-zà-ÿ0-9\u0600-\u06ff]+", w_norm) if len(t) >= 2 and t not in {"sté", "ste", "sarl", "sa", "au", "société", "societe"}]
    if not toks:
        return False
    present = sum(1 for t in toks if t in norm_txt)
    return (present / len(toks)) >= 0.75


def check_evidence_anchor(ocr_text: str, extraction: JalExtraction) -> Tuple[bool, List[str]]:
    """Anti-hallucination gate: verifies text-mode LLM outputs are literally anchored in OCR text."""
    reasons: List[str] = []
    if extraction.outcome == "attribue":
        for w in extraction.winner_names:
            if not _winner_in_text(ocr_text, w):
                reasons.append(f"winner_not_in_ocr:{w}")
        if extraction.amount_mad is not None and extraction.amount_mad > 0:
            if not _amount_in_text(ocr_text, extraction.amount_mad):
                reasons.append(f"amount_not_in_ocr:{extraction.amount_mad}")
    elif extraction.outcome == "infructueux":
        norm_txt = normalize_for_match(ocr_text)
        if not re.search(r"infructu|sans suite|غير مثمر|aucune offre|aucun concurrent", norm_txt):
            reasons.append("infructueux_keyword_missing")
    elif extraction.outcome == "annule":
        norm_txt = normalize_for_match(ocr_text)
        if not re.search(r"annul|ملغ|d[ée]cision d.?annulation", norm_txt):
            reasons.append("annule_keyword_missing")
    return (len(reasons) == 0), reasons


_STRONG_COMPANY_RE = re.compile(
    r"\b(?:SARL|SA|SUARL|EURL|SNC|SAS|STE|STÉ|SOCIETE|SOCIÉTÉ|GROUPEMENT|CABINET|BUREAU|LABORATOIRE|ETS|ETABLISSEMENT)\b"
    r"|(?:شركة|مجموعة|مكتب|مؤسسة)",
    re.IGNORECASE,
)


def score_extraction_confidence(parsed: Dict[str, Any], ocr_text: str) -> Tuple[bool, List[str]]:
    """Deterministic confidence/sanity gate deciding whether OCR+rules alone is trustworthy."""
    reasons: List[str] = []
    if not ocr_text or len(ocr_text.strip()) < 60:
        return False, ["ocr_text_too_short"]

    if parsed.get("infructueux_detected") and not parsed.get("winner_name"):
        return True, ["clean_infructueux"]

    winner_raw = (parsed.get("winner_name") or "").strip()
    amt = parsed.get("awarded_amount_mad") or parsed.get("awarded_amount_ht_mad")
    w_source = (parsed.get("winner_source") or "").strip().lower()
    from_learned_rule = bool(parsed.get("matched_rule_id"))

    if not winner_raw:
        reasons.append("missing_winner")
    else:
        parts = [p.strip() for p in winner_raw.split(" / ") if p.strip()]
        bad_parts = []
        for p in parts:
            if is_non_company_winner(p):
                bad_parts.append(p)
            elif p.endswith("&") or p.endswith("-") or len(p) < 2:
                bad_parts.append(p)
            elif not _clean_award_winner_text(p):
                bad_parts.append(p)
        if bad_parts:
            reasons.append(f"noisy_or_truncated_winner:{bad_parts[0][:30]}")
        elif not from_learned_rule and w_source == "fallback":
            # Greedy line-before-amount fallback requires an explicit company marker to avoid header/address false positives
            if not all(_STRONG_COMPANY_RE.search(p) for p in parts):
                reasons.append("unverified_fallback_winner")

    if amt is None or float(amt or 0) <= 0:
        reasons.append("missing_amount")
    elif float(amt) < 1000.0 or float(amt) > 500_000_000.0:
        reasons.append("amount_out_of_range")

    return (len(reasons) == 0), reasons


def _matches_signature(norm_text: str, sig: TemplateSignature) -> bool:
    for kw in sig.must_contain_all:
        if normalize_for_match(kw) not in norm_text:
            return False
    if sig.must_contain_any:
        if not any(normalize_for_match(kw) in norm_text for kw in sig.must_contain_any):
            return False
    return True


def _run_single_rule(rule: JalRule, raw_text: str) -> Optional[Dict[str, Any]]:
    """Executes one validated declarative JSON rule against OCR text."""
    text = _BIDI_RE.sub("", raw_text or "").replace("\xa0", " ")
    norm_text = normalize_for_match(text)
    if not _matches_signature(norm_text, rule.template_signature):
        return None

    t0 = time.monotonic()
    rejects = [normalize_for_match(x) for x in rule.reject_winner_substrings if x.strip()]

    def _ok_winner(raw_w: str) -> str:
        c = _clean_award_winner_text(raw_w)
        if not c:
            return ""
        cl = normalize_for_match(c)
        if any(r in cl for r in rejects):
            return ""
        return c

    if rule.extraction_strategy == "keyword_infructueux":
        return {
            "infructueux_detected": True,
            "tax_basis": "unknown",
            "matched_rule_id": rule.rule_id,
            "parser_version": f"rule:{rule.rule_id}",
        }

    winners: List[str] = []
    amounts: List[float] = []

    if rule.extraction_strategy == "regex_table_rows" and rule.row_pattern:
        ok, _ = validate_safe_regex(rule.row_pattern)
        if not ok:
            return None
        rx = re.compile(rule.row_pattern, re.IGNORECASE | re.MULTILINE)
        for m in rx.finditer(text):
            if (time.monotonic() - t0) * 1000.0 > _MAX_RULE_MS:
                return None
            gd = m.groupdict()
            rw = gd.get("winner") or ""
            ra = gd.get("amount") or ""
            cw = _ok_winner(rw)
            val = _parse_mad_amount(ra) if ra else None
            if cw and cw.lower() not in {w.lower() for w in winners}:
                winners.append(cw)
            if val and 1000.0 <= val <= 500_000_000.0:
                amounts.append(val)
    else:
        if rule.winner_pattern:
            ok, _ = validate_safe_regex(rule.winner_pattern)
            if not ok:
                return None
            rx_w = re.compile(rule.winner_pattern, re.IGNORECASE | re.MULTILINE)
            for m in rx_w.finditer(text):
                if (time.monotonic() - t0) * 1000.0 > _MAX_RULE_MS:
                    return None
                rw = m.groupdict().get("winner") or (m.group(1) if m.groups() else m.group(0))
                cw = _ok_winner(rw)
                if cw and cw.lower() not in {w.lower() for w in winners}:
                    winners.append(cw)
        if rule.amount_pattern:
            ok, _ = validate_safe_regex(rule.amount_pattern)
            if not ok:
                return None
            rx_a = re.compile(rule.amount_pattern, re.IGNORECASE | re.MULTILINE)
            for m in rx_a.finditer(text):
                if (time.monotonic() - t0) * 1000.0 > _MAX_RULE_MS:
                    return None
                ra = m.groupdict().get("amount") or (m.group(1) if m.groups() else m.group(0))
                val = _parse_mad_amount(ra) if ra else None
                if val and 1000.0 <= val <= 500_000_000.0:
                    amounts.append(val)

    if not winners and not amounts:
        return None

    out: Dict[str, Any] = {
        "matched_rule_id": rule.rule_id,
        "tax_basis": rule.tax_basis_from_header,
        "parser_version": f"rule:{rule.rule_id}",
    }
    if winners:
        out["winner_name"] = " / ".join(winners)[:255]
        out["winner_names"] = winners
        out["is_multi_winner"] = len(winners) > 1
    if amounts:
        total_amt = round(sum(amounts), 2)
        if rule.tax_basis_from_header == "ht":
            out["awarded_amount_ht_mad"] = total_amt
        else:
            out["awarded_amount_mad"] = total_amt
    return out


def apply_learned_rules(
    ocr_text: str,
    rules: Sequence[JalRule],
    *,
    include_candidates: bool = True,
) -> Optional[Dict[str, Any]]:
    """Runs promoted (and optionally candidate) declarative rules, highest-hit first."""
    allowed = {"promoted", "candidate"} if include_candidates else {"promoted"}
    ordered = sorted(
        (r for r in rules if r.status in allowed),
        key=lambda r: (0 if r.status == "promoted" else 1, -r.hits, r.conflicts),
    )
    for rule in ordered:
        res = _run_single_rule(rule, ocr_text)
        if res:
            return res
    return None


def _results_agree(got: Dict[str, Any], exp_outcome: str, exp_winners: List[str], exp_amount: Optional[float]) -> Tuple[bool, str]:
    """Strict agreement check used by self-test & golden-corpus non-regression gate."""
    got_inf = bool(got.get("infructueux_detected")) and not got.get("winner_name")
    if exp_outcome == "infructueux":
        return (got_inf, "ok" if got_inf else "expected_infructueux_got_other")
    if got_inf:
        return False, "expected_attribue_got_infructueux"

    got_w = normalize_for_match(got.get("winner_name") or "")
    if exp_winners:
        norm_exp = [normalize_for_match(w) for w in exp_winners if w.strip()]
        if not got_w:
            return False, "missing_winner"
        # Require at least primary expected winner to match (substring or token overlap)
        matched = any(ew in got_w or got_w in ew for ew in norm_exp)
        if not matched:
            return False, f"winner_mismatch:{got_w[:40]}!={norm_exp[0][:40]}"

    if exp_amount is not None and exp_amount > 0:
        got_amt = got.get("awarded_amount_mad") or got.get("awarded_amount_ht_mad")
        if got_amt is None or float(got_amt) <= 0:
            return False, "missing_amount"
        rel_err = abs(float(got_amt) - exp_amount) / exp_amount
        if rel_err > 0.01:
            return False, f"amount_mismatch:{got_amt}!={exp_amount}"
    return True, "ok"


_GENERIC_SIG_PHRASES = {
    "resultat definitif",
    "resultats definitifs",
    "appel d'offres",
    "appel d'offres ouvert",
    "appel d'offres ouvert national",
    "appel d'offres ouvert national sur offres de prix",
    "appel d'offres ouvert international",
    "appel d'offres ouvert international sur offres de prix",
    "avis d'attribution",
    "extrait du pv",
    "concurrent retenu",
    "montant de l'offre",
    "montant de l'offre retenue",
    "offre retenue",
    "objet",
    "maitre d'ouvrage",
    "royaume du maroc",
    "lot unique",
}


def _has_specific_signature_anchor(sig: TemplateSignature) -> bool:
    """Requires at least one non-generic buyer/ministry/template anchor across signature phrases."""
    all_phrases = list(sig.must_contain_all) + list(sig.must_contain_any)
    for p in all_phrases:
        norm_p = normalize_for_match(p)
        if not norm_p or len(norm_p) < 3:
            continue
        if norm_p in _GENERIC_SIG_PHRASES:
            continue
        # Strip pure generic prefixes
        stripped = re.sub(
            r"\b(?:resultat(?:s)?\s+definitif(?:s)?|appel\s+d['’]offres|ouvert|national|international|sur\s+offres\s+de\s+prix|concurrent\s+retenu|montant|offre\s+retenue|de|du|des|la|le|en|au|et)\b",
            "",
            norm_p,
        ).strip()
        if len(stripped) >= 3:
            return True
    return False


def verify_candidate_rule(
    rule: JalRule,
    triggering_text: str,
    triggering_expected: JalExtraction,
    golden_cases: Sequence[GoldenCase],
) -> RuleVerificationResult:
    """Validates specificity, regex safety, self-test on the triggering PDF, and zero regressions on golden corpus."""
    if not _has_specific_signature_anchor(rule.template_signature):
        return RuleVerificationResult(accepted=False, reason="signature_too_generic")

    for pat in (rule.row_pattern, rule.winner_pattern, rule.amount_pattern):
        if pat:
            ok, why = validate_safe_regex(pat)
            if not ok:
                return RuleVerificationResult(accepted=False, reason=f"unsafe_regex:{why}")

    if rule.extraction_strategy == "regex_table_rows" and not rule.row_pattern:
        return RuleVerificationResult(accepted=False, reason="missing_row_pattern")
    if rule.extraction_strategy == "winner_pattern_only" and not rule.winner_pattern:
        return RuleVerificationResult(accepted=False, reason="missing_winner_pattern")
    if rule.extraction_strategy == "amount_pattern_only" and not rule.amount_pattern:
        return RuleVerificationResult(accepted=False, reason="missing_amount_pattern")

    # 1) Triggering self-test: rule alone must match the triggering notice accurately
    self_res = _run_single_rule(rule, triggering_text)
    if not self_res:
        return RuleVerificationResult(accepted=False, reason="self_test_no_match", self_test_passed=False)

    ok_self, why_self = _results_agree(
        self_res,
        triggering_expected.outcome,
        triggering_expected.winner_names,
        triggering_expected.amount_mad,
    )
    if not ok_self:
        return RuleVerificationResult(accepted=False, reason=f"self_test_failed:{why_self}", self_test_passed=False)

    # 2) Golden-corpus non-regression gate
    conflicts: List[Dict[str, Any]] = []
    for gc in golden_cases:
        gc_res = _run_single_rule(rule, gc.ocr_text)
        if gc_res is None:
            continue  # rule did not fire on this unrelated template — safe!
        ok_gc, why_gc = _results_agree(gc_res, gc.outcome, gc.winner_names, gc.amount_mad)
        if not ok_gc:
            conflicts.append({"tender_id": gc.tender_id, "reason": why_gc})

    if conflicts:
        return RuleVerificationResult(
            accepted=False,
            reason=f"golden_regression:{len(conflicts)}",
            self_test_passed=True,
            conflicts=conflicts,
        )

    return RuleVerificationResult(accepted=True, reason="verified", self_test_passed=True, conflicts=[])


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()[:16]


class JalRuleRegistry:
    """Persistent JSON/JSONL store under data/jal_learning/."""

    def __init__(self, base_dir: Path | str = "data/jal_learning"):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.rules_path = self.base_dir / "rules_registry.json"
        self.golden_path = self.base_dir / "golden_corpus.jsonl"
        self.ledger_path = self.base_dir / "learning_ledger.jsonl"
        self.rules: List[JalRule] = self._load_rules()
        self.golden_cases: List[GoldenCase] = self._load_golden()

    def _load_rules(self) -> List[JalRule]:
        if not self.rules_path.exists():
            return []
        raw = json.loads(self.rules_path.read_text(encoding="utf-8"))
        return [JalRule.model_validate(item) for item in raw]

    def save_rules(self) -> None:
        payload = [r.model_dump() for r in self.rules]
        self.rules_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def _load_golden(self) -> List[GoldenCase]:
        if not self.golden_path.exists():
            return []
        out: List[GoldenCase] = []
        for ln in self.golden_path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln:
                out.append(GoldenCase.model_validate_json(ln))
        return out

    def append_golden(self, case: GoldenCase) -> None:
        if any(g.tender_id == case.tender_id for g in self.golden_cases):
            return
        self.golden_cases.append(case)
        with self.golden_path.open("a", encoding="utf-8") as fh:
            fh.write(case.model_dump_json() + "\n")

    def append_ledger(self, event: Dict[str, Any]) -> None:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), **event}
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def find_rule(self, rule_id: str) -> Optional[JalRule]:
        return next((r for r in self.rules if r.rule_id == rule_id), None)

    def register_verified_rule(self, rule: JalRule) -> JalRule:
        existing = self.find_rule(rule.rule_id)
        if existing is not None:
            rule.rule_id = f"{rule.rule_id}_{int(time.time()) % 10000}"
        self.rules.append(rule)
        self.save_rules()
        return rule

    def record_hit(self, rule_id: str, *, promote_at: int = 2) -> Optional[JalRule]:
        rule = self.find_rule(rule_id)
        if rule is None:
            return None
        rule.hits += 1
        if rule.status == "candidate" and rule.hits >= promote_at and rule.conflicts == 0:
            rule.status = "promoted"
        self.save_rules()
        return rule

    def retire_rule(self, rule_id: str, reason: str) -> None:
        rule = self.find_rule(rule_id)
        if rule is None:
            return
        rule.conflicts += 1
        rule.status = "retired"
        rule.notes = f"Retired: {reason}"
        self.save_rules()


def extract_deterministic(ocr_text: str, rules: Sequence[JalRule], *, include_candidates: bool = True) -> Tuple[Dict[str, Any], bool, List[str]]:
    """Runs jal_v3 first; if low confidence, tries learned declarative rules."""
    base = extract_ao_award_result_from_text(ocr_text)
    ok_base, reasons_base = score_extraction_confidence(base, ocr_text)
    if ok_base:
        base["extraction_source"] = "jal_v3"
        return base, True, reasons_base

    learned = apply_learned_rules(ocr_text, rules, include_candidates=include_candidates)
    if learned:
        ok_lr, reasons_lr = score_extraction_confidence(learned, ocr_text)
        if ok_lr:
            learned["extraction_source"] = "learned_rule"
            return learned, True, reasons_lr
    return base, False, reasons_base
