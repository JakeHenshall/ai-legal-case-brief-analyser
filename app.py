import os
import re
import secrets
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Configuration
BASE_DIR = Path(__file__).parent.absolute()
CLAIMS_DIR = BASE_DIR / "data" / "claims"
MAX_FILE_SIZE = 1_000_000  # 1MB
MAX_CLAIM_ID_LENGTH = 50
MAX_AMOUNT = 1_000_000  # £1M reasonable max for demo

# Pydantic models for better API documentation
class ClaimAnalysis(BaseModel):
    claim_id: str
    summary: str
    key_findings: List[str]
    entities: Dict[str, List[str]]
    timeline: List[Dict[str, str]]
    costs_summary: List[Dict[str, Any]]
    costs_detail: List[Dict[str, Any]] = Field(default_factory=list)  # Individual cost items
    raw_notes: List[str]
    processed_at: datetime = Field(default_factory=datetime.now)

class SimilarCase(BaseModel):
    claim_id: str
    score: float

class SimilarCasesResponse(BaseModel):
    claim_id: str
    similar_cases: List[SimilarCase]
    processed_at: datetime = Field(default_factory=datetime.now)

app = FastAPI(
    title="AI Legal Case Brief Analyser",
    description="Intelligent document analysis for legal case briefs with entity extraction and similarity matching",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# More secure CORS configuration for production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8000", "http://127.0.0.1:8000"],  # Restrict origins in production
    allow_methods=["GET", "POST"],  # Only allow necessary methods
    allow_headers=["*"],
    allow_credentials=False,
)

# Serve frontend
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")

@app.get("/")
def index():
    """Serve the main application page."""
    return FileResponse(str(BASE_DIR / "static" / "index.html"))

@app.get("/health")
def health_check():
    """Health check endpoint for monitoring and deployment."""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "version": "1.0.0",
        "claims_directory_accessible": CLAIMS_DIR.exists()
    }

@app.get("/claims")
def list_claims():
    """List all available claims in the system."""
    try:
        claims = [
            {
                "claim_id": d.name,
                "files_count": len(list(d.glob("*.txt"))),
                "last_modified": datetime.fromtimestamp(d.stat().st_mtime).isoformat()
            }
            for d in CLAIMS_DIR.iterdir() 
            if d.is_dir() and _validate_claim_id(d.name)
        ]
        return {"claims": sorted(claims, key=lambda x: x["claim_id"]), "total_count": len(claims)}
    except OSError as e:
        logger.error(f"Error listing claims: {e}")
        raise HTTPException(status_code=500, detail="Unable to access claims database")

# --- Simple extractors (regex/keywords) ---
DATE_PATTERNS = [
    r'\b(\d{4}-\d{2}-\d{2})\b',   # 2024-05-12
    r'\b(\d{2}/\d{2}/\d{4})\b',   # 12/05/2024
]
MONEY_PATTERN = r'£\s?(\d+(?:\.\d{2})?)'  # matches £18 or £18.50

COST_CATS = [
    ("Travel", ["train", "taxi", "bus", "uber", "parking", "mileage", "fare", "ticket"]),
    ("Treatment", ["physio", "physiotherapy", "consultation", "therapy", "medication", "prescription", "hydrotherapy", "bandage", "dressing", "antiseptic", "cream", "ointment", "painkiller", "supplies"]),
    ("Adaptive equipment", ["wheelchair", "brace", "splint", "crutch", "stool", "ramp", "hire"]),
]

def _validate_claim_id(claim_id: str) -> bool:
    """Validate claim ID to prevent path traversal attacks."""
    if not claim_id or not claim_id.replace("-", "").replace("_", "").isalnum():
        return False
    return len(claim_id) <= MAX_CLAIM_ID_LENGTH

def _read_claim_texts(claim_id: str) -> List[str]:
    """Safely read claim text files with proper validation and error handling."""
    if not _validate_claim_id(claim_id):
        logger.warning(f"Invalid claim ID attempted: {claim_id}")
        return []
    
    cdir = CLAIMS_DIR / claim_id
    if not cdir.exists() or not cdir.is_dir():
        return []
    
    texts = []
    try:
        for fpath in cdir.glob("*.txt"):
            # Additional security: ensure file is within expected directory
            if not str(fpath.resolve()).startswith(str(CLAIMS_DIR.resolve())):
                logger.warning(f"Path traversal attempt detected: {fpath}")
                continue
            
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    content = f.read()
                    if len(content) > MAX_FILE_SIZE:
                        logger.warning(f"File too large: {fpath}")
                        continue
                    texts.append(content)
            except (IOError, UnicodeDecodeError) as e:
                logger.error(f"Error reading file {fpath}: {e}")
                continue
    except OSError as e:
        logger.error(f"Error accessing directory {cdir}: {e}")
    
    return texts

def _extract_timeline_costs_entities(texts: List[str]) -> Dict[str, Any]:
    """Extract timeline events, costs, and entities from claim texts."""
    timeline = []   # {date, event}
    costs = []      # {category, amount, line}
    entities = {"consultants": set(), "hospitals": set(), "devices": set()}

    for t in texts:
        lines = t.splitlines()
        for i, line in enumerate(lines):
            s = line.strip()
            if not s:
                continue

            # Timeline
            for pat in DATE_PATTERNS:
                m = re.search(pat, s)
                if m:
                    event_text = s
                    # If line starts with "Date:" and is short, use previous line as context
                    if s.lower().startswith("date:") and len(s.strip()) < 25:
                        if i > 0:
                            # Use previous line (likely header) as the event description
                            event_text = lines[i-1].strip()
                    timeline.append({"date": m.group(1), "event": event_text})
                    break

            # Costs - find all monetary amounts on the line
            for m2 in re.finditer(MONEY_PATTERN, s):
                try:
                    amount = float(m2.group(1))
                    # Validate reasonable amount range
                    if amount < 0 or amount > MAX_AMOUNT:
                        continue
                except (ValueError, OverflowError):
                    continue
                
                # Extract context around the amount (30 chars before and after)
                start_pos = max(0, m2.start() - 30)
                end_pos = min(len(s), m2.end() + 30)
                context = s[start_pos:end_pos].lower()
                
                # Categorize based on context around the specific amount
                # Use word boundaries to avoid substring matches (e.g., "ointment" in "appointment")
                cat = "Other"
                for cname, keys in COST_CATS:
                    for key in keys:
                        # Use word boundary regex to match whole words only
                        if re.search(r'\b' + re.escape(key) + r'\b', context):
                            cat = cname
                            break
                    if cat != "Other":
                        break
                costs.append({"category": cat, "amount": round(amount, 2), "line": s})

            # Entities
            low = s.lower()
            if "consultant:" in low or low.startswith("dr "):
                entities["consultants"].add(s)
            if "hospital" in low or "trust" in low or "clinic" in low:
                entities["hospitals"].add(s)
            if "implant" in low or "stent" in low or "device" in low or "pump" in low:
                entities["devices"].add(s)

    # Cost totals
    totals = {}
    for row in costs:
        totals[row["category"]] = round(totals.get(row["category"], 0.0) + row["amount"], 2)

    # Sort timeline by date string
    timeline_sorted = sorted(timeline, key=lambda r: r["date"])

    return {
        "timeline": timeline_sorted,
        "costs": costs,
        "cost_totals": [{"category": k, "total": v} for k, v in sorted(totals.items(), key=lambda kv: -kv[1])],
        "costs_detail": costs,  # Return individual cost items with category, amount, and line
        "entities": {k: sorted(list(v)) for k, v in entities.items()},
    }

@app.get("/analyse", response_model=ClaimAnalysis)
def analyse_claim(claim_id: str = Query(..., max_length=MAX_CLAIM_ID_LENGTH, description="Unique identifier for the claim to analyse")):
    """Analyse a legal claim and extract structured information including timeline, costs, and entities."""
    if not _validate_claim_id(claim_id):
        raise HTTPException(status_code=400, detail="Invalid claim ID format. Use alphanumeric characters, hyphens, and underscores only.")
    
    logger.info(f"Analysing claim: {claim_id}")
    texts = _read_claim_texts(claim_id)
    if not texts:
        raise HTTPException(status_code=404, detail="Claim not found or no readable documents available")

    extr = _extract_timeline_costs_entities(texts)
    
    # Generate more dynamic summary based on extracted data
    # Only count recoverable costs (exclude "Other" category)
    recoverable_cost = sum(item.get("total", 0) for item in extr["cost_totals"] if item.get("category") != "Other")
    recoverable_categories = len([item for item in extr["cost_totals"] if item.get("category") != "Other"])
    timeline_count = len(extr["timeline"])
    
    summary = f"Analysis of claim {claim_id} reveals {timeline_count} timeline events and £{recoverable_cost:.2f} in recoverable costs across {recoverable_categories} categories."
    
    return ClaimAnalysis(
        claim_id=claim_id,
        summary=summary,
        key_findings=[
            "Injury and treatment chronology reconstructed from medical records.",
            "Recoverable costs identified and categorised (travel/treatment/equipment).",
            "Named clinicians and institutions extracted for validation.",
            f"Total recoverable amount: £{recoverable_cost:.2f}"
        ],
        entities=extr["entities"],
        timeline=extr["timeline"],
        costs_summary=extr["cost_totals"],
        costs_detail=extr["costs_detail"],
        raw_notes=texts
    )

@app.get("/similar", response_model=SimilarCasesResponse)
def find_similar_cases(claim_id: str = Query(..., max_length=MAX_CLAIM_ID_LENGTH, description="Claim ID to find similar cases for")):
    """Find similar legal cases using AI-powered similarity analysis (demo with secure random scoring)."""
    if not _validate_claim_id(claim_id):
        raise HTTPException(status_code=400, detail="Invalid claim ID format. Use alphanumeric characters, hyphens, and underscores only.")
    
    logger.info(f"Finding similar cases for: {claim_id}")
    
    try:
        all_claims = [d.name for d in CLAIMS_DIR.iterdir() if d.is_dir() and _validate_claim_id(d.name)]
    except OSError as e:
        logger.error(f"Error accessing claims directory: {e}")
        raise HTTPException(status_code=500, detail="Unable to access claims database")
    
    if claim_id not in all_claims:
        raise HTTPException(status_code=404, detail="Claim not found in database")
    
    others = [c for c in all_claims if c != claim_id]
    
    # Use secrets module for cryptographically secure random numbers
    # Shuffle using secure random (Fisher-Yates shuffle)
    for i in range(len(others) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        others[i], others[j] = others[j], others[i]
    
    # Generate secure random similarity scores for demo
    # In production, this would use actual ML similarity algorithms
    similar_cases = []
    for cid in others[:5]:
        # Generate score between 0.55 and 0.93 using secure random
        score = 0.55 + (secrets.randbelow(3800) / 10000)  # 0.55 + (0 to 0.38)
        similar_cases.append(SimilarCase(claim_id=cid, score=round(score, 2)))
    
    return SimilarCasesResponse(claim_id=claim_id, similar_cases=similar_cases)
