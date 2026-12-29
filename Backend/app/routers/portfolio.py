from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, model_validator
from datetime import date, datetime
import time
import requests
import certifi
import os
from dotenv import load_dotenv

from app.database import get_db
from app.models import (
    Portfolio, PortfolioCard, CardPriceSnapshot, GradedManualValue, GradedPriceSnapshot,
    utcnow,
)
from app.routers.auth import get_current_user
from app.routers import cards as cards_router
from app.services import card_catalog, tcgcsv
from app.services.price_history import (
    extract_price, record_snapshots, change_baselines, price_change, latest_prices,
    latest_graded_prices, GRADED_MAX_AGE_DAYS, Holding,
)
from app.services.rate_limit import rate_limit

load_dotenv()


# ----- Configuration ---------------------------------------------------------

BASE_URL = "https://api.pokemontcg.io/v2"
API_KEY = os.getenv("POKEMON_TCG_API_KEY")

# Prices are cached briefly (15 min) — fresher than the 6h search cache since P&L depends on them.
_PRICE_TTL = 900

# 5s to connect, 60s per read — upstream can be slow but must not hang a worker
_TIMEOUT = (5, 60)


# ----- Global state ----------------------------------------------------------

# Image URLs ride along with prices: card ids alone can't predict them (newer sets
# live on images.scrydex.com, and images.pokemontcg.io serves a card-back PNG for
# unknown paths).
_price_cache: dict[str, tuple[float, float | None, str | None]] = {}  # (fetched_at, price, image_url)

_session = requests.Session()
_session.verify = certifi.where()
_session.headers.update({"X-Api-Key": API_KEY})

# Same "api" scope as the cards router — one shared per-IP budget for the API
router = APIRouter(dependencies=[Depends(rate_limit("api", times=120, seconds=60))])


# ----- Condition / grade (roadmap #7) ----------------------------------------

# The case type of a lot. NULL grading = unset; "Raw" is an ungraded card whose
# `grade` (if any) is a condition ("Near Mint"…"Damaged"); the graders carry a
# slab grade ("10", "9.5", "Authentic"). Kept in sync with the frontend's
# GradingPicker vocabulary.
GRADING_TYPES = {"Raw", "PSA", "BGS", "CGC", "TAG", "Other"}


def _is_graded(grading: str | None) -> bool:
    """A slab — a graded card that can't be valued from the raw TCGplayer price.
    Raw/unset lots use the normal price pipeline; graded lots report
    current_price=None until a graded price source exists (phase 2)."""
    return grading is not None and grading != "Raw"


def _clean_condition(grading: str | None, grade: str | None) -> tuple[str | None, str | None]:
    """Validate + normalize a (grading, grade) pair. Raises ValueError (surfaced
    by Pydantic as a 422) on an unknown grading or a graded card missing its
    grade. A NULL grading clears any grade — a bare grade with no case is
    meaningless."""
    if grading is None:
        return None, None
    grading = grading.strip()
    if grading not in GRADING_TYPES:
        raise ValueError(f"grading must be one of {sorted(GRADING_TYPES)}")
    grade = grade.strip() if grade else None
    # A slab (or "Other") with no grade/descriptor tells the user nothing; Raw
    # may stand alone (condition simply unspecified).
    if grading != "Raw" and not grade:
        raise ValueError("grade is required for a graded card")
    return grading, grade


# ----- Request models --------------------------------------------------------

class AddCardRequest(BaseModel):
    card_id: str
    purchase_price: float | None = Field(None, ge=0)  # None = use current market price
    quantity: int = Field(1, ge=1)
    # None = stamp the lot with now (the column default). Set only by CSV import,
    # so a Mintly-exported backup restores each lot's original purchase date.
    purchase_date: datetime | None = None
    # Which portfolio to add to; None = the user's default portfolio. On batch add
    # the target lives on AddBatchRequest, so per-item values here are ignored.
    portfolio_id: int | None = None
    # Condition/grade of this lot (roadmap #7). None grading = unset.
    grading: str | None = None
    grade: str | None = Field(None, max_length=24)

    @model_validator(mode="after")
    def _validate_condition(self):
        self.grading, self.grade = _clean_condition(self.grading, self.grade)
        return self


class AddBatchRequest(BaseModel):
    # Camera scanner's batch mode: one "Add all" for a stack of scanned cards.
    # Capped so a single request can't queue unbounded work.
    items: list[AddCardRequest] = Field(..., min_length=1, max_length=100)
    # One target portfolio for the whole batch; None = the user's default.
    portfolio_id: int | None = None


class UpdateCardRequest(BaseModel):
    purchase_price: float | None = Field(None, ge=0)
    quantity: int | None = Field(None, ge=1)
    # Condition/grade edit. grading=None means "leave unchanged" (like the other
    # fields); the editor always sends a grading (defaulting Raw), so a lot's
    # condition is settable/fixable in place.
    grading: str | None = None
    grade: str | None = Field(None, max_length=24)

    @model_validator(mode="after")
    def _validate_condition(self):
        if self.grading is not None:
            self.grading, self.grade = _clean_condition(self.grading, self.grade)
        return self


class GradedValueRequest(BaseModel):
    card_id: str
    grading: str
    grade: str = Field(..., max_length=24)
    # Per copy. None clears it, handing the slab back to automatic pricing.
    value: float | None = Field(..., gt=0, le=100_000_000)


# Portfolio names: trimmed, 1-60 chars. Uniqueness (case-insensitive, per user)
# is enforced in the route so a clash can return a specific 409.
class CreatePortfolioRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


class RenamePortfolioRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


# ----- Helpers ----------------------------------------------------------------

def _fallback_prices(db: Session, card_ids: list[str]) -> tuple[dict[str, float], dict[str, str]]:
    """Prices + images for cards pokemontcg.io returns unpriced, in the app's
    source-accuracy order: the real TCGplayer price the daily job seeded into
    the local catalog from TCGCSV (the newest sets upstream lags on), then the
    latest recorded snapshot — the daily job's eBay sold-median. Returns only
    the cards a source could price (plus any catalog image, snapshot or not)."""
    prices: dict[str, float] = {}
    images: dict[str, str] = {}
    if not card_ids:
        return prices, images
    rows = card_catalog.get_cards(db, card_ids)
    for card_id in card_ids:
        row = rows.get(card_id)
        if row is None:
            continue
        data = row.data or {}
        price = extract_price(data)
        if price is not None:
            prices[card_id] = price
        image = (data.get("images") or {}).get("small")
        if image:
            images[card_id] = image
    remaining = [cid for cid in card_ids if cid not in prices]
    if remaining:
        for card_id, (price, _when) in latest_prices(db, remaining).items():
            prices[card_id] = price
    return prices, images


def fetch_prices(card_ids: list[str], db: Session | None = None) -> tuple[dict[str, float], dict[str, str]]:
    """Current price + image for each card, from the same sources the browsing
    pages show: the TCGplayer price the daily job took from TCGCSV, then the
    live pokemontcg.io figure for cards TCGCSV couldn't match, then whatever
    `_fallback_prices` has."""
    now = time.time()
    prices: dict[str, float] = {}
    images: dict[str, str] = {}
    missing: list[str] = []
    for card_id in dict.fromkeys(card_ids):
        cached = _price_cache.get(card_id)
        if cached and now - cached[0] < _PRICE_TTL:
            if cached[1] is not None:
                prices[card_id] = cached[1]
            if cached[2] is not None:
                images[card_id] = cached[2]
        else:
            missing.append(card_id)
    if not missing:
        return prices, images

    resolved: dict[str, float] = {}
    resolved_images: dict[str, str] = {}
    reached: set[str] = set()  # cards upstream gave a definitive answer for

    # 1) The daily job's TCGCSV price. It outranks the live call because callers
    #    snapshot what this returns, and pokemontcg.io can serve months-old
    #    prices (frozen since Oct 15, 2026) that would overwrite today's point.
    if db is not None:
        for card_id, row in card_catalog.get_cards(db, missing).items():
            block = card_catalog.mirror_block(row)
            price = extract_price({"tcgplayer": block}) if block else None
            if price is None:
                continue
            resolved[card_id] = price
            image = (row.data.get("images") or {}).get("small")
            if image:
                resolved_images[card_id] = image

    # 2) Live upstream for the rest, one call per 100. Synthetic variety ids (a
    #    [Staff] stamp etc.) aren't upstream cards, so skip them here — the
    #    catalog/snapshot fallback in step 3 prices them.
    upstream_ids = [cid for cid in missing
                    if cid not in resolved and not tcgcsv.is_variety_id(cid)]
    for i in range(0, len(upstream_ids), 100):
        chunk = upstream_ids[i:i + 100]
        q = " OR ".join(f'id:"{card_id}"' for card_id in chunk)
        try:
            response = _session.get(
                f"{BASE_URL}/cards",
                params={"q": q, "select": "id,tcgplayer,images", "pageSize": 250},
                timeout=_TIMEOUT,
            )
        except requests.RequestException:
            continue  # portfolio still renders; a transient failure retries next load
        if response.status_code != 200:
            continue
        reached.update(chunk)
        for c in response.json().get("data", []):
            card_id = c.get("id")
            if not card_id:
                continue
            price = extract_price(c)
            if price is not None:
                resolved[card_id] = price
            image = c.get("images", {}).get("small")
            if image:
                resolved_images[card_id] = image

    # 3) Cards neither could price: the catalog's stored price, then the latest
    #    snapshot (eBay median).
    if db is not None:
        gap = [cid for cid in missing if cid not in resolved]
        if gap:
            fb_prices, fb_images = _fallback_prices(db, gap)
            resolved.update(fb_prices)
            for cid, image in fb_images.items():
                resolved_images.setdefault(cid, image)

    for card_id in missing:
        price = resolved.get(card_id)
        image = resolved_images.get(card_id)
        # Cache a definitive upstream answer or any resolved fallback; a card
        # whose upstream chunk failed and that no source could price stays
        # uncached, so a transient upstream error is retried on the next load.
        if card_id in reached or price is not None or image is not None:
            _price_cache[card_id] = (now, price, image)
        if price is not None:
            prices[card_id] = price
        if image is not None:
            images[card_id] = image
    return prices, images


# ----- Portfolio helpers ------------------------------------------------------

def ensure_default_portfolio(db: Session, user) -> Portfolio:
    """The user's default portfolio, created on first need. Every user always
    has at least one portfolio; this is the fallback single-add/batch/import
    target and covers pre-existing zero-card users the migration didn't backfill."""
    existing = (
        db.query(Portfolio)
        .filter(Portfolio.user_id == user.id)
        .order_by(Portfolio.is_default.desc(), Portfolio.id)
        .first()
    )
    if existing is not None:
        return existing
    portfolio = Portfolio(user_id=user.id, name="My Portfolio", is_default=True)
    db.add(portfolio)
    db.commit()
    db.refresh(portfolio)
    return portfolio


def _owned_portfolio(db: Session, user, portfolio_id: int) -> Portfolio:
    """Fetch a portfolio the user owns, or 404. The ownership guard for every
    route that takes a portfolio_id from the client."""
    portfolio = (
        db.query(Portfolio)
        .filter(Portfolio.id == portfolio_id, Portfolio.user_id == user.id)
        .first()
    )
    if portfolio is None:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    return portfolio


def _resolve_target(db: Session, user, portfolio_id: int | None) -> Portfolio:
    """The portfolio an add should land in: the requested one (ownership-checked)
    or the user's default when none was given."""
    if portfolio_id is not None:
        return _owned_portfolio(db, user, portfolio_id)
    return ensure_default_portfolio(db, user)


def _name_taken(db: Session, user, name: str, exclude_id: int | None = None) -> bool:
    """Case-insensitive name clash within the user's own portfolios."""
    q = db.query(Portfolio).filter(
        Portfolio.user_id == user.id,
        func.lower(Portfolio.name) == name.lower(),
    )
    if exclude_id is not None:
        q = q.filter(Portfolio.id != exclude_id)
    return db.query(q.exists()).scalar()


def _manual_value_log(db: Session, user) -> list[GradedManualValue]:
    """Every value the user has set or removed on a slab, oldest first."""
    return (db.query(GradedManualValue)
            .filter(GradedManualValue.user_id == user.id)
            .order_by(GradedManualValue.set_at, GradedManualValue.id)
            .all())


def _manual_values(db: Session, user) -> dict[Holding, GradedManualValue]:
    """The user's current value for each slab; a removed one is absent."""
    latest = {(r.card_id, r.grader, r.grade): r for r in _manual_value_log(db, user)}
    return {holding: row for holding, row in latest.items() if row.value is not None}


def _prune_manual_values(db: Session, user) -> None:
    """Drop values for slabs the user no longer holds in any portfolio, so
    re-adding one later doesn't resurrect a forgotten figure. The caller commits."""
    log = _manual_value_log(db, user)
    if not log:
        return
    db.flush()
    held = set(db.query(PortfolioCard.card_id, PortfolioCard.grading, PortfolioCard.grade)
               .filter(PortfolioCard.user_id == user.id).distinct().tuples())
    for row in log:
        if (row.card_id, row.grader, row.grade) not in held:
            db.delete(row)


# ----- Routes ----------------------------------------------------------------

@router.get("/portfolios")
def list_portfolios(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """The user's portfolios (default first, then oldest), each with its lot
    count. Creates the default portfolio on first call so the list is never empty."""
    ensure_default_portfolio(db, current_user)
    counts = dict(
        db.query(PortfolioCard.portfolio_id, func.count(PortfolioCard.id))
        .filter(PortfolioCard.user_id == current_user.id)
        .group_by(PortfolioCard.portfolio_id)
        .all()
    )
    portfolios = (
        db.query(Portfolio)
        .filter(Portfolio.user_id == current_user.id)
        .order_by(Portfolio.is_default.desc(), Portfolio.id)
        .all()
    )
    return [
        {
            "id": p.id,
            "name": p.name,
            "is_default": p.is_default,
            "created_at": p.created_at,
            "card_count": counts.get(p.id, 0),
        }
        for p in portfolios
    ]


@router.post("/portfolios")
def create_portfolio(body: CreatePortfolioRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Portfolio name can't be empty")
    # Make sure the default exists so the first user-made portfolio is never the
    # only one (delete-the-last is blocked below).
    ensure_default_portfolio(db, current_user)
    if _name_taken(db, current_user, name):
        raise HTTPException(status_code=409, detail="You already have a portfolio with that name")
    portfolio = Portfolio(user_id=current_user.id, name=name, is_default=False)
    db.add(portfolio)
    db.commit()
    db.refresh(portfolio)
    return {
        "id": portfolio.id,
        "name": portfolio.name,
        "is_default": portfolio.is_default,
        "created_at": portfolio.created_at,
        "card_count": 0,
    }


@router.patch("/portfolios/{portfolio_id}")
def rename_portfolio(portfolio_id: int, body: RenamePortfolioRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    portfolio = _owned_portfolio(db, current_user, portfolio_id)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Portfolio name can't be empty")
    if _name_taken(db, current_user, name, exclude_id=portfolio.id):
        raise HTTPException(status_code=409, detail="You already have a portfolio with that name")
    portfolio.name = name
    db.commit()
    return {"message": "Portfolio renamed"}


@router.delete("/portfolios/{portfolio_id}")
def delete_portfolio(portfolio_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    portfolio = _owned_portfolio(db, current_user, portfolio_id)
    total = db.query(func.count(Portfolio.id)).filter(Portfolio.user_id == current_user.id).scalar()
    if total <= 1:
        raise HTTPException(status_code=400, detail="You can't delete your only portfolio")
    # Deleting a portfolio deletes the lots it holds (there's no FK cascade).
    db.query(PortfolioCard).filter(
        PortfolioCard.portfolio_id == portfolio.id,
        PortfolioCard.user_id == current_user.id,
    ).delete(synchronize_session=False)
    db.delete(portfolio)
    _prune_manual_values(db, current_user)
    db.commit()
    return {"message": "Portfolio deleted"}


@router.post("/portfolio/add")
def add_card(body: AddCardRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    if tcgcsv.is_variety_id(body.card_id):
        # A stamp/mark variety exists only in the catalog — pokemontcg.io has no
        # such id — so resolve it there, never upstream.
        row = card_catalog.get_card(db, body.card_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Card not found")
        card_data = card_catalog.card_payload(row)
    else:
        try:
            response = _session.get(f"{BASE_URL}/cards/{body.card_id}", timeout=_TIMEOUT)
        except requests.RequestException:
            raise HTTPException(status_code=504, detail="Card lookup timed out. Please try again.")
        if response.status_code != 200:
            raise HTTPException(status_code=404, detail="Card not found")
        card_data = response.json().get("data", {})
    card_name = card_data.get("name", "Unknown")

    # Same source order as fetch_prices: this becomes the purchase price when
    # the user leaves it blank. Seed the price cache with the resolved value
    # (not the bare upstream one) so the next /portfolio load doesn't read back
    # a cached None and hide the fallback price.
    block = card_catalog.mirror_block(card_catalog.get_card(db, body.card_id))
    market_price = extract_price({"tcgplayer": block}) if block else None
    if market_price is None:
        market_price = extract_price(card_data)
    if market_price is None:
        market_price = _fallback_prices(db, [body.card_id])[0].get(body.card_id)
    _price_cache[body.card_id] = (time.time(), market_price, card_data.get("images", {}).get("small"))

    purchase_price = body.purchase_price
    if purchase_price is None:
        # A graded card can't be auto-priced from the raw TCGplayer market —
        # that figure is the ungraded value, not the slab's. Require the price paid.
        if _is_graded(body.grading):
            raise HTTPException(status_code=400, detail="Enter the price you paid for this graded card.")
        purchase_price = market_price
        if purchase_price is None:
            raise HTTPException(status_code=400, detail="No market price available for this card. Enter a purchase price.")

    target = _resolve_target(db, current_user, body.portfolio_id)
    card = PortfolioCard(
        user_id=current_user.id,
        portfolio_id=target.id,
        card_id=body.card_id,
        card_name=card_name,
        purchase_price=purchase_price,
        quantity=body.quantity,
        grading=body.grading,
        grade=body.grade,
    )
    # Set the date only when supplied — passing None would write NULL and suppress
    # the column's default=utcnow.
    if body.purchase_date is not None:
        card.purchase_date = body.purchase_date
    db.add(card)
    db.commit()
    db.refresh(card)
    # Count the same *holding* (card + grading + grade), since a differently-graded
    # copy of the same card is a separate holding on the Portfolio grid.
    total = db.query(func.sum(PortfolioCard.quantity)).filter(
        PortfolioCard.user_id == current_user.id,
        PortfolioCard.portfolio_id == target.id,
        PortfolioCard.card_id == body.card_id,
        PortfolioCard.grading == body.grading,
        PortfolioCard.grade == body.grade,
    ).scalar()
    if total > body.quantity:
        return {"message": f"Added, you now have {total} total", "id": card.id}
    return {"message": "Card added", "id": card.id}


@router.post("/portfolio/add-batch")
def add_card_batch(body: AddBatchRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Bulk add for the scanner's batch mode. Every id comes from a scan, so it's
    a `card_catalog` row — names resolve from the catalog (no upstream single-card
    GET per card) and any auto-priced items (no purchase_price given) are filled
    from ONE batched `fetch_prices` pass. A per-item failure is reported, not
    fatal, so one bad id doesn't sink the rest of the batch."""
    target = _resolve_target(db, current_user, body.portfolio_id)
    rows = card_catalog.get_cards(db, [item.card_id for item in body.items])

    # Resolve market price for the auto-priced items in one fetch_prices pass.
    # Graded items are excluded — a slab can't take the raw market price.
    need_price = [item.card_id for item in body.items
                  if item.purchase_price is None and not _is_graded(item.grading)]
    market_prices: dict[str, float] = {}
    if need_price:
        market_prices, _ = fetch_prices(need_price, db)

    to_add: list[PortfolioCard] = []
    failed: list[dict] = []
    for item in body.items:
        row = rows.get(item.card_id)
        if row is None:
            failed.append({"card_id": item.card_id, "reason": "Card not found"})
            continue
        purchase_price = item.purchase_price
        if purchase_price is None:
            if _is_graded(item.grading):
                failed.append({"card_id": item.card_id, "reason": "Graded cards need a purchase price"})
                continue
            purchase_price = market_prices.get(item.card_id)
            if purchase_price is None:
                failed.append({"card_id": item.card_id, "reason": "No market price available"})
                continue
        card = PortfolioCard(
            user_id=current_user.id,
            portfolio_id=target.id,
            card_id=item.card_id,
            card_name=card_catalog.card_payload(row).get("name", "Unknown"),
            purchase_price=purchase_price,
            quantity=item.quantity,
            grading=item.grading,
            grade=item.grade,
        )
        # Preserve an imported lot's original date; None keeps the default=utcnow.
        if item.purchase_date is not None:
            card.purchase_date = item.purchase_date
        to_add.append(card)

    for card in to_add:
        db.add(card)
    if to_add:
        db.commit()

    added = len(to_add)
    if added:
        message = f"Added {added} card{'s' if added != 1 else ''} to your portfolio"
    else:
        message = "No cards were added"
    return {"added": added, "failed": failed, "message": message}


@router.get("/portfolio")
def get_portfolio(
    portfolio_id: int | None = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # No portfolio_id = all of the user's lots across every portfolio (what the
    # owned-badge cache relies on); a portfolio_id scopes to that one collection.
    query = db.query(PortfolioCard).filter(PortfolioCard.user_id == current_user.id)
    if portfolio_id is not None:
        _owned_portfolio(db, current_user, portfolio_id)
        query = query.filter(PortfolioCard.portfolio_id == portfolio_id)
    cards = query.all()

    prices, images = fetch_prices([c.card_id for c in cards], db)
    record_snapshots(db, prices)
    # Slab prices are read, never fetched, here: they come from eBay sold comps,
    # which the daily job scrapes for every held combo. Scraping in a request
    # would put a multi-second third-party fetch on the portfolio page.
    graded = latest_graded_prices(
        db, [(c.card_id, c.grading, c.grade) for c in cards if _is_graded(c.grading)])
    manual = _manual_values(db, current_user)
    # Each card's daily-change baseline (the most recent prior-day snapshot,
    # stepping past a close that already equals the current price)
    prev = change_baselines(db, prices)

    result = []
    for c in cards:
        # A graded lot is never valued from the raw TCGplayer price — that's the
        # ungraded figure. It gets the slab's own market (eBay comps for that
        # exact grade) when the daily fill has found one recently enough, and
        # otherwise stays at current_price=None, which is the phase-1 behavior:
        # the frontend values it at cost and shows an em dash for P&L.
        # The owner's own value beats both: they entered it on purpose, so an
        # automatic price must not silently replace it.
        price_source = price_sample = price_set_at = None
        if _is_graded(c.grading):
            holding = (c.card_id, c.grading, c.grade)
            own, slab = manual.get(holding), graded.get(holding)
            current_price = None
            if own:
                current_price, price_source, price_set_at = own.value, "manual", own.set_at
            elif slab:
                current_price, price_source, price_sample = slab[0], "ebay_graded", slab[2]
        else:
            current_price = prices.get(c.card_id)
        gain_loss = round((current_price - c.purchase_price) * c.quantity, 2) if current_price is not None else None
        gain_loss_pct = round(((current_price - c.purchase_price) / c.purchase_price) * 100, 2) if current_price and c.purchase_price else None
        change = None
        # `prev` is the RAW series' baseline, keyed by card_id alone, so it must
        # never anchor a slab's day-change — that would measure this grade's
        # price against the ungraded card's yesterday. A graded day-change needs
        # the previous point from the graded series; not built yet.
        if current_price is not None and not _is_graded(c.grading) and c.card_id in prev:
            prev_price, since = prev[c.card_id]
            change = price_change(current_price, prev_price, since)
        result.append({
            "id": c.id,
            "card_id": c.card_id,
            "card_name": c.card_name,
            "quantity": c.quantity,
            "purchase_price": c.purchase_price,
            "purchase_date": c.purchase_date,
            "current_price": current_price,
            "gain_loss": gain_loss,
            "gain_loss_pct": gain_loss_pct,
            "price_change": change,
            "image_url": images.get(c.card_id),
            "grading": c.grading,
            "grade": c.grade,
            # Only set for a slab, so the UI never passes these off as a TCGplayer
            # market price: "ebay_graded" plus the number of sales behind the
            # median, or "manual" plus when the owner entered it.
            "price_source": price_source,
            "price_sample": price_sample,
            "price_set_at": price_set_at,
        })
    return result


@router.get("/portfolio/history")
def get_portfolio_history(
    portfolio_id: int | None = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(PortfolioCard).filter(PortfolioCard.user_id == current_user.id)
    if portfolio_id is not None:
        _owned_portfolio(db, current_user, portfolio_id)
        query = query.filter(PortfolioCard.portfolio_id == portfolio_id)
    cards = query.all()
    if not cards:
        return []

    raw_qty: dict[str, int] = {}
    slab_qty: dict[Holding, int] = {}
    slab_cost: dict[Holding, float] = {}
    for c in cards:
        if _is_graded(c.grading):
            holding = (c.card_id, c.grading, c.grade)
            slab_qty[holding] = slab_qty.get(holding, 0) + c.quantity
            slab_cost[holding] = slab_cost.get(holding, 0) + c.purchase_price * c.quantity
        else:
            raw_qty[c.card_id] = raw_qty.get(c.card_id, 0) + c.quantity
    card_ids = {c.card_id for c in cards}

    # Portfolio value history is derived from the shared card-price snapshots
    # (headline rows only — per-variant rows would overwrite the real price),
    # scoped to the cards this user holds. A slab's own card is included for its
    # dates alone, so an all-graded portfolio still gets a chart.
    snapshots = (
        db.query(CardPriceSnapshot)
        .filter(
            CardPriceSnapshot.card_id.in_(card_ids),
            CardPriceSnapshot.variant == "",
        )
        .order_by(CardPriceSnapshot.snapshot_date)
        .all()
    )
    raw_by_day: dict[date, dict[str, float]] = {}
    for s in snapshots:
        raw_by_day.setdefault(s.snapshot_date.date(), {})[s.card_id] = s.price

    auto_by_day: dict[date, dict[Holding, float]] = {}
    own_by_day: dict[date, dict[Holding, float | None]] = {}
    if slab_qty:
        slab_rows = (
            db.query(GradedPriceSnapshot)
            .filter(GradedPriceSnapshot.card_id.in_({h[0] for h in slab_qty}))
            .order_by(GradedPriceSnapshot.snapshot_date)
        )
        for r in slab_rows:
            holding = (r.card_id, r.grader, r.grade)
            if holding in slab_qty and r.price is not None:
                auto_by_day.setdefault(r.snapshot_date.date(), {})[holding] = r.price
        for r in _manual_value_log(db, current_user):
            holding = (r.card_id, r.grader, r.grade)
            if holding in slab_qty:
                own_by_day.setdefault(r.set_at.date(), {})[holding] = r.value

    # One point per day; carry each card's last known price forward so days
    # missing a snapshot for some cards still get a full portfolio total
    raw_now: dict[str, float] = {}
    auto_now: dict[Holding, tuple[float, date]] = {}
    own_now: dict[Holding, float | None] = {}
    history = []
    for day in sorted({*raw_by_day, *auto_by_day, *own_by_day}):
        raw_now.update(raw_by_day.get(day, {}))
        auto_now.update({h: (price, day) for h, price in auto_by_day.get(day, {}).items()})
        own_now.update(own_by_day.get(day, {}))
        total = sum(price * raw_qty.get(card_id, 0) for card_id, price in raw_now.items())
        # Same order of preference as GET /portfolio, so the chart's last point
        # agrees with the headline total: own value, recent slab price, cost
        for holding, qty in slab_qty.items():
            own, auto = own_now.get(holding), auto_now.get(holding)
            if own is not None:
                total += own * qty
            elif auto and (day - auto[1]).days <= GRADED_MAX_AGE_DAYS:
                total += auto[0] * qty
            else:
                total += slab_cost[holding]
        history.append({"date": day.isoformat(), "total_value": round(total, 2)})
    return history


@router.get("/portfolio/set-completion")
def get_set_completion(
    portfolio_id: int | None = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Per-set completion for the sets the user owns cards in: how many distinct
    cards of each set they hold vs the set's master total (`total`, secret rares
    included — the "own everything" number). No portfolio_id = account-wide (all
    the user's portfolios); a portfolio_id scopes to that collection. Synthetic
    stamp/mark varieties are excluded — a `~v` card isn't one of the set's
    printed cards. Best-effort: a catalog/sets hiccup returns a partial list,
    never a 500."""
    query = (
        db.query(PortfolioCard.card_id)
        .filter(PortfolioCard.user_id == current_user.id)
        .distinct()
    )
    if portfolio_id is not None:
        _owned_portfolio(db, current_user, portfolio_id)
        query = query.filter(PortfolioCard.portfolio_id == portfolio_id)
    card_ids = [cid for (cid,) in query.all() if cid and not tcgcsv.is_variety_id(cid)]
    if not card_ids:
        return []

    try:
        # set_id from the catalog (authoritative); fall back to parsing the id —
        # a real pokemontcg.io id is "<set_id>-<number>" and set ids carry no
        # hyphen, so a held card not yet in the catalog still maps correctly.
        rows = card_catalog.get_cards(db, card_ids)
        owned_by_set: dict[str, int] = {}
        for cid in card_ids:
            row = rows.get(cid)
            set_id = row.set_id if row and row.set_id else cid.rsplit("-", 1)[0]
            if set_id:
                owned_by_set[set_id] = owned_by_set.get(set_id, 0) + 1

        sets = cards_router.sets_by_id()
    except Exception:  # noqa: BLE001 — never 500 a best-effort rollup
        return []

    result = []
    for set_id, owned in owned_by_set.items():
        s = sets.get(set_id) or {}
        images = s.get("images") or {}
        total = s.get("total") or card_catalog.set_count(db, set_id) or owned
        result.append({
            "set_id": set_id,
            "set_name": s.get("name") or set_id,
            "series": s.get("series"),
            "release_date": s.get("releaseDate"),
            "printed_total": s.get("printedTotal"),
            "owned": owned,
            "total": total,
            "logo": images.get("logo"),
            "symbol": images.get("symbol"),
        })
    # Nearest-to-complete first, then newest set, then name — a friendly default
    # the frontend can re-sort. Stable sort, applied least-significant key first.
    result.sort(key=lambda r: r["set_name"])
    result.sort(key=lambda r: r["release_date"] or "", reverse=True)
    result.sort(key=lambda r: (r["owned"] / r["total"]) if r["total"] else 0, reverse=True)
    return result


@router.put("/portfolio/graded-value")
def set_graded_value(body: GradedValueRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Set (or clear, with value=null) what the owner says a slab is worth per copy."""
    if not _is_graded(body.grading):
        raise HTTPException(status_code=400, detail="Only graded cards can have their value set by hand.")
    holding = dict(card_id=body.card_id, grade=body.grade)
    held = db.query(PortfolioCard.id).filter_by(
        user_id=current_user.id, grading=body.grading, **holding).first()
    if held is None:
        raise HTTPException(status_code=404, detail="Card not found in portfolio")
    log = (db.query(GradedManualValue)
           .filter_by(user_id=current_user.id, grader=body.grading, **holding)
           .order_by(GradedManualValue.set_at, GradedManualValue.id).all())
    now = utcnow()
    today = log.pop() if log and log[-1].set_at.date() == now.date() else None
    if body.value is None and not (log and log[-1].value is not None):
        # Nothing from an earlier day to end, so leave no trace of today's entry
        if today:
            db.delete(today)
    else:
        if today is None:
            today = GradedManualValue(user_id=current_user.id, grader=body.grading, **holding)
            db.add(today)
        today.value = body.value
        today.set_at = now
    db.commit()
    return {"message": "Value removed" if body.value is None else "Value saved"}


@router.patch("/portfolio/{portfolio_card_id}")
def update_card(portfolio_card_id: int, body: UpdateCardRequest, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    card = db.query(PortfolioCard).filter(
        PortfolioCard.id == portfolio_card_id,
        PortfolioCard.user_id == current_user.id,
    ).first()
    if not card:
        raise HTTPException(status_code=404, detail="Card not found in portfolio")
    if body.purchase_price is not None:
        card.purchase_price = body.purchase_price
    if body.quantity is not None:
        card.quantity = body.quantity
    # grading=None means "unchanged"; a sent grading (Raw or a grader) sets the
    # pair — the validator already normalized them together.
    if body.grading is not None:
        card.grading = body.grading
        card.grade = body.grade
        _prune_manual_values(db, current_user)
    db.commit()
    return {"message": "Card updated"}


@router.delete("/portfolio/{portfolio_card_id}")
def remove_card(portfolio_card_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    card = db.query(PortfolioCard).filter(
        PortfolioCard.id == portfolio_card_id,
        PortfolioCard.user_id == current_user.id,
    ).first()
    if not card:
        raise HTTPException(status_code=404, detail="Card not found in portfolio")
    db.delete(card)
    _prune_manual_values(db, current_user)
    db.commit()
    return {"message": "Card removed"}
