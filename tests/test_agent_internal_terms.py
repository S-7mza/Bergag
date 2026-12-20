from src.engine.agent.output_guard import scrub_internal_terms as s


def test_scrub_internal_terms():
    assert "v3" not in s("Selon l'analyse V3, le prix est bon").lower()
    assert "v3" not in s("Analysis Engine v3.0 Stage 2 donne 10 DH").lower()
    assert "connaissance_marche" not in s("via connaissance_marche")
    assert s("BDC 057/2026 TTC 1 200 DH") == "BDC 057/2026 TTC 1 200 DH"
