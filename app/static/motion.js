/* Entrance gate for app/static/site.css. Streamlit reruns the page script on every click and
   rebuilds the DOM of any block whose HTML changed (the odds toggle changes every card), and a
   rebuilt node replays its CSS animation. So the entrance animations only apply while the root
   has the class "of-enter", which this script sets for a page visit's first run only: on the
   first load and on every change of page (path), and it removes it shortly after that run
   ends. Later runs (toggles, filters, expanders) find the gate closed and nothing replays.
   No network, no data: it only toggles that one class. This file must not contain a less-than
   sign: Streamlit's sanitizer drops a script whose text has one (hence the \x3C escape below). */
(function () {
  if (window.__ofMotion) return;  // Streamlit may re-mount this block; install once
  window.__ofMotion = true;

  // The tile count-up animates these as whole numbers (site.css cannot hold @property's
  // syntax string). Unsupported browsers just show the final value.
  ["--of-i", "--of-f"].forEach(function (name) {
    try {
      CSS.registerProperty({ name: name, syntax: "\x3Cinteger>", inherits: false, initialValue: "0" });
    } catch (e) { /* already registered, or no support */ }
  });

  var root = document.documentElement;
  var SETTLE_MS = 1200;  // after the run ends: the last stagger, count-up and glow finish
  var settleTimer = 0, failsafe = 0, settled = false, path = location.pathname;

  function app() { return document.querySelector('[data-testid="stApp"]'); }
  function state() { var a = app(); return a ? a.getAttribute("data-test-script-state") : ""; }
  function close() {
    clearTimeout(settleTimer); clearTimeout(failsafe); root.classList.remove("of-enter");
  }
  function open() {
    settled = false; root.classList.add("of-enter");
    clearTimeout(settleTimer); clearTimeout(failsafe);
    failsafe = setTimeout(close, 15000);  // never leave the gate open
    check();
  }
  function check() {
    if (!root.classList.contains("of-enter")) return;
    if (state() === "notRunning") {
      settled = true; clearTimeout(settleTimer); settleTimer = setTimeout(close, SETTLE_MS);
    } else if (settled) {
      close();  // a click right after load: this rerun is not part of the entrance
    } else {
      clearTimeout(settleTimer);
    }
  }
  function onUrl() {
    if (location.pathname !== path) { path = location.pathname; open(); }
  }

  ["pushState", "replaceState"].forEach(function (k) {
    var orig = history[k];
    history[k] = function () { var r = orig.apply(this, arguments); onUrl(); return r; };
  });
  window.addEventListener("popstate", onUrl);

  var a = app();
  if (a) {
    new MutationObserver(check).observe(a, {
      attributes: true, attributeFilter: ["data-test-script-state"] });
  }
  open();
})();
