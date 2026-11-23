const popupPath = 'debug/toolbar.html';
const popupUrl = chrome.runtime.getURL(popupPath);
const status = document.getElementById('status');
const destination = new URL(popupUrl);
destination.search = location.search;

try {
  const tab = await chrome.tabs.getCurrent();
  const popup = await chrome.action.getPopup({});
  if (popup !== popupUrl) {
    // An older loaded worker can still open this URL. Repair its action in the
    // running browser before the next toolbar click, without a manifest reload.
    await chrome.action.setPopup({ popup: popupPath });
  }
  if (!tab || destination.searchParams.get('view') === 'dashboard') {
    location.replace(destination.href);
  } else {
    status.textContent = 'TikTrust popup restored. Return to TikTok and click the TikTrust toolbar icon.';
  }
} catch (error) {
  status.textContent = `Chrome could not restore the TikTrust popup. ${error.message}`;
}
