import { beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";

const FRONTEND = "pyobs_portal/frontend";
const js = (name) => readFileSync(`${FRONTEND}/static/frontend/js/${name}`, "utf8");
const template = (name) => readFileSync(`${FRONTEND}/templates/frontend/${name}`, "utf8");
const { escapeHtml, formatAllocation, exhaustedBadge } = new Function(
  "BASE_URL", `${js("api.js")}\nreturn {escapeHtml, formatAllocation, exhaustedBadge};`
)("/");

const MARKUP = `<u class="x">a</u>`;
const task = { id: "T", project: "P", name: "Task", duration: 1, priority: 1, active: true };
const project = { code: "P", name: "Project", priority: 1 };
const observation = {
  id: 7, task: "T", state: "completed", start: "2026-03-10T18:00:00Z", end: "2026-03-10T18:30:00Z", target: null,
};

/** apiList() stub: rows per path, or an error for every call. */
const lists = (rows) => vi.fn(async (path) => {
  if (rows instanceof Error) throw rows;
  return rows[path] ?? [];
});

/** The value shows up as text in the element, and has not become an element itself. */
async function expectText(el, text = MARKUP) {
  await vi.waitFor(() => expect(el.textContent).toContain(text));
  expect(document.querySelector("u")).toBeNull();
}

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
});

describe("escapeHtml", () => {
  it("escapes text and attribute delimiters", () => {
    expect(escapeHtml(`<a b="c" d='e'>&`)).toBe("&lt;a b=&quot;c&quot; d=&#39;e&#39;&gt;&amp;");
  });
  it("keeps numbers, and is empty for missing values", () => {
    expect(escapeHtml(0)).toBe("0");
    expect(escapeHtml(null)).toBe("");
    expect(escapeHtml(undefined)).toBe("");
  });
});

describe("observation table", () => {
  async function load(request) {
    document.body.innerHTML = '<div class="card"><table><tbody></tbody></table></div>';
    const { loadObservationTable } = new Function(
      "escapeHtml", "apiRequest", `${js("taskeditor.js")}\nreturn {loadObservationTable};`
    )(escapeHtml, request);
    const table = document.querySelector("table");
    await loadObservationTable("T", table, ["completed"], true, 1, {}, true);
    return table;
  }
  it.each([
    ["target name", { target: { name: MARKUP } }],
    ["state", { state: MARKUP }],
  ])("shows the %s as text", async (_, values) => {
    await expectText(await load(async () => ({ results: [{ ...observation, ...values }] })));
  });
  it("keeps the archive URL inside its attribute", async () => {
    const url = `https://archive/?a=1&b="${MARKUP}`;
    const table = await load(async () => ({ results: [{ ...observation, archive_url: url }] }));
    expect(table.querySelector("a").getAttribute("href")).toBe(url);
    expect(document.querySelector("u")).toBeNull();
  });
  it("shows errors as text", async () => {
    await expectText(await load(async () => { throw new Error(MARKUP); }));
  });
});

describe("task list", () => {
  function load(rows) {
    document.body.innerHTML = template("tasks_list.html");
    new Function("escapeHtml", "exhaustedBadge", "apiList", "BASE_URL", js("tasks.js"))(
      escapeHtml, exhaustedBadge, lists(rows), "/"
    );
    return document.getElementById("task-groups");
  }
  it.each(["id", "name"])("shows the task %s as text", async (field) => {
    await expectText(load({ "tasks/": [{ ...task, [field]: MARKUP }], "projects/": [project] }));
  });
  it("shows errors as text", async () => {
    await expectText(load(new Error(MARKUP)));
  });
});

describe("sidebar", () => {
  const source = template("base.html").match(/async function loadSidebarTasks\(\) \{[\s\S]*?\n\}/)[0];
  async function load(rows) {
    document.body.innerHTML = '<div id="sidebar-task-list"></div>';
    await new Function("escapeHtml", "apiList", "BASE_URL", `${source}\nreturn loadSidebarTasks();`)(
      escapeHtml, lists(rows), "/"
    );
    return document.getElementById("sidebar-task-list");
  }
  it("shows the project name as text", async () => {
    await expectText(await load({ "tasks/": [task], "projects/": [{ ...project, name: MARKUP }] }));
  });
  it("shows the code of an unknown project as text", async () => {
    await expectText(await load({ "tasks/": [{ ...task, project: MARKUP }] }));
  });
  it("shows errors as text", async () => {
    await expectText(await load(new Error(MARKUP)));
  });
});

describe("dashboard", () => {
  let data;
  function load(rows) {
    data = [];
    document.body.innerHTML = template("dashboard.html");
    const vis = {
      DataSet: class { constructor(initial) { data.push(initial); } },
      Timeline: class { on() {} },
    };
    new Function("escapeHtml", "formatAllocation", "exhaustedBadge", "apiList", "apiRequest", "vis", "setInterval", js("dashboard.js"))(
      escapeHtml, formatAllocation, exhaustedBadge, lists(rows),
      async (path) => (path === "site/" ? {} : { count: 0 }), vis, () => {}
    );
    return document.getElementById("projects-table");
  }
  it.each(["code", "name"])("shows the project %s as text", async (field) => {
    await expectText(load({ "projects/": [{ ...project, [field]: MARKUP }] }));
  });
  it("shows errors as text", async () => {
    await expectText(load(new Error(MARKUP)));
  });
  it("escapes names in the timeline", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(new Date("2026-03-10T20:00:00Z"));
      load({
        "tasks/": [{ ...task, name: MARKUP }],
        "projects/": [{ ...project, name: MARKUP }],
        "observations/": [observation],
      });
      await vi.waitFor(() => expect(data).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
    const [[item], [group]] = data;
    expect(item.content).toBe(escapeHtml(MARKUP));
    expect(item.title).toContain(`<b>${escapeHtml(MARKUP)}</b>`);
    expect(group.content.title).toBe(MARKUP);
    expect(group.content.textContent).toBe(MARKUP);
    expect(group.content.children).toHaveLength(0);
  });
});

describe("admin pages", () => {
  it.each(["projects", "users"])("shows errors of the %s table as text", async (page) => {
    document.body.innerHTML = template(`admin_${page}.html`);
    new Function("escapeHtml", "formatAllocation", "exhaustedBadge", "apiList", "apiRequest", js(`admin_${page}.js`))(
      escapeHtml, formatAllocation, exhaustedBadge, lists(new Error(MARKUP)), vi.fn()
    );
    await expectText(document.getElementById(`${page}-table`));
  });
});
