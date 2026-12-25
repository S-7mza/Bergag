from datetime import datetime, timezone
from types import SimpleNamespace

from src.engine.dossier_followup import compute_bdc_relaunch_chain


def _bdc(pid: int, ref: str, title: str, status: str, pub_d: int, dl_d: int):
    return SimpleNamespace(
        portal_id=pid,
        reference=ref,
        title=title,
        status=status,
        published_at=datetime(2026, 12, pub_d, 12, 0, tzinfo=timezone.utc),
        deadline_at=datetime(2026, 12, dl_d, 11, 0, tzinfo=timezone.utc),
    )


def test_ensa_berrechid_station_de_calcul_chain_and_negative_controls():
    buyer = "ECOLE NATIONALE DES SCIENCES APPLIQUEES BERRCHID"
    t_84 = _bdc(425550, "84-BC-ENSA-2026", "achat d’une station de calcul au profit de l’Ecole Nationale des Sciences Appliquées de Berrechid.", "withdrawn", 9, 11)
    t_92 = _bdc(432752, "92-BC-ENSA-2026", "achat d’une station de calcul scientifique portable haute performance (matériel informatique) pour l'ENSA de Berrechid", "withdrawn", 17, 21)
    t_102 = _bdc(436251, "102-BC-ENSA-2026", "achat d’une station de calcul au profit de l’Ecole Nationale des Sciences Appliquées de Berrechid.", "active", 24, 28)

    # Unrelated same-buyer BDCs that must NOT link into the chain
    neg_rallonges = _bdc(432782, "94-BC-ENSA-2026", "achat des rallonges au profit de l’ENSA de Berrechid", "attribue", 17, 21)
    neg_it = _bdc(436370, "101-BC-ENSA-2026", "achat du matériel informatique pour l'ENSA de Berrechid", "active", 24, 28)
    neg_pc = _bdc(434192, "99-BC-ENSA-2026", "achat d'un PC portable au profit de l'ENSA de Berrechid", "withdrawn", 21, 23)
    neg_sport = _bdc(436311, "100-BC-ENSA-2026", "Achat du matériel du sport pour l’ENSA de Berrechid", "active", 24, 28)

    all_rows = [t_84, t_92, t_102, neg_rallonges, neg_it, neg_pc, neg_sport]

    # From 425550 (withdrawn): should put active 102-BC first, then 92-BC
    chain_84 = compute_bdc_relaunch_chain(t_84.portal_id, t_84.title, t_84.published_at, buyer, all_rows)
    assert chain_84["previous"] == []
    assert [x["portal_id"] for x in chain_84["next"]] == [436251, 432752]
    assert chain_84["next"][0]["status_label"] == "Active"
    assert chain_84["next"][1]["status_label"] == "Retirée"

    # From 436251 (active relaunch): should list 84-BC and 92-BC as previous attempts
    chain_102 = compute_bdc_relaunch_chain(t_102.portal_id, t_102.title, t_102.published_at, buyer, all_rows)
    assert chain_102["next"] == []
    assert [x["portal_id"] for x in chain_102["previous"]] == [425550, 432752]


def test_unrelated_bdc_has_empty_chain():
    buyer = "ECOLE NATIONALE DES SCIENCES APPLIQUEES BERRCHID"
    t_sport = _bdc(436311, "100-BC-ENSA-2026", "Achat du matériel du sport pour l’ENSA de Berrechid", "active", 24, 28)
    other = _bdc(436251, "102-BC-ENSA-2026", "achat d’une station de calcul au profit de l’ENSA de Berrechid.", "active", 24, 28)
    chain = compute_bdc_relaunch_chain(t_sport.portal_id, t_sport.title, t_sport.published_at, buyer, [t_sport, other])
    assert chain == {"previous": [], "next": []}
