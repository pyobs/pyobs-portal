import { beforeEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";

const script = readFileSync("pyobs_portal/frontend/static/frontend/js/reservations.js", "utf8");
const template = readFileSync("pyobs_portal/frontend/templates/frontend/reservations.html", "utf8");
const START = new Date(2027, 0, 15, 20, 0);
const END = new Date(2027, 0, 15, 23, 30);
const reservation = {
  id: 7,
  start: START.toISOString(),
  end: END.toISOString(),
  blocked_start: new Date(2027, 0, 15, 19, 15).toISOString(),
  blocked_end: END.toISOString(),
  reason: "<b>Public</b> night",
  created_by: "Somebody",
  cameras_unplugged: false,
};

describe("reservations", () => {
  let request, list;
  const field = (id) => document.getElementById(id);
  const table = () => field("reservations-table");
  const load = async (withForm = true) => {
    document.body.innerHTML = template;
    if (!withForm) field("reservation-form").remove();
    request = vi.fn().mockResolvedValue(null);
    list = vi.fn().mockResolvedValue([reservation]);
    new Function("apiList", "apiRequest", "confirm", script)(list, request, () => true);
    await vi.waitFor(() => expect(table().textContent).toContain("Somebody"));
  };
  const submit = () => field("reservation-form").dispatchEvent(new Event("submit", { cancelable: true }));
  beforeEach(() => load());

  it("shows local time and UTC, and escapes text", () => {
    expect(table().textContent).toContain("2027-01-15 20:00");
    expect(table().textContent).toContain(`${START.toISOString().slice(0, 16).replace("T", " ")} UTC`);
    expect(table().querySelector("b")).toBeNull();
  });

  it("shows a reservation of a deleted user", async () => {
    list.mockResolvedValue([{ ...reservation, created_by: null }]);
    field("show-past").dispatchEvent(new Event("change"));
    await vi.waitFor(() => expect(table().textContent).not.toContain("Somebody"));
    expect(table().textContent).not.toContain("null");
  });

  it("sends local input as UTC", async () => {
    field("res-start").value = "2027-01-15T20:00";
    field("res-start").dispatchEvent(new Event("input"));
    expect(field("res-start-utc").textContent).toContain("UTC");
    field("res-end").value = "2027-01-15T23:30";
    field("res-reason").value = "Students";
    submit();
    await vi.waitFor(() => expect(field("form-status").textContent).toContain("Added"));
    expect(request).toHaveBeenCalledWith("reservations/", {
      method: "POST",
      body: {
        start: START.toISOString(), end: END.toISOString(), reason: "Students", cameras_unplugged: true,
      },
    });
  });

  it("edits a reservation", async () => {
    table().querySelector('[title="Edit"]').click();
    expect(field("res-start").value).toBe("2027-01-15T20:00");
    expect(field("res-connected").checked).toBe(true);
    submit();
    await vi.waitFor(() => expect(field("form-status").textContent).toContain("Saved"));
    expect(request).toHaveBeenCalledWith("reservations/7/", expect.objectContaining({ method: "PATCH" }));
    expect(field("btn-save").textContent).toBe("Add");
  });

  it("deletes a reservation", async () => {
    table().querySelector('[title="Delete"]').click();
    await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    expect(request).toHaveBeenCalledWith("reservations/7/", { method: "DELETE" });
  });

  it("shows errors of the API and keeps the input", async () => {
    table().querySelector('[title="Edit"]').click();
    request.mockRejectedValue(Object.assign(new Error("400"), { data: { end: ["Must be after the start."] } }));
    submit();
    await vi.waitFor(() => expect(field("form-status").textContent).toContain("end: Must be after the start."));
    expect(field("res-reason").value).toBe(reservation.reason);
  });

  it("is read-only without the form", async () => {
    await load(false);
    expect(table().querySelector("button")).toBeNull();
  });
});
