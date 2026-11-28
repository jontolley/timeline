// Where a cover-cropped photo is aimed. Each photo / video poster carries a
// `focus: {x, y, source, aspect}` (0–1 fractions; aspect = displayed
// width / height) computed by the backend from its faces, or its most salient
// region when there are none.
//
// We centre that point in the frame: the photo slides so the point sits in the
// middle, stopping only where the crop would run past the photo's edge — so
// the subject is as central as it can be without ever showing empty space.
// Must match photoFocus() in mobile/src/theme.ts.
//
// Items the backend hasn't reached yet (or couldn't read) fall back to
// 50% 25% — a quarter of the way down, matching the iPhone app's PHOTO_FOCUS.
export const DEFAULT_FOCUS_POSITION = '50% 25%'

const clamp01 = (v) => Math.min(1, Math.max(0, v))
const pct = (v) => `${Math.round(clamp01(v) * 1000) / 10}%`

// Fraction p for object-position along one axis: the crop shows `visible`
// (0–1) of the photo on that axis; p = 0 shows the start, 1 the end.
function centredOffset(focus, visible) {
  if (visible >= 1) return 0.5
  return clamp01((focus - visible / 2) / (1 - visible))
}

// Fractions {x, y} for a cover crop of `m` into a box of `boxAspect`
// (width / height). null when the item has no usable focus point.
export function focusFractions(m, boxAspect = 1) {
  const f = m && m.focus
  if (!f || f.source === 'none' || typeof f.x !== 'number' || typeof f.y !== 'number') return null
  const imgAspect = f.aspect || (m.width && m.height ? m.width / m.height : null)
  // Without the photo's shape we can't centre exactly; aim at the point
  // directly, which still always keeps it inside the crop.
  if (!imgAspect || !boxAspect) return { x: clamp01(f.x), y: clamp01(f.y) }
  if (imgAspect > boxAspect) {
    // Wider than the box: the sides are cropped.
    return { x: centredOffset(f.x, boxAspect / imgAspect), y: 0.5 }
  }
  // Taller than (or same shape as) the box: top / bottom are cropped.
  return { x: 0.5, y: centredOffset(f.y, imgAspect / boxAspect) }
}

export function focusPosition(m, boxAspect = 1) {
  const f = focusFractions(m, boxAspect)
  return f ? `${pct(f.x)} ${pct(f.y)}` : DEFAULT_FOCUS_POSITION
}
