// Apply the saved theme before the page paints. "auto" follows the system setting.
(function () {
  var theme = "auto";
  try {
    theme = localStorage.getItem("memc-theme") || "auto";
  } catch (error) {
    // Storage can be unavailable. The system setting then applies.
  }
  if (theme === "light" || theme === "dark") {
    document.documentElement.dataset.theme = theme;
  }
})();
