import asyncio
import logging
import argparse
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo
from src.database.session import async_session_factory
from src.scraper.client import PortalHttpClient
from src.scraper.listing_spider import ListingSpider
from src.scraper.detail_spider import DetailSpider
from src.scraper.ingestion_service import IngestionService
from src.profiles.loader import load_all_profiles, load_profile
from src.engine.scoring_cascade import ScoringCascadeEngine
from src.alerts.email_dispatcher import EmailDispatcher
from src.alerts.webhook_dispatcher import WebhookDispatcher
from src.config.settings import settings
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload
from src.models.tender import Tender, DailyAlertLog, AoDetail

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("CrawlerDaemon")

async def run_dry_run_validation(max_pages: int = 1, export_path: str = "data/dry_run_validation.json"):
    """
    Crawls active notices locally and validates parsing & scoring WITHOUT writing to DB.
    Allows inspection and validation of data quality before pushing to server database.
    """
    logger.info(f"=== DRY-RUN MODE: Crawling up to {max_pages} pages for local inspection ===")
    client = PortalHttpClient()
    listing_spider = ListingSpider(client)
    detail_spider = DetailSpider(client)
    scoring_engine = ScoringCascadeEngine()
    profiles = load_all_profiles()

    collected = []
    try:
        for page in range(1, max_pages + 1):
            logger.info(f"[DryRun] Fetching listing page {page}...")
            _, cards = await listing_spider.fetch_page(page=page, page_size=50)
            logger.info(f"[DryRun] Found {len(cards)} cards on page {page}.")

            for card in cards[:10]: # inspect first 10 per page
                portal_id = card.get("portal_id")
                if not portal_id:
                    continue
                
                _, detail_data = await detail_spider.fetch_detail(portal_id)
                scores = {}
                for profile in profiles:
                    res = await scoring_engine.evaluate_tender(detail_data, profile)
                    scores[profile.profile_name] = {
                        "score": round(res.overall_score, 1),
                        "verdict": res.decision_recommendation,
                        "line_items_matched": f"{len([m for m in res.line_item_matches if m.get('is_matched')])}/{len(res.line_item_matches)}"
                    }

                preview = {
                    "portal_id": portal_id,
                    "reference": detail_data.get("reference"),
                    "title": detail_data.get("title"),
                    "buyer": detail_data.get("buyer_name"),
                    "deadline": detail_data.get("deadline_at"),
                    "line_item_count": len(detail_data.get("line_items", [])),
                    "first_line_item": detail_data.get("line_items", [])[0] if detail_data.get("line_items") else None,
                    "profile_scores": scores
                }
                collected.append(preview)
                print(f"-> #{portal_id} [{preview['reference']}] {preview['title'][:55]}... | {preview['line_item_count']} items | Scores: {scores}")

    finally:
        await client.close()

    # Save to local inspection file
    out_file = Path(export_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(collected, f, indent=2, ensure_ascii=False)

    logger.info(f"=== DRY-RUN COMPLETE: Captured and evaluated {len(collected)} sample tenders. Saved to {export_path} ===")
    return collected

async def run_active_crawl_cycle(
    max_pages: int = 5, 
    send_emails: bool = True,
    progress_callback = None,
    is_aborted_callback = None
):
    """
    Executes an autonomous active BDC ingestion and alert cycle:
    1. Emits execution plan event.
    2. Crawls active listings at pageSize=50.
    3. Fetches detailed line items and stores immutable raw HTML snapshots.
    4. Runs 4-stage cascade scoring against all loaded company profiles.
    5. Dispatches responsive HTML Decision Cards via Gmail SMTP for GO offers.
    6. Emits BDC-by-BDC live ingestion events.
    """
    start_time = datetime.now()
    logger.info(f"Starting active BDC crawl and intelligence cycle (up to {max_pages} pages)...")

    if progress_callback:
        try:
            await progress_callback("plan_initialized", {
                "phase": "plan",
                "max_pages": max_pages,
                "estimated_tenders": max_pages * 50,
                "target_url": "https://www.marchespublics.gov.ma/bdc/entreprise/consultation/",
                "step_description": f"Phase 1 : Plan d'exécution validé. Scan ciblé de {max_pages} pages (~{max_pages * 50} BDC sur TGR)"
            })
        except Exception as e:
            logger.warning(f"Progress callback error: {e}")

    client = PortalHttpClient()
    scoring_engine = ScoringCascadeEngine()
    email_dispatcher = EmailDispatcher() if send_emails else None
    webhook_dispatcher = WebhookDispatcher()
    profiles = load_all_profiles()
    logger.info(f"Loaded {len(profiles)} company profiles: {[p.profile_name for p in profiles]}")

    processed_count = 0
    newly_ingested_count = 0
    alerts_sent = 0
    first_portal_id = None
    last_portal_id = None

    try:
        async with async_session_factory() as session:
            service = IngestionService(session, client)

            # Fast-lookup ALL existing tenders in database (checks 1st, regardless of status)
            try:
                stmt_existing = select(Tender.portal_id)
                res_existing = await session.execute(stmt_existing)
                existing_portal_ids = {int(p) for p in res_existing.scalars().all() if p is not None}
            except Exception:
                existing_portal_ids = set()

            for page in range(1, max_pages + 1):
                if is_aborted_callback and is_aborted_callback():
                    logger.info("Crawl cycle aborted by operator at page loop.")
                    break
                try:
                    if progress_callback:
                        try:
                            await progress_callback("page_discovery", {
                                "phase": "discovery",
                                "page": page,
                                "max_pages": max_pages,
                                "step_description": f"Phase 2 : Scan de la page {page}/{max_pages} sur le portail des marchés publics..."
                            })
                        except Exception:
                            pass

                    raw_listing, cards = await service.listing_spider.fetch_page(page=page, page_size=50)
                    session.add(raw_listing)
                    await session.commit()

                    if not cards:
                        logger.info(f"Page {page} returned 0 cards. Reached end of active listing.")
                        break

                    if progress_callback:
                        try:
                            await progress_callback("cards_found", {
                                "phase": "discovery",
                                "page": page,
                                "cards_count": len(cards),
                                "cards": [
                                    {
                                        "portal_id": c.get("portal_id"),
                                        "reference": c.get("reference", f"#{c.get('portal_id')}"),
                                        "title": c.get("title", "Consultation BDC")[:60],
                                        "buyer": c.get("buyer_name", "Acheteur Public")
                                    }
                                    for c in cards if c.get("portal_id")
                                ],
                                "step_description": f"Phase 2 : {len(cards)} avis BDC détectés sur la page {page}. Début de l'ingestion unitaire..."
                            })
                        except Exception:
                            pass

                    for card in cards:
                        if is_aborted_callback and is_aborted_callback():
                            logger.info("Crawl cycle aborted by operator at card loop.")
                            break
                        portal_id = int(card.get("portal_id")) if card.get("portal_id") else None
                        if not portal_id:
                            continue

                        if first_portal_id is None:
                            first_portal_id = portal_id
                        last_portal_id = portal_id

                        # Check 1st: if tender is already in database, skip it (bring only non-existing IDs)
                        if portal_id in existing_portal_ids:
                            processed_count += 1
                            if progress_callback:
                                try:
                                    await progress_callback("bdc_ingested", {
                                        "phase": "bdc_item",
                                        "processed_count": processed_count,
                                        "newly_ingested_count": newly_ingested_count,
                                        "is_new": False,
                                        "portal_id": portal_id,
                                        "reference": card.get("reference", f"#{portal_id}"),
                                        "title": card.get("title", "Consultation BDC"),
                                        "buyer": card.get("buyer_name", "Acheteur Public"),
                                        "line_items_count": 0,
                                        "score": 0.0,
                                        "verdict": "EN_BASE",
                                        "step_description": f"Phase 3 : BDC #{portal_id} déjà en base (conforme, ignoré)."
                                    })
                                except Exception:
                                    pass
                            continue

                        # Check 1st directly against DB before calling network fetch
                        if await service.tender_exists(portal_id):
                            existing_portal_ids.add(portal_id)
                            processed_count += 1
                            continue

                        # Emit BDC loading event before fetching detail
                        if progress_callback:
                            try:
                                await progress_callback("bdc_loading", {
                                    "phase": "bdc_loading",
                                    "portal_id": portal_id,
                                    "reference": card.get("reference", f"#{portal_id}"),
                                    "title": card.get("title", "Consultation BDC")[:60],
                                    "buyer": card.get("buyer_name", "Acheteur Public"),
                                    "step_description": f"Phase 3 : Extraction fiche & devis BDC #{portal_id} : « {card.get('title', '')[:35]} »..."
                                })
                            except Exception:
                                pass

                        # Fetch detail and accordion line items
                        try:
                            raw_detail, detail_data = await service.detail_spider.fetch_detail(portal_id)
                            tender = await service.ingest_tender_detail(detail_data, raw_log=raw_detail)
                            await session.commit()
                            processed_count += 1
                            newly_ingested_count += 1
                            existing_portal_ids.add(portal_id)

                            # Evaluate against each profile
                            top_score = 0.0
                            top_verdict = "NO-GO"
                            for profile in profiles:
                                cascade_res = await scoring_engine.evaluate_tender(detail_data, profile)
                                if cascade_res.overall_score > top_score:
                                    top_score = cascade_res.overall_score
                                    top_verdict = cascade_res.decision_recommendation
                                
                                # If recommended GO (or Score >= alert_min_score), dispatch multi-channel alerts
                                is_high_fit = (
                                    cascade_res.decision_recommendation == "GO" 
                                    or cascade_res.overall_score >= settings.alert_min_score
                                )
                                if is_high_fit:
                                    logger.info(
                                        f"High-fit tender detected! #{portal_id} '{detail_data.get('title', '')[:40]}' "
                                        f"scored {cascade_res.overall_score:.0f}% for '{profile.profile_name}'."
                                    )
                                    # 1. Email notification
                                    if send_emails and settings.alert_enable_email and email_dispatcher:
                                        sent_mail = await email_dispatcher.send_decision_card(detail_data, cascade_res, profile)
                                        if sent_mail:
                                            alerts_sent += 1

                                    # 2. Webhook notification (Slack / MS Teams / WhatsApp / ERP)
                                    if settings.alert_enable_webhook:
                                        await webhook_dispatcher.send_notification(detail_data, cascade_res, profile)

                            if progress_callback:
                                try:
                                    await progress_callback("bdc_ingested", {
                                        "phase": "bdc_item",
                                        "portal_id": portal_id,
                                        "first_bdc_id": first_portal_id,
                                        "last_bdc_id": last_portal_id,
                                        "processed_count": processed_count,
                                        "newly_ingested_count": newly_ingested_count,
                                        "is_new": True,
                                        "estimated_total": max_pages * 50,
                                        "reference": detail_data.get("reference", ""),
                                        "title": detail_data.get("title", "")[:45],
                                        "buyer": detail_data.get("buyer_name", "Acheteur Public"),
                                        "line_items_count": len(detail_data.get("line_items", [])),
                                        "score": round(top_score, 1),
                                        "verdict": top_verdict,
                                        "step_description": f"Phase 3 : Ingestion BDC #{portal_id} : « {detail_data.get('title', '')[:35]} » ({len(detail_data.get('line_items', []))} articles) [{top_verdict}]"
                                    })
                                except Exception:
                                    pass

                        except Exception as e:
                            logger.error(f"Failed to process tender #{portal_id}: {e}")
                            await session.rollback()

                except Exception as e:
                    logger.error(f"Failed to crawl listing page {page}: {e}")
                    if page == 1 and processed_count == 0:
                        raise
                    break

    finally:
        await client.close()

    duration = (datetime.now() - start_time).total_seconds()
    logger.info(
        f"Crawl cycle finished in {duration:.1f}s. "
        f"Processed {processed_count} tenders, dispatched {alerts_sent} email alerts."
    )

    if progress_callback:
        try:
            await progress_callback("cycle_completed", {
                "phase": "completed",
                "processed_count": processed_count,
                "first_bdc_id": first_portal_id,
                "last_bdc_id": last_portal_id,
                "duration": duration,
                "alerts_sent": alerts_sent,
                "step_description": f"Phase 4 : Lot terminé avec succès. {processed_count} BDC ingérés (#{first_portal_id or '—'} → #{last_portal_id or '—'}) en {duration:.1f}s"
            })
        except Exception:
            pass

async def run_historical_crawl_cycle(
    start_date: str,
    end_date: str = None,
    max_pages: int = 20,
    send_emails: bool = False,
    progress_callback = None,
    is_aborted_callback = None,
    start_page: Optional[int] = None,
    auto_seek: bool = True,
    batch_id: Optional[str] = None,
):
    """
    Executes an autonomous historical procurement ingestion cycle for previous publication dates:
    1. Normalizes date window (start_date -> end_date).
    2. Counts DB vs Portal and uses Avis Seeker (O(log P)) to jump straight to the 1st missing page.
    3. Crawls portal from that seeker page at pageSize=50, skipping known IDs.
    4. Ingests missing historical consultations, accordion line items and runs scoring.
    5. Persists the updated Seeker position (page, date, portal_id) for the next batch.
    """
    from src.ingestion.seeker import parse_flexible_date, save_seeker_position, seek_bdc_first_missing

    start_time = datetime.now()
    end_d = end_date or start_date
    logger.info(
        f"Starting historical BDC crawl cycle for period {start_date} -> {end_d} "
        f"(max {max_pages} pages, start_page={start_page}, auto_seek={auto_seek})..."
    )

    if progress_callback:
        try:
            await progress_callback("plan_initialized", {
                "phase": "plan",
                "max_pages": max_pages,
                "estimated_tenders": max_pages * 50,
                "target_url": f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/?dateStart={start_date}&dateEnd={end_d}",
                "step_description": f"Phase 1 : Comptage DB/Portail & positionnement Seeker ({start_date} → {end_d})..."
            })
        except Exception as e:
            logger.warning(f"Progress callback error: {e}")

    client = PortalHttpClient()
    scoring_engine = ScoringCascadeEngine()
    email_dispatcher = EmailDispatcher() if send_emails else None
    webhook_dispatcher = WebhookDispatcher()
    profiles = load_all_profiles()

    processed_count = 0
    newly_ingested_count = 0
    alerts_sent = 0
    first_portal_id = None
    last_portal_id = None
    effective_start_page = max(1, int(start_page)) if start_page and int(start_page) >= 1 else 1
    portal_total_range: Optional[int] = None
    total_pages_range: Optional[int] = None
    db_count_before: int = 0
    last_page_scanned = effective_start_page - 1
    last_date_reached: Optional[str] = None
    reached_end = False

    try:
        async with async_session_factory() as session:
            service = IngestionService(session, client)

            # Fast-lookup all existing portal_ids in database (checks 1st, regardless of status)
            try:
                stmt_existing = select(Tender.portal_id)
                res_existing = await session.execute(stmt_existing)
                existing_portal_ids = {int(p) for p in res_existing.scalars().all() if p is not None}
            except Exception:
                existing_portal_ids = set()

            if start_page is None and auto_seek:
                try:
                    seeker_res = await seek_bdc_first_missing(
                        start_date,
                        end_d,
                        spider=service.listing_spider,
                        page_size=50,
                        session=session,
                        abort_check=is_aborted_callback,
                    )
                    db_count_before = int(seeker_res.get("db_count") or 0)
                    portal_total_range = seeker_res.get("portal_total")
                    total_pages_range = seeker_res.get("total_pages")
                    if seeker_res.get("status") == "complete":
                        duration = (datetime.now() - start_time).total_seconds()
                        if progress_callback:
                            try:
                                await progress_callback("cycle_completed", {
                                    "phase": "completed",
                                    "processed_count": 0,
                                    "newly_ingested_count": 0,
                                    "start_page": 1,
                                    "last_page_scanned": total_pages_range or 1,
                                    "next_start_page": 1,
                                    "portal_total": portal_total_range,
                                    "db_count": db_count_before,
                                    "duration": duration,
                                    "alerts_sent": 0,
                                    "step_description": (
                                        f"✓ Période {start_date} → {end_d} déjà 100% couverte "
                                        f"({db_count_before}/{portal_total_range or db_count_before} avis en base)."
                                    ),
                                })
                            except Exception:
                                pass
                        return
                    effective_start_page = max(1, int(seeker_res.get("start_page") or 1))
                    last_page_scanned = effective_start_page - 1
                    if progress_callback:
                        try:
                            await progress_callback("seeker_positioned", {
                                "phase": "discovery",
                                "start_page": effective_start_page,
                                "total_pages": total_pages_range,
                                "db_count": db_count_before,
                                "portal_total": portal_total_range,
                                "probes": seeker_res.get("probes", 0),
                                "step_description": (
                                    f"🎯 Seeker BDC : {db_count_before}/{portal_total_range or '?'} en base · "
                                    f"saut direct à la page {effective_start_page}/{total_pages_range or '?'} "
                                    f"({seeker_res.get('probes', 0)} sondes)"
                                ),
                            })
                        except Exception:
                            pass
                except Exception as e_seek:
                    logger.warning(f"[HistoricalBDC] Seeker failed, falling back to page 1: {e_seek}")
                    effective_start_page = 1

            effective_end_page = effective_start_page + max(1, int(max_pages)) - 1
            if total_pages_range and total_pages_range > 0:
                effective_end_page = min(total_pages_range, effective_end_page)

            for page in range(effective_start_page, effective_end_page + 1):
                if is_aborted_callback and is_aborted_callback():
                    logger.info("Historical crawl cycle aborted by operator at page loop.")
                    break
                try:
                    if progress_callback:
                        try:
                            await progress_callback("page_discovery", {
                                "phase": "discovery",
                                "page": page,
                                "start_page": effective_start_page,
                                "max_pages": effective_end_page,
                                "step_description": f"Phase 2 : Scan historique page {page}/{effective_end_page} ({start_date} → {end_d})..."
                            })
                        except Exception:
                            pass

                    raw_listing, cards, total_count = await service.listing_spider.fetch_by_date(
                        date_str=start_date,
                        end_date_str=end_d,
                        page=page,
                        page_size=50
                    )
                    if total_count:
                        portal_total_range = int(total_count)
                        total_pages_range = max(1, (portal_total_range + 49) // 50)
                    session.add(raw_listing)
                    await session.commit()

                    if not cards:
                        reached_end = True
                        logger.info(f"Historical page {page} returned 0 cards. Reached end of date range results.")
                        break

                    last_page_scanned = page
                    for c_dt in cards:
                        pub_v = c_dt.get("published_at")
                        if pub_v:
                            d_parsed = parse_flexible_date(str(pub_v))
                            if d_parsed:
                                iso_d = d_parsed.isoformat()
                                if last_date_reached is None or iso_d < last_date_reached:
                                    last_date_reached = iso_d
                    if total_pages_range and page >= total_pages_range:
                        reached_end = True

                    if progress_callback:
                        try:
                            await progress_callback("cards_found", {
                                "phase": "discovery",
                                "page": page,
                                "cards_count": len(cards),
                                "cards": [
                                    {
                                        "portal_id": c.get("portal_id"),
                                        "reference": c.get("reference", f"#{c.get('portal_id')}"),
                                        "title": c.get("title", "Consultation BDC")[:60],
                                        "buyer": c.get("buyer_name", "Acheteur Public")
                                    }
                                    for c in cards if c.get("portal_id")
                                ],
                                "step_description": f"Phase 2 : {len(cards)} avis BDC détectés sur la page {page} ({start_date} → {end_d}). Début ingestion..."
                            })
                        except Exception:
                            pass

                    for card in cards:
                        if is_aborted_callback and is_aborted_callback():
                            logger.info("Historical crawl cycle aborted by operator at card loop.")
                            break
                        portal_id = int(card.get("portal_id")) if card.get("portal_id") else None
                        if not portal_id:
                            continue

                        if first_portal_id is None:
                            first_portal_id = portal_id
                        last_portal_id = portal_id

                        # Check 1st: if tender is already in database, skip it (bring only non-existing IDs)
                        if portal_id in existing_portal_ids:
                            processed_count += 1
                            if progress_callback:
                                try:
                                    await progress_callback("bdc_ingested", {
                                        "phase": "bdc_item",
                                        "processed_count": processed_count,
                                        "newly_ingested_count": newly_ingested_count,
                                        "is_new": False,
                                        "portal_id": portal_id,
                                        "reference": card.get("reference", f"#{portal_id}"),
                                        "title": card.get("title", "Consultation BDC"),
                                        "buyer": card.get("buyer_name", "Acheteur Public"),
                                        "line_items_count": 0,
                                        "score": 0.0,
                                        "verdict": "EN_BASE",
                                        "step_description": f"Phase 3 : BDC #{portal_id} déjà indexé en base locale (ignoré)."
                                    })
                                except Exception:
                                    pass
                            continue

                        # Check 1st directly against DB before calling network fetch
                        if await service.tender_exists(portal_id):
                            existing_portal_ids.add(portal_id)
                            processed_count += 1
                            continue

                        # Emit BDC loading event before fetching detail
                        if progress_callback:
                            try:
                                await progress_callback("bdc_loading", {
                                    "phase": "bdc_loading",
                                    "portal_id": portal_id,
                                    "reference": card.get("reference", f"#{portal_id}"),
                                    "title": card.get("title", "Consultation BDC")[:60],
                                    "buyer": card.get("buyer_name", "Acheteur Public"),
                                    "step_description": f"Phase 3 : Extraction fiche & devis BDC #{portal_id} : « {card.get('title', '')[:35]} »..."
                                })
                            except Exception:
                                pass

                        # Fetch detail and accordion line items
                        try:
                            raw_detail, detail_data = await service.detail_spider.fetch_detail(portal_id)
                            tender = await service.ingest_tender_detail(detail_data, raw_log=raw_detail)
                            await session.commit()
                            processed_count += 1
                            newly_ingested_count += 1
                            existing_portal_ids.add(portal_id)

                            # Evaluate against each profile
                            top_score = 0.0
                            top_verdict = "NO-GO"
                            for profile in profiles:
                                cascade_res = await scoring_engine.evaluate_tender(detail_data, profile)
                                if cascade_res.overall_score > top_score:
                                    top_score = cascade_res.overall_score
                                    top_verdict = cascade_res.decision_recommendation
                                
                                is_high_fit = (
                                    cascade_res.decision_recommendation == "GO" 
                                    or cascade_res.overall_score >= settings.alert_min_score
                                )
                                if is_high_fit:
                                    if send_emails and settings.alert_enable_email and email_dispatcher:
                                        sent_mail = await email_dispatcher.send_decision_card(detail_data, cascade_res, profile)
                                        if sent_mail:
                                            alerts_sent += 1
                                    if settings.alert_enable_webhook:
                                        await webhook_dispatcher.send_notification(detail_data, cascade_res, profile)

                            if progress_callback:
                                try:
                                    await progress_callback("bdc_ingested", {
                                        "phase": "bdc_item",
                                        "portal_id": portal_id,
                                        "first_bdc_id": first_portal_id,
                                        "last_bdc_id": last_portal_id,
                                        "processed_count": processed_count,
                                        "newly_ingested_count": newly_ingested_count,
                                        "is_new": True,
                                        "estimated_total": max_pages * 50,
                                        "reference": detail_data.get("reference", ""),
                                        "title": detail_data.get("title", "")[:45],
                                        "buyer": detail_data.get("buyer_name", "Acheteur Public"),
                                        "line_items_count": len(detail_data.get("line_items", [])),
                                        "score": round(top_score, 1),
                                        "verdict": top_verdict,
                                        "step_description": f"Phase 3 : Ingestion BDC #{portal_id} : « {detail_data.get('title', '')[:35]} » ({len(detail_data.get('line_items', []))} articles) [{top_verdict}]"
                                    })
                                except Exception:
                                    pass

                        except Exception as e:
                            logger.error(f"Failed to process historical tender #{portal_id}: {e}")
                            await session.rollback()

                except Exception as e:
                    logger.error(f"Failed to crawl historical listing page {page}: {e}")
                    if page == effective_start_page and processed_count == 0:
                        raise
                    break

            # Persist updated Seeker position for this period/year
            try:
                s_parsed = parse_flexible_date(start_date)
                e_parsed = parse_flexible_date(end_d) or s_parsed
                yr_key = (s_parsed.year if s_parsed else datetime.now().year)
                if e_parsed and s_parsed and s_parsed.year != e_parsed.year:
                    yr_key = e_parsed.year
                new_db_cnt = db_count_before + newly_ingested_count
                cov_pct = (
                    round(min(100.0, (new_db_cnt / portal_total_range) * 100.0), 1)
                    if portal_total_range and portal_total_range > 0
                    else 0.0
                )
                is_done = bool(
                    reached_end
                    or (portal_total_range is not None and portal_total_range > 0 and new_db_cnt >= portal_total_range)
                )
                next_pg = 1 if is_done else max(1, last_page_scanned + 1)
                await save_seeker_position(
                    {
                        "domain": "bdc",
                        "year": yr_key,
                        "db_count": new_db_cnt,
                        "portal_total": portal_total_range,
                        "missing_estimate": 0 if is_done else max(0, (portal_total_range or 0) - new_db_cnt),
                        "coverage_pct": 100.0 if is_done else cov_pct,
                        "status": "complete" if is_done else "partial",
                        "total_pages": total_pages_range,
                        "last_page_scanned": max(0, last_page_scanned),
                        "next_start_page": next_pg,
                        "last_date_reached": last_date_reached,
                        "last_portal_id": last_portal_id,
                        "last_batch_id": batch_id,
                        "method": "historical_crawl",
                    },
                    session=session,
                )
                await session.commit()
            except Exception as e_sp:
                logger.debug(f"[HistoricalBDC] Failed to save seeker position: {e_sp}")

    finally:
        await client.close()

    duration = (datetime.now() - start_time).total_seconds()
    logger.info(
        f"Historical crawl cycle finished in {duration:.1f}s. "
        f"Processed {processed_count} tenders ({start_date} -> {end_d}, pages {effective_start_page}..{max(effective_start_page, last_page_scanned)})."
    )

    if progress_callback:
        try:
            next_pg_cb = 1 if reached_end else max(1, last_page_scanned + 1)
            await progress_callback("cycle_completed", {
                "phase": "completed",
                "processed_count": processed_count,
                "newly_ingested_count": newly_ingested_count,
                "first_bdc_id": first_portal_id,
                "last_bdc_id": last_portal_id,
                "start_page": effective_start_page,
                "last_page_scanned": max(0, last_page_scanned),
                "next_start_page": next_pg_cb,
                "last_date_reached": last_date_reached,
                "portal_total": portal_total_range,
                "duration": duration,
                "alerts_sent": alerts_sent,
                "step_description": (
                    f"Phase 4 : Lot historique terminé. +{newly_ingested_count} nouveaux BDC "
                    f"({start_date} → {end_d}, p.{effective_start_page}..{max(effective_start_page, last_page_scanned)}) en {duration:.1f}s"
                ),
            })
        except Exception:
            pass

async def wait_for_database_ready(max_retries: int = 30, retry_delay: float = 3.0):
    """
    Waits for the database to be reachable and migrations applied before starting the crawl.
    """
    logger.info("Checking database readiness and migrations...")
    for attempt in range(1, max_retries + 1):
        try:
            async with async_session_factory() as session:
                from sqlalchemy import text
                result = await session.execute(text("SELECT to_regclass('public.tenders');"))
                table_exists = result.scalar()
                if table_exists:
                    logger.info("Database connection healthy and schema tables detected.")
                    return True
                logger.info(f"Database reachable but migrations still pending (attempt {attempt}/{max_retries}). Waiting {retry_delay}s...")
        except Exception as e:
            logger.info(f"Database not ready yet ({e}) (attempt {attempt}/{max_retries}). Waiting {retry_delay}s...")
        await asyncio.sleep(retry_delay)
    
    logger.warning("Database readiness wait timed out. Proceeding anyway...")
    return False

async def run_awards_crawl_cycle(
    max_pages: int = 5,
    page_size: int = 50,
    date_start: str = None,
    date_end: str = None,
    progress_callback = None
):
    """
    Executes an autonomous awards synchronization cycle against the Moroccan
    Procurement results archive (/bdc/entreprise/consultation/resultat).
    """
    from src.ingestion.awards.pipeline import AwardsIngestionPipeline
    pipeline = AwardsIngestionPipeline()
    return await pipeline.run(
        max_pages=max_pages,
        page_size=page_size,
        date_start=date_start,
        date_end=date_end,
        progress_callback=progress_callback,
        triggered_by="Daemon / Scheduler"
    )

async def _run_daily_digest_for_tenant(
    *,
    tenant_id: Optional[object],
    min_score: Optional[float] = None,
    digest_date: Optional[str] = None,
    session_factory=None,
    email_dispatcher: Optional[EmailDispatcher] = None,
    scheduled_only: bool = False,
) -> dict:
    """Runs procurement digest strictly isolated to a single tenant workspace, respecting company & user policies."""
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.engine.email_policy import (
        is_digest_slot_due,
        load_company_email_policy,
        load_user_email_override,
        resolve_effective_email_config,
        tender_matches_effective_policy,
    )
    from src.models.notification import NotificationPreference
    from src.models.tenant import DEFAULT_TENANT_ID, Tenant
    from src.models.user import User as DBUser

    tid = parse_tenant_uuid(tenant_id, default=DEFAULT_TENANT_ID)
    threshold = float(min_score if min_score is not None else settings.alert_min_score)
    tz = ZoneInfo(settings.digest_timezone)
    now_local = datetime.now(tz)
    today_str = digest_date or now_local.strftime("%Y-%m-%d")
    now_utc = datetime.now(timezone.utc)
    sf = session_factory or async_session_factory
    dispatcher = email_dispatcher or EmailDispatcher()

    from src.engine.ai_diagnostician import AIAvisDiagnostician
    from src.engine.opportunity_xyz import fetch_market_context_for_tender

    with use_tenant_context(tid):
        all_tenant_profiles = []
        try:
            all_tenant_profiles = load_all_profiles(tenant_id=tid)
        except Exception:
            all_tenant_profiles = []
        try:
            target_profile = load_profile("software_data", tenant_id=tid)
        except Exception:
            target_profile = all_tenant_profiles[0] if all_tenant_profiles else None

        scoring_engine = ScoringCascadeEngine()
        digest_items = []

        def _norm_utc(dt_val: Optional[datetime]) -> Optional[datetime]:
            if dt_val is None:
                return None
            if dt_val.tzinfo is None:
                return dt_val.replace(tzinfo=timezone.utc)
            return dt_val.astimezone(timezone.utc)

        async with sf() as session:
            # 1. Fetch already-notified logs strictly for this tenant
            sent_res = await session.execute(
                select(DailyAlertLog).where(DailyAlertLog.tenant_id == tid)
            )
            sent_logs_map = {}
            for row in sent_res.scalars().all():
                if isinstance(row, int):
                    sent_logs_map[int(row)] = None
                elif getattr(row, "portal_id", None) is not None:
                    sent_logs_map[int(row.portal_id)] = row

            # 2. Fetch active tenders with deadline in the future
            stmt = (
                select(Tender)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(Tender.status == "active", Tender.deadline_at > now_utc)
                .order_by(Tender.deadline_at.asc())
            )
            tenders_res = await session.execute(stmt)
            active_tenders = tenders_res.scalars().all()

            ao_ids = [t.portal_id for t in active_tenders if getattr(t, "source_type", "bdc") == "ao"]
            ao_map = {}
            if ao_ids:
                ao_res = await session.execute(select(AoDetail).where(AoDetail.tender_id.in_(ao_ids)))
                for aod in ao_res.scalars().all():
                    vis_dt = getattr(aod, "visite_date", None)
                    ao_map[int(aod.tender_id)] = {
                        "ref_consultation": aod.ref_consultation,
                        "estimation_mad": float(aod.estimation_mad) if aod.estimation_mad is not None else None,
                        "caution_provisoire_mad": float(aod.caution_provisoire_mad) if aod.caution_provisoire_mad is not None else None,
                        "attribution_mode": aod.attribution_mode,
                        "procedure_type": getattr(aod, "procedure_type", None),
                        "visite_obligatoire": bool(getattr(aod, "visite_obligatoire", False)),
                        "visite_date": vis_dt.isoformat() if isinstance(vis_dt, datetime) else (str(vis_dt) if vis_dt else None),
                        "dce_status": getattr(aod, "dce_status", None),
                        "lots": aod.lots or [],
                        "portal_detail_url": aod.portal_detail_url,
                    }

            def _extract_email_risks(
                t_obj: Tender,
                t_dict: Dict[str, Any],
                t_src: str,
                ao_inf: Optional[Dict[str, Any]],
                base_flags: list[str],
            ) -> tuple[list[str], list[str]]:
                flags = [str(f) for f in (base_flags or []) if f]
                seen_low = {f.lower() for f in flags}
                unreadable: list[str] = []

                def _add_flag(msg: str) -> None:
                    if msg.lower() not in seen_low:
                        seen_low.add(msg.lower())
                        flags.append(msg)

                if t_src == "ao" and ao_inf:
                    if ao_inf.get("visite_obligatoire"):
                        vd = str(ao_inf.get("visite_date") or "")[:10]
                        _add_flag(f"Visite des lieux obligatoire{(' (' + vd + ')') if vd else ''}")
                    dce_st = str(ao_inf.get("dce_status") or "").strip().lower()
                    if dce_st not in ("parsed", "ready", "done"):
                        unreadable.append("DCE non lu (vérifier RC/CPS)")
                elif getattr(t_obj, "attachment_available", False):
                    unreadable.append("Pièce jointe / avis officiel à lire")

                li_joined = " ".join(str(li.get("designation") or "") + " " + str(li.get("technical_specs") or "") for li in (t_dict.get("line_items") or []))
                corpus = f"{t_dict.get('title') or ''} {li_joined}".lower()
                if "visite des lieux" in corpus and "visite" not in " ".join(seen_low):
                    _add_flag("Visite des lieux mentionnée")
                if "échantillon" in corpus or "echantillon" in corpus:
                    _add_flag("Échantillon requis / mentionné")
                if "agrément" in corpus or "agrement" in corpus:
                    _add_flag("Agrément / autorisation mentionné(e)")
                if "certification" in corpus or "iso " in corpus:
                    _add_flag("Certification exigée / mentionnée")
                if ("garantie" in corpus) and ("an" in corpus or "mois" in corpus):
                    _add_flag("Garantie contractuelle mentionnée")
                return flags, unreadable

            from src.engine.ao_scorer import evaluate_ao_lots

            # Optional Tenant + Members + Personal Email Overrides resolution (gracefully skipped on 2-query mocked unit tests)
            tenant_obj: Optional[Tenant] = None
            tenant_users: list[DBUser] = []
            prefs_by_email: dict[str, NotificationPreference] = {}
            try:
                t_row = (await session.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
                if isinstance(t_row, Tenant):
                    tenant_obj = t_row
                    u_rows = (
                        await session.execute(
                            select(DBUser).where(
                                DBUser.tenant_id == tid,
                                DBUser.is_active.is_(True),
                                DBUser.is_platform_admin.is_(False),
                            )
                        )
                    ).scalars().all()
                    if isinstance(u_rows, list):
                        tenant_users = [
                            u for u in u_rows
                            if isinstance(u, DBUser) and getattr(u, "email_verified", True) is not False
                        ]
                    p_rows = (
                        await session.execute(
                            select(NotificationPreference).where(NotificationPreference.tenant_id == tid)
                        )
                    ).scalars().all()
                    if isinstance(p_rows, list):
                        prefs_by_email = {
                            (p.user_email or "").strip().lower(): p
                            for p in p_rows
                            if getattr(p, "user_email", None)
                        }
            except (StopIteration, Exception):
                tenant_obj = None

            # Policy-driven multi-recipient path when running against a real Tenant record
            if tenant_obj is not None:
                if not getattr(tenant_obj, "is_active", True):
                    return {"sent": False, "count": 0, "digest_date": today_str, "tenant_id": str(tid), "reason": "tenant_inactive"}

                t_settings = dict(getattr(tenant_obj, "settings", None) or {})
                policy = load_company_email_policy(t_settings)
                if not policy.enabled:
                    return {"sent": False, "count": 0, "digest_date": today_str, "tenant_id": str(tid), "reason": "company_emails_disabled"}

                fallback_pids = [p.profile_id for p in all_tenant_profiles[:1]] or ["software_data"]
                notif_map = t_settings.get("notification_emails") if isinstance(t_settings.get("notification_emails"), dict) else {}
                sent_slots_map = dict(t_settings.get("email_digest_slots") or {})
                sent_log_by_recipient = dict(t_settings.get("email_digest_sent_log") or {})

                from src.alerts.email_dispatcher import is_valid_email
                from src.models.tenant import DEFAULT_TENANT_ID

                plans = []
                seen_targets: set[str] = set()
                selected_set = {em.strip().lower() for em in policy.selected_member_emails}
                if policy.recipient_mode == "shared_inbox" and policy.shared_inbox_email:
                    shared_addr = policy.shared_inbox_email.strip().lower()
                    if is_valid_email(shared_addr):
                        eff_shared = resolve_effective_email_config(policy, None, fallback_profiles=fallback_pids)
                        plans.append((shared_addr, shared_addr, eff_shared, tenant_obj.company_name))
                        seen_targets.add(shared_addr)
                    else:
                        logger.warning(f"[DailyDigest:{tid}] Skipping invalid shared_inbox_email: {shared_addr}")
                else:
                    for u in tenant_users:
                        acct = (u.email or "").strip().lower()
                        if not acct:
                            continue
                        if policy.recipient_mode == "admins_only" and u.role != "admin":
                            continue
                        if policy.recipient_mode == "selected_members" and acct not in selected_set:
                            continue
                        u_ovr = load_user_email_override(t_settings, acct, pref=prefs_by_email.get(acct))
                        target_addr = (u_ovr.target_email or notif_map.get(acct) or acct).strip().lower()
                        if not target_addr or target_addr in seen_targets:
                            continue
                        if not is_valid_email(target_addr):
                            logger.warning(f"[DailyDigest:{tid}] Skipping invalid recipient '{target_addr}' for account '{acct}'.")
                            continue
                        seen_targets.add(target_addr)
                        u_fallback = [u.default_profile] if u.default_profile else fallback_pids
                        eff_cfg = resolve_effective_email_config(policy, u_ovr, fallback_profiles=u_fallback)
                        plans.append((acct, target_addr, eff_cfg, tenant_obj.company_name))

                for cc_addr in policy.cc_emails:
                    cc_clean = cc_addr.strip().lower()
                    if cc_clean and cc_clean not in seen_targets:
                        if not is_valid_email(cc_clean):
                            logger.warning(f"[DailyDigest:{tid}] Skipping invalid cc_email: {cc_clean}")
                            continue
                        seen_targets.add(cc_clean)
                        eff_cc = resolve_effective_email_config(policy, None, fallback_profiles=fallback_pids)
                        plans.append((cc_clean, cc_clean, eff_cc, tenant_obj.company_name))

                # Global ALERT_RECIPIENT_EMAIL fallback applies strictly to DEFAULT_TENANT_ID
                # so no other tenant ever routes digests to (or logs) the platform operator's inbox.
                if (
                    tid == DEFAULT_TENANT_ID
                    and not plans
                    and dispatcher.recipient
                    and dispatcher.recipient != "unconfigured"
                    and is_valid_email(dispatcher.recipient)
                ):
                    eff_fb = resolve_effective_email_config(policy, None, fallback_profiles=fallback_pids)
                    plans.append(("__default__", dispatcher.recipient, eff_fb, tenant_obj.company_name))

                due_plans = []
                for acct_key, target_addr, eff_cfg, label in plans:
                    slot_key = f"{today_str}:manual"
                    if scheduled_only:
                        slot_tz = ZoneInfo(eff_cfg.get("timezone") or settings.digest_timezone)
                        slot_now = datetime.now(slot_tz)
                        is_due, resolved_slot = is_digest_slot_due(
                            eff_cfg,
                            slot_now,
                            already_sent_slots=sent_slots_map,
                            recipient_key=acct_key,
                        )
                        if not is_due or not resolved_slot:
                            continue
                        slot_key = resolved_slot
                    due_plans.append((acct_key, target_addr, eff_cfg, slot_key, label))

                if not due_plans:
                    return {"sent": False, "count": 0, "digest_date": today_str, "tenant_id": str(tid), "reason": "no_due_recipients"}

                # Cache tender diagnostics & profile scores across recipients in this tenant
                profile_by_id = {p.profile_id: p for p in all_tenant_profiles}
                needed_pids = {pid for _, _, cfg, _, _ in due_plans for pid in (cfg.get("profile_ids") or [])}
                for npid in needed_pids:
                    if npid not in profile_by_id:
                        try:
                            profile_by_id[npid] = load_profile(npid, tenant_id=tid)
                        except Exception:
                            pass

                prepared_tenders = []
                cascade_cache: dict[tuple[int, str], tuple[float, list]] = {}
                for t in active_tenders:
                    t_source = (getattr(t, "source_type", "bdc") or "bdc").lower()
                    ao_info = ao_map.get(t.portal_id)
                    tender_dict = {
                        "portal_id": t.portal_id,
                        "reference": t.reference,
                        "title": t.title,
                        "buyer_name": t.buyer.official_name if t.buyer else "Acheteur Inconnu",
                        "execution_location": t.execution_location or "Maroc",
                        "normalized_region": getattr(t, "normalized_region", None),
                        "main_category": t.main_category,
                        "prestation_type": t.prestation_type,
                        "status": t.status,
                        "estimation_mad": ao_info.get("estimation_mad") if ao_info else None,
                        "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
                        "line_items": [
                            {
                                "item_order": li.item_order,
                                "designation": li.designation,
                                "technical_specs": li.technical_specs,
                                "quantity": float(li.quantity) if li.quantity is not None else 1.0,
                                "unit": li.unit or "U",
                            }
                            for li in sorted(t.line_items, key=lambda x: x.item_order)
                        ],
                    }
                    diag = AIAvisDiagnostician.diagnose_tender(tender_dict)
                    ai_score = float(diag.matching_rate or 0.0)
                    if t_source == "ao" and ao_info:
                        ao_eval = evaluate_ao_lots(tender_dict, ao_info)
                        ai_score = max(ai_score, float(ao_eval.get("best_lot_score", 0.0)))
                    prepared_tenders.append((t, t_source, ao_info, tender_dict, diag, ai_score))

                any_sent = False
                max_sent_count = 0
                headroom_cache: dict[int, Optional[float]] = {}
                for acct_key, target_addr, eff_cfg, slot_key, label in due_plans:
                    rec_log = dict(sent_log_by_recipient.get(acct_key) or {})
                    user_items = []
                    for t, t_source, ao_info, tender_dict, diag, ai_score in prepared_tenders:
                        pid_int = int(t.portal_id)
                        pid_str = str(pid_int)
                        curr_dl = _norm_utc(t.deadline_at)
                        curr_dl_iso = curr_dl.isoformat() if curr_dl else ""

                        alert_reason = "new"
                        if pid_str in rec_log:
                            prev_iso = str(rec_log[pid_str] or "")
                            if not prev_iso or prev_iso == curr_dl_iso:
                                continue
                            if not eff_cfg.get("include_deadline_extensions", True):
                                continue
                            alert_reason = "deadline_extended"
                        elif not rec_log and acct_key == "__default__" and pid_int in sent_logs_map:
                            ex_log = sent_logs_map[pid_int]
                            if ex_log is None:
                                continue
                            prev_dl = _norm_utc(getattr(ex_log, "last_alerted_deadline_at", None))
                            if prev_dl is None or curr_dl is None or prev_dl == curr_dl:
                                continue
                            if not eff_cfg.get("include_deadline_extensions", True):
                                continue
                            alert_reason = "deadline_extended"
                        elif not eff_cfg.get("include_new_offers", True):
                            continue

                        cascade_score = 0.0
                        red_flags: list[str] = []
                        for p_id in eff_cfg.get("profile_ids") or []:
                            prof_obj = profile_by_id.get(p_id)
                            if prof_obj is None:
                                continue
                            ck = (pid_int, p_id)
                            if ck not in cascade_cache:
                                cres = await scoring_engine.evaluate_tender(tender_dict, prof_obj)
                                cascade_cache[ck] = (float(cres.overall_score or 0.0), list(cres.red_flags or []))
                            sc_v, rf_v = cascade_cache[ck]
                            if sc_v >= cascade_score:
                                cascade_score = sc_v
                                red_flags = rf_v

                        best_score = max(ai_score, cascade_score)
                        if not tender_matches_effective_policy(
                            tender_dict,
                            source_type=t_source,
                            best_score=best_score,
                            deadline_dt=t.deadline_at,
                            effective_cfg=eff_cfg,
                            now_utc=now_utc,
                        ):
                            continue

                        if pid_int not in headroom_cache:
                            mkt_info: Dict[str, Any] = {}
                            hr_val = None
                            try:
                                mkt_info = await fetch_market_context_for_tender(session, t) or {}
                                if t_source != "ao":
                                    spent_ytd = mkt_info.get("buyer_spent_ytd_mad")
                                    hr_val = max(0.0, 500000.0 - spent_ytd) if spent_ytd is not None else None
                            except Exception:
                                hr_val = None
                            headroom_cache[pid_int] = (hr_val, mkt_info)
                        hr_cached, mkt_cached = headroom_cache[pid_int]
                        eff_flags, unread_files = _extract_email_risks(t, tender_dict, t_source, ao_info, red_flags)

                        p_url = (
                            ao_info["portal_detail_url"]
                            if (t_source == "ao" and ao_info and ao_info.get("portal_detail_url"))
                            else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{t.portal_id}"
                        )
                        user_items.append({
                            **tender_dict,
                            "source_type": t_source,
                            "ao_detail": ao_info,
                            "portal_url": p_url,
                            "ai_score": ai_score,
                            "cascade_score": cascade_score,
                            "ai_domain": diag.primary_domain,
                            "art91_headroom_mad": hr_cached,
                            "art91_sector_remaining_mad": mkt_cached.get("art91_sector_remaining_mad"),
                            "art91_sector_pct": mkt_cached.get("art91_sector_pct"),
                            "art91_sector_label": mkt_cached.get("art91_sector_label"),
                            "buyer_sector_bdc": mkt_cached.get("buyer_sector_bdc"),
                            "buyer_total_bdc": mkt_cached.get("buyer_total_bdc"),
                            "buyer_ytd_bdc": mkt_cached.get("buyer_ytd_bdc"),
                            "buyer_sector_ao": mkt_cached.get("buyer_sector_ao"),
                            "buyer_total_ao": mkt_cached.get("buyer_total_ao"),
                            "buyer_top_competitors": mkt_cached.get("buyer_top_competitors") or [],
                            "incumbent_share_pct": mkt_cached.get("incumbent_share_pct"),
                            "similar_awards_median_mad": mkt_cached.get("similar_awards_median_mad"),
                            "similar_awards_count": mkt_cached.get("similar_awards_count", 0),
                            "red_flags": eff_flags,
                            "unreadable_files": unread_files,
                            "deadline_dt": t.deadline_at,
                            "alert_reason": alert_reason,
                        })

                    user_items.sort(
                        key=lambda x: (-max(x["ai_score"], x["cascade_score"]), x.get("deadline_at", ""))
                    )
                    cap = int(eff_cfg.get("max_offers_per_email") or 15)
                    user_items = user_items[:cap]
                    if not user_items:
                        continue

                    sent_ok = await dispatcher.send_daily_digest(
                        user_items,
                        digest_date=today_str,
                        min_score=float(eff_cfg.get("min_score_bdc", threshold)),
                        min_score_ao=float(eff_cfg.get("min_score_ao", eff_cfg.get("min_score_bdc", threshold))),
                        recipient_override=target_addr,
                        profile_name=label,
                    )
                    if sent_ok:
                        any_sent = True
                        max_sent_count = max(max_sent_count, len(user_items))
                        sent_slots_map[acct_key] = slot_key
                        for item in user_items:
                            pid = int(item["portal_id"])
                            dl_obj = item.get("deadline_dt")
                            rec_log[str(pid)] = _norm_utc(dl_obj).isoformat() if dl_obj else today_str
                            existing = sent_logs_map.get(pid)
                            if existing is not None:
                                existing.ai_score = round(float(item["ai_score"]), 2)
                                existing.cascade_score = round(float(item["cascade_score"]), 2)
                                existing.digest_date = today_str
                                existing.recipient_email = target_addr
                                existing.sent_at = now_utc
                                existing.last_alerted_deadline_at = dl_obj
                                existing.last_alert_reason = item.get("alert_reason", "deadline_extended")
                            else:
                                new_log = DailyAlertLog(
                                    tenant_id=tid,
                                    portal_id=pid,
                                    ai_score=round(float(item["ai_score"]), 2),
                                    cascade_score=round(float(item["cascade_score"]), 2),
                                    digest_date=today_str,
                                    recipient_email=target_addr,
                                    last_alerted_deadline_at=dl_obj,
                                    last_alert_reason=item.get("alert_reason", "new"),
                                )
                                sent_logs_map[pid] = new_log
                                session.add(new_log)
                        # Cap per-recipient dedup dict cleanly at 1500 newest keys
                        if len(rec_log) > 1500:
                            rec_log = dict(list(rec_log.items())[-1200:])
                        sent_log_by_recipient[acct_key] = rec_log

                t_settings["email_digest_slots"] = sent_slots_map
                t_settings["email_digest_sent_log"] = sent_log_by_recipient
                tenant_obj.settings = t_settings
                await session.commit()
                if any_sent and not scheduled_only:
                    try:
                        from src.ingestion.coordinator import IngestionCoordinator
                        await IngestionCoordinator.set_watermark(
                            session, "daily_digest", last_run_date=today_str, last_status="completed",
                        )
                        await session.commit()
                    except Exception:
                        pass
                return {"sent": any_sent, "count": max_sent_count, "digest_date": today_str, "tenant_id": str(tid)}

            for t in active_tenders:
                pid_int = int(t.portal_id)
                alert_reason = "new"
                existing_log = sent_logs_map.get(pid_int)
                if pid_int in sent_logs_map:
                    if existing_log is None:
                        continue
                    prev_dl = _norm_utc(getattr(existing_log, "last_alerted_deadline_at", None))
                    curr_dl = _norm_utc(t.deadline_at)
                    if prev_dl is None or curr_dl is None or prev_dl == curr_dl:
                        continue
                    alert_reason = "deadline_extended"

                tender_dict = {
                    "portal_id": t.portal_id,
                    "reference": t.reference,
                    "title": t.title,
                    "buyer_name": t.buyer.official_name if t.buyer else "Acheteur Inconnu",
                    "execution_location": t.execution_location or "Maroc",
                    "main_category": t.main_category,
                    "prestation_type": t.prestation_type,
                    "status": t.status,
                    "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
                    "line_items": [
                        {
                            "item_order": li.item_order,
                            "designation": li.designation,
                            "technical_specs": li.technical_specs,
                            "quantity": float(li.quantity) if li.quantity is not None else 1.0,
                            "unit": li.unit or "U",
                        }
                        for li in sorted(t.line_items, key=lambda x: x.item_order)
                    ],
                }

                diag = AIAvisDiagnostician.diagnose_tender(tender_dict)
                ai_score = float(diag.matching_rate or 0.0)
                t_source = getattr(t, "source_type", "bdc") or "bdc"
                ao_info = ao_map.get(t.portal_id)
                if t_source == "ao" and ao_info:
                    ao_eval = evaluate_ao_lots(tender_dict, ao_info)
                    ai_score = max(ai_score, float(ao_eval.get("best_lot_score", 0.0)))

                cascade_score = 0.0
                red_flags = []
                if target_profile is not None:
                    cascade_res = await scoring_engine.evaluate_tender(tender_dict, target_profile)
                    cascade_score = float(cascade_res.overall_score or 0.0)
                    red_flags = list(cascade_res.red_flags or [])

                if ai_score < threshold and cascade_score < threshold:
                    continue

                headroom = None
                mkt: Dict[str, Any] = {}
                try:
                    mkt = await fetch_market_context_for_tender(session, t) or {}
                    if t_source != "ao":
                        spent_ytd = mkt.get("buyer_spent_ytd_mad")
                        headroom = max(0.0, 500000.0 - spent_ytd) if spent_ytd is not None else None
                except Exception:
                    headroom = None
                eff_flags, unread_files = _extract_email_risks(t, tender_dict, t_source, ao_info, red_flags)

                p_url = (
                    ao_info["portal_detail_url"]
                    if (t_source == "ao" and ao_info and ao_info.get("portal_detail_url"))
                    else f"https://www.marchespublics.gov.ma/bdc/entreprise/consultation/show/{t.portal_id}"
                )

                digest_items.append({
                    **tender_dict,
                    "source_type": t_source,
                    "ao_detail": ao_info,
                    "portal_url": p_url,
                    "ai_score": ai_score,
                    "cascade_score": cascade_score,
                    "ai_domain": diag.primary_domain,
                    "art91_headroom_mad": headroom,
                    "art91_sector_remaining_mad": mkt.get("art91_sector_remaining_mad"),
                    "art91_sector_pct": mkt.get("art91_sector_pct"),
                    "art91_sector_label": mkt.get("art91_sector_label"),
                    "buyer_sector_bdc": mkt.get("buyer_sector_bdc"),
                    "buyer_total_bdc": mkt.get("buyer_total_bdc"),
                    "buyer_ytd_bdc": mkt.get("buyer_ytd_bdc"),
                    "buyer_sector_ao": mkt.get("buyer_sector_ao"),
                    "buyer_total_ao": mkt.get("buyer_total_ao"),
                    "buyer_top_competitors": mkt.get("buyer_top_competitors") or [],
                    "incumbent_share_pct": mkt.get("incumbent_share_pct"),
                    "similar_awards_median_mad": mkt.get("similar_awards_median_mad"),
                    "similar_awards_count": mkt.get("similar_awards_count", 0),
                    "red_flags": eff_flags,
                    "unreadable_files": unread_files,
                    "deadline_dt": t.deadline_at,
                    "alert_reason": alert_reason,
                })

            # Sort highest score first, then earliest deadline
            digest_items.sort(
                key=lambda x: (-max(x["ai_score"], x["cascade_score"]), x.get("deadline_at", ""))
            )

            if not digest_items:
                logger.info(f"[DailyDigest:{tid}] 0 new active tenders >= {threshold:.0f}% for {today_str}.")
                return {"sent": False, "count": 0, "digest_date": today_str, "tenant_id": str(tid)}

            sent_ok = await dispatcher.send_daily_digest(digest_items, digest_date=today_str, min_score=threshold)
            if sent_ok:
                for item in digest_items:
                    pid = int(item["portal_id"])
                    existing = sent_logs_map.get(pid)
                    if existing is not None:
                        existing.ai_score = round(float(item["ai_score"]), 2)
                        existing.cascade_score = round(float(item["cascade_score"]), 2)
                        existing.digest_date = today_str
                        existing.recipient_email = dispatcher.recipient
                        existing.sent_at = now_utc
                        existing.last_alerted_deadline_at = item.get("deadline_dt")
                        existing.last_alert_reason = item.get("alert_reason", "deadline_extended")
                    else:
                        session.add(DailyAlertLog(
                            tenant_id=tid,
                            portal_id=pid,
                            ai_score=round(float(item["ai_score"]), 2),
                            cascade_score=round(float(item["cascade_score"]), 2),
                            digest_date=today_str,
                            recipient_email=dispatcher.recipient,
                            last_alerted_deadline_at=item.get("deadline_dt"),
                            last_alert_reason=item.get("alert_reason", "new"),
                        ))
                await session.commit()
                try:
                    from src.ingestion.coordinator import IngestionCoordinator
                    await IngestionCoordinator.set_watermark(
                        session, "daily_digest", last_run_date=today_str, last_status="completed",
                    )
                    await session.commit()
                except Exception:
                    try:
                        import inspect
                        rb = session.rollback()
                        if inspect.isawaitable(rb):
                            await rb
                    except Exception:
                        pass
                logger.info(f"[DailyDigest:{tid}] Dispatched {len(digest_items)} offers >= {threshold:.0f}% for {today_str}.")
            return {"sent": bool(sent_ok), "count": len(digest_items), "digest_date": today_str, "tenant_id": str(tid)}


async def run_daily_digest_job(
    min_score: Optional[float] = None,
    digest_date: Optional[str] = None,
    session_factory=None,
    email_dispatcher: Optional[EmailDispatcher] = None,
    tenant_id: Optional[object] = None,
    scheduled_only: bool = False,
) -> dict:
    """Evaluates active matched tenders per tenant and dispatches non-duplicate daily digests."""
    from src.core.tenant_context import parse_tenant_uuid
    from src.models.tenant import DEFAULT_TENANT_ID, Tenant
    from src.database.session import system_db_session

    if tenant_id is not None or session_factory is not None:
        return await _run_daily_digest_for_tenant(
            tenant_id=tenant_id or DEFAULT_TENANT_ID,
            min_score=min_score,
            digest_date=digest_date,
            session_factory=session_factory,
            email_dispatcher=email_dispatcher,
            scheduled_only=scheduled_only,
        )

    tenant_ids = []
    try:
        async with system_db_session() as sys_session:
            t_rows = (
                await sys_session.execute(
                    select(Tenant.id).where(Tenant.is_active.is_(True))
                )
            ).scalars().all()
            tenant_ids = [parse_tenant_uuid(tid) for tid in t_rows]
    except Exception as exc:
        logger.debug(f"[DailyDigest] Tenant discovery fallback to DEFAULT_TENANT_ID: {exc}")

    if not tenant_ids:
        tenant_ids = [DEFAULT_TENANT_ID]

    per_tenant = []
    total_count = 0
    any_sent = False
    resolved_date = digest_date or datetime.now(ZoneInfo(settings.digest_timezone)).strftime("%Y-%m-%d")

    for tid in dict.fromkeys(tenant_ids):
        try:
            res = await _run_daily_digest_for_tenant(
                tenant_id=tid,
                min_score=min_score,
                digest_date=resolved_date,
                session_factory=session_factory,
                email_dispatcher=email_dispatcher,
                scheduled_only=scheduled_only,
            )
            per_tenant.append(res)
            total_count += int(res.get("count") or 0)
            any_sent = any_sent or bool(res.get("sent"))
        except Exception as exc:
            logger.error(f"[DailyDigest:{tid}] Tenant digest failed cleanly: {exc}")
            per_tenant.append({"sent": False, "count": 0, "digest_date": resolved_date, "tenant_id": str(tid), "error": str(exc)})

    if len(per_tenant) == 1:
        return per_tenant[0]
    return {
        "sent": any_sent,
        "count": total_count,
        "digest_date": resolved_date,
        "tenants_processed": len(per_tenant),
        "results": per_tenant,
    }


async def run_ao_crawl_cycle(
    max_pages: int = 130,
    include_awards: bool = True,
    triggered_by: str = "System",
    full_backfill: bool = False,
) -> dict:
    """Executes an isolated Appels d'Offres (AO) ingestion & scoring cycle."""
    from src.ingestion.ao.pipeline import ao_ingestion_manager
    return await ao_ingestion_manager.run(
        max_pages=max_pages,
        include_awards=include_awards,
        triggered_by=triggered_by,
        full_backfill=bool(full_backfill or max_pages >= 20),
    )


async def dispatch_unified_arq_tick(
    now_local: datetime,
    dispatched_slots: set[str],
    *,
    pages: int = 5,
    watermarks: Optional[dict[str, Optional[str]]] = None,
    enqueue_fn=None,
) -> list[str]:
    """
    Phase 4 Thin Dispatcher: evaluates conflict-free schedule windows in Africa/Casablanca
    and dispatches non-blocking ARQ jobs instead of crawling inline.
    Returns list of newly dispatched slot keys.
    """
    from src.core.redis_bus import QUEUE_CRAWL, QUEUE_FAST, enqueue_job

    enq = enqueue_fn or enqueue_job
    today_str = now_local.strftime("%Y-%m-%d")
    hhmm = (now_local.hour, now_local.minute)
    wm = watermarks or {}
    dispatched_now: list[str] = []

    # 1. 06:45 AM: Daily 100% active BDC market sync
    bdc_slot = f"bdc_daily:{today_str}"
    if hhmm >= (6, 45) and bdc_slot not in dispatched_slots:
        if wm.get("bdc_daily_sync") != today_str:
            await enq(
                "task_run_bdc_active_sync",
                queue_name=QUEUE_CRAWL,
                user_name="Daemon ARQ (Sync Quotidien 100%)",
            )
            dispatched_now.append(bdc_slot)
        dispatched_slots.add(bdc_slot)

    # 2. 07:30 AM: Daily 100% active AO market sync
    ao_slot = f"ao_daily:{today_str}"
    if hhmm >= (7, 30) and ao_slot not in dispatched_slots:
        ao_wm = wm.get("ao_daily_sync") or ""
        if ao_wm != today_str and ao_wm != f"{today_str}-am":
            await enq(
                "task_run_ao_sync",
                queue_name=QUEUE_CRAWL,
                max_pages=130,
                include_awards=False,
                include_active=True,
                full_backfill=True,
                triggered_by="Daemon ARQ (AO Quotidien 100%)",
            )
            dispatched_now.append(ao_slot)
        dispatched_slots.add(ao_slot)

    # 3. 09:00 AM: Consolidated digest gated on daily sync completion (09:15 soft fallback)
    dig_slot = f"digest:{today_str}"
    if hhmm >= (9, 0) and dig_slot not in dispatched_slots:
        bdc_done = wm.get("bdc_daily_sync") == today_str
        ao_wm = wm.get("ao_daily_sync") or ""
        ao_done = ao_wm in (today_str, f"{today_str}-am")
        if (bdc_done and ao_done) or hhmm >= (9, 15):
            if wm.get("daily_digest") != today_str:
                await enq("task_sync_all_profiles", queue_name=QUEUE_FAST, _dedupe_key="sync_profiles:all", _dedupe_ttl_s=300)
                if settings.alert_enable_email:
                    await enq("task_send_daily_digest", queue_name=QUEUE_FAST)
                dispatched_now.append(dig_slot)
            dispatched_slots.add(dig_slot)

    # 4. Hourly :15 (08:15-23:15): Fast BDC delta + AO pub-window delta (2-day window, ~4 pages)
    delta_slot = f"hourly_delta:{today_str}-{now_local.hour:02d}"
    if now_local.hour >= 8 and now_local.minute >= 15 and delta_slot not in dispatched_slots:
        await enq(
            "task_run_ingestion_batch",
            queue_name=QUEUE_CRAWL,
            pages=pages,
            trigger_type="scheduled",
            user_name="Daemon ARQ (BDC Delta)",
        )
        await enq(
            "task_run_ao_sync",
            queue_name=QUEUE_CRAWL,
            max_pages=10,
            include_awards=False,
            include_active=True,
            pub_window_days=2,
            triggered_by="Daemon ARQ (AO Pub-Window 48h)",
        )
        dispatched_slots.add(delta_slot)
        dispatched_now.append(delta_slot)

        hourly_dig_slot = f"hourly_email_digest:{today_str}-{now_local.hour:02d}"
        if settings.alert_enable_email and hourly_dig_slot not in dispatched_slots:
            await enq("task_send_daily_digest", queue_name=QUEUE_FAST, scheduled_only=True)
            dispatched_slots.add(hourly_dig_slot)
            dispatched_now.append(hourly_dig_slot)

    # 5. Hourly :45 (07:45-23:45): Drain zero-loss retry queues + E7 lifecycle housekeeping
    maint_slot = f"hourly_maint:{today_str}-{now_local.hour:02d}"
    if now_local.hour >= 7 and now_local.minute >= 45 and maint_slot not in dispatched_slots:
        for src_type in ("bdc", "ao", "awards"):
            await enq(
                "task_drain_retry_queue",
                queue_name=QUEUE_CRAWL,
                source_type=src_type,
                limit=40,
            )
        await enq("task_run_lifecycle_housekeeping", queue_name=QUEUE_CRAWL)
        dispatched_slots.add(maint_slot)
        dispatched_now.append(maint_slot)

    # 6. Every 4h at :30 (10:30, 14:30, 18:30, 22:30): BDC Awards delta
    awards_slot = f"awards_delta:{today_str}-{now_local.hour:02d}"
    if now_local.hour in (10, 14, 18, 22) and now_local.minute >= 30 and awards_slot not in dispatched_slots:
        await enq(
            "task_run_awards_sync",
            queue_name=QUEUE_CRAWL,
            pages=10,
            full_backfill=False,
            triggered_by="Daemon ARQ (Awards 4h)",
        )
        dispatched_slots.add(awards_slot)
        dispatched_now.append(awards_slot)

    # 7. 20:30: Bounded AO Awards enrichment (uses separate lock:ingestion:ao:awards)
    ao_awards_slot = f"ao_awards:{today_str}"
    if hhmm >= (20, 30) and ao_awards_slot not in dispatched_slots:
        await enq(
            "task_run_ao_sync",
            queue_name=QUEUE_CRAWL,
            max_pages=100,
            include_awards=True,
            include_active=False,
            full_backfill=True,
            triggered_by="Daemon ARQ (AO Awards 20:30)",
        )
        dispatched_slots.add(ao_awards_slot)
        dispatched_now.append(ao_awards_slot)

    # 7b. 20:45: Nightly AO JAL PDF OCR backfill (drains remaining 'Attribué (Voir Avis AO)' backlog)
    ao_jal_slot = f"ao_jal_backfill:{today_str}"
    if hhmm >= (20, 45) and ao_jal_slot not in dispatched_slots:
        await enq(
            "task_backfill_ao_awards",
            queue_name=QUEUE_CRAWL,
            limit=250,
            triggered_by="Daemon ARQ (AO JAL 20:45)",
        )
        dispatched_slots.add(ao_jal_slot)
        dispatched_now.append(ao_jal_slot)

    # 7c. Post-wave AO canonical linking (08:10, 12:50, 16:50, 21:15, 23:50 Casablanca)
    for slot_h, slot_m in ((8, 10), (12, 50), (16, 50), (21, 15), (23, 50)):
        canon_slot = f"ao_canonical_sync:{today_str}-{slot_h:02d}{slot_m:02d}"
        if hhmm >= (slot_h, slot_m) and canon_slot not in dispatched_slots:
            await enq("task_sync_ao_canonical_links", queue_name=QUEUE_FAST)
            dispatched_slots.add(canon_slot)
            dispatched_now.append(canon_slot)

    # 8. 21:30: Auto-acquire DCE ZIPs for high-fit GO AO tenders
    dce_slot = f"dce_batch:{today_str}"
    if hhmm >= (21, 30) and dce_slot not in dispatched_slots:
        await enq(
            "task_run_dce_acquisition",
            queue_name=QUEUE_CRAWL,
            limit=10,
            min_score=65.0,
        )
        dispatched_slots.add(dce_slot)
        dispatched_now.append(dce_slot)

    # 9. Hourly :05 (07:05-22:05): Pre-bid submission deadline countdown reminders (J-3, J-1, H-6)
    countdown_slot = f"deadline_countdowns:{today_str}-{now_local.hour:02d}"
    if 7 <= now_local.hour <= 22 and now_local.minute >= 5 and countdown_slot not in dispatched_slots:
        await enq("task_check_deadline_countdowns", queue_name=QUEUE_FAST)
        dispatched_slots.add(countdown_slot)
        dispatched_now.append(countdown_slot)

    # 10. Hourly :20 (08:20-23:20): Evaluate notification rules, entity watches & dossier outcomes
    notif_slot = f"notify_eval:{today_str}-{now_local.hour:02d}"
    if 8 <= now_local.hour <= 23 and now_local.minute >= 20 and notif_slot not in dispatched_slots:
        await enq("task_evaluate_notifications", queue_name=QUEUE_FAST, hours_lookback=24, _dedupe_key="notif_eval", _dedupe_ttl_s=240)
        dispatched_slots.add(notif_slot)
        dispatched_now.append(notif_slot)

    # 11. Daily 07:30 Casablanca: Evaluate Documents Hub readiness & J-60/J-30/J-15/J-7/J-1/EXPIRED reminders
    doc_ready_slot = f"doc_readiness:{today_str}"
    if (now_local.hour > 7 or (now_local.hour == 7 and now_local.minute >= 30)) and doc_ready_slot not in dispatched_slots:
        await enq("task_evaluate_document_readiness", queue_name=QUEUE_FAST)
        dispatched_slots.add(doc_ready_slot)
        dispatched_now.append(doc_ready_slot)

    # 12. Weekly Monday 08:30 Casablanca (with ISO-week catch-up watermark inside service)
    iso_cal = now_local.isocalendar()
    doc_weekly_slot = f"doc_weekly:{iso_cal.year}-W{iso_cal.week:02d}"
    if now_local.weekday() == 0 and (now_local.hour > 8 or (now_local.hour == 8 and now_local.minute >= 30)) and doc_weekly_slot not in dispatched_slots:
        await enq("task_evaluate_document_readiness", queue_name=QUEUE_FAST)
        dispatched_slots.add(doc_weekly_slot)
        dispatched_now.append(doc_weekly_slot)

    # 13. Every 15 minutes (24/7): Dispatch due Agent `dossier_reminders` + prorogation sync
    rem_slot = f"due_reminders:{today_str}-{now_local.hour:02d}-{now_local.minute // 15}"
    if rem_slot not in dispatched_slots:
        await enq("task_dispatch_due_reminders", queue_name=QUEUE_FAST)
        dispatched_slots.add(rem_slot)
        dispatched_now.append(rem_slot)

    return dispatched_now


async def run_daemon_loop(pages: int = 5, interval_seconds: int = 10800, send_emails: bool = False):
    """
    Runs the autonomous ingestion scheduler loop (Africa/Casablanca).
    When USE_UNIFIED_ARQ_SCHEDULER=True (default), acts as a thin non-blocking ARQ dispatcher:
    - 06:45 AM: 100% BDC active sync
    - 07:30 AM: 100% AO active sync
    - 09:00 AM: Profile scoring & daily digest (gated on daily syncs or 09:15 fallback)
    - Hourly :15 (08:15-23:15): BDC delta + 48h AO pub-window delta
    - Hourly :45 (07:45-23:45): Retry queue drain + E7 lifecycle housekeeping
    - 10:30/14:30/18:30/22:30: Awards delta
    - 20:30: AO Awards archive sync (isolated lock)
    - 21:30: Automated Playwright DCE acquisition
    Falls back to legacy inline loop when USE_UNIFIED_ARQ_SCHEDULER=False.
    """
    from src.engine.batch_manager import batch_manager

    logger.info(
        f"Starting Mostachar Crawler Daemon loop (unified_arq={settings.use_unified_arq_scheduler}, "
        f"interval={interval_seconds}s, pages={pages})..."
    )
    await wait_for_database_ready()

    from src.ingestion.coordinator import IngestionCoordinator

    tz = ZoneInfo(settings.digest_timezone)
    cycle_count = 0
    last_full_sync_date: Optional[str] = None
    last_full_sync_attempt_at: Optional[datetime] = None
    last_digest_date: Optional[str] = None
    last_ao_sync_slot: Optional[str] = None
    last_ao_attempt_at: Optional[datetime] = None
    dispatched_slots: set[str] = set()

    # Recover stale batches & restore persistent DB watermarks on daemon startup
    try:
        async with async_session_factory() as session:
            rec = await IngestionCoordinator.recover_stale_batches(session, stale_minutes=30)
            if rec.get("batches_recovered"):
                logger.info(f"[Daemon Watchdog] Recovered {rec['batches_recovered']} interrupted batch(es).")
            wm_bdc = await IngestionCoordinator.get_watermark(session, "bdc_daily_sync")
            if wm_bdc and wm_bdc.last_status in ("completed", "completed_with_retries"):
                last_full_sync_date = wm_bdc.last_run_date
            wm_ao = await IngestionCoordinator.get_watermark(session, "ao_daily_sync")
            if wm_ao and wm_ao.last_status in ("completed", "completed_with_retries"):
                last_ao_sync_slot = wm_ao.last_run_date
            wm_dig = await IngestionCoordinator.get_watermark(session, "daily_digest")
            if wm_dig and wm_dig.last_status in ("completed", "completed_with_retries"):
                last_digest_date = wm_dig.last_run_date
            await session.commit()
    except Exception as e:
        logger.debug(f"[Daemon] Watchdog/watermark init deferred: {e}")

    sleep_step = min(60 if settings.use_unified_arq_scheduler else 300, interval_seconds)
    last_incremental_at: Optional[datetime] = None
    last_ao_incremental_at: Optional[datetime] = None
    last_keepwarm_at: datetime = datetime.now(timezone.utc)

    while True:
        now_local = datetime.now(tz)
        now_utc = datetime.now(timezone.utc)
        today_str = now_local.strftime("%Y-%m-%d")

        if settings.use_unified_arq_scheduler:
            try:
                watermarks_map: dict[str, Optional[str]] = {}
                try:
                    async with async_session_factory() as session:
                        for jname in ("bdc_daily_sync", "ao_daily_sync", "daily_digest"):
                            wm_row = await IngestionCoordinator.get_watermark(session, jname)
                            if wm_row and wm_row.last_status in ("completed", "completed_with_retries"):
                                watermarks_map[jname] = wm_row.last_run_date
                except Exception:
                    pass

                # Keep memory clean across midnight transitions
                dispatched_slots = {s for s in dispatched_slots if today_str in s}
                fired = await dispatch_unified_arq_tick(
                    now_local,
                    dispatched_slots,
                    pages=pages,
                    watermarks=watermarks_map,
                )
                if fired:
                    logger.info(f"[Daemon ARQ] Dispatched slots: {', '.join(fired)}")
            except Exception as e:
                logger.error(f"Error during ARQ scheduler tick: {e}", exc_info=True)

            await asyncio.sleep(sleep_step)
            continue

        try:
            # 1. 1st Morning Sync (08:10 AM): 100% active BDC market sync + automatic AI scoring
            sync_due = (
                last_full_sync_date != today_str
                and (now_local.hour, now_local.minute) >= (settings.daily_sync_hour, settings.daily_sync_minute)
                and (
                    last_full_sync_attempt_at is None
                    or (now_utc - last_full_sync_attempt_at).total_seconds() >= 900
                )
            )
            if sync_due and batch_manager.active_batch is None:
                from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock
                if await acquire_ingestion_lock("bdc", "daemon:daily_sync", ttl_seconds=3600):
                    try:
                        logger.info(f"[Daemon] Running 08:10 AM 100% active BDC market sync ({today_str})...")
                        last_full_sync_attempt_at = now_utc
                        batch_res = await batch_manager.execute_active_sync_batch(user_name="Daemon Worker (Sync Quotidien 100%)")
                        if getattr(batch_res, "status", None) != "failed":
                            last_full_sync_date = today_str
                            last_incremental_at = datetime.now(timezone.utc)
                            try:
                                async with async_session_factory() as session:
                                    await IngestionCoordinator.set_watermark(
                                        session, "bdc_daily_sync",
                                        last_run_date=today_str, last_status="completed",
                                        last_batch_id=getattr(batch_res, "batch_id", None),
                                    )
                                    await session.commit()
                            except Exception:
                                pass
                        else:
                            logger.warning("[Daemon] Daily 100% BDC sync failed (portal 5xx?); will retry in 15 min.")
                    finally:
                        await release_ingestion_lock("bdc", owner="daemon:daily_sync")
                else:
                    logger.info("[Daemon] Daily 100% BDC sync deferred: Redis BDC ingestion lock held by another worker.")

            # 2. 2nd Morning Sync (08:40 AM, 130 pages) & Afternoon AO Refresh (14:00 PM, 5 pages)
            ao_slot = None
            ao_pages = 5
            if (now_local.hour, now_local.minute) >= (settings.ao_sync_hour, settings.ao_sync_minute) and now_local.hour < 14:
                ao_slot = f"{today_str}-am"
                ao_pages = 130
            elif now_local.hour >= 14:
                ao_slot = f"{today_str}-pm"
                ao_pages = 5

            ao_retry_ok = last_ao_attempt_at is None or (now_utc - last_ao_attempt_at).total_seconds() >= 900
            if ao_slot and last_ao_sync_slot != ao_slot and ao_retry_ok:
                from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock
                if await acquire_ingestion_lock("ao", f"daemon:{ao_slot}", ttl_seconds=3600):
                    try:
                        logger.info(f"[Daemon] Running Appels d'Offres (AO) sync ({ao_slot}, max_pages={ao_pages})...")
                        last_ao_attempt_at = now_utc
                        ao_res = await run_ao_crawl_cycle(
                            max_pages=ao_pages,
                            include_awards=True,
                            triggered_by=f"Daemon Worker (AO {ao_slot})",
                            full_backfill=(ao_pages >= 20),
                        )
                        if ao_res.get("status") == "completed" and (ao_res.get("ingested", 0) > 0 or ao_res.get("awards_ingested", 0) > 0):
                            last_ao_sync_slot = ao_slot
                            last_ao_incremental_at = datetime.now(timezone.utc)
                            try:
                                async with async_session_factory() as session:
                                    await IngestionCoordinator.set_watermark(
                                        session, "ao_daily_sync",
                                        last_run_date=ao_slot, last_status="completed",
                                        last_batch_id=ao_res.get("batch_id"),
                                    )
                                    await session.commit()
                            except Exception:
                                pass
                        else:
                            logger.warning(f"[Daemon] AO sync ({ao_slot}) returned {ao_res.get('ingested', 0)} ingested; will retry in 15 min.")
                    finally:
                        await release_ingestion_lock("ao", owner=f"daemon:{ao_slot}")
                else:
                    logger.info(f"[Daemon] AO sync ({ao_slot}) deferred: Redis AO lock held by another worker.")

            # 3. Daily 09:00 AM consolidated digest email for NEW offers >= 70%
            digest_due = (
                last_digest_date != today_str
                and (now_local.hour, now_local.minute) >= (settings.daily_digest_hour, settings.daily_digest_minute)
            )
            if digest_due and settings.alert_enable_email:
                logger.info(f"[Daemon] Running daily digest job (min_score={settings.alert_min_score}%)...")
                await run_daily_digest_job(min_score=settings.alert_min_score, digest_date=today_str)
                last_digest_date = today_str
                try:
                    async with async_session_factory() as session:
                        await IngestionCoordinator.set_watermark(
                            session, "daily_digest", last_run_date=today_str, last_status="completed",
                        )
                        await session.commit()
                except Exception:
                    pass

            # 4. Hourly incremental BDC crawl (skip overnight portal maintenance 00:00–07:59)
            if (
                now_local.hour >= 8
                and batch_manager.active_batch is None
                and (last_incremental_at is None or (now_utc - last_incremental_at).total_seconds() >= interval_seconds)
            ):
                from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock
                if await acquire_ingestion_lock("bdc", "daemon:hourly", ttl_seconds=1800):
                    try:
                        cycle_count += 1
                        logger.info(f"--- Starting Autonomous Incremental Crawl Cycle #{cycle_count} ---")
                        await batch_manager.execute_batch(
                            pages=pages,
                            trigger_type="scheduled",
                            user_name="Daemon Worker",
                            send_emails=send_emails,
                        )
                        last_incremental_at = datetime.now(timezone.utc)
                    finally:
                        await release_ingestion_lock("bdc", owner="daemon:hourly")
                else:
                    logger.info("[Daemon] Hourly incremental BDC crawl skipped: BDC lock held by another worker.")

            # 5. Hourly incremental AO crawl (skip overnight portal maintenance 00:00–07:59)
            from src.ingestion.ao.pipeline import ao_ingestion_manager
            if (
                now_local.hour >= 8
                and not ao_ingestion_manager.is_running
                and (last_ao_incremental_at is None or (now_utc - last_ao_incremental_at).total_seconds() >= interval_seconds)
            ):
                from src.core.redis_bus import acquire_ingestion_lock, release_ingestion_lock
                if await acquire_ingestion_lock("ao", "daemon:hourly", ttl_seconds=1800):
                    try:
                        logger.info(f"[Daemon] Running hourly incremental Appels d'Offres (AO) crawl (max_pages={pages})...")
                        ao_inc_res = await run_ao_crawl_cycle(
                            max_pages=pages,
                            include_awards=False,
                            triggered_by="Daemon Worker (AO Horaire)",
                        )
                        if ao_inc_res.get("status") in ("completed", "already_running"):
                            last_ao_incremental_at = datetime.now(timezone.utc)
                    finally:
                        await release_ingestion_lock("ao", owner="daemon:hourly")
                else:
                    logger.info("[Daemon] Hourly incremental AO crawl skipped: Redis AO lock held by another worker.")

            # 6. Keep Redis caches warm every 15 minutes (even overnight or between hourly crawls)
            if (now_utc - last_keepwarm_at).total_seconds() >= 900:
                try:
                    from src.core.redis_bus import QUEUE_FAST, enqueue_job
                    await enqueue_job(
                        "task_prewarm_platform_caches",
                        scope="all",
                        recompute_niche_stats=False,
                        split_secondary=True,
                        queue_name=QUEUE_FAST,
                    )
                    last_keepwarm_at = now_utc
                except Exception as kw_exc:
                    logger.debug(f"[Daemon] Periodic keep-warm skipped: {kw_exc}")
        except Exception as e:
            logger.error(f"Error during daemon loop: {e}", exc_info=True)

        await asyncio.sleep(sleep_step)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Mostachar Procurement Crawler & Ingestion Daemon")
    parser.add_argument("--pages", type=int, default=5, help="Number of listing pages to crawl (50 per page)")
    parser.add_argument("--dry-run", action="store_true", help="Crawl and score locally without writing to DB or sending email")
    parser.add_argument("--no-email", action="store_true", help="Save to DB but suppress Gmail alerts")
    parser.add_argument("--offline", action="store_true", help="Collect data locally and generate portable JSON bundle in data/offline_exports/ (no database required)")
    parser.add_argument("--output", type=str, default=None, help="Custom file path for offline export package")
    parser.add_argument("--awards", action="store_true", help="Crawl historical awards & results instead of active BDC notices")
    parser.add_argument("--date-start", type=str, default=None, help="Start date for awards crawl (DD/MM/YYYY)")
    parser.add_argument("--date-end", type=str, default=None, help="End date for awards crawl (DD/MM/YYYY)")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in background daemon loop")
    parser.add_argument("--digest", action="store_true", help="Run the 08:00 AM daily digest email job immediately")
    parser.add_argument("--ao", action="store_true", help="Run an Appels d'Offres (AO) ingestion cycle immediately")
    parser.add_argument("--interval", type=int, default=10800, help="Interval between crawl cycles in seconds (default: 10800 / 3h)")

    args = parser.parse_args()

    if args.dry_run:
        asyncio.run(run_dry_run_validation(max_pages=args.pages))
    elif args.offline:
        from src.ingestion.offline.exporter import OfflineExporter
        exporter = OfflineExporter()
        if args.awards:
            asyncio.run(exporter.collect_awards(
                max_pages=args.pages,
                date_start=args.date_start,
                date_end=args.date_end,
                output_path=args.output
            ))
        else:
            asyncio.run(exporter.collect_bdc(
                max_pages=args.pages,
                output_path=args.output
            ))
    elif args.awards:
        asyncio.run(run_awards_crawl_cycle(max_pages=args.pages, date_start=args.date_start, date_end=args.date_end))
    elif args.digest:
        asyncio.run(run_daily_digest_job())
    elif args.ao:
        asyncio.run(run_ao_crawl_cycle(max_pages=args.pages))
    elif args.daemon:
        asyncio.run(run_daemon_loop(pages=args.pages, interval_seconds=args.interval, send_emails=False))
    else:
        asyncio.run(run_active_crawl_cycle(max_pages=args.pages, send_emails=not args.no_email))
