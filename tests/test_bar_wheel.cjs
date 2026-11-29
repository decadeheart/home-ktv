"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { chooseWheelIndex, wheelTargetRotation, createWheelSpin } = require("../ktv_sync/static/bar.js");

const drinks = Array.from({ length: 18 }, (_, index) => ({ id: "drink-" + index, name: "酒 " + index }));
function fixture(options = {}) {
  const animations = [], results = [], errors = [];
  let starts = 0;
  const wheel = createWheelSpin({
    random: options.random || (() => 0),
    reducedMotion: () => Boolean(options.reduce),
    animate(from, to, duration) {
      let resolve, reject;
      const animation = { from, to, duration, cancelled: 0,
        finished: new Promise((yes, no) => { resolve = yes; reject = no; }),
        cancel() { this.cancelled++; },
        finish() { resolve(); }, fail() { reject(new Error("animation interrupted")); },
      };
      animations.push(animation); return animation;
    },
    onStart() { starts++; },
    onResult(drink) { results.push(drink); },
    onError(error) { errors.push(error); },
  });
  return { wheel, animations, results, errors, get starts() { return starts; } };
}

test("every equally sized random interval selects the corresponding cocktail, including both ends", () => {
  for (let index = 0; index < drinks.length; index++) {
    assert.equal(chooseWheelIndex(drinks.length, () => (index + .5) / drinks.length), index);
  }
  assert.equal(chooseWheelIndex(18, () => 0), 0);
  assert.equal(chooseWheelIndex(18, () => 1 - Number.EPSILON), 17);
  assert.equal(chooseWheelIndex(1, () => .9), 0);
  for (const count of [0, -1, 1.5, NaN]) assert.throws(() => chooseWheelIndex(count));
  for (const sample of [-.1, 1, NaN, Infinity]) assert.throws(() => chooseWheelIndex(18, () => sample));
});

test("the selected slice ends at the fixed twelve-o'clock pointer across repeated forward spins", () => {
  for (const count of [1, 3, 14, 18, 25]) {
    let angle = 0;
    for (const index of Array.from({ length: count * 2 }, (_, n) => n % count)) {
      const next = wheelTargetRotation(index, count, angle);
      assert(next - angle >= 1800, "spin includes at least five clockwise rotations");
      const sectorBearing = (index * 360 / count + next) * Math.PI / 180;
      assert(Math.abs(Math.sin(sectorBearing)) < 1e-9, "selected sector lies on the pointer's vertical axis");
      assert(Math.cos(sectorBearing) > .999999999, "selected sector is at the top, not at the bottom");
      angle = next;
    }
  }
});

test("rapid repeat clicks create one animation and one result", async () => {
  const f = fixture({ random: () => .9 });
  const first = f.wheel.spin(drinks);
  assert.equal(await f.wheel.spin(drinks), null);
  assert.equal(f.animations.length, 1); assert.equal(f.starts, 1); assert.equal(f.wheel.busy, true);
  f.animations[0].finish();
  assert.equal(await first, drinks[16]);
  assert.deepEqual(f.results, [drinks[16]]); assert.equal(f.wheel.result, drinks[16]);
  assert.equal(f.wheel.busy, false);
});

test("closing and reopening invalidates an old completion even if it was already queued", async () => {
  let sample = 0;
  const f = fixture({ random: () => sample });
  const old = f.wheel.spin(drinks);
  f.animations[0].finish();
  f.wheel.cancel(); sample = .999;
  const next = f.wheel.spin(drinks);
  assert.equal(await old, null); assert.equal(f.results.length, 0);
  assert.equal(f.wheel.busy, true); assert.equal(f.wheel.result, null);
  f.animations[1].finish();
  assert.equal(await next, drinks[17]); assert.deepEqual(f.results, [drinks[17]]);
  assert.equal(f.animations[0].cancelled, 1);
});

test("reduced motion skips rotating time while returning the same valid selection", async () => {
  const f = fixture({ reduce: true, random: () => .5 });
  const done = f.wheel.spin(drinks);
  assert.equal(f.animations[0].duration, 0);
  f.animations[0].finish(); assert.equal(await done, drinks[9]);
  const regular = fixture(); const other = regular.wheel.spin(drinks);
  assert.equal(regular.animations[0].duration, 4200);
  regular.animations[0].finish(); await other;
});

test("animation failures release the busy state and allow another spin without a stale result", async () => {
  const f = fixture();
  const failed = f.wheel.spin(drinks); f.animations[0].fail();
  assert.equal(await failed, null); assert.equal(f.wheel.busy, false); assert.equal(f.wheel.result, null);
  assert.equal(f.results.length, 0); assert.equal(f.errors.length, 1);
  const retry = f.wheel.spin(drinks); f.animations[1].finish();
  assert.equal(await retry, drinks[0]);
});

test("an empty menu never spins and cancellation clears an earlier result", async () => {
  const f = fixture();
  assert.equal(await f.wheel.spin([]), null); assert.equal(f.animations.length, 0);
  const done = f.wheel.spin(drinks); f.animations[0].finish(); await done;
  f.wheel.cancel(); assert.equal(f.wheel.result, null); assert.equal(f.wheel.busy, false);
});
