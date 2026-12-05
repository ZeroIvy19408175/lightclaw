// Detect deliberate horizontal rubbing, not clicks or a single pass.
// Positions and dimensions are in CSS pixels; time is a monotonic second count.
export class Headpat {
  constructor() { this.cooldown = 0; this.reset(); }
  reset() { this.last = null; this.direction = 0; this.travel = 0; this.strokes = 0; }
  sample(x, y, t, area, blocked = false) {
    if (blocked || !area || ![x, y, t].every(Number.isFinite) ||
        ((x - area.x) / area.rx) ** 2 + ((y - area.y) / area.ry) ** 2 > 1) {
      this.reset(); return false;
    }
    if (!this.last || t - this.last.t > 0.42 || t - this.last.start > 1.45) {
      this.reset(); this.last = { x, y, t, start: t }; return false;
    }
    const dx = (x - this.last.x) / area.rx, dy = (y - this.last.y) / area.ry;
    if (Math.abs(dx) < 0.055 && Math.abs(dy) < 0.1) return false;
    this.last = { x, y, t, start: this.last.start };
    if (Math.abs(dx) < 0.055 || Math.abs(dy) > Math.abs(dx) * 1.1) {
      this.reset(); this.last = { x, y, t, start: t }; return false;
    }
    const direction = Math.sign(dx);
    if (direction !== this.direction) {
      if (this.travel >= 0.39) this.strokes++;
      this.direction = direction; this.travel = 0;
    }
    this.travel += Math.abs(dx);
    if (this.strokes < 2 || this.travel < 0.39 || t < this.cooldown) return false;
    this.cooldown = t + 1.65; this.reset(); return true;
  }
}
