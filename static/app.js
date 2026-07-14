let sessionId = null;
let sessionInfo = null;

const $ = (id) => document.getElementById(id);

function setStatus(el, text, cls) {
  el.textContent = text || "";
  el.className = "status" + (cls ? " " + cls : "");
}

// ---- Range input live labels ----
const liveLabels = [
  ["font-size-input", "font-size-out", (v) => v],
  ["line-height-input", "line-height-out", (v) => parseFloat(v).toFixed(2)],
  ["para-spacing-input", "para-spacing-out", (v) => parseFloat(v).toFixed(2)],
  ["margin-pct-input", "margin-pct-out", (v) => v],
];
liveLabels.forEach(([inputId, outId, fmt]) => {
  const input = $(inputId);
  const out = $(outId);
  input.addEventListener("input", () => (out.textContent = fmt(input.value)));
});

$("device-select").addEventListener("change", () => {
  $("custom-size-fields").style.display = $("device-select").value === "custom" ? "flex" : "none";
});

// ---- Gather current option state ----
function currentOptions() {
  const device = $("device-select").value;
  return {
    session_id: sessionId,
    device: device === "custom" ? null : device,
    width: device === "custom" ? $("width-input").value : null,
    height: device === "custom" ? $("height-input").value : null,
    font: $("font-select").value,
    font_size: $("font-size-input").value,
    font_weight: $("font-weight-select").value,
    line_height: $("line-height-input").value,
    para_spacing: $("para-spacing-input").value,
    text_align: $("text-align-select").value,
    hyphenation: $("hyphenation-input").checked,
    margin_pct: $("margin-pct-input").value,
    include_cover: $("cover-input").checked,
    limit_chapters: $("limit-chapters-input").value,
  };
}

// ---- Upload ----
$("upload-btn").addEventListener("click", async () => {
  const epubFile = $("epub-input").files[0];
  if (!epubFile) {
    setStatus($("upload-status"), "Choose an .epub file first.", "error");
    return;
  }
  const fd = new FormData();
  fd.append("epub", epubFile);
  const fontFile = $("font-input").files[0];
  if (fontFile) fd.append("font", fontFile);

  setStatus($("upload-status"), "Loading & extracting…");
  $("upload-btn").disabled = true;
  try {
    const res = await fetch("/api/upload", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed");

    sessionId = data.session_id;
    sessionInfo = data;

    $("meta-title").textContent = data.title;
    $("meta-author").textContent = data.author || "";
    $("meta-language").textContent = data.language ? `Language: ${data.language}` : "";
    $("book-meta").classList.remove("hidden");

    const fontSelect = $("font-select");
    fontSelect.innerHTML = "";
    if (data.has_custom_font) {
      const opt = document.createElement("option");
      opt.value = "__custom__";
      opt.textContent = "Uploaded custom font";
      fontSelect.appendChild(opt);
    }
    data.fonts.forEach((f) => {
      const opt = document.createElement("option");
      opt.value = f;
      opt.textContent = f;
      fontSelect.appendChild(opt);
    });
    if (data.has_fallback_font) {
      const opt = document.createElement("option");
      opt.value = "__fallback__";
      opt.textContent = `${data.fallback_font_label} (bundled fallback for this language)`;
      fontSelect.appendChild(opt);
    }
    if (fontSelect.options.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No font found — upload one above and reload";
      fontSelect.appendChild(opt);
    }

    setStatus($("upload-status"), `Loaded "${data.title}".`, "ok");
    $("options-section").classList.remove("hidden");
  } catch (e) {
    setStatus($("upload-status"), e.message, "error");
  } finally {
    $("upload-btn").disabled = false;
  }
});

// ---- Preview ----
$("preview-btn").addEventListener("click", async () => {
  if (!sessionId) return;
  $("preview-section").classList.remove("hidden");
  setStatus($("preview-status"), "Rendering preview pages…");
  $("preview-images").innerHTML = "";
  $("preview-btn").disabled = true;
  try {
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(currentOptions()),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Preview failed");

    data.images.forEach((b64) => {
      const img = document.createElement("img");
      img.src = "data:image/png;base64," + b64;
      img.width = Math.round(data.width / 2);
      img.height = Math.round(data.height / 2);
      $("preview-images").appendChild(img);
    });
    setStatus($("preview-status"), `Showing first ${data.images.length} page(s) at current settings.`, "ok");
  } catch (e) {
    setStatus($("preview-status"), e.message, "error");
  } finally {
    $("preview-btn").disabled = false;
  }
});

// ---- Convert ----
$("convert-btn").addEventListener("click", async () => {
  if (!sessionId) return;
  $("convert-section").classList.remove("hidden");
  $("convert-result").innerHTML = "";
  $("convert-progress").value = 0;
  $("convert-progress").max = 1;
  setStatus($("convert-status"), "Starting conversion…");
  $("convert-btn").disabled = true;
  try {
    const res = await fetch("/api/convert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(currentOptions()),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Convert failed to start");
    pollJob(data.job_id);
  } catch (e) {
    setStatus($("convert-status"), e.message, "error");
    $("convert-btn").disabled = false;
  }
});

function pollJob(jobId) {
  const poll = async () => {
    const res = await fetch(`/api/convert/${jobId}/status`);
    const data = await res.json();
    if (!res.ok) {
      setStatus($("convert-status"), data.error || "Job lookup failed", "error");
      $("convert-btn").disabled = false;
      return;
    }
    if (data.status === "error") {
      setStatus($("convert-status"), "Error: " + data.error, "error");
      $("convert-btn").disabled = false;
      return;
    }
    $("convert-progress").max = data.total || 1;
    $("convert-progress").value = data.step || 0;
    setStatus($("convert-status"), data.message || data.status);
    if (data.status === "done") {
      $("convert-btn").disabled = false;
      const r = data.result || {};
      $("convert-result").innerHTML =
        `<div>${r.pages} pages, ${r.chapters} chapters, ${(r.size_bytes / 1e6).toFixed(1)} MB</div>` +
        `<a href="${data.download_url}" download>Download .xtc</a>`;
      return;
    }
    setTimeout(poll, 700);
  };
  poll();
}
