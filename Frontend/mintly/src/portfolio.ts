// Shared portfolio math + date helpers, used by both the Portfolio grid and the
// per-card Holding route (/portfolio/:cardId), so the two pages compute a card's
// quantity, cost basis, average paid, value and P&L exactly the same way.

import type { PortfolioCard, PriceChange } from './api'
import { holdingKey } from './grading'

// One HOLDING — a card in one condition — can have several lots (separate
// purchases at different prices). Roadmap #7 Option B: a card held raw and the
// same card in a slab are DIFFERENT holdings (`key` = card_id + grading + grade),
// so the grid tiles them apart. `grading`/`grade` are the shared condition of the
// holding's lots.
export interface CardGroup {
  key: string
  card_id: string
  card_name: string
  grading: string | null
  grade: string | null
  current_price: number | null
  price_change: PriceChange | null
  image_url: string | null
  // Every lot in a holding is the same card at the same grade, so they all
  // price from the same source — the group carries the first lot's.
  price_source: string | null
  price_sample: number | null
  price_set_at: string | null
  lots: PortfolioCard[]
}

// How a holding's `current_price` was arrived at, for labelling it honestly.
// "ebay" is a scraped median over `sales` recent sold comps, not a market quote;
// "manual" is the owner's own figure, with the date they entered it.
// "cost" means nothing could price it, so the value shown IS what was paid.
export type PriceBasis =
  | { kind: 'market' }
  | { kind: 'ebay'; sales: number }
  | { kind: 'manual'; setAt: string | null }
  | { kind: 'cost' }

export function priceBasis(g: Pick<CardGroup, 'current_price' | 'price_source' | 'price_sample' | 'price_set_at'>): PriceBasis {
  if (g.current_price == null) return { kind: 'cost' }
  if (g.price_source === 'ebay_graded') return { kind: 'ebay', sales: g.price_sample ?? 0 }
  if (g.price_source === 'manual') return { kind: 'manual', setAt: g.price_set_at }
  return { kind: 'market' }
}

// ----- Date helpers ----------------------------------------------------------

// purchase_date arrives as naive UTC with no zone suffix; anchor it with Z so
// it converts to the local date instead of being read as local time.
export function parseUTCDate(d: string): Date {
  return new Date(d.endsWith('Z') ? d : d + 'Z')
}

export function localISODate(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

// The local calendar day a purchase falls on, as YYYY-MM-DD (for chart markers)
export function lotISODate(d: string): string {
  return localISODate(parseUTCDate(d))
}

export function formatLotDate(d: string): string {
  return parseUTCDate(d).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })
}

// A "Jul 17" chart-axis label from a YYYY-MM-DD string (already a calendar date)
export function formatChartDate(d: string): string {
  return new Date(d + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
}

// ----- Grouping + metrics ----------------------------------------------------

// Groups lots into holdings by (card_id, grading, grade) — Option B. Lots with no
// grading (pre-feature / unset) share a key, so they collapse into one holding as
// before.
export function groupByCard(cards: PortfolioCard[]): CardGroup[] {
  const map = new Map<string, CardGroup>()
  for (const c of cards) {
    const key = holdingKey(c.card_id, c.grading, c.grade)
    const group = map.get(key)
    if (group) {
      group.lots.push(c)
    } else {
      map.set(key, {
        key,
        card_id: c.card_id,
        card_name: c.card_name,
        grading: c.grading,
        grade: c.grade,
        current_price: c.current_price,
        price_change: c.price_change,
        image_url: c.image_url,
        price_source: c.price_source ?? null,
        price_sample: c.price_sample ?? null,
        price_set_at: c.price_set_at ?? null,
        lots: [c],
      })
    }
  }
  return [...map.values()]
}

function round2(n: number): number {
  return Math.round(n * 100) / 100
}

export interface GroupMetrics {
  qty: number
  cost: number
  avg: number
  market: number | null
  value: number
  // gain is null when the card has no market price (it can't be a gainer/loser)
  gain: number | null
  gainPct: number | null
  minPaid: number
  maxPaid: number
  // today's move across the whole holding: per-unit day change × quantity
  dayChange: number | null
  // newest / oldest purchase timestamps (ms), for sorting + "since" copy
  added: number
  firstAdded: number
}

// Everything the grid tile and the holding page derive from a card's lots.
export function groupMetrics(g: CardGroup): GroupMetrics {
  const lots = g.lots
  const qty = lots.reduce((s, l) => s + l.quantity, 0)
  const cost = lots.reduce((s, l) => s + l.purchase_price * l.quantity, 0)
  const avg = qty > 0 ? cost / qty : 0
  const value = lots.reduce((s, l) => s + (l.current_price ?? l.purchase_price) * l.quantity, 0)
  const gain = g.current_price != null ? lots.reduce((s, l) => s + (l.gain_loss ?? 0), 0) : null
  const gainPct = gain != null && cost > 0 ? round2((gain / cost) * 100) : null
  const paid = lots.map(l => l.purchase_price)
  const times = lots.map(l => parseUTCDate(l.purchase_date).getTime() || 0)
  return {
    qty,
    cost,
    avg,
    market: g.current_price,
    value,
    gain,
    gainPct,
    minPaid: Math.min(...paid),
    maxPaid: Math.max(...paid),
    dayChange: g.price_change ? round2(g.price_change.amount * qty) : null,
    added: Math.max(...times),
    firstAdded: Math.min(...times),
  }
}
