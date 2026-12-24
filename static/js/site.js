/* Cognitive Evolution Engine — local-only interactions. No network requests (no fetch/XHR). */
(function () {
  "use strict";

  function collectFeedbackPayload() {
    var root = document.getElementById("quiz-root");
    if (!root) {
      return null;
    }
    var articleId = root.getAttribute("data-article-id") || "";
    var responses = [];
    var fieldsets = root.querySelectorAll("fieldset.quiz-item");
    for (var i = 0; i < fieldsets.length; i += 1) {
      var fs = fieldsets[i];
      var qid = fs.getAttribute("data-question-id") || "";
      if (!qid) {
        continue;
      }
      var confidence = "sure";
      var confInputs = fs.querySelectorAll('input[type="radio"][data-role="confidence"]');
      for (var c = 0; c < confInputs.length; c += 1) {
        if (confInputs[c].checked) {
          confidence = confInputs[c].value;
          break;
        }
      }
      var selected = [];
      if (confidence === "sure" || confidence === "guessing") {
        var optInputs = fs.querySelectorAll('input[data-role="option"]');
        for (var o = 0; o < optInputs.length; o += 1) {
          if (optInputs[o].checked && !optInputs[o].disabled) {
            selected.push(optInputs[o].value);
          }
        }
      }
      if (confidence !== "sure" || selected.length > 0) {
        responses.push({
          question_id: qid,
          confidence_state: confidence,
          selected_option_ids: selected
        });
      }
    }
    return {
      format_version: 1,
      article_id: articleId,
      exported_at: new Date().toISOString(),
      responses: responses
    };
  }

  function setStatus(message) {
    var status = document.getElementById("export-status");
    if (status) {
      status.textContent = message;
    }
  }

  function initQuiz() {
    var root = document.getElementById("quiz-root");
    if (!root) {
      return;
    }
    var fieldsets = root.querySelectorAll("fieldset.quiz-item");
    for (var i = 0; i < fieldsets.length; i += 1) {
      (function (fs) {
        var confInputs = fs.querySelectorAll('input[type="radio"][data-role="confidence"]');
        var optInputs = fs.querySelectorAll('input[data-role="option"]');
        function sync() {
          var state = "sure";
          for (var k = 0; k < confInputs.length; k += 1) {
            if (confInputs[k].checked) {
              state = confInputs[k].value;
              break;
            }
          }
          var locked = state === "unknown_unreadable" || state === "unknown_unsolvable";
          for (var j = 0; j < optInputs.length; j += 1) {
            if (locked) {
              optInputs[j].checked = false;
              optInputs[j].disabled = true;
            } else {
              optInputs[j].disabled = false;
            }
          }
        }
        for (var c = 0; c < confInputs.length; c += 1) {
          confInputs[c].addEventListener("change", sync);
        }
        sync();
      })(fieldsets[i]);
    }

    var exportBtn = document.getElementById("export-feedback");
    if (exportBtn) {
      exportBtn.addEventListener("click", function () {
        var payload = collectFeedbackPayload();
        if (!payload) {
          return;
        }
        if (payload.responses.length === 0) {
          setStatus("还没有作答或标记任何题目，未生成反馈。");
          return;
        }
        var text = JSON.stringify(payload, null, 2);
        var blob = new Blob([text], { type: "application/json" });
        var url = URL.createObjectURL(blob);
        var link = document.createElement("a");
        link.href = url;
        link.download = "feedback-" + (payload.article_id || "article") + ".json";
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(function () {
          URL.revokeObjectURL(url);
        }, 1000);
        setStatus("已生成反馈 JSON 下载（包含 " + payload.responses.length + " 道题）。");
      });
    }

    var copyBtn = document.getElementById("copy-feedback");
    if (copyBtn) {
      copyBtn.addEventListener("click", function () {
        var payload = collectFeedbackPayload();
        if (!payload) {
          return;
        }
        if (payload.responses.length === 0) {
          setStatus("还没有作答或标记任何题目，未复制反馈。");
          return;
        }
        var text = JSON.stringify(payload, null, 2);
        function fallbackCopy() {
          var area = document.createElement("textarea");
          area.value = text;
          area.setAttribute("readonly", "readonly");
          area.style.position = "fixed";
          area.style.left = "-9999px";
          document.body.appendChild(area);
          area.select();
          var ok = false;
          try {
            ok = document.execCommand("copy");
          } catch (err) {
            ok = false;
          }
          document.body.removeChild(area);
          setStatus(ok ? "已复制反馈 JSON 到剪贴板。" : "复制失败，请改用下载按钮。");
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(
            function () {
              setStatus("已复制反馈 JSON 到剪贴板。");
            },
            fallbackCopy
          );
        } else {
          fallbackCopy();
        }
      });
    }
  }

  function initArticleFilters() {
    var keywordInput = document.getElementById("filter-keyword");
    var disciplineSelect = document.getElementById("filter-discipline");
    var countEl = document.getElementById("filter-count");
    if (!keywordInput && !disciplineSelect) {
      return;
    }
    var cards = document.querySelectorAll("[data-article-card]");
    var groups = document.querySelectorAll("[data-year-group]");
    function apply() {
      var kw = keywordInput ? keywordInput.value.trim().toLowerCase() : "";
      var disc = disciplineSelect ? disciplineSelect.value : "";
      var visible = 0;
      for (var i = 0; i < cards.length; i += 1) {
        var card = cards[i];
        var hay = (card.getAttribute("data-search") || "").toLowerCase();
        var discs = (card.getAttribute("data-disciplines") || "").split(" ");
        var okKw = !kw || hay.indexOf(kw) !== -1;
        var okDisc = !disc || discs.indexOf(disc) !== -1;
        var show = okKw && okDisc;
        card.hidden = !show;
        if (show) {
          visible += 1;
        }
      }
      for (var g = 0; g < groups.length; g += 1) {
        var group = groups[g];
        var anyVisible = false;
        var groupCards = group.querySelectorAll("[data-article-card]");
        for (var j = 0; j < groupCards.length; j += 1) {
          if (!groupCards[j].hidden) {
            anyVisible = true;
            break;
          }
        }
        group.hidden = !anyVisible;
      }
      if (countEl) {
        countEl.textContent = "显示 " + visible + " / " + cards.length + " 篇文章";
      }
    }
    if (keywordInput) {
      keywordInput.addEventListener("input", apply);
    }
    if (disciplineSelect) {
      disciplineSelect.addEventListener("change", apply);
    }
    apply();
  }

  function init() {
    initQuiz();
    initArticleFilters();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
