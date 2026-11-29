// Reactions under a message, in a channel or a direct message (#issues 2026-11-15): tap a chip to
// add or take back yours; hold it (or right-click) for who reacted that way and when; the button
// to add one sits where the reactions are, not at the far right.
import type React from 'react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { topEmojis } from '../core/actions'
import { displayName } from '../core/model'
import { me } from '../core/sync'
import { Avatar, Popover, Sheet, SheetOrPopover, takeAnchor, useWide, type Anchor } from './common'
import { SmilePlusIcon } from './icons'

export const MORE_EMOJIS = [
  '👍', '❤️', '😂', '🎉', '🙏', '👀', '🔥', '👏', '😍', '🤔', '😮', '😢',
  '😅', '🙌', '💪', '✅', '❌', '💯', '🚀', '✨', '🌱', '☕', '🍕', '🍻',
  '😊', '😎', '🤗', '🥳', '😴', '🤯', '😬', '🙈', '👋', '🤝', '👌', '✌️',
  '💡', '📌', '📅', '⏰', '🎶', '📷', '🌞', '🌧️', '❄️', '🌈', '🐝', '🌻',
]

/** One emoji under a message: who gave it (pubkey → when, in seconds), and whether I did. */
export interface Chip { emoji: string; who: Map<string, number>; mine: boolean }

/** Hold (0.5 s) or right-click: LONG; a tap: TAP (not after a hold). On a laptop, hovering the chip
 *  for a moment: HOVER (on) and leaving it: HOVER (off). */
function useHold(long: () => void, tap: () => void, hover: (on: boolean) => void) {
  const t = useRef<ReturnType<typeof setTimeout> | null>(null)
  const h = useRef<ReturnType<typeof setTimeout> | null>(null)
  const held = useRef(false)
  const clear = () => { if (t.current) clearTimeout(t.current); t.current = null }
  const unhover = () => { if (h.current) clearTimeout(h.current); h.current = null }
  useEffect(() => () => { clear(); unhover() }, [])
  return {
    // the message under it has its own hold (its actions): this one is the chip's alone
    onPointerDown: (e: React.PointerEvent) => { e.stopPropagation(); held.current = false; clear(); unhover(); t.current = setTimeout(() => { held.current = true; long() }, 500) },
    onPointerUp: clear, onPointerCancel: clear,
    onPointerEnter: (e: React.PointerEvent) => { if (e.pointerType === 'mouse') { unhover(); h.current = setTimeout(() => hover(true), 450) } },
    onPointerLeave: (e: React.PointerEvent) => { clear(); unhover(); if (e.pointerType === 'mouse') hover(false) },
    // right-click (no click follows it); on a phone the hold above fired already
    onContextMenu: (e: React.MouseEvent) => { e.preventDefault(); e.stopPropagation(); if (!held.current) { clear(); long() } },
    onClick: () => { if (held.current) { held.current = false; return } unhover(); tap() },
  }
}

function ChipButton({ c, onToggle, onWho, onHover }: { c: Chip; onToggle: () => void; onWho: (el: HTMLElement) => void; onHover: (el: HTMLElement | null) => void }) {
  const ref = useRef<HTMLButtonElement>(null)
  const hold = useHold(() => ref.current && onWho(ref.current), onToggle, (on) => onHover(on ? ref.current : null))
  return (
    <button ref={ref} className={c.mine ? 'on' : ''} aria-label={`${c.emoji} ${c.who.size}: hold to see who`} {...hold}>
      <span>{c.emoji}</span> {c.who.size}
    </button>
  )
}

/** The chips and the add button. With no reactions yet, the add button shows on hover only
 *  (laptops), in the same place. Hold a chip (or right-click it): who reacted (MSG-23, boards
 *  channels/react-*); on a laptop, hovering a chip shows the same list next to it. */
export function ReactionChips({ chips, onToggle, onAdd, disabled = false }: { chips: Chip[]; onToggle: (emoji: string) => void; onAdd?: () => void; disabled?: boolean }) {
  const [who, setWho] = useState<{ emoji: string; anchor: Anchor } | null>(null)
  const [hover, setHover] = useState<{ emoji: string; el: HTMLElement } | null>(null)
  const leave = useRef<ReturnType<typeof setTimeout> | null>(null)
  const stay = () => { if (leave.current) clearTimeout(leave.current); leave.current = null }
  const go = () => { stay(); leave.current = setTimeout(() => setHover(null), 250) }
  useEffect(() => stay, [])
  if (!chips.length && !onAdd) return null
  return (
    <div className={'reactions' + (chips.length ? '' : ' rx-empty')}>
      {chips.map((c) => <ChipButton key={c.emoji} c={c} onToggle={() => { if (!disabled) onToggle(c.emoji) }}
        onWho={(el) => { stay(); setHover(null); setWho({ emoji: c.emoji, anchor: { rect: () => el.getBoundingClientRect(), el } }) }}
        onHover={(el) => { if (el) { stay(); if (!who) setHover({ emoji: c.emoji, el }) } else go() }} />)}
      {onAdd && !disabled && <button className="react-add" aria-label="Add a reaction" title="Add a reaction" onClick={onAdd}><SmilePlusIcon /></button>}
      {who && <WhoReacted chips={chips} start={who.emoji} anchor={who.anchor} onClose={() => setWho(null)} />}
      {hover && !who && <HoverWho chips={chips} start={hover.emoji} el={hover.el} onEnter={stay} onLeave={go} />}
    </div>
  )
}

/** When someone reacted: "Just now", "12 min ago", "2 h ago" today, "Yesterday", then the date. */
export function reactedWhen(at: number, now = Date.now()): string {
  const s = Math.max(0, now / 1000 - at), d = new Date(at * 1000), today = new Date(now)
  if (s < 60) return 'Just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (d.toDateString() === today.toDateString()) return `${Math.floor(s / 3600)} h ago`
  const y = new Date(today); y.setDate(today.getDate() - 1)
  if (d.toDateString() === y.toDateString()) return 'Yesterday'
  return d.toLocaleDateString([], d.getFullYear() === today.getFullYear() ? { month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' })
}

const titleOf = (chips: Chip[]) => chips.length > 1 ? 'Reactions' : chips[0] ? `${chips[0].emoji} · ${chips[0].who.size}` : 'Reactions'

/** The list itself: emoji tabs with counts when there are several (opened on the one held), then
 *  one row per person for that emoji, newest first, me as "You". */
function WhoList({ chips, start, heading = false }: { chips: Chip[]; start: string; heading?: boolean }) {
  const [on, setOn] = useState(start)
  const chip = chips.find((c) => c.emoji === on) ?? chips.find((c) => c.emoji === start) ?? chips[0]
  if (!chip) return null
  const list = [...chip.who].sort((a, b) => b[1] - a[1])
  return (
    <div className="who-reacted">
      {heading && <h3>{titleOf(chips)}</h3>}
      {chips.length > 1 && (
        <div className="who-tabs" role="tablist" aria-label="Reactions">
          {chips.map((c) => <button key={c.emoji} type="button" role="tab" aria-selected={c.emoji === chip.emoji} className={c.emoji === chip.emoji ? 'on' : ''} onClick={() => setOn(c.emoji)}><span>{c.emoji}</span> {c.who.size}</button>)}
        </div>
      )}
      <div className="who-rows" role={chips.length > 1 ? 'tabpanel' : undefined}>
        {list.map(([pk, at]) => (
          <div key={pk} className="who-row">
            <Avatar pubkey={pk} size={32} />
            <span className="t">{pk === me() ? 'You' : displayName(pk)}</span>
            <time dateTime={new Date(at * 1000).toISOString()}>{reactedWhen(at)}</time>
          </div>
        ))}
      </div>
    </div>
  )
}

/** Held (or right-clicked): a sheet on a phone, a popover by the chip on a laptop; it stays open. */
export function WhoReacted({ chips, start, anchor, onClose }: { chips: Chip[]; start: string; anchor: Anchor | null; onClose: () => void }) {
  const wide = useWide()
  if (wide && anchor) return <Popover title={titleOf(chips)} anchor={anchor} onClose={onClose}><WhoList chips={chips} start={start} heading /></Popover>
  return <Sheet title={titleOf(chips)} onClose={onClose}><WhoList chips={chips} start={start} /></Sheet>
}

/** Laptop: the same list by the chip while the mouse is on it (or on the list); no focus moves. */
function HoverWho({ chips, start, el, onEnter, onLeave }: { chips: Chip[]; start: string; el: HTMLElement; onEnter: () => void; onLeave: () => void }) {
  const box = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null)
  useLayoutEffect(() => {
    const b = box.current
    if (!b) return
    const r = el.getBoundingClientRect(), w = b.offsetWidth, h = b.offsetHeight
    const top = r.bottom + 6 + h > innerHeight - 8 ? Math.max(8, r.top - 6 - h) : r.bottom + 6
    setPos({ left: Math.max(8, Math.min(r.left, innerWidth - 8 - w)), top })
  }, [el, start])
  return createPortal(
    <div ref={box} className="popover who-hover" role="tooltip" onPointerEnter={onEnter} onPointerLeave={onLeave}
      style={pos ? { left: pos.left, top: pos.top } : { left: -9999, top: 0, visibility: 'hidden' }}>
      <WhoList chips={chips} start={start} heading />
    </div>, document.body)
}

/** Pick an emoji: the ones used most, then all of them. */
export function EmojiSheet({ onPick, onClose, isOn = () => false }: { onPick: (emoji: string) => void; onClose: () => void; isOn?: (emoji: string) => boolean }) {
  const [more, setMore] = useState(false)
  const [anchor] = useState(takeAnchor) // laptops: next to the button that opened it
  const pick = (e: string) => { onClose(); onPick(e) }
  return (
    <SheetOrPopover title="Add a reaction" onClose={onClose} anchor={anchor}>
      <div className="emoji-row">
        {topEmojis(5).map((e) => <button key={e} className={isOn(e) ? 'on' : ''} aria-label={`React with ${e}`} onClick={() => pick(e)}>{e}</button>)}
        <button aria-label="More emojis" aria-expanded={more} className={'more' + (more ? ' on' : '')} onClick={() => setMore(!more)}><SmilePlusIcon /></button>
      </div>
      {more && <div className="emoji-grid">{MORE_EMOJIS.map((e) => <button key={e} className={isOn(e) ? 'on' : ''} aria-label={`React with ${e}`} onClick={() => pick(e)}>{e}</button>)}</div>}
    </SheetOrPopover>
  )
}
