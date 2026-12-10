const refreshToggle = document.querySelector("#refresh-openings");
const refreshMessage = document.querySelector("#refresh-status");
const sectionIds = ["snapshot-status", "open-slots", "active-rooms", "availability-date-filters"];
const filterBounds = {
  avail_target_date: ["min", "max"],
  avail_min_group_size: ["max"],
};
let refreshing = false;

async function refreshOpenings() {
  if (refreshing || document.hidden || !refreshToggle.checked || refreshToggle.parentElement.hidden) return;
  refreshing = true;
  try {
    const response = await fetch(window.location.href, { cache: "no-store" });
    if (!response.ok || response.redirected) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const updates = sectionIds.map(id => [document.getElementById(id), page.getElementById(id)]);
    const bounds = Object.entries(filterBounds).map(([id, attributes]) => [
      document.getElementById(id), page.getElementById(id), attributes,
    ]);
    if ([...updates, ...bounds].some(([current, next]) => !current || !next)) throw new Error();
    if (!refreshToggle.checked || document.hidden) return;
    const replacements = updates.filter(([current, next]) => !current.isEqualNode(next));
    // Wait until focus leaves any section that will be replaced.
    if (replacements.some(([current]) => current.contains(document.activeElement))) return;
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
      refreshMessage.textContent = "Auto-refresh paused. Showing a fixture snapshot.";
    } else {
      refreshMessage.textContent = "";
    }
  } catch {
    refreshMessage.textContent = "Refresh failed. Showing the last successful check.";
  } finally {
    refreshing = false;
  }
}

refreshToggle.parentElement.hidden = false;
refreshToggle.addEventListener("change", refreshOpenings);
document.addEventListener("visibilitychange", refreshOpenings);
const refreshInterval = window.setInterval(refreshOpenings, 30000);
