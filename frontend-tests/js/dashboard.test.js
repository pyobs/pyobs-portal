import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";

const source = readFileSync("pyobs_portal/frontend/static/frontend/js/dashboard.js", "utf8");
const api = readFileSync("pyobs_portal/frontend/static/frontend/js/api.js", "utf8");
const { escapeHtml } = new Function("BASE_URL", `${api}\nreturn {escapeHtml};`)("/");
const template = readFileSync("pyobs_portal/frontend/templates/frontend/dashboard.html", "utf8");

const obs = (id, state, start) => ({ id, state, task: "t", start, end: start.replace(":00:00Z", ":30:00Z") });

describe("dashboard night navigation", () => {
  let apiList, items;
  const title = () => document.getElementById("night-title").textContent;
  const button = (name) => document.getElementById(`night-${name}`);
  const lastParams = () => apiList.mock.calls.at(-1)[1];

  beforeEach(async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-03-10T20:00:00Z"));
    document.body.innerHTML = template;
    const observations = [
      obs(1, "completed", "2026-03-10T18:00:00Z"),
      obs(2, "failed", "2026-03-10T19:00:00Z"),
      obs(3, "pending", "2026-03-10T17:00:00Z"),
      obs(4, "canceled", "2026-03-10T22:00:00Z"),
    ];
    apiList = vi.fn(async (path, params) => (path === "observations/" && !params.state ? observations : []));
    class DataSet {
      constructor(initial) { this.map = new Map(initial.map((i) => [i.id, i])); items ??= this; }
      update(i) { this.map.set(i.id, i); }
      remove(id) { this.map.delete(id); }
      getIds() { return [...this.map.keys()]; }
    }
    items = undefined;
    const vis = { DataSet, Timeline: class { on() {} setOptions() {} } };
    new Function("apiList", "apiRequest", "vis", "setInterval", "escapeHtml", source)(
      apiList, vi.fn(async (path) => (path === "site/" ? {} : { count: 0 })), vis, () => {}, escapeHtml,
    );
    await vi.waitFor(() => expect(items).toBeDefined());
  });
  afterEach(() => vi.useRealTimers());

  it("starts at tonight", () => {
    expect(title()).toBe("Schedule — tonight (2026-03-10)");
    expect(button("today").disabled).toBe(true);
    expect(items.getIds()).toEqual(["obs-1"]);
  });

  it("steps into future nights and back", () => {
    button("next").click();
    expect(title()).toBe("Schedule — night of 2026-03-11");
    expect(lastParams()).toEqual({ end_after: "2026-03-10T12:00:00.000Z", start_before: "2026-03-13T12:00:00.000Z" });
    expect(button("today").disabled).toBe(false);
    button("next").click();
    expect(title()).toBe("Schedule — night of 2026-03-12");
    button("today").click();
    expect(title()).toBe("Schedule — tonight (2026-03-10)");
  });

  it("steps back, shows failed observations, and steps forward to tonight", async () => {
    button("prev").click();
    expect(title()).toBe("Schedule — night of 2026-03-09");
    expect(lastParams()).toEqual({ end_after: "2026-03-08T12:00:00.000Z", start_before: "2026-03-11T12:00:00.000Z" });
    await vi.waitFor(() => expect(items.getIds()).toContain("obs-2"));
    button("prev").click();
    expect(title()).toBe("Schedule — night of 2026-03-08");
    button("next").click();
    button("next").click();
    expect(title()).toBe("Schedule — tonight (2026-03-10)");
    await vi.waitFor(() => expect(items.getIds()).toEqual(["obs-1"]));
    expect(button("today").disabled).toBe(true);
  });

  it("returns to tonight directly", () => {
    button("prev").click();
    button("prev").click();
    button("today").click();
    expect(title()).toBe("Schedule — tonight (2026-03-10)");
  });

  it("keeps the selected past night when local noon passes", () => {
    button("prev").click();
    vi.setSystemTime(new Date("2026-03-11T13:00:00Z"));
    button("prev").click();
    expect(title()).toBe("Schedule — night of 2026-03-08");
  });
});

describe("dashboard rollover at sunrise", () => {
  // Sunrise at 13:00 and solar noon at 19:00 UTC, roughly McDonald
  const at = (date, hour) => new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate(), hour));

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    globalThis.SunCalc = { getTimes: (date) => ({ sunrise: at(date, 13), solarNoon: at(date, 19) }) };
  });
  afterEach(() => {
    vi.useRealTimers();
    delete globalThis.SunCalc;
  });

  async function titleAt(now) {
    vi.setSystemTime(new Date(now));
    document.body.innerHTML = template;
    const vis = { DataSet: class {}, Timeline: class { on() {} } };
    new Function("apiList", "apiRequest", "vis", "setInterval", "escapeHtml", source)(
      vi.fn(async () => []),
      vi.fn(async (path) => (path === "site/" ? { latitude: 30.7, longitude: -104 } : { count: 0 })),
      vis,
      () => {},
      escapeHtml,
    );
    const title = document.getElementById("night-title");
    await vi.waitFor(() => expect(title.textContent).toContain("("));
    return title.textContent;
  }

  it("shows the running night before sunrise", async () => {
    expect(await titleAt("2026-03-11T12:00:00Z")).toBe("Schedule — tonight (2026-03-10)");
  });

  it("shows the coming night between sunrise and noon", async () => {
    expect(await titleAt("2026-03-11T14:00:00Z")).toBe("Schedule — tonight (2026-03-11)");
  });

  it("shows the coming night after noon", async () => {
    expect(await titleAt("2026-03-11T20:00:00Z")).toBe("Schedule — tonight (2026-03-11)");
  });
});
