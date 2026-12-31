// The form only exists for users who may manage reservations.
const reservationForm = document.getElementById("reservation-form");
let editedReservation = null;

function pad(value) {
  return String(value).padStart(2, "0");
}

/** Date as "YYYY-MM-DDTHH:MM" in local time, as <input type="datetime-local"> wants it. */
function toLocalInput(date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatLocal(iso) {
  return toLocalInput(new Date(iso)).replace("T", " ");
}

function formatUtc(iso) {
  return `${new Date(iso).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

/** Readable text for an error of the API, which has a list of messages per field. */
function errorText(error) {
  if (!error.data || typeof error.data !== "object") return error.message;
  return Object.entries(error.data)
    .map(([field, messages]) => {
      const text = [].concat(messages).join(" ");
      return ["non_field_errors", "detail"].includes(field) ? text : `${field}: ${text}`;
    })
    .join(" ");
}

function textCell(text, className = "") {
  const td = document.createElement("td");
  td.className = className;
  td.textContent = text;
  return td;
}

function timeCell(iso, className = "") {
  const td = textCell(formatLocal(iso), `text-nowrap ${className}`);
  const utc = document.createElement("div");
  utc.className = "text-secondary";
  utc.style.fontSize = "0.75rem";
  utc.textContent = formatUtc(iso);
  td.appendChild(utc);
  return td;
}

function iconButton(icon, title, style, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `btn btn-sm btn-outline-${style} ms-1`;
  button.title = title;
  button.innerHTML = `<i class="bi ${icon}"></i>`;
  button.addEventListener("click", onClick);
  return button;
}

function showTableError(error) {
  const tr = document.createElement("tr");
  const td = textCell(errorText(error), "ps-3 text-danger");
  td.colSpan = 7;
  tr.appendChild(td);
  document.getElementById("reservations-table").replaceChildren(tr);
}

async function deleteReservation(reservation) {
  if (!confirm(`Delete the reservation "${reservation.reason}" on ${formatLocal(reservation.start)}?`)) return;
  try {
    await apiRequest(`reservations/${reservation.id}/`, { method: "DELETE" });
    if (editedReservation === reservation.id) resetForm();
    await loadReservations();
  } catch (e) {
    showTableError(e);
  }
}

async function loadReservations() {
  const tbody = document.getElementById("reservations-table");
  try {
    const params = document.getElementById("show-past").checked ? { all: "true" } : {};
    const reservations = await apiList("reservations/", params);
    const rows = reservations.map((reservation) => {
      const tr = document.createElement("tr");
      tr.appendChild(timeCell(reservation.start, "ps-3"));
      tr.appendChild(timeCell(reservation.end));
      tr.appendChild(textCell(formatLocal(reservation.blocked_start), "text-nowrap"));
      tr.appendChild(textCell(reservation.reason));
      tr.appendChild(textCell(reservation.contact));
      tr.appendChild(textCell(reservation.cameras_unplugged ? "unplugged" : "stay connected"));
      const actions = textCell("", "text-nowrap text-end pe-3");
      if (reservationForm) {
        actions.appendChild(iconButton("bi-pencil", "Edit", "secondary", () => editReservation(reservation)));
        actions.appendChild(iconButton("bi-trash", "Delete", "danger", () => deleteReservation(reservation)));
      }
      tr.appendChild(actions);
      return tr;
    });
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = textCell("No reservations.", "ps-3 text-muted");
      td.colSpan = 7;
      tr.appendChild(td);
      rows.push(tr);
    }
    tbody.replaceChildren(...rows);
  } catch (e) {
    showTableError(e);
  }
}

function showUtc(name) {
  const value = document.getElementById(`res-${name}`).value;
  document.getElementById(`res-${name}-utc`).textContent = value ? formatUtc(value) : "";
}

function setStatus(text, style) {
  const status = document.getElementById("form-status");
  status.textContent = text;
  status.className = `small ms-2 text-${style}`;
}

function setFormMode(id) {
  editedReservation = id;
  document.getElementById("form-title").textContent = id === null ? "New reservation" : "Edit reservation";
  document.getElementById("btn-save").textContent = id === null ? "Add" : "Save";
  document.getElementById("btn-cancel").classList.toggle("d-none", id === null);
  showUtc("start");
  showUtc("end");
  setStatus("", "secondary");
}

function resetForm() {
  reservationForm.reset();
  setFormMode(null);
}

function editReservation(reservation) {
  document.getElementById("res-start").value = toLocalInput(new Date(reservation.start));
  document.getElementById("res-end").value = toLocalInput(new Date(reservation.end));
  document.getElementById("res-reason").value = reservation.reason;
  document.getElementById("res-contact").value = reservation.contact;
  document.getElementById("res-unplugged").checked = reservation.cameras_unplugged;
  document.getElementById("res-connected").checked = !reservation.cameras_unplugged;
  setFormMode(reservation.id);
  document.getElementById("res-start").focus();
}

async function saveReservation(event) {
  event.preventDefault();
  const body = {
    // a datetime-local value has no time zone, so Date takes it as local time
    start: new Date(document.getElementById("res-start").value).toISOString(),
    end: new Date(document.getElementById("res-end").value).toISOString(),
    reason: document.getElementById("res-reason").value,
    contact: document.getElementById("res-contact").value,
    cameras_unplugged: document.getElementById("res-unplugged").checked,
  };
  const isNew = editedReservation === null;
  const button = document.getElementById("btn-save");
  button.disabled = true;
  setStatus("Saving…", "secondary");
  try {
    await apiRequest(isNew ? "reservations/" : `reservations/${editedReservation}/`, {
      method: isNew ? "POST" : "PATCH",
      body,
    });
    resetForm();
    setStatus(isNew ? "✓ Added" : "✓ Saved", "success");
    await loadReservations();
  } catch (e) {
    setStatus(`✗ ${errorText(e)}`, "danger");
  } finally {
    button.disabled = false;
  }
}

document.getElementById("timezone").textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
document.getElementById("show-past").addEventListener("change", loadReservations);
if (reservationForm) {
  reservationForm.addEventListener("submit", saveReservation);
  document.getElementById("btn-cancel").addEventListener("click", resetForm);
  ["start", "end"].forEach((name) => {
    document.getElementById(`res-${name}`).addEventListener("input", () => showUtc(name));
  });
}
loadReservations();
