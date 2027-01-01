/**
 * Thin wrapper around fetch() for talking to the existing /api/ endpoints
 * (the same ones pyobs-task-editor uses), authenticated via the Django
 * session cookie set by the frontend's login view.
 *
 * getCsrfToken() is defined in base.html.
 */

// BASE_URL is defined in base.html (the site root including any URL_PREFIX, with trailing slash).
const API_BASE = BASE_URL + "api/";

async function apiRequest(path, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  };
  if (opts.method && opts.method !== "GET") {
    opts.headers["X-CSRFToken"] = getCsrfToken();
  }
  if (opts.body && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
  }

  const url = path.startsWith("/") ? path : API_BASE + path;
  const resp = await fetch(url, opts);

  if (!resp.ok) {
    let detail = resp.statusText;
    let data;
    try {
      data = await resp.json();
      detail = JSON.stringify(data);
    } catch (_) {
      /* ignore */
    }
    const error = new Error(`${resp.status} ${detail}`);
    error.status = resp.status;
    error.data = data;
    throw error;
  }
  if (resp.status === 204) return null;
  const text = await resp.text();
  return text ? JSON.parse(text) : null;
}

/** Fetch all pages of a paginated DRF list endpoint, returning a flat array. */
async function apiList(path, params = {}) {
  const qs = new URLSearchParams(params).toString();
  let url = API_BASE + path.replace(/^\//, "") + (qs ? `?${qs}` : "");
  let results = [];
  while (url) {
    const resp = await fetch(url, { credentials: "same-origin" });
    if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}`);
    const data = await resp.json();
    if (Array.isArray(data)) return data;
    results = results.concat(data.results || []);
    url = data.next || null;
  }
  return results;
}

/** Escape a value for use in an HTML string, both as text and inside a quoted attribute. */
function escapeHtml(value) {
  const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(value ?? "").replace(/[&<>"']/g, (char) => entities[char]);
}

/**
 * Project time allocation as text (issue #251): "12.3 / 40 h", "12.3 h" when unlimited, or "" when
 * the project carries no usage fields.
 */
function formatAllocation(project) {
  if (!project || project.used_hours === undefined || project.used_hours === null) return "";
  const used = Number(project.used_hours).toFixed(1);
  if (project.allocation_hours === null || project.allocation_hours === undefined) return `${used} h`;
  return `${used} / ${Number(project.allocation_hours)} h`;
}

/** Badge for an exhausted project, empty string otherwise. */
function exhaustedBadge(project) {
  return project && project.exhausted
    ? '<span class="badge text-bg-danger ms-2" title="Time allocation used up, tasks are not scheduled">exhausted</span>'
    : "";
}
