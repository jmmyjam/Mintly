"""Local card catalog over `card_catalog` — the upstream card list mirrored
into the DB so browsing is served in milliseconds instead of a 2-5s upstream
call (and keeps working when pokemontcg.io is down).

Filled by the daily crawl (scripts/snapshot_all.py) and topped up whenever the
cards router falls back to the upstream proxy. List queries are only served
from the catalog once a complete crawl has stamped the `last_full_sync` marker
(`is_synced`) — before that, a partially filled catalog would confidently
return incomplete search pages. Single-card lookups are always safe: one row
is one whole card.
"""
from datetime import datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import CatalogCard, CatalogMeta, utcnow

PAGE_SIZE = 50  # same paged envelope as the upstream proxy path

# A viewed card whose stored price is older than this gets a background
# re-fetch from upstream (matches the old response cache's 6h freshness)
PRICE_TTL = timedelta(hours=6)

# Only the fields the frontend uses — mirrors _CARD_FIELDS in the cards
# router, so catalog hits and proxy fallbacks serve the same shape.
# "varietyOf" isn't an upstream field: the daily job stamps it on synthetic
# stamp/mark variety cards (see scripts/snapshot_all.py variety_fill) with the
# base card's id; real upstream cards never carry it (the `if k in card` guard
# below skips it), so it costs them nothing.
_KEEP = ("id", "name", "number", "rarity", "artist", "hp", "types", "images",
         "set", "tcgplayer", "varietyOf")

_SYNC_KEY = "last_full_sync"


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def upsert_cards(db: Session, cards: list[dict], commit: bool = True,
                 keep_stored_prices: bool = True) -> int:
    """Insert or update catalog rows from upstream card dicts; returns how many
    were written. Stamps price_updated_at — callers only pass freshly fetched
    upstream data, never catalog reads.

    `keep_stored_prices` (the request-path default) protects a stored prices
    block from the two ways an upstream refetch can degrade it: a price-less
    response wiping a TCGCSV-filled block (upstream lags months behind on new
    sets), and upstream's own figure overwriting a block the daily job sourced
    from TCGCSV (`tcgplayer.priceSource == "tcgcsv"`, which is most of the
    catalog — upstream's figures can be months old). The daily
    crawl passes False: it re-arbitrates every card's price source with fresh
    data in hand, and its verdict must land verbatim — including clearing a
    stored block for a card no source prices any more, which would otherwise
    fossilize forever. The flag guards the job-arbitrated images block the
    same way (TCGplayer scans substituted for dead upstream URLs, and the
    verified stamp that spares re-checking live ones — see image_fill)."""
    now = utcnow()
    by_id = {c["id"]: c for c in cards if c.get("id")}
    if not by_id:
        return 0
    existing = {
        r.card_id: r
        for r in db.query(CatalogCard).filter(CatalogCard.card_id.in_(by_id))
    }
    for card_id, card in by_id.items():
        row = existing.get(card_id)
        if row is None:
            row = CatalogCard(card_id=card_id)
            db.add(row)
        card_set = card.get("set") or {}
        types = card.get("types") or []
        row.name = card.get("name")
        row.number = card.get("number")
        row.set_id = card_set.get("id")
        row.rarity = card.get("rarity")
        row.types = f"|{'|'.join(types)}|" if types else None
        row.release_date = card_set.get("releaseDate")
        data = {k: card[k] for k in _KEEP if k in card}
        # The fresh price_updated_at still counts when the stored block is
        # kept — the upstream check IS the refresh.
        if row.data and keep_stored_prices:
            stored_tcg = row.data.get("tcgplayer") or {}
            if stored_tcg.get("prices") and (
                    not (data.get("tcgplayer") or {}).get("prices")
                    or stored_tcg.get("priceSource") == "tcgcsv"):
                data["tcgplayer"] = stored_tcg
            # The daily job also arbitrates the images block (see image_fill):
            # a TCGplayer-substituted block must survive this refresh (upstream
            # still serves the dead URLs it replaced), and an unchanged
            # upstream URL keeps its `verified` stamp so the next crawl
            # doesn't HEAD-check it again. The crawl itself passes False and
            # re-arbitrates both.
            stored_images = row.data.get("images") or {}
            if (stored_images.get("source") == "tcgplayer"
                    or (stored_images.get("verified")
                        and stored_images.get("small")
                        == (data.get("images") or {}).get("small"))):
                data["images"] = stored_images
        row.data = data
        row.price_updated_at = now
    if commit:
        db.commit()
    return len(by_id)


def get_card(db: Session, card_id: str) -> CatalogCard | None:
    return db.get(CatalogCard, card_id)


def get_cards(db: Session, card_ids: list[str]) -> dict[str, CatalogCard]:
    """Batch primary-key fetch — {card_id: row} for the ids that exist."""
    if not card_ids:
        return {}
    return {
        r.card_id: r
        for r in db.query(CatalogCard).filter(CatalogCard.card_id.in_(card_ids))
    }


def card_payload(row: CatalogCard) -> dict:
    # Shallow copy: annotate_price_changes mutates the dict (priceChange), and
    # that must never bleed into the stored JSON
    return dict(row.data)


def mirror_block(row: CatalogCard | None) -> dict | None:
    """The row's `tcgplayer` block if the daily job priced it from TCGCSV, else
    None. Request paths must prefer it to a live pokemontcg.io price, which can
    be months old and would overwrite the day's snapshot with a wrong figure."""
    block = ((row.data if row is not None else None) or {}).get("tcgplayer") or {}
    if block.get("priceSource") == "tcgcsv" and block.get("prices"):
        return block
    return None


def price_is_stale(row: CatalogCard) -> bool:
    return row.price_updated_at is None or utcnow() - row.price_updated_at > PRICE_TTL


def _as_list(v: "str | list[str] | None") -> list[str] | None:
    """Normalize a single value or a list into a non-empty list (or None)."""
    if v is None:
        return None
    values = [v] if isinstance(v, str) else list(v)
    values = [x for x in values if x]
    return values or None


def search(db: Session, *, name: str | None = None, number: str | None = None,
           set_id: "str | list[str] | None" = None, rarity: "str | list[str] | None" = None,
           type_: "str | list[str] | None" = None, page: int = 1) -> tuple[dict, list[str]]:
    """Paged catalog query. name is a substring match (case-insensitive); the
    rest are exact. set_id/rarity/type_ accept a single value or a list — a
    list ORs within that facet (match ANY of the chosen sets/rarities/types)
    while different facets still AND together. Returns (envelope in the proxy's
    shape, ids on this page whose stored price is past PRICE_TTL — the router
    refreshes those in the background)."""
    set_ids = _as_list(set_id)
    rarities = _as_list(rarity)
    types = _as_list(type_)
    q = db.query(CatalogCard)
    if name:
        q = q.filter(CatalogCard.name.ilike(f"%{_escape_like(name)}%", escape="\\"))
    if number:
        q = q.filter(CatalogCard.number == number)
    if set_ids:
        q = q.filter(CatalogCard.set_id.in_(set_ids))
    if rarities:
        q = q.filter(CatalogCard.rarity.in_(rarities))
    if types:
        q = q.filter(or_(*[
            CatalogCard.types.like(f"%|{_escape_like(t)}|%", escape="\\") for t in types
        ]))
    total = q.count()
    rows = (
        q.order_by(
            # newest sets first; within a set, natural card-number order
            func.coalesce(CatalogCard.release_date, "").desc(),
            CatalogCard.set_id,
            func.length(CatalogCard.number),
            CatalogCard.number,
            CatalogCard.card_id,
        )
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )
    envelope = {
        "data": [card_payload(r) for r in rows],
        "page": page,
        "pageSize": PAGE_SIZE,
        "totalCount": total,
    }
    return envelope, [r.card_id for r in rows if price_is_stale(r)]


def set_count(db: Session, set_id: str) -> int:
    """How many of a set's cards the catalog holds — checked against the sets
    list's `total` before serving a set page (a half-crawled new set must
    proxy, not serve short pages)."""
    return (
        db.query(func.count(CatalogCard.card_id))
        .filter(CatalogCard.set_id == set_id)
        .scalar()
        or 0
    )


def is_synced(db: Session) -> bool:
    return db.get(CatalogMeta, _SYNC_KEY) is not None


def last_full_sync(db: Session) -> datetime | None:
    """When the last COMPLETE crawl stamped the marker, or None if one never
    has. `is_synced` answers "can list endpoints trust the catalog"; this
    answers "how old is that trust", which is what the daily job's alerting needs."""
    row = db.get(CatalogMeta, _SYNC_KEY)
    if row is None or not row.value:
        return None
    try:
        return datetime.fromisoformat(row.value)
    except ValueError:  # a hand-edited or truncated marker shouldn't crash a run
        return None


def mark_full_sync(db: Session) -> None:
    row = db.get(CatalogMeta, _SYNC_KEY)
    if row is None:
        row = CatalogMeta(key=_SYNC_KEY)
        db.add(row)
    row.value = utcnow().isoformat()
    db.commit()
