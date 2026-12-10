/**
 * edge_router.js - NodeMap edge geometry: side anchors, auto side choice, bezier / straight / orthogonal
 * paths (with optional manual bend waypoints), arrow heads and label placement. DOM-free; coordinates
 * are canvas units (the wire layer sits inside the zoomed canvas layer, so the same geometry serves
 * the live view and the SVG/PNG export).
 */

const NORMALS = { top: [0, -1], right: [1, 0], bottom: [0, 1], left: [-1, 0] };

/** Point on side `side` of `rect`; `at` (0..1) slides along the side (0.5 = its middle). */
export function anchorPoint(rect, side, at = 0.5) {
  switch (side) {
    case "top": return { x: rect.x + rect.w * at, y: rect.y };
    case "bottom": return { x: rect.x + rect.w * at, y: rect.y + rect.h };
    case "left": return { x: rect.x, y: rect.y + rect.h * at };
    default: return { x: rect.x + rect.w, y: rect.y + rect.h * at };
  }
}

/** The facing sides of two rectangles (auto routing): horizontal when they are more apart in x than in y. */
export function autoSides(a, b) {
  const ax = a.x + a.w / 2, ay = a.y + a.h / 2;
  const bx = b.x + b.w / 2, by = b.y + b.h / 2;
  const dx = bx - ax, dy = by - ay;
  // Gaps between the boxes decide, not centers alone: side-by-side boxes connect left/right
  const gapX = Math.max(b.x - (a.x + a.w), a.x - (b.x + b.w));
  const gapY = Math.max(b.y - (a.y + a.h), a.y - (b.y + b.h));
  if (gapX >= gapY) return dx >= 0 ? ["right", "left"] : ["left", "right"];
  return dy >= 0 ? ["bottom", "top"] : ["top", "bottom"];
}

/**
 * Resolve the end points of an edge. `from` / `to` are `{rect, side, point?}`: `side` "auto" takes the
 * facing side; a `point` (struct field port) pins the anchor and keeps its side.
 */
export function resolveEnds(from, to) {
  const [sa, sb] = autoSides(from.rect, to.rect);
  const fromSide = from.side && from.side !== "auto" ? from.side : (from.point ? (sa === "left" ? "left" : "right") : sa);
  const toSide = to.side && to.side !== "auto" ? to.side : (to.point ? (sb === "right" ? "right" : "left") : sb);
  return {
    p1: from.point || anchorPoint(from.rect, fromSide),
    p2: to.point || anchorPoint(to.rect, toSide),
    fromSide,
    toSide,
  };
}

function cubicAt(p0, c1, c2, p3, t) {
  const u = 1 - t;
  return {
    x: u * u * u * p0.x + 3 * u * u * t * c1.x + 3 * u * t * t * c2.x + t * t * t * p3.x,
    y: u * u * u * p0.y + 3 * u * u * t * c1.y + 3 * u * t * t * c2.y + t * t * t * p3.y,
  };
}

const r1 = (v) => Math.round(v * 10) / 10;

function cleanWaypoints(waypoints) {
  if (!Array.isArray(waypoints)) return [];
  const out = [];
  for (const w of waypoints) {
    if (w && typeof w.x === "number" && typeof w.y === "number" && Number.isFinite(w.x) && Number.isFinite(w.y)) {
      out.push({ x: w.x, y: w.y });
    }
  }
  return out;
}

/** Midpoint along a polyline `pts` by segment count (places label on the center segment or middle vertex). */
function polylineMid(pts) {
  if (pts.length <= 1) return pts[0] || { x: 0, y: 0 };
  if (pts.length % 2 === 1 && pts.length >= 3) {
    return { x: pts[(pts.length - 1) / 2].x, y: pts[(pts.length - 1) / 2].y };
  }
  const m = Math.floor((pts.length - 1) / 2);
  return { x: (pts[m].x + pts[m + 1].x) / 2, y: (pts[m].y + pts[m + 1].y) / 2 };
}

/**
 * Find which segment `[i, i+1]` of `[p1, ...waypoints, p2]` is closest to `target`, returning the
 * insertion index `i` inside `waypoints` so double-clicking an edge inserts a bend at the right place.
 */
export function nearestWaypointSegment(pts, target) {
  if (!Array.isArray(pts) || pts.length < 2 || !target) return 0;
  let bestIdx = 0;
  let bestDist = Infinity;
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    const dx = b.x - a.x, dy = b.y - a.y;
    const lenSq = dx * dx + dy * dy;
    const t = lenSq > 0 ? Math.max(0, Math.min(1, ((target.x - a.x) * dx + (target.y - a.y) * dy) / lenSq)) : 0;
    const px = a.x + dx * t, py = a.y + dy * t;
    const d = Math.hypot(target.x - px, target.y - py);
    if (d < bestDist) {
      bestDist = d;
      bestIdx = i;
    }
  }
  return bestIdx;
}

/**
 * Path of an edge between p1 (leaving `fromSide`) and p2 (entering `toSide`) in `curve` style,
 * optionally routed through manual bend `waypoints: [{x, y}]`.
 * Returns {d, mid, startAngle, endAngle, controls?}: `mid` is where the label goes, the angles (radians)
 * are the direction of travel at each end (for arrow heads).
 */
export function edgePath(p1, p2, fromSide = "right", toSide = "left", curve = "bezier", waypoints = []) {
  const n1 = NORMALS[fromSide] || NORMALS.right;
  const n2 = NORMALS[toSide] || NORMALS.left;
  const wps = cleanWaypoints(waypoints);

  if (wps.length) {
    const pts = [p1, ...wps, p2];
    if (curve === "straight") {
      const d = pts.map((p, i) => `${i ? "L" : "M"} ${r1(p.x)} ${r1(p.y)}`).join(" ");
      const mid = polylineMid(pts);
      return {
        d,
        mid,
        points: pts,
        startAngle: Math.atan2(pts[1].y - pts[0].y, pts[1].x - pts[0].x),
        endAngle: Math.atan2(pts[pts.length - 1].y - pts[pts.length - 2].y, pts[pts.length - 1].x - pts[pts.length - 2].x),
      };
    }
    if (curve === "orthogonal") {
      const ortho = [p1];
      let horiz = n1[0] !== 0;
      for (let i = 0; i < pts.length - 1; i++) {
        const a = pts[i], b = pts[i + 1];
        if (horiz) {
          if (a.x !== b.x && a.y !== b.y) ortho.push({ x: b.x, y: a.y });
        } else {
          if (a.x !== b.x && a.y !== b.y) ortho.push({ x: a.x, y: b.y });
        }
        ortho.push(b);
        horiz = !horiz;
      }
      const clean = ortho.filter((p, i) => i === 0 || p.x !== ortho[i - 1].x || p.y !== ortho[i - 1].y);
      const d = clean.map((p, i) => `${i ? "L" : "M"} ${r1(p.x)} ${r1(p.y)}`).join(" ");
      const m = Math.floor((clean.length - 1) / 2);
      const mid = clean.length >= 2
        ? { x: (clean[m].x + clean[m + 1].x) / 2, y: (clean[m].y + clean[m + 1].y) / 2 }
        : { x: p1.x, y: p1.y };
      const first = clean[1] || p2;
      const last = clean[clean.length - 2] || p1;
      return {
        d,
        mid,
        points: clean,
        startAngle: Math.atan2(first.y - p1.y, first.x - p1.x),
        endAngle: Math.atan2(p2.y - last.y, p2.x - last.x),
      };
    }
    // Smooth cubic spline through waypoints
    const segs = [];
    const controls = [];
    const tangents = pts.map((p, i) => {
      if (i === 0) {
        const d0 = Math.hypot(pts[1].x - p1.x, pts[1].y - p1.y);
        const k = Math.max(24, Math.min(180, d0 * 0.45));
        return { x: n1[0] * k, y: n1[1] * k };
      }
      if (i === pts.length - 1) {
        const d1 = Math.hypot(p2.x - pts[i - 1].x, p2.y - pts[i - 1].y);
        const k = Math.max(24, Math.min(180, d1 * 0.45));
        return { x: -n2[0] * k, y: -n2[1] * k };
      }
      return {
        x: (pts[i + 1].x - pts[i - 1].x) * 0.25,
        y: (pts[i + 1].y - pts[i - 1].y) * 0.25,
      };
    });
    let d = `M ${r1(p1.x)} ${r1(p1.y)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const a = pts[i], b = pts[i + 1];
      const c1 = { x: a.x + tangents[i].x, y: a.y + tangents[i].y };
      const c2 = { x: b.x - tangents[i + 1].x, y: b.y - tangents[i + 1].y };
      controls.push(c1, c2);
      segs.push([a, c1, c2, b]);
      d += ` C ${r1(c1.x)} ${r1(c1.y)}, ${r1(c2.x)} ${r1(c2.y)}, ${r1(b.x)} ${r1(b.y)}`;
    }
    const midSeg = segs[Math.floor(segs.length / 2)];
    const mid = segs.length % 2 === 0
      ? { x: wps[Math.floor(wps.length / 2) - 1]?.x ?? midSeg[0].x, y: wps[Math.floor(wps.length / 2) - 1]?.y ?? midSeg[0].y }
      : cubicAt(midSeg[0], midSeg[1], midSeg[2], midSeg[3], 0.5);
    const firstC = segs[0][1];
    const lastC = segs[segs.length - 1][2];
    return {
      d,
      mid,
      startAngle: Math.atan2(firstC.y - p1.y, firstC.x - p1.x),
      endAngle: Math.atan2(p2.y - lastC.y, p2.x - lastC.x),
      controls,
      segments: segs,
    };
  }

  if (curve === "straight") {
    const ang = Math.atan2(p2.y - p1.y, p2.x - p1.x);
    return { d: `M ${r1(p1.x)} ${r1(p1.y)} L ${r1(p2.x)} ${r1(p2.y)}`, mid: { x: (p1.x + p2.x) / 2, y: (p1.y + p2.y) / 2 }, points: [p1, p2], startAngle: ang, endAngle: ang };
  }
  if (curve === "orthogonal") {
    const stub = 24;
    const a = { x: p1.x + n1[0] * stub, y: p1.y + n1[1] * stub };
    const b = { x: p2.x + n2[0] * stub, y: p2.y + n2[1] * stub };
    const pts = [p1, a];
    const horizFirst = n1[0] !== 0;
    if (horizFirst) {
      const mx = (n2[0] !== 0) ? (a.x + b.x) / 2 : b.x;
      pts.push({ x: mx, y: a.y }, { x: mx, y: b.y });
    } else {
      const my = (n2[1] !== 0) ? (a.y + b.y) / 2 : b.y;
      pts.push({ x: a.x, y: my }, { x: b.x, y: my });
    }
    pts.push(b, p2);
    const clean = pts.filter((p, i) => i === 0 || p.x !== pts[i - 1].x || p.y !== pts[i - 1].y);
    const d = clean.map((p, i) => `${i ? "L" : "M"} ${r1(p.x)} ${r1(p.y)}`).join(" ");
    // Label on the middle segment
    const m = Math.floor((clean.length - 1) / 2);
    const mid = { x: (clean[m].x + clean[m + 1].x) / 2, y: (clean[m].y + clean[m + 1].y) / 2 };
    const last = clean[clean.length - 2] || p1;
    return { d, mid, points: clean, startAngle: Math.atan2(n1[1], n1[0]), endAngle: Math.atan2(p2.y - last.y, p2.x - last.x) };
  }
  const dist = Math.hypot(p2.x - p1.x, p2.y - p1.y);
  const k = Math.max(40, Math.min(240, dist * 0.45));
  const c1 = { x: p1.x + n1[0] * k, y: p1.y + n1[1] * k };
  const c2 = { x: p2.x + n2[0] * k, y: p2.y + n2[1] * k };
  return {
    d: `M ${r1(p1.x)} ${r1(p1.y)} C ${r1(c1.x)} ${r1(c1.y)}, ${r1(c2.x)} ${r1(c2.y)}, ${r1(p2.x)} ${r1(p2.y)}`,
    mid: cubicAt(p1, c1, c2, p2, 0.5),
    startAngle: Math.atan2(c1.y - p1.y, c1.x - p1.x),
    endAngle: Math.atan2(p2.y - c2.y, p2.x - c2.x),
    controls: [c1, c2],
    segments: [[p1, c1, c2, p2]],
  };
}

/** Polygon points of an arrow head with its tip at `tip`, pointing along `angle`. */
export function arrowHead(tip, angle, size = 9) {
  const spread = 0.45;
  const a = { x: tip.x - size * Math.cos(angle - spread), y: tip.y - size * Math.sin(angle - spread) };
  const b = { x: tip.x - size * Math.cos(angle + spread), y: tip.y - size * Math.sin(angle + spread) };
  return `${r1(tip.x)},${r1(tip.y)} ${r1(a.x)},${r1(a.y)} ${r1(b.x)},${r1(b.y)}`;
}

/** Arrow heads of an edge: which ends get one for `arrow` none|forward|backward|both. */
export function arrowHeads(geom, p1, p2, arrow) {
  const out = [];
  if (arrow === "forward" || arrow === "both") out.push(arrowHead(p2, geom.endAngle));
  if (arrow === "backward" || arrow === "both") out.push(arrowHead(p1, geom.startAngle + Math.PI));
  return out;
}

/** SVG `stroke-dasharray` of a line style. */
export function dashArray(style) {
  if (style === "dashed") return "8 5";
  if (style === "dotted") return "2 4";
  return "";
}

/** Full geometry of one edge between two node rectangles. */
export function computeEdgeGeometry(from, to, { curve = "bezier", arrow = "forward", waypoints = [] } = {}) {
  const ends = resolveEnds(from, to);
  const wps = cleanWaypoints(waypoints);
  const geom = edgePath(ends.p1, ends.p2, ends.fromSide, ends.toSide, curve, wps);
  return { ...ends, ...geom, waypoints: wps, heads: arrowHeads(geom, ends.p1, ends.p2, arrow) };
}

/** Whether line segment `[a, b]` intersects axis-aligned rectangle `rect` (`{x, y, w, h}`). */
export function segmentIntersectsRect(a, b, rect) {
  if (!a || !b || !rect) return false;
  const rx0 = rect.x;
  const ry0 = rect.y;
  const rx1 = rect.x + Math.max(0, rect.w);
  const ry1 = rect.y + Math.max(0, rect.h);
  if (Math.max(a.x, b.x) < rx0 || Math.min(a.x, b.x) > rx1 || Math.max(a.y, b.y) < ry0 || Math.min(a.y, b.y) > ry1) {
    return false;
  }
  let t0 = 0;
  let t1 = 1;
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const checks = [[-dx, a.x - rx0], [dx, rx1 - a.x], [-dy, a.y - ry0], [dy, ry1 - a.y]];
  for (const [p, q] of checks) {
    if (p === 0) {
      if (q < 0) return false;
    } else {
      const t = q / p;
      if (p < 0) {
        if (t > t1) return false;
        if (t > t0) t0 = t;
      } else {
        if (t < t0) return false;
        if (t < t1) t1 = t;
      }
    }
  }
  return t0 <= t1;
}

/** Whether a computed edge geometry (`computeEdgeGeometry` / `edgePath`) intersects `rect`. */
export function edgeGeometryIntersectsRect(geom, rect, bezierSteps = 24) {
  if (!geom || !rect) return false;
  if (Array.isArray(geom.segments) && geom.segments.length) {
    const rx0 = rect.x;
    const ry0 = rect.y;
    const rx1 = rect.x + Math.max(0, rect.w);
    const ry1 = rect.y + Math.max(0, rect.h);
    const steps = Math.max(4, bezierSteps | 0);
    for (const [p0, c1, c2, p3] of geom.segments) {
      const minX = Math.min(p0.x, c1.x, c2.x, p3.x);
      const maxX = Math.max(p0.x, c1.x, c2.x, p3.x);
      const minY = Math.min(p0.y, c1.y, c2.y, p3.y);
      const maxY = Math.max(p0.y, c1.y, c2.y, p3.y);
      if (maxX < rx0 || minX > rx1 || maxY < ry0 || minY > ry1) continue;
      let prev = p0;
      for (let i = 1; i <= steps; i++) {
        const cur = i === steps ? p3 : cubicAt(p0, c1, c2, p3, i / steps);
        if (segmentIntersectsRect(prev, cur, rect)) return true;
        prev = cur;
      }
    }
    return false;
  }
  if (Array.isArray(geom.points) && geom.points.length >= 2) {
    for (let i = 0; i < geom.points.length - 1; i++) {
      if (segmentIntersectsRect(geom.points[i], geom.points[i + 1], rect)) return true;
    }
    return false;
  }
  if (geom.p1 && geom.p2) return segmentIntersectsRect(geom.p1, geom.p2, rect);
  return false;
}
