const refreshToggle = document.querySelector("#refresh-openings");
const refreshMessage = document.querySelector("#refresh-status");
const sectionIds = [
  "snapshot-status", "open-slots", "active-rooms", "availability-date-filters", "availability-new-watch",
];
const filterBounds = {
  avail_target_date: ["min", "max"],
  avail_min_group_size: ["max"],
};
let refreshing = false;
let pendingPage = null;

function showRefreshStatus(message, target = refreshMessage) {
  if (target && target.textContent !== message) target.textContent = message;
}

function refreshEnabled() {
  return refreshToggle.checked && !document.hidden && !refreshToggle.parentElement.hidden;
}

function needsRefresh(snapshot, state) {
  const nextStart = Number(snapshot.dataset.nextSlotStart);
  const contentVersion = snapshot.dataset.contentVersion || snapshot.dataset.revision;
  return contentVersion !== (state.content_version || state.revision)
    || snapshot.dataset.campusDate !== state.campus_date
    || snapshot.dataset.isLive !== String(state.is_live)
    || (nextStart > 0 && state.now >= nextStart);
}

function updateCheckMetadata(page, snapshot, state) {
  if (snapshot.dataset.revision !== state.revision) {
    const checkedAt = page.getElementById("availability-checked-at");
    if (checkedAt && state.checked_at) {
      checkedAt.dateTime = state.checked_at;
      checkedAt.textContent = state.checked_at_display || state.checked_at;
    }
    snapshot.dataset.revision = state.revision;
  }
  showRefreshStatus(
    state.stale ? "No live check has completed in the last two minutes." : "",
    page.getElementById("refresh-status"),
  );
}

function applyUpdates(page) {
  const updates = sectionIds.map(id => [document.getElementById(id), page.getElementById(id)]);
  const bounds = Object.entries(filterBounds).map(([id, attributes]) => [
    document.getElementById(id), page.getElementById(id), attributes,
  ]);
  if ([...updates, ...bounds].some(([current, next]) => !current || !next)) throw new Error();
  const replacements = updates.filter(([current, next]) => !current.isEqualNode(next));
  // Wait until focus leaves any section that will be replaced.
  if (replacements.some(([current]) => current.contains(document.activeElement))) return false;
  for (const [current, next] of replacements) {
    current.replaceWith(next);
  }
  // Keep the form fields and their current values in place.
  for (const [current, next, attributes] of bounds) {
    for (const attribute of attributes) {
      const value = next.getAttribute(attribute);
      if (current.getAttribute(attribute) !== value) current.setAttribute(attribute, value);
    }
  }
  if (!page.getElementById("refresh-openings")) {
    window.clearInterval(refreshInterval);
    refreshToggle.parentElement.hidden = true;
    showRefreshStatus("Auto-refresh paused. Showing a fixture snapshot.");
  } else {
    showRefreshStatus(page.getElementById("refresh-status").textContent);
  }
  return true;
}

async function refreshOpenings() {
  if (refreshing || !refreshEnabled()) return;
  refreshing = true;
  try {
    const options = { cache: "no-store", redirect: "error", signal: AbortSignal.timeout?.(8000) };
    const revision = await fetch(refreshToggle.dataset.revisionUrl, options);
    if (!revision.ok) throw new Error();
    const state = await revision.json();
    if (!refreshEnabled()) return;
    const displayedSnapshot = document.getElementById("snapshot-status");
    if (!needsRefresh(displayedSnapshot, state)) {
      pendingPage = null;
      updateCheckMetadata(document, displayedSnapshot, state);
      return;
    }
    const pendingSnapshot = pendingPage?.getElementById("snapshot-status");
    if (pendingSnapshot && !needsRefresh(pendingSnapshot, state)) {
      updateCheckMetadata(pendingPage, pendingSnapshot, state);
    } else {
      const response = await fetch(window.location.href, options);
      if (!response.ok) throw new Error();
      // A newer check may finish between the probe and render. Keep the metadata rendered with the slots.
      pendingPage = new DOMParser().parseFromString(await response.text(), "text/html");
    }
    if (refreshEnabled() && applyUpdates(pendingPage)) pendingPage = null;
  } catch {
    if (refreshEnabled()) showRefreshStatus("Refresh failed. Showing the last successful check.");
  } finally {
    refreshing = false;
  }
}

refreshToggle.parentElement.hidden = false;
refreshToggle.addEventListener("change", refreshOpenings);
document.addEventListener("visibilitychange", refreshOpenings);
document.addEventListener("focusout", () => {
  if (pendingPage) queueMicrotask(refreshOpenings);
});
const refreshInterval = window.setInterval(refreshOpenings, 4000);
