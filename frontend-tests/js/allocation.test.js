import { beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
const api = readFileSync("pyobs_portal/frontend/static/frontend/js/api.js", "utf8");
const { formatAllocation, exhaustedBadge } = new Function("BASE_URL", `${api}\nreturn {formatAllocation, exhaustedBadge};`)("/");
const admin = readFileSync("pyobs_portal/frontend/static/frontend/js/admin_projects.js", "utf8");

describe("formatAllocation", () => {
  it("shows used and allocated hours", () => {
    expect(formatAllocation({ allocation_hours: 40, used_hours: 12.34 })).toBe("12.3 / 40 h");
  });
  it("shows only used hours when unlimited", () => {
    expect(formatAllocation({ allocation_hours: null, used_hours: 2 })).toBe("2.0 h");
  });
  it("is empty without usage fields", () => {
    expect(formatAllocation({ code: "P" })).toBe("");
    expect(formatAllocation(null)).toBe("");
  });
  it("badge only for exhausted projects", () => {
    expect(exhaustedBadge({ exhausted: true })).toContain("exhausted");
    expect(exhaustedBadge({ exhausted: false })).toBe("");
  });
});

describe("admin projects allocation", () => {
  let request;
  beforeEach(async () => {
    document.body.innerHTML = readFileSync("pyobs_portal/frontend/templates/frontend/admin_projects.html", "utf8");
    request = vi.fn().mockResolvedValue({ code: "P", allocation_hours: 5, used_hours: 6, exhausted: true });
    new Function("apiList", "apiRequest", "formatAllocation", "exhaustedBadge", admin)(
      vi.fn().mockResolvedValue([{ code: "P", name: "Project", priority: 1, users: [], allocation_hours: 10, used_hours: 6, exhausted: false }]),
      request, formatAllocation, exhaustedBadge,
    );
    await vi.waitFor(() => expect(document.querySelector("#projects-table button")).not.toBeNull());
  });
  const allocationInput = () => document.querySelectorAll('#projects-table input[type="number"]')[1];

  it("shows allocation and usage", () => {
    expect(allocationInput().value).toBe("10");
    expect(document.getElementById("projects-table").textContent).toContain("6.0 / 10 h");
  });
  it("sends null for an empty allocation and refreshes usage", async () => {
    allocationInput().value = "";
    document.querySelector("#projects-table button").click();
    expect(request).toHaveBeenCalledWith("projects/P/", expect.objectContaining({ body: expect.objectContaining({ allocation_hours: null }) }));
    await vi.waitFor(() => expect(document.getElementById("projects-table").textContent).toContain("exhausted"));
  });
  it("rejects a negative allocation", () => {
    allocationInput().value = "-1";
    document.querySelector("#projects-table button").click();
    expect(request).not.toHaveBeenCalled();
  });
  it("creates a project with an allocation", () => {
    document.getElementById("new-code").value = "N";
    document.getElementById("new-name").value = "New";
    document.getElementById("new-allocation").value = "4.5";
    document.getElementById("btn-add-project").click();
    expect(request).toHaveBeenCalledWith("projects/", expect.objectContaining({ body: expect.objectContaining({ allocation_hours: 4.5 }) }));
  });
});
