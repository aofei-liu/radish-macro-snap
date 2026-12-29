/* Radish Macro Snap PWA — works with FastAPI backend OR standalone (GitHub Pages + direct Gemini API) */

const STORAGE_KEYS = {
  settings: "radish_macro_settings_v1",
  logs: "radish_macro_logs_v1",
  tray: "radish_macro_tray_v1",
};

const DEFAULT_SETTINGS = {
  apiKey: "",
  model: "gemini-3.5-flash-lite",
  backendUrl: "",
  goals: { calories: 2000, protein_g: 150, total_carbs_g: 200, total_fat_g: 65 },
};

const state = {
  settings: loadJson(STORAGE_KEYS.settings, DEFAULT_SETTINGS),
  logs: loadJson(STORAGE_KEYS.logs, []),
  tray: loadJson(STORAGE_KEYS.tray, { title: "Work Lunch", mealType: "Lunch", notes: "", items: [] }),
  catalog: {}, // dish_name -> file_id
  todayMenu: null,
  selectedStation: "ALL",
  backendAvailable: false,
  selectedFile: null,
  deferredPrompt: null,
};

const MACRO_FIELDS = [
  "calories",
  "total_fat_g",
  "saturated_fat_g",
  "trans_fat_g",
  "cholesterol_mg",
  "sodium_mg",
  "total_carbs_g",
  "fiber_g",
  "sugars_g",
  "added_sugars_g",
  "protein_g",
];

function loadJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return structuredClone(fallback);
    const parsed = JSON.parse(raw);
    const merged = { ...structuredClone(fallback), ...parsed };
    // Auto-migrate deprecated Gemini 2.x models saved in older sessions
    if (key === STORAGE_KEYS.settings && /^gemini-2\./i.test(merged.model || "")) {
      merged.model = DEFAULT_SETTINGS.model;
    }
    return merged;
  } catch {
    return structuredClone(fallback);
  }
}

function saveJson(key, value) {
  localStorage.setItem(key, JSON.stringify(value));
}

function todayKey() {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function fmtNum(val, suffix = "") {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const rounded = Math.round(Number(val) * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(1)}${suffix}`;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.remove("show"), 2000);
}

async function copyText(text, label = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    showToast(label);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast(label);
  }
}

function apiBase() {
  const custom = (state.settings.backendUrl || "").trim().replace(/\/+$/, "");
  if (custom) return custom;
  return "";
}

function driveUrl(fileId) {
  return `https://drive.google.com/thumbnail?sz=w1200&id=${encodeURIComponent(fileId)}`;
}

function computeScaledMacros(baseMacros, multiplier) {
  const out = { allergens: Array.isArray(baseMacros?.allergens) ? [...baseMacros.allergens] : [] };
  out.serving_size = baseMacros?.serving_size || null;
  for (const field of MACRO_FIELDS) {
    const v = baseMacros?.[field];
    out[field] = v === null || v === undefined ? null : Math.round(Number(v) * multiplier * 10) / 10;
  }
  return out;
}

function sumMacros(items) {
  const totals = { allergens: [] };
  for (const field of MACRO_FIELDS) {
    const vals = items
      .map((item) => {
        const m = item.base_macros ? computeScaledMacros(item.base_macros, item.multiplier || 1) : item.macros;
        return m?.[field];
      })
      .filter((v) => v !== null && v !== undefined && !Number.isNaN(Number(v)));
    totals[field] = vals.length ? Math.round(vals.reduce((a, b) => a + Number(b), 0) * 10) / 10 : null;
  }
  for (const item of items) {
    const list = item.base_macros?.allergens || item.macros?.allergens || [];
    for (const a of list) {
      if (!totals.allergens.includes(a)) totals.allergens.push(a);
    }
  }
  return totals;
}

function normalizeDish(name) {
  return (name || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/\(\d+\)\s*$/, "")
    .replace(/\bw\/\s*/g, "with ")
    .replace(/&/g, " and ")
    .replace(/^(plated|omnivore|herbivore|fast fare)\s+/g, "")
    .replace(/[^a-z0-9\s]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// --- Initialization ---
async function init() {
  bindEvents();
  hydrateSettingsForm();
  renderTray();
  renderLogTab();
  registerServiceWorker();

  await Promise.all([detectBackend(), loadCatalog(), loadTodayMenu()]);
  updateApiBanner();
  renderMenuTab();
}

function registerServiceWorker() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("./sw.js").catch(() => {});
  }
}

async function detectBackend() {
  const base = apiBase();
  try {
    const res = await fetch(`${base}/api/health?_=${Date.now()}`, { cache: "no-store" });
    if (res.ok) {
      const data = await res.json();
      state.backendAvailable = Boolean(data.ok);
      state.serverHasKey = Boolean(data.has_server_gemini_key);
      document.getElementById("mode-indicator").classList.add("online");
      document.getElementById("connection-status-text").textContent =
        `Live-first backend connected (seed catalog: ${data.catalog_seed_count ?? data.catalog_count ?? 0} dishes; fetches live menu & map on demand).` +
        (state.serverHasKey ? " Server Gemini key detected." : "");
      return;
    }
  } catch {
    // Standalone phone / static host mode
  }
  state.backendAvailable = false;
  state.serverHasKey = false;
  document.getElementById("mode-indicator").classList.remove("online");
  document.getElementById("connection-status-text").textContent =
    "Standalone phone mode: fetches latest today.json & nutrition map with no-store (no local menu caching) and calls Gemini API directly.";
}

async function loadCatalog() {
  const base = apiBase();
  const bust = `_=${Date.now()}`;
  const urls = state.backendAvailable
    ? [`${base}/data/radish_nutrition_map.json?${bust}`]
    : [`./data/radish_nutrition_map.json?${bust}`, `../data/radish_nutrition_map.json?${bust}`];
  for (const url of urls) {
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (res.ok) {
        state.catalog = await res.json();
        const count = Object.keys(state.catalog).length;
        const src = res.headers.get("X-Map-Source");
        const suffix = src === "live" ? " (live)" : src === "seed_fallback" ? " (fallback)" : "";
        document.getElementById("status-pill").textContent = `${count} Radish dishes${suffix}`;
        document.getElementById("catalog-count-label").textContent = `${count} items${suffix}`;
        return;
      }
    } catch {
      // try next fallback
    }
  }
  document.getElementById("status-pill").textContent = "Live photo mode ready";
}

async function loadTodayMenu() {
  const base = apiBase();
  const bust = `_=${Date.now()}`;
  const urls = state.backendAvailable
    ? [`${base}/api/today?${bust}`]
    : [`./output/today.json?${bust}`, `../output/today.json?${bust}`];
  for (const url of urls) {
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (res.ok) {
        state.todayMenu = await res.json();
        return;
      }
    } catch {
      // ignore
    }
  }
  state.todayMenu = { date: todayKey(), lunch_window: "11:30 AM - 1:30 PM", status: "empty", items: [] };
}

function updateApiBanner() {
  const hasKey = Boolean((state.settings.apiKey || "").trim()) || state.serverHasKey;
  document.getElementById("api-key-banner").hidden = hasKey;
}

// --- Events ---
function bindEvents() {
  // Tabs
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.querySelectorAll("[data-goto]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.goto));
  });
  document.getElementById("btn-open-menu-add").addEventListener("click", () => switchTab("tab-menu"));

  // PWA install prompt
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    state.deferredPrompt = e;
    document.getElementById("btn-install").hidden = false;
  });
  document.getElementById("btn-install").addEventListener("click", async () => {
    if (!state.deferredPrompt) return;
    state.deferredPrompt.prompt();
    await state.deferredPrompt.userChoice;
    state.deferredPrompt = null;
    document.getElementById("btn-install").hidden = true;
  });

  // Photo inputs
  const camInput = document.getElementById("camera-input");
  const galInput = document.getElementById("gallery-input");
  document.getElementById("btn-take-photo").addEventListener("click", () => camInput.click());
  document.getElementById("btn-choose-photo").addEventListener("click", () => galInput.click());
  camInput.addEventListener("change", (e) => handleSelectedFile(e.target.files?.[0]));
  galInput.addEventListener("change", (e) => handleSelectedFile(e.target.files?.[0]));
  document.getElementById("btn-clear-photo").addEventListener("click", clearPhoto);
  document.getElementById("btn-analyze").addEventListener("click", analyzePhoto);

  // Tray & Copy tiles
  document.getElementById("meal-title-input").addEventListener("input", (e) => {
    state.tray.title = e.target.value;
    saveJson(STORAGE_KEYS.tray, state.tray);
  });
  document.getElementById("meal-type-select").addEventListener("change", (e) => {
    state.tray.mealType = e.target.value;
    saveJson(STORAGE_KEYS.tray, state.tray);
  });
  document.querySelectorAll("[data-copy-field]").forEach((tile) => {
    tile.addEventListener("click", () => {
      const totals = sumMacros(state.tray.items);
      const field = tile.dataset.copyField;
      const val = totals[field];
      if (val === null || val === undefined) {
        showToast("No value yet");
        return;
      }
      copyText(String(Math.round(val)), `Copied ${Math.round(val)} (${field.replace("_g", "")})`);
    });
  });

  document.getElementById("btn-log-meal").addEventListener("click", logCurrentMeal);
  document.getElementById("btn-copy-summary").addEventListener("click", copyMealSummary);
  document.getElementById("btn-copy-csv-row").addEventListener("click", copyMealCsvRow);
  document.getElementById("btn-clear-tray").addEventListener("click", () => {
    state.tray = { title: "Work Lunch", mealType: "Lunch", notes: "", items: [] };
    saveJson(STORAGE_KEYS.tray, state.tray);
    renderTray();
  });

  // Menu
  document.getElementById("btn-refresh-menu").addEventListener("click", refreshMenu);
  document.getElementById("catalog-search").addEventListener("input", renderCatalogList);

  // Log & Export
  document.getElementById("btn-copy-day-totals").addEventListener("click", copyDayTotals);
  document.getElementById("btn-export-csv").addEventListener("click", exportCsv);
  document.getElementById("btn-export-json").addEventListener("click", exportJson);
  document.getElementById("btn-clear-today-log").addEventListener("click", () => {
    const today = todayKey();
    state.logs = state.logs.filter((entry) => entry.date !== today);
    saveJson(STORAGE_KEYS.logs, state.logs);
    renderLogTab();
    renderMiniDaily();
    showToast("Cleared today’s log");
  });

  // Settings
  document.getElementById("btn-toggle-key").addEventListener("click", () => {
    const input = document.getElementById("setting-api-key");
    const isPwd = input.type === "password";
    input.type = isPwd ? "text" : "password";
    document.getElementById("btn-toggle-key").textContent = isPwd ? "Hide" : "Show";
  });
  document.getElementById("btn-save-settings").addEventListener("click", saveSettings);

  // Modal
  document.getElementById("btn-close-modal").addEventListener("click", closeModal);
  document.getElementById("label-modal").addEventListener("click", (e) => {
    if (e.target.id === "label-modal") closeModal();
  });
}

function switchTab(tabId) {
  document.querySelectorAll(".tab-panel").forEach((el) => el.classList.toggle("active", el.id === tabId));
  document.querySelectorAll(".nav-btn").forEach((el) => el.classList.toggle("active", el.dataset.tab === tabId));
  if (tabId === "tab-menu") renderMenuTab();
  if (tabId === "tab-log") renderLogTab();
}

// --- Photo Handling & Gemini Analysis ---
function handleSelectedFile(file) {
  if (!file) return;
  state.selectedFile = file;
  const reader = new FileReader();
  reader.onload = () => {
    document.getElementById("photo-preview").src = reader.result;
    document.getElementById("preview-wrap").hidden = false;
    document.getElementById("empty-dropzone").hidden = true;
    document.getElementById("btn-analyze").disabled = false;
  };
  reader.readAsDataURL(file);
}

function clearPhoto() {
  state.selectedFile = null;
  document.getElementById("camera-input").value = "";
  document.getElementById("gallery-input").value = "";
  document.getElementById("preview-wrap").hidden = true;
  document.getElementById("empty-dropzone").hidden = false;
  document.getElementById("btn-analyze").disabled = true;
}

async function compressImage(file, maxEdge = 1280, quality = 0.82) {
  const bitmap = await createImageBitmap(file);
  let { width, height } = bitmap;
  if (width > maxEdge || height > maxEdge) {
    const scale = maxEdge / Math.max(width, height);
    width = Math.round(width * scale);
    height = Math.round(height * scale);
  }
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  ctx.drawImage(bitmap, 0, 0, width, height);
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
  const dataUrl = canvas.toDataURL("image/jpeg", quality);
  return { blob, base64: dataUrl.split(",")[1], mimeType: "image/jpeg" };
}

async function analyzePhoto() {
  if (!state.selectedFile) return;
  const userKey = (state.settings.apiKey || "").trim();
  if (!userKey && !state.serverHasKey) {
    showToast("Add Gemini API key in Settings");
    switchTab("tab-settings");
    return;
  }

  const loading = document.getElementById("analyze-loading");
  const btn = document.getElementById("btn-analyze");
  loading.hidden = false;
  btn.disabled = true;

  try {
    const compressed = await compressImage(state.selectedFile);
    const hint = (document.getElementById("meal-hint").value || "").trim();
    let result;

    if (state.backendAvailable && !hint) {
      result = await analyzeViaBackend(compressed.blob, compressed.mimeType, userKey);
    } else if (userKey) {
      result = await analyzeDirectlyWithGemini(compressed.base64, compressed.mimeType, userKey, hint);
    } else {
      result = await analyzeViaBackend(compressed.blob, compressed.mimeType, userKey);
    }

    state.tray = {
      title: result.meal_title || "Work Lunch",
      mealType: guessMealType(),
      notes: result.notes || "",
      items: (result.items || []).map((item) => ({
        id: crypto.randomUUID(),
        name: item.name,
        portion_note: item.portion_note || "",
        multiplier: Number(item.estimated_portion_multiplier || 1),
        source: item.source || "photo_estimate",
        matched_map_dish: item.matched_map_dish || item.matched_menu_dish || null,
        file_id: item.file_id || null,
        // Keep unscaled per-serving base macros so +/- stepper stays exact
        base_macros: computeScaledMacros(item.macros, 1 / Math.max(0.1, Number(item.estimated_portion_multiplier || 1))),
      })),
    };
    saveJson(STORAGE_KEYS.tray, state.tray);
    renderTray();
    showToast(`Found ${state.tray.items.length} item${state.tray.items.length === 1 ? "" : "s"}`);
  } catch (err) {
    console.error(err);
    showToast(err.message?.slice(0, 60) || "Analysis failed");
    alert(`Could not analyze meal photo:\n${err.message || err}`);
  } finally {
    loading.hidden = true;
    btn.disabled = !state.selectedFile;
  }
}

function guessMealType() {
  const hour = new Date().getHours();
  if (hour < 10) return "Breakfast";
  if (hour < 15) return "Lunch";
  if (hour < 21) return "Dinner";
  return "Snack";
}

async function analyzeViaBackend(blob, mimeType, apiKey) {
  const form = new FormData();
  form.append("file", blob, "meal.jpg");
  const headers = {};
  if (apiKey) headers["X-Gemini-Key"] = apiKey;
  const url = `${apiBase()}/api/analyze-meal?model=${encodeURIComponent(state.settings.model)}&use_cache=false`;
  const res = await fetch(url, { method: "POST", headers, body: form, cache: "no-store" });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `HTTP ${res.status}`);
  }
  return res.json();
}

async function analyzeDirectlyWithGemini(base64, mimeType, apiKey, hint) {
  const menuItems = state.todayMenu?.items || [];
  const menuLookup = new Map();
  const menuLines = [];
  for (const item of menuItems) {
    menuLines.push(`- ${item.dish_name}${item.station ? ` [${item.station}]` : ""}`);
    menuLookup.set(item.dish_name.toLowerCase(), item);
  }
  const catalogNames = Object.keys(state.catalog);
  const context = menuLines.length
    ? `Today's Radish CZI Lunch Menu:\n${menuLines.slice(0, 80).join("\n")}`
    : `Known Radish dish names (subset):\n${catalogNames.slice(0, 220).join(", ")}`;

  const prompt = `You are a precise nutrition assistant helping a CZI employee log their Radish cafeteria lunch into Google Health.
Inspect this meal photo and list every visible food component.
${hint ? `User note: ${hint}\n` : ""}
${context}

Return ONLY valid JSON:
{
  "meal_title": "short title",
  "notes": "brief portion note",
  "items": [
    {
      "name": "dish name",
      "matched_menu_dish": "exact dish name from menu/list if clear match, else null",
      "estimated_portion_multiplier": 1.0,
      "portion_note": "~1 cup",
      "confidence": 0.75,
      "estimated_macros": {
        "serving_size": "1 serving",
        "calories": 0,
        "total_fat_g": 0,
        "saturated_fat_g": 0,
        "trans_fat_g": 0,
        "cholesterol_mg": 0,
        "sodium_mg": 0,
        "total_carbs_g": 0,
        "fiber_g": 0,
        "sugars_g": 0,
        "added_sugars_g": 0,
        "protein_g": 0,
        "allergens": []
      }
    }
  ]
}`;

  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(state.settings.model)}:generateContent?key=${encodeURIComponent(apiKey)}`;
  const res = await fetch(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      contents: [
        {
          parts: [
            { inline_data: { mime_type: mimeType, data: base64 } },
            { text: prompt },
          ],
        },
      ],
      generationConfig: {
        responseMimeType: "application/json",
        temperature: 0.1,
      },
    }),
  });
  if (!res.ok) {
    const errText = await res.text();
    throw new Error(`Gemini error (${res.status}): ${errText.slice(0, 180)}`);
  }
  const payload = await res.json();
  const rawText = payload?.candidates?.[0]?.content?.parts?.[0]?.text || "{}";
  const cleaned = rawText.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "").trim();
  const parsed = JSON.parse(cleaned);

  // Enrich with official macros from today.json when present
  const normCatalog = new Map();
  for (const [dish, fid] of Object.entries(state.catalog)) {
    normCatalog.set(normalizeDish(dish), { dish, fid });
  }

  const enrichedItems = (parsed.items || []).map((entry) => {
    const mult = Math.max(0.1, Math.min(5, Number(entry.estimated_portion_multiplier || 1)));
    const hintDish = (entry.matched_menu_dish || entry.name || "").trim();
    const todayHit = menuLookup.get(hintDish.toLowerCase());
    if (todayHit && todayHit.macros) {
      return {
        name: entry.name,
        matched_menu_dish: todayHit.dish_name,
        matched_map_dish: todayHit.matched_name,
        file_id: todayHit.file_id,
        estimated_portion_multiplier: mult,
        portion_note: entry.portion_note,
        source: "radish_label",
        macros: computeScaledMacros(todayHit.macros, mult),
      };
    }
    const catHit = normCatalog.get(normalizeDish(hintDish));
    return {
      name: entry.name,
      matched_map_dish: catHit?.dish || null,
      file_id: catHit?.fid || null,
      estimated_portion_multiplier: mult,
      portion_note: entry.portion_note,
      source: "photo_estimate",
      macros: entry.estimated_macros || {},
    };
  });

  return {
    meal_title: parsed.meal_title || "Work Lunch",
    notes: parsed.notes || "",
    items: enrichedItems,
  };
}

// --- Render Tray & Macro Copy Card ---
function renderTray() {
  const hasItems = state.tray.items.length > 0;
  document.getElementById("meal-result-card").hidden = !hasItems;
  document.getElementById("meal-items-card").hidden = !hasItems;
  renderMiniDaily();
  if (!hasItems) return;

  document.getElementById("meal-title-input").value = state.tray.title || "Work Lunch";
  document.getElementById("meal-type-select").value = state.tray.mealType || "Lunch";
  document.getElementById("meal-notes").textContent = state.tray.notes || "";

  const totals = sumMacros(state.tray.items);
  document.getElementById("tot-cal").textContent = fmtNum(totals.calories);
  document.getElementById("tot-pro").textContent = fmtNum(totals.protein_g, "g");
  document.getElementById("tot-carb").textContent = fmtNum(totals.total_carbs_g, "g");
  document.getElementById("tot-fat").textContent = fmtNum(totals.total_fat_g, "g");

  const details = [
    ["Saturated Fat", fmtNum(totals.saturated_fat_g, "g")],
    ["Trans Fat", fmtNum(totals.trans_fat_g, "g")],
    ["Cholesterol", fmtNum(totals.cholesterol_mg, "mg")],
    ["Sodium", fmtNum(totals.sodium_mg, "mg")],
    ["Dietary Fiber", fmtNum(totals.fiber_g, "g")],
    ["Total Sugars", fmtNum(totals.sugars_g, "g")],
    ["Added Sugars", fmtNum(totals.added_sugars_g, "g")],
    ["Allergens", totals.allergens?.length ? totals.allergens.join(", ") : "None listed"],
  ];
  document.getElementById("detailed-facts").innerHTML = details
    .map(([k, v]) => `<div class="fact-row"><span class="muted">${k}</span><strong>${escapeHtml(v)}</strong></div>`)
    .join("");

  const listEl = document.getElementById("meal-items-list");
  listEl.innerHTML = state.tray.items
    .map((item) => {
      const m = computeScaledMacros(item.base_macros, item.multiplier || 1);
      const badgeClass =
        item.source === "radish_label" ? "badge-ok" : item.source === "radish_cached" ? "badge-cached" : "badge-est";
      const badgeText =
        item.source === "radish_label" ? "Official Label" : item.source === "radish_cached" ? "Cached Label" : "Photo Estimate";
      return `
        <div class="item-card">
          <div class="item-top">
            <div>
              <div class="item-name">${escapeHtml(item.name)}</div>
              <div class="item-sub">${fmtNum(m.calories)} kcal · ${fmtNum(m.protein_g, "g")} P · ${fmtNum(m.total_carbs_g, "g")} C · ${fmtNum(m.total_fat_g, "g")} F${item.portion_note ? ` · ${escapeHtml(item.portion_note)}` : ""}</div>
              <span class="badge ${badgeClass}">${badgeText}</span>
              ${item.file_id ? `<button class="btn-link" style="margin-left:8px;font-size:0.7rem" data-view-label="${escapeHtml(item.file_id)}" data-view-title="${escapeHtml(item.matched_map_dish || item.name)}">View Label</button>` : ""}
            </div>
          </div>
          <div class="item-controls">
            <div class="stepper">
              <button data-step-id="${item.id}" data-step-delta="-0.25" aria-label="Decrease portion">−</button>
              <span>${Number(item.multiplier).toFixed(2).replace(/\.00$/, "")}x</span>
              <button data-step-id="${item.id}" data-step-delta="0.25" aria-label="Increase portion">+</button>
            </div>
            <button class="rm-btn" data-rm-id="${item.id}">Remove</button>
          </div>
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll("[data-step-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = state.tray.items.find((i) => i.id === btn.dataset.stepId);
      if (!item) return;
      item.multiplier = Math.max(0.25, Math.min(5, Math.round((item.multiplier + Number(btn.dataset.stepDelta)) * 100) / 100));
      saveJson(STORAGE_KEYS.tray, state.tray);
      renderTray();
    });
  });
  listEl.querySelectorAll("[data-rm-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.tray.items = state.tray.items.filter((i) => i.id !== btn.dataset.rmId);
      saveJson(STORAGE_KEYS.tray, state.tray);
      renderTray();
    });
  });
  listEl.querySelectorAll("[data-view-label]").forEach((btn) => {
    btn.addEventListener("click", () => openLabelModal(btn.dataset.viewTitle, btn.dataset.viewLabel));
  });
}

function copyMealSummary() {
  const totals = sumMacros(state.tray.items);
  const text = [
    `${state.tray.title} (${state.tray.mealType})`,
    `Calories: ${fmtNum(totals.calories)} kcal`,
    `Protein: ${fmtNum(totals.protein_g, "g")} | Carbs: ${fmtNum(totals.total_carbs_g, "g")} | Fat: ${fmtNum(totals.total_fat_g, "g")}`,
    `Fiber: ${fmtNum(totals.fiber_g, "g")} | Sugars: ${fmtNum(totals.sugars_g, "g")} | Sodium: ${fmtNum(totals.sodium_mg, "mg")}`,
  ].join("\n");
  copyText(text, "Copied meal summary");
}

function copyMealCsvRow() {
  const totals = sumMacros(state.tray.items);
  const now = new Date();
  const row = [
    todayKey(),
    now.toTimeString().slice(0, 5),
    state.tray.mealType,
    `"${(state.tray.title || "").replace(/"/g, '""')}"`,
    totals.calories ?? "",
    totals.protein_g ?? "",
    totals.total_carbs_g ?? "",
    totals.total_fat_g ?? "",
    totals.saturated_fat_g ?? "",
    totals.fiber_g ?? "",
    totals.sugars_g ?? "",
    totals.added_sugars_g ?? "",
    totals.sodium_mg ?? "",
    totals.cholesterol_mg ?? "",
  ].join(",");
  copyText(row, "Copied CSV row");
}

function logCurrentMeal() {
  if (!state.tray.items.length) return;
  const totals = sumMacros(state.tray.items);
  const now = new Date();
  state.logs.unshift({
    id: crypto.randomUUID(),
    date: todayKey(),
    time: now.toTimeString().slice(0, 5),
    title: state.tray.title || "Work Lunch",
    mealType: state.tray.mealType || "Lunch",
    items: structuredClone(state.tray.items),
    totals,
  });
  saveJson(STORAGE_KEYS.logs, state.logs);
  renderMiniDaily();
  renderLogTab();
  showToast("Logged to Today");
}

// --- Menu & Catalog Tab ---
function renderMenuTab() {
  const menu = state.todayMenu;
  const meta = document.getElementById("menu-meta");
  const chipsEl = document.getElementById("station-chips");
  const listEl = document.getElementById("today-menu-list");

  const items = menu?.items || [];
  if (!items.length) {
    meta.textContent = menu?.status === "error"
      ? `Menu fetch error (${menu.error || "offline"})`
      : "No cached today.json menu yet — tap Refresh when connected or search all 476 dishes below.";
    chipsEl.innerHTML = "";
    listEl.innerHTML = "";
  } else {
    const s = menu.summary || {};
    const srcLabel = menu.map_source === "live" ? "Live menu & map" : menu.map_source === "seed_fallback" ? "Live menu (seed map fallback)" : "Menu";
    let updatedStr = "";
    if (menu.generated_at) {
      const dt = new Date(menu.generated_at);
      if (!Number.isNaN(dt.getTime())) {
        updatedStr = ` · updated ${dt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`;
      }
    }
    meta.textContent = `${menu.date} · ${srcLabel}${updatedStr} · ${s.parsed || 0} parsed, ${s.needs_auth || 0} needs auth, ${s.unmapped_dish || 0} unmapped`;
    const stations = ["ALL", ...new Set(items.map((i) => i.station || i.slot || "LUNCH"))];
    chipsEl.innerHTML = stations
      .map((st) => `<button class="filter-chip ${st === state.selectedStation ? "active" : ""}" data-station="${escapeHtml(st)}">${escapeHtml(st)}</button>`)
      .join("");
    chipsEl.querySelectorAll("[data-station]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedStation = btn.dataset.station;
        renderMenuTab();
      });
    });

    const filtered = state.selectedStation === "ALL"
      ? items
      : items.filter((i) => (i.station || i.slot || "LUNCH") === state.selectedStation);

    listEl.innerHTML = filtered
      .map((item) => {
        const badgeClass =
          item.status === "ok" ? "badge-ok" : item.status === "cached" ? "badge-cached" : item.status === "needs_auth" ? "badge-auth" : "badge-est";
        const macroLine = item.macros
          ? `${fmtNum(item.macros.calories)} kcal · ${fmtNum(item.macros.protein_g, "g")} P · ${fmtNum(item.macros.total_carbs_g, "g")} C · ${fmtNum(item.macros.total_fat_g, "g")} F`
          : escapeHtml(item.status_detail || item.status);
        return `
          <div class="catalog-row">
            <div class="catalog-info">
              <div class="catalog-title">${escapeHtml(item.dish_name)}</div>
              <div class="item-sub">${macroLine}</div>
              <span class="badge ${badgeClass}">${escapeHtml(item.status)}</span>
            </div>
            <div class="catalog-actions">
              ${item.file_id ? `<button class="btn btn-ghost btn-sm" data-view-label="${escapeHtml(item.file_id)}" data-view-title="${escapeHtml(item.dish_name)}">Label</button>` : ""}
              ${item.macros ? `<button class="btn btn-primary btn-sm" data-add-today="${escapeHtml(item.dish_name)}">+ Add</button>` : ""}
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll("[data-view-label]").forEach((btn) => {
      btn.addEventListener("click", () => openLabelModal(btn.dataset.viewTitle, btn.dataset.viewLabel));
    });
    listEl.querySelectorAll("[data-add-today]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const found = items.find((i) => i.dish_name === btn.dataset.addToday);
        if (!found || !found.macros) return;
        state.tray.items.push({
          id: crypto.randomUUID(),
          name: found.dish_name,
          portion_note: found.macros.serving_size || "1 serving",
          multiplier: 1,
          source: found.status === "cached" ? "radish_cached" : "radish_label",
          matched_map_dish: found.matched_name || found.dish_name,
          file_id: found.file_id,
          base_macros: structuredClone(found.macros),
        });
        saveJson(STORAGE_KEYS.tray, state.tray);
        renderTray();
        showToast(`Added ${found.dish_name}`);
      });
    });
  }

  renderCatalogList();
}

function renderCatalogList() {
  const q = normalizeDish(document.getElementById("catalog-search").value || "");
  const entries = Object.entries(state.catalog);
  const hits = q
    ? entries.filter(([name]) => normalizeDish(name).includes(q)).slice(0, 40)
    : entries.slice(0, 25);

  const el = document.getElementById("catalog-results");
  if (!hits.length) {
    el.innerHTML = `<p class="muted">No matching dishes found.</p>`;
    return;
  }
  el.innerHTML = hits
    .map(
      ([name, fid]) => `
        <div class="catalog-row">
          <div class="catalog-info">
            <div class="catalog-title">${escapeHtml(name)}</div>
            <div class="item-sub">Drive ID: ${escapeHtml(fid.slice(0, 12))}…</div>
          </div>
          <div class="catalog-actions">
            <button class="btn btn-ghost btn-sm" data-cat-view="${escapeHtml(fid)}" data-cat-name="${escapeHtml(name)}">Label</button>
          </div>
        </div>
      `
    )
    .join("");
  el.querySelectorAll("[data-cat-view]").forEach((btn) => {
    btn.addEventListener("click", () => openLabelModal(btn.dataset.catName, btn.dataset.catView));
  });
}

async function refreshMenu() {
  if (!state.backendAvailable) {
    await Promise.all([loadTodayMenu(), loadCatalog()]);
    renderMenuTab();
    showToast("Reloaded latest menu & map");
    return;
  }
  const btn = document.getElementById("btn-refresh-menu");
  btn.disabled = true;
  btn.textContent = "Syncing…";
  try {
    const headers = {};
    if (state.settings.apiKey) headers["X-Gemini-Key"] = state.settings.apiKey;
    const res = await fetch(`${apiBase()}/api/refresh?use_cache=false`, {
      method: "POST",
      headers,
      cache: "no-store",
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    state.todayMenu = await res.json();
    await loadCatalog();
    renderMenuTab();
    showToast(state.todayMenu.map_source === "live" ? "Live menu & map synced!" : "Menu synced (map fallback)");
  } catch (err) {
    showToast("Refresh failed");
  } finally {
    btn.disabled = false;
    btn.textContent = "Refresh";
  }
}

// --- Log & Export Tab ---
function getTodayLogs() {
  const today = todayKey();
  return state.logs.filter((entry) => entry.date === today);
}

function getTodayTotals() {
  const todays = getTodayLogs();
  const out = { calories: 0, protein_g: 0, total_carbs_g: 0, total_fat_g: 0, sodium_mg: 0, fiber_g: 0, sugars_g: 0 };
  for (const log of todays) {
    for (const k of Object.keys(out)) {
      out[k] += Number(log.totals?.[k] || 0);
    }
  }
  for (const k of Object.keys(out)) out[k] = Math.round(out[k] * 10) / 10;
  return out;
}

function renderMiniDaily() {
  const totals = getTodayTotals();
  document.getElementById("mini-cal").textContent = fmtNum(totals.calories);
  document.getElementById("mini-cal-goal").textContent = state.settings.goals.calories;
  document.getElementById("mini-pro").textContent = fmtNum(totals.protein_g);
  document.getElementById("mini-carb").textContent = fmtNum(totals.total_carbs_g);
  document.getElementById("mini-fat").textContent = fmtNum(totals.total_fat_g);
}

function renderLogTab() {
  document.getElementById("log-date-label").textContent = todayKey();
  const totals = getTodayTotals();
  const goals = state.settings.goals;

  const bars = [
    ["Calories", totals.calories, goals.calories, "kcal", "#5CD698"],
    ["Protein", totals.protein_g, goals.protein_g, "g", "#5BB8FF"],
    ["Carbs", totals.total_carbs_g, goals.total_carbs_g, "g", "#F6B94E"],
    ["Fat", totals.total_fat_g, goals.total_fat_g, "g", "#FF6B81"],
  ];
  document.getElementById("progress-bars").innerHTML = bars
    .map(([label, val, goal, unit, color]) => {
      const pct = Math.min(100, Math.round((val / Math.max(1, goal)) * 100));
      return `
        <div>
          <div class="pbar-head"><span>${label}</span><span><strong>${fmtNum(val)}</strong> / ${goal} ${unit}</span></div>
          <div class="pbar-track"><div class="pbar-fill" style="width:${pct}%;background:${color}"></div></div>
        </div>
      `;
    })
    .join("");

  const todays = getTodayLogs();
  const listEl = document.getElementById("logged-meals-list");
  if (!todays.length) {
    listEl.innerHTML = `<p class="muted">No meals logged today yet. Snap your lunch plate to start!</p>`;
    return;
  }
  listEl.innerHTML = todays
    .map(
      (entry) => `
        <div class="item-card">
          <div class="item-top">
            <div>
              <div class="item-name">${escapeHtml(entry.title)} <span class="muted">· ${escapeHtml(entry.mealType)} · ${escapeHtml(entry.time)}</span></div>
              <div class="item-sub">${fmtNum(entry.totals?.calories)} kcal · ${fmtNum(entry.totals?.protein_g, "g")} P · ${fmtNum(entry.totals?.total_carbs_g, "g")} C · ${fmtNum(entry.totals?.total_fat_g, "g")} F</div>
            </div>
            <button class="rm-btn" data-del-log="${entry.id}">Delete</button>
          </div>
        </div>
      `
    )
    .join("");
  listEl.querySelectorAll("[data-del-log]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.logs = state.logs.filter((l) => l.id !== btn.dataset.delLog);
      saveJson(STORAGE_KEYS.logs, state.logs);
      renderLogTab();
      renderMiniDaily();
    });
  });
}

function copyDayTotals() {
  const t = getTodayTotals();
  copyText(
    `Daily Total (${todayKey()}): ${fmtNum(t.calories)} kcal | ${fmtNum(t.protein_g, "g")} P | ${fmtNum(t.total_carbs_g, "g")} C | ${fmtNum(t.total_fat_g, "g")} F | ${fmtNum(t.sodium_mg, "mg")} Na`,
    "Copied today’s totals"
  );
}

function exportCsv() {
  const header = "date,time,meal_type,title,calories_kcal,protein_g,total_carbs_g,total_fat_g,saturated_fat_g,fiber_g,sugars_g,added_sugars_g,sodium_mg,cholesterol_mg";
  const rows = state.logs.map((l) => {
    const t = l.totals || {};
    return [
      l.date, l.time, l.mealType, `"${(l.title || "").replace(/"/g, '""')}"`,
      t.calories ?? "", t.protein_g ?? "", t.total_carbs_g ?? "", t.total_fat_g ?? "",
      t.saturated_fat_g ?? "", t.fiber_g ?? "", t.sugars_g ?? "", t.added_sugars_g ?? "",
      t.sodium_mg ?? "", t.cholesterol_mg ?? "",
    ].join(",");
  });
  downloadBlob([header, ...rows].join("\n"), `radish-macros-${todayKey()}.csv`, "text/csv;charset=utf-8");
}

function exportJson() {
  downloadBlob(JSON.stringify(state.logs, null, 2), `radish-macros-${todayKey()}.json`, "application/json");
}

function downloadBlob(content, filename, mime) {
  const blob = new Blob([content], { type: mime });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}

// --- Settings ---
function hydrateSettingsForm() {
  document.getElementById("setting-api-key").value = state.settings.apiKey || "";
  document.getElementById("setting-model").value = state.settings.model || "gemini-3.5-flash-lite";
  document.getElementById("setting-backend-url").value = state.settings.backendUrl || "";
  document.getElementById("goal-cal").value = state.settings.goals.calories;
  document.getElementById("goal-pro").value = state.settings.goals.protein_g;
  document.getElementById("goal-carb").value = state.settings.goals.total_carbs_g;
  document.getElementById("goal-fat").value = state.settings.goals.total_fat_g;
}

async function saveSettings() {
  state.settings = {
    apiKey: (document.getElementById("setting-api-key").value || "").trim(),
    model: document.getElementById("setting-model").value,
    backendUrl: (document.getElementById("setting-backend-url").value || "").trim(),
    goals: {
      calories: Number(document.getElementById("goal-cal").value) || 2000,
      protein_g: Number(document.getElementById("goal-pro").value) || 150,
      total_carbs_g: Number(document.getElementById("goal-carb").value) || 200,
      total_fat_g: Number(document.getElementById("goal-fat").value) || 65,
    },
  };
  saveJson(STORAGE_KEYS.settings, state.settings);
  await detectBackend();
  updateApiBanner();
  renderMiniDaily();
  renderLogTab();
  showToast("Settings saved");
}

// --- Label Modal ---
function openLabelModal(title, fileId) {
  document.getElementById("modal-dish-title").textContent = title;
  const imgSrc = state.backendAvailable
    ? `${apiBase()}/api/image/${encodeURIComponent(fileId)}?use_cache=false&_=${Date.now()}`
    : driveUrl(fileId);
  const direct = driveUrl(fileId);
  document.getElementById("modal-body").innerHTML = `
    <p class="muted small-note" style="margin-bottom:10px">
      Official Radish label PNG. If it fails to load, Google Drive requires sign-in in your browser:
      <a href="${direct}" target="_blank" rel="noopener" style="color:var(--mint)">Open in Drive &nearr;</a>
    </p>
    <img src="${imgSrc}" alt="${escapeHtml(title)} nutrition facts" onerror="this.replaceWith(Object.assign(document.createElement('p'),{className:'inline-notice',textContent:'Google Drive blocked direct image preview (needs_auth). Tap Open in Drive above while signed in.'}))" />
  `;
  document.getElementById("label-modal").hidden = false;
}

function closeModal() {
  document.getElementById("label-modal").hidden = true;
}

init();
