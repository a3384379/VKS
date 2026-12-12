import assert from "node:assert/strict";
import fs from "node:fs/promises";
import test from "node:test";
import { transform } from "esbuild";

const source = await fs.readFile(
  new URL(
    "../../../packages/assistant-runtime/src/controlMarkers.ts",
    import.meta.url,
  ),
  "utf8",
);
const compiled = await transform(source, { loader: "ts", format: "esm" });
const { createMarkerMatcher } = await import(
  "data:text/javascript;base64," + Buffer.from(compiled.code).toString("base64")
);
const target = {
  route: "/billing",
  frame_path: ["frame"],
  selector: "#pay",
  label: "收款",
  state: "dialog",
};
const point = { ...target, x: 0.4, y: 0.7 };
const binding = { package_id: "A", target, title: "确认收费" };

test("knowledge markers require the correct package, route, frame, selector, label and state", () => {
  const match = createMarkerMatcher([binding], "A");
  for (const change of [
    { route: "/refund" },
    { frame_path: [] },
    { selector: "#cancel" },
    { label: "退款" },
    { state: "" },
  ]) {
    assert.deepEqual(match([{ ...point, ...change }]), []);
  }
  assert.deepEqual(createMarkerMatcher([binding], "B")([point]), []);
  assert.deepEqual(
    createMarkerMatcher([{ ...binding, excluded: true }], "A")([point]),
    [],
  );
});

test("knowledge markers reuse authorized data and reject duplicate or invalid observations", () => {
  const match = createMarkerMatcher([binding], "A");
  const circular = {};
  circular.self = circular;
  assert.deepEqual(
    match([
      null,
      { ...point, x: -0.1 },
      { ...point, y: 2 },
      { ...point, x: NaN },
      { ...point, state: circular },
      { ...point, binding: { title: "spoof" } },
      point,
    ]),
    [{ x: point.x, y: point.y, binding }],
  );
  assert.deepEqual(match([{ ...point, y: 0.3 }]), [
    { x: point.x, y: 0.3, binding },
  ]);
});
