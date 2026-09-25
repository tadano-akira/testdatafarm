// フォームセットの行追加と、ジョブ進捗の定期取得。
(function () {
  "use strict";

  document.querySelectorAll("[data-add-row]").forEach(function (button) {
    button.addEventListener("click", function () {
      var prefix = button.getAttribute("data-add-row");
      var total = document.getElementById("id_" + prefix + "-TOTAL_FORMS");
      var max = document.getElementById("id_" + prefix + "-MAX_NUM_FORMS");
      var index = parseInt(total.value, 10);
      if (max && index >= parseInt(max.value, 10)) {
        alert("これ以上追加できません(最大" + max.value + "件)。");
        return;
      }
      var template = document.getElementById(prefix + "-empty");
      var html = template.innerHTML.replace(/__prefix__/g, String(index));
      document.getElementById(prefix + "-rows").insertAdjacentHTML("beforeend", html);
      total.value = String(index + 1);
    });
  });

  // 確認後に条件を変更したら、未確認の条件で生成しないよう生成ボタンを無効にする。
  var previewForm = document.querySelector("[data-preview-form]");
  if (previewForm) {
    var markStale = function (event) {
      if (event.target.name === "preset_name") return;  // 保存条件名は生成内容に影響しない
      previewForm.querySelectorAll("[data-requires-preview]").forEach(function (b) { b.disabled = true; });
      previewForm.querySelectorAll("[data-preview-stale]").forEach(function (el) { el.hidden = false; });
    };
    previewForm.addEventListener("input", markStale);
    previewForm.addEventListener("change", markStale);
    previewForm.addEventListener("click", function (event) {
      if (event.target.matches("[data-add-row]")) markStale(event);
    });
  }

  var statusEl = document.querySelector("[data-status-url]");
  if (statusEl) {
    var url = statusEl.getAttribute("data-status-url");
    var bar = document.getElementById("progress-bar");
    var label = document.getElementById("status-label");
    var rows = document.getElementById("generated-rows");
    var poll = function () {
      fetch(url, { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (bar) bar.style.width = data.progress + "%";
          if (label) label.textContent = data.status_label;
          if (rows) rows.textContent = data.generated_rows.toLocaleString();
          if (data.active) {
            setTimeout(poll, 3000);
          } else {
            window.location.reload();
          }
        })
        .catch(function () { setTimeout(poll, 10000); });
    };
    setTimeout(poll, 3000);
  }
})();
