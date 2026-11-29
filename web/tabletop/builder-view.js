/**
 * Plain-DOM Custom Party & Encounter Builder and Short Rest Intermission UI
 * for `bin/srd-web` (M6.4, ADR 0001 strict CSP).
 *
 * Zero HTML parsing, zero inline CSS attributes, zero storage or external URLs.
 */

import { badge, createBoard, el, notice, svgEl, terrainLegendItems } from "../lib/board-view.js";
import {
  ABILITY_KEYS,
  ALLOWED_DRIVERS,
  DEFAULT_MAX_ROUNDS,
  MAX_MAX_ROUNDS,
  MAX_PERSONA_NOTE_CHARS,
  MIN_MAX_ROUNDS,
  POINT_BUY_BUDGET,
  REACTION_POLICIES,
  REACTION_POLICY_LABELS,
  STANDARD_ARRAY,
  abilityScoreDisplay,
  addPartyMember,
  addPcWeapon,
  adjustPointBuyScore,
  adjustRoomMonster,
  applyPcBackground,
  applyPcBackgroundAsi,
  applyPcFightingStyle,
  applyPcSpecies,
  applyPcSubclass,
  assignStandardArrayScore,
  buildLaunchPayload,
  builderStateFromDraft,
  catalogLlmProfiles,
  catalogPersonas,
  computeLocalBudget,
  createBuilderState,
  driverChoices,
  driverLabel,
  effectiveRoomMaxRounds,
  exportFilename,
  isClassProficientWithArmor,
  isClassProficientWithShield,
  isClassProficientWithWeapon,
  monsterQueryString,
  pcClassOptions,
  personaLabel,
  pointBuyBudgetLabel,
  pointBuySpent,
  removePartyMember,
  removePcWeapon,
  roomCombatantCount,
  roomEnemyCount,
  setBuilderMode,
  setDefaultMaxRounds,
  setPcAbilityMethod,
  setPcAgent,
  setPcPersona,
  setRoomMaxRounds,
  togglePcMastery,
  togglePcSpell,
  restHpPreview,
  restRowModel,
  validateImportedJsonText,
  validateShortRestPlan,
} from "./builder-model.js";

const CR_OPTIONS = ["", "0", "0.125", "0.25", "0.5", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "12", "15", "20", "30"];

/**
 * Mount the 4-panel Custom Builder inside `container`.
 */
export async function mountBuilderView(container, { api, onLaunched, onError, initialDraft = null, exportBuild = null }) {
  container.replaceChildren(el("p", { class: "hint pad", text: "Loading 5e 2024 (SRD 5.2) builder catalog…" }));
  const catRes = await api("GET", "/api/builder/catalog");
  if (!catRes || !catRes.body) return;
  const catalog = catRes.body;

  let draft = initialDraft;
  if (!draft) {
    const stateRes = await api("GET", "/api/builder/state");
    if (stateRes && stateRes.body && stateRes.body.has_draft && stateRes.body.builder_state) {
      draft = stateRes.body.builder_state;
    }
  }
  const hydrated = draft ? builderStateFromDraft(draft, catalog) : null;
  let bstate = hydrated && hydrated.ok ? hydrated.state : createBuilderState(catalog);
  let filters = { q: "", cr_min: "", cr_max: "", type: "", coverage: "all", limit: 20, offset: 0 };
  let monsterPage = { total: 0, offset: 0, limit: 20, items: [] };
  let expandedPc = -1;
  let launching = false;
  let exporting = false;
  let importing = false;
  let localNotice = null;

  const root = el("div", { class: "bld-root" });
  const toolbar = el("div", { class: "panel pad rp-row bld-toolbar" });
  const msgBox = el("div", { class: "bld-msg", "aria-live": "polite" });
  const partyPanel = el("section", { class: "panel pad bld-panel" });
  const mapPanel = el("section", { class: "panel pad bld-panel" });
  const monsterPanel = el("section", { class: "panel pad bld-panel" });
  const settingsPanel = el("section", { class: "panel pad bld-panel" });
  root.append(toolbar, msgBox, el("div", { class: "bld-grid" }, [partyPanel, mapPanel, monsterPanel, settingsPanel]));
  container.replaceChildren(root);

  function setMsg(kind, title, lines = []) {
    localNotice = kind ? { kind, title, lines } : null;
    if (!localNotice) msgBox.replaceChildren();
    else msgBox.replaceChildren(notice(localNotice.kind, localNotice.title, localNotice.lines));
  }

  function paintToolbar() {
    const fileInput = el("input", {
      type: "file",
      accept: ".json,application/json",
      "aria-label": "Import scenario or dungeon JSON file",
    });
    fileInput.hidden = true;
    fileInput.addEventListener("change", async () => {
      const file = fileInput.files && fileInput.files[0];
      fileInput.value = "";
      if (!file || importing || launching) return;
      importing = true;
      paintToolbar();
      let text = "";
      try {
        text = await file.text();
      } catch {
        importing = false;
        setMsg("err", "Could not read the selected file.");
        paintToolbar();
        return;
      }
      const checked = validateImportedJsonText(text);
      if (!checked.ok) {
        importing = false;
        setMsg("err", "Import refused:", [checked.error]);
        paintToolbar();
        return;
      }
      const res = await api("POST", "/api/builder/import", checked.data);
      importing = false;
      if (res && res.body && res.body.ok && res.body.builder_state) {
        const next = builderStateFromDraft(res.body.builder_state, catalog);
        if (!next.ok) {
          setMsg("err", "Import failed:", [next.error]);
        } else {
          bstate = next.state;
          expandedPc = -1;
          setMsg("info", `Imported "${bstate.name}" (${bstate.mode === "dungeon" ? "3-room dungeon" : "single encounter"}).`);
          paintAll();
          bstate.party.forEach((p, i) => {
            if (!p.validation) validatePcAt(i);
          });
          return;
        }
      }
      paintToolbar();
    });

    const importBtn = el("button", {
      type: "button",
      class: "btn",
      text: importing ? "Importing…" : "Import JSON",
    });
    importBtn.disabled = importing || launching;
    importBtn.addEventListener("click", () => fileInput.click());

    const exportBtn = el("button", {
      type: "button",
      class: "btn",
      text: exporting ? "Exporting…" : "Export JSON",
    });
    exportBtn.disabled = exporting || launching || !exportBuild;
    exportBtn.addEventListener("click", async () => {
      const built = buildLaunchPayload(bstate);
      if (!built.ok) {
        setMsg("warn", "Fix builder issues before exporting:", built.errors);
        return;
      }
      if (!exportBuild) return;
      exporting = true;
      setMsg(null);
      paintToolbar();
      const out = await exportBuild(built.payload, exportFilename(bstate.name, bstate.mode));
      exporting = false;
      if (out && out.ok) {
        setMsg("info", `Exported ${out.filename}`, ["Re-run via ./bin/srd-web or ./bin/srd-arena, or import back here anytime."]);
      }
      paintToolbar();
    });

    const hint = el("span", {
      class: "hint",
      text: "Save or load a ScenarioSpec / DungeonSpec JSON (re-runnable via bin/srd-web or bin/srd-arena).",
    });
    toolbar.replaceChildren(importBtn, exportBtn, fileInput, hint);
  }

  async function validatePcAt(idx) {
    const pc = bstate.party[idx];
    if (!pc) return;
    const res = await api("POST", "/api/builder/validate-pc", { spec: pc.spec });
    if (res && res.body && bstate.party[idx] && bstate.party[idx].id === pc.id) {
      bstate.party[idx].validation = res.body;
      paintParty();
    }
  }

  async function fetchMonsters() {
    const qs = monsterQueryString(filters);
    const res = await api("GET", `/api/builder/monsters?${qs}`);
    if (res && res.body) {
      monsterPage = res.body;
      paintMonsters();
    }
  }

  function findMapDef(presetId) {
    return (catalog.maps || []).find((m) => m.id === presetId) || null;
  }

  function paintAll() {
    paintToolbar();
    paintParty();
    paintMap();
    paintMonsters();
    paintSettings();
  }

  // ---- Panel 1: Party Roster (1-6 PCs, L1-10) ------------------------------

  function paintParty() {
    const limits = bstate.limits;
    const head = el("div", { class: "bld-head" }, [
      el("h2", { class: "sec-h", text: `1. Party Roster (${bstate.party.length} / ${limits.max_party_size})` }),
    ]);

    const addBar = el("div", { class: "rp-row bld-addbar" });
    const corePresets = (catalog.presets || []).filter((p) => p.core);
    for (const p of corePresets) {
      const btn = el("button", { type: "button", class: "btn", text: `+ ${p.label.split(" (")[0]}` });
      btn.disabled = bstate.party.length >= limits.max_party_size;
      btn.addEventListener("click", () => {
        const res = addPartyMember(bstate, p, 5);
        if (!res.ok) {
          setMsg("warn", res.error);
          return;
        }
        setMsg(null);
        bstate = res.state;
        paintAll();
        validatePcAt(bstate.party.length - 1);
      });
      addBar.append(btn);
    }

    const otherPresets = (catalog.presets || []).filter((p) => !p.core);
    if (otherPresets.length) {
      const sel = el("select", { class: "bld-select", "aria-label": "Add another SRD class" }, [
        el("option", { value: "", text: "+ Other Class…" }),
        ...otherPresets.map((p) => el("option", { value: p.id, text: p.label })),
      ]);
      sel.disabled = bstate.party.length >= limits.max_party_size;
      sel.addEventListener("change", () => {
        const chosen = otherPresets.find((p) => p.id === sel.value);
        sel.value = "";
        if (!chosen) return;
        const res = addPartyMember(bstate, chosen, 5);
        if (!res.ok) {
          setMsg("warn", res.error);
          return;
        }
        setMsg(null);
        bstate = res.state;
        paintAll();
        validatePcAt(bstate.party.length - 1);
      });
      addBar.append(sel);
    }

    const list = el("div", { class: "bld-pc-list" });
    bstate.party.forEach((pc, idx) => {
      const v = pc.validation;
      const sb = v && v.statblock_summary;
      const lvlSel = el("select", { class: "bld-select bld-lvl", "aria-label": `${pc.spec.name} level` });
      for (let l = limits.min_pc_level; l <= limits.max_pc_level; l++) {
        const opt = el("option", { value: String(l), text: `L${l}` });
        if (Number(pc.spec.level) === l) opt.selected = true;
        lvlSel.append(opt);
      }
      lvlSel.addEventListener("change", () => {
        const lvl = Number(lvlSel.value);
        const preset = (catalog.presets || []).find((p) => p.id === pc.archetype);
        if (preset && preset.specs_by_level && preset.specs_by_level[String(lvl)]) {
          const prevName = pc.spec.name;
          pc.spec = JSON.parse(JSON.stringify(preset.specs_by_level[String(lvl)]));
          pc.spec.name = prevName;
        } else {
          pc.spec.level = lvl;
        }
        pc.validation = null;
        paintAll();
        validatePcAt(idx);
      });

      const editBtn = el("button", { type: "button", class: "btn ghost", text: expandedPc === idx ? "Hide" : "Customize" });
      editBtn.addEventListener("click", () => {
        expandedPc = expandedPc === idx ? -1 : idx;
        paintParty();
      });

      const dupBtn = el("button", { type: "button", class: "btn ghost", text: "Duplicate" });
      dupBtn.disabled = bstate.party.length >= limits.max_party_size;
      dupBtn.addEventListener("click", () => {
        const preset = (catalog.presets || []).find((p) => p.id === pc.archetype);
        const res = addPartyMember(bstate, preset, pc.spec.level);
        if (!res.ok) {
          setMsg("warn", res.error);
          return;
        }
        bstate = res.state;
        paintAll();
        validatePcAt(bstate.party.length - 1);
      });

      const remBtn = el("button", { type: "button", class: "btn ghost", text: "Remove" });
      remBtn.disabled = bstate.party.length <= limits.min_party_size;
      remBtn.addEventListener("click", () => {
        const res = removePartyMember(bstate, idx);
        if (!res.ok) {
          setMsg("warn", res.error);
          return;
        }
        if (expandedPc === idx) expandedPc = -1;
        bstate = res.state;
        paintAll();
      });

      const summaryNode = sb
        ? el("div", { class: "rp-tags" }, [
            badge(`HP ${sb.hp_max}`, "fx"),
            badge(`AC ${sb.ac}`, "on"),
            badge(`Init ${sb.initiative >= 0 ? "+" : ""}${sb.initiative}`, "fx"),
            ...(sb.spell_save_dc ? [badge(`DC ${sb.spell_save_dc}`, "conc")] : []),
          ])
        : v && !v.valid
          ? el("p", { class: "hint tt-retry", text: (v.errors && v.errors[0] ? v.errors[0].message : "Invalid PC spec") })
          : el("p", { class: "hint", text: "Validating…" });

      const subInfo = (catalog.character_options?.subclasses || []).find((s) => s.slug === pc.spec.subclass);
      const subBadge = subInfo ? badge(`${subInfo.name} (${subInfo.coverage})`, subInfo.coverage === "partial" ? "on" : "fx") : null;
      const seatBadges = [];
      if (pc.agent && pc.agent !== "inherit") {
        seatBadges.push(badge(`AI: ${driverLabel(pc.agent, bstate)}`, pc.agent.startsWith("llm:") ? "on" : "fx"));
      }
      if (pc.persona) {
        seatBadges.push(badge(personaLabel(pc.persona, bstate), "conc"));
      }

      const card = el("div", { class: "bld-pc-card" }, [
        el("div", { class: "bld-pc-top" }, [
          el("div", {}, [
            el("b", { text: pc.spec.name || pc.id }),
            el("span", { class: "hint", text: ` · ${pc.spec.class} ` }),
            ...(subBadge ? [subBadge] : []),
            ...seatBadges,
          ]),
          el("div", { class: "rp-row" }, [lvlSel, editBtn, dupBtn, remBtn]),
        ]),
        summaryNode,
      ]);

      if (expandedPc === idx) {
        card.append(buildPcDrawer(pc, idx));
      }
      list.append(card);
    });

    partyPanel.replaceChildren(head, addBar, list);
  }

  function buildPcDrawer(pc, idx) {
    const opts = catalog.character_options || {};
    const clsOpts = pcClassOptions(pc.spec, catalog);
    const commitPc = (nextSpec, { refreshSettings = false } = {}) => {
      pc.spec = nextSpec;
      pc.validation = null;
      paintParty();
      if (refreshSettings) paintSettings();
      validatePcAt(idx);
    };

    const nameIn = el("input", { type: "text", class: "tt-text", value: pc.spec.name || "", "aria-label": "PC Name" });
    nameIn.addEventListener("change", () => {
      const next = JSON.parse(JSON.stringify(pc.spec));
      next.name = nameIn.value.trim() || pc.id;
      commitPc(next, { refreshSettings: true });
    });

    // ---- Species & Subspecies (+ Extra Origin Feat for Human/Versatile) ----
    const speciesList = opts.species || [];
    const curSpecies = speciesList.find((s) => s.slug === pc.spec.species) || null;
    const speciesSel = el(
      "select",
      { class: "bld-select", "aria-label": "Species" },
      speciesList.map((sp) => {
        const opt = el("option", { value: sp.slug, text: sp.name });
        if (pc.spec.species === sp.slug) opt.selected = true;
        return opt;
      }),
    );
    speciesSel.addEventListener("change", () => {
      commitPc(applyPcSpecies(pc.spec, speciesSel.value, null, catalog));
    });

    const subNodes = [];
    const sizeOptions = Array.isArray(curSpecies?.size_options) ? curSpecies.size_options : [];
    if (sizeOptions.length > 1) {
      const sizeSel = el(
        "select",
        { class: "bld-select", "aria-label": "PC Size" },
        sizeOptions.map((sz) => {
          const opt = el("option", { value: sz, text: sz });
          if (String(pc.spec.size || "").toLowerCase() === sz.toLowerCase()) opt.selected = true;
          return opt;
        }),
      );
      sizeSel.addEventListener("change", () => {
        commitPc(applyPcSpecies(pc.spec, pc.spec.species, pc.spec.subspecies, catalog, sizeSel.value));
      });
      subNodes.push(el("label", { class: "bld-field" }, [el("span", { text: "Size" }), sizeSel]));
    }
    const subs = Array.isArray(curSpecies?.subspecies) ? curSpecies.subspecies : [];
    if (subs.length) {
      const subSel = el(
        "select",
        { class: "bld-select", "aria-label": "Subspecies" },
        subs.map((s) => {
          const opt = el("option", { value: s, text: s.replaceAll("-", " ") });
          if (pc.spec.subspecies === s) opt.selected = true;
          return opt;
        }),
      );
      subSel.addEventListener("change", () => {
        commitPc(applyPcSpecies(pc.spec, pc.spec.species, subSel.value, catalog));
      });
      subNodes.push(el("label", { class: "bld-field" }, [el("span", { text: "Lineage / Subspecies" }), subSel]));
    }
    if (curSpecies && curSpecies.extra_origin_feat) {
      const extraFeats = (opts.origin_feats || []).filter((f) => f.slug !== pc.spec.origin_feat);
      const extraSel = el("select", { class: "bld-select", "aria-label": "Human extra origin feat" }, [
        el("option", { value: "", text: "None" }),
        ...extraFeats.map((f) => {
          const opt = el("option", { value: f.slug, text: f.name });
          if (pc.spec.extra_origin_feat === f.slug) opt.selected = true;
          return opt;
        }),
      ]);
      extraSel.addEventListener("change", () => {
        const next = JSON.parse(JSON.stringify(pc.spec));
        if (extraSel.value) next.extra_origin_feat = extraSel.value;
        else delete next.extra_origin_feat;
        commitPc(next);
      });
      subNodes.push(el("label", { class: "bld-field" }, [el("span", { text: "Versatile Origin Feat" }), extraSel]));
    }

    // ---- Background + Origin Feat / ASI Preview & Picker ----
    const bgList = opts.backgrounds || [];
    const curBg = bgList.find((b) => b.slug === pc.spec.background) || null;
    const bgSel = el(
      "select",
      { class: "bld-select", "aria-label": "Background" },
      bgList.map((bg) => {
        const opt = el("option", { value: bg.slug, text: bg.name });
        if (pc.spec.background === bg.slug) opt.selected = true;
        return opt;
      }),
    );
    bgSel.addEventListener("change", () => {
      commitPc(applyPcBackground(pc.spec, bgSel.value, catalog));
    });

    const bgAsi = pc.spec.background_asi || {};
    const bgAllowed = Array.isArray(curBg?.ability_scores) ? curBg.ability_scores : [];
    const bgAsiEntries = Object.entries(bgAsi).map(([ab, inc]) => `+${inc} ${ab.toUpperCase()}`);
    const originFeatInfo = (opts.origin_feats || []).find((f) => f.slug === pc.spec.origin_feat);
    const bgPreview = el("p", {
      class: "hint",
      text: `Origin Feat: ${originFeatInfo ? originFeatInfo.name : pc.spec.origin_feat || "—"} · Background ASI: ${bgAsiEntries.join(", ") || "—"}`,
    });

    const bgAsiControls = [];
    if (bgAllowed.length >= 2) {
      const isTriple = Object.values(bgAsi).length === 3;
      const asiModeSel = el("select", { class: "bld-select", "aria-label": "Background ASI split" }, [
        el("option", { value: "2-1", text: "+2 / +1" }),
        ...(bgAllowed.length >= 3 ? [el("option", { value: "1-1-1", text: "+1 / +1 / +1" })] : []),
      ]);
      asiModeSel.value = isTriple ? "1-1-1" : "2-1";
      const curPrimary = Object.entries(bgAsi).find(([, v]) => v === 2)?.[0] || bgAllowed[0];
      const curSecondary = Object.entries(bgAsi).find(([k, v]) => v === 1 && k !== curPrimary)?.[0] || bgAllowed.find((a) => a !== curPrimary) || bgAllowed[1];
      const primSel = el(
        "select",
        { class: "bld-select", "aria-label": "Background +2 ability" },
        bgAllowed.map((ab) => {
          const opt = el("option", { value: ab, text: `+2 ${ab.toUpperCase()}` });
          if (curPrimary === ab) opt.selected = true;
          return opt;
        }),
      );
      const secSel = el(
        "select",
        { class: "bld-select", "aria-label": "Background +1 ability" },
        bgAllowed.map((ab) => {
          const opt = el("option", { value: ab, text: `+1 ${ab.toUpperCase()}` });
          if (curSecondary === ab) opt.selected = true;
          return opt;
        }),
      );
      primSel.disabled = isTriple;
      secSel.disabled = isTriple;
      const updateBgAsi = () => {
        commitPc(applyPcBackgroundAsi(pc.spec, asiModeSel.value, primSel.value, secSel.value, bgAllowed));
      };
      asiModeSel.addEventListener("change", updateBgAsi);
      primSel.addEventListener("change", updateBgAsi);
      secSel.addEventListener("change", updateBgAsi);
      bgAsiControls.push(el("div", { class: "rp-row bld-subrow" }, [el("span", { class: "hint", text: "ASI:" }), asiModeSel, primSel, secSel]));
    }

    // ---- Subclass (L3+) & Fighting Style ----
    const classOptionNodes = [];
    if (Number(pc.spec.level) >= 3 && clsOpts.subclasses.length) {
      const subSel = el(
        "select",
        { class: "bld-select", "aria-label": "Subclass" },
        clsOpts.subclasses.map((s) => {
          const opt = el("option", { value: s.slug, text: `${s.name} (${s.coverage})` });
          if (pc.spec.subclass === s.slug) opt.selected = true;
          return opt;
        }),
      );
      subSel.addEventListener("change", () => commitPc(applyPcSubclass(pc.spec, subSel.value)));
      classOptionNodes.push(el("label", { class: "bld-field" }, [el("span", { text: "Subclass (L3+)" }), subSel]));
    }
    if (clsOpts.canPickFightingStyle) {
      const fsSel = el("select", { class: "bld-select", "aria-label": "Fighting Style" }, [
        el("option", { value: "", text: "None" }),
        ...clsOpts.fightingStyles.map((f) => {
          const opt = el("option", { value: f.slug, text: f.name });
          if (pc.spec.fighting_style === f.slug) opt.selected = true;
          return opt;
        }),
      ]);
      fsSel.addEventListener("change", () => commitPc(applyPcFightingStyle(pc.spec, fsSel.value)));
      classOptionNodes.push(el("label", { class: "bld-field" }, [el("span", { text: "Fighting Style" }), fsSel]));
    }

    // ---- Armor & Shield ----
    const armors = opts.armors || [];
    const armorSel = el("select", { class: "bld-select", "aria-label": "Armor" }, [
      el("option", { value: "", text: "No armor" }),
      ...armors.map((a) => {
        const prof = isClassProficientWithArmor(clsOpts.classInfo, a.armor_category);
        const acText = a.dex_bonus ? (a.max_bonus ? `AC ${a.ac_base}+DEX(max ${a.max_bonus})` : `AC ${a.ac_base}+DEX`) : `AC ${a.ac_base}`;
        const label = `${a.name} (${a.armor_category} · ${acText}${prof ? "" : " · not prof"})`;
        const opt = el("option", { value: a.slug, text: label });
        if (pc.spec.equipment && pc.spec.equipment.armor === a.slug) opt.selected = true;
        return opt;
      }),
    ]);
    armorSel.addEventListener("change", () => {
      const next = JSON.parse(JSON.stringify(pc.spec));
      next.equipment = next.equipment || { armor: null, shield: false, weapons: [] };
      next.equipment.armor = armorSel.value || null;
      commitPc(next);
    });

    const shieldProf = isClassProficientWithShield(clsOpts.classInfo);
    const shieldChk = el("input", { type: "checkbox" });
    shieldChk.checked = Boolean(pc.spec.equipment && pc.spec.equipment.shield);
    shieldChk.addEventListener("change", () => {
      const next = JSON.parse(JSON.stringify(pc.spec));
      next.equipment = next.equipment || { armor: null, shield: false, weapons: [] };
      next.equipment.shield = shieldChk.checked;
      commitPc(next);
    });

    // ---- Weapon Loadout & Masteries ----
    const allWeapons = opts.weapons || [];
    const weaponBySlug = new Map(allWeapons.map((w) => [w.slug, w]));
    const equippedWeapons = Array.isArray(pc.spec.equipment?.weapons) ? pc.spec.equipment.weapons : [];
    const equippedMasteries = Array.isArray(pc.spec.weapon_mastery_weapons) ? pc.spec.weapon_mastery_weapons : [];

    const weaponRows = el("div", { class: "bld-weapon-list" });
    if (!equippedWeapons.length) {
      weaponRows.append(el("p", { class: "hint", text: "No weapons equipped." }));
    } else {
      for (const wSlug of equippedWeapons) {
        const w = weaponBySlug.get(wSlug);
        const wName = w ? w.name : wSlug;
        const wMeta = w ? `${w.damage_dice || ""} ${w.damage_type || ""} · ${w.weapon_range || "melee"}` : "";
        const rowRight = el("div", { class: "rp-row" });
        if (clsOpts.maxMasteries > 0 && w && w.mastery) {
          const isMastered = equippedMasteries.includes(wSlug);
          const mBtn = el("button", {
            type: "button",
            class: isMastered ? "btn primary" : "btn ghost",
            text: isMastered ? `★ ${w.mastery}` : `+ ${w.mastery}`,
          });
          mBtn.addEventListener("click", () => {
            const res = togglePcMastery(pc.spec, wSlug, clsOpts.maxMasteries);
            if (!res.ok) {
              setMsg("warn", res.error);
              return;
            }
            setMsg(null);
            commitPc(res.spec);
          });
          rowRight.append(mBtn);
        }
        const rmBtn = el("button", { type: "button", class: "btn ghost", text: "Remove" });
        rmBtn.addEventListener("click", () => {
          const res = removePcWeapon(pc.spec, wSlug);
          if (res.ok) commitPc(res.spec);
        });
        rowRight.append(rmBtn);
        weaponRows.append(
          el("div", { class: "bld-sel-row" }, [
            el("span", {}, [el("b", { text: wName }), wMeta ? el("span", { class: "hint", text: ` · ${wMeta}` }) : null].filter(Boolean)),
            rowRight,
          ]),
        );
      }
    }

    const addWeaponSel = el("select", { class: "bld-select", "aria-label": "Add weapon" }, [
      el("option", { value: "", text: "+ Add Weapon…" }),
      ...allWeapons
        .filter((w) => !equippedWeapons.includes(w.slug))
        .map((w) => {
          const prof = isClassProficientWithWeapon(clsOpts.classInfo, w);
          const masteryTag = w.mastery ? ` · ${w.mastery}` : "";
          const label = `${w.name} (${w.weapon_range} · ${w.damage_dice}${masteryTag}${prof ? "" : " · not prof"})`;
          return el("option", { value: w.slug, text: label });
        }),
    ]);
    addWeaponSel.addEventListener("change", () => {
      const slug = addWeaponSel.value;
      addWeaponSel.value = "";
      if (!slug) return;
      const res = addPcWeapon(pc.spec, slug);
      if (!res.ok) {
        setMsg("warn", res.error);
        return;
      }
      setMsg(null);
      commitPc(res.spec);
    });

    const weaponHeadText =
      clsOpts.maxMasteries > 0
        ? `Weapons & Masteries (${equippedMasteries.length}/${clsOpts.maxMasteries} mastered)`
        : "Weapons";

    // ---- Ability Scores (Point Buy / Standard Array) ----
    const abMethod = pc.spec.ability_method === "standard_array" ? "standard_array" : "point_buy";
    const pbInfo = pointBuySpent(pc.spec.base_abilities);
    const methodSel = el("select", { class: "bld-select", "aria-label": "Ability score method" }, [
      el("option", { value: "point_buy", text: `Point Buy (${POINT_BUY_BUDGET} pts)` }),
      el("option", { value: "standard_array", text: "Standard Array (15,14,13,12,10,8)" }),
    ]);
    methodSel.value = abMethod;
    methodSel.addEventListener("change", () => commitPc(setPcAbilityMethod(pc.spec, methodSel.value)));

    const abGrid = el("div", { class: "bld-ab-grid" });
    for (const ab of ABILITY_KEYS) {
      const cell = abilityScoreDisplay(pc.spec, ab, pbInfo);
      if (abMethod === "standard_array") {
        const abSel = el(
          "select",
          { class: "bld-select bld-ab-sel", "aria-label": `${cell.label} base score` },
          STANDARD_ARRAY.map((v) => {
            const opt = el("option", { value: String(v), text: String(v) });
            if (cell.base === v) opt.selected = true;
            return opt;
          }),
        );
        abSel.addEventListener("change", () => commitPc(assignStandardArrayScore(pc.spec, ab, Number(abSel.value))));
        abGrid.append(
          el("label", { class: "bld-ab-cell" }, [
            el("span", { text: cell.headerText }),
            abSel,
            el("span", { class: "bld-ab-final", text: cell.summaryText }),
          ]),
        );
      } else {
        const minus = el("button", { type: "button", class: "btn ghost bld-step-btn", text: "−", "aria-label": `Decrease ${cell.label} base score` });
        const plus = el("button", { type: "button", class: "btn ghost bld-step-btn", text: "+", "aria-label": `Increase ${cell.label} base score` });
        minus.disabled = !cell.canDecrease;
        plus.disabled = !cell.canIncrease;
        minus.addEventListener("click", () => {
          const res = adjustPointBuyScore(pc.spec, ab, -1);
          if (res.ok) commitPc(res.spec);
        });
        plus.addEventListener("click", () => {
          const res = adjustPointBuyScore(pc.spec, ab, 1);
          if (!res.ok) setMsg("warn", res.error);
          else {
            setMsg(null);
            commitPc(res.spec);
          }
        });
        abGrid.append(
          el("div", { class: "bld-ab-cell" }, [
            el("span", { text: cell.headerText }),
            el("div", { class: "bld-ab-step" }, [minus, el("b", { class: "bld-ab-val", text: String(cell.base) }), plus]),
            el("span", { class: "bld-ab-final", text: cell.summaryText }),
          ]),
        );
      }
    }

    // ---- Prepared Spells & Cantrips (for spellcasters) ----
    const spellNodes = [];
    if (clsOpts.spellLimits.cantrips > 0 || clsOpts.spellLimits.prepared > 0) {
      const curCantrips = Array.isArray(pc.spec.cantrips) ? pc.spec.cantrips : [];
      const curPrepared = Array.isArray(pc.spec.prepared_spells) ? pc.spec.prepared_spells : [];

      if (clsOpts.classCantrips.length && clsOpts.spellLimits.cantrips > 0) {
        const cantripList = el("div", { class: "bld-spell-list" });
        for (const sp of clsOpts.classCantrips) {
          const chk = el("input", { type: "checkbox" });
          chk.checked = curCantrips.includes(sp.slug);
          chk.disabled = !chk.checked && curCantrips.length >= clsOpts.spellLimits.cantrips;
          chk.addEventListener("change", () => {
            const res = togglePcSpell(pc.spec, sp.slug, true, clsOpts.spellLimits.cantrips);
            if (!res.ok) {
              setMsg("warn", res.error);
              return;
            }
            setMsg(null);
            commitPc(res.spec);
          });
          cantripList.append(
            el("label", { class: "bld-check" }, [
              chk,
              el("span", { text: sp.name }),
              badge(sp.coverage, sp.coverage === "full" ? "fx" : sp.coverage === "partial" ? "on" : "conc"),
            ]),
          );
        }
        spellNodes.push(
          el("div", { class: "bld-subsec" }, [
            el("span", { class: "bld-subh", text: `Cantrips (${curCantrips.length}/${clsOpts.spellLimits.cantrips})` }),
            cantripList,
          ]),
        );
      }

      if (clsOpts.classLeveledSpells.length && clsOpts.spellLimits.prepared > 0) {
        const prepList = el("div", { class: "bld-spell-list" });
        for (const sp of clsOpts.classLeveledSpells) {
          const chk = el("input", { type: "checkbox" });
          chk.checked = curPrepared.includes(sp.slug);
          chk.disabled = !chk.checked && curPrepared.length >= clsOpts.spellLimits.prepared;
          chk.addEventListener("change", () => {
            const res = togglePcSpell(pc.spec, sp.slug, false, clsOpts.spellLimits.prepared);
            if (!res.ok) {
              setMsg("warn", res.error);
              return;
            }
            setMsg(null);
            commitPc(res.spec);
          });
          prepList.append(
            el("label", { class: "bld-check" }, [
              chk,
              el("span", { text: `L${sp.level} ${sp.name}` }),
              badge(sp.coverage, sp.coverage === "full" ? "fx" : sp.coverage === "partial" ? "on" : "conc"),
            ]),
          );
        }
        spellNodes.push(
          el("div", { class: "bld-subsec" }, [
            el("span", {
              class: "bld-subh",
              text: `Prepared Spells (${curPrepared.length}/${clsOpts.spellLimits.prepared} · up to L${clsOpts.spellLimits.max_slot_level})`,
            }),
            prepList,
          ]),
        );
      }
    }

    return el("div", { class: "bld-drawer" }, [
      el("div", { class: "bld-drawer-grid" }, [
        el("label", { class: "bld-field" }, [el("span", { text: "Name" }), nameIn]),
        el("label", { class: "bld-field" }, [el("span", { text: "Species" }), speciesSel]),
        ...subNodes,
        el("label", { class: "bld-field" }, [el("span", { text: "Background" }), bgSel]),
        ...classOptionNodes,
      ]),
      bgPreview,
      ...bgAsiControls,
      el("div", { class: "bld-armor-row" }, [
        el("label", { class: "bld-field" }, [el("span", { text: "Armor" }), armorSel]),
        el("label", { class: "bld-check" }, [
          shieldChk,
          el("span", { text: shieldProf ? "Equip Shield (+2 AC)" : "Equip Shield (+2 AC · not proficient)" }),
        ]),
      ]),
      el("div", { class: "bld-subsec" }, [
        el("span", { class: "bld-subh", text: weaponHeadText }),
        weaponRows,
        addWeaponSel,
      ]),
      el("div", { class: "bld-subsec" }, [
        el("div", { class: "rp-row bld-subrow" }, [
          el("span", { class: "bld-subh", text: "Ability Scores" }),
          methodSel,
          ...(abMethod === "point_buy"
            ? [badge(pointBuyBudgetLabel(pbInfo), pbInfo.ok ? "fx" : "bad")]
            : []),
        ]),
        abGrid,
      ]),
      ...spellNodes,
      (() => {
        const choices = driverChoices(bstate);
        const personas = catalogPersonas(bstate);
        const curAgent = pc.agent || "inherit";
        const curPersona = pc.persona || "";
        const curPersonaObj = personas.find((p) => p.id === curPersona) || personas[0];

        const seatAiSel = el("select", { class: "bld-select", "aria-label": `${pc.spec.name || pc.id} seat AI` }, [
          el("option", { value: "inherit", text: "Inherit Party AI" }),
          ...choices.map((c) => {
            const opt = el("option", { value: c.id, text: c.label });
            if (curAgent === c.id) opt.selected = true;
            return opt;
          }),
        ]);
        seatAiSel.value = curAgent;
        seatAiSel.addEventListener("change", () => {
          const res = setPcAgent(bstate, idx, seatAiSel.value);
          if (!res.ok) {
            setMsg("warn", res.error);
            paintParty();
            return;
          }
          setMsg(null);
          bstate = res.state;
          paintParty();
          paintSettings();
        });

        const personaSel = el(
          "select",
          { class: "bld-select", "aria-label": `${pc.spec.name || pc.id} voice persona` },
          personas.map((p) => {
            const opt = el("option", { value: p.id, text: p.label });
            if (curPersona === p.id) opt.selected = true;
            return opt;
          }),
        );
        personaSel.addEventListener("change", () => {
          const res = setPcPersona(bstate, idx, personaSel.value, pc.persona_note || "");
          if (!res.ok) {
            setMsg("warn", res.error);
            paintParty();
            return;
          }
          setMsg(null);
          bstate = res.state;
          paintParty();
        });

        const noteIn = el("input", {
          type: "text",
          class: "tt-text",
          maxlength: String(MAX_PERSONA_NOTE_CHARS),
          value: pc.persona_note || "",
          placeholder: "Optional 1-line flavor cue, e.g. 'Calls Bram boss, dislikes undead'",
          "aria-label": `${pc.spec.name || pc.id} custom voice note`,
        });
        noteIn.addEventListener("change", () => {
          const res = setPcPersona(bstate, idx, pc.persona || "", noteIn.value);
          if (!res.ok) {
            setMsg("warn", res.error);
            paintParty();
            return;
          }
          setMsg(null);
          bstate = res.state;
          paintParty();
          paintSettings();
        });

        return el("div", { class: "bld-subsec bld-seat-ai" }, [
          el("span", { class: "bld-subh", text: "Companion AI & Voice" }),
          el("div", { class: "bld-seat-row" }, [
            el("label", { class: "bld-field" }, [el("span", { text: "Seat AI" }), seatAiSel]),
            el("label", { class: "bld-field" }, [el("span", { text: "Voice / Persona" }), personaSel]),
          ]),
          ...(curPersonaObj && curPersonaObj.summary ? [el("p", { class: "hint", text: curPersonaObj.summary })] : []),
          el("label", { class: "bld-field" }, [el("span", { text: "Custom voice note (optional)" }), noteIn]),
        ]);
      })(),
    ]);
  }

  // ---- Panel 2: Battlefield & Mode -----------------------------------------

  function paintMap() {
    const room = bstate.rooms[bstate.activeRoom] || bstate.rooms[0];
    const modeRow = el("div", { class: "rp-row bld-mode-row" });
    for (const [m, label] of [["encounter", "Single Encounter (1 Room)"], ["dungeon", "3-Room Dungeon"]]) {
      const btn = el("button", { type: "button", class: bstate.mode === m ? "btn primary" : "btn", text: label });
      btn.addEventListener("click", () => {
        bstate = setBuilderMode(bstate, m);
        paintAll();
      });
      modeRow.append(btn);
    }

    const tabs = el("div", { class: "rp-row bld-tabs" });
    if (bstate.mode === "dungeon") {
      bstate.rooms.forEach((r, idx) => {
        const cap = effectiveRoomMaxRounds(bstate, r);
        const btn = el("button", {
          type: "button",
          class: bstate.activeRoom === idx ? "btn primary" : "btn",
          text: `Room ${idx + 1} (${roomEnemyCount(r)})`,
          title: `${r.name} · Max rounds: ${cap}${r.max_rounds != null ? " (override)" : " (default)"}`,
        });
        btn.addEventListener("click", () => {
          bstate.activeRoom = idx;
          paintAll();
        });
        tabs.append(btn);
      });
    }

    const mapSel = el("select", { class: "bld-select", "aria-label": "Map preset" });
    for (const m of catalog.maps || []) {
      const opt = el("option", { value: m.id, text: `${m.name} (${m.kind})` });
      if (room.map_preset === m.id) opt.selected = true;
      mapSel.append(opt);
    }
    mapSel.addEventListener("change", () => {
      room.map_preset = mapSel.value;
      const def = findMapDef(room.map_preset);
      if (def && def.kind === "builtin") {
        room.bounds = JSON.parse(JSON.stringify(def.bounds));
        room.terrain = JSON.parse(JSON.stringify(def.terrain));
      } else {
        room.bounds = null;
        room.terrain = null;
      }
      paintMap();
    });

    const wIn = el("input", { type: "number", step: "5", min: "20", max: "120", value: String(room.width_ft), class: "tt-num", "aria-label": "Room width (ft)" });
    const hIn = el("input", { type: "number", step: "5", min: "20", max: "120", value: String(room.height_ft), class: "tt-num", "aria-label": "Room height (ft)" });
    const mapDef = findMapDef(room.map_preset);
    const isParametric = !mapDef || mapDef.kind === "parametric";
    wIn.disabled = !isParametric;
    hIn.disabled = !isParametric;
    const onDim = () => {
      const w = Math.max(20, Math.min(120, Math.round((Number(wIn.value) || 50) / 5) * 5));
      const h = Math.max(20, Math.min(120, Math.round((Number(hIn.value) || 35) / 5) * 5));
      room.width_ft = w;
      room.height_ft = h;
      room.bounds = null;
      room.terrain = null;
      paintMap();
    };
    wIn.addEventListener("change", onDim);
    hIn.addEventListener("change", onDim);

    const defaultCap = bstate.max_rounds ?? DEFAULT_MAX_ROUNDS;
    const roomCapIn = el("input", {
      type: "number",
      min: String(MIN_MAX_ROUNDS),
      max: String(MAX_MAX_ROUNDS),
      step: "1",
      value: room.max_rounds != null ? String(room.max_rounds) : "",
      placeholder: String(defaultCap),
      class: "tt-num",
      "aria-label": `Max rounds for ${room.name} (blank uses default ${defaultCap})`,
      title: `Override round cap for ${room.name} (${MIN_MAX_ROUNDS}–${MAX_MAX_ROUNDS}; leave blank to use default ${defaultCap})`,
    });
    roomCapIn.addEventListener("change", () => {
      const res = setRoomMaxRounds(bstate, bstate.activeRoom, roomCapIn.value);
      if (!res.ok) {
        setMsg("warn", res.error);
        paintMap();
        return;
      }
      setMsg(null);
      bstate = res.state;
      paintMap();
      paintSettings();
    });

    const previewBounds = room.bounds || (mapDef && mapDef.kind === "builtin" ? mapDef.bounds : { min_x: 0, min_y: 0, max_x: room.width_ft - 5, max_y: room.height_ft - 5 });
    const previewTerrain = room.terrain || (mapDef ? mapDef.terrain : { walls: [], difficult_terrain: [], cover: [] });
    const viewBox = {
      x: previewBounds.min_x - 5,
      y: previewBounds.min_y - 5,
      w: previewBounds.max_x - previewBounds.min_x + 15,
      h: previewBounds.max_y - previewBounds.min_y + 15,
    };
    const { svg, layer } = createBoard(viewBox, { bounds: previewBounds, terrain: previewTerrain });
    // Draw West (party) and East (enemy) spawn zone indicators.
    const rw = previewBounds.max_x - previewBounds.min_x + 5;
    const rh = previewBounds.max_y - previewBounds.min_y + 5;
    layer.append(
      svgEl("rect", { class: "bld-spawn-party", x: previewBounds.min_x, y: previewBounds.min_y, width: Math.min(10, rw / 3), height: rh }),
      svgEl("rect", { class: "bld-spawn-enemy", x: previewBounds.max_x + 5 - Math.min(10, rw / 3), y: previewBounds.min_y, width: Math.min(10, rw / 3), height: rh }),
    );
    const previewBox = el("div", { class: "g-canvas bld-preview" }, [svg]);
    const legend = el("p", { class: "legend" }, [
      el("span", {}, [el("i", { class: "rp-sw-party" }), " Party Spawn"]),
      el("span", {}, [el("i", { class: "rp-sw-enemy" }), " Enemy Spawn"]),
      ...terrainLegendItems(previewBounds, previewTerrain),
    ]);

    mapPanel.replaceChildren(
      el("h2", { class: "sec-h", text: "2. Battlefield & Mode" }),
      modeRow,
      ...(bstate.mode === "dungeon" ? [tabs] : []),
      el("div", { class: "rp-row bld-map-ctrls" }, [
        mapSel,
        el("span", { text: "W (ft)" }),
        wIn,
        el("span", { text: "H (ft)" }),
        hIn,
        el("span", { text: "Max rounds" }),
        roomCapIn,
      ]),
      previewBox,
      legend,
    );
  }

  // ---- Panel 3: Monster Picker (all 341 SRD) & XP Budget -------------------

  function paintMonsters() {
    const room = bstate.rooms[bstate.activeRoom] || bstate.rooms[0];
    const partyLevels = bstate.party.map((p) => Number(p.spec.level) || 1);
    const budget = computeLocalBudget(partyLevels, room.enemies, catalog.xp_table);
    const totalUnits = roomCombatantCount(bstate, bstate.activeRoom);
    const maxUnits = bstate.limits.max_combatants_per_encounter;

    const meter = el("div", { class: "bld-budget" }, [
      el("div", { class: "rp-tags" }, [
        badge(`Difficulty: ${budget.difficulty.toUpperCase()}`, budget.difficulty === "deadly" ? "bad" : budget.difficulty === "high" ? "conc" : "on"),
        badge(`Encounter XP: ${budget.encounter_xp}`, "fx"),
        badge(`Combatants: ${totalUnits} / ${maxUnits}`, totalUnits > maxUnits ? "bad" : "fx"),
      ]),
      el("p", {
        class: "hint",
        text: `2024 Thresholds · Low ${budget.party_xp_thresholds.low} · Moderate ${budget.party_xp_thresholds.moderate} · High ${budget.party_xp_thresholds.high} XP`,
      }),
    ]);

    const selectedList = el("div", { class: "bld-selected" });
    if (!room.enemies.length) {
      selectedList.append(el("p", { class: "hint", text: "No enemies added to this room yet." }));
    } else {
      for (const e of room.enemies) {
        const minus = el("button", { type: "button", class: "btn ghost", text: "−" });
        const plus = el("button", { type: "button", class: "btn ghost", text: "+" });
        minus.addEventListener("click", () => {
          bstate = adjustRoomMonster(bstate, { slug: e.monster, name: e.name, cr: e.cr, xp: e.xp, coverage: e.coverage }, -1).state;
          paintMonsters();
          paintMap();
          paintSettings();
        });
        plus.addEventListener("click", () => {
          const res = adjustRoomMonster(bstate, { slug: e.monster, name: e.name, cr: e.cr, xp: e.xp, coverage: e.coverage }, 1);
          if (!res.ok) setMsg("warn", res.error);
          else {
            setMsg(null);
            bstate = res.state;
            paintMonsters();
            paintMap();
            paintSettings();
          }
        });
        selectedList.append(
          el("div", { class: "bld-sel-row" }, [
            el("span", { text: `${e.count}× ${e.name} (CR ${e.cr} · ${e.xp * e.count} XP)` }),
            el("div", { class: "rp-row" }, [minus, plus]),
          ]),
        );
      }
    }

    const qIn = el("input", { type: "text", class: "tt-text", value: filters.q, placeholder: "Search all 341 SRD monsters…", "aria-label": "Search monsters" });
    const crMinSel = el("select", { class: "bld-select", "aria-label": "Min CR" }, CR_OPTIONS.map((v) => {
      const opt = el("option", { value: v, text: v ? `CR ≥ ${v}` : "Min CR" });
      if (filters.cr_min === v) opt.selected = true;
      return opt;
    }));
    const crMaxSel = el("select", { class: "bld-select", "aria-label": "Max CR" }, CR_OPTIONS.map((v) => {
      const opt = el("option", { value: v, text: v ? `CR ≤ ${v}` : "Max CR" });
      if (filters.cr_max === v) opt.selected = true;
      return opt;
    }));
    const typeSel = el("select", { class: "bld-select", "aria-label": "Creature type" }, [
      el("option", { value: "", text: "All Types" }),
      ...(catalog.character_options?.creature_types || []).map((t) => {
        const opt = el("option", { value: t, text: t });
        if (filters.type === t) opt.selected = true;
        return opt;
      }),
    ]);
    const covSel = el("select", { class: "bld-select", "aria-label": "Coverage filter" }, [
      ["all", "All Coverage"],
      ["full", "Full only"],
      ["partial", "Partial only"],
    ].map(([v, label]) => {
      const opt = el("option", { value: v, text: label });
      if (filters.coverage === v) opt.selected = true;
      return opt;
    }));
    const searchBtn = el("button", { type: "button", class: "btn", text: "Filter" });
    const applyFilters = () => {
      filters = {
        ...filters,
        q: qIn.value,
        cr_min: crMinSel.value,
        cr_max: crMaxSel.value,
        type: typeSel.value,
        coverage: covSel.value,
        offset: 0,
      };
      fetchMonsters();
    };
    searchBtn.addEventListener("click", applyFilters);
    qIn.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") applyFilters();
    });
    for (const sel of [crMinSel, crMaxSel, typeSel, covSel]) sel.addEventListener("change", applyFilters);

    const results = el("div", { class: "bld-mon-list" });
    for (const m of monsterPage.items || []) {
      const addBtn = el("button", { type: "button", class: "btn", text: "+ Add" });
      addBtn.addEventListener("click", () => {
        const res = adjustRoomMonster(bstate, m, 1);
        if (!res.ok) {
          setMsg("warn", res.error);
          return;
        }
        setMsg(null);
        bstate = res.state;
        paintMonsters();
        paintMap();
        paintSettings();
      });
      const covPill = badge(m.coverage, m.coverage === "full" ? "fx" : "conc");
      if (m.unmodeled_clauses && m.unmodeled_clauses.length) {
        covPill.setAttribute("title", `Unmodeled: ${m.unmodeled_clauses.join(", ")}`);
      }
      results.append(
        el("div", { class: "bld-mon-row" }, [
          el("div", {}, [
            el("b", { text: m.name }),
            el("span", { class: "hint", text: ` · CR ${m.cr} (${m.xp} XP) · AC ${m.ac} · HP ${m.hp_max} · ${m.creature_type} ` }),
            covPill,
          ]),
          addBtn,
        ]),
      );
    }

    const prevBtn = el("button", { type: "button", class: "btn ghost", text: "Prev" });
    const nextBtn = el("button", { type: "button", class: "btn ghost", text: "Next" });
    prevBtn.disabled = filters.offset <= 0;
    nextBtn.disabled = filters.offset + filters.limit >= monsterPage.total;
    prevBtn.addEventListener("click", () => {
      filters.offset = Math.max(0, filters.offset - filters.limit);
      fetchMonsters();
    });
    nextBtn.addEventListener("click", () => {
      filters.offset += filters.limit;
      fetchMonsters();
    });
    const pager = el("div", { class: "rp-row bld-pager" }, [
      prevBtn,
      el("span", { class: "hint", text: `Showing ${monsterPage.total ? filters.offset + 1 : 0}–${Math.min(monsterPage.total, filters.offset + filters.limit)} of ${monsterPage.total}` }),
      nextBtn,
    ]);

    monsterPanel.replaceChildren(
      el("h2", { class: "sec-h", text: `3. Monster Picker (${room.name})` }),
      meter,
      selectedList,
      el("div", { class: "rp-row bld-filters" }, [qIn, crMinSel, crMaxSel, typeSel, covSel, searchBtn]),
      results,
      pager,
    );
  }

  // ---- Panel 4: Table Settings & Launch ------------------------------------

  function paintSettings() {
    const nameIn = el("input", { type: "text", class: "tt-text", value: bstate.name, "aria-label": "Encounter or dungeon name" });
    nameIn.addEventListener("change", () => {
      bstate.name = nameIn.value.trim() || "Custom Encounter";
    });

    const seatSel = el("select", { class: "bld-select", "aria-label": "Play as seat" }, [
      el("option", { value: "party", text: "Entire Party" }),
      ...bstate.party.map((p) => el("option", { value: p.id, text: `${p.spec.name || p.id} (single PC)` })),
      el("option", { value: "dm", text: "DM (control enemies)" }),
    ]);
    seatSel.value = bstate.play_as;
    seatSel.addEventListener("change", () => {
      bstate.play_as = seatSel.value;
    });

    const choices = driverChoices(bstate);
    const llmProfiles = catalogLlmProfiles(bstate);

    const partyAiSel = el("select", { class: "bld-select", "aria-label": "Party AI driver" }, choices.map((c) => {
      const opt = el("option", { value: c.id, text: c.label });
      if (bstate.party_agent === c.id) opt.selected = true;
      return opt;
    }));
    partyAiSel.addEventListener("change", () => {
      bstate.party_agent = partyAiSel.value;
      paintSettings();
    });

    const enemyAiSel = el("select", { class: "bld-select", "aria-label": "Enemy AI driver" }, choices.map((c) => {
      const opt = el("option", { value: c.id, text: c.label });
      if (bstate.enemy_agent === c.id) opt.selected = true;
      return opt;
    }));
    enemyAiSel.addEventListener("change", () => {
      bstate.enemy_agent = enemyAiSel.value;
      paintSettings();
    });

    const seedIn = el("input", { type: "number", class: "tt-num", value: String(bstate.seed), "aria-label": "Deterministic seed" });
    seedIn.addEventListener("change", () => {
      bstate.seed = Number.parseInt(seedIn.value, 10) || 42;
    });

    const defaultCapIn = el("input", {
      type: "number",
      min: String(MIN_MAX_ROUNDS),
      max: String(MAX_MAX_ROUNDS),
      step: "1",
      value: String(bstate.max_rounds ?? DEFAULT_MAX_ROUNDS),
      class: "tt-num",
      "aria-label": "Default max rounds per room",
      title: `Default round cap per room (${MIN_MAX_ROUNDS}–${MAX_MAX_ROUNDS}); per-room values override this`,
    });
    defaultCapIn.addEventListener("change", () => {
      const res = setDefaultMaxRounds(bstate, defaultCapIn.value);
      if (!res.ok) {
        setMsg("warn", res.error);
        paintSettings();
        return;
      }
      setMsg(null);
      bstate = res.state;
      paintMap();
      paintSettings();
    });

    const reactSel = el("select", { class: "bld-select", "aria-label": "Human seat reactions" }, REACTION_POLICIES.map((pol) => {
      const opt = el("option", { value: pol, text: REACTION_POLICY_LABELS[pol] || pol });
      if ((bstate.human_reactions || "manual") === pol) opt.selected = true;
      return opt;
    }));
    reactSel.addEventListener("change", () => {
      bstate.human_reactions = reactSel.value;
    });

    const restChk = el("input", { type: "checkbox" });
    restChk.checked = Boolean(bstate.allow_short_rest);
    restChk.addEventListener("change", () => {
      bstate.allow_short_rest = restChk.checked;
    });

    const check = buildLaunchPayload(bstate);
    const launchBtn = el("button", {
      type: "button",
      class: "btn primary bld-launch",
      text: launching ? "Launching…" : bstate.mode === "dungeon" ? "Launch 3-Room Dungeon" : "Launch Encounter",
    });
    launchBtn.disabled = launching || !check.ok;
    launchBtn.addEventListener("click", async () => {
      const built = buildLaunchPayload(bstate);
      if (!built.ok) {
        setMsg("err", "Fix builder issues before launching:", built.errors);
        return;
      }
      launching = true;
      setMsg(null);
      paintToolbar();
      paintSettings();
      const res = await api("POST", "/api/builder/launch", built.payload);
      launching = false;
      if (res && res.body && res.body.state) {
        onLaunched(res.body.state, res.body.error || null);
      } else {
        paintToolbar();
        paintSettings();
        if (onError) onError();
      }
    });

    settingsPanel.replaceChildren(
      el("h2", { class: "sec-h", text: "4. Table Settings & Launch" }),
      el("div", { class: "bld-settings-grid" }, [
        el("label", { class: "bld-field" }, [el("span", { text: "Title" }), nameIn]),
        el("label", { class: "bld-field" }, [el("span", { text: "Play as" }), seatSel]),
        el("label", { class: "bld-field" }, [el("span", { text: "Party AI" }), partyAiSel]),
        el("label", { class: "bld-field" }, [el("span", { text: "Enemy AI" }), enemyAiSel]),
        el("label", { class: "bld-field" }, [el("span", { text: "Reactions" }), reactSel]),
        el("label", { class: "bld-field" }, [
          el("span", { text: bstate.mode === "dungeon" ? "Default max rounds" : "Max rounds" }),
          defaultCapIn,
        ]),
        el("label", { class: "bld-field" }, [el("span", { text: "Seed" }), seedIn]),
      ]),
      ...(llmProfiles.length === 0
        ? [el("p", { class: "hint", text: "Launch bin/srd-web with --llm-profile or --allow-local-llm to enable live LLM seats." })]
        : []),
      ...(bstate.mode === "dungeon"
        ? [el("label", { class: "bld-check" }, [restChk, el("span", { text: "Allow Short Rest between rooms" })])]
        : []),
      ...(!check.ok ? [el("p", { class: "hint", text: check.errors[0] })] : []),
      launchBtn,
    );
  }

  paintAll();
  bstate.party.forEach((p, i) => {
    if (!p.validation) validatePcAt(i);
  });
  await fetchMonsters();
}

/**
 * Render the inter-room Short Rest intermission panel (`state.status === "short_rest"`).
 */
export function renderShortRestView(container, state, { onSubmit, busy, onOpenSheet = null }) {
  // Extra party detail (#335) is for party-side viewers only, like the sheets: party_info is empty for a DM seat.
  const partyInfo = state.party_info && typeof state.party_info === "object" ? state.party_info : {};
  const prog = state.dungeon_progress || {};
  const party = prog.party_summary || {};
  const plan = {};

  const cards = el("div", { class: "bld-pc-list" });
  const errBox = el("div", { class: "bld-msg", "aria-live": "polite" });

  for (const [pcId, pc] of Object.entries(party)) {
    const hd = pc.hit_dice || { die: 8, max: 1, remaining: 0 };
    plan[pcId] = { hit_dice_to_spend: 0 };
    const hdIn = el("input", {
      type: "number",
      min: "0",
      max: String(hd.remaining || 0),
      value: "0",
      class: "tt-num",
      "aria-label": `Hit Dice to spend for ${pc.name || pcId}`,
    });
    hdIn.disabled = busy || !pc.alive || (hd.remaining || 0) <= 0;
    const detailed = Object.hasOwn(partyInfo, pcId);
    const row = detailed ? restRowModel(pc, partyInfo[pcId].label) : null;
    const preview = el("span", { class: "hint", "aria-live": "polite" });
    const showPreview = () => {
      if (!row) return;
      const n = plan[pcId].hit_dice_to_spend;
      preview.textContent = `${row.perDie} · expected HP after rest: ${restHpPreview(pc, n)}/${pc.hp_max}`;
    };
    hdIn.addEventListener("change", () => {
      plan[pcId].hit_dice_to_spend = Math.max(0, Math.min(Number(hd.remaining) || 0, Number.parseInt(hdIn.value, 10) || 0));
      hdIn.value = String(plan[pcId].hit_dice_to_spend);
      showPreview();
    });
    hdIn.addEventListener("input", () => {
      const n = Number.parseInt(hdIn.value, 10);
      if (Number.isInteger(n)) {
        plan[pcId].hit_dice_to_spend = Math.max(0, Math.min(Number(hd.remaining) || 0, n));
        showPreview();
      }
    });
    showPreview();

    const recoverTags = el("div", { class: "rp-tags" });
    const cres = pc.class_resources || {};
    if (cres.second_wind && cres.second_wind.remaining < cres.second_wind.max) recoverTags.append(badge("+1 Second Wind", "fx"));
    if (cres.action_surge && cres.action_surge.remaining < cres.action_surge.max) recoverTags.append(badge("Action Surge", "fx"));
    if (cres.channel_divinity && cres.channel_divinity.remaining < cres.channel_divinity.max) recoverTags.append(badge("+1 Channel Divinity", "fx"));
    if (pc.is_pact_magic) recoverTags.append(badge("Pact Magic Slots", "fx"));

    const extra = [];
    if (row) {
      const step = row.hpRatio > 0 ? Math.max(1, Math.round(row.hpRatio * 20)) : 0;
      const band = row.hpRatio > 0.5 ? "ok" : row.hpRatio > 0.25 ? "mid" : "low";
      const meter = el("div", { class: "meter rp-hp", role: "img", "aria-label": `${pc.hp} of ${pc.hp_max} hit points` });
      meter.append(el("i", { class: `w${step} hp-${band}` }));
      extra.push(meter);
      const tags = el("div", { class: "rp-tags" });
      if (!pc.alive) tags.append(badge("Dead", "bad"));
      for (const c of row.conditions) tags.append(badge(c, "bad"));
      if (row.exhaustion > 0) tags.append(badge(`Exhaustion ${row.exhaustion}`, "bad"));
      if (tags.childNodes.length) extra.push(tags);
      const facts = el("dl", { class: "tt-sheet-dl" });
      if (row.slots) facts.append(el("dt", { text: "Spell slots" }), el("dd", { text: row.slots }));
      for (const r of row.resources) facts.append(el("dt", { text: r.name }), el("dd", { text: r.text }));
      for (const f of row.freeCasts) facts.append(el("dt", { text: "Free cast" }), el("dd", { text: f }));
      if (facts.childNodes.length) extra.push(facts);
    }
    const nameBits = [el("b", { text: pc.name || pcId })];
    if (row && row.label) nameBits.push(el("span", { class: "rp-sub", text: ` ${row.label}` }));
    const sheetBtn = row && onOpenSheet ? el("button", { type: "button", class: "btn ghost", text: "Sheet" }) : null;
    if (sheetBtn) {
      sheetBtn.setAttribute("aria-label", `Open the character sheet for ${pc.name || pcId}`);
      sheetBtn.addEventListener("click", () => onOpenSheet(pcId));
    }
    cards.append(
      el("div", { class: "bld-pc-card" }, [
        el("div", { class: "bld-pc-top" }, [
          el("span", {}, nameBits),
          el("span", { class: "tt-stats", text: `HP ${pc.hp}/${pc.hp_max} · Hit Dice ${hd.remaining}/${hd.max} d${hd.die}` }),
          sheetBtn,
        ]),
        ...extra,
        el("div", { class: "rp-row" }, [el("span", { text: "Spend Hit Dice:" }), hdIn, preview]),
        recoverTags,
      ]),
    );
  }

  const takeBtn = el("button", { type: "button", class: "btn primary", text: "Take Short Rest & Enter Next Room" });
  const skipBtn = el("button", { type: "button", class: "btn", text: "Skip Rest & Enter Next Room" });
  takeBtn.disabled = busy;
  skipBtn.disabled = busy;

  takeBtn.addEventListener("click", () => {
    const v = validateShortRestPlan(party, plan);
    if (!v.ok) {
      errBox.replaceChildren(notice("err", "Invalid Short Rest plan.", v.errors));
      return;
    }
    onSubmit(true, v.plan);
  });
  skipBtn.addEventListener("click", () => onSubmit(false, null));

  container.replaceChildren(
    el("section", { class: "panel pad bld-panel" }, [
      el("h2", { class: "sec-h", text: `Short Rest · Room ${(prog.room_index ?? 0) + 1} of ${prog.total_rooms ?? 3} Cleared` }),
      el("p", { class: "hint", text: prog.next_room_name ? `Up next: ${prog.next_room_name}` : "Prepare for the next room." }),
      errBox,
      cards,
      el("div", { class: "rp-row bld-rest-actions" }, [takeBtn, skipBtn]),
    ]),
  );
}
