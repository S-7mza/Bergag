from datetime import datetime, timezone

from src.engine.radar_segmentation import build_candidate_bdc_clusters


def test_candidate_bdc_clusters_requires_substantive_similarity_not_just_buyer_sector():
    # Two unrelated BDCs in the same buyer + sector + year summing > 500k -> MUST NOT cluster
    unrelated = [
        {
            "id": "aw-1",
            "buyer_name_raw": "COMMUNE RABAT",
            "sector_slug": "it_hardware",
            "title_raw": "Installation caméras vidéosurveillance parking",
            "winner_name": "ALPHA TECH",
            "amount_ttc": 300_000.0,
            "tax_basis": "ttc",
            "published_at": datetime(2026, 3, 1, tzinfo=timezone.utc),
        },
        {
            "id": "aw-2",
            "buyer_name_raw": "COMMUNE RABAT",
            "sector_slug": "it_hardware",
            "title_raw": "Maintenance climatiseurs salle serveurs",
            "winner_name": "BETA CLIM",
            "amount_ttc": 280_000.0,
            "tax_basis": "ttc",
            "published_at": datetime(2026, 10, 15, tzinfo=timezone.utc),
        },
    ]
    assert build_candidate_bdc_clusters(unrelated) == []


def test_candidate_bdc_clusters_groups_similar_objects_and_excludes_cancelled():
    records = [
        {
            "id": "aw-10",
            "buyer_name_raw": "CHU RABAT",
            "authority_scope_key": "ord_chu_rabat",
            "legal_nature_code": "nat_serveurs",
            "sector_slug": "it_hardware",
            "title_raw": "Acquisition serveurs rack datacenter stockage",
            "winner_name": "STE OMEGA",
            "amount_ttc": 320_000.0,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "published_at": datetime(2026, 5, 2, tzinfo=timezone.utc),
        },
        {
            "id": "aw-11",
            "buyer_name_raw": "CHU RABAT",
            "authority_scope_key": "ord_chu_rabat",
            "legal_nature_code": "nat_serveurs",
            "sector_slug": "it_hardware",
            "title_raw": "Acquisition serveurs rack datacenter extension",
            "winner_name": "STE OMEGA",
            "amount_ttc": 240_000.0,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "published_at": datetime(2026, 5, 18, tzinfo=timezone.utc),
        },
        # Cancelled record must be excluded from cluster sum
        {
            "id": "aw-12",
            "buyer_name_raw": "CHU RABAT",
            "authority_scope_key": "ord_chu_rabat",
            "legal_nature_code": "nat_serveurs",
            "sector_slug": "it_hardware",
            "title_raw": "Acquisition serveurs rack datacenter secours",
            "winner_name": "STE OMEGA",
            "amount_ttc": 400_000.0,
            "tax_basis": "ttc",
            "record_lifecycle_status": "cancelled",
            "published_at": datetime(2026, 5, 20, tzinfo=timezone.utc),
        },
    ]
    clusters = build_candidate_bdc_clusters(records, date_window_days=60)
    assert len(clusters) == 1
    cl = clusters[0]
    assert cl["review_status"] == "candidate_for_review"
    assert "à vérifier" in cl["label"].lower()
    assert "fraude" not in cl["label"].lower()
    assert cl["member_award_ids"] == ["aw-10", "aw-11"]
    assert cl["total_ttc_mad"] == 560_000.0
    assert cl["confidence_level"] == "high"
    assert cl["missing_evidence"] == []
