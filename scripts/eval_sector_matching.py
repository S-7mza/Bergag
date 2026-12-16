"""
Historical Precision & Recall evaluation script for Bergag sector dictionaries.

Usage:
    python scripts/eval_sector_matching.py --profile it_hardware
"""

import argparse
from dataclasses import dataclass
from typing import Dict, List

from src.profiles.loader import load_profile
from src.profiles.validator import validate_profile_dictionary


@dataclass
class LabeledConsultation:
    title: str
    category: str
    expected_match: bool


DEFAULT_BENCHMARK: Dict[str, List[LabeledConsultation]] = {
    "it_hardware": [
        LabeledConsultation("Fourniture de serveurs rack et baies de stockage NAS", "Fournitures", True),
        LabeledConsultation("Acquisition de postes de travail PC et imprimantes laser", "Fournitures", True),
        LabeledConsultation("Fourniture de mobilier de bureau et chaises ergonomiques pour salle informatique", "Fournitures", False),
        LabeledConsultation("Achat de carburant et entretien des véhicules de service", "Fournitures", False),
    ],
    "btp_construction": [
        LabeledConsultation("Travaux d'aménagement et de réhabilitation de bâtiments administratifs", "Travaux", True),
        LabeledConsultation("Travaux de voirie, assainissement et génie civil", "Travaux", True),
        LabeledConsultation("Fourniture de serveurs informatiques et licences logicielles", "Fournitures", False),
    ],
}


def evaluate_profile_text_matching(profile_id: str, samples: List[LabeledConsultation]) -> Dict[str, float]:
    prof = load_profile(profile_id)
    strong_terms: List[str] = []
    for item in prof.catalog:
        strong_terms.extend([t.lower() for t in item.synonyms_fr if len(t.strip()) > 1])
    neg_terms = [t.lower() for t in (prof.negative_constraints.keywords or [])]

    tp = fp = fn = tn = 0
    for sample in samples:
        low = sample.title.lower()
        has_neg = any(neg in low for neg in neg_terms)
        has_strong = any(term in low for term in strong_terms)
        predicted = has_strong and not has_neg
        if predicted and sample.expected_match:
            tp += 1
        elif predicted and not sample.expected_match:
            fp += 1
        elif not predicted and sample.expected_match:
            fn += 1
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) > 0 else 1.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": round(precision, 4), "recall": round(recall, 4)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate sector dictionary quality + Precision/Recall.")
    parser.add_argument("--profile", default="it_hardware", help="Sector profile slug")
    args = parser.parse_args()

    prof = load_profile(args.profile)
    issues = validate_profile_dictionary(prof.model_dump())
    print(f"Dictionary validation issues for {args.profile}: {len(issues)}")
    for err in issues[:20]:
        print(" -", err)

    samples = DEFAULT_BENCHMARK.get(args.profile) or DEFAULT_BENCHMARK["it_hardware"]
    metrics = evaluate_profile_text_matching(args.profile, samples)
    print(f"Benchmark metrics ({args.profile}): {metrics}")


if __name__ == "__main__":
    main()
