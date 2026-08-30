"""
Luna Diamond Properties — Backend API
=======================================

This is the always-on service that ties the three pieces together:
  - The deal-finder logic (RentCast + AirDNA) runs here on a schedule
    (triggered by a cron job hitting POST /api/scan).
  - The dashboard (luna-diamond-dashboard.html) talks to this API
    instead of local browser storage, so the data is the same
    whether you're checking it from your phone or laptop.
  - Your voice agent platform (Bland/Retell/Vapi) posts call outcomes
    back to POST /api/webhooks/call-outcome.

Local run:
  pip install -r requirements.txt --break-system-packages
  uvicorn main:app --reload --port 8000

Environment variables (set these in Render/Railway, or a local .env):
  DATABASE_URL            - Postgres URL (falls back to local SQLite if unset)
  RENTCAST_API_KEY
  AIRDNA_API_KEY
  VOICE_AGENT_TRIGGER_URL - endpoint your voice agent platform exposes to start a call
  DASHBOARD_ORIGIN        - the URL your dashboard is hosted at (for CORS), e.g.
                             https://luna-diamond-dashboard.onrender.com
"""

import os
import time
import logging
from datetime import datetime, timezone
from typing import Optional

import requests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import create_engine, Column, Integer, String, Float, Boolean, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker, Session

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("luna_diamond_api")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

RENTCAST_API_KEY = os.environ.get("RENTCAST_API_KEY", "")
AIRDNA_API_KEY = os.environ.get("AIRDNA_API_KEY", "")
VOICE_AGENT_TRIGGER_URL = os.environ.get("VOICE_AGENT_TRIGGER_URL", "")
DASHBOARD_ORIGIN = os.environ.get("DASHBOARD_ORIGIN", "*")

RENTCAST_BASE_URL = "https://api.rentcast.io/v1"
AIRDNA_BASE_URL = "https://api.airdna.co/client/v1"  # confirm exact path against your AirDNA plan's docs

OCCUPANCY_BUFFER = 0.85
ANNUAL_UTILITIES = 3600
FURNISHING = 2500
INSURANCE_PERMIT = 1200

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./luna_diamond.db")
# Render/Railway Postgres URLs sometimes start with postgres:// — SQLAlchemy wants postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {})
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


class Deal(Base):
    __tablename__ = "deals"

    id = Column(Integer, primary_key=True, index=True)
    address = Column(String, nullable=False)
    city = Column(String)
    state = Column(String)
    zip_code = Column(String)
    bedrooms = Column(Float)
    monthly_rent = Column(Float)
    contact_phone = Column(String, nullable=True)
    contact_email = Column(String, nullable=True)
    property_name = Column(String, nullable=True)

    projected_annual_revenue = Column(Float)
    total_annual_costs = Column(Float)
    projected_annual_profit = Column(Float)
    profit_margin = Column(Float)

    # qualified -> confirmed -> queued_for_call -> hot_lead / warm_lead / voicemail_left / cold_no
    # or: qualified -> skipped
    status = Column(String, default="qualified")

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    called_at = Column(DateTime, nullable=True)


class Criteria(Base):
    __tablename__ = "criteria"

    id = Column(Integer, primary_key=True, index=True)
    city = Column(String, default="Austin")
    state = Column(String, default="TX")
    bedrooms_min = Column(Float, default=0)
    bedrooms_max = Column(Float, default=3)
    rent_max = Column(Float, default=2500)
    target_margin = Column(Float, default=0.20)


class ScanLog(Base):
    __tablename__ = "scan_log"

    id = Column(Integer, primary_key=True, index=True)
    scanned_count = Column(Integer, default=0)
    qualified_count = Column(Integer, default=0)
    ran_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(bind=engine)


def get_db() -> Session:
    db = SessionLocal()
    try:
        return db
    finally:
        pass  # closed explicitly per-request below


def get_or_create_criteria(db: Session) -> Criteria:
    c = db.query(Criteria).first()
    if not c:
        c = Criteria()
        db.add(c)
        db.commit()
        db.refresh(c)
    return c


# ---------------------------------------------------------------------------
# Deal-finder logic (RentCast + AirDNA) — same scoring rules as the
# standalone luna_diamond_deal_finder.py script, now living behind an
# API endpoint instead of a cron-only script.
# ---------------------------------------------------------------------------

def fetch_listings(criteria: Criteria) -> list[dict]:
    if not RENTCAST_API_KEY:
        raise RuntimeError("RENTCAST_API_KEY is not set")

    params = {
        "city": criteria.city,
        "state": criteria.state,
        "bedroomsMin": criteria.bedrooms_min,
        "bedroomsMax": criteria.bedrooms_max,
        "rentMax": criteria.rent_max,
        "status": "Active",
        "limit": 100,
    }
    headers = {"X-Api-Key": RENTCAST_API_KEY}

    resp = requests.get(f"{RENTCAST_BASE_URL}/listings/rental/long-term", params=params, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_airdna_revenue_estimate(listing: dict) -> Optional[float]:
    if not AIRDNA_API_KEY:
        raise RuntimeError("AIRDNA_API_KEY is not set")

    headers = {"Authorization": f"Bearer {AIRDNA_API_KEY}"}
    payload = {
        "address": listing.get("formattedAddress", ""),
        "city": listing.get("city", ""),
        "state": listing.get("state", ""),
        "zip_code": listing.get("zipCode", ""),
        "bedrooms": listing.get("bedrooms", 0),
    }
    try:
        resp = requests.post(f"{AIRDNA_BASE_URL}/rentalizer/estimate", json=payload, headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.json().get("projected_annual_revenue")
    except requests.RequestException as e:
        log.warning(f"AirDNA lookup failed for {payload['address']}: {e}")
        return None


def score_and_save(db: Session, listing: dict, revenue: float, criteria: Criteria) -> Optional[Deal]:
    monthly_rent = listing.get("price", 0)
    adj_revenue = revenue * OCCUPANCY_BUFFER
    annual_rent = monthly_rent * 12
    total_costs = annual_rent + ANNUAL_UTILITIES + FURNISHING + INSURANCE_PERMIT
    profit = adj_revenue - total_costs
    margin = profit / adj_revenue if adj_revenue > 0 else 0

    if margin < criteria.target_margin:
        return None

    address = listing.get("formattedAddress", "")
    existing = db.query(Deal).filter(Deal.address == address, Deal.status == "qualified").first()
    if existing:
        return None  # already sitting in the feed, don't duplicate

    agent = listing.get("listingAgent") or {}
    deal = Deal(
        address=address,
        city=listing.get("city", ""),
        state=listing.get("state", ""),
        zip_code=listing.get("zipCode", ""),
        bedrooms=listing.get("bedrooms", 0),
        monthly_rent=monthly_rent,
        contact_phone=agent.get("phone"),
        contact_email=agent.get("email"),
        property_name=listing.get("propertyName"),
        projected_annual_revenue=adj_revenue,
        total_annual_costs=total_costs,
        projected_annual_profit=profit,
        profit_margin=margin,
        status="qualified",
    )
    db.add(deal)
    db.commit()
    db.refresh(deal)
    return deal


def trigger_voice_agent(deal: Deal):
    if not VOICE_AGENT_TRIGGER_URL:
        log.info(f"[NO VOICE AGENT URL SET] Would call re: {deal.address}")
        return
    payload = {
        "phone_number": deal.contact_phone,
        "deal_id": deal.id,
        "variables": {
            "property_name": deal.property_name or deal.address,
            "city": deal.city,
            "contact_email": deal.contact_email,
        },
    }
    try:
        resp = requests.post(VOICE_AGENT_TRIGGER_URL, json=payload, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error(f"Voice agent trigger failed for deal {deal.id}: {e}")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

app = FastAPI(title="Luna Diamond Properties API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[DASHBOARD_ORIGIN] if DASHBOARD_ORIGIN != "*" else ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class CallOutcomeIn(BaseModel):
    deal_id: int
    outcome: str  # "hot_lead" | "warm_lead" | "voicemail_left" | "cold_no"


class CriteriaIn(BaseModel):
    city: Optional[str] = None
    state: Optional[str] = None
    bedrooms_min: Optional[float] = None
    bedrooms_max: Optional[float] = None
    rent_max: Optional[float] = None
    target_margin: Optional[float] = None


def deal_to_dict(d: Deal) -> dict:
    return {
        "id": d.id,
        "address": d.address,
        "city": d.city,
        "state": d.state,
        "monthly_rent": d.monthly_rent,
        "projected_annual_revenue": d.projected_annual_revenue,
        "total_annual_costs": d.total_annual_costs,
        "projected_annual_profit": d.projected_annual_profit,
        "profit_margin": d.profit_margin,
        "status": d.status,
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


@app.get("/api/deals")
def list_deals(status: str = "qualified"):
    db = get_db()
    deals = db.query(Deal).filter(Deal.status == status).order_by(Deal.created_at.desc()).all()
    result = [deal_to_dict(d) for d in deals]
    db.close()
    return result


@app.get("/api/log")
def call_log():
    db = get_db()
    deals = db.query(Deal).filter(
        Deal.status.in_(["queued_for_call", "hot_lead", "warm_lead", "voicemail_left", "cold_no"])
    ).order_by(Deal.created_at.desc()).limit(50).all()
    result = [deal_to_dict(d) for d in deals]
    db.close()
    return result


@app.get("/api/stats")
def stats():
    db = get_db()
    scanned = db.query(ScanLog).count() and sum(s.scanned_count for s in db.query(ScanLog).all())
    qualified = db.query(Deal).count()
    confirmed = db.query(Deal).filter(Deal.status != "qualified", Deal.status != "skipped").count()
    called = db.query(Deal).filter(Deal.called_at.isnot(None)).count()
    db.close()
    return {"scanned": scanned or 0, "qualified": qualified, "confirmed": confirmed, "called": called}


@app.post("/api/deals/{deal_id}/confirm")
def confirm_deal(deal_id: int):
    db = get_db()
    deal = db.query(Deal).filter(Deal.id == deal_id).first()
    if not deal:
        db.close()
        raise HTTPException(status_code=404, detail="Deal not found")
    deal.status = "queued_for_call"
    db.commit()
    trigger_voice_agent(deal)
    db.close()
    return {"ok": True}


@app.post("/api/deals/{deal_id}/skip")
def skip_deal(deal_id: int):
    db = get_db()
    deal = db.query(Deal).filter(Deal.id == deal_id).first()
    if not deal:
        db.close()
        raise HTTPException(status_code=404, detail="Deal not found")
    deal.status = "skipped"
    db.commit()
    db.close()
    return {"ok": True}


@app.post("/api/webhooks/call-outcome")
def call_outcome(payload: CallOutcomeIn):
    """Your voice agent platform (Bland/Retell/Vapi) posts here when a call ends."""
    db = get_db()
    deal = db.query(Deal).filter(Deal.id == payload.deal_id).first()
    if not deal:
        db.close()
        raise HTTPException(status_code=404, detail="Deal not found")
    deal.status = payload.outcome
    deal.called_at = datetime.now(timezone.utc)
    db.commit()
    db.close()
    return {"ok": True}


@app.get("/api/criteria")
def read_criteria():
    db = get_db()
    c = get_or_create_criteria(db)
    result = {
        "city": c.city, "state": c.state, "bedrooms_min": c.bedrooms_min,
        "bedrooms_max": c.bedrooms_max, "rent_max": c.rent_max, "target_margin": c.target_margin,
    }
    db.close()
    return result


@app.post("/api/criteria")
def update_criteria(payload: CriteriaIn):
    db = get_db()
    c = get_or_create_criteria(db)
    for field, value in payload.dict(exclude_unset=True).items():
        setattr(c, field, value)
    db.commit()
    db.close()
    return {"ok": True}


@app.post("/api/scan")
def run_scan():
    """Called by your cron job on a schedule (e.g. hourly)."""
    db = get_db()
    criteria = get_or_create_criteria(db)

    try:
        listings = fetch_listings(criteria)
    except Exception as e:
        db.close()
        raise HTTPException(status_code=502, detail=f"RentCast fetch failed: {e}")

    qualified_count = 0
    for listing in listings:
        revenue = get_airdna_revenue_estimate(listing)
        if revenue is None:
            continue
        deal = score_and_save(db, listing, revenue, criteria)
        if deal:
            qualified_count += 1
        time.sleep(0.3)  # rate-limit courtesy

    scan = ScanLog(scanned_count=len(listings), qualified_count=qualified_count)
    db.add(scan)
    db.commit()
    db.close()
    return {"scanned": len(listings), "qualified": qualified_count}


@app.get("/api/health")
def health():
    return {"status": "ok"}
